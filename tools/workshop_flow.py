"""校验和性能分析共用的规则分段及动作块配对。调用方传入等长遮罩。"""
import re
from bisect import bisect_right
from dataclasses import dataclass, field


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
    subroutine: str = ""


RULE = re.compile(r'(禁用\s*)?规则\s*\(\s*("[^"]*")\s*\)\s*$')
LABEL = re.compile(r'^\s*(?:"\s*"\s*)*')
OPEN = re.compile(r'^(If|While|For(?:\s+(?:全局变量|玩家变量))?)\s*\(')
BACK = re.compile(r'^(?:循环$|根据条件循环\s*\(|如条件为[“”](?:真|假)[“”]则循环$)')


def parse_rules(text, masked):
    """借用 Lite 的等长遮罩，按大括号和分号定位，兼容折行和同一行多条动作。"""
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
            elif frames[-1] == "事件" and rule.event == "子程序" and not rule.subroutine:
                rule.subroutine = code
            elif frames[-1] in ("条件", "动作"):
                target = rule.conditions if frames[-1] == "条件" else rule.actions
                pos = offset + skip
                target.append(Statement(bisect_right(breaks, pos) + 1, code,
                                        text[pos:pos + len(code)], pos - text.rfind("\n", 0, pos)))
    return rules


@dataclass
class Blocks:
    spans: list         # (起点, 终点, 类型)，只含闭合循环和显式回跳
    conditional: list   # 各动作是否处于 If 内
    unclosed: list      # (类型, 起点)，只保留未闭合的循环，允许末尾省略 If 的 End


def blocks(actions):
    """配对 End。分支内的等待不代表每轮都会等，保留上下文供人工复查。"""
    stack, spans, conditional = [], [], []
    if_depth = 0
    for i, stmt in enumerate(actions):
        s = stmt.text
        conditional.append(if_depth > 0)
        match = OPEN.match(s)
        if match:
            stack.append((match[1], i))
            if match[1] == "If":
                if_depth += 1
        elif s == "End" and stack:
            kind, first = stack.pop()
            if kind == "If":
                if_depth -= 1
            else:
                spans.append((first, i, kind))
        elif BACK.match(s):
            spans.append((0, i, "回到开头"))
    return Blocks(spans, conditional, [(kind, i) for kind, i in stack if kind != "If"])
