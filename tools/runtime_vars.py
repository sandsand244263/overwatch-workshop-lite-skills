"""工坊变量与赋值语句解析。"""
import re
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

import core

REF = re.compile(r'(?<![\w.])(全局|事件玩家)\s*\.\s*([a-zA-Z_]\w*)')
ASSIGN = re.compile(r'(全局|事件玩家)\s*\.\s*(\w+)\s*(?:\[(.*)\]\s*)?([+*/%^-]?=)(?!=)\s*(.*)', re.S)
METHOD = re.compile(r'(在索引处)?(设置|修改)(全局|玩家)变量')
BRANCH = re.compile(r'^(?:If\s*\(|Else|While\s*\(|For\b|End$)')
BARRIER = re.compile(r'^(?:调用子程序|开始规则|循环|如条件为|根据条件|跳过|继续|中断|中止|持续追踪|追踪|停止追踪)')
NUMBER = re.compile(r'-?\d{1,8}(?:\.0+)?')
MAX_ITEMS = 1000


@dataclass(frozen=True)
class Write:
    dest: str
    op: str
    rhs: str
    index: str = ""


def call(code):
    name, sep, tail = code.partition("(")
    if sep and tail.endswith(")"):
        return name.strip(), core.split_args(tail[:-1])
    return "", []


def write(code):
    m = ASSIGN.fullmatch(code)
    if m:
        scope, key, index, op, rhs = m.groups()
        return Write(scope + "." + key, op, rhs.strip(), (index or "").strip())
    name, args = call(code)
    m = METHOD.fullmatch(name)
    if not m:
        return None
    indexed, kind, scope = m.groups()
    if scope == "玩家":
        if not args or args.pop(0) != "事件玩家":
            return None
        scope = "事件玩家"
    if len(args) != 2 + bool(indexed) + (kind == "修改"):
        return None
    key = args.pop(0)
    index = args.pop(0) if indexed else ""
    return Write(scope + "." + key, args[0] if kind == "修改" else "=", args[-1], index)


def integer(s):
    return int(float(s)) if NUMBER.fullmatch(s) else None


def var(s):
    m = REF.fullmatch(s)
    return ".".join(m.groups()) if m else None


DECIMAL = re.compile(r"-?[0-9]{1,10}(?:[.][0-9]{1,12})?")


def number(s):
    return Decimal(s) if DECIMAL.fullmatch(s) else None


def rounded(n):
    return int(n.to_integral_value(rounding=ROUND_HALF_UP)) if n is not None else None


def slot(index):
    if not index:
        return None
    n = rounded(number(index))
    return n if n is not None else "?"
