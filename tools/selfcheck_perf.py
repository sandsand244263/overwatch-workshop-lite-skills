"""perf 静态排查回归。只用手写的最小结构，不依赖私有语料。"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import core
import intake
import logread
import perf
import ws


RAY = "射线命中位置(A, B, C, D, 真)"
FRAME = "逐帧更新(" + RAY + ")"
WAIT = "等待(0.016, 无视条件);"
HUD = "创建HUD文本(A, B, C, D, 顶部, 0, E, F, G, 可见和字符串, 默认可见度);"


def rule(actions="", condition="", event="持续 - 全局", title="测试"):
    return f'规则("{title}"){{事件{{{event};}}条件{{{condition}}}动作{{{actions}}}}}'


def codes(text, all_items=False):
    return [h["code"] for h in perf.analyze(text, all_items)["findings"]]


class FlowTest(unittest.TestCase):
    def warnings(self, text):
        problems = []
        core.check_loop_missing_end(text, problems)
        return problems

    def test_nested_pairing(self):
        for kind in ("While", "For 全局变量", "For 玩家变量"):
            text = rule('\n"标签"\n  ' + kind + ' (A); If(B); Else If(C); Else; End;')
            problem, = self.warnings(text)
            self.assertEqual((problem[0], problem[1], problem[3]), (3, "warning", 3))
            self.assertIn(kind, problem[2])
        self.assertEqual(self.warnings(rule('If(A); While(B); If(C); End; End;')), [])

    def test_isolation_and_disabled(self):
        other = '禁用 ' + rule('While(真);') + rule('禁用 While(真); If(真);')
        self.assertFalse(self.warnings(other))
        text = rule('While(真); 禁用 End; /* End; */ 自定义字符串("End;");') + rule('End;')
        self.assertEqual(len(self.warnings(text)), 1)
        self.assertEqual(codes(text), [])
        self.assertEqual(codes(rule('While(真); If(A); End; End;')), ["spin"])

    def test_all_loop_openings(self):
        text = rule('\nWhile(\n 真);\nIf(A); End;\nFor 全局变量(i,0,1,1);')
        self.assertEqual([p[0] for p in self.warnings(text)], [2, 5])

    def test_append_coverage(self):
        def runtime(body):
            return any("添加至数组" in g["hits"] for g in ws._coverage("", rule(body))["gaps"])
        for action in ("修改全局变量(A, 添加至数组, 3)", "修改玩家变量(P, A, 添加至数组, 3)",
                       "在索引处修改全局变量(A, 0, 添加至数组, 3)",
                       "在索引处修改玩家变量(P, A, 0, 添加至数组, 3)", "全局.A=添加至数组(A,3)"):
            self.assertTrue(runtime(action + ";"))
        self.assertFalse(runtime('修改全局变量(A, 加, 3); /* 添加至数组(A,3) */'))

    def test_runtime_fixture(self):
        path = Path(__file__).parent / "probes/lab/runtime/RuntimeBatch.ow"
        src = path.read_text(encoding="utf8")
        rows, errors = logread.parse_expect_file(str(path.with_suffix(".expect.tsv")))
        self.assertFalse(errors)
        keys = [row["key"] for row in rows]
        self.assertEqual(len(set(keys)), 48)
        log = path.with_name("RB2.log.txt").read_text(encoding="utf8")
        entries = logread.probe_window(logread.parse(log), src)
        for row in rows:
            hits = logread.series(entries, row["key"])
            self.assertEqual(len(hits), 1, row["key"])
            self.assertEqual(row["want"]["kind"], "num")
            self.assertEqual(logread.judge(row, hits[0][1], 1)[0], "通过", row["key"])
        self.assertCountEqual(keys, [s.split("]")[0] for s in src.split('"[end ')[1:]])
        for key in keys:
            self.assertEqual(src.count(f'"[end {key}] {key}={{0}}"'), 1)
        self.assertFalse(self.warnings(src))
        for token in ("While(", "For ", "循环", "继续;", "中断;"):
            self.assertNotIn(token, src)
        self.assertFalse(codes(src))
        for tag in ("base", "end"):
            self.assertEqual(src.count(f'"[{tag}] probe=RB2"'), 1)

    def test_log_window(self):
        src = '"[base] probe=Batch1"'
        def window(*lines):
            return logread.probe_window(logread.parse("\n".join("[00:00:01] " + s for s in lines)), src)
        a, b = "[base] probe=Batch1", "[end] probe=Batch1"
        self.assertEqual(len(window(a, b, a, "n=1", b, "n=2")), 3)
        for lines in [(a,), (b,), (a, b, a), (a, "[end] probe=Batch2"),
                      (a, b, "[base] probe=Batch2", b)]:
            with self.assertRaises(ValueError):
                window(*lines)
        self.assertEqual(logread.probe_window([], '"[base] probe up"'), [])


class PerfTest(unittest.TestCase):
    def test_comments_strings_disabled(self):
        text = '/* While(真); End; */ 禁用 ' + rule("循环;")
        text += rule('禁用 循环; // While(真);\n自定义字符串("循环; }{");', title="循环;")
        self.assertEqual(perf.analyze(text)["rules"], 1)
        self.assertEqual(codes(text, True), [])

    def test_lines(self):
        text = '\n' + rule('\n"标签"\n开始镜头(A,\n' + FRAME + ',B,1);')
        hit, = perf.analyze(text)["findings"]
        self.assertEqual((hit["rule_line"], hit["line"], hit["rule"]), (2, 4, "测试"))

    def test_spin(self):
        for action in ["循环;", "While(真);End;", "If(A);While(真);End;End;"]:
            self.assertEqual(codes(rule(action)), ["spin"])

    def test_exits_and_waits(self):
        for body in ["等待直到(A, 1);", "If(A);中断;End;", "中止;", "调用子程序(A);", WAIT]:
            self.assertEqual(codes(rule("While(真);" + body + "End;")), [])
        self.assertEqual(codes(rule("中止; While(真); End;")), [])

    def test_inactive(self):
        for condition in ["0.000 == 假;", "真 != 真;", "2 == 3;"]:
            self.assertEqual(codes(rule("循环;", condition), True), [])
        text = rule("If(假);While(真);End;Else If(真);等待(1, 无视条件);Else;While(真);End;End;")
        self.assertEqual(codes(text, True), [])
        self.assertEqual(codes(rule("While(假);" + HUD + "End;"), True), [])

    def test_tamper_template_only(self):
        body = "While(真);End;"
        text = rule(body, "0.0002 == 假;", title="")
        self.assertEqual(codes(text), [])
        self.assertEqual(codes(text, True), ["template"])
        self.assertEqual(codes(rule(body, "0.0002 == 假;")), ["spin"])

    def test_initialization(self):
        self.assertEqual(codes(rule(HUD), True), [])
        finite = rule("For 全局变量(A,0,8,1);" + HUD + "End;")
        self.assertEqual(codes(finite), [])
        self.assertEqual(codes(finite, True), ["object"])

    def test_fast_loop(self):
        body = HUD + "记入查看器(A);生成机器人(A);全局.A = 已排序的数组(A, B);" + RAY + ";"
        for s in ["While(真);" + WAIT + body + "End;", WAIT + body + "循环;"]:
            self.assertEqual(codes(rule(s)), ["object", "log", "bot", "array", "ray"])
            self.assertEqual(perf.analyze(rule(s))["findings"][0]["loop"]["wait_seconds"], 0.016)

    def test_uncertain_frequency(self):
        for body in [WAIT + WAIT, "等待(1, 无视条件);", "等待(A, 无视条件);",
                     "If(A);" + WAIT + "End;", WAIT + "根据条件中止(A);"]:
            text = rule("While(真);" + body + HUD + "End;")
            self.assertEqual(codes(text), [])
            self.assertEqual(codes(text, True), ["object"])
        self.assertEqual(codes(rule(WAIT + "If(A);" + HUD + "End;循环;")), [])

    def test_ray_context(self):
        self.assertEqual(codes(rule(condition=RAY + " != 空;")), ["ray"])
        self.assertEqual(codes(rule(condition=RAY + " != 空;", event="玩家阵亡")), [])
        self.assertEqual(codes(rule("全局.A = " + FRAME + ";")), [])
        self.assertEqual(codes(rule("全局.A = " + FRAME + ";"), True), ["frame-review"])
        self.assertEqual(codes(rule("开始镜头(A, 逐帧更新(B), " + RAY + ", 1);")), [])

    def test_reevaluation_slot(self):
        display = "创建图标(A," + FRAME + ",B,{},C,真);"
        self.assertEqual(codes(rule(display.format("可见和位置"))), ["frame-ray"])
        self.assertEqual(codes(rule(display.format("可见和颜色"))), [])
        self.assertEqual(codes(rule("开始镜头(A, B," + FRAME + ", 1);")), ["frame-ray"])

    def test_units(self):
        for expr in ["服务器负载 * (100 / 255)", "服务器负载平均值 / 255 * 100"]:
            self.assertEqual(codes(rule("全局.A = " + expr + ";")), ["load-scale"])
        self.assertEqual(codes(rule("全局.A = 服务器负载峰值;")), [])

    def test_intake(self):
        self.assertEqual(intake.classify("帮我看看这个模式的服务器负载")[0]["key"], "性能排查")
        self.assertEqual(intake.classify("元素上限")[0]["key"], "元素快超了")

    def test_cli(self):
        ws = Path(__file__).with_name("ws.py")
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "测试.ow"
            f.write_text(rule("循环;") + rule("开始调整玩家大小(A, B, C);"), encoding="gbk")
            cmd = [sys.executable, str(ws), "perf", "--json", str(f)]
            opts = dict(capture_output=True, encoding="utf-8", env=dict(os.environ, PYTHONUTF8="1"))
            result = subprocess.run(cmd, **opts)
            self.assertEqual(result.returncode, 0, result.stderr)
            item, = json.loads(result.stdout)
            self.assertEqual((item["priority"], item["review"], len(item["findings"])), (1, 1, 1))
            result = subprocess.run(cmd[:-1] + ["--all", str(f), str(f) + ".missing"], **opts)
            self.assertEqual(result.returncode, 1, result.stderr)
            good, bad = json.loads(result.stdout)
            self.assertEqual([h["code"] for h in good["findings"]], ["spin", "scale"])
            self.assertIn("error", bad)


FILT = "已过滤的数组(全局.列表, 当前数组元素 <= 全局.上限)"
MAPPED = "映射的数组(事件玩家.列表, 当前数组元素 + 全局.偏移)"
SORTED = "已排序的数组(全局.列表, 当前数组元素)"


def array_hits(actions, all_items=True):
    return [h for h in perf.analyze(rule(actions), all_items)["findings"] if "cache" in h]


class ArrayPerfTest(unittest.TestCase):
    def test_measured_batch(self):
        for op, expr in zip(("过滤", "映射", "排序"), (FILT, MAPPED, SORTED)):
            batch = "While(全局.阶段 == 2);" + ("全局.结果 = " + expr + ";") * 16 + WAIT + "End;"
            report = perf.analyze(rule(batch), True)
            h, = report["findings"]
            self.assertEqual((h["operation"], h["cache"], h["occurrences"]), (op, "per-pass", 16))
            self.assertEqual(h["reuse_groups"], [list(range(16))])
            self.assertEqual(report["priority"], 1)

    def test_already_cached(self):
        for compute in ["全局.缓存 = " + FILT + ";",
                        "If(全局.变动);全局.缓存 = " + FILT + ";End;"]:
            batch = "While(全局.阶段 == 1);" + compute + "全局.结果 = 全局.缓存;" * 16 + WAIT + "End;"
            self.assertEqual(array_hits(batch), [])

    def test_same_statement_and_positions(self):
        text = '全局.A = 数组(' + SORTED + ',\n  ' + SORTED + ');'
        h, = array_hits(text)
        self.assertEqual(h["cache"], "per-pass")
        self.assertEqual([(x["line"], x["column"]) for x in h["locations"]][1], (2, 3))
        self.assertEqual(h["dependencies"], ["全局.列表"])

    def test_comments_strings_and_disabled(self):
        a = '已过滤的数组(全局.A, 当前数组元素 == 自定义字符串("甲"))'
        b = a.replace("甲", "乙")
        self.assertEqual(array_hits(f"全局.X = {a};全局.Y = {b};"), [])
        self.assertEqual(array_hits(f'全局.X = {FILT}; 禁用 全局.Y = {FILT}; /*{FILT}*/ 记入查看器("{FILT}");'), [])
        h, = array_hits(f"全局.X={FILT};全局.Y=" + FILT.replace("全局.", "全局 /*注*/ . ") + ";")
        self.assertEqual(h["dependencies"], ["全局.上限", "全局.列表"])

    def test_invalidation(self):
        for barrier in ["全局.上限 += 1;", "全局.列表[0] = 2;", "设置全局变量(列表, 空数组);",
                        "修改全局变量(上限, 加, 1);", "调用子程序(A);", WAIT, "等待直到(A,1);",
                        "If(真);End;", "根据条件跳过(A, 1);", "开始规则(A, 重新开始规则);"]:
            code = f"全局.A = {FILT};{barrier}全局.B = {FILT};"
            self.assertEqual(array_hits(code, False), [], barrier)
        self.assertEqual(array_hits(f"全局.列表={FILT};全局.B={FILT};", False), [])
        self.assertEqual(array_hits(f"事件玩家.列表={MAPPED};全局.B={MAPPED};", False), [])

    def test_disjoint_segments(self):
        action = "全局.结果=" + FILT + ";"
        h, = array_hits(action + "全局.其他 = 2;" + action + WAIT + action * 2 + "全局.上限=0;" + action)
        self.assertEqual(h["reuse_groups"], [[0, 1], [2, 3]])
        self.assertIn("依赖被写入", h["barriers"])

    def test_player_scope(self):
        h, = array_hits(f"设置玩家变量(事件玩家, X, {MAPPED});事件玩家.Y = {MAPPED};")
        self.assertEqual(h["dependencies"], ["事件玩家.列表", "全局.偏移"])
        self.assertFalse(array_hits(f"全局.X={MAPPED};设置玩家变量(事件玩家, 列表, A);全局.Y={MAPPED};", False))

    def test_unsafe_state(self):
        for expr in ["随机整数(0, 1)", "总计消耗时间", "所选位置(事件玩家)", "本地玩家.A",
                     "当前数组元素.A", "逐帧更新(全局.A)", "未知函数(全局.A)", "服务器负载"]:
            call = f"映射的数组(全局.A, {expr})"
            h, = array_hits(f"全局.X={call};全局.Y={call};")
            self.assertEqual((h["cache"], h["level"]), ("review", "按需复核"), expr)

    def test_context_and_guards(self):
        for text in [f"If(A);全局.X={FILT};Else;全局.Y={FILT};End;",
                     f"全局.X=A ? {FILT} : {FILT};",
                     f"全局.X=单次赋值({FILT});全局.Y={FILT};",
                     f"创建图标(A, {FILT}, B, 位置, C, 真);" * 2,
                     f"全局.X = 映射的数组(全局.A, 数组({FILT}, {FILT}));"]:
            self.assertEqual(array_hits(text, False), [])
            self.assertEqual(array_hits(text)[0]["cache"], "review")
        self.assertEqual(array_hits(f"If(假);全局.X={FILT};End;全局.Y={FILT};"), [])

    def test_nested_calls(self):
        text = f"全局.X = 已排序的数组({FILT}, 当前数组元素);全局.Y = 映射的数组({FILT}, 当前数组元素);"
        h, = array_hits(text)
        self.assertEqual((h["operation"], h["cache"]), ("过滤", "per-pass"))

    def test_unequal_predicates_and_scopes(self):
        for other in (FILT.replace("<=", "<"), FILT.replace("全局.列表", "事件玩家.列表"),
                      FILT.replace("上限", "下限"), FILT.replace("列表", "列表[1]")):
            self.assertEqual(array_hits(f"全局.X={FILT};全局.Y={other};"), [])
        self.assertEqual(codes(rule("全局.X=" + FILT + ";") * 2, True), [])

    def test_constant_invariant(self):
        literal = "已排序的数组(数组(3,1,2), 当前数组元素)"
        h, = array_hits(f"While(全局.开关);全局.X={literal};{WAIT}End;")
        self.assertEqual((h["code"], h["cache"]), ("array-invariant", "constant"))
        self.assertEqual(array_hits(f"全局.X = {literal};"), [])

    def test_skip_over_abort(self):
        src = "根据条件跳过(全局.X,1);中止;" + f"全局.X={SORTED};" * 2
        h, = array_hits(src)
        self.assertEqual(h["cache"], "review")
        self.assertEqual(array_hits(src.split(";", 1)[1]), [])

    def test_condition_is_not_action(self):
        data = perf.analyze(rule(f"全局.A={FILT};", f"数量({FILT}) > 1;"), True)
        h, = [x for x in data["findings"] if "cache" in x]
        self.assertEqual(h["cache"], "review")
        self.assertEqual([l["section"] for l in h["locations"]], ["条件", "动作"])


    def test_short_skip_does_not_disable_later_abort(self):
        self.assertEqual(array_hits("跳过(1);全局.X=0;中止;" + f"全局.X={FILT};" * 2), [])

    def test_constant_finite_for(self):
        code = "For 全局变量(I,0,1,1);全局.X=映射的数组(数组(1,2),当前数组元素);End;"
        self.assertEqual(array_hits(code), [])

    def test_combined_predicate(self):
        expr = FILT.replace(" <= ", " > 0 && 当前数组元素 <= ")
        h, = array_hits(f"全局.X={expr};全局.Y={expr};")
        self.assertEqual(h["cache"], "per-pass")
        self.assertEqual(intake.classify("请检查重复排序和数组缓存")[0]["key"], "性能排查")

    def test_cli_metadata(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "perf.ow"
            f.write_text(rule(f"全局.X={FILT};全局.Y={FILT};"), encoding="utf-8")
            result = subprocess.run([sys.executable, str(Path(__file__).with_name("ws.py")),
                                     "perf", "--json", str(f)], check=True, capture_output=True,
                                    encoding="utf-8", env=dict(os.environ, PYTHONUTF8="1"))
            h, = json.loads(result.stdout)[0]["findings"]
            self.assertEqual((h["code"], h["occurrences"]), ("array-repeat", 2))
            self.assertEqual(h["reuse_groups"], [[0, 1]])
            self.assertEqual([l["column"] for l in h["locations"]],
                             [m.start() + 1 for m in perf.ARRAY.finditer(f.read_text(encoding="utf-8"))])


if __name__ == "__main__":
    unittest.main()
