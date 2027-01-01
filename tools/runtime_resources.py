"""只追踪能定位创建点和编号的持久对象，不靠创建/删除总数推断泄漏。"""
import re
from dataclasses import dataclass

from runtime_vars import BRANCH, call
from workshop_flow import blocks

ENTITY = "最后创建的实体"
TEXT = "上一个文本ID"
TYPES = {"效果": ENTITY, "图标": ENTITY, "HUD文本": TEXT, "地图文本": TEXT,
         "进度条HUD文本": TEXT, "进度条地图文本": TEXT}
CREATE = {"创建" + k: k for k in TYPES}
CREATE.update({"创建光束效果": "效果", "创建弹道效果": "效果"})
SLOT = re.compile(r"(?:全局|事件玩家)\.\w+(?:\[\d+\])?")
BREAK = re.compile(r"^(?:调用子程序|开始规则|根据条件跳过|跳过|中断|中止|继续|如条件为)")


@dataclass(frozen=True)
class Resource:
    kind: str
    line: int
    column: int
    epoch: int


def compact(s):
    value = re.sub(r"\s+", "", s).removesuffix("()")
    first = re.fullmatch(r"首个\(((?:全局|事件玩家)\.\w+)\)", value)
    return first[1] + "[0]" if first else value


def check_resources(rule, actions, emit):
    if not any(s.text.startswith(("创建", "消除所有")) for s, _ in actions):
        return
    statements = [s for s, _ in actions]
    last, saved = {}, {}
    epoch = 0
    items = []
    for stmt, w in actions:
        s = stmt.text
        name = s.split("(", 1)[0].strip()
        kind = CREATE.get(name)
        dest = compact(w.dest + (f"[{w.index}]" if w.index else "")) if w else ""
        ref = compact(w.rhs) if w and w.op == "=" else ""
        items.append((name, kind, dest, ref))
        if BRANCH.match(s) or BREAK.match(s):
            last.clear()
            saved.clear()
        elif s.startswith("等待"):
            epoch += 1
        elif kind:
            last[TYPES[kind]] = Resource(kind, stmt.line, stmt.column, epoch)
        elif name.startswith(("创建", "生成机器人")):
            last.pop(ENTITY, None)
        elif w:
            obj = last.get(ref) or saved.get(ref)
            if not SLOT.fullmatch(dest):
                saved = {k: v for k, v in saved.items() if not k.startswith(w.dest + "[")}
                continue
            if not w.index:
                saved = {k: v for k, v in saved.items() if not k.startswith(dest + "[")}
            if obj:
                previous = saved.get(dest)
                if previous and previous != obj and previous.epoch == epoch and ref in (TEXT, ENTITY):
                    if list(saved.values()).count(previous) == 1:
                        emit(stmt, "resource-replace",
                             f"{dest} 覆盖第 {previous.line} 行的{previous.kind}编号，未见先按旧编号清理",
                             "确认旧对象是否常驻或另存。需要替换时，在覆盖编号前清理旧对象。",
                             create_line=previous.line, resource=previous.kind, handle=dest)
                saved[dest] = obj
            else:
                saved.pop(dest, None)
        elif name.startswith("消除所有") and name[4:] in TYPES:
            family = name[4:]
            if rule.event == "持续 - 每名玩家" or rule.event.startswith("玩家"):
                emit(stmt, "resource-global", f"个人事件执行{name}，影响全场同类对象",
                     "若是全场重置可保留。只清理本人时，创建后保存个人编号并按编号消除。",
                     resource=family)
            saved = {k: v for k, v in saved.items() if v.kind != family}
            last = {k: v for k, v in last.items() if v.kind != family}
        elif name.startswith("消除") and name[2:] in TYPES:
            _, args = call(s)
            if len(args) != 1:
                continue
            target = compact(args[0])
            obj = last.get(target) or saved.get(target)
            if not obj:
                continue
            if obj.kind != name[2:]:
                emit(stmt, "resource-kind",
                     f"第 {obj.line} 行创建的是{obj.kind}，用{name}处理 {target}",
                     f"核对编号来源，{obj.kind}应使用消除{obj.kind}。等待后还要确认编号未被改写。",
                     obj.epoch == epoch, create_line=obj.line, resource=obj.kind, handle=target)
            else:
                last = {k: v for k, v in last.items() if v != obj}
                saved = {k: v for k, v in saved.items() if v != obj}
    check_loops(statements, items, emit)


def check_loops(stmts, items, emit):
    """只在直接循环体找同槽覆盖。动态下标、保存到列表、委托清理留给人工。"""
    for start, end, loop in blocks(stmts).spans:
        first = 0 if loop == "回到开头" else start + 1
        section = items[first:end]
        if not any(item[1] for item in section):
            continue
        if any(BREAK.match(s.text) or BRANCH.match(s.text) for s in stmts[first:end]):
            continue
        if loop.startswith("For"):
            _, args = call(stmts[start].text)
            if len(args) != 4 or not all(re.fullmatch(r"-?\d{1,7}", a) for a in args[1:]):
                continue
            lo, hi, step = map(int, args[1:])
            if step <= 0 or lo + step >= hi:
                continue
        unbounded = compact(stmts[start].text) == "While(真)" or stmts[end].text == "循环"
        literals = [compact(s.text) for s in stmts[first:end]]
        released = set()
        for s in stmts[first:end]:
            if s.text.startswith("消除"):
                _, args = call(s.text)
                if len(args) == 1:
                    released.add(compact(args[0]))
        for j, (name, kind, _, _) in enumerate(section):
            if not kind:
                continue
            token = TYPES[kind]
            if any(op == "消除所有" + kind for op, *_ in section):
                continue
            tail = section[j+1:]
            dest = ""
            for op, other, target, ref in tail:
                if other and TYPES[other] == token:
                    break
                if ref == token:
                    dest = target
                    break
            if dest and SLOT.fullmatch(dest):
                # 同一 ID 另存、写进队列、在别处清理或有条件防重时不直接判泄漏。
                if dest in released or dest.split("[", 1)[0] in released:
                    continue
                if any(dest in t and not (target == dest and ref == token)
                       for (_, _, target, ref), t in zip(section, literals)):
                    continue
                if token in released or any(token in t and "添加至数组" in t for t in literals):
                    continue
                reason = f"循环反复把{kind}编号写入 {dest}，未见先回收旧编号"
            elif unbounded and not any(token in t or t.startswith("消除" + kind) for t in literals):
                reason = f"循环持续创建{kind}，未见保存编号或同类清理"
            else:
                continue
            emit(stmts[first+j], "resource-loop", reason,
                 "核对循环次数和外部清理。可复用的对象只创建一次，需替换时先按旧编号消除。",
                 resource=kind, handle=dest, loop_line=stmts[start].line)
