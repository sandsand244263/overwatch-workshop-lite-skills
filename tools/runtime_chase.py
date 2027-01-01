"""追踪中的变量越过阈值时，等待或持续条件可能没有及时醒来。"""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
import re

from runtime_vars import BRANCH, REF, call, number, var

CHASE = re.compile(r"(?:持续追踪(全局|玩家)变量|追踪(全局|玩家)变量频率)")
CMP = re.compile(r"(.+?)\s*(<=|>=|==|<|>)\s*(.+)", re.S)
FLOW = re.compile(r"^(?:调用子程序|开始规则|跳过|根据条件|循环|中止|中断|继续|如条件为)")
REVERSE = {"<": ">", ">": "<", "<=": ">=", ">=": "<=", "==": "=="}


@dataclass(frozen=True)
class Chase:
    key: str
    line: int
    start: Decimal | None
    goal: Decimal
    inferred: bool


def key_args(scope, args):
    if scope == "玩家":
        if not args or args[0] != "事件玩家":
            return None, []
        args, scope = args[1:], "事件玩家"
    if args and re.fullmatch(r"\w+", args[0]):
        return scope + "." + args[0], args[1:]
    return None, []


def scan(actions, shared):
    """提取方向明确的动作和同段中跟随的等待，不跨分支拼接起点。"""
    starts, running, elapsed = {}, {}, {}

    def pause():
        for key in shared.intersection(starts):
            starts.pop(key)
    for stmt, w in actions:
        s = stmt.text
        if w:
            starts[w.dest] = number(w.rhs) if not w.index and w.op == "=" else None
            running.pop(w.dest, None)
        elif FLOW.match(s) or BRANCH.match(s):
            starts.clear()
            running.clear()
        elif s.startswith(("追踪", "持续追踪", "停止追踪", "等待直到")):
            name, args = call(s)
            m = CHASE.fullmatch(name)
            if m:
                key, parts = key_args(m[1] or m[2], args)
                if not key:
                    continue
                running.pop(key, None)
                start = starts.pop(key, None)
                if len(parts) != 3:
                    continue
                speed = number(parts[1])
                if speed is not None and speed <= 0:
                    continue
                inferred = parts[0] == "假"
                goal = number("0" if inferred else parts[0])
                if goal is not None and start != goal:
                    track = Chase(key, stmt.line, start, goal, inferred)
                    if speed and start is not None and name.startswith("持续"):
                        speed = abs(goal - start) / speed
                    elapsed[key] = Decimal(0), speed
                    running[key] = track
                    yield track, None, None
            elif name in ("停止追踪全局变量", "停止追踪玩家变量"):
                key, _ = key_args(name[4:6], args)
                running.pop(key, None)
                starts.pop(key, None)
            elif name == "等待直到" and len(args) == 2:
                for key, op, value in comparisons(args[0]):
                    if key not in running or number(args[1]) == 0:
                        continue
                    track = running[key]
                    seconds, speed = elapsed[key]
                    # 已在动作侧等过阈值，不再按从起点开始等处理。
                    if speed and track.start is not None and seconds * speed > abs(value - track.start):
                        continue
                    yield track, stmt, (op, value)
                pause()
        elif s.startswith("等待"):
            pause()
            _, args = call(s)
            delay = number(args[0]) if args else None
            if delay and delay > 0:
                for key in running:
                    seconds, speed = elapsed[key]
                    elapsed[key] = seconds + delay, speed


def comparisons(expr):
    # 仅处理单个比较和简单合取。函数参数、数组元素和析取条件无法确定唤醒来源。
    expr = re.sub(r"(?<!\w)全局变量\s*\(\s*(\w+)\s*\)", r"全局.\1", expr)
    expr = re.sub(r"(?<!\w)玩家变量\s*\(\s*事件玩家\s*,\s*(\w+)\s*\)", r"事件玩家.\1", expr)
    if "||" in expr or "?" in expr or len(set(REF.findall(expr))) > 1:
        return
    text = expr.strip()
    text = re.sub(r"^\((.*)\)\s*==\s*真$", r"\1", text, flags=re.S)
    if re.search(r"\w\s*\(", text):
        return
    for part in text.split("&&"):
        m = CMP.fullmatch(part.strip(" ()\r\n\t"))
        if not m:
            continue
        a, op, b = m.groups()
        if not var(a):
            a, b, op = b, a, REVERSE[op]
        if var(a) and number(b) is not None:
            yield var(a), op, number(b)


def crosses(track, op, threshold):
    start, goal = track.start, track.goal
    if threshold == goal:
        return False
    if start is None:
        # 只接受常见的倒数和从零向上增长的候选，不假定命中。
        return ((goal == 0 and threshold > 0 and op in ("<", "<=", "=="))
                or (0 < threshold < goal and op in (">", ">=", "==")))
    if op == "==":
        return min(start, goal) < threshold < max(start, goal)
    if op.startswith(">"):
        return goal > threshold and (start < threshold or op == ">" and start == threshold)
    return goal < threshold and (start > threshold or op == "<" and start == threshold)


def index_chases(active):
    all_tracks = defaultdict(list)
    windows = defaultdict(list)
    owners = defaultdict(set)
    for i, _, actions in active:
        for stmt, w in actions:
            if w:
                owners[w.dest].add(i)
            elif stmt.text.startswith(("追踪", "持续追踪", "停止追踪")):
                name, args = call(stmt.text)
                key, _ = key_args("全局" if "全局" in name else "玩家", args)
                if key:
                    owners[key].add(i)
    shared = {key for key, writers in owners.items() if len(writers) > 1}
    for i, rule, actions in active:
        for track, stmt, test in scan(actions, shared):
            if stmt is None:
                all_tracks[track.key].append((i, track))
            elif crosses(track, *test):
                windows[i].append((track, stmt, test))
    return all_tracks, windows, owners


def check_chases(index, i, rule, actions, emit):
    all_tracks, windows, owners = index
    seen = set()

    def warn(track, stmt, op, value, source, candidates=()):
        if (stmt.line, stmt.column, track.key) in seen:
            return
        seen.add((stmt.line, stmt.column, track.key))
        bound = "（假暂按 0 复核）" if track.inferred else ""
        start = str(track.start) if track.start is not None else "未知"
        where = f"第 {track.line} 行" if len(candidates) < 2 else f"多处追踪，例见第 {track.line} 行"
        emit(stmt, "chase-threshold",
             f"{where}追踪 {track.key} 从 {start} 到 {track.goal}{bound}，"
             f"{source} {op} {value} 可能到终点才触发或错过窗口",
             "核对其他唤醒条件。确需中途提示时按可接受延迟主动读取，设退出条件，超时后再核对值。",
             variable=track.key, chase_line=track.line, chase_lines=[t.line for t in candidates] or [track.line],
             start=start, goal=str(track.goal),
             operator=op, threshold=str(value), observer=source, inferred_goal=track.inferred)

    for track, stmt, test in windows.get(i, ()):
        warn(track, stmt, *test, "等待直到")
    def external(stmt, expr, observer):
        for key, op, value in comparisons(expr):
            if observer == "跨规则等待" and i in owners.get(key, ()):
                continue
            tracks = [t for owner, t in all_tracks.get(key, ()) if owner != i]
            candidates = [t for t in tracks if crosses(t, op, value)]
            if candidates and not any(t.goal == value for t in tracks):
                warn(candidates[0], stmt, op, value, observer, candidates)

    if rule.event in ("持续 - 全局", "持续 - 每名玩家"):
        for stmt in rule.conditions:
            external(stmt, stmt.text, "持续条件")
    # 跨规则只在入口的首次等待前建立候选，延时后不推测另一条规则的起点。
    for stmt, _ in actions:
        if stmt.text.startswith("等待直到"):
            _, args = call(stmt.text)
            if len(args) == 2 and number(args[1]) != 0:
                external(stmt, args[0], "跨规则等待")
        if stmt.text.startswith("等待") or FLOW.match(stmt.text) or BRANCH.match(stmt.text):
            break
