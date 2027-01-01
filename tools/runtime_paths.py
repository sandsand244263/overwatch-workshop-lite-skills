"""跟踪直线代码中的下标来源、子程序读写与玩家间的共享下标。"""
import re
from collections import defaultdict, deque
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional, Union

import core

from runtime_vars import BARRIER, BRANCH, MAX_ITEMS, REF, call, number, rounded, slot, var

INVOKE = re.compile(r"(调用子程序|开始规则)\s*\(\s*(\w+)\s*(?:,\s*[^()]*)?\)")
WAIT = re.compile(r"等待(?:直到)?\s*\(")
LOOKUP = re.compile(r"数组值的索引\s*\(")
INDEXED = re.compile(REF.pattern + r"\s*\[([^\[\]]+)\]")
VALUE_AT = re.compile(r"数组中的值\s*\(\s*" + REF.pattern + r"\s*,\s*([^(),]+)\)")
STEP = re.compile(r"(.+?)\s*([+-])\s*(\d+(?:\.\d+)?)$")
PLAYER = re.compile(r"事件玩家|攻击方|被攻击方|治疗者")
GUARD = re.compile(r"(全局\.\w+|事件玩家\.\w+)(?:>=0|>-1|!=-1|>0)(?:\.0+)?$")
ABORT = re.compile(r"根据条件中止\(((?:全局|事件玩家)\.\w+)(?:<0|==-1|<=-1)(?:\.0+)?\)")


def refs(code):
    """保留槽位信息。只看赋值的右侧和索引，复合赋值还会读取旧值。"""
    if "逐帧更新" in code:
        parts, start = [], 0
        for match in re.finditer(r"逐帧更新\s*\(", code):
            if match.start() >= start:
                parts.append(code[start:match.start()])
                start = core._paren_close(code, match.end() - 1) + 1
        code = " ".join(parts + [code[start:]])
    for m in REF.finditer(code):
        pos = re.match(r"\s*\[([^\[\]]+)\]", code[m.end():])
        first = not pos and re.search(r"首个\s*\(\s*$", code[:m.start()]) and re.match(r"\s*\)", code[m.end():])
        yield ".".join(m.groups()), slot(pos[1].strip()) if pos else (0 if first else None)


def inputs(stmt, w):
    if not w:
        yield from refs(stmt.text)
        return
    yield from refs(w.rhs)
    yield from refs(w.index)
    if w.op != "=":
        yield w.dest, slot(w.index)


def additive(w):
    return w and w.op in ("+=", "-=", "加", "减去")


def compatible(a, b):
    return a is None or b is None or (a != "?" and a == b)


def multi_event(rule):
    return rule.event == "持续 - 每名玩家" and not any(
        re.fullmatch(r"(?:事件玩家\s*==\s*主机玩家|栏位\(事件玩家\)\s*==\s*\d+)", c.text)
        for c in rule.conditions)


class CallGraph:
    """按子程序标识符建图，规则显示名可重复。每个根最多访问每个同步被调者一次。"""
    def __init__(self, active):
        grouped = defaultdict(list)
        for _, r, actions in active:
            if r.subroutine:
                grouped[r.subroutine].append((r, actions))
        self.defs = {k: v[0] for k, v in grouped.items() if len(v) == 1}
        self.cache = {}
        self.sites = []
        self.order = {id(rule): i for i, rule, _ in active}
        for _, caller, actions in active:
            for stmt, _ in actions:
                m = INVOKE.fullmatch(stmt.text)
                if m:
                    target = self.defs.get(m[2])
                    self.sites.append(dict(rule_line=caller.line, line=stmt.line, column=stmt.column,
                                           caller=caller.subroutine or caller.name, target=m[2],
                                           asynchronous=m[1] == "开始规则",
                                           definition_line=target[0].line if target else None))
        self.player_subs = set()
        pending = deque(actions for _, r, actions in active if multi_event(r))
        while pending:
            for stmt, _ in pending.popleft():
                edge = INVOKE.fullmatch(stmt.text)
                if edge and edge[2] in self.defs and edge[2] not in self.player_subs:
                    self.player_subs.add(edge[2])
                    pending.append(self.defs[edge[2]][1])

    def summary(self, name):
        if name in self.cache:
            return self.cache[name]
        queue = deque([(name, (name,))])
        seen, pending, unresolved = set(), set(), set()
        writes, reads, waits, sources = {}, {}, [], {}
        increments, other = set(), set()
        while queue:
            key, path = queue.popleft()
            if key in seen:
                continue
            seen.add(key)
            if key not in self.defs:
                unresolved.add(key)
                continue
            r, actions = self.defs[key]
            for s, w in actions:
                loc = dict(line=s.line, rule_line=r.line, path=list(path))
                link = INVOKE.fullmatch(s.text)
                if link:
                    if link[1] == "调用子程序":
                        queue.append((link[2], path + (link[2],)))
                    else:
                        pending.add(link[2])
                if WAIT.match(s.text):
                    waits.append(loc)
                for item in inputs(s, w):
                    reads.setdefault(item, loc)
                if additive(w):
                    increments.add((w.dest, slot(w.index)))
                    other.update(refs(w.rhs))
                    other.update(refs(w.index))
                else:
                    other.update(inputs(s, w))
                    if w:
                        other.add((w.dest, slot(w.index)))
                if w:
                    writes.setdefault((w.dest, slot(w.index)), loc)
                    if not w.index and PLAYER.search(w.rhs):
                        sources[w.dest] = loc
        result = dict(writes=writes, reads=reads, waits=waits, sources=sources,
                      only_add=increments - other,
                      starts=sorted(pending), unresolved=sorted(unresolved))
        self.cache[name] = result
        return result

    def index_paths(self, name):
        """按调用顺序记录等待位置。禁止用不同函数的源码行号推断先后。"""
        seen = set()
        stack = [(name, (name,))]
        delay, changed, branches = 0, set(), []
        while stack:
            item, path = stack.pop()
            if isinstance(item, str):
                if item in seen or item not in self.defs:
                    continue
                seen.add(item)
                stack.extend((action, path) for action in reversed(self.defs[item][1]))
                continue
            s, w = item
            link = INVOKE.fullmatch(s.text)
            if link and link[1] == "调用子程序":
                stack.append((link[2], path + (link[2],)))
            elif BRANCH.match(s.text):
                if s.text.startswith(("If", "While", "For")):
                    branches.append((delay, changed.copy()))
                elif branches:
                    delay, saved = branches[-1]
                    changed = saved.copy()
                    if s.text == "End":
                        branches.pop()
            elif WAIT.match(s.text):
                delay = s.line
            elif w and w.index:
                # 子程序重设过下标时，不能再归因于调用者保存的旧值。
                if not any(key in changed for key, _ in refs(w.index)):
                    yield w, dict(line=s.line, path=list(path)), delay
            elif w:
                changed.add(w.dest)

    def export(self):
        out = {}
        for key, (rule, _) in self.defs.items():
            data = self.summary(key)
            row = dict(rule_line=rule.line, waits=data["waits"], starts=data["starts"],
                       unresolved=data["unresolved"])
            for field in ("reads", "writes"):
                row[field] = [dict(variable=k, index=p, **loc) for (k, p), loc in data[field].items()]
            out[key] = row
        return out


@dataclass(frozen=True)
class Origin:
    line: int
    value: Optional[Union[Decimal, int]] = None
    lookup: bool = False
    player: bool = False
    delay: int = 0
    via: str = ""


def resolve(expr, env, lengths):
    if not expr:
        return None
    direct = number(expr)
    if direct is not None:
        return direct
    if var(expr) in env:
        return env[var(expr)].value
    m = STEP.fullmatch(expr)
    base = m[1].strip() if m else expr
    name, args = call(base)
    if name == "数量" and len(args) == 1:
        value = lengths.get(var(args[0]))
    else:
        origin = env.get(var(base))
        value = origin.value if origin else number(base)
    if m and value is not None:
        step = number(m[3])
        if step is None:
            return None
        return value + step if m[2] == "+" else value - step
    return value


class PathState:
    def __init__(self, graph, rule, emit):
        self.graph, self.rule, self.emit = graph, rule, emit
        self.env, self.pending, self.returned = {}, [], {}
        self.guards, self.frames = set(), []
        self.index_seen = set()
        self.multi = multi_event(rule) or rule.subroutine in graph.player_subs

    def pause(self, line):
        # 等待后不再把等待前的常量当作当前值。全局共享的玩家来源保留下来复核。
        self.env = {k: Origin(o.line, player=True, delay=line, via=o.via)
                    for k, o in self.env.items() if k.startswith("全局.") and o.player}
        self.pending.clear()
        self.returned.clear()
        self.guards.clear()

    def shared(self, stmt, w, loc=None, delay=0):
        if not self.multi:
            return
        for key in dict.fromkeys(key for key, _ in refs(w.index)):
            o = self.env.get(key)
            if not (o and o.player and key.startswith("全局.") and (o.delay or delay)):
                continue
            self.emit(stmt, "shared-index", f"{key} 来自第 {o.line} 行的玩家相关写入，"
                      f"跨第 {o.delay or delay} 行等待后用作 {w.dest} 下标",
                      "检查其他玩家能否改写临时下标。按触发者保存，或在恢复时重新计算。",
                      variable=key, target=w.dest, source_line=o.line, wait_line=o.delay or delay,
                      write_line=loc["line"] if loc else stmt.line, path=loc["path"] if loc else [],
                      source_subroutine=o.via)

    def invoke(self, stmt, name, async_start):
        data = self.graph.summary(name)
        if async_start:
            self.pending = [e for e in self.pending if e[1] != name]
            if name in self.graph.defs:
                self.pending.append((stmt.line, name, data))
            return
        # 调用返回时，间接改写过的常量失效。异步启动不作为同步调用展开。
        delay = data["waits"][0]["line"] if data["waits"] else 0
        if self.multi and any(o.player for o in self.env.values()):
            for w, loc, prior_wait in self.graph.index_paths(name):
                self.shared(stmt, w, loc, prior_wait)
        if delay:
            self.pause(delay)
        for (key, pos), loc in data["writes"].items():
            self.env.pop(key, None)
            self.guards.discard(key)
            if pos is None:
                self.returned[key] = (stmt.line, loc)
                if key in data["sources"]:
                    self.env[key] = Origin(data["sources"][key]["line"], player=True, via=name)
        if data["unresolved"]:
            self.env.clear()
            self.guards.clear()

    def overlap(self, stmt, w):
        if not self.pending:
            return
        used = list(dict.fromkeys(inputs(stmt, w)))
        for line, name, data in self.pending:
            for kind, keys, table in (("async-read", used, data["writes"]),
                                      ("async-input", [(w.dest, slot(w.index))] if w else [], data["reads"])):
                for key, pos in keys:
                    if (additive(w) and key == w.dest and (key, pos) in data["only_add"]
                            and (key, pos) not in set(refs(w.rhs)) and (key, pos) not in set(refs(w.index))):
                        continue
                    loc = next((v for (dest, index), v in table.items()
                                if dest == key and compatible(pos, index)), None)
                    if not loc:
                        continue
                    early = self.graph.order[id(self.graph.defs[name][0])] < self.graph.order[id(self.rule)]
                    desc = (f"调用者读取 {key}，子程序可能尚未写入" if kind == "async-read"
                            else f"调用者改写 {key}，子程序可能读到更新后的值")
                    self.emit(stmt, kind, f"第 {line} 行启动 {name} 后，{desc}（关联第 {loc['line']} 行）",
                              "核对定义位置与等待路径。需要结果时显式确认完成，需要输入快照时隔离每次请求。",
                              variable=key, start_line=line, access=loc, subroutine=name,
                              definition="before" if early else "after", may_wait=bool(data["waits"]))
                    break

    def advance(self, stmt, w, lengths):
        self.index_seen.clear()
        s = stmt.text
        invoke = INVOKE.fullmatch(s)
        if invoke:
            self.invoke(stmt, invoke[2], invoke[1] == "开始规则")
            return
        if WAIT.match(s):
            self.pause(stmt.line)
            return
        if BRANCH.match(s):
            if s.startswith(("If", "While", "For")):
                self.overlap(stmt, None)
                # 在会合处合并仍可能运行的任务，同级分支之间保持隔离。
                self.frames.append((dict(self.env), set(self.guards), list(self.pending), dict(self.returned),
                                    dict(completed=[], fallback=not re.fullmatch(r"If\s*\(真\)", s))))
            elif self.frames and s.startswith("Else"):
                env, guards, pending, returned, branch = self.frames[-1]
                branch["completed"].extend(self.pending)
                if s == "Else":
                    branch["fallback"] = False
                self.env, self.guards = dict(env), set(guards)
                self.pending, self.returned = list(pending), dict(returned)
                self.overlap(stmt, None)
            elif s == "End":
                if self.frames:
                    _, _, pending, _, branch = self.frames.pop()
                    merged = branch["completed"] + self.pending
                    if branch["fallback"]:
                        merged.extend(pending)
                    self.pending = list({(p[0], p[1]): p for p in merged}.values())
                self.env.clear()
                self.guards.clear()
                self.returned.clear()
            name, args = call(s)
            if name in ("If", "Else If", "While") and args:
                for term in args[0].split("&&") if "||" not in args[0] else []:
                    guard = GUARD.fullmatch(re.sub(r"\s+", "", term))
                    if guard:
                        self.guards.add(guard[1])
                    compact = re.sub(r"\s+", "", term)
                    if compact.startswith("数组包含(") and compact.endswith(")"):
                        self.guards.add(compact)
            return
        if BARRIER.match(s):
            guard = ABORT.fullmatch(re.sub(r"\s+", "", s))
            if guard:
                self.guards.add(guard[1])
            else:
                self.env.clear()
                self.pending.clear()
                self.returned.clear()
                self.guards.clear()
            return
        self.overlap(stmt, w)
        rhs = w.rhs if w else s
        for m in INDEXED.finditer(rhs):
            self.read_index(stmt, ".".join(m.groups()[:2]), m[3].strip(), lengths)
        for m in VALUE_AT.finditer(rhs):
            self.read_index(stmt, ".".join(m.groups()[:2]), m[3].strip(), lengths)
        if not w:
            return
        # 成员检查依赖整个数组和待查值，写入后保守失效。
        self.guards = {g for g in self.guards if not (g.startswith("数组包含(") and w.dest in g)}
        if w.index:
            self.shared(stmt, w)
            val = self.index(stmt, w.dest, w.index, lengths, True)
            self.env.pop(w.dest, None)
            self.returned.pop(w.dest, None)
            return val
        value = resolve(w.rhs, self.env, lengths)
        old = self.env.get(w.dest)
        src = self.env.get(var(w.rhs))
        if w.op != "=":
            if old and old.value is not None and value is not None and w.op in ("+=", "-=", "加", "减去"):
                value = old.value + value if w.op in ("+=", "加") else old.value - value
            else:
                value = None
        search = w.op == "=" and ((is_search(w.rhs) and not self.member_guard(w.rhs))
                                  or bool(src and src.lookup and var(w.rhs) not in self.guards))
        player = bool(PLAYER.search(w.rhs) or (src and src.player))
        self.guards.discard(w.dest)
        self.returned.pop(w.dest, None)
        self.env[w.dest] = Origin(stmt.line, value, search, player)

    def member_guard(self, expr):
        return re.sub(r"\s+", "", expr).replace("数组值的索引(", "数组包含(", 1) in self.guards

    def read_index(self, stmt, key, expr, lengths):
        self.index(stmt, key, expr, lengths, False)

    def index(self, stmt, dest, expr, lengths, writing):
        token = (dest, expr, writing)
        if token in self.index_seen:
            return None
        self.index_seen.add(token)
        key = var(expr)
        origin = self.env.get(key)
        if key in self.returned:
            line, loc = self.returned[key]
            self.emit(stmt, "sub-index", f"第 {line} 行同步调用可能改写 {dest} 的下标 {key}（第 {loc['line']} 行）",
                      "核对调用前后应使用哪一个下标，必要时在调用前单独保存。",
                      variable=key, target=dest, call_line=line, access=loc)
        if writing and key not in self.guards and ((is_search(expr) and not self.member_guard(expr))
                                                   or (origin and origin.lookup)):
            self.emit(stmt, "array-search", f"{dest} 使用未确认命中的搜索结果作下标，-1 可能覆盖首项",
                      "先检查索引是否大于等于 0。若要更新已有项，同时检查小于目标数组数量。",
                      variable=dest, source_line=origin.line if origin else stmt.line)
        value = resolve(expr, self.env, lengths)
        if value is None:
            return None
        idx = rounded(value)
        info = dict(variable=dest, index=idx, raw_index=str(value), source_line=origin.line if origin else stmt.line,
                    operation="write" if writing else "read")
        if writing and not 0 <= idx < MAX_ITEMS:
            self.emit(stmt, "array-index", f"{dest} 的下标 {value} 取整为 {idx}，可能覆盖"
                      + ("首项" if idx < 0 else "末项"), "写入前拒绝越界下标，核对搜索失败和取整路径。", True, **info)
        elif not writing and (idx < 0 or idx >= lengths.get(dest, MAX_ITEMS)):
            self.emit(stmt, "array-read", f"{dest} 读取下标 {value} 取整为 {idx}，超出已知范围",
                      "检查是否刻意读取默认值。越界读到 0 不能证明写入没有发生。", **info)
        elif value != idx:
            self.emit(stmt, "array-round", f"{dest} 的小数下标 {value} 按实测模型取整为 {idx}",
                      "确认取整方向是否符合预期，特别留意半整数。", **info)
        return idx


def is_search(expr):
    if not LOOKUP.match(expr) or not expr.endswith(")"):
        return False
    _, args = call(expr)
    if len(args) != 2:
        return False
    # 已知英雄在完整英雄表中查自身，无需提示。自建英雄池仍可能缺项。
    hero = re.fullmatch(r"英雄\s*\(\s*([^()]+?)\s*\)", args[1])
    if args[0] == "全部英雄" and hero and hero[1] in core.load_hero_names():
        return False
    return True
