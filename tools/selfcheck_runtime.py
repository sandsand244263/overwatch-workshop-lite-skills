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


if __name__ == "__main__":
    unittest.main()
