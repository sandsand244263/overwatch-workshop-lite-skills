"""静态复核数组边界、等待重入和规则顺序。无执行、无源码改写。"""
import json
import os
import re
from collections import defaultdict

import core
import perf
from runtime_chase import index_chases, check_chases
from runtime_resources import check_resources
from workshop_flow import parse_rules
from runtime_vars import BARRIER, BRANCH, MAX_ITEMS, REF, call, integer, slot, var, write
from runtime_paths import CallGraph, PathState

EFFECT = re.compile(r'^(?:创建|生成机器人|修改(?:队伍|玩家)分数|伤害\(|治疗\(|开始持续(?:伤害|治疗))')


def size(s, known, depth=0):
    """只推导直线代码内的数组长度。None 表示未知，不把普通值默认算作数组。"""
    if depth > 16:
        return None
    if s == "空数组":
        return 0
    if var(s):
        return known.get(var(s))
    name, args = call(s)
    if name == "数组" and all(re.fullmatch(r'-?\d+(?:\.\d+)?|真|假', arg) for arg in args):
        return len(args) if len(args) <= MAX_ITEMS else None
    if name == "数组分割" and len(args) == 3:
        n = size(args[0], known, depth + 1)
        a, length = map(integer, args[1:])
        if None not in (n, a, length) and 0 <= a <= n and length >= 0:
            return min(length, n - a)
    if name == "添加至数组" and len(args) == 2:
        return appended(*args, known, depth + 1)[0]
    return None


def appended(base, item, known, depth=0):
    n = size(base, known, depth)
    scalar = bool(re.fullmatch(r'-?\d+(?:\.\d+)?|真|假', item))
    count = 1 if scalar else size(item, known, depth)
    target = n + count if None not in (n, count) else None
    # 批量到 1000 和 999 项追加单值不同。边界操作后不再假设目标长度成立。
    risky = target is not None and count and target >= MAX_ITEMS + int(scalar)
    return (None if risky else target), n, count, scalar


def check_array(stmt, w, known, previous, emit, idx):
    if not w:
        return None
    dest = w.dest
    if w.index:
        if previous and previous[0] == dest and re.sub(r"\s+", "", w.index) == f"数量({dest})-1":
            emit(stmt, "array-tail", f"{dest} 追加后直接按数量减一写入",
                 "追加前保存数量，确认数量增加后再写末项。", variable=dest, append_line=previous[1])
        before = known.pop(dest, None)
        if before is not None and idx is not None and 0 <= idx < MAX_ITEMS and w.op == "=":
            known[dest] = max(before, idx + 1)
        return None
    name, args = call(w.rhs)
    if w.op == "添加至数组":
        args = [dest, w.rhs]
    elif not (w.op == "=" and name == "添加至数组" and len(args) == 2):
        n = size(w.rhs, known) if w.op == "=" else None
        if n is None:
            known.pop(dest, None)
        else:
            known[dest] = n
        return None
    after, before, count, scalar = appended(*args, known)
    if before is not None and count and after is None:
        how = "单值" if scalar else "批量"
        emit(stmt, "array-capacity", f"{dest} 的{how}追加目标为 {before} + {count} = {before + count} 项，可能未生效",
             "先核对容量并比较追加前后的数量。批量目标恰好 1000 项也要复核。", True,
             variable=dest, before=before, added=count, scalar=scalar)
    if after is None:
        known.pop(dest, None)
    else:
        known[dest] = after
    return (dest, stmt.line) if after is None or not count else None


def reads(code):
    """只比较第一层下标，动态位置保留为未知。"""
    for m in REF.finditer(code):
        if m[1] == "全局":
            suffix = re.match(r'\s*\[\s*([^\]]+)\]', code[m.end():])
            yield "全局." + m[2], slot(suffix[1].strip()) if suffix else None
    for name in re.findall(r'(?<!\w)全局变量\s*\(\s*(\w+)\s*\)', code):
        yield "全局." + name, None


def wait_mode(code):
    if not code.startswith("等待"):
        return None
    name, args = call(code)
    if name != "等待":
        return None
    return args[1] if len(args) == 2 else "无视条件"


def noop(w):
    if w.op == "=" and not w.index:
        return var(w.rhs) == w.dest
    if w.op in ("+=", "-=", "加", "减"):
        return integer(w.rhs) == 0
    if w.op in ("*=", "/=", "乘", "除"):
        return integer(w.rhs) == 1
    return w.op == "添加至数组" and w.rhs == "空数组"


def delta(w):
    if not w or w.op not in ("+=", "-=", "加", "减"):
        return None
    n = integer(w.rhs)
    if n is not None:
        return n if w.op in ("+=", "加") else -n


def repeatable(s, w):
    if EFFECT.match(s):
        return s.split("(", 1)[0].strip()
    if w and not noop(w):
        if w.op in ("+=", "-=", "*=", "/=", "加", "减", "乘", "除", "添加至数组"):
            return w.dest
        if w.op == "=" and any(".".join(m.groups()) == w.dest for m in REF.finditer(w.rhs)):
            if re.search(r'[+\-*/]|添加至数组\s*\(', w.rhs):
                return w.dest
    return None


def constant(s):
    return s == "真" or bool(re.fullmatch(r'(?:真|假|-?\d+(?:\.\d+)?)\s*(?:==|!=|<=|>=|<|>)\s*(?:真|假|-?\d+(?:\.\d+)?)', s))


def analyze(text, include_all=False):
    masked = core.mask_text(text)
    rules = parse_rules(text, masked)
    active, readers, writers = [], defaultdict(list), defaultdict(set)
    for i, r in enumerate(rules):
        if any(perf._false(c.text) for c in r.conditions) or perf._tamper_template(r):
            continue
        actions = [(s, write(s.text)) for s in perf._live(r.actions)]
        active.append((i, r, actions))
        if r.event == "持续 - 全局":
            for c in r.conditions:
                for key, pos in dict.fromkeys(reads(c.text)):
                    readers[key].append((i, r, c, pos))
        for stmt, w in actions:
            if w:
                writers[w.dest].add(i)
            other = re.match(r'(?:For\s+全局变量|持续追踪全局变量|追踪全局变量频率)\s*\(\s*(\w+)', stmt.text)
            if other:
                writers["全局." + other[1]].add(-1)

    graph = CallGraph(active, masked)
    chase_index = index_chases(active)
    findings = []
    for i, rule, actions in active:
        def emit(stmt, code, reason, advice, priority=False, **info):
            findings.append(dict(code=code, priority=priority, rule=rule.name, rule_line=rule.line,
                                 event=rule.event, line=stmt.line, column=stmt.column,
                                 reason=reason, advice=advice, **info))

        check_chases(chase_index, i, rule, actions, emit)
        check_resources(rule, actions, emit)
        path = PathState(graph, rule, emit)
        ongoing = rule.event in ("持续 - 全局", "持续 - 每名玩家")
        flip = ongoing and any(not constant(c.text) for c in rule.conditions)
        known, effects, branches = {}, [], []
        previous = wait = None
        pending = {}

        def report_order():
            for (key, index), (assignment, delay, nested) in pending.items():
                uses = []
                seen = set()
                for j, r, c, pos in readers[key]:
                    if j == i or (j, c.line, c.column) in seen:
                        continue
                    if index == "?" or (index is not None and index != pos):
                        continue
                    seen.add((j, c.line, c.column))
                    uses.append(dict(rule=r.name, rule_line=r.line, line=c.line, column=c.column,
                                     position="before" if j < i else "after"))
                if not uses:
                    continue
                earlier = sum(u["position"] == "before" for u in uses)
                # 无等待时只报前后读者同时存在的夹写结构，减少常规初始化噪声。
                if delay is None and not 0 < earlier < len(uses):
                    continue
                dest = key if index is None else f"{key}[{index}]"
                prefix = "等待直到恢复后" if delay and delay.text.startswith("等待直到") else "等待后"
                label = (prefix if delay else "") + f"写入 {dest}，前置读取条件 {earlier} 处，后置 {len(uses)-earlier} 处"
                emit(assignment, "rule-order", label,
                     "核对条件翻转与读写顺序。需要同步时显式确认完成，避免假设所有读者同一步触发。",
                     variable=key, index=index, wait_line=delay.line if delay else None,
                     readers=uses, conditional=nested, writer_rules=len(writers[key]))

        for stmt, w in actions:
            s = stmt.text
            resolved = path.advance(stmt, w, known)
            mode = wait_mode(s)
            if mode or s.startswith("等待直到"):
                report_order()
                pending.clear()
                if flip and mode in ("当为“假”时中止", "当为“真”时重新开始") and effects:
                    restart = mode == "当为“真”时重新开始"
                    code = "wait-restart" if restart else "wait-abort"
                    first = effects[0]
                    changes = {(e["target"], e["delta"]) for e in effects if e.get("delta")}
                    paired = any((k, -n) in changes for k, n in changes)
                    note = "。存在反向增减，核对分支是否抵消" if paired else ""
                    if first["conditional"]:
                        note += "。先确认所在分支或循环会执行"
                    emit(stmt, code, f"{mode}，再次进入可能重复第 {first['line']} 行的 {first['target']} 等操作" + note,
                         "核对变假再恢复的路径。将只应执行一次的动作移到确认完成后，或用独立状态防重。",
                         effects=list(effects), mode=mode, opposite_changes=paired)
                wait = stmt
                previous = None
                known = {k: n for k, n in known.items()
                         if rule.event == "持续 - 全局" and k.startswith("全局.") and writers[k] == {i}}
                continue
            if BRANCH.match(s) or BARRIER.match(s):
                report_order()
                pending.clear()
                known.clear()
                previous = None
                if s.startswith(("If", "While", "For")):
                    branches.append((len(effects), wait, []))
                elif branches and s.startswith(("Else", "End")):
                    cutoff, wait, completed = branches[-1]
                    # 同级分支互斥。只在会合点收回各条路径上可能已经执行的动作。
                    completed.extend(effects[cutoff:])
                    del effects[cutoff:]
                    if s == "End":
                        effects.extend(completed)
                        branches.pop()
                elif not BRANCH.match(s):
                    if s == '中止' and branches:
                        del effects[branches[-1][0]:]
                    # 条件中止若未中止，会沿原路径继续，关联的等待仍有效。
                    if not s.startswith(("根据条件中止", "如条件为“真”则中止", "如条件为“假”则中止",
                                         "持续追踪", "追踪", "停止追踪")):
                        wait = None
                continue
            previous = check_array(stmt, w, known, previous, emit, resolved)
            target = repeatable(s, w) if flip else None
            if target:
                if w and w.index:
                    target += "[" + w.index + "]"
                effects.append(dict(line=stmt.line, column=stmt.column, target=target, delta=delta(w), conditional=bool(branches)))
            if rule.event == "持续 - 全局" and w and w.dest in readers and not noop(w):
                index = (min(MAX_ITEMS - 1, max(0, resolved)) if resolved is not None else slot(w.index))
                if index is None:
                    for key in [key for key in pending if key[0] == w.dest]:
                        del pending[key]
                pending[w.dest, index] = stmt, wait, bool(branches)
        report_order()
    findings.sort(key=lambda h: (not h["priority"], h["line"], h["column"]))
    priority = sum(h["priority"] for h in findings)
    counts = defaultdict(int)
    for h in findings:
        counts[h["code"]] += 1
    return dict(rules=len(active), priority=priority, review=len(findings)-priority, counts=dict(counts),
                subroutines=graph.export() if include_all else {}, calls=graph.sites if include_all else [],
                mitigated=graph.notes if include_all else [], findings=findings if include_all else findings[:priority])


def run(args):
    reports = []
    for path in args.files:
        try:
            text, _ = core.read_text(path)
            reports.append(dict(file=path, **analyze(text, args.all)))
        except (OSError, UnicodeError) as exc:
            reports.append(dict(file=path, error=str(exc)))
    if args.json:
        print(json.dumps(reports, ensure_ascii=False, indent=2))
    else:
        for report in reports:
            print(os.path.basename(report["file"]))
            if "error" in report:
                print(report["error"])
                continue
            print("  运行时分析 · 优先排查 %d 项，按需复核 %d 项" % (report["priority"], report["review"]))
            if report["counts"]:
                print("  " + "，".join(f"{k} × {v}" for k, v in report["counts"].items()))
            if report["calls"]:
                missing = sum(c["definition_line"] is None for c in report["calls"])
                print("  子程序 %d 个，调用 %d 处，无法唯一解析 %d 处。用 --all --json 查看读写路径。"
                      % (len(report["subroutines"]), len(report["calls"]), missing))
                labels = {"multiple": "多个启用定义", "inactive": "定义未启用", "declared": "仅声明", "missing": "缺少声明和定义"}
                for site in report["calls"]:
                    if site["resolution"] != "resolved":
                        route = "有事件入口" if site["reachable"] else "未从事件连通"
                        print(f"    第 {site['line']} 行 {site['target']} · {labels[site['resolution']]} · {route}")
            if report["mitigated"]:
                print(f"  {len(report['mitigated'])} 个下标使用点已降级，依据见 --all --json 的 mitigated。")
            for h in report["findings"]:
                print("  [%s] 第 %d 行「%s」%s" % (h["code"], h["line"], h["rule"], h["reason"]))
                if "access" in h:
                    print("    子程序路径 " + " → ".join(h["access"]["path"]))
                if h.get("readers"):
                    delay = f"等待行 {h['wait_line']}，" if h["wait_line"] else ""
                    print("    " + delay + "读者条件行 " + "、".join(
                        ("前" if u["position"] == "before" else "后") + str(u["line"]) for u in h["readers"]))
                print("    " + h["advice"])
            if not args.all and report["review"]:
                print("  加 --all 展开触发路径与读者。")
    return int(any("error" in r for r in reports))
