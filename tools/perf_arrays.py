"""同一条规则内的数组计算复用分析，只对有局部证据的区间建议缓存。"""
from collections import defaultdict
from dataclasses import dataclass
import re
from typing import Any

OPERATIONS = {"已过滤的数组": "过滤", "映射的数组": "映射", "已排序的数组": "排序"}
CALL = re.compile(r'(已过滤的数组|映射的数组|已排序的数组)\s*\(')
# 遮罩保留了双引号的位置。取原文中的字面量进行比较，避免等长字符串相撞。
TOKEN = re.compile(r'"[^"]*"|\w+|==|!=|>=|<=|&&|\|\||[^\s]')
WRITE = re.compile(r'^\s*((?:全局|事件玩家)\s*\.\s*\w+)\s*[-+*/%^]?=(?!=)')
SET = re.compile(r'^设置(?:全局变量\s*\(\s*|玩家变量\s*\(\s*事件玩家\s*,\s*)(\w+)\s*,')
PURE = set(OPERATIONS) | {
    '数组', '数量', '首个', '最后', '数组中的值', '数组值的索引', '数组分割',
    'X方向分量', 'Y方向分量', 'Z方向分量', '矢量', '绝对值', '最大值', '最小值',
}
LITERALS = {'当前数组元素', '当前数组索引', '空数组', '真', '假', '空'}
FLOW = re.compile(r'^(?:If\s*\(|Else|End$|While\s*\(|For\s|循环|如条件为|根据条件|等待|中止|中断|继续|跳过|调用子程序|开始规则)')


@dataclass
class Use:
    index: int
    statement: Any
    line: int
    column: int
    context: str


def _write(code):
    """只有这些单一变量写入能作为连续计算的中间语句。其余动作视为边界。"""
    m = WRITE.match(code)
    if m:
        return re.sub(r'\s+', '', m[1])
    m = SET.match(code)
    if m:
        return ('全局.' if code.startswith('设置全局') else '事件玩家.') + m[1]
    return None


def _calls(stmt):
    """用括号栈提取内外层调用。每次出现都带精确行列，不把换行计作新动作。"""
    tokens = list(TOKEN.finditer(stmt.text))
    raw = stmt.raw or stmt.text
    values = [raw[m.start():m.end()] if m[0].startswith('"') else m[0] for m in tokens]
    stack = []
    for i, tok in enumerate(values):
        if tok == '(':
            stack.append([i, 0])
        elif tok == ',' and stack:
            stack[-1][1] += 1
        elif tok == ')' and stack:
            opening, commas = stack.pop()
            start = opening - 1
            if start < 0 or values[start] not in OPERATIONS or commas != 1:
                continue
            offset = tokens[start].start()
            prefix = stmt.text[:offset]
            col = offset - prefix.rfind('\n') if '\n' in prefix else stmt.column + offset
            outer = [(values[j-1], arg) for j, arg in stack if j]
            if any(name in OPERATIONS and arg for name, arg in outer) or '对全部为' in prefix or '对任意为' in prefix:
                context = '外层迭代上下文'
            elif any(name in ('逐帧更新', '单次赋值') for name, _ in outer):
                context = '特殊求值时机'
            elif any(x in ('?', '&&', '||') for x in values[:start] + values[i+1:]):
                context = '分支或短路求值'
            else:
                context = ''
            yield tuple(values[start:i+1]), stmt.line + prefix.count('\n'), col, context


def _purity(tokens):
    """白名单仅接受固定值、普通变量及纯数组/算术操作。未知词一律不保证可缓存。"""
    deps = set()
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t in ('全局', '事件玩家') and tokens[i+1:i+2] == ('.',) and i+2 < len(tokens):
            deps.add(t + '.' + tokens[i+2])
            i += 3
            continue
        if t in PURE and tokens[i+1:i+2] == ('(',):
            pass
        elif t in LITERALS or t.isdecimal() or t in ('(', ')', '[', ']', ',', '+', '-', '*',
                                                     '/', '%', '^', '==', '!=', '>=', '<=', '>', '<', '!', '&&', '||', '?', ':'):
            pass
        elif t == '.' and tokens[i-1].isdecimal() and i+1 < len(tokens) and tokens[i+1].isdecimal():
            pass
        else:
            return None
        i += 1
    return sorted(deps)


def _regions(uses, writes, first_action, deps):
    """把同形位置分成可独立复用的段。写入在右值求值之后才使前一个缓存失效。"""
    groups, current, reasons = [], [], set()
    for j, u in enumerate(uses):
        if u.index < first_action or u.context or not writes[u.index]:
            reasons.add(u.context or ('规则条件' if u.index < first_action else '非简单赋值或动态参数'))
            current = []
            continue
        if current:
            before = uses[current[-1]].index
            for target in writes[before:u.index]:
                if not target or target in deps:
                    reasons.add('依赖被写入' if target else '有控制流、等待或其他动作')
                    current = []
                    break
        if not current:
            groups.append(current)
        current.append(j)
    return [g for g in groups if len(g) >= 2], reasons


def analyze_rule(rule, loops, add):
    """给每个相同调用提供一组位置；跨边界只展示上下文，不建议直接提取。"""
    boundary = len(rule.conditions)
    items = rule.conditions + rule.actions
    groups = defaultdict(list)
    writes = [_write(stmt.text) for stmt in items]
    # 跳转可能从中间进入计算区间。不要在这类动作表中建议插入新的赋值。
    jumps = any(re.match(r'^(?:根据条件)?跳过', stmt.text) for stmt in rule.actions)
    total, covered = defaultdict(int), defaultdict(int)
    for i, stmt in enumerate(items):
        if not CALL.search(stmt.text):
            continue
        for key, line, col, context in _calls(stmt):
            if jumps:
                context = '动作表含跳转'
            elif FLOW.match(stmt.text):
                context = '控制流或等待'
            groups[key].append(Use(i, stmt, line, col, context))
            total[i] += 1

    for key, uses in groups.items():
        deps = _purity(key)
        segments, reasons = _regions(uses, writes, boundary, deps or ())
        op = OPERATIONS[key[0]]
        loop = loops.get(uses[0].index - boundary, (None,))[0]
        if len(uses) == 1:
            u = uses[0]
            if (deps != [] or not loop or not writes[u.index] or u.context
                    or loop["kind"].startswith("For")):
                continue
            segments = [[0]]
        if deps is None:
            segments = []
            reasons.add('动态状态、间接引用或未知运算')
        if not segments:
            code, cache = 'array-context', 'review'
            reason = f'{op}表达式有 {len(uses)} 个相同位置，未确认可复用'
            advice = '先核对是否会重复求值。' + '、'.join(sorted(reasons)) + '，不要直接共用缓存。'
        else:
            code = 'array-repeat' if len(uses) > 1 else 'array-invariant'
            cache = 'per-pass' if deps else 'constant'
            first = uses[segments[0][0]]
            loop = loops.get(first.index - boundary, (None,))[0]
            locations = '；'.join('、'.join(f'{uses[i].line}:{uses[i].column}' for i in g[:4])
                                    + (' 等' if len(g) > 4 else '') for g in segments[:3])
            if code == 'array-invariant':
                reason = f'循环内的{op}只依赖常量'
            else:
                count = sum(map(len, segments))
                reason = f'{op}表达式有 {count} 处可在各自连续区间内复用（行:列 {locations}）'
            if deps:
                advice = ('每段在首次使用前计算一次，仅在本轮相同玩家上下文复用。'
                          '依赖为 ' + '、'.join(deps) + '。跨轮复用前，确保任一依赖变化时都能刷新。')
            else:
                advice = '输入和计算只含常量，可在首次使用前预计算，避免重复构造。'
            if op == '排序':
                advice += '如依赖同键元素的相对次序，请先核对并列项。'
            for g in segments:
                for j in g:
                    covered[uses[j].index] += 1
        anchor = uses[segments[0][0]] if segments else uses[0]
        add(anchor.statement, code, reason, advice, bool(segments), loop,
            operation=op, cache=cache, dependencies=deps, occurrences=len(uses), call_line=anchor.line,
            locations=[dict(line=u.line, column=u.column, statement_line=u.statement.line,
                            section='条件' if u.index < boundary else '动作') for u in uses],
            reuse_groups=segments, barriers=sorted(reasons))
    return {i-boundary for i in total if total[i] == covered[i]}
