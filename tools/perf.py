"""中文工坊性能排查。只报告静态证据，不推算 CPU，不改变 check 的结论。"""
import json
import os
import re
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, field

import core
import perf_arrays


@dataclass
class Statement:
    line: int
    text: str
    raw: str = ""
    column: int = 1


@dataclass
class Rule:
    line: int
    name: str
    event: str = ""
    conditions: list = field(default_factory=list)
    actions: list = field(default_factory=list)


RULE = re.compile(r'(禁用\s*)?规则\s*\(\s*("[^"]*")\s*\)\s*$')
LABEL = re.compile(r'^\s*(?:"\s*"\s*)*')
OPEN = re.compile(r'^(If|While|For\s+(?:全局变量|玩家变量))\s*\(')
BACK = re.compile(r'^(?:循环$|根据条件循环\s*\(|如条件为[“”](?:真|假)[“”]则循环$)')
RAY = re.compile(r'射线命中(?:玩家|位置|法线)\s*\(')
DISPLAY = re.compile(r'^创建(?:进度条)?(?:HUD文本|地图文本|图标|效果|光束效果|弹道效果)\s*\(')
ARRAY = perf_arrays.CALL
BOT = re.compile(r'^(?:生成|移除)机器人\s*\(')
SCALE = re.compile(r'服务器负载(?:平均值|峰值)?\s*(?:\*\s*\(?\s*100(?:\.0+)?\s*/\s*255(?:\.0+)?'
                   r'|/\s*255(?:\.0+)?\s*\)?\s*\*\s*100(?:\.0+)?)(?![\d.])')
WAIT = re.compile(r'^等待\s*\(\s*(\d+(?:\.\d+)?|\.\d+)\s*,')
EXIT = re.compile(r'^(?:中断|中止|根据条件中止|如条件为.*?则中止|跳过|根据条件跳过|调用子程序|继续)')
FAST_SECONDS = 0.05  # 排查门槛，不是游戏的负载上限


def _rules(text):
    """借用 Lite 的等长遮罩，按大括号和分号定位，兼容折行和同一行多条动作。"""
    masked = core.mask_text(text)
    breaks = [i for i, c in enumerate(text) if c == "\n"]
    rules, frames = [], []
    start = 0
    rule = None
    for token in re.finditer(r'[{};]', masked):
        segment = masked[start:token.start()]
        offset = start
        start = token.end()
        if token[0] == '{':
            match = RULE.search(segment) if not frames else None
            if match:
                frames.append("规则")
                if not match[1]:
                    a, b = match.span(2)
                    title = " ".join(text[offset+a+1:offset+b-1].split())
                    rule = Rule(bisect_right(breaks, offset + match.start()) + 1, title)
                    rules.append(rule)
            else:
                frames.append(segment.strip())
        elif token[0] == '}':
            if frames:
                frames.pop()
            if not frames:
                rule = None
        elif rule and len(frames) == 2:
            skip = LABEL.match(segment).end()
            code = segment[skip:].strip()
            if not code or re.match(r"禁用\s+", code):
                continue
            if frames[-1] == "事件" and not rule.event:
                rule.event = code
            elif frames[-1] in ("条件", "动作"):
                target = rule.conditions if frames[-1] == "条件" else rule.actions
                pos = offset + skip
                target.append(Statement(bisect_right(breaks, pos) + 1, code,
                                        text[pos:pos + len(code)], pos - text.rfind("\n", 0, pos)))
    return rules


# 只对明确的常量分支剪枝。0.000 == 假 是历史模板占位写法（docs/pitfalls.md #28）。
def _false(code):
    if re.fullmatch(r'(?:假|0\.0+\s*==\s*假)', code):
        return True
    match = re.fullmatch(r'(真|假|\d+)\s*(==|!=)\s*(真|假|\d+)', code)
    if not match or match[1].isdigit() != match[3].isdigit():
        return False
    a, op, b = match.groups()
    if a.isdigit():
        a, b = a.lstrip("0"), b.lstrip("0")
    return (a == b) == (op == "!=")


def _live(actions):
    """保留配对标记，排除显然不会执行的分支，不猜测变量在实机的取值。"""
    stack = []
    hidden = False
    # 跳转可能绕过后面的中止/循环。目标未知时保留后续动作供复核。
    skip_until = -1
    for index, stmt in enumerate(actions):
        s = stmt.text
        opening = OPEN.match(s)
        if opening:
            if not hidden:
                yield stmt
            test = s[s.index("(")+1:-1].strip()
            stack.append((hidden, opening[1], test == "真"))
            hidden = hidden or _false(test)
        elif stack and stack[-1][1] == "If" and re.match(r'^Else(?:\s+If\s*\(|$)', s):
            parent, kind, taken = stack[-1]
            test = s[s.index("(")+1:-1].strip() if "(" in s else "真"
            if not parent:
                yield stmt
            hidden = parent or taken or _false(test)
            stack[-1] = (parent, kind, taken or test == "真")
        elif s == "End" and stack:
            hidden = stack.pop()[0]
            if not hidden:
                yield stmt
        elif not hidden:
            yield stmt
            if re.match(r'^(?:根据条件)?跳过\s*\(', s):
                args = core.split_args(s[s.index("(")+1:-1])
                count = args[-1].strip() if args else ""
                distance = int(count) if re.fullmatch(r'[0-9]{1,6}', count) else len(actions)
                skip_until = max(skip_until, index + distance)
            if index > skip_until and stack and s in ("中止", "中断", "继续"):
                hidden = True
            if index > skip_until and not stack and s in ("中止", "循环"):
                return


# 只对重新赋值选项包含对应参数的显示动作提升优先级。下标从 0 开始。
# 其余动作（尤其赋值语句）没有持续重算的充分证据。
REEVAL = {
    "创建效果": (5, {0: "可见", 2: "颜色", 3: "位置", 4: "半径"}),
    "创建光束效果": (5, {0: "可见", 2: "位置", 3: "位置", 4: "颜色"}),
    "创建图标": (3, {0: "可见", 1: "位置", 4: "颜色"}),
    "创建地图文本": (5, {0: "可见", 1: "字符串", 2: "位置", 6: "颜色"}),
    "创建HUD文本": (9, {0: "可见", 1: "字符串", 2: "字符串", 3: "字符串", 5: "排序", 6: "颜色", 7: "颜色", 8: "颜色"}),
    "创建进度条HUD文本": (7, {0: "可见", 1: "值", 5: "颜色", 6: "颜色"}),
    "创建进度条地图文本": (8, {0: "可见", 1: "值", 3: "位置", 6: "颜色", 7: "颜色"}),
    "创建弹道效果": (6, {0: "可见", 2: "友善", 3: "位置", 4: "方向", 5: "大小"}),
}


def _dynamic(code, predicate):
    if "(" not in code or not code.endswith(")"):
        return False
    name, body = code.split("(", 1)
    args = core.split_args(body[:-1])
    if name.strip() == "开始镜头":
        return any(predicate(arg) for arg in args[1:3])
    slot, params = REEVAL.get(name.strip(), (0, {}))
    return slot < len(args) and any(i < len(args) and word in args[slot] and predicate(args[i])
                                    for i, word in params.items())


def _structure(actions):
    """配对 End。分支内的等待不代表每轮都会等，保留上下文供人工复查。"""
    stack, spans, conditional = [], [], []
    for i, stmt in enumerate(actions):
        s = stmt.text
        conditional.append(any(kind == "If" for kind, _ in stack))
        match = OPEN.match(s)
        if match:
            stack.append((match[1], i))
        elif s == "End" and stack:
            kind, first = stack.pop()
            if kind != "If":
                spans.append((first, i, kind))
        elif BACK.match(s):
            spans.append((0, i, "回到开头"))
    return spans, conditional


def _loops(actions):
    spans, conditional = _structure(actions)
    enclosing = {}
    spins = []
    for first, last, kind in spans:
        body = actions[first:last+1]
        if kind == "While" and _false(body[0].text.split("(", 1)[1][:-1].strip()):
            continue
        waits = [i for i in range(first, last+1)
                 if re.match(r'^等待(?:直到)?\s*\(', actions[i].text)]
        exits = any(EXIT.match(a.text) for a in body)
        unconditional = (kind == "While" and re.fullmatch(r'While\s*\(\s*真\s*\)', body[0].text)
                         or kind == "回到开头" and body[-1].text == "循环" and not conditional[last])
        if unconditional and not waits and not exits and not any(
                BACK.match(a.text) for a in body[:-1]):
            spins.append(body[0] if kind == "While" else body[-1])
        wait = WAIT.match(actions[waits[0]].text) if len(waits) == 1 else None
        seconds = float(wait[1]) if wait else None
        # 不把有限 For、条件等待、多个等待、子程序或条件退出当成确定的高频循环。
        fast = bool(unconditional and not exits and wait and not conditional[waits[0]]
                    and seconds <= FAST_SECONDS and not any(re.match(r"^(While|For|循环|根据条件循环)", a.text)
                                                for a in body[1:-1]))
        info = {"line": body[0].line, "end_line": body[-1].line,
                "kind": kind, "wait_seconds": seconds}
        for i in range(first, last+1):
            if i not in enclosing:
                enclosing[i] = (info, fast and not conditional[i])
    return enclosing, spins


def _frame_ray(code):
    """只认逐帧更新的实参内含射线，排除同一语句中互不相干的参数。"""
    depth = 0
    frame_depths = []
    for t in re.finditer(r'逐帧更新\s*\(|射线命中(?:玩家|位置|法线)\s*\(|[()]', code):
        if t[0] == ")":
            if frame_depths and frame_depths[-1] == depth:
                frame_depths.pop()
            depth -= 1
        else:
            depth += 1
            if t[0].startswith("逐帧更新"):
                frame_depths.append(depth)
            elif frame_depths and t[0].startswith("射线"):
                return True
    return False


def _tamper_template(rule):
    # obf_parts._tamper_rule 与旧版混淆探针。只识别整个模板，不外推数值和布尔值的比较规则。
    return (not rule.name and rule.event == "持续 - 全局" and len(rule.conditions) == 1
            and re.fullmatch(r"0\.000[1-9]\s*==\s*假", rule.conditions[0].text)
            and len(rule.actions) == 2 and re.fullmatch(r"While\s*\(\s*真\s*\)", rule.actions[0].text)
            and rule.actions[1].text == "End")


def analyze(text, include_all=False):
    rules = _rules(text)
    findings = []
    counts = Counter()
    for rule in rules:
        if any(_false(s.text) for s in rule.conditions):
            counts["常量拦截"] += 1
            continue
        template = _tamper_template(rule)
        rule.actions = list(_live(rule.actions))
        loops, spins = _loops(rule.actions)

        def add(stmt, key, reason, advice, priority=True, loop=None, **details):
            level = "优先排查" if priority else "按需复核"
            counts[level] += 1
            if priority or include_all:
                findings.append(dict(code=key, level=level, rule=rule.name, rule_line=rule.line,
                                     event=rule.event, line=stmt.line, loop=loop,
                                     reason=reason, advice=advice, **details))

        reused = perf_arrays.analyze_rule(rule, loops, add)
        for stmt in spins:
            if template:
                add(stmt, "template", "空循环符合混淆工具生成的保护规则结构",
                    "请核对模板条件，勿仅凭空循环判定运行期开销。", False)
                continue
            add(stmt, "spin", "若执行到此循环，循环体内未见等待或退出路径",
                "检查退出条件和每条分支的推进逻辑，必要时分帧执行。")
        for cond, items in ((True, rule.conditions), (False, rule.actions)):
            for i, stmt in enumerate(items):
                s = stmt.text
                loop, fast = (None, False) if cond else loops.get(i, (None, False))
                if SCALE.search(s):
                    add(stmt, "load-scale", "负载读数被按 100/255 缩放",
                        "诊断时保留原始百分比。如需自定义刻度，请明确标注。")
                rays = len(RAY.findall(s))
                display = DISPLAY.match(s)
                if rays:
                    frame = _frame_ray(s)
                    if frame and (cond or _dynamic(s, _frame_ray)):
                        add(stmt, "frame-ray", "逐帧更新的参数中含射线查询",
                            "确认是否需要逐帧重算，显示用途同时观察客户端帧率。", loop=loop)
                    elif fast or (cond and rule.event.startswith("持续")):
                        add(stmt, "ray", "短等待循环内有射线查询" if fast else "持续规则的条件含射线查询",
                            "先用便宜的状态条件筛选。只复用同一时刻、输入与返回类型相同的查询。", loop=loop)
                    elif frame:
                        add(stmt, "frame-review", "逐帧更新包裹射线，未确认参数会持续重算",
                            "先检查重新赋值选项和调用时机。一次赋值不能据此判为逐帧执行。", False, loop)
                    elif rays > 1 or loop:
                        add(stmt, "ray-review", f"同一语句含 {rays} 次射线调用" if rays > 1 else "循环内有射线查询",
                            "核对执行频率和查询参数，不同目标或返回类型应分别计算。", False, loop)
                if loop and BOT.match(s):
                    add(stmt, "bot", "循环内生成或移除机器人",
                        "核对单次批量和触发频率，非关键初始化可分批执行。", fast, loop)
                if loop and display:
                    add(stmt, "object", "循环内创建显示对象",
                        "确认对象寿命和清理路径。只变内容时可测试重算，避免反复创建。", fast, loop)
                if loop and s.startswith("记入查看器"):
                    add(stmt, "log", "循环内写查看器日志",
                        "调试时保留必要采样，发布前比较减少记录后的表现。", fast, loop)
                if (cond or i not in reused) and ARRAY.search(s) and (loop or (cond and rule.event.startswith("持续"))
                                        or (display and _dynamic(s, ARRAY.search))):
                    add(stmt, "array", "显示、条件或重复计算中有数组过滤、映射或排序",
                        "检查数组长度和更新条件，必要时缓存可共享的计算结果。", fast, loop)
                if s.startswith("开始调整玩家大小"):
                    add(stmt, "scale", "调整体形可能改变复杂地形中的碰撞开销",
                        "对比正常倍率和大倍率下的负载，保留玩法所需的碰撞。", False, loop)
    findings.sort(key=lambda x: (x["level"] != "优先排查", x["line"]))
    return dict(rules=len(rules), skipped=counts["常量拦截"], priority=counts["优先排查"], review=counts["按需复核"],
                findings=findings)


def run(args):
    reports = []
    for path in args.files:
        try:
            text, _ = core.read_text(path)
            result = analyze(text, args.all)
            reports.append(dict(file=path, **result))
        except (OSError, UnicodeError) as e:
            reports.append(dict(file=path, error="无法读取文件：%s" % e))
    if args.json:
        print(json.dumps(reports, ensure_ascii=False, indent=2))
    else:
        print("静态性能排查 · 实际开销请对照游戏的服务器负载、2 秒平均值和峰值。")
        for report in reports:
            name = os.path.basename(report["file"])
            if "error" in report:
                print("[%s] %s" % (name, report["error"]))
                continue
            print("%s  启用规则 %d 条，优先排查 %d 项，按需复核 %d 项" %
                  (name, report["rules"], report["priority"], report["review"]))
            if report["skipped"]:
                print("  已跳过 %d 条常量条件不成立或模板占位的规则。" % report["skipped"])
            if not report["rules"]:
                print("  没有识别到启用的中文规则。请检查文件格式。")
            for hit in report["findings"]:
                loop = hit["loop"]
                extra = ""
                if loop:
                    extra = "（%s，第 %d–%d 行" % (loop["kind"], loop["line"], loop["end_line"])
                    if loop["wait_seconds"] is not None:
                        extra += "，含等待 %g 秒" % loop["wait_seconds"]
                    extra += "）"
                print("  [%s] 第 %d 行「%s」%s%s" %
                      (hit["level"], hit.get("call_line", hit["line"]), hit["rule"], hit["reason"], extra))
                if hit.get("cache") == "review":
                    where = hit["locations"]
                    extra_sites = "、".join("%s:%s" % (p["line"], p["column"]) for p in where[:6])
                    print("    行:列 " + extra_sites + (" 等" if len(where) > 6 else ""))
                print("    " + hit["advice"])
            if not args.all and report["review"]:
                print("  加 --all 查看按需复核项。")
    return int(any("error" in r for r in reports))
