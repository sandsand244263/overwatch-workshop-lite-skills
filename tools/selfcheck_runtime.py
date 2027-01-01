"""运行时分析回归。仅使用最小样例与已公开的回放记录。"""
from pathlib import Path
import json
import subprocess
import sys
import unittest

import logread
import runtime_analysis as rt

HERE = Path(__file__).parent
PROBES = HERE / "probes/lab/runtime"
WAIT = "等待(0.016, 无视条件);"
RESTART = "等待(4, 当为“真”时重新开始);"
ABORT = "等待(4, 当为“假”时中止);"
COND = "全局.flag == 真;"
INIT = "全局.A = 空数组; 全局.A[998] = 5;"


def rule(actions="", condition="", event="持续 - 全局"):
    return f'规则("同名"){{事件{{{event};}}条件{{{condition}}}动作{{{actions}}}}}'


def hits(src):
    return rt.analyze(src, True)["findings"]


class Arrays(unittest.TestCase):
    def test_scalar_vs_batch(self):
        batch = "修改全局变量(A, 添加至数组, 数组(95));"
        single = "全局.A = 添加至数组(全局.A, 95);"
        self.assertFalse(hits(rule(INIT + single)))
        for code, n in [(batch, 999), (single * 2, 1000)]:
            h, = hits(rule(INIT + code))
            self.assertEqual((h["code"], h["before"], h["added"]), ("array-capacity", n, 1))

    def test_copy_slice(self):
        code = INIT + "全局.B = 数组分割(全局.A, 0, 999);全局.A = 空数组;"
        h, = hits(rule(code + "全局.C = 添加至数组(全局.B, 数组(3, 4));"))
        self.assertEqual(h["before"] + h["added"], 1001)

    def test_index(self):
        for lhs in ("全局.A", "事件玩家.B"):
            self.assertFalse(hits(rule(lhs + "[999] = 4;")))
            h, = hits(rule("\n  " + lhs + "[1000.0] = 5;"))
            self.assertEqual((h["index"], h["line"], h["column"]), (1000, 2, 3))

    def test_index_methods(self):
        src = rule("在索引处设置玩家变量(事件玩家,A,1023,88);在索引处修改全局变量(B,1000,加,1);")
        self.assertEqual([h["index"] for h in hits(src)], [1023, 1000])

    def test_unverified_tail(self):
        code = "修改全局变量(A,添加至数组,全局.B);"
        tail = "全局.A[数量(全局.A) - 1] = 5;"
        h, = hits(rule(code + tail))
        self.assertEqual(h["code"], "array-tail")
        self.assertFalse(h["priority"])
        self.assertFalse(hits(rule(code + "If(数量(全局.A)>全局.n);" + tail + "End;")))
        self.assertFalse(hits(rule(INIT + "修改全局变量(A,添加至数组,3);" + tail)))

    def test_length_barriers(self):
        operation = "修改全局变量(A,添加至数组,数组(3));"
        for barrier in ("If(全局.B);End;", "循环;", "调用子程序(Sub);", "全局.A=全局.B;"):
            self.assertFalse(hits(rule(INIT + barrier + operation)))
        writer = rule(INIT + WAIT + operation)
        self.assertEqual(len(hits(writer)), 1)
        self.assertFalse(hits(writer + rule("全局.A=空数组;")))

    def test_dead(self):
        code = "全局.A[1000]=3;"
        self.assertFalse(hits("禁用 " + rule(code) + rule(code, "假;") +
                              rule('禁用 ' + code + '/*' + code + '*/"' + code + '" If(假);' + code + 'End;')))


class Waits(unittest.TestCase):
    def test_modes(self):
        for wait, code in [(RESTART, "wait-restart"), (ABORT, "wait-abort")]:
            h, = hits(rule("\n全局.A[3]+=1;\n" + wait, COND))
            self.assertEqual((h["code"], h["line"], h["effects"][0]["line"]), (code, 3, 2))
            self.assertFalse(h["priority"])

    def test_damage_event_and_constant(self):
        body = "伤害(事件玩家,空,1);" + RESTART
        for src in (rule(body, COND, "玩家受到伤害"), rule(body), rule(body, "真 == 真;"),
                    rule("全局.A+=1;" + WAIT, COND), rule(RESTART + "全局.A+=1;", COND)):
            self.assertFalse(hits(src))

    def test_sibling(self):
        self.assertFalse(hits(rule("If(全局.B);全局.A+=1;Else;" + RESTART + "End;", COND)))

    def test_loop_and_join(self):
        for start in ("If(全局.x);", "While(全局.x);For 全局变量(i,0,3,1);"):
            end = "End;" * start.count(";")
            h, = hits(rule(start + "创建效果(A,B,C,D,E,F);" + end + ABORT, COND))
            self.assertTrue(h["effects"][0]["conditional"])
        self.assertFalse(hits(rule("If(全局.x);全局.A+=1;中止;End;" + RESTART, COND)))

    def test_player_and_compensation(self):
        h, = hits(rule("事件玩家.A-=65;事件玩家.A+=65;" + RESTART, COND, "持续 - 每名玩家"))
        self.assertTrue(h["opposite_changes"])
        self.assertEqual(len(h["effects"]), 2)

    def test_noop(self):
        self.assertFalse(hits(rule("全局.A+=0;全局.B*=1;全局.C=1;" + ABORT, COND)))


class Order(unittest.TestCase):
    def test_readers(self):
        reader = rule("", COND)
        writer = rule("全局.flag=真;")
        h, = hits(reader + writer + reader)
        self.assertEqual([u["position"] for u in h["readers"]], ["before", "after"])
        self.assertFalse(hits(reader + writer))

    def test_wait_and_index(self):
        writer = rule(WAIT + "全局.A[12] = 2;")
        self.assertFalse(hits(writer + rule("", "全局.A[0] == 2;")))
        h, = hits(writer + rule("", "全局.A[12] == 2;"))
        self.assertEqual((h["index"], h["wait_line"]), (12, 1))

    def test_exclusions(self):
        reader = rule("", COND)
        for code in ("全局.flag=全局.flag;", "全局.flag+=0;", "事件玩家.flag=真;",
                     "全局.flags=真;", "If(全局.B);" + WAIT + "Else;全局.flag=真;End;"):
            self.assertFalse(hits(rule(WAIT + code if not code.startswith("If") else code) + reader))
        self.assertFalse(hits(rule(WAIT + "全局.flag=真;", COND)))

    def test_conditional_abort_continuation(self):
        h, = hits(rule(WAIT + "根据条件中止(全局.x);持续追踪全局变量(B,80,1,全部禁用);全局.flag=真;") + rule("", COND))
        self.assertEqual(h["wait_line"], 1)
        self.assertFalse(hits(rule(WAIT + "中止;全局.flag=真;") + rule("", COND)))

    def test_wait_until(self):
        h, = hits(rule("等待直到 (全局.x, 10);全局.flag=真;") + rule("", COND))
        self.assertIn("等待直到", h["reason"])

    def test_last_assignment(self):
        h, = hits(rule(WAIT + "全局.flag=假;\n设置全局变量(flag,真);") + rule("", COND))
        self.assertEqual((h["line"], h["wait_line"]), (2, 1))


class Replay(unittest.TestCase):
    def test_probes(self):
        for stem, count, priority in (("RuntimeBatch", 48, 0), ("TimingRB3", 39, 1), ("BoundaryRB4", 48, 11)):
            source = (PROBES / (stem + ".ow")).read_text(encoding="utf8")
            rows, errors = logread.parse_expect_file(str(PROBES / (stem + ".expect.tsv")))
            self.assertFalse(errors)
            self.assertEqual(len({r["key"] for r in rows}), count)
            log = (PROBES / (("RB2" if stem == "RuntimeBatch" else stem) + ".log.txt")).read_text(encoding="utf8")
            entries = logread.probe_window(logread.parse(log), source)
            for row in rows:
                item, = logread.series(entries, row["key"])
                self.assertEqual(logread.judge(row, item[1], 1)[0], "通过", row["key"])
            report = rt.analyze(source, True)
            self.assertEqual(report["priority"], priority)
            if stem == "TimingRB3":
                signals = [h for h in report["findings"] if h.get("variable", "").startswith("全局.sig")]
                self.assertEqual([len(h["readers"]) for h in signals], [2] * 5)
            elif stem == "RuntimeBatch":
                self.assertEqual(report["counts"]["wait-restart"], 3)
                self.assertEqual(report["counts"]["wait-abort"], 3)

    def test_cli(self):
        cmd = [sys.executable, str(HERE / "ws.py"), "runtime", "--json", str(PROBES / "TimingRB3.ow")]
        for options, n in [([], 1), (["--all"], 7)]:
            result, = json.loads(subprocess.check_output(cmd + options, encoding="utf8"))
            self.assertEqual(len(result["findings"]), n)
            self.assertEqual(result["review"], 6)



def sub(key, body):
    return rule(body, event="子程序;" + key)


class RuntimePaths(unittest.TestCase):
    def test_rounding(self):
        for raw, target in [("-0.5", -1), ("-0.49", 0), ("0.49", 0), ("0.5", 1),
                            ("1.5", 2), ("999.49", 999), ("999.5", 1000)]:
            h, = hits(rule(f"全局.i={raw};全局.A[全局.i]=7;"))
            self.assertEqual((h["index"], h["priority"]), (target, target < 0 or target > 999))

    def test_propagate_and_reset(self):
        for source in ("全局.i=999;全局.i+=1;", "全局.i=999;全局.i=全局.i+1;"):
            h, = hits(rule(source + "在索引处设置全局变量(A,全局.i,7);"))
            self.assertEqual(h["index"], 1000)
        for barrier in (WAIT, "全局.i=0;", "调用子程序(Missing);", "If(全局.x);End;"):
            self.assertFalse(hits(rule("全局.i=-1;" + barrier + "全局.A[全局.i]=7;")))

    def test_reads_and_empty_tail(self):
        code = "全局.A=空数组;全局.i=数量(全局.A)-1;"
        for expr in ("全局.A[全局.i]", "数组中的值(全局.A,全局.i)"):
            h, = hits(rule(code + "全局.v=" + expr + ";"))
            self.assertEqual(h["code"], "array-read")
        h, = hits(rule(code + "全局.A[全局.i]=77;"))
        self.assertEqual(h["index"], -1)

    def test_search(self):
        lookup = "数组值的索引(全局.A,事件玩家)"
        start = "全局.i=" + lookup + ";"
        write = "全局.B[全局.i]=2;"
        for case in (start + write, "全局.B[" + lookup + "]=1;", start + "全局.j=全局.i;全局.B[全局.j]=2;"):
            h, = hits(rule(case))
            self.assertEqual(h["code"], "array-search")
        for case in (start + "If(全局.i>=0);" + write + "End;",
                     start + "根据条件中止(全局.i==-1);" + write,
                     "If(数组包含(全局.A,事件玩家));" + start + write + "End;",
                     start + "全局.i=2;" + write,
                     "全局.B[数组值的索引(全部英雄,英雄(安娜))]=1;"):
            self.assertFalse(hits(rule(case)))
        self.assertTrue(hits(rule(start + "If(全局.i>=0 || 全局.x);" + write + "End;")))

    def test_sync_nested_and_cycles(self):
        src = rule("调用子程序(X);全局.A[全局.i]=1;") + sub("X", "调用子程序(Y);") + sub(
            "Y", "全局.i+=1;调用子程序(X);")
        report = rt.analyze(src, True)
        h, = report["findings"]
        self.assertEqual(h["code"], "sub-index")
        self.assertEqual(h["access"]["path"], ["X", "Y"])
        self.assertEqual(report["subroutines"]["X"]["writes"][0]["variable"], "全局.i")
        self.assertEqual(len(report["calls"]), 3)

    def test_ambiguous_or_disabled(self):
        for src in (sub("X", "全局.i=1;") * 2, "禁用 " + sub("X", "全局.i=1;"), ""):
            r = rt.analyze(rule("开始规则(X,无动作);全局.r=全局.i;") + src, True)
            self.assertIsNone(r["calls"][0]["definition_line"])
            self.assertFalse(r["findings"])

    def test_async_positions(self):
        body = rule("开始规则(X,重新开始规则);全局.i=2;全局.b=全局.a;")
        callee = sub("X", "调用子程序(Y);") + sub("Y", "全局.a=全局.i;")
        for src, position in ((callee + "\n" + body, "before"), (body + "\n" + callee, "after")):
            a, b = hits(src)
            self.assertEqual((a["code"], b["code"]), ("async-input", "async-read"))
            self.assertEqual(a["definition"], position)
            self.assertEqual(b["access"]["path"], ["X", "Y"])

    def test_async_exclusions(self):
        for case in ("开始规则(X,无动作);全局.v=全局.a[1];", "调用子程序(X);全局.v=全局.a[0];",
                     "开始规则(X,无动作);" + WAIT + "全局.v=全局.a[0];",
                     "If(全局.x);开始规则(X,无动作);Else;全局.v=全局.a[0];End;"):
            self.assertFalse(hits(rule(case) + sub("X", "全局.a[0]=1;")))

    def test_async_after_end(self):
        ready = rule("If(全局.flag);开始规则(X,无动作);End;全局.A[1]=7;")
        h, = hits(ready + sub("X", "全局.result=全局.A[1];"))
        self.assertEqual(h["code"], "async-input")
        self.assertFalse(hits(ready + sub("X", "全局.result=首个(全局.A);")))
        self.assertFalse(hits(rule("If(全局.flag);开始规则(X,无动作);" + WAIT +
                                   "End;全局.A[1]=7;") + sub("X", "全局.result=全局.A[1];")))

    def test_async_live_expression(self):
        src = rule("开始规则(X,无动作);创建地图文本(A,B,逐帧更新(全局.A + 数量(全局.B)),D);")
        self.assertFalse(hits(src + sub("X", "全局.A=2;全局.B=空数组;")))

    def test_async_independent_sums(self):
        src = rule("开始规则(X,无动作);全局.A[1]+=3;")
        self.assertFalse(hits(src + sub("X", "全局.A[1]+=4;")))
        self.assertTrue(hits(src + sub("X", "全局.A[1]+=4;全局.B=全局.A[1];")))

    def test_shared(self):
        start = "全局.i=栏位(事件玩家);"
        write = "全局.A[全局.i]=1;"
        player = "持续 - 每名玩家"
        for body in (start + WAIT + write, start + "调用子程序(X);" + write, start + "调用子程序(Y);"):
            h, = hits(rule(body, event=player) + sub("X", WAIT) + sub("Y", "调用子程序(X);" + write))
            self.assertEqual(h["code"], "shared-index")
        for case in (start + write, start + WAIT + "全局.i=0;" + write,
                     "事件玩家.i=栏位(事件玩家);" + WAIT + "全局.A[事件玩家.i]=1;"):
            self.assertFalse(hits(rule(case, event=player)))
        self.assertFalse(hits(rule(start + WAIT + write, "事件玩家 == 主机玩家;", player)))

    def test_shared_callee_exclusions(self):
        caller = rule("全局.i=栏位(事件玩家);调用子程序(X);", event="持续 - 每名玩家")
        for body in ("If(全局.flag);" + WAIT + "Else;全局.A[全局.i]=1;End;",
                     WAIT + "全局.i=2;全局.A[全局.i]=1;"):
            self.assertFalse(hits(caller + sub("X", body)))

    def test_shared_inside_callee(self):
        src = sub("X", "全局.i=栏位(事件玩家);" + WAIT + "全局.A[全局.i]=5;")
        self.assertFalse(hits(src))
        h, = hits(rule("调用子程序(X);", event="持续 - 每名玩家") + src)
        self.assertEqual(h["code"], "shared-index")

    def test_and_condition(self):
        def check(t):
            problems = []
            rt.core.check_condition_bare_logic(t, problems)
            return problems
        cond = "全局.phase == 19 && 全局.fin == 全局.need"
        self.assertEqual(check(rule("", "\n" + cond + ";"))[0][:2], (2, "error"))
        for src in (rule("", f"({cond});"), rule("", f"({cond}) == 真;"), rule("If(" + cond + ");End;"),
                    "禁用 " + rule("", cond + ";"), rule("", '自定义字符串("&&") == 全局.x;')):
            self.assertFalse(check(src))

    def test_index_add(self):
        for scope, header, args in (("全局", "全局.A=数组(1,2);", "A,"),
                                    ("玩家", "事件玩家.A=数组(1,2);", "事件玩家,A,")):
            for prefix, index in (("", ""), ("在索引处", "1,")):
                p = []
                rt.core.check_array_append_hint(header + prefix + "修改" + scope + "变量(" + args + index + "加,1);", p)
                self.assertEqual(len(p), int(not prefix))

    def test_rb56_observations(self):
        for v, n, priority in [(5, 189, 4), (6, 223, 5)]:
            stem = PROBES / f"RuntimeRB{v}"
            src = stem.with_suffix(".ow").read_text(encoding="utf8")
            log = stem.with_suffix(".log.txt").read_text(encoding="utf8")
            entries = logread.probe_window(logread.parse(log), src)
            rows, errors = logread.parse_expect_file(str(stem.with_suffix(".expect.tsv")))
            self.assertFalse(errors)
            self.assertEqual(len({r["key"] for r in rows}), n)
            for row in rows:
                item, = logread.series(entries, row["key"])
                self.assertEqual(logread.judge(row, item[1], 1)[0], "通过", row["key"])
            report = rt.analyze(src, True)
            self.assertEqual(report["priority"], priority)
            for kind in (["shared-index", "sub-index", "async-read"] if v == 5 else
                         ["async-input", "async-read", "array-round"]):
                self.assertIn(kind, report["counts"])



class SearchRegression(unittest.TestCase):
    start = "全局.i=数组值的索引(全局.A,全局.k);"
    use = "全局.B[全局.i]=1;"
    member = "If(数组包含(全局.A,全局.k));"
    direct = "全局.B[数组值的索引(全局.A,全局.k)]=1;"
    add = "修改全局变量(A,添加至数组,全局.k);"

    def codes(self, src):
        return [h["code"] for h in hits(src)]

    def test_join_and_pause(self):
        for middle in ("", "If(全局.x);全局.y=8;End;", WAIT,
                       "If(全局.x);全局.i=3;End;", "If(全局.x);全局.i=3;Else;全局.z=4;End;"):
            self.assertEqual(self.codes(rule(self.start + middle + self.use)), ["array-search"])
        self.assertFalse(hits(rule(self.start + "If(全局.x);全局.i=3;Else;全局.i=2;End;" + self.use)))
        self.assertFalse(hits(rule(self.start + "If(全局.i>=0);" + self.use + "End;")))

    def test_literal_identity(self):
        for a, b in [('字', '文'), ('b', 'cat'), ('a b', 'ab'), ('x;{}', 'y;{}'), ('b', 'b')]:
            check = self.member.replace("全局.k", f'自定义字符串("{a}")')
            target = self.direct.replace("全局.k", f'自定义字符串("{b}")')
            self.assertEqual(self.codes(rule(check + target + "End;")), [] if a == b else ["array-search"])
        self.assertTrue(hits(rule(self.member.replace("全局.k", "2") + self.direct.replace("全局.k", "3") + "End;")))

    def test_write_order_and_invalidation(self):
        same = self.direct.replace("全局.B", "全局.A")
        self.assertFalse(hits(rule(self.member + self.direct + "End;")))
        self.assertEqual(self.codes(rule(self.member + same + same + "End;")), ["array-search"])
        for w in ("全局.A=空数组;", "全局.k=6;", "全局.A[2]=1;"):
            self.assertTrue(hits(rule(self.member + w + self.direct + "End;")))
            src = rule(self.member + "调用子程序(X);" + self.direct + "End;")
            self.assertTrue(hits(src + sub("X", "调用子程序(Y);") + sub("Y", w)))
            self.assertFalse(hits(src + sub("X", "全局.A2=0;")))

    def test_append(self):
        for test in ("!数组包含(全局.A,全局.k)", "数组包含(全局.A,全局.k)==假"):
            code = f"If({test});" + self.add + "End;" + self.start + self.use
            for k in (2, 3):
                self.assertFalse(hits(rule(f"全局.A=数组(1,2);全局.k={k};" + code)))
            self.assertTrue(hits(rule(code.replace(self.add, self.add.replace("全局.k", "3")))))
            self.assertTrue(hits(rule(code.replace(self.add, self.add + "全局.k=4;"))))
            self.assertTrue(hits(rule(code.replace(self.add, self.add + WAIT))))
            self.assertTrue(hits(rule("全局.A=空数组;全局.A[999]=7;" + code)))

    def test_rb7_boundaries(self):
        sorted_ = "已排序的数组(全局.A,相距距离(事件玩家,当前数组元素))"
        raw = self.direct.replace("全局.k", sorted_)
        nonempty = "If(对任意为“真”(全局.A,当前数组元素));"
        for body in (raw, self.direct.replace("全局.k", "真")):
            self.assertTrue(hits(rule(body)))
            self.assertFalse(hits(rule(nonempty + body + "End;")))
            for mod in (WAIT, "全局.A=空数组;"):
                self.assertTrue(hits(rule(nonempty + mod + body + "End;")))
        filtered = raw.replace("已排序的数组(全局.A,", "已排序的数组(已过滤的数组(全局.A,全局.f),")
        self.assertTrue(hits(rule(nonempty + filtered + "End;")))
        head = "If(全局.B[数组值的索引(全局.A,全局.k)][4]!=假);"
        self.assertFalse(hits(rule(head + self.direct + "End;")))
        self.assertTrue(hits(rule(head + "全局.k=7;" + self.direct + "End;")))

    def test_delayed_table(self):
        init = "全局.A=全部英雄;"
        player = rule(self.direct, event="持续 - 每名玩家")
        self.assertEqual(self.codes(rule(WAIT + init) + player), ["array-init"])
        self.assertEqual(self.codes(rule(init + WAIT) + player), ["array-search"])
        self.assertFalse(hits(rule(WAIT + init) + rule(self.member + self.direct + "End;", event="持续 - 每名玩家")))

    def test_callee_search(self):
        head = rule(self.start + "调用子程序(X);") + sub("X", "调用子程序(Y);")
        h, = hits(head + sub("Y", self.use * 2))
        self.assertEqual((h["code"], h["access"]["path"], len(h["uses"])), ("sub-search", ["X", "Y"], 2))
        for guard in ("全局.i>=0", "全局.t[全局.i]==3", "(全局.t[全局.i]==1||全局.t[全局.i]==2)"):
            self.assertFalse(hits(head + sub("Y", f"If({guard});" + self.use + "End;")))
        for guard in ("全局.t[全局.i]==0", "全局.i>=0||全局.f", "全局.t[全局.j]==3"):
            self.assertTrue(hits(head + sub("Y", f"If({guard});" + self.use + "End;")))
        self.assertFalse(hits(head + sub("Y", "全局.i=2;" + self.use)))
        self.assertFalse(hits(head + sub("Y", "根据条件中止(全局.i<0);" + self.use)))

    def test_guard_does_not_escape_child(self):
        src = rule(self.start + "调用子程序(X);")
        src += sub("X", "调用子程序(Y);" + self.use)
        src += sub("Y", "根据条件中止(全局.i<0);" + self.use)
        h, = hits(src)
        self.assertEqual([a["path"] for a in h["uses"]], [["X"]])

    def test_restore(self):
        recur = "调用子程序(X);"
        body = "全局.i+=1;If(全局.x);" + recur + self.use + "End;全局.i-=1;"
        self.assertFalse(hits(sub("X", body)))
        for extra in ("根据条件中止(全局.flag);", "全局.i+=1;", WAIT):
            self.assertTrue(hits(rule(recur) + sub("X", extra + body)))

    def test_resolution(self):
        source = "子程序{0: X 1: Z}" + sub("Z", "调用子程序(X);")
        cases = [("", "declared"), ("禁用 " + sub("X", ""), "inactive"),
                 (sub("X", "") * 2, "multiple"), (sub("X", ""), "resolved")]
        for defs, status in cases:
            site, = rt.analyze(source + defs, True)["calls"]
            self.assertEqual((site["resolution"], site["reachable"]), (status, False))
        site, = rt.analyze(rule("调用子程序(Q);"), True)["calls"]
        self.assertEqual((site["resolution"], site["reachable"]), ("missing", True))

    def test_rb7_replay(self):
        stem = PROBES / "RuntimeRB7"
        src = stem.with_suffix(".ow").read_text(encoding="utf8")
        log = stem.with_suffix(".log.txt").read_text(encoding="utf8")
        entries = logread.probe_window(logread.parse(log), src)
        rows, errors = logread.parse_expect_file(str(stem.with_suffix(".expect.tsv")))
        self.assertFalse(errors)
        self.assertEqual((len(rows), len(entries)), (31, 13))
        for row in rows:
            item, = logread.series(entries, row["key"])
            self.assertEqual(logread.judge(row, item[1], 1)[0], "通过", row["key"])
        self.assertEqual(len(logread.series(entries, "raw")), 2)
        self.assertFalse(logread.series(entries, "[vec2]raw"))
        self.assertEqual(rt.analyze(src, True)["counts"], {"array-search": 3})



class Lifecycle(unittest.TestCase):
    UP = "全局.T = 0;追踪全局变量频率(T,100,100,全部禁用);"
    DOWN = "全局.T=135;持续追踪全局变量(T,0,135,全部禁用);"
    HALF = "等待直到 (全局.T >= 50,1.300);"
    EFFECT = "创建效果(所有玩家(所有队伍),球体,颜色(绿色),上,1,可见，位置和半径);"
    SAVE = "全局.id = 最后创建的实体;"
    HUD = "创建HUD文本(事件玩家,空,空,自定义字符串(\"X\"),上,0,颜色(白色),颜色(白色),颜色(白色),可见和字符串,默认可见度);"

    def check(self, src, *want):
        found = [h for h in hits(src) if h["code"].startswith(("chase-", "resource-"))]
        self.assertEqual([h["code"] for h in found], list(want), src)
        return found

    def test_threshold(self):
        for init, pred in [(self.UP, "全局.T>=50"), (self.UP, "50 <= 全局.T"),
                           (self.UP, "全局变量(T) >= 50"),
                           (self.DOWN, "全局.T == 11"), (self.DOWN, "全局.T < 0.100")]:
            for wait in [rule(init + "等待直到(" + pred + ",5);"),
                         rule(init) + rule(self.HALF.replace("全局.T >= 50", pred)),
                         rule(init) + rule("", pred + ";")]:
                hit, = self.check(wait, "chase-threshold")
                self.assertFalse(hit["priority"])
                self.assertEqual(hit["variable"], "全局.T")
        src = rule("追踪玩家变量频率(事件玩家,T,假,1,全部禁用);", event="持续 - 每名玩家")
        self.check(src + rule("", "事件玩家.T == 真;事件玩家.T < 0.100;", "持续 - 每名玩家"),
                   "chase-threshold")
        self.check(src + rule("", "全局.T < 0.100;"))
        self.check(rule(self.UP + "等待(0.064,无视条件);" + self.HALF), "chase-threshold")

    def test_no_threshold(self):
        for end in ["停止追踪全局变量(T);" + self.HALF, "全局.T = 75;" + self.HALF,
                    "等待(0.640,无视条件);" + self.HALF, "等待直到(全局.T>=100,1);",
                    "等待直到(全局.T >= 50 && 全局.N >= 0,1);", "等待直到(全局.T>=50,0);",
                    "等待直到(全局.T>=50 || 死亡(事件玩家),1);", "While(全局.T<50);" + WAIT + "End;",
                    "If(假);" + self.HALF + "End;", "调用子程序(Other);" + self.HALF]:
            self.check(rule(self.UP + end))
        self.check(rule(self.DOWN + "等待直到(全局.T<=0,1);"))
        self.check(rule(self.UP.replace("T = 0", "T = 60") + self.HALF))
        self.check(rule("禁用 " + self.UP.split(";")[1] + ";" + self.HALF))
        self.check(rule(self.UP) + rule("", "全局.T >= 100;"))
        self.check(rule(self.UP) + rule("", "全局.T >= 50;", "玩家阵亡"))

    def test_kind(self):
        for obj, name, token, wrong in [(self.EFFECT, "效果", "最后创建的实体", "图标"),
                                         (self.HUD, "HUD文本", "上一个文本ID", "地图文本")]:
            self.check(rule(obj + f"消除{name}({token});"))
            hit, = self.check(rule(obj + f"消除{wrong}({token});"), "resource-kind")
            self.assertTrue(hit["priority"])
        made = self.EFFECT + self.SAVE
        hit, = self.check(rule(made + WAIT + "消除图标(全局.id);"), "resource-kind")
        self.assertFalse(hit["priority"])
        self.check(rule(made + "全局.id=0;消除图标(全局.id);"))
        self.check(rule(made + "调用子程序(Other);消除图标(全局.id);"))
        self.check(rule("If(全局.ok);" + made + "Else;消除图标(全局.id);End;"))
        self.check(rule("禁用 " + made + "消除图标(全局.id);"))
        self.check(rule(self.EFFECT + self.EFFECT + self.SAVE))
        self.check(rule(made + made), "resource-replace")
        self.check(rule(made + "全局.copy=全局.id;" + made))
        self.check(rule(made + "消除效果(全局.id);" + made))
        self.check(rule(self.HUD + self.EFFECT + "消除HUD文本(上一个文本ID);消除效果(最后创建的实体);"))

    def test_resource_cycle(self):
        def loop(body):
            return rule("While(真);" + body + WAIT + "End;")
        save = self.HUD + "事件玩家.HUD[0]=上一个文本ID;"
        self.check(loop(save), "resource-loop")
        for key in ("事件玩家.HUD", "首个(事件玩家.HUD)", "事件玩家.HUD[0]", "上一个文本ID"):
            self.check(loop(save + f"消除HUD文本({key});"))
        self.check(loop(self.EFFECT), "resource-loop")
        self.check(loop(self.EFFECT + self.SAVE), "resource-loop")
        self.check(loop(self.EFFECT + "修改全局变量(ids,添加至数组,最后创建的实体);"))
        self.check(loop(self.EFFECT + "全局.ids[全局.i]=最后创建的实体;"))
        self.check(loop(self.EFFECT + self.SAVE + "消除所有效果;"))
        self.check(loop("消除效果(全局.id);" + self.EFFECT + self.SAVE))
        self.check(rule(self.EFFECT + self.SAVE + WAIT + "循环;"), "resource-loop")
        self.check(rule("For 全局变量(i,0,1,1);" + self.EFFECT + self.SAVE + "End;"))
        self.check(rule("消除所有效果;", event="玩家离开比赛"), "resource-global")
        self.check(rule("消除所有效果;"))
        self.check(rule('小字体信息(事件玩家,自定义字符串("消除所有图标"));', event="玩家阵亡"))

    def test_rb8_to_rb10(self):
        for n, groups, count, risks in [(8, 43, 126, 1), (9, 26, 78, 13), (10, 16, 48, 12)]:
            with self.subTest(probe=n):
                stem = PROBES / f"RuntimeRB{n}"
                src = stem.with_suffix(".ow").read_text(encoding="utf8")
                log = stem.with_suffix(".log.txt").read_text(encoding="utf8")
                entries = logread.probe_window(logread.parse(log), src)
                rows, errors = logread.parse_expect_file(str(stem.with_suffix(".expect.tsv")))
                self.assertFalse(errors)
                self.assertEqual(len(entries), groups + 2)
                self.assertEqual(len({r["key"] for r in rows}), count)
                self.assertEqual(len(rows), count)
                for row in rows:
                    item, = logread.series(entries, row["key"])
                    self.assertEqual(logread.judge(row, item[1], 1)[0], "通过", row["key"])
                with self.assertRaises(ValueError):
                    logread.probe_window(entries[:-1], src)
                found = self.check(src, *(["chase-threshold"] * risks))
                if n == 10:
                    self.assertEqual({src.splitlines()[x["line"]-1].strip() for x in found
                                      if x["observer"] == "持续条件"}, {"全局.glide >= 50;"})
                    self.assertEqual(sum(x["observer"] == "跨规则等待" for x in found), 1)

if __name__ == "__main__":
    unittest.main()
