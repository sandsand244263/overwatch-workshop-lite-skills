"""搜索保护事实。仅在同一路径上、相关值尚未变化时沿用。"""
import re
from collections import defaultdict

from runtime_vars import BRANCH, MAX_ITEMS, REF, call, number, var

GUARD = re.compile(r"(全局\.\w+|事件玩家\.\w+)(?:>=0|>-1|!=-1|>0)(?:\.0+)?$")
ABORT = re.compile(r"根据条件中止\(((?:全局|事件玩家)\.\w+)(?:<0|==-1|<=-1)(?:\.0+)?\)")
ANY = '对任意为“真”'
LITERAL = re.compile(r'"[^"]*"')


def distinguish(stmt, ids):
    """在等长遮罩定位的引号间放入文件内唯一编号，原文字面量不进入诊断。"""
    def token(m):
        raw = stmt.raw[m.start():m.end()]
        return '"%s"' % ids.setdefault(raw, len(ids))
    return LITERAL.sub(token, stmt.text)


def compact(s):
    return re.sub(r"\s+", "", s)


def terms(expr):
    """只拆顶层合取，保留回调内的逻辑运算。"""
    depth, start, parts = 0, 0, []
    for m in re.finditer(r"\(|\)|&&|\|\|", expr):
        op = m[0]
        if op in ("(", ")"):
            depth += 1 if op == "(" else -1
        elif not depth:
            if op == "||":
                return []
            parts.append(expr[start:m.start()])
            start = m.end()
    return parts + [expr[start:]]


def nonzero_slot(term):
    """若同一下标在所有选项中都读出非零类型编号，就排除了未命中的 -1。"""
    parts = term[1:-1].split("||") if term.startswith("(") and term.endswith(")") else [term]
    indexes = set()
    for part in parts:
        m = re.fullmatch(r"(?:全局|事件玩家)\.\w+\[((?:全局|事件玩家)\.\w+)\]==[1-9]\d*", part)
        if not m:
            return None
        indexes.add(m[1])
    return indexes.pop() if len(indexes) == 1 else None


def condition(expr):
    facts = set()
    for term in terms(compact(expr)):
        index = nonzero_slot(term)
        if index:
            facts.add(index)
        guard = GUARD.fullmatch(term)
        if guard:
            facts.add(guard[1])
        if term.endswith("==真"):
            term = term[:-3]
        if term.startswith("数组包含(") and term.endswith(")"):
            facts.add(term)
        name, args = call(term)
        if name == ANY and len(args) == 2 and var(args[0]):
            facts.add("非空(" + args[0] + ")")
            if args[1] == "当前数组元素":
                facts.add("真值(" + args[0] + ")")
        m = re.fullmatch(r"数量\(((?:全局|事件玩家)\.\w+)\)(?:>0|>=1|!=0)?", term)
        if m:
            facts.add("非空(" + m[1] + ")")
        # RB7 row0..2：查找缺失时，嵌套读取第五项为零，不能进入分支。
        m = re.fullmatch(r"((?:全局|事件玩家)\.\w+)\[(数组值的索引\(.+\))\]\[\d+\]!=(?:假|0)", term)
        if m:
            facts.add("行(" + m[1] + "," + m[2] + ")")
    return facts


def invalidate(facts, key):
    return {f for f in facts if f != key and all(".".join(m.groups()) != key for m in REF.finditer(f))}


def missing_member(s):
    """若没有进入查缺分支，则可推断成员存在。仅处理单个否定判断。"""
    m = re.fullmatch(r"If\((?:!(数组包含\(.+\))|(数组包含\(.+\))==假)\)", compact(s))
    if m:
        member = m[1] or m[2]
        if len(terms(member)) == 1:
            return member


def appended_member(w, lengths):
    if not w or w.index:
        return
    if w.op == "添加至数组":
        item = compact(w.rhs)
    elif w.op == "=":
        name, args = call(compact(w.rhs))
        if name != "添加至数组" or len(args) != 2 or args[0] != w.dest:
            return
        item = args[1]
    else:
        return
    if lengths.get(w.dest, 0) >= MAX_ITEMS or w.dest in item:
        return
    # 不假定批量追加、随机表达式或已满表必能保留该键。
    if var(item) or number(item) is not None or re.fullmatch(
            r'自定义字符串\("\d+"(?:,(?:事件玩家|主机玩家|(?:事件玩家|全局)\.\w+))?\)', item):
        return f"数组包含({w.dest},{item})"


def evidence(expr, dest, facts, lengths):
    expr = compact(expr)
    name, args = call(expr)
    if name != "数组值的索引" or len(args) != 2:
        return ""
    source, needle = args
    if re.search(r"随机|总计消耗时间|比赛时间|最后创建", expr):
        return ""
    member = f"数组包含({source},{needle})"
    if member in facts:
        return "同键追加，需保证容量" if "追加" + member in facts else "成员检查"
    if "行(" + dest + "," + expr + ")" in facts:
        return "嵌套读取非零"
    if needle == "真" and "真值(" + source + ")" in facts:
        return "真值队列，需核对元素类型"
    op, inner = call(needle)
    if (var(source) and op == "已排序的数组" and len(inner) == 2 and inner[0] == source
            and inner[1].startswith("相距距离(") and "当前数组元素" in inner[1]
            and ("非空(" + source + ")" in facts or lengths.get(source, 0) > 0)):
        return "同源非空坐标排序，需确认保留槽"
    return ""


def delayed_tables(active):
    """只关联独立全局初始化规则中，首个直接赋值前有顶层等待的表。"""
    writes = defaultdict(list)
    for _, rule, actions in active:
        depth, wait, seen = 0, None, set()
        for stmt, w in actions:
            if BRANCH.match(stmt.text):
                depth += int(stmt.text.startswith(("If", "While", "For"))) - int(stmt.text == "End")
            if not depth and stmt.text.startswith("等待"):
                wait = stmt.line
            if w and w.dest.startswith("全局.") and w.dest not in seen:
                seen.add(w.dest)
                init = (wait and not depth and rule.event == "持续 - 全局" and not rule.conditions
                        and not w.index and w.op == "=" and w.rhs != "空数组")
                writes[w.dest].append((rule.line, wait, stmt.line) if init else None)
    return {k: v[0] for k, v in writes.items() if len(v) == 1 and v[0]}


def balanced(name, actions, writes):
    """仅识别直接递归，要求顶层配对、没有提前退出和额外写入点。"""
    depth, changes, recursive = 0, defaultdict(list), []
    external = {w.dest for w in writes if w}
    for i, (s, w) in enumerate(actions):
        if s.text.startswith(("跳过", "中止", "根据条件", "如条件", "循环", "开始规则")):
            return set()
        if BRANCH.match(s.text):
            depth += int(s.text.startswith(("If", "For", "While"))) - int(s.text == "End")
        if compact(s.text) == f"调用子程序({name})":
            recursive.append(i)
        if w and not w.index:
            changes[w.dest].append((i, depth, w))
    result = set()
    for k, seq in changes.items():
        if len(seq) != 2 or not recursive:
            continue
        (i, d, a), (j, e, b) = seq
        if (not d and not e and i < min(recursive) <= max(recursive) < j
                and a.op == "+=" and b.op == "-=" and number(a.rhs) == number(b.rhs) == 1
                and k not in external):
            result.add(k)
    return result
