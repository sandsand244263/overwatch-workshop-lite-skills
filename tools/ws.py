#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkshopLite 唯一入口。

  python tools/ws.py check  模式.ow [更多文件...]     校验
  python tools/ws.py count  模式.ow                   元素数估算
  python tools/ws.py 知道 创建HUD文本                查一个元素的六段事实（身份/参数/能出现在哪/取值/已知坑/出处）
  python tools/ws.py defaults 创建HUD文本              查参数默认值（省略时游戏用什么）
  python tools/ws.py publish 模式.ow --outdir out [--obf numbers,vars]
  python tools/ws.py readlog [--list|--raw|--expect c1=2|--watch]  读工坊日志（自动落盘，不用用户复制）
  python tools/ws.py gen --src 导出目录                 重新生成 data/
  python tools/ws.py diff --prev 旧导出 --cur 新导出     全量对照

数据永远从 data/ 读；docs/ 里是数据里没有的规则。
"""
import argparse
import csv
import os
import sys
import tempfile
import json
import re

TOOLS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TOOLS)
DATA = os.path.join(ROOT, "data")
REPO = "sandsand244263/overwatch-workshop-lite-skills"
sys.path.insert(0, TOOLS)

import console  # noqa: E402

console.harden()  # 管道/GBK 控制台里 ✓ ✗ 会 UnicodeEncodeError，见 console.py

import core  # noqa: E402
import local_paths  # noqa: E402


def load():
    sigs, labels, _opts = core.load_signatures(os.path.join(DATA, "signatures.md"))
    settings = core.load_settings_schema(os.path.join(DATA, "settings.tsv"))
    return sigs, labels, settings


def _ext():
    """扩展成本表 + 解锁选项表（缓存，避免每次 check 重读）。"""
    global _EXT_CACHE
    try:
        return _EXT_CACHE
    except NameError:
        pass
    _EXT_CACHE = core.load_extensions(os.path.join(DATA, "extensions.tsv"),
                                      os.path.join(DATA, "extension-values.tsv"))
    return _EXT_CACHE


def _base_options():
    global _OPT_CACHE
    try:
        return _OPT_CACHE
    except NameError:
        pass
    _OPT_CACHE = set()
    p = os.path.join(DATA, "dropdown-options.tsv")
    if os.path.isfile(p):
        with open(p, encoding="utf-8") as f:
            next(f, None)
            for line in f:
                c = line.rstrip("\n").split("\t")
                if len(c) > 1:
                    _OPT_CACHE.add(c[1].strip())
    return _OPT_CACHE


LAST_CHECK = {}   # cmd_check 最近一次统计，供 check-all 打正样本汇总


def _group_by_msg(items, keep_lines=6):
    """同一条文案的报错合成一组：[(文案, 前几个行号, 总处数)]，按首次出现排序。

    为什么要有它：导出文件里同一句文案能刷 54 遍（「主要攻击模式」是布尔项…
    实际只有 9 类）。逐条刷屏对人是一屏红字，对 agent 是几百 token 的重复。
    行号不丢：同一类里给前 6 个行号 + 总处数，要全部行号走 --json。
    """
    order, groups = {}, []
    for ln, level, msg in items:
        if msg in order:
            groups[order[msg]][1].append(ln)
        else:
            order[msg] = len(groups)
            groups.append((msg, [ln]))
    return [(msg, lines[:keep_lines], len(lines)) for msg, lines in groups]


def _fmt_line_list(lines, total):
    seg = ", ".join("?" if ln in (None, "") else str(ln) for ln in lines)
    if total > len(lines):
        return "第 %s … 行（共 %d 处）" % (seg, total)
    return "第 %s 行" % seg


def _checked_rule_count():
    """「已验 N 条」的 N：本次实际跑的 check_* 数量。

    运行时数（dir(core)），不写死 —— 加一条检查，输出自己跟着变。
    """
    return len([n for n in dir(core) if n.startswith("check_")])


def _load_coverage_gaps():
    """读 data/coverage-gaps.tsv（手工表）：gap / trigger / text / evidence。

    只写「本地确实验不了、要导入或实机才能定」的盲区；每行 evidence 必须指向
    已发生的 issue 或实测记录（与 docs/validator-coverage.md「还不查」同源）。
    """
    global _GAPS_CACHE
    try:
        return _GAPS_CACHE
    except NameError:
        pass
    _GAPS_CACHE = []
    path = os.path.join(DATA, "coverage-gaps.tsv")
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            for row in csv.DictReader(f, delimiter="\t"):
                if (row.get("gap") or "").strip() and (row.get("trigger") or "").strip():
                    _GAPS_CACHE.append(row)
    return _GAPS_CACHE


def _corpus_seen():
    """data/action-blocks.tsv 里「语料出现次数 > 0」的元素名 —— 本地真有样本的写法。

    用出现次数，不用 format-spec-corpus.tsv 的 subject：那张表只收格式规范样本，
    真实语料里常见的值函数（`地图工坊设置整数` 等）并不在 subject 列里，拿它判「没见过」会误报。
    """
    global _CORPUS_SEEN
    try:
        return _CORPUS_SEEN
    except NameError:
        pass
    _CORPUS_SEEN = set()
    path = os.path.join(DATA, "action-blocks.tsv")
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            for row in csv.DictReader(f, delimiter="	"):
                try:
                    n = int((row.get("语料出现次数") or "0").strip() or 0)
                except ValueError:
                    n = 0
                nm = (row.get("元素名") or "").strip()
                if nm and n > 0:
                    _CORPUS_SEEN.add(nm)
    return _CORPUS_SEEN


def _has_multiline_string(text):
    """文件里有没有跨行字符串：上一行行末还在引号里，下一行就是续行。"""
    in_str = False
    for line in text.split("\n"):
        was = in_str
        in_str = core._ends_in_string(line, in_str)
        if was:
            return True
    return False


def _unseen_calls(masked, limit=5):
    """语料表里没出现过的调用名（行首的块头不算：规则(…) / 子程序(…)）。

    名字在签名表里合法、只是语料没有样本 —— 这是「本地没样本」，不是错误。
    """
    known = _corpus_seen()
    if not known:
        return []
    out = []
    for m in re.finditer(r'([一-鿿A-Za-z_][\w一-鿿]*)\s*\(', masked):
        name = m.group(1).strip()
        if not name or name in known or name in out or name in ("规则", "子程序"):
            continue
        line_start = masked.rfind("\n", 0, m.start()) + 1
        if not masked[line_start:m.start()].strip():
            continue
        out.append(name)
        if len(out) >= limit:
            break
    return out


def _coverage(path, text):
    """这次「已验多少条 / 没验哪几类」，文本输出与 --json 共用一份。"""
    masked = core.mask_text(text)
    est = None
    gaps = []
    for row in _load_coverage_gaps():
        trig = (row.get("trigger") or "").strip()
        hits = []
        if trig == "multiline-string":
            if _has_multiline_string(text):
                hits = ["跨行字符串"]
        elif trig == "runtime-element":
            runtime = set(re.findall(r"(添加至数组|等待直到)\s*\(", masked))
            if next(core.iter_append_ops(masked), None) is not None:
                runtime.add("添加至数组")
            hits = sorted(runtime)
        elif trig == "element-estimate>20000":
            if est is None:
                try:
                    from element_count2 import estimate2
                    est = estimate2(path)
                except Exception:
                    est = -1
            if est > 20000:
                hits = ["约 %d 个元素" % est]
        elif trig == "corpus-unseen":
            hits = _unseen_calls(masked)
        if hits:
            gaps.append({"gap": (row.get("gap") or "").strip(),
                         "text": (row.get("text") or "").strip(),
                         "evidence": (row.get("evidence") or "").strip(),
                         "hits": hits})
    return {"checked": _checked_rule_count(), "gaps": gaps}


def cmd_check(args):
    """校验。默认输出分三段：必改（会挡导入）/ 未验（本地看不见的盲区）/ 提示。

    --json 时只输出结构化结果，供编辑器与 CI 使用；没有必改的文件带 coverage 字段。
    """
    global LAST_CHECK
    sigs, labels, settings = load()
    failed = 0
    seen = 0
    report = []
    for path in args.files:
        seen += 1
        name = os.path.basename(path)
        if not os.path.isfile(path):
            if getattr(args, "json", False):
                report.append({"file": path, "error": "找不到文件"})
            else:
                print("[错误] 找不到 %s" % path)
            failed += 1
            continue
        problems = core.full_lint(path, DATA, strict=getattr(args, "strict", False))
        errors = [p for p in problems if p[1] == "error"]
        warns = [p for p in problems if p[1] != "error"]
        if errors:
            failed += 1
        # 有必改时输出保持原样（先修）；三态只在没有必改时给。
        cov = None
        if not errors:
            text, _enc = core.read_text(path)
            cov = _coverage(path, text)

        if getattr(args, "json", False):
            entry = {
                "file": path,
                "ok": not errors,
                "errors": [{"line": p[0], "level": p[1], "message": p[2],
                            "fix": core.suggest(p[2])} for p in errors],
                "warnings": [{"line": p[0], "level": p[1], "message": p[2],
                              "fix": core.suggest(p[2])} for p in warns],
            }
            if cov is not None:
                entry["coverage"] = cov
            report.append(entry)
            continue

        if errors:
            groups = _group_by_msg(errors)
            kinds = ["%d 类" % len(groups)] if len(groups) < len(errors) else []
            if warns:
                kinds.append("另有 %d 条提示，可以先不管" % len(warns))
            print("✗ %s：%d 个问题会导致导入失败%s"
                  % (name, len(errors), "（%s）" % "，".join(kinds) if kinds else ""))
            print("\n  ── 必改 ──")
            for msg, lines, total in groups:
                # 同类 >1 时只印第一句（「哪个键、错在哪」），依据长尾在 --json / docs 里；
                # 单条仍给全文，手写文件要的是细节
                shown = msg if total == 1 else msg.split("——")[0].rstrip("。")
                if total == 1:
                    print("  第 %s 行：%s" % (lines[0] if lines[0] not in (None, "") else "?", shown))
                    tip = core.suggest(msg)
                else:
                    print("  %s：%s" % (_fmt_line_list(lines, total), shown))
                    tip = core.suggest(msg)
                if tip:
                    print("      → %s" % tip)
            if warns:
                print("\n  ── 提示（多半不用改） ──")
                for ln, level, msg in warns[:args.max_warn]:
                    print("  第 %s 行：%s" % (ln if ln else "?", msg))
                if len(warns) > args.max_warn:
                    print("  …还有 %d 条，用 --max-warn 调大或 --json 看全部" % (len(warns) - args.max_warn))
        else:
            gap_names = [g["gap"] for g in cov["gaps"]]
            print("✓ %s：没发现必改问题（已验 %d 条 / 未验 %d 类）"
                  % (name, cov["checked"], len(gap_names)))
            print("  未验：%s" % ("、".join(gap_names) if gap_names else "无（这次没命中已知盲区）"))
            if warns:
                print("  提示 %d 条（不影响导入）" % len(warns))
            else:
                print("  提示 0 条")
            for ln, level, msg in warns[:args.max_warn]:
                print("  第 %s 行：%s" % (ln if ln else "?", msg))
                tip = core.suggest(msg)
                if tip:
                    print("      → %s" % tip)
            if len(warns) > args.max_warn:
                print("  …还有 %d 条提示" % (len(warns) - args.max_warn))
        _print_update_hint()

    if getattr(args, "json", False):
        print(json.dumps(report, ensure_ascii=False, indent=2))
    LAST_CHECK = {"total": seen, "failed": failed}
    return 1 if failed else 0


def cmd_check_all(args):
    import glob
    files = sorted(glob.glob(os.path.join(ROOT, "tools", "probes", "*.ow"))) + \
            sorted(glob.glob(os.path.join(ROOT, "tools", "probes", "calib", "*.ow"))) + \
            sorted(glob.glob(os.path.join(ROOT, "tools", "probes", "samples", "*.ow")))
    rc = cmd_check(type("A", (), {"files": files, "max_warn": 20, "json": False})())
    # 正样本汇总必须打出来：以前只有每个文件的 ✓/✗ 和最后的反向用例统计，
    # 正样本失败时结论行看不出问题（2026-10-23 golden.ow 就因此漏过一次）
    st = LAST_CHECK or {}
    print("\n正样本 %d 个：%d 通过 / %d 失败"
          % (st.get("total", 0), st.get("total", 0) - st.get("failed", 0), st.get("failed", 0)))
    if st.get("failed"):
        rc = 1

    # 反向用例：坏文件必须报出预期错误，没报出来就是校验器退化
    neg_dir = os.path.join(ROOT, "tools", "probes", "negative")
    manifest = os.path.join(neg_dir, "expect.tsv")
    if os.path.isfile(manifest):
        print("\n反向用例（应当报错）：")
        import csv as _csv
        bad_count = 0
        for r in _csv.DictReader(open(manifest, encoding="utf-8"), delimiter="\t"):
            path = os.path.join(neg_dir, r["file"])
            sigs, labels, settings = load()
            probs = core.lint(path, sigs, labels, settings,
                              event_params=core.load_event_params(os.path.join(DATA, "event-params.tsv")),
                             bare_ok=core.load_bare_ok(os.path.join(DATA, "bare-ok.tsv")),
                             kinds=core.load_element_kinds(os.path.join(DATA, "element-kinds.tsv")),
                             event_param_words=core.load_event_param_words(os.path.join(DATA, "event-param-words.tsv")),
                             setting_ranges=core.load_setting_ranges(os.path.join(DATA, "setting-ranges.tsv")),
                             map_names=core.load_map_names(os.path.join(DATA, "maps.tsv")),
                             dropdowns=core.load_dropdowns(os.path.join(DATA, "param-options.tsv")),
                             strict=getattr(args, "strict", False),
                             extensions=_ext()[0], extension_values=_ext()[1],
                             base_options=_base_options())
            # 反向用例只关心「能不能发现」，error 或 warning 都算
            errs = [p[2] for p in probs]
            hit = any(r["expect"] in e for e in errs)
            print("%s %s：%s" % ("✓" if hit else "✗", r["file"],
                                "已报出预期错误" if hit else "没报出「%s」（实际：%s）" % (r["expect"], errs[:2])))
            if not hit:
                bad_count += 1
                rc = 1
        print("反向用例通过 %d 个，失败 %d 个" % (len(list(_csv.DictReader(open(manifest, encoding="utf-8"), delimiter="\t"))) - bad_count, bad_count))
    return rc


def cmd_baseline(args):
    """比较 data/meta.json 的 build 与游戏当前 build。"""
    import json
    meta_path = os.path.join(DATA, "meta.json")
    data_build = None
    if os.path.isfile(meta_path):
        data_build = json.load(open(meta_path, encoding="utf-8")).get("build")
    game_dir = args.game_dir or os.environ.get("OW_GAME_DIR") or "E:/Overwatch"
    game_build = core.parse_build_info(os.path.join(game_dir, ".build.info"))
    print("数据基线：%s" % (data_build or "未知"))
    print("游戏版本：%s" % (game_build or "读不到（%s/.build.info）" % game_dir))
    if not game_build:
        return 0
    if data_build and game_build != data_build:
        print("→ 版本不一致，建议更新数据（见 workshop-data-update 技能步骤 0）")
        return 1
    print("→ 一致")
    return 0


def cmd_defaults(args):
    """查某函数每个参数的默认值（省略尾部参数时游戏用什么）。"""
    path = os.path.join(DATA, "defaults.tsv")
    if not os.path.isfile(path):
        print("缺少 data/defaults.tsv，先跑 ws.py gen")
        return 2
    rows = [l.rstrip(chr(10)).split("	") for l in open(path, encoding="utf-8") if not l.startswith("func	")]
    for name in args.funcs:
        hit = [r for r in rows if r[0] == name]
        if not hit:
            print("%s：数据里没有这个函数" % name)
            continue
        print("%s：" % name)
        for _f, idx, pname, val in hit:
            print("   第 %d 个参数 %-10s 默认 %s" % (int(idx) + 1, pname, val))
    return 0


# 用 235 KB 真实模式反推：实测 16918 / 估 7668
REAL_WORLD_FACTOR = 2.12

def cmd_map_code(args):
    """查地图的工坊编号（写进 .ow 用）：等于 0xD8<<52 | 变体编号。"""
    rows = []
    for fn in ("map-codes.tsv", "map-codes-derived.tsv"):
        fp = os.path.join(DATA, fn)
        if os.path.isfile(fp):
            with open(fp, encoding="utf-8-sig") as f:
                rows += [x for x in csv.DictReader(f, delimiter="\t")]
    kw = (args.name or "").strip()
    hit = [x for x in rows if kw in x["name"]] if kw else rows
    if not hit:
        print("map-codes.tsv 里没有包含「%s」的地图（目前只收了真实文件里出现过的）" % kw); return 1
    seen = set()
    for x in hit:
        if x["name"] in seen: continue
        seen.add(x["name"])
        print("%-22s %s" % (x["name"], x["code"]))
    return 0


def cmd_count(args):
    """元素数估算：探针级给精确值，真实规模给区间。

    实测依据（43 个标定探针 + 私有仓 corpus/real-totals.tsv 的 5 个真实模式）：
      · 探针级（<2000 元素）：模型偏差 ≤6 个元素，可以直接用
      · 真实模式（6千~3.3万）：模型仍**偏低**，实测倍率 1.006 ~ 1.216
        （−0.6% / −5.3% / −10.8% / −17.8% / −2.8%；S2b 修掉 4 类「整条语句被吞」后
        合计 −9.2% → −5.3%，3/5 进 ±5%，两个离群文件归因不到具体构造）
    所以区间只向上给（×1.00 ~ ×1.23，下界＝实测最低倍率、上界＝实测最高 + 1% 余量），判上限按上界判。
    """
    from element_count2 import estimate2, interval, CAP
    from element_count import estimate, describe
    SMALL = 2000
    for path in args.files:
        name = os.path.basename(path)
        if getattr(args, "legacy", False):
            est, detail = estimate(path, load()[0], load()[1])
            print("%s：预计 %d 个元素（%s）" % (name, est, describe(detail)))
            continue
        est = estimate2(path)
        if est < SMALL:
            print("%s：约 %d 个元素（探针级规模，实测偏差 ≤6 个）" % (name, est))
            print("  离 32768 还很远，估算误差不影响。")
            continue
        lo, hi = interval(est)
        print("%s：模型估 %d，真实值多半在 %d ~ %d" % (name, est, lo, hi))
        print("  （真实模式模型一律偏低，上界按最坏情况算；最终数字以游戏「显示诊断结果 → 总计元素数量」为准）")
        if lo > CAP:
            print("  ✗ 必定超上限：按最低增幅也算到 %d，已过 32768，先压元素（见 docs/cost-patterns.md）" % lo)
        elif hi > CAP:
            print("  ⚠ 可能超上限：最坏情况 %d（超 %d），真实值只要落在 32768 以上就导不进去，别赌"
                  % (hi, hi - CAP))
        else:
            print("  上限 32768，按最坏情况还余 %d 个。" % (CAP - hi))
    return 0


def cmd_doc(a):
    """查官方说明：元素说明 + 参数说明 + 下拉选项说明。"""
    import csv

    def load(name):
        path = os.path.join(DATA, name)
        if not os.path.isfile(path):
            sys.exit("缺少 %s，先跑 python tools/extract_docs.py --export <导出目录>" % path)
        return list(csv.DictReader(open(path, encoding="utf-8"), delimiter="\t"))

    docs = load("element-docs.tsv")
    params = load("param-docs.tsv")
    options = load("dropdown-options.tsv")

    if a.search:
        kw = a.search
        hits = [d for d in docs if kw in d["name"] or kw in d["description"]]
        if not hits:
            print("没有匹配「%s」的元素" % kw)
            return 1
        for d in hits[: a.limit]:
            print("[%s] %s" % (d["kind"], d["name"]))
            if d["description"]:
                print("     %s" % d["description"])
        if len(hits) > a.limit:
            print("\n… 还有 %d 条，用 --limit 调大" % (len(hits) - a.limit))
        return 0

    name = a.name
    hit = [d for d in docs if d["name"] == name]
    if not hit:
        cands = sorted({d["name"] for d in docs if name in d["name"]})[:10]
        print("没有元素叫「%s」%s" % (name, "，相近的有：" + "、".join(cands) if cands else ""))
        return 1

    for d in hit:
        print("=== [%s] %s ===" % (d["kind"], d["name"]))
        print(d["description"] or "（无官方说明）")
        ps = [p for p in params if p["element"] == d["name"] and p["kind"] == d["kind"]]
        if ps:
            print("\n参数：")
        for p in ps:
            flags = []
            if p["default"]:
                flags.append("默认 %s" % p["default"])
            if p["input_type"]:
                flags.append(p["input_type"])
            if p["min"] not in ("", "0.0") or p["max"] not in ("", "0.0"):
                flags.append("范围 %s~%s" % (p["min"], p["max"]))
            print("  %d. %s（%s）" % (int(p["index"]) + 1, p["name"], "，".join(flags)))
            if p["description"]:
                print("       %s" % p["description"])
            if p["options"]:
                opts = p["options"].split("|")
                shown = "、".join(opts[:12]) + ("…" if len(opts) > 12 else "")
                print("       可选：%s" % shown)
                described = [o for o in options if o["dropdown"] == p["dropdown"] and o["description"]]
                for o in described[:4]:
                    print("         - %s：%s" % (o["option"], o["description"]))
        print()
    return 0


def _hn_fmt(row):
    """数值行 → 展示串；非「已解析」的带上置信度，让读的人知道该不该信。"""
    v = (row.get("value") or "").strip()
    unit = (row.get("unit") or "").strip()
    conf = row.get("confidence") or ""
    if not v:
        return "—（%s）" % conf if conf else "—"
    body = "%s%s" % (v, unit)
    return body if conf in ("", "已解析") else "%s（%s）" % (body, conf)


def _stats_from_hero_numbers(a, kw, ab, fd, as_json):
    """stats 的新实现：数据源换成 data/hero-numbers.tsv（面板行 + 0x130 变量节点 + 实机读数）。"""
    import csv
    path = os.path.join(DATA, "hero-numbers.tsv")
    rows = list(csv.DictReader(open(path, encoding="utf-8-sig"), delimiter="\t"))
    limit = getattr(a, "limit", 60)

    # 过滤：技能名/字段名子串；英雄名精确优先、否则当作技能/字段搜索
    def match(r):
        if ab and ab not in r["ability"]:
            return False
        if fd and fd not in r["field"]:
            return False
        return True

    hero_rows = [r for r in rows if r["hero"] == kw]
    if not hero_rows:
        hero_rows = [r for r in rows if kw in r["hero"]]
    pool = [r for r in (hero_rows or rows) if match(r)]
    if not hero_rows and not pool:
        hits = [r for r in rows if kw in r["ability"] or kw in r["field"]]
        pool, hero_rows = hits, []

    if as_json:
        print(json.dumps(pool[:limit], ensure_ascii=False, indent=2))
        return 0 if pool else 1
    if not pool:
        print("没有匹配「%s」的数值。可查英雄：%s"
              % (kw, "、".join(sorted({r["hero"] for r in rows}))))
        return 1

    if hero_rows:
        hero = hero_rows[0]["hero"]
        attrs = [r for r in pool if r["scope"] == "英雄属性"]
        skills = [r for r in pool if r["scope"] != "英雄属性"]
        if attrs:
            print("=== %s 英雄属性 ===" % hero)
            for r in attrs:
                print("  %-20s %s" % (r["field"], _hn_fmt(r)))
            print()
        if skills:
            print("=== %s 技能数值 ===" % hero)
            cur = None
            for r in skills[:limit]:
                if r["ability"] != cur:
                    cur = r["ability"]
                    print("  [%s]" % cur)
                print("    %-26s %s" % (r["field"], _hn_fmt(r)))
            if len(skills) > limit:
                print("  … 还有 %d 条，用 --limit 调大" % (len(skills) - limit))
            print()
    else:
        print("=== 匹配「%s」的数值（%d 条）===" % (kw, len(pool)))
        for r in pool[:limit]:
            print("  %-8s %-12s %-22s %s" % (r["hero"], r["ability"] or "（英雄级）", r["field"], _hn_fmt(r)))
        if len(pool) > limit:
            print("  … 还有 %d 条，用 --limit 调大" % (len(pool) - limit))
        print()

    n_ok = sum(1 for r in pool if r["confidence"] == "已解析")
    n_est = sum(1 for r in pool if r["confidence"] == "推定")
    n_gap = sum(1 for r in pool if r["confidence"] in ("缺失", "未解析", "存疑"))
    print("数据来源：客户端 154905 导出 + 实机读数 + 第三方旁证；置信度 已解析 %d / 推定 %d / 待定 %d"
          % (n_ok, n_est, n_gap))
    print("判据顺序：实机读数 > 本次导出 > 补丁记录 > 第三方（详见 docs/hero-numbers.md）")
    return 0


def cmd_nums(a):
    """按字段横查：这个字段全英雄都填了什么（例：ws.py nums --field 射速）。"""
    import csv
    path = os.path.join(DATA, "hero-numbers.tsv")
    if not os.path.isfile(path):
        sys.exit("缺少 %s（先跑 tools/gen_hero_numbers.py）" % path)
    rows = list(csv.DictReader(open(path, encoding="utf-8-sig"), delimiter="\t"))
    fld = (getattr(a, "field", "") or "").strip()
    hero = (getattr(a, "hero", "") or "").strip()
    conf = (getattr(a, "conf", "") or "").strip()
    pool = rows
    if fld:
        pool = [r for r in pool if fld in r["field"]]
    if hero:
        pool = [r for r in pool if hero in r["hero"]]
    if conf:
        pool = [r for r in pool if r["confidence"] == conf]
    if getattr(a, "json", False):
        print(json.dumps(pool[: a.limit], ensure_ascii=False, indent=2))
        return 0 if pool else 1
    if not pool:
        print("没有匹配的数值（共 %d 行）。字段名可查：ws.py nums --list-fields" % len(rows))
        return 1
    if getattr(a, "list_fields", False):
        from collections import Counter
        for f, n in Counter(r["field"] for r in pool).most_common(a.limit):
            print("%-28s %d" % (f, n))
        return 0
    print("=== 「%s」匹配 %d 条 ===" % (fld or hero or "*", len(pool)))
    for r in pool[: a.limit]:
        print("  %-8s %-12s %-24s %s" % (r["hero"], r["ability"] or "（英雄级）", r["field"], _hn_fmt(r)))
    if len(pool) > a.limit:
        print("  … 还有 %d 条，用 --limit 调大" % (len(pool) - a.limit))
    return 0


def cmd_stats(a):
    """查英雄/技能数值（来自客户端 STU 数据）。"""
    import csv

    def load(name):
        path = os.path.join(DATA, name)
        if not os.path.isfile(path):
            sys.exit("缺少 %s" % path)
        return list(csv.DictReader(open(path, encoding="utf-8"), delimiter="\t"))

    heroes = load("hero-stats.tsv")
    abilities = load("ability-stats.tsv")
    dmg = load("ability-values.tsv") if os.path.isfile(os.path.join(DATA, "ability-values.tsv")) else (load("ability-damage.tsv") if os.path.isfile(os.path.join(DATA, "ability-damage.tsv")) else [])
    kw = a.name
    ab = (getattr(a, "ability", "") or "").strip()
    fd = (getattr(a, "field", "") or "").strip()
    as_json = getattr(a, "json", False)

    # 首选新表（data/hero-numbers.tsv：面板行 + 0x130 变量节点 + 实机读数，带置信度）；
    # 没有这张表时退回老实现（hero-stats/ability-stats/ability-values 三张旧表）。
    if os.path.isfile(os.path.join(DATA, "hero-numbers.tsv")):
        return _stats_from_hero_numbers(a, kw, ab, fd, as_json)

    # 带 --ability / --field 时走「过滤清单」：不按英雄名收敛，直接给匹配行
    if ab or fd:
        pool = [r for r in dmg if r.get("ability") != "英雄属性" and (r.get("value") or "").strip()]
        if ab:
            pool = [r for r in pool if ab in r["ability"]]
        if fd:
            pool = [r for r in pool if fd in r["field"]]
        if any(r["hero"] == kw for r in heroes):
            pool = [r for r in pool if r["hero"] == kw]
        if as_json:
            print(json.dumps(pool[: a.limit], ensure_ascii=False, indent=2))
            return 0 if pool else 1
        if not pool:
            print("没有匹配 技能≈%s / 字段≈%s 的数值（共 %d 行全量）" % (ab or "*", fd or "*", len(dmg)))
            return 1
        print("=== 匹配「%s」的数值（%d 条）===" % (" / ".join(x for x in (ab, fd) if x), len(pool)))
        cur = None
        for r in sorted(pool, key=lambda x: (x["hero"], x["ability"], x["field"]))[: a.limit]:
            key = "%s / %s" % (r["hero"], r["ability"])
            if key != cur:
                cur = key
                print("  [%s]" % key)
            print("    %-24s %s %s" % (r["field"], r["value"], r["unit"]))
        if len(pool) > a.limit:
            print("  … 还有 %d 条，用 --limit 调大" % (len(pool) - a.limit))
        return 0

    hh = [r for r in heroes if r["hero"] == kw] or [r for r in heroes if kw in r["hero"]]
    aa = [r for r in abilities if r["hero"] == kw] or [r for r in abilities if kw in r["hero"] or kw in r["ability"]]
    dd = [r for r in dmg if r["hero"] == kw and r["ability"] != "英雄属性" and r["value"].strip()] or \
         [r for r in dmg if (kw in r["hero"] or kw in r["ability"]) and r["ability"] != "英雄属性" and r["value"].strip()]

    if as_json:
        print(json.dumps({"query": kw, "hero": hh, "abilities": aa, "values": dd[: a.limit]},
                         ensure_ascii=False, indent=2))
        return 0 if (hh or aa or dd) else 1
    if not hh and not aa:
        # 退化为全局搜索：技能名 / 字段名
        hits = [r for r in dmg if kw in r["ability"] or kw in r["field"]]
        if hits:
            print("=== 含「%s」的数值（%d 条）===" % (kw, len(hits)))
            cur = None
            for r in sorted(hits, key=lambda x: (x["hero"], x["ability"]))[: a.limit]:
                key = "%s / %s" % (r["hero"], r["ability"])
                if key != cur:
                    cur = key
                    print("  [%s]" % key)
                print("    %-22s %s %s" % (r["field"], r["value"], r["unit"]))
            if len(hits) > a.limit:
                print("  … 还有 %d 条，用 --limit 调大" % (len(hits) - a.limit))
            return 0
        print("没有「%s」的数值。可查英雄：%s" % (kw, "、".join(sorted({r["hero"] for r in heroes}))))
        return 1

    if hh:
        print("=== %s 英雄属性 ===" % hh[0]["hero"])
        for r in hh:
            ev = r.get("evidence", "")
            mark = "（推定）" if ("推定" in ev and "面板校准" not in ev) else ""
            print("  %-8s %s %s%s" % (r["field"], r["value"], r["unit"], mark))
        print()
    if dd:
        print("=== %s 技能数值（技能面板行）===" % dd[0]["hero"])
        cur = None
        for r in sorted(dd, key=lambda x: (x["ability"], x["field"])):
            if r["ability"] != cur:
                cur = r["ability"]
                print("  [%s]" % cur)
            raw = r["value"].strip()
            unit = r["unit"]
            if raw == "-0.5":
                val, unit = "不适用（哨兵值 -0.5）", ""
            else:
                val = raw
                try:
                    fv = float(raw)
                    ratio_field = any(k in r["field"] for k in ("加成", "减免", "抗性", "倍率", "转化比例", "惩罚"))
                    if "%" in unit and abs(fv) <= 1 and fv != 0 and ratio_field:
                        val = "%s（= %g%%）" % (raw, fv * 100)
                except ValueError:
                    pass
            print("    %-24s %s %s" % (r["field"], val, unit))
        print()
    if aa:
        hero = aa[0]["hero"]
        print("=== %s 技能数值 ===" % hero)
        cur = None
        for r in sorted(aa, key=lambda x: x["ability"]):
            if r["ability"] != cur:
                cur = r["ability"]
                print("  [%s]" % cur)
            print("    %-26s %s %s" % (r["field"], r["value"], r["unit"]))
        print()
    gp = os.path.join(DATA, "global-passives.tsv")
    if os.path.isfile(gp):
        import csv as _csv
        seen = []
        for r in _csv.DictReader(open(gp, encoding="utf-8"), delimiter="\t"):
            if r["value"].strip() and r["field"] not in seen:
                seen.append(r["field"])
                print("全局被动：%s %s%s（所有英雄）" % (r["field"], r["value"], r["unit"]))
        if seen:
            print()
    print("数据来源：客户端 STU 数据（health/cooldown/magazine 等）；伤害类字段覆盖不全，见 docs/hero-stats.md")
    return 0


SCAFFOLD_SETTINGS = [
    "设置", "{",
    "\t模式", "\t{", "\t\t死斗", "\t\t{",
    "\t\t\t启用地图", "\t\t\t{", "\t\t\t\t地图工坊室内 972777519512064577", "\t\t\t}",
    "\t\t\t获胜得分: 20",
    "\t\t}",
    # 综合 层：即时开赛 + 随机英雄复生，省掉「英雄集结」那一屏手动确认
    "\t\t综合", "\t\t{", "\t\t\t游戏模式开始: 即时", "\t\t\t随机英雄复生: 开启", "\t\t}",
    "\t}", "}",
]


def cmd_scaffold(a):
    """生成最小测试骨架。

    默认死斗 + 地图工坊室内；其它模式默认**不写地图**——工坊室内是空房、没有目标点，
    需要目标的模式（占领要点/机动推进/攻防阵线）用它会被游戏判为「无效的地图设置」。
    需要指定时用 --map。
    """
    mode = getattr(a, "mode", "死斗") or "死斗"
    want_map = getattr(a, "map", None)
    if mode == "死斗" and not want_map:
        want_map = "地图工坊室内 972777519512064577"
    if mode == "死斗" and want_map == "地图工坊室内 972777519512064577":
        lines = list(SCAFFOLD_SETTINGS)
    else:
        block = build_settings_block(mode, hero=None, lobby=False, allow_all=False)
        lines = block.replace("\r\n", "\n").rstrip("\n").split("\n")
        if want_map:
            for i, ln in enumerate(lines):
                if ln.strip() == mode:
                    j = i + 1
                    while j < len(lines) and lines[j].strip() == "":
                        j += 1
                    at = (j + 1) if (j < len(lines) and lines[j].strip() == "{") else (i + 1)
                    lines[at:at] = ["\t\t\t启用地图", "\t\t\t{",
                                    "\t\t\t\t" + want_map, "\t\t\t}"]
                    break

    lines += ["", '规则("%s")' % a.rule, "{", "\t事件", "\t{",
              "\t\t持续 - 每名玩家;", "\t\t双方;", "\t\t全部;", "\t}", "",
              "\t动作", "\t{",
              "\t\t隐藏英雄HUD(事件玩家);",
              "\t\t隐藏游戏模式HUD(事件玩家);",
              "\t\t开始镜头(事件玩家, 矢量(0, 50, 0), 矢量(0, 200, 0), 100);   // 工位隐蔽：镜头移到空白处，画面里没有角色",
              '\t\t记入查看器(自定义字符串("[%s] 开始"));' % a.rule,
              "\t}", "}", ""]
    text = "\r\n".join(lines) + "\r\n"
    if a.out:
        open(a.out, "w", encoding="utf-8", newline="").write(text)
        print("已写入 %s（%d 行，模式 %s，地图 %s）"
              % (a.out, text.count("\n"), mode, want_map or "未指定"))
    else:
        print(text)
    return 0



def cmd_selftest(args):
    """工具自身的体检：同名函数重复定义会让旧版本静默生效（已踩过一次）。

    同时检查版本号一致性：SKILL.md / VERSION / marketplace.json 三处不一致，
    会让自更新判断错乱（升不上去或反复提示）。
    """
    import ast, collections, glob, os
    here = os.path.dirname(os.path.abspath(__file__))
    bad = 0
    for f in sorted(glob.glob(os.path.join(here, "*.py"))):
        src = open(f, encoding="utf-8").read()
        try:
            tree = ast.parse(src)
        except SyntaxError as e:
            print("✗ %s 语法错误：%s" % (os.path.basename(f), e))
            bad += 1
            continue
        names = [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))]
        dup = {k: v for k, v in collections.Counter(names).items() if v > 1}
        if dup:
            print("✗ %s 重复定义（后定义的会静默生效）：%s" % (os.path.basename(f), dup))
            bad += 1
    # 名单 ⇄ 元素表 的差集（v16 战役 B）：硬编码的动作/事件/模式名单要和 data/ 的表对得上，
    # 「故意不收」的写进 tools/name-list-whitelist.tsv（带理由与依据），否则这条断言会红。
    try:
        sys.path.insert(0, here)
        import name_lists as _nl
        fails, summary = _nl.check()
        if fails:
            for f in fails[:6]:
                print("✗ " + f)
            if len(fails) > 6:
                print("✗ …还有 %d 条（跑 python tools/name_lists.py 看全部）" % (len(fails) - 6))
            bad += 1
        else:
            print("· " + summary + "，通过")
    except Exception as e:
        print("✗ 名单差集断言自身出错：%s" % e)
        bad += 1
    # 文档里的 E 编号必须真存在（docs 引了 EVIDENCE.md 里没有的编号 = 编造依据）
    # v17-批 5：把「文档说依据是 E-xx」这件事也变成机器可判——图纸上一写、代码里没依据、
    # 证据库里也没有，就会一路传下去没人发现。
    try:
        import re as _re2
        import anchors as _anchors
        ids = _anchors._evidence_ids()
        root = os.path.dirname(here)
        scanned = [os.path.join(root, "SKILL.md"), os.path.join(root, "CHANGELOG.md")]
        scanned += sorted(glob.glob(os.path.join(root, "docs", "*.md")))
        cited, missing = set(), {}
        for p in scanned:
            if not os.path.isfile(p):
                continue
            src = open(p, encoding="utf-8", errors="replace").read()
            for e in set(_re2.findall(r"E-\d+", src)):
                cited.add(e)
                if e not in ids:
                    missing.setdefault(e, []).append(os.path.basename(p))
        if missing:
            print("✗ 文档里引用了 EVIDENCE.md 没有的 E 编号：%s"
                  % "; ".join("%s（%s）" % (e, "/".join(v[:3])) for e, v in sorted(missing.items())))
            bad += 1
        else:
            core_src = open(os.path.join(here, "core.py"), encoding="utf-8").read()
            not_in_code = sorted(e for e in cited if e not in core_src)
            print("· 文档 E 编号：%d 个，全部在 EVIDENCE.md 里（其中 %d 个还没写进 core.py）"
                  % (len(cited), len(not_in_code)))
    except Exception as e:
        print("· 文档 E 编号断言跳过：%s" % e)
    # 检查名单 ⇄ lint() 的漂移：定义了却没接进 lint，等于「77 条检查」里混着死代码。
    # v16 实测：check_duplicate_rule_names 从来没跑过（已接上）；check_mode_general 停用后在 v17 批 3 删掉。
    try:
        import re as _re
        src = open(os.path.join(here, "core.py"), encoding="utf-8").read()
        defs = set(_re.findall(r"^def (check_\w+)\(", src, _re.M))
        i = src.index("\ndef lint(")
        j = src.index("\ndef ", i + 10)
        calls = set(_re.findall(r"\b(check_\w+)\(", src[i:j]))
        disabled = dict(getattr(core, "DISABLED_CHECKS", {}))
        ghost_disabled = set(disabled) - defs
        forgotten = defs - calls - set(disabled)
        if ghost_disabled:
            print("✗ 停用表里写了不存在的检查：%s" % ", ".join(sorted(ghost_disabled)))
            bad += 1
        if forgotten:
            print("✗ 定义了但没接进 lint()、也没登记停用（等于从没跑过）：%s"
                  % ", ".join(sorted(forgotten)))
            bad += 1
        if not forgotten and not ghost_disabled:
            print("· 检查名单：定义 %d 条 = 接入 %d + 停用 %d，无遗漏"
                  % (len(defs), len(calls), len(disabled)))
    except Exception as e:
        print("✗ 检查名单断言自身出错：%s" % e)
        bad += 1
    # 判定表 ⇄ 表驱动检查 的漂移：表说了接了但没实现，或实现了但表里没写（等于静默关闭）
    # 「检查」列的开关写法是 `反例:<检查名>.ow`（文件名＝开关，见 core.enabled_rule_checks）
    try:
        import rules as _rules
        names = set()
        for r in _rules.load():
            for tok in (r.get("检查", "") or "").replace("，", ",").split(","):
                tok = tok.strip()
                if tok.startswith("停用:") or not tok.startswith("反例:"):
                    continue
                name = tok[3:].strip()
                if name.endswith(".ow"):
                    name = name[:-3]
                names.add(name)
        reg = set(core.RULE_CHECKS)
        ghost = names - reg
        silent = reg - names
        if ghost:
            print("✗ 判定表写了 反例:<名> 但代码里没有这条表驱动提示：%s" % ", ".join(sorted(ghost)))
            bad += 1
        if silent:
            print("✗ 表驱动提示在判定表里没有 反例: 行（等于静默关闭）：%s" % ", ".join(sorted(silent)))
            bad += 1
    except Exception as e:
        print("✗ 判定表读不到，表驱动检查的开关无法核对：%s" % e)
        bad += 1
    # 「知道」六段回归：每类型 10 个固定名字（写死，不随机），六段全在 + 退出码 0
    try:
        import know as _know
        problems, summary = _know.selftest_check()
        if problems:
            print("✗ %s" % summary)
            for p in problems:
                print("    %s" % p)
            bad += 1
        else:
            print(summary)
    except Exception as e:
        print("✗ 「知道」六段回归跑不起来：%s: %s" % (type(e).__name__, e))
        bad += 1
    # 报错定位回归：真实报错原文 → 模板 → 行号（PLAN v5 A1 的判据）
    try:
        import locate_selftest as _loc
        lt_problems, lt_summary = _loc.selftest_check()
        if lt_problems:
            print("✗ %s" % lt_summary)
            for p in lt_problems:
                print("    %s" % p)
            bad += 1
        else:
            print(lt_summary)
    except Exception as e:
        print("✗ 报错定位回归跑不起来：%s: %s" % (type(e).__name__, e))
        bad += 1
    # 混淆回归（issue #8/#9）：改名、删注释、清规则名、查查看器、字符串、原规则不能丢
    try:
        import subprocess as _sp
        import tempfile as _tf
        fixture = (
            "设置\n{\n\t主程序\n\t{\n\t\t描述: \"改名回归\"\n\t}\n}\n\n"
            "变量\n{\n\t全局:\n\t\t0: AlphaVar\n"
            "\t\t1: BetaVar//【带注释】这一行有 // 注释\n"
            "\t玩家:\n\t\t0: PlayerFlag\n\t\t1: Holder\n}\n\n"
            "子程序\n{\n\t0: SubA\n}\n\n"
            "规则(\"用一下\")\n{\n\t事件\n\t{\n\t\t持续 - 每名玩家;\n\t\t双方;\n\t\t全部;\n\t}\n\n\t动作\n\t{\n"
            "\t\t// 行注释\n"
            "\t\t记入查看器(自定义字符串(\"调试\"));\n"
            "\t\t全局.AlphaVar = 1;\n"
            "\t\t全局.BetaVar = 全局.AlphaVar + 1;\n"
            "\t\t事件玩家.PlayerFlag = Holder.PlayerFlag + 1;\n"
            "\t\t调用子程序(SubA);\n"
            "\t\t小字体信息(自定义字符串(\"AlphaVar 在字符串里，不该被改\"), 3);\n"
            "\t}\n}\n"
        )
        with _tf.TemporaryDirectory() as td:
            src = os.path.join(td, "obf-repro.ow")
            with open(src, "w", encoding="utf-8", newline="\n") as f:
                f.write(fixture)

            def _publish(flags, sub):
                outdir = os.path.join(td, sub)
                os.makedirs(outdir, exist_ok=True)
                rc = _sp.run([sys.executable, os.path.join(here, "publish.py"), src,
                              "--outdir", outdir, "--obf", flags],
                             capture_output=True, text=True, encoding="utf-8", errors="replace")
                path = os.path.join(outdir, "obf-repro.obf.ow")
                body = open(path, encoding="utf-8-sig").read() if os.path.isfile(path) else ""
                return rc.returncode, body

            rc1, b1 = _publish("vars", "v")
            ok1 = (rc1 == 0
                   and "全局.AlphaVar" not in b1 and "全局.BetaVar" not in b1
                   and "Holder.PlayerFlag" not in b1 and "事件玩家.PlayerFlag" not in b1
                   and "//【带注释】这一行有 // 注释" in b1
                   and "AlphaVar 在字符串里，不该被改" in b1)

            rc2, b2 = _publish("comments,rulenames", "c")
            ok2 = (rc2 == 0
                   and "用一下" not in b2 and '规则("")' in b2
                   and "【带注释】" not in b2 and "// 行注释" not in b2
                   and "AlphaVar 在字符串里，不该被改" in b2)

            rc3, b3 = _publish("all", "a")
            ok3 = (rc3 == 0
                   and "记入查看器" not in b3          # 查看器条目被删
                   and "小字体信息" in b3              # 原动作不能丢
                   and "调用子程序" in b3
                   and "AlphaVar 在字符串里，不该被改" not in b3   # 字符串已混淆
                   and b3.count('规则("') > 5)          # 填充生效

            if ok1:
                print("· 混淆改名回归：通过（带注释的声明能改名、前缀引用同步、注释与字符串保持原样）")
            else:
                print("✗ 混淆改名回归失败（issue #8）：改名结果不对，检查 publish.py 的 rename_vars")
                bad += 1
            if ok2:
                print("· 混淆对齐回归：通过（删注释、清规则名，字符串内容不动）")
            else:
                print("✗ 混淆对齐回归失败（issue #9）：注释没删干净或规则名没清空，检查 strip_comments / blank_rule_names")
                bad += 1
            if ok3:
                print("· 全项混淆回归：通过（查看器条目删掉、字符串混淆、原规则与子程序调用都还在、填充生效）")
            else:
                print("✗ 全项混淆回归失败：--obf all 之后原文被动坏，检查 obf_parts 各步骤")
                bad += 1
    except Exception as e:
        print("✗ 混淆回归跑不起来：%s: %s" % (type(e).__name__, e))
        bad += 1
    # 索引混淆恒等回归（issue #9）：任何下标改写后必须算回原值
    try:
        import random as _rnd
        sys.path.insert(0, here)
        import publish as _pub
        _r = _rnd.Random(1)
        badidx = []
        for n in list(range(0, 3001)) + [65535, 200000]:
            expr = _pub._index_expr(n, _r)
            if expr is None:
                badidx.append((n, "没改写"))
                continue
            mm = re.search(r"\((\d+) \* (\d+) / (\d+)\)", expr)
            if not mm:
                badidx.append((n, expr)); continue
            a, b, c = int(mm.group(1)), int(mm.group(2)), int(mm.group(3))
            if (a * b) / c != n:
                badidx.append((n, (a * b) / c))
        if badidx:
            print("✗ 索引混淆恒等回归失败（issue #9）：%d 个下标算不回原值，例 %s" % (len(badidx), badidx[:3]))
            bad += 1
        else:
            print("· 索引混淆恒等回归：通过（0..3000 + 边界值，全部算回原值）")
    except Exception as e:
        print("✗ 索引混淆恒等回归跑不起来：%s: %s" % (type(e).__name__, e))
        bad += 1
    # 版本号三处一致性
    ver_file = ""
    vp = os.path.join(ROOT, "VERSION")
    if os.path.isfile(vp):
        ver_file = open(vp, encoding="utf-8").read().strip()
    ver_skill = _skill_version() or ""
    ver_mk = ""
    mp = os.path.join(ROOT, ".claude-plugin", "marketplace.json")
    if os.path.isfile(mp):
        try:
            data = json.load(open(mp, encoding="utf-8")) or {}
            cands = []
            if isinstance(data, dict) and data.get("version"):
                cands.append(str(data["version"]))
            for plug in (data.get("plugins") or []) if isinstance(data, dict) else []:
                if isinstance(plug, dict) and plug.get("version"):
                    cands.append(str(plug["version"]))
            ver_mk = ",".join(sorted(set(cands))) or "缺版本字段"
        except (OSError, ValueError):
            ver_mk = "读取失败"
    versions = {"VERSION": ver_file, "SKILL.md": ver_skill, "marketplace.json": ver_mk}
    uniq = {v for v in versions.values() if v}
    if len(uniq) > 1:
        print("✗ 版本号不一致：%s" % versions)
        bad += 1
    else:
        print("版本号一致：v%s" % (ver_file or "?"))

    print("工具自检：%s" % ("通过" if bad == 0 else "%d 个文件有问题" % bad))
    return 0 if bad == 0 else 1





def cmd_fuzz(args):
    import subprocess as sp
    cmd = [sys.executable, os.path.join(ROOT, "tools", "fuzz_check.py")]
    if args.file:
        cmd.append(args.file)
    if args.corpus:
        cmd.append("--corpus")
    cmd += ["--rounds", str(args.rounds)]
    if args.verbose:
        cmd.append("-v")
    return sp.call(cmd)

def cmd_corpus(args):
    """转调 tools/corpus_check.py。"""
    import subprocess as sp
    cmd = [sys.executable, os.path.join(ROOT, "tools", "corpus_check.py")]
    if getattr(args, "dir", None):
        cmd.append(args.dir)
    if getattr(args, "update", False):
        cmd.append("--update")
    return sp.call(cmd)


def cmd_readlog(args):
    """转调 tools/logread.py：读工坊记录（用户从查看器复制的 records.txt，或恰好存在的 Log-*.txt）。"""
    import logread
    return logread.run(args)


def cmd_probe_template(args):
    """转调 tools/gen_probe.py：生成探针骨架 .ow + 配套 expect.tsv。"""
    import gen_probe
    return gen_probe.main_with_args(args)


def cmd_probe_run(args):
    """探针一条龙：验「是不是全自动探针」→ 盯日志目录 → 出差异表 → 落 readings.md。

    用户只做两件事：导入、点开始。剩下的都在这里做，不问用户复制日志。
    """
    import contextlib
    import io
    import time as _time
    import logread

    probe = args.probe
    if not os.path.isfile(probe):
        print("[错误] 找不到探针文件：%s" % probe)
        return 2
    text, _enc = core.read_text(probe)
    problems = core.full_lint(probe, DATA, strict=getattr(args, "strict", False))
    errs = [p for p in problems if p[1] == "error"]

    auto_room = ("启用地图" in text) or ("游戏模式开始: 即时" in text)
    has_end = "[end]" in text
    has_base = "[base]" in text
    table = getattr(args, "expect_file", None) or (os.path.splitext(probe)[0] + ".expect.tsv")
    has_table = os.path.isfile(table)

    def mark(ok, yes, no):
        return ("✔ " + yes) if ok else ("✗ " + no)

    print("探针：%s" % os.path.basename(probe))
    print("  " + mark(auto_room, "自带房间设置（导入就能跑）", "没自带房间设置：导入后还得手动建房"))
    print("  " + mark(has_end, "收尾标记 [end]（跑完能被认出来）", "没有收尾标记：只能等文件不再变大"))
    print("  " + mark(has_base, "开场哨兵 [base]", "没有开场哨兵：日志为空时分不清没跑还是没落盘"))
    print("  " + mark(has_table, "期望表 %s" % (os.path.basename(table) if has_table else ""),
                    "没有期望表 %s：只打日志、不判读" % (os.path.basename(table) if has_table else "")))
    print("  " + mark(not errs, "check：0 个必改", "check：%d 个必改" % len(errs)))

    if not auto_room and not getattr(args, "force", False):
        print("\n不动手：这份探针没有自带房间设置，导入后还得手动建房/等倒计时，"
              "「只用等」不成立。")
        print("  要全自动：用 `ws.py probe-template` 重新生成（自带死斗 + 地图工坊室内 + 即时开始）。")
        print("  已经自己建好房、就要跑这份：加 --force。")
        return 2
    if errs and not getattr(args, "force", False):
        print("\n不动手：check 报 %d 个必改，导进去会被拒。" % len(errs))
        for p in errs[:5]:
            print("  第 %s 行：%s" % (p[0], p[2]))
        print("  被拒探针是故意写坏的话，加 --force（被拒不丢人，报错原文也是读数）。")
        return 2

    if getattr(args, "file", None):
        path = args.file
        if not os.path.isfile(path):
            print("[错误] 找不到日志文件：%s" % path)
            return 2
        print("\n直接判读已有日志：%s" % os.path.basename(path))
    else:
        print("\n现在你只做两件事：")
        print("  1. 游戏 → 工坊 → 导入代码 → 粘贴 %s → 确定" % os.path.basename(probe))
        print("  2. 点「开始」，然后什么都不用做（探针自己会停）")
        print("\n我在盯日志目录，最多等 %d 秒…\n" % (getattr(args, "timeout", 900) or 900))
        folder = getattr(args, "dir", None) or logread.default_dir()
        if not os.path.isdir(folder):
            print("[错误] 找不到日志目录：%s" % folder)
            print("先确认游戏装在这台机器、并且用过一次「记入查看器」。可用 --dir 指定。")
            return 2
        path = logread.wait_new_log(folder,
                                    timeout=getattr(args, "timeout", 900) or 900,
                                    settle=getattr(args, "settle", 8) or 8,
                                    end_marker="[end]" if has_end else None)
        if not path:
            print("✗ 等了 %d 秒没有新日志文件：%s" % (getattr(args, "timeout", 900) or 900, folder))
            print("  先查开关：设置 → 游戏 → 综合 → 自定游戏-地图工坊 →"
                  "「启用地图工坊查看器日志文件」（同页另一个也开）")
            print("  开关是关的就一局也不会生成文件，不是探针的问题。")
            return 2

    entries = logread.parse(logread.read_text(path))
    if not entries:
        print("文件是空的或格式不认识：%s（可能还没写完，等几秒再看）" % path)
        return 2

    try:
        entries = logread.probe_window(entries, text)
    except ValueError as exc:
        print("[未判读] %s" % exc)
        return 2
    tags = {e["tag"] for e in entries}
    span = entries[-1]["sec"] - entries[0]["sec"]
    _abs, _human = logread.describe_age(path)
    print("\n日志：%s（%s，%s）" % (os.path.basename(path), _abs or "时间未知", _human or "?"))
    for _line in logread.stale_note(path):
        print(_line)
    print("时间：%s → %s（%d 行，跨度 %d 秒）"
          % (entries[0]["ts"], entries[-1]["ts"], len(entries), span))
    if "base" in tags:
        print("开场哨兵：在（[base] 出现过 → 这份日志确实记了东西）")
    if "end" in tags:
        print("收尾标记：在（[end] 出现过 → 这一局完整跑完了）")
    elif has_end:
        print("收尾标记：没出现 → 局可能被提前结束了，读数按不完整处理")

    rc = 0
    verdict = ""
    if not has_table:
        print("\n没有期望表，只按标签汇总：")
        for tag in sorted(tags):
            hits = [e for e in entries if e["tag"] == tag]
            print("  [%s] %d 条，最后 %s  %s" % (tag, len(hits), hits[-1]["ts"],
                                                 hits[-1]["rest"][:60]))
        return 0

    rows, errors = logread.parse_expect_file(table)
    if errors:
        print("\n[错误] 期望表有问题（没有判读）：")
        for e in errors:
            print("  - %s" % e)
        return 2
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = logread.report_expect_file(entries, rows, table,
                                        verbose=getattr(args, "verbose", False))
    verdict = buf.getvalue()
    print(verdict)

    keys = [r["key"] for r in rows]
    if not any(logread.series(entries, k) for k in keys):
        print("注意：期望表里的格号在这份日志里一个都没出现——"
              "多半不是这份探针产生的日志（导入的是别的模式），别拿它下结论。")

    if not getattr(args, "no_save", False):
        out = os.path.splitext(probe)[0] + ".readings.md"
        stamp = _time.strftime("%Y-%m-%d %H:%M")
        body = ["# 探针读数：%s" % os.path.basename(probe),
                "",
                "- 判读时间：%s" % stamp,
                "- 日志文件：`%s`（%d 行，跨度 %d 秒）" % (os.path.basename(path), len(entries), span),
                "- 收尾标记：%s" % ("在" if "end" in tags else "没出现"),
                "",
                "## 差异表", "", "```", verdict.strip(), "```", "",
                "## 原始记录（游戏查看器原文，未改）", "", "```",
                "\n".join("[%s] %s" % (e["ts"], e["body"]) for e in entries), "```", ""]
        with open(out, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(body))
        print("读数已落盘：%s" % out)
    return rc



def _mask_strings(text):
    """脱敏：所有字符串内容都换成 …，只留结构。

    模式名、描述、规则名、自定义字符串正文全在引号里——一律不留，长短都不留。
    跨行字符串按原换行数铺 `…`，保证脱敏后行数不变（行号还能对上）。
    """
    def rep(m):
        inner = m.group(0)[1:-1]
        lines = inner.count("\n") + 1
        return '"' + "\n".join("…" for _ in range(lines)) + '"'
    return re.sub(r'"[^"\\]*(?:\\.[^"\\]*)*"', rep, text)


def _redact_paths(value):
    """把 C:\\Users\\<用户名> 之类换成 <user>，别把本机账号带进 issue。"""
    value = re.sub(r'(?i)([A-Z]:[\\/]+Users[\\/]+)[^\\/\s"\']+', r'\1<user>', value)
    value = re.sub(r'(?i)(?:/home/|/Users/)[^/\s"\']+', '/<user>', value)
    return value


def _private_tokens(text):
    """挑出「绝不能出现在 issue 里」的串：模式名称 / 描述。"""
    tokens = set()
    for m in re.finditer(r'(?:模式名称|描述)\s*:\s*"([^"]*)"', text):
        if len(m.group(1).strip()) >= 2:
            tokens.add(m.group(1).strip())
    return tokens


def cmd_report(args):
    """生成误报/漏报的最小复现片段（默认脱敏到底），方便贴到 issue。"""
    if not os.path.isfile(args.src):
        print("[错误] 找不到 %s" % args.src)
        return 1
    text, enc = core.read_text(args.src)
    problems = core.full_lint(args.src, DATA, strict=getattr(args, "strict", False))
    if not problems:
        print("没发现问题，不需要上报。")
        return 0
    errs = [p for p in problems if p[1] == "error"]
    ln, level, msg = (errs or problems)[0][:3]

    all_lines = text.replace("\r\n", "\n").split("\n")
    total = len(all_lines)

    # 优先取问题所在的规则/子程序块；不在块里就取问题行附近
    head = None
    for i in range(ln - 1, -1, -1):
        if re.match(r"^\s*(规则\(|子程序)", all_lines[i]):
            head = i
            break
    if head is not None:
        depth, tail = 0, head
        for i in range(head, total):
            depth += all_lines[i].count("{") - all_lines[i].count("}")
            if depth <= 0 and i > head:
                tail = i
                break
        tail = min(tail, head + args.max_lines)
        lo, hi = head, tail
    else:
        lo = max(0, ln - 1 - 12)
        hi = min(total - 1, ln - 1 + 8)
    # 整段一次性脱敏：字符串可能跨行（导出/手写都可能），逐行脱敏会漏掉跨行那两半
    block = all_lines[lo:hi + 1]
    masked_lines = _mask_strings("\n".join(block)).split("\n")
    if len(masked_lines) != len(block):          # 理论上不会发生；发生了就别写文件
        print("[错误] 脱敏后行数变了，放弃生成报告。")
        return 3

    import platform
    meta = {}
    try:
        meta = json.load(open(os.path.join(DATA, "meta.json"), encoding="utf-8"))
    except Exception:
        pass
    ver = "?"
    try:
        ver = open(os.path.join(ROOT, "VERSION"), encoding="utf-8").read().strip() or "?"
    except Exception:
        pass
    for cand in ("CHANGELOG.md", "SKILL.md", "README.md", os.path.join("..", "README.md")):
        p = os.path.join(ROOT, cand)
        if not os.path.isfile(p):
            continue
        try:
            m = re.search(r"(v\d+\.\d+\.\d+)", open(p, encoding="utf-8").read()[:2000])
            if m:
                ver = m.group(1)
                break
        except Exception:
            continue

    out = []
    out.append("## 环境")
    out.append("- WorkshopLite %s，数据基线 %s" % (ver, meta.get("build", "未知")))
    out.append("- %s / Python %s" % (platform.platform(), platform.python_version()))
    out.append("- 文件编码 %s，%d 行，%d KB" % (enc, total, os.path.getsize(args.src) // 1024))
    out.append("")
    out.append("## 我认为有问题的地方")
    out.append("第 %d 行（%s）：%s" % (ln, level, msg))
    tip = core.suggest(msg)
    if tip:
        out.append("校验器给的改法：%s" % tip)
    out.append("")
    out.append("## 最小片段（字符串内容已脱敏；⚠ 是问题行）")
    out.append("```ow")
    for i in range(lo, hi + 1):
        mark = "⚠ " if i == ln - 1 else "  "
        out.append(mark + masked_lines[i - lo])
    out.append("```")
    out.append("")
    out.append("## 我的判断")
    out.append(args.note or "（导入时报什么错 / 为什么觉得这是误报）")
    out.append("")
    out.append("## 提交前自查（贴之前扫一眼）")
    out.append("- [ ] 片段里没有模式名 / 模式内容 / 规则名（字符串一律换成了 `…`）")
    out.append("- [ ] 没有本机路径、账号名、群名、玩家名")
    out.append("- [ ] 「我的判断」里没写自己的私事（那一栏是你手写的，脚本管不到）")
    out.append("- [ ] 报错原文是照抄的（不改字、不转述、不用截图）")
    out.append("")
    out.append("> 只贴片段就够：能复现校验器行为的几行结构，不需要整份模式。")
    body = "\n".join(out)

    # 防呆最后一道：把模式名/描述再抹一遍，抹不掉就不写文件
    body = _redact_paths(body)
    leaked = [t for t in _private_tokens(text) if t in body]
    if leaked:
        for t in leaked:
            body = body.replace(t, "…")
        print("[脱敏] 又抹掉 %d 处疑似私密内容（模式名/描述原文）" % len(leaked))
    if any(t in body for t in leaked):
        print("[错误] 脱敏没干净，没有写文件：请把模式名/描述手动删掉再跑一次。")
        return 3

    path = args.out or (os.path.splitext(args.src)[0] + ".report.txt")
    open(path, "w", encoding="utf-8", newline="\n").write(body)
    print(body)
    print("\n已保存：%s（可直接贴到 issue）" % path)
    return 0


def cmd_doctor(args):
    """环境自检：出问题时先分清是「环境问题」还是「文件问题」。"""
    import platform
    ok, bad = [], []

    def line(state, text):
        print("%s %s" % ("✔" if state else "✗", text))
        (ok if state else bad).append(text)

    print("WorkshopLite 环境自检\n")
    v = sys.version_info
    line(v >= (3, 8), "Python %d.%d.%d（需要 3.8 以上）" % (v[0], v[1], v[2]))
    line(sys.maxsize > 2**32, "64 位 Python（32 位也能用，但大文件慢）")

    need = ["signatures.md", "settings.tsv", "maps.tsv", "heroes.tsv", "setting-keys.tsv",
            "param-options.tsv", "setting-schemas.tsv", "event-params.tsv",
            "setting-values.tsv", "setting-aliases.tsv"]
    missing = [f for f in need if not os.path.isfile(os.path.join(DATA, f))]
    n_data = len([f for f in os.listdir(DATA) if f.endswith((".tsv", ".md", ".json"))]) if os.path.isdir(DATA) else 0
    line(not missing, "数据表 %d 个%s" % (n_data, "" if not missing else "，缺：" + "、".join(missing)))

    meta = {}
    try:
        meta = json.load(open(os.path.join(DATA, "meta.json"), encoding="utf-8"))
    except Exception as e:
        print("   （读 meta.json 失败：%s）" % e)
    line(bool(meta.get("build")), "数据基线：%s（导出于 %s）" % (meta.get("build", "未知"), meta.get("exported", "未知")))

    probe = os.path.join(tempfile.gettempdir(), "ws_doctor_probe.txt")
    try:
        open(probe, "w", encoding="utf-8").write("ok")
        os.remove(probe)
        line(True, "临时目录可写")
    except OSError as e:
        line(False, "临时目录不可写：%s" % e)

    try:
        import locale
        enc = locale.getpreferredencoding(False)
        line(True, "系统默认编码 %s（文件读取会自动识别 UTF-8 / GBK）" % enc)
    except Exception:
        pass

    corpus = local_paths.corpus_dir()
    n_corpus = len([f for f in os.listdir(corpus) if f.endswith((".ow", ".txt"))]) if corpus and os.path.isdir(corpus) else 0
    if n_corpus:
        line(True, "真实语料 %d 个（维护者用）" % n_corpus)

    print("\n结论：%s" % ("环境正常，可以直接用" if not bad else "有 %d 项异常，先解决再校验文件" % len(bad)))
    return 0 if not bad else 1



def cmd_fix(args):
    """检查 + 自动修：修出能导入的版本，再复校一遍。"""
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import normalize as nz
    text, _enc = core.read_text(args.src)
    before = core.full_lint(args.src, DATA)
    b_err = sum(1 for p in before if p[1] == "error")
    b_warn = len(before) - b_err

    no_bools = getattr(args, "no_bools", False)
    new_text, merged, none_fixed, bool_fixed = nz.normalize_text(
        text, fix_bools=not no_bools, drop_empty=not args.keep_empty)

    out = args.out or (os.path.splitext(args.src)[0] + ".fixed.ow")
    same = os.path.abspath(out) == os.path.abspath(args.src)
    if same:
        if not getattr(args, "in_place", False):
            print("[拒绝] 输出路径就是原文件：fix 默认不改原文件，免得把用户的模式改坏。")
            print("  换个 -o 输出名；确实要原地改就加 --in-place（会先留一份 .bak）。")
            return 3
        import shutil
        bak = args.src + ".bak"
        shutil.copyfile(args.src, bak)
        print("已备份原文件：%s" % bak)
    open(out, "w", encoding="utf-8", newline="\n").write(new_text)

    after = core.full_lint(out, DATA)
    a_err = sum(1 for p in after if p[1] == "error")
    a_warn = len(after) - a_err

    print("修复：合并折行 %d 处，「无」→「全部禁用」%d 处，删空值行%s，布尔词%s"
          % (merged, none_fixed,
             "已删" if not args.keep_empty else "未动",
             "未动（--no-bools）" if no_bools else "%d 处" % bool_fixed))
    print("校验：error %d → %d，warning %d → %d" % (b_err, a_err, b_warn, a_warn))
    print("输出：%s" % out)
    left = [p for p in after if p[1] == "error"]
    if left:
        groups = _group_by_msg(left, keep_lines=6)
        print("\n还剩 %d 个 error（%d 类，无法自动修）：" % (len(left), len(groups)))
        for msg, lines, total in groups[:6]:
            print("   %s：%s" % (_fmt_line_list(lines, total), msg))
        tip = core.suggest(groups[0][0])
        if tip:
            print("   第一条的改法：%s" % tip)
    return 0 if a_err == 0 else 1

def cmd_normalize(args):
    """把导出的 .ow 修成编辑器能接受的形式（去掉导出失真）。"""
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import normalize as nz
    text, _enc = core.read_text(args.src)
    new_text, merged, none_fixed, bool_fixed = nz.normalize_text(
        text, fix_bools=getattr(args, "fix_bools", False),
        drop_empty=getattr(args, "drop_empty", False))
    open(args.out, "w", encoding="utf-8", newline="\n").write(new_text)
    print("输入 %d 行 -> 输出 %d 行（合并折行 %d，改「无」%d，改布尔词 %d）"
          % (len(text.split("\n")), len(new_text.split("\n")), merged, none_fixed, bool_fixed))
    probs = core.full_lint(args.out, DATA)
    errs = [p for p in probs if p[1] == "error"]
    print("修复后校验：%d error / %d warning" % (len(errs), len(probs) - len(errs)))
    return 0


def cmd_totals(args):
    """对比「模型估算」与「游戏实测元素数」，用来定位系统性偏差。"""
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    from element_count2 import estimate2
    import csv as _csv
    path = args.table or local_paths.real_totals()
    if not path:
        print("没有实测表：%s" % local_paths.hint())
        return 2
    base = os.path.dirname(path)
    if not os.path.isfile(path):
        print("没有实测表：%s" % path)
        return 2
    rows = list(_csv.DictReader(open(path, encoding="utf-8-sig"), delimiter="\t"))
    print("%-26s %8s %8s %8s %8s" % ("文件", "实测", "估算", "偏差", "真实/估算"))
    tot_r = tot_e = 0
    ratios = []
    for r in rows:
        name = (r.get("file") or "").strip()
        if not name:
            continue
        try:
            real = int((r.get("实测元素数") or "0").strip())
        except ValueError:
            continue
        f = os.path.join(base, name)
        if not os.path.isfile(f):
            f = os.path.join(base, "real", name)
        if not os.path.isfile(f):
            print("%-26s %8d   找不到文件" % (name, real))
            continue
        est = estimate2(f)
        tot_r += real
        tot_e += est
        ratio = real / float(est) if est else 0
        ratios.append(ratio)
        print("%-26s %8d %8d %+8d (%+.1f%%) %8.3f"
              % (name, real, est, est - real, (est - real) * 100.0 / real, ratio))
    if tot_r:
        print("%-26s %8d %8d %+8d (%+.1f%%) %8.3f"
              % ("合计", tot_r, tot_e, tot_e - tot_r, (tot_e - tot_r) * 100.0 / tot_r,
                 tot_r / float(tot_e) if tot_e else 0))
    if ratios:
        # 判定用区间（count 的区间就来自这里：下界＝实测最低倍率，上界＝实测最高 + 1% 余量）
        print("实测「真实/估算」倍率 %.3f ~ %.3f → count 按 ×%.3f ~ ×%.3f 给区间"
              % (min(ratios), max(ratios), min(ratios), max(ratios) * 1.01))
    return 0

def cmd_calib(a):
    """元素估算标定回归：全部实测样本必须精确命中。"""
    import csv as _csv
    import glob as _glob
    calib_dir = os.path.join(ROOT, "tools", "probes", "calib")
    files, pref = {}, {}         # 前缀 -> [文件…]；同名前缀有两个文件时不许后写覆盖
    for p in sorted(_glob.glob(os.path.join(calib_dir, "*.ow"))):
        stem = os.path.splitext(os.path.basename(p))[0]
        files[stem] = p          # 完整文件名永远能查到
        pref.setdefault(stem.split("_")[0], []).append(p)
    for key, paths in pref.items():
        if len(paths) == 1:
            files.setdefault(key, paths[0])   # 前缀唯一才登记（K16 有两个文件，必须写全名）
    ambiguous = {k: [os.path.basename(p) for p in v] for k, v in pref.items() if len(v) > 1}
    from element_count import estimate
    total = bad = 0
    for manifest in ("measurements.csv", "measurements-k.csv"):
        path = os.path.join(calib_dir, manifest)
        if not os.path.isfile(path):
            continue
        print("== %s ==" % manifest)
        for r in _csv.DictReader(open(path, encoding="utf-8-sig")):
            key = (r["probe"] or "").strip()
            if not key:
                continue
            f = files.get(key)
            if not f:
                if key in ambiguous:
                    print("  ? %s 有多个候选探针（%s）：csv 里改写成完整文件名"
                          % (key, "、".join(ambiguous[key])))
                else:
                    print("  ? %s 找不到探针文件" % key)
                continue
            est = estimate(f)[0]
            real = int(r["元素数"])
            total += 1
            if est != real:
                bad += 1
                print("  ✗ %-4s 实测 %d 估算 %d（差 %+d）" % (key, real, est, est - real))
    # 新模型专用标定（P 系列）：必须精确命中
    v2 = os.path.join(calib_dir, "measurements-v2.csv")
    if os.path.isfile(v2):
        from element_count2 import estimate2
        print("== measurements-v2.csv ==")
        for r in _csv.DictReader(open(v2, encoding="utf-8-sig")):
            key = (r["probe"] or "").strip()
            f = files.get(key)
            if not f:
                if key in ambiguous:
                    print("  ? %s 有多个候选探针（%s）：csv 里改写成完整文件名"
                          % (key, "、".join(ambiguous[key])))
                else:
                    print("  ? %s 找不到探针文件" % key)
                continue
            est = estimate2(f)
            real = int(r["元素数"])
            total += 1
            if est != real:
                bad += 1
                print("  ✗ %-4s 实测 %d 估算 %d（差 %+d）" % (key, real, est, est - real))

    # 新模型（element_count2）同批对照：小样本允许 ±6，大文件另见 docs/limits.md
    try:
        from element_count2 import estimate2
        _ok = _n = 0; _max = 0
        for manifest in ("measurements.csv", "measurements-k.csv"):
            path = os.path.join(calib_dir, manifest)
            if not os.path.isfile(path):
                continue
            for r in _csv.DictReader(open(path, encoding="utf-8-sig")):
                key = (r["probe"] or "").strip()
                f = files.get(key)
                if not f:
                    continue
                _n += 1
                d = estimate2(f) - int(r["元素数"])
                _max = max(_max, abs(d))
                _ok += (d == 0)
        print("元素计数新模型（实测推导版）：%d/%d 精确，最大偏差 %d" % (_ok, _n, _max))
    except Exception as e:
        print("新模型对照跳过：%s" % e)
    print("\n标定样本 %d 个，偏差 %d 个" % (total, bad))
    return 0 if bad == 0 else 1


def _devcheck_run(cmd, timeout):
    """跑一个子步骤，返回 (退出码, 合并输出, 秒数)。超时算失败（124）。"""
    import subprocess as sp
    import time
    t0 = time.time()
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"   # 下面按 utf-8 读；子进程若用 GBK 会崩在半路被误判成失败
    env["PYTHONUTF8"] = "1"
    try:
        p = sp.run(cmd, cwd=ROOT, capture_output=True, text=True,
                   encoding="utf-8", errors="replace", env=env, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or ""), time.time() - t0
    except sp.TimeoutExpired:
        return 124, "超时（%d 秒）" % timeout, time.time() - t0
    except Exception as e:                                   # 起不来也要占一行，不许静默
        return 125, "起不来：%s" % e, time.time() - t0


def cmd_devcheck(a):
    """一条命令跑完全部回归：生成器 → selftest → check-all → calib/模式 → 语料。

    输出最多 5 行（每块一行 + 结论一行），全绿 exit 0，任一失败 exit 1 并指出下一步跑什么。
    为什么要有它：这些回归过去散在 6~8 条命令里，全链路靠记性，漏跑一次就是发版事故。
    """
    import time
    py = sys.executable
    tools = os.path.join(ROOT, "tools")
    verbose = getattr(a, "verbose", False)
    public = getattr(a, "public", False)
    if public and getattr(a, "corpus", False):
        print("--public 与 --corpus 请分别运行。")
        return 2
    scope = ["--public"] if public else []
    fails = []
    fails_out = []          # (标签, 最后几行输出)：失败时必须把原因打出来，不然 CI 日志只剩一句「✗」
    t0 = time.time()

    def note_fail(label, out):
        lines = [l for l in (out or "").strip().splitlines() if l.strip()]
        fails_out.append((label, lines[-12:]))

    # 1) 生成器 + 事实表对账：生成器漂移会静默用旧数据，表与代码漂移会静默失守
    bad_gen, gen_info, gen_skip = [], [], []
    for name, script in (("setting-values", "gen_setting_values.py"),
                         ("errors", "gen_errors.py"),
                         ("word-lists", "gen_word_lists.py"),
                         # 裸词表：源是游戏导出（WS_EXPORT 或 local_paths.json 的 export），
                         # 没有源时按「找不到输入」跳过（暂存于公开仓 / CI 就是这种情况）
                         ("裸词表", "gen_bare_ok.py"),
                         # 英雄数值参考表：源是本机合并产物（WS_HERO_NUMBERS 或 local_paths.json 的 hero_numbers）
                         ("英雄数值表", "gen_hero_numbers.py"),
                         ("meta 计数", "gen_meta.py")):
        rc, out, _ = _devcheck_run([py, os.path.join(tools, script), "--check"], 300)
        if verbose:
            print("── %s --check ──\n%s" % (script, out))
        m = re.search(r"无漂移（(\d+) 行", out)
        if m:
            gen_info.append(m.group(1))
        if rc == 2 and "找不到输入" in out:
            # 生成器的输入是本机 CASC 导出（C:\owdump\…）。公开 CI / 别人机器上没有，
            # 这时「对不了账」不等于「漂移」，跳过并写明原因，别把环境缺失当回归失败。
            gen_skip.append(name)
            continue
        if rc != 0:
            bad_gen.append("%s → python tools/%s" % (name, script))
            note_fail("%s --check" % script, out)
    # 四张元素事实表：有语料时四张全对账；没语料时三张自动跳过（语料列复算不了），只留在场的
    rc_f, out_f, _ = _devcheck_run([py, os.path.join(tools, "gen_element_facts.py"), "--check"], 300)
    if verbose:
        print("── gen_element_facts --check ──\n%s" % out_f)
    n_eq = len(re.findall(r"^=\s", out_f, re.M))
    n_skip = len(re.findall(r"^-\s", out_f, re.M))
    facts_info = ""
    if rc_f == 0:
        facts_info = "元素事实 %d 表无漂移%s" % (n_eq, "（%d 表跳过：没语料）" % n_skip if n_skip else "")
    else:
        bad_gen.append("元素事实 → python tools/gen_element_facts.py --check")
        note_fail("gen_element_facts --check", out_f)
    # 事实表 ⇄ 校验器：写法、悬空函数名、反例文件、"表说不接但代码在管"（PLAN v11 战役 A）
    rc_a, out_a, _ = _devcheck_run([py, os.path.join(tools, "audit_rules.py")], 300)
    if verbose:
        print("── audit_rules ──\n%s" % out_a)
    m_a = re.search(r"对账 (\d+) 行.*?错误 (\d+)、疑似 (\d+)、未定 (\d+)、已复核 (\d+)、未点名函数 (\d+)", out_a)
    seg1 = []
    if gen_info:
        seg1.append("生成器 %s 行无漂移" % "/".join(gen_info))
    if gen_skip:
        seg1.append("生成器跳过 %s（缺本机 CASC 导出，不算漂移）" % "、".join(gen_skip))
    if facts_info:
        seg1.append(facts_info)
    if m_a:
        seg1.append("事实表 %s 行 错 %s / 疑似 %s / 未定 %s / 已复核 %s（未点名函数 %s）"
                    % (m_a.group(1), m_a.group(2), m_a.group(3), m_a.group(4), m_a.group(5), m_a.group(6)))
    if bad_gen:
        fails.append("生成器")
        seg1.insert(0, "生成器 ✗ 有漂移：%s" % "；".join(bad_gen))
    if rc_a != 0 or not m_a:
        note_fail("audit_rules", out_a)
        fails.append("事实表")
        seg1.append("事实表对账 ✗ → python tools/audit_rules.py -v")

    # 资产数对账（可选，2026-12-09 加）：游戏里的英雄资产数必须等于导出条数。
    # 为什么要它：HeroVM.Load 解析失败时静默 continue，新英雄会「消失」而不报错——
    #             2026-12-09 就是这样丢掉新英雄的（资产 136、导出 135，表面上一切正常）。
    # 为什么要开关：它要起 CASC（十几秒）且依赖本机游戏目录；公开仓 CI / 别人机器上没有。
    #             没配就打印「跳过」，不算失败。
    game_dir = local_paths.get("game_dir", "WS_GAME_DIR")
    asset_tool = local_paths.get("asset_tool", "WS_ASSET_TOOL")
    export_dir = local_paths.get("export", "WS_EXPORT")
    if not (game_dir and asset_tool):
        seg1.append("资产对账 跳过（没配 game_dir / asset_tool）")
    elif not export_dir or not os.path.isfile(os.path.join(export_dir, "heroes.json")):
        seg1.append("资产对账 跳过（没配导出目录）")
    else:
        dotnet = local_paths.get("dotnet", "WS_DOTNET") or "dotnet"
        rc_x, out_x, _ = _devcheck_run([dotnet, asset_tool, game_dir, "list-asset-types"], 300)
        if verbose:
            print("── list-asset-types ──\n%s" % out_x)
        m_x = re.search(r"^0075\s+(\d+)", out_x, re.M)
        if not m_x:
            seg1.append("资产对账 跳过（列不出资产类型）")
        else:
            n_asset = int(m_x.group(1))
            try:
                with open(os.path.join(export_dir, "heroes.json"), "r", encoding="utf-8") as f:
                    n_export = len(json.load(f))
            except Exception:  # noqa: BLE001
                n_export = -1
            if n_export < 0:
                seg1.append("资产对账 跳过（heroes.json 读不了）")
            elif n_asset == n_export:
                seg1.append("资产对账 %d=%d" % (n_asset, n_export))
            else:
                gap = n_asset - n_export
                # local_paths.get() 只回传字符串，整数会被吞成空串，这里统一转成字符串比较
                allowed = local_paths.get("asset_gap_allowed", "WS_ASSET_GAP_ALLOWED")
                note = local_paths.get("asset_gap_note", "WS_ASSET_GAP_NOTE")
                if str(allowed).strip() == str(gap):
                    seg1.append("资产对账 差 %d（已白名单：%s）" % (gap, note or "未写原因"))
                else:
                    fails.append("资产对账")
                    note_fail("list-asset-types", out_x)
                    seg1.append("资产对账 ✗ 资产 %d vs 导出 %d（差 %d 个被静默丢弃）"
                                % (n_asset, n_export, gap))

    print("[1/5] 数据与事实         %s" % "｜".join(seg1))

    # 2) 工具自身（重复定义、三处版本号一致）+ 语句切分器自检
    rc, out, _ = _devcheck_run([py, os.path.join(tools, "ws.py"), "selftest"], 300)
    if verbose:
        print("── selftest ──\n%s" % out)
    m = re.search(r"版本号一致：v(\S+)", out)
    ver = "v" + m.group(1) if m else "版本号未读到"
    if rc != 0 and "版本号不一致" in out:
        ver = "版本号不一致（VERSION / SKILL.md / marketplace.json 三处要对齐）"
    rc_s, out_s, _ = _devcheck_run([py, os.path.join(tools, "selfcheck_statements.py")] + scope, 300)
    if verbose:
        print("── selfcheck_statements ──\n%s" % out_s)
    rc_p, out_p, _ = _devcheck_run([py, os.path.join(tools, "selfcheck_perf.py")], 120)
    if verbose:
        print("── selfcheck_perf ──\n%s" % out_p)
    rc_rt, out_rt, _ = _devcheck_run([py, os.path.join(tools, "selfcheck_runtime.py")], 120)
    if verbose:
        print("── selfcheck_runtime ──\n%s" % out_rt)
    m_s = re.search(r"结论：(全绿|红)", out_s)
    stmt_txt = m_s.group(1) if m_s else "输出未读到"
    if rc != 0:
        note_fail("selftest", out)
        fails.append("selftest")
        print("[2/5] 自检              ✗ 失败（%s）→ python tools/ws.py selftest" % ver)
    elif rc_s != 0:
        note_fail("selfcheck_statements", out_s)
        fails.append("语句切分")
        print("[2/5] 自检              ✗ 语句切分%s → python tools/selfcheck_statements.py" % stmt_txt)
    elif rc_p != 0:
        note_fail("selfcheck_perf", out_p)
        fails.append("性能分析")
        print("[2/5] 自检              ✗ 性能分析回归失败 → python tools/selfcheck_perf.py")
    elif rc_rt != 0:
        note_fail("selfcheck_runtime", out_rt)
        fails.append("运行时分析")
        print("[2/5] 自检              ✗ 运行时分析回归失败 → python tools/selfcheck_runtime.py")
    else:
        # 维护层自洽：清单(pipeline.tsv) ↔ 技能 SOP ↔ 仓库文件 三边一致，防止新增工具没人记得用
        rc_a, out_a, _ = _devcheck_run([py, os.path.join(tools, "maintenance_audit.py"), "--quiet"] + scope, 120)
        if verbose:
            print("── maintenance_audit ──\n%s" % out_a)
        audit_txt = (out_a.strip().split("\n")[-1] if out_a.strip() else "未读到")
        if rc_a != 0:
            fails.append("维护层自洽")
            print("[2/5] 自检              ✗ %s → python tools/maintenance_audit.py" % audit_txt)
        else:
            print("[2/5] 自检              通过（%s，语句切分 %s）｜%s" % (ver, stmt_txt, audit_txt))

    # 3) 正/反样本回归：只看汇总行，明细失败会出现在 --verbose
    rc, out, _ = _devcheck_run([py, os.path.join(tools, "ws.py"), "check-all"], 900)
    if verbose:
        print("── check-all ──\n%s" % out)
    pos = re.search(r"正样本 (\d+) 个：(\d+) 通过 / (\d+) 失败", out)
    neg = re.search(r"反向用例通过 (\d+) 个，失败 (\d+) 个", out)
    pos_txt = "正 %s/%s" % (pos.group(2), pos.group(1)) if pos else "正样本汇总未读到"
    neg_txt = "反 %s/%s" % (neg.group(1), str(int(neg.group(1)) + int(neg.group(2)))) if neg else "反向用例未读到"
    if rc != 0 or not pos or not neg:
        note_fail("check-all", out)
        fails.append("check-all")
        print("[3/5] check-all           ✗ 失败（%s、%s）→ python tools/ws.py check-all" % (pos_txt, neg_txt))
    else:
        print("[3/5] check-all           %s、%s" % (pos_txt, neg_txt))

    # 4) 标定 / 模式 / 语料
    seg, bad4 = [], []
    rc, out, _ = _devcheck_run([py, os.path.join(tools, "ws.py"), "calib"], 600)
    if verbose:
        print("── calib ──\n%s" % out)
    m = re.search(r"标定样本 (\d+) 个，偏差 (\d+) 个", out)
    if rc == 0 and m:
        seg.append("标定 %s 偏差 %s" % (m.group(1), m.group(2)))
    else:
        bad4.append("calib")
        seg.append("标定 ✗")
        note_fail("calib", out)
    rc, out, _ = _devcheck_run([py, os.path.join(tools, "selfcheck_modes.py")], 600)
    if verbose:
        print("── selfcheck_modes ──\n%s" % out)
    m = re.search(r"模式 (\d+) 个：干净 (\d+) / 有问题 (\d+)", out)
    if rc == 0 and m:
        seg.append("模式 %s 干净" % m.group(2))
    else:
        bad4.append("selfcheck_modes")
        seg.append("模式 ✗")
        note_fail("selfcheck_modes", out)

    # 语料 + 被拒样本：只要本机配了其中一个就跑（被拒样本是游戏真拒过的原字节，见私有仓 rejected/）
    want_corpus = (getattr(a, "corpus", False) or bool(os.environ.get("WS_CORPUS"))
                   or bool(local_paths.corpus_dir()) or bool(local_paths.rejected_dir()))
    if want_corpus and not public:
        rc, out, _ = _devcheck_run([py, os.path.join(tools, "corpus_check.py")], 1800)
        if verbose:
            print("── corpus ──\n%s" % out)
        m = re.search(r"结论：(通过|失败)", out)
        if rc == 0 and m and m.group(1) == "通过":
            seg.append("语料/被拒 通过")
        else:
            bad4.append("corpus")
            seg.append("语料/被拒 ✗")
            note_fail("corpus", out)
    else:
        seg.append("公开包模式，未运行私有语料回归" if public else "语料/被拒 跳过（没配目录）")
    if bad4:
        fails.append("标定/模式/语料")
        print("[4/5] calib/模式/语料      ✗ %s（%s）" % ("、".join(seg), "、".join(bad4)))
    else:
        print("[4/5] calib/模式/语料     %s" % "、".join(seg))

    # 5) 结论
    if fails and fails_out:
        print("\n失败详情（每块最后 12 行，完整输出加 --verbose）：")
        for label, lines in fails_out:
            print("── %s ──" % label)
            for ln in lines:
                print("  " + ln)
    if fails:
        print("[5/5] 结论                ✗ 失败：%s —— 先修再往下走（%.0f 秒）"
              % ("、".join(fails), time.time() - t0))
        return 1
    print("[5/5] 结论                全绿，可以交付（%.0f 秒）" % (time.time() - t0))
    return 0


def cmd_deliver(a):
    """交付：固定三行（文件 / 怎么跑 / 看哪里）。有必改就不打印交付。

    为什么要有它：交付说法每次都不一样（文件路径给相对、跑法漏了选模式、看哪里漏了日志），
    用户只做导入/试玩/提需求三件事，这三行必须每次一模一样。
    """
    path = a.file
    if not os.path.isfile(path):
        print("[错误] 找不到 %s" % path)
        return 1
    problems = core.full_lint(path, DATA)
    errors = [p for p in problems if p[1] == "error"]
    if errors:
        groups = _group_by_msg(errors, keep_lines=3)
        print("✗ %s：%d 处必改（%d 类），先修再交付（python tools/ws.py check \"%s\"）"
              % (os.path.basename(path), len(errors), len(groups), path))
        for msg, lines, total in groups[:3]:
            shown = msg if total == 1 else msg.split("——")[0].rstrip("。")
            print("  %s：%s" % (_fmt_line_list(lines, total), shown))
        if len(groups) > 3:
            print("  …还有 %d 类，用 check 看全部" % (len(groups) - 3))
        return 1
    text = open(path, encoding="utf-8", errors="replace").read()
    m = re.search(r"模式名称\s*[:：]\s*\"([^\"]*)\"", text)
    mode = m.group(1).strip() if m else os.path.splitext(os.path.basename(path))[0]
    if "记入查看器" in text:
        where = "工坊 → 查看器（跑完退回大厅再退游戏才落盘；python tools/ws.py readlog 自己读）"
    else:
        where = "游戏里直接看效果（这份文件没写查看器记录）"
    print("文件：%s" % os.path.abspath(path))
    print("怎么跑：导入 → 选「%s」 → 开始" % mode)
    print("看哪里：%s" % where)
    return 0


def main():
    ap = argparse.ArgumentParser(prog="ws", description="WorkshopLite 工具入口")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("check", help="校验 .ow")
    p.add_argument("--strict", action="store_true", help="额外跑数据未验证的检查，会有误报")
    p.add_argument("--json", action="store_true", help="输出结构化结果（给编辑器/CI）")
    p.add_argument("--max-warn", type=int, default=5, help="最多显示几条提示（默认 5）")
    p.add_argument("files", nargs="+")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("settings", help="按模式生成设置块")
    p.add_argument("--mode", required=True)
    p.add_argument("--hero", default=None, help="额外生成某个英雄的设置块")
    p.add_argument("--lobby", action="store_true", help="额外生成大厅块")
    p.add_argument("--all", action="store_true", help="（默认已是全量，此参数保留兼容）")
    p.add_argument("--safe", action="store_true", help="只写实测导入通过过的键")
    p.add_argument("--teams", action="store_true", help="英雄块用 队伍1/队伍2 形式（含队伍级键）")
    p.add_argument("--out", default=None)
    p.set_defaults(func=cmd_settings)

    p = sub.add_parser("modes", help="列出全部模式")
    p.set_defaults(func=cmd_modes)

    p = sub.add_parser("explain", help="按关键词查工坊报错文案")
    p.add_argument("keyword")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_explain)

    p = sub.add_parser("locate", help="游戏报错原文 → 模板 → 第几行 → 改法（报错闭环）")
    p.add_argument("error", help="游戏给的报错原文，整条粘进来")
    p.add_argument("--file", default=None, help="当时导入的 .ow 文件（给了才能指行）")
    p.add_argument("--context", type=int, default=2, help="报错行上下各显示几行")
    p.add_argument("--to-case", default=None, metavar="DIR",
                   help="把报错那一处抽成可单独导入的最小用例，写到 DIR（失败即回填）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_locate)

    p = sub.add_parser("知道", help="一条命令回答一个元素/设置键的全部已知事实（六段）")
    p.add_argument("name", nargs="?", default=None,
                   help="动作/值/事件/设置键/设置块名；可带参数（伤害(玩家, 玩家, 5)）")
    p.add_argument("--brief", action="store_true", help="只给身份 + 已知坑")
    p.add_argument("--json", action="store_true", help="机器读（六段结构）")
    p.add_argument("--audit", action="store_true", help="全量自查：0 崩溃 / 0 缺段 + 未答元素清单")
    p.add_argument("--as", dest="as_type", default=None,
                   help="同名时指定类型：动作/值/事件/扩展/设置键/设置块（如 生命值 既是值也是设置键）")
    p.add_argument("--out", default="", help="--audit 的清单输出路径")
    p.set_defaults(func=lambda a: __import__("know").run(a))

    p = sub.add_parser("doc", help="查官方说明（元素/参数/下拉选项）")
    p.add_argument("name", nargs="?", default=None, help="元素名，如 创建HUD文本")
    p.add_argument("--search", default=None, help="按关键词搜索说明")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_doc)

    p = sub.add_parser("scaffold", help="生成最小测试骨架（默认死斗，可用 --mode 换模式）")
    p.add_argument("--mode", default="死斗", help="模式名，见 ws.py modes")
    p.add_argument("--map", default=None, help="地图名 编号，例如「地图工坊室内 972777519512064577」；编号用 ws.py map-code 查；不给则死斗用工坊室内、其它模式不写地图")
    p.add_argument("--rule", default="测试", help="规则名")
    p.add_argument("--out", default=None, help="输出文件，不给则打印")
    p.set_defaults(func=cmd_scaffold)

    p = sub.add_parser("stats", help="查英雄/技能数值（生命值/冷却/弹匣）")
    p.add_argument("name", help="英雄名、技能名或字段名，如 半藏 / 岚 / 屏障生命值")
    p.add_argument("--ability", default="", help="再按技能名过滤（子串），如 --ability 岚")
    p.add_argument("--field", default="", help="再按字段名过滤（子串），如 --field 伤害")
    p.add_argument("--json", action="store_true", help="输出结构化结果（给编辑器/CI）")
    p.add_argument("--limit", type=int, default=40)
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("nums", help="按字段横查英雄默认数值（例：nums --field 射速）")
    p.add_argument("--field", default="", help="字段名子串，如 射速 / 冷却 / 生命值")
    p.add_argument("--hero", default="", help="只看某个英雄（子串）")
    p.add_argument("--conf", default="", choices=["", "已解析", "推定", "存疑", "缺失", "未解析"],
                   help="按置信度过滤（缺省全部）")
    p.add_argument("--list-fields", action="store_true", dest="list_fields", help="列出字段与行数")
    p.add_argument("--json", action="store_true", help="输出结构化结果")
    p.add_argument("--limit", type=int, default=60)
    p.set_defaults(func=cmd_nums)

    p = sub.add_parser("keyinfo", help="查一个设置键的全貌（页/类型/schema/模式/合法值/层限制）")
    p.add_argument("key")
    p.add_argument("--limit", type=int, default=12, help="模式列表最多显示几个")
    p.set_defaults(func=cmd_keyinfo)

    p = sub.add_parser("hero", help="列某英雄的设置页与可写键")
    p.add_argument("name")
    p.add_argument("--limit", type=int, default=15)
    p.set_defaults(func=cmd_hero)

    p = sub.add_parser("reveal", help="在文件管理器里选中某个文件（交付测试文件用）")
    p.add_argument("file")
    p.set_defaults(func=cmd_reveal)
    p = sub.add_parser("upgrade", help="从 GitHub 拉最新版本覆盖本技能（旧版自动备份）")
    p.add_argument("--check", action="store_true", help="只报告能不能升级，不动文件")
    p.add_argument("--force", action="store_true", help="版本相同也强制重装")
    p.add_argument("--tag", default="", help="指定 tag，如 v3.10.13")
    p.set_defaults(func=cmd_upgrade)
    p = sub.add_parser("update-check", help="查技能是否有新版本")
    p.set_defaults(func=cmd_update_check)

    p = sub.add_parser("baseline", help="比较数据基线与游戏版本")
    p.add_argument("--game-dir", default=None)
    p.set_defaults(func=cmd_baseline)

    p = sub.add_parser("check-all", help="回归：probes 与 calib 全部样本")
    p.set_defaults(func=cmd_check_all)

    p = sub.add_parser("defaults", help="查参数默认值")
    p.add_argument("funcs", nargs="+")
    p.set_defaults(func=cmd_defaults)

    p = sub.add_parser("report", help="生成误报/漏报的最小复现片段（脱敏）")
    p.add_argument("src")
    p.add_argument("-o", "--out")
    p.add_argument("--note", help="我为什么觉得这是误报")
    p.add_argument("--max-lines", type=int, default=40)
    p.add_argument("--strict", action="store_true")
    p.set_defaults(func=cmd_report)

    sub.add_parser("doctor", help="环境自检").set_defaults(func=cmd_doctor)

    p = sub.add_parser("fuzz", help="漏报率测试：随机改坏文件看能不能抓到")
    p.add_argument("file", nargs="?")
    p.add_argument("--corpus", action="store_true")
    p.add_argument("--rounds", type=int, default=10)
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(func=cmd_fuzz)

    p = sub.add_parser("corpus", help="跑真实模式语料回归（语料在私有仓）")
    p.add_argument("dir", nargs="?")
    p.add_argument("--update", action="store_true")
    p.set_defaults(func=cmd_corpus)

    p = sub.add_parser("fix", help="检查 + 自动修出可导入版本，再复校")
    p.add_argument("src")
    p.add_argument("-o", "--out")
    p.add_argument("--no-bools", action="store_true",
                   help="不修布尔词（默认修：导出把 开启/关闭 写成 启用/禁用，导入会整块被拒）")
    p.add_argument("--fix-bools", action="store_true", help=argparse.SUPPRESS)  # 兼容旧命令，默认已开
    p.add_argument("--keep-empty", action="store_true", help="保留「键:」后面没值的行（默认删掉）")
    p.add_argument("--in-place", dest="in_place", action="store_true",
                   help="允许覆盖原文件（默认只写 .fixed.ow；原地改会先留 .bak）")
    p.set_defaults(func=cmd_fix)

    p = sub.add_parser("normalize", help="修复导出失真：合并折行、把「无」改成「全部禁用」")
    p.add_argument("src")
    p.add_argument("-o", "--out", required=True)
    p.add_argument("--drop-empty", action="store_true", help="删掉「键:」后面没值的行（导出会把值吞掉）")
    p.add_argument("--fix-bools", action="store_true", help="同时把布尔项的 禁用/启用 改成 关闭/开启")
    p.set_defaults(func=cmd_normalize)

    p = sub.add_parser("selftest", help="工具自身体检（重复定义等）")
    p.set_defaults(func=cmd_selftest)
    p = sub.add_parser("totals", help="对比模型估算与游戏实测元素数（读私有实测表）")
    p.add_argument("--table")
    p.set_defaults(func=cmd_totals)

    p = sub.add_parser("calib", help="元素估算标定回归（全部实测样本）")
    p.set_defaults(func=cmd_calib)

    p = sub.add_parser("devcheck", help="一条命令跑完全部回归（生成器/selftest/check-all/标定/模式/语料）")
    p.add_argument("--corpus", action="store_true",
                   help="连真实语料一起跑（需 WS_CORPUS 指向 corpus/real；设了环境变量就自动跑）")
    p.add_argument("--verbose", action="store_true", help="打印每一步的原始输出（排查失败原因用）")
    p.add_argument("--public", action="store_true", help="公开 CI 使用仓内探针和公开维护文档，不运行私有语料回归")
    p.set_defaults(func=cmd_devcheck)

    p = sub.add_parser("deliver", help="交付：固定三行（文件 / 怎么跑 / 看哪里），有必改就不打印")
    p.add_argument("file")
    p.set_defaults(func=cmd_deliver)

    p = sub.add_parser("intake", help="用户原话 → 该跑什么 / 该读什么 / 该查什么 / 别做什么")
    p.add_argument("phrases", nargs="*", help="用户原话，整句粘进来")
    p.add_argument("--json", action="store_true", help="机器读")
    p.add_argument("--list", action="store_true", help="列出全部任务类型与关键词")
    p.set_defaults(func=lambda a: __import__("intake").run(a))

    p = sub.add_parser("map-code", help="查地图的工坊编号（写进 .ow 用）")
    p.add_argument("name", nargs="?", default=None, help="地图名，支持部分匹配；不给则列全部")
    p.set_defaults(func=cmd_map_code)

    p = sub.add_parser("runtime", help="检查数组边界与初始化、跨子程序下标、等待重入、规则顺序、追踪阈值和资源回收")
    p.add_argument("--all", action="store_true", help="同时列出需要结合触发路径复核的提示")
    p.add_argument("--json", action="store_true", help="输出结构化结果")
    p.add_argument("files", nargs="+", help="一个或多个中文工坊文件")
    p.set_defaults(func=lambda a: __import__("runtime_analysis").run(a))

    p = sub.add_parser("perf", help="排查工坊负载、显示开销和重复数组运算，定位可复用的表达式")
    p.add_argument("--all", action="store_true", help="也列出受触发频率和数据规模影响的复核项")
    p.add_argument("--json", action="store_true", help="输出结构化结果")
    p.add_argument("files", nargs="+", help="一个或多个 .ow/.txt 文件")
    p.set_defaults(func=lambda a: __import__("perf").run(a))

    p = sub.add_parser("count", help="元素数估算")
    p.add_argument("--legacy", action="store_true", help="用旧的经验模型（小样本 37/37，大文件偏低一半）")
    p.add_argument("files", nargs="+")
    p.set_defaults(func=cmd_count)

    p = sub.add_parser("publish", help="出发布文件（默认只出源码版）")
    p.add_argument("src")
    p.add_argument("--outdir", default=".")
    p.add_argument("--obf", default="", help="numbers,vars,rules,indexes,local-indexes")
    p.add_argument("--fix", action="store_true")
    p.add_argument("--budget", type=int, default=None,
                   help="fill 用：混淆后允许达到的元素总数（默认 32000，上限 32768）")
    p.set_defaults(func=lambda a: __import__("publish").main_with_args(a))

    p = sub.add_parser("gen", help="从导出重新生成 data/")
    p.add_argument("--src", required=True)
    p.add_argument("--out", default=DATA)
    p.set_defaults(func=lambda a: __import__("gen_data").main_with_args(a))

    p = sub.add_parser("diff", help="两个导出目录全量对照")
    p.add_argument("--prev", required=True)
    p.add_argument("--cur", required=True)
    p.set_defaults(func=lambda a: __import__("data_diff").main_with_args(a))

    p = sub.add_parser("readlog", help="读工坊查看器日志（游戏自动落盘，不用用户复制；--watch 等它写完）")
    p.add_argument("--dir", help="日志目录，默认 %%USERPROFILE%%\\Documents\\Overwatch\\Workshop")
    p.add_argument("--file", help="指定日志文件（不给就取最新的那个）")
    p.add_argument("--list", action="store_true", help="列出最近 10 个日志文件")
    p.add_argument("--raw", action="store_true", help="全部记录原样打印")
    p.add_argument("--expect", help="对期望值，例如 c1=2,c2=2,c3=1")
    p.add_argument("--expect-file", dest="expect_file",
                   help="期望表 .tsv（格号/结构说明/期望/容差/依据/备注），出「预期|实际|结论」差异表")
    p.add_argument("-v", "--verbose", action="store_true", help="差异表逐格明细连通过的也列")
    p.add_argument("--watch", action="store_true",
                   help="盯着日志目录：出现新文件且写完（--settle 秒没变化）就自动判读；纯文件轮询，不碰键鼠")
    p.add_argument("--settle", type=int, default=8, help="--watch 时文件多久没变化算写完（秒，默认 8）")
    p.add_argument("--timeout", type=int, default=900, help="--watch 最多等多久（秒，默认 900）")
    p.add_argument("--since", help="只接受 N 分钟内生成的日志（如 5m / 30s / 2h）；拿不到就报本次没有新日志")
    p.set_defaults(func=cmd_readlog)

    p = sub.add_parser("probe-template", help="生成探针骨架 .ow + 配套 expect.tsv（一格一计数器 + 对照组）")
    p.add_argument("--cells", type=int, default=8, help="格数（1-20，默认 8）")
    p.add_argument("--structures", default="", help="显式指定结构，逗号分隔（如 无条件,If真,If假）")
    p.add_argument("--seconds", type=int, default=12, help="跑多少秒（默认 12）")
    p.add_argument("--name", default="探针", help="模式名称")
    p.add_argument("--out", default="probe.ow", help="输出的 .ow")
    p.add_argument("--expect-out", dest="expect_out", default="", help="输出的 expect.tsv（默认同名）")
    p.add_argument("--no-readme", dest="no_readme", action="store_true",
                   help="不生成给用户看的 README.md（默认生成）")
    p.set_defaults(func=cmd_probe_template)

    p = sub.add_parser("probe-run", help="探针一条龙：验全自动 → 盯日志 → 出差异表（用户只管导入和点开始）")
    p.add_argument("probe", help="探针 .ow 文件")
    p.add_argument("--expect-file", dest="expect_file", help="期望表（默认同名 .expect.tsv）")
    p.add_argument("--dir", help="日志目录，默认 %%USERPROFILE%%\\Documents\\Overwatch\\Workshop")
    p.add_argument("--file", help="不盯目录，直接判读这份日志（补判/救火用）")
    p.add_argument("--timeout", type=int, default=900, help="最多等多久（秒，默认 900）")
    p.add_argument("--settle", type=int, default=8, help="没有 [end] 标记时，文件多久没变化算写完（秒，默认 8）")
    p.add_argument("--force", action="store_true",
                   help="探针没有自带房间设置 / check 有必改也照跑（被拒探针、手写探针用）")
    p.add_argument("--no-save", dest="no_save", action="store_true", help="不写 readings.md")
    p.add_argument("-v", "--verbose", action="store_true", help="差异表连通过的格子也列")
    p.add_argument("--strict", action="store_true", help="check 走严格档（会有误报）")
    p.set_defaults(func=cmd_probe_run)

    p = sub.add_parser("rule", help="查判定表：实测结论怎么用（docs/rules.tsv）")
    p.add_argument("query", nargs="*", help="关键词，空格分隔多个词")
    p.add_argument("--list", action="store_true", help="列出全部场景")
    p.set_defaults(func=lambda a: __import__("rules").run(a))

    p = sub.add_parser("verify", help="断言表验证闭环：列待验 / 回填等级 / 生成验证探针")
    p.add_argument("query", nargs="*", help="关键词（不给就列出还没验的）")
    p.add_argument("--set", help="回填哪一条（场景关键词）")
    p.add_argument("--level", help="回填的证据等级：L1/L2/L3")
    p.add_argument("--evidence", help="依据编号，例如 E-54")
    p.add_argument("--date", help="验证日期，默认今天")
    p.add_argument("--stale", type=int, help="列出超过 N 天没复核的已验条目")
    p.add_argument("--scaffold", type=int, help="生成 N 格验证探针骨架")
    p.add_argument("--out", help="--scaffold 的输出文件")
    p.set_defaults(func=lambda a: __import__("facts").run(a))

    args = ap.parse_args()
    return args.func(args)

# ---------------- settings: 按模式生成设置块 ----------------
VALUE_WORD_MAP = {"启用": "开启", "禁用": "关闭", "是": "开启", "否": "关闭"}

# 实测：这些键在游戏数据里有，但写进 .ow 的对应模式块会被判定为非法（"之后应有一个游戏模式设置"）
# 加进来之前必须实机导入验证过，不要凭感觉加。
# 实测（2026-10-21，三次导入失败）：这两个键在死斗模式的 .ow 块里被拒，
# 报错「第N行的"开启"之后应有一个游戏模式设置」。数据里有、页面里也有，但 .ow 不收。
NOT_WRITABLE = {"威能充能速度", "追赶等级时造成消灭威能加值"}


def _load_verified():
    """实测导入过的键（data/verified-keys.tsv）；文件不存在时返回 None 表示不过滤。"""
    import csv
    path = os.path.join(DATA, "verified-keys.tsv")
    if not os.path.isfile(path):
        return None
    return {r["key"] for r in csv.DictReader(open(path, encoding="utf-8"), delimiter="\t")}


def _load_settings_values():
    """settings.tsv -> {(schema, key): 第一个合法值}"""
    import csv
    path = os.path.join(DATA, "settings.tsv")
    out = {}
    with open(path, encoding="utf-8") as f:
        for row in csv.DictReader(f, delimiter="\t"):
            raw = (row.get("values") or "").strip()
            if not raw:
                if (row.get("type") or "").upper() == "BOOL":   # 布尔项数据里没有选项，默认开
                    out[(row.get("schema", ""), row.get("key", ""))] = {"value": "开启", "raw": "BOOL", "kind": "BOOL"}
                continue
            opts = [x.strip() for x in raw.split("|") if x.strip()]
            default = None
            concrete = []
            for o in opts:
                if o.startswith("默认"):
                    default = o[2:].strip()
                else:
                    concrete.append(o)
            first = (concrete or ["0"])[0]
            if "~" in first:
                first = first.split("~")[0].strip()
            kind = (row.get("type") or "").upper()

            # FLOAT：.ow 里用百分比表示（1.0 → 100%，0.15 → 15%）
            def as_pct(x):
                try:
                    v = float(x)
                except ValueError:
                    return None
                pct = v * 100
                return ("%d%%" % round(pct)) if abs(pct - round(pct)) < 0.01 else ("%.1f%%" % pct)

            if kind == "FLOAT":
                shown = as_pct(default if default is not None else first) or first
            else:
                shown = VALUE_WORD_MAP.get(first, first)
            out[(row.get("schema", ""), row.get("key", ""))] = {
                "value": shown, "raw": raw, "kind": kind, "default": default}
    _fill_settings_values_gaps(out)
    return out


def _fill_settings_values_gaps(out):
    """settings.tsv 缺的 13 个键，用 setting-schemas.tsv + enum-values.tsv 补默认值。

    S8 报告 §6.1：`ws.py settings --mode X` 以前会**静默漏掉**这些键
    （英雄限制 / 急救包刷新 / 游戏模式开始 / 英雄池上限 …），生成出来的设置块不完整。
    """
    import csv as _csv
    schemas = os.path.join(DATA, "setting-schemas.tsv")
    if not os.path.isfile(schemas):
        return
    enums = {}
    ep = os.path.join(DATA, "enum-values.tsv")
    if os.path.isfile(ep):
        for r in _csv.DictReader(open(ep, encoding="utf-8"), delimiter="\t"):
            raw = (r.get("合法值原文") or "").strip()
            if raw:
                enums[r.get("键名", "")] = [x.strip() for x in raw.split("|") if x.strip()]
    for r in _csv.DictReader(open(schemas, encoding="utf-8"), delimiter="\t"):
        schema, key = (r.get("schema") or "").strip(), (r.get("key") or "").strip()
        if not key or (schema, key) in out:
            continue
        kind = (r.get("type") or "").strip().upper()
        default = (r.get("default") or "").strip()
        if kind.startswith("BOOL"):
            on = (r.get("on") or "").strip() or "开启"
            out[(schema, key)] = {"value": on, "raw": on, "kind": "BOOL", "default": on}
        elif "ENUM" in kind:
            opts = enums.get(key) or []
            val = opts[0] if opts else ""
            if not val:
                continue
            out[(schema, key)] = {"value": val, "raw": "|".join(opts), "kind": "ENUM", "default": val}
        else:
            v = default or "0"
            out[(schema, key)] = {"value": v, "raw": v, "kind": kind, "default": default}


def _load_pages(name):
    import csv
    path = os.path.join(DATA, name)
    rows = list(csv.DictReader(open(path, encoding="utf-8"), delimiter="\t"))
    return rows


def build_settings_block(mode, hero=None, lobby=False, allow_all=True, teams=False):
    """生成「设置」块。

    实测结论（2026-10-21，实机导入成功）：
    - 模式下面**只需要一个块**装完所有键；不要 综合 / 英雄 子块
    - 块归属自由：只要键属于该模式的 schema 并集即可
    - FLOAT 用百分比表示（1.0 → 100%）
    """
    pages = _load_pages("mode-pages.tsv")
    vals = _load_settings_values()
    rows = [r for r in pages if r["owner"] == mode]
    if not rows:
        known = sorted({r["owner"] for r in pages})
        raise SystemExit("没有这个模式：%s\n可用的有：%s" % (mode, "、".join(known[:20]) + (" …" if len(known) > 20 else "")))

    allow = None if allow_all else _load_verified()
    ranges = core.load_setting_ranges(os.path.join(DATA, "setting-ranges.tsv"))
    bad_parent = core.load_key_parent_layers()
    seen, body, common = set(), [], []
    for r in sorted(rows, key=lambda x: x["key"]):
        key = r["key"]
        if not key or key in seen:
            continue
        seen.add(key)
        if allow is not None and key not in allow:
            continue
        meta = vals.get((r["schema_guid"], key)) or vals.get((mode, key)) or vals.get((r["page"], key))
        if not meta:
            continue
        value = _clamp_setting_value(key, meta["value"], ranges)
        line = "\t\t\t%s: %s" % (key, value)
        # 实测被拒的组合（如 允许切换英雄 写在 决斗先锋 块内）改放 模式 > 综合，
        # 否则生成出来的文件自己过不了 check（2026-10-24 55 个模式自查发现）
        if mode in (bad_parent.get(key) or set()):
            common.append(line)
        else:
            body.append(line)
    if not body and not common:
        raise SystemExit("模式 %s 没有可写的键" % mode)

    lines = ["设置", "{"]
    if lobby:
        lines += build_lobby_block(vals, mode=mode)
    lines += ["\t模式", "\t{"]
    if body:
        lines += ["\t\t%s" % mode, "\t\t{"]
        lines += body
        lines += ["\t\t}"]
    if common:
        lines += ["", "\t\t综合", "\t\t{"]
        lines += common
        lines += ["\t\t}"]
    lines += ["\t}"]
    if hero:
        hb = build_hero_block(hero, vals, teams=teams)
        if hb:
            lines += hb
    lines += ["}", ""]
    return "\n".join(lines)



def _value_of(vals, schema, key):
    meta = vals.get((schema, key))
    if not meta:
        for (sc, k), m in vals.items():
            if k == key:
                return m["value"]
        return None
    return meta["value"]


def _clamp_setting_value(key, value, ranges):
    """生成的默认值若超出权威范围，夹到最近的边界。

    2026-10-24 自查发现：斗球推力倍率 / 排球推力倍率 权威范围是 1~3，
    但生成器没有默认值就写 0，生成出来的文件被自己的 check 判「超出范围」。
    宁可写边界值，也不写一个越界的数。
    """
    if not ranges or key not in ranges:
        return value
    lo, hi, _lv = ranges[key]
    s = str(value).strip()
    m = re.match(r"^(-?\d+(?:\.\d+)?)\s*(%?)$", s)
    if not m:
        return value
    num, pct = float(m.group(1)), bool(m.group(2))
    v = num / 100.0 if pct else num
    new = v
    if hi is not None and new > hi:
        new = hi
    if lo is not None and new < lo:
        new = lo
    if new == v:
        return value                      # 没越界：原样返回，不动格式
    return ("%g%%" % (new * 100)) if pct else ("%g" % new)


def build_lobby_block(vals, mode=None):
    import csv
    path = os.path.join(DATA, "lobby-keys.tsv")
    rows = list(csv.DictReader(open(path, encoding="utf-8"), delimiter="\t"))
    lines = ["\t大厅", "\t{"]
    for r in sorted(rows, key=lambda x: x["key"]):
        v = r.get("default_value") or _value_of(vals, "", r["key"])
        # 自由混战人数上限 跟模式类型走：团队模式必须 0，死斗类至少 1
        # （规则与 core.check_lobby_ffa_slots 同源；2026-10-24 自查：团队模式生成 10 会自打脸）
        if mode and r["key"] == "自由混战人数上限":
            if mode.startswith(core.TEAM_MODES):
                v = "0"
            elif mode.startswith(core.FFA_MODES):
                v = v or "1"
        if v:
            lines.append("\t\t%s: %s" % (r["key"], v))
    lines.append("\t}")
    return lines


def _load_hero_safe():
    import csv
    path = os.path.join(DATA, "hero-safe-keys.tsv")
    if not os.path.isfile(path):
        return None
    return {r["key"] for r in csv.DictReader(open(path, encoding="utf-8"), delimiter="\t")}


PERCENT_HINTS = ("冷却时间", "充能速度", "倍率", "持续时间", "最长时间", "生命值", "伤害量",
                  "治疗量", "移动速度", "重力", "弹道速度", "垂直跳跃", "复活时间", "复生时间")
BOOL_SUFFIX_EXCEPTIONS = ("无限", "充能完毕")


BOOL_OFF_DEFAULT = ("被动生命值恢复",)


def _guess_value(key):
    """按键名猜默认值：百分比类写 100%，布尔类写 开启（这两类实测都被接受）。"""
    if key in BOOL_OFF_DEFAULT:
        return "关闭"
    if key.endswith(BOOL_SUFFIX_EXCEPTIONS):
        return "开启"
    if any(h in key for h in PERCENT_HINTS):
        return "100%"
    return "开启"


def _load_visible_keys(hero):
    """data/hero-visible-keys.tsv：游戏页实际显示的键（截图/导出为证）。"""
    import csv
    off = os.path.join(DATA, "hero-official-keys.tsv")
    path = off if os.path.isfile(off) else os.path.join(DATA, "hero-visible-keys.tsv")
    if not os.path.isfile(path):
        return None
    rows = [r["key"] for r in csv.DictReader(open(path, encoding="utf-8"), delimiter="\t") if r["hero"] == hero]
    return rows or None


TEAM_LEVEL_KEYS = ("技能冷却时间",)


def build_hero_block(hero, vals, teams=False):
    """英雄级设置块。

    键名优先用「游戏页实际显示的键」(data/hero-visible-keys.tsv)；
    该英雄还没建立可见键集时返回 None —— 宁可不出，也不瞎拼。
    """
    keys = _load_visible_keys(hero)
    if not keys:
        import sys
        print("  跳过英雄 %s：还没有可见键集（data/hero-visible-keys.tsv）" % hero, file=sys.stderr)
        return None
    body = []
    for key in sorted(set(keys)):
        body.append("\t\t\t\t%s: %s" % (key, _guess_value(key)))
    if not teams:
        return (["\t英雄", "\t{", "\t\t综合", "\t\t{", "\t\t\t%s" % hero, "\t\t\t{"]
                + body + ["\t\t\t}", "\t\t}", "\t}"])
    out = ["\t英雄", "\t{"]
    for team in ("队伍1", "队伍2"):
        out += ["\t\t%s" % team, "\t\t{"]
        out += ["\t\t\t%s: 100%%" % k for k in TEAM_LEVEL_KEYS]
        out += ["\t\t\t%s" % hero, "\t\t\t{"] + ["\t" + b for b in body] + ["\t\t\t}"]
        out += ["\t\t}"]
    out += ["\t}"]
    return out


def _skill_version():
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "SKILL.md")
    try:
        for line in open(path, encoding="utf-8"):
            if line.startswith("version:"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return None


def _cache_path():
    """更新检查的缓存落在用户目录，不写进技能目录。

    以前写在 `data/.update-cache.json`，还进了 git：每跑一次 check 就脏一次工作区，
    私有仓的 sync_diff 也会因为它报一条假差异。`data/` 按铁律是生成物，不该被运行期写。
    """
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME") or tempfile.gettempdir()
    d = os.path.join(base, "WorkshopLite")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        d = tempfile.gettempdir()
    return os.path.join(d, "update-cache.json")


def check_update(quiet=True, force=False):
    """查 GitHub 最新 release。缓存 24 小时；任何失败都静默。"""
    import json, time, urllib.request
    cache = _cache_path()
    legacy = os.path.join(DATA, ".update-cache.json")   # 老安装留下的位置，只读兼容
    now = time.time()
    info = None
    src = cache if os.path.isfile(cache) else legacy
    if not force and os.path.isfile(src):
        try:
            c = json.load(open(src, encoding="utf-8"))
            if now - c.get("t", 0) < 86400:
                info = c
        except (OSError, ValueError):
            pass
    if info is None:
        tag = None
        # 首选 raw 文件（不限流）；API 有 60 次/小时的匿名限额，会 403
        try:
            url = "https://raw.githubusercontent.com/%s/main/SKILL.md" % REPO
            req = urllib.request.Request(url, headers={"User-Agent": "workshop-lite"})
            with urllib.request.urlopen(req, timeout=2.0) as r:
                for line in r.read(4000).decode("utf-8", "replace").splitlines():
                    if line.startswith("version:"):
                        tag = line.split(":", 1)[1].strip()
                        break
        except Exception:
            pass
        if not tag:
            try:
                req = urllib.request.Request(
                    "https://api.github.com/repos/%s/releases/latest" % REPO,
                    headers={"User-Agent": "workshop-lite", "Accept": "application/vnd.github+json"})
                with urllib.request.urlopen(req, timeout=2.0) as r:
                    tag = json.load(r).get("tag_name", "").lstrip("v")
            except Exception:
                return None                  # 没网 / 超时 / 限流：静默
        if not tag:
            return None
        info = {"t": now, "latest": tag}
        try:
            json.dump(info, open(cache, "w", encoding="utf-8"))
        except OSError:
            pass
    cur, latest = _skill_version(), info.get("latest")

    def vt(v):
        try:
            return tuple(int(x) for x in str(v).lstrip("v").split("."))
        except ValueError:
            return (0,)

    if cur and latest and vt(latest) > vt(cur):      # 只有线上更新才提示
        return (cur, latest)
    return None


def _print_update_hint():
    try:
        hit = check_update()
    except Exception:
        return
    if hit:
        cur, latest = hit
        print("  提示：技能有新版本 v%s（当前 v%s）" % (latest, cur))
        print("        升级：npx skills add %s" % REPO)



def _http_get(url, timeout=30, binary=False):
    """下载：先直连，失败再走本机 Clash 代理（127.0.0.1:7897）。"""
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "workshop-lite"})
    last = None
    for proxies in (None, {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"}):
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies or {}))
            with opener.open(req, timeout=timeout) as r:
                return r.read() if binary else r.read().decode("utf-8", "replace")
        except Exception as e:      # noqa: BLE001
            last = e
    raise last


def _find_editor():
    """能打开纯文本的编辑器。用户要求用记事本，别动 VS Code（会抢焦点、加载整个工作区）。"""
    import shutil as _sh
    if os.name == "nt":
        nt = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32", "notepad.exe")
        if os.path.isfile(nt):
            return nt
        hit = _sh.which("notepad.exe")
        if hit:
            return hit
    return _sh.which("gedit") or _sh.which("xdg-open") or None


def cmd_reveal(args):
    """直接用编辑器打开文件（交付测试文件时用）。

    用户要的是「文件直接在我眼前打开」，不是开个文件夹去里面找。
    """
    import subprocess
    path = os.path.abspath(args.file)
    if not os.path.exists(path):
        print("[错误] 找不到 %s" % path)
        return 1
    ed = _find_editor()
    try:
        if ed:
            subprocess.Popen([ed, path], shell=ed.lower().endswith(".cmd"))
            print("已用 %s 打开：%s" % (os.path.basename(ed), path))
        elif os.name == "nt":
            os.startfile(path)      # 交给系统关联程序
            print("已用系统关联程序打开：%s" % path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception as e:          # noqa: BLE001
        print("打开失败（%s）；文件在这里：%s" % (e, path))
        return 1
    return 0


def cmd_upgrade(args):
    """从 GitHub 拉最新版本覆盖本技能（旧 data/docs/tools 备份到 .backup-vX）。

    注意：会覆盖 tools/ 等目录，跑之前先确认本地改动已经发版，否则会被冲掉。
    """
    import io, shutil, tarfile, tempfile
    local = _skill_version() or "0"
    try:
        main = _http_get("https://raw.githubusercontent.com/%s/main/SKILL.md" % REPO, timeout=8)
    except Exception as e:          # noqa: BLE001
        print("查不到远端版本（%s）；先确认网络/代理。" % e)
        return 1
    remote = ""
    for line in main.splitlines():
        if line.startswith("version:"):
            remote = line.split(":", 1)[1].strip()
            break
    if not remote:
        print("远端 SKILL.md 里没有 version 行，放弃升级。")
        return 1
    print("本地 v%s → 远端 v%s" % (local, remote))
    if remote == local and not args.force:
        print("已是最新，无需升级。")
        return 0
    if args.check:
        print("可升级；去掉 --check 才会覆盖（旧 data/docs/tools 备份到 .backup-v%s）。" % local)
        print("注意：本地未发版的改动会被远端覆盖，先发版或先提交。")
        return 1
    url = "https://api.github.com/repos/%s/tarball/%s" % (REPO, args.tag or ("v" + remote))
    print("下载 %s …" % url)
    try:
        blob = _http_get(url, timeout=180, binary=True)
    except Exception as e:          # noqa: BLE001
        print("下载失败：%s" % e)
        return 1
    tmp = tempfile.mkdtemp(prefix="wslite-")
    try:
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tg:
            tg.extractall(tmp)
        src = None
        for root, _dirs, files in os.walk(tmp):
            if "SKILL.md" in files and os.path.isdir(os.path.join(root, "tools")):
                src = root
                break
        if not src:
            print("压缩包里没找到 SKILL.md + tools/，放弃。")
            return 1
        backup = os.path.join(ROOT, ".backup-v%s" % local)
        os.makedirs(backup, exist_ok=True)
        for name in ("data", "docs", "tools"):
            old = os.path.join(ROOT, name)
            if os.path.isdir(old):
                shutil.copytree(old, os.path.join(backup, name), dirs_exist_ok=True)
        changed = 0
        for name in ("SKILL.md", "VERSION", "data", "docs", "tools", "agents", "assets", "references", "scripts"):
            s = os.path.join(src, name)
            if not os.path.exists(s):
                continue
            d = os.path.join(ROOT, name)
            if os.path.isdir(s):
                shutil.copytree(s, d, dirs_exist_ok=True)
                changed += sum(len(f) for _r, _d2, f in os.walk(s))
            else:
                shutil.copy2(s, d)
                changed += 1
        for root, dirs, _f in os.walk(os.path.join(ROOT, "tools")):
            for x in list(dirs):
                if x == "__pycache__":
                    shutil.rmtree(os.path.join(root, x), ignore_errors=True)
        print("已升级到 v%s（覆盖 %d 个文件）。旧版备份：%s" % (remote, changed, backup))
        print("下一步：python tools/ws.py selftest && python tools/ws.py check-all")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def cmd_update_check(args):
    hit = check_update(quiet=False, force=True)
    if hit:
        print("有新版本：当前 v%s → 最新 v%s" % hit)
        print("升级：npx skills add %s" % REPO)
        return 1
    if _skill_version():
        print("已是最新（v%s）" % _skill_version())
    else:
        print("查不到最新版本（没网 / 超时 / 限流）")
    return 0


def cmd_explain(args):
    """按关键词搜工坊报错文案（数据来自游戏内的报错字符串）。"""
    import csv
    path = os.path.join(DATA, "errors.tsv")
    rows = list(csv.DictReader(open(path, encoding="utf-8"), delimiter="\t"))
    kw = args.keyword.lower()
    hits = [r for r in rows if kw in r["text"].lower() or kw in r["group"].lower()]
    if not hits:
        print("没有匹配“%s”的报错文案（共 %d 条）" % (args.keyword, len(rows)))
        return 1
    for r in hits[: args.limit]:
        print("[%s%s] %s" % (r["layer"], " " + r["group"] if r["group"] else "", r["text"]))
    if len(hits) > args.limit:
        print("…共 %d 条，用 --limit 调整" % len(hits))
    return 0


def cmd_locate(args):
    """游戏报错原文 → 命中报错模板 → 文件第几行 → 一句话改法。

    主线 A1：本地只能提前拦 27% 的解析器级报错，剩下靠这条兜底。
    """
    import locate
    return locate.locate(args.error, DATA, file_path=args.file,
                         radius=args.context, as_json=args.json,
                         to_case=getattr(args, "to_case", None))


def _load_tsv(name):
    """读 data/ 下的 tsv，返回字典列表；文件不存在返回空列表。"""
    import csv as _csv
    path = os.path.join(DATA, name)
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8-sig") as f:
        return list(_csv.DictReader(f, delimiter="\t"))


def cmd_keyinfo(a):
    """一个设置键的全貌：属于哪一页、什么类型、哪些 schema/模式、合法值、语料挂哪层。

    把以前几张贴不上线的手工表（key-map / enum-values / mode-schemas / schema-keys）
    汇到一个查询入口，回答「这个键该写在哪、能写什么」。
    """
    key = a.key.strip()
    rows = []
    km = [r for r in _load_tsv("key-map.tsv") if (r.get("键") or "").strip() == key]
    st = [r for r in _load_tsv("settings.tsv") if (r.get("key") or "").strip() == key]
    sk = [r for r in _load_tsv("schema-keys.tsv") if (r.get("key") or "").strip() == key]
    ev = [r for r in _load_tsv("enum-values.tsv") if (r.get("键名") or "").strip() == key]
    pl = [r for r in _load_tsv("key-parent-layers.tsv") if (r.get("key") or "").strip() == key]

    if not (km or st or sk):
        print("没有「%s」这个键。相似的有：" % key)
        import difflib
        pool = sorted({(r.get("键") or "") for r in _load_tsv("key-map.tsv")} |
                      {(r.get("key") or "") for r in _load_tsv("settings.tsv")})
        for c in difflib.get_close_matches(key, [p for p in pool if p], n=6):
            print("  ", c)
        return 1

    print("=== %s ===" % key)
    for r in km:
        print("页        %s（%s）第 %s 个" % (r.get("页名"), r.get("页GUID"), r.get("页内序")))
        print("类型      %s" % (r.get("类型") or "?"))
        if r.get("键名串ID"):
            print("串ID      %s" % r.get("键名串ID"))
    for r in st:
        print("数据表    %s / %s    显示词：%s" % (r.get("schema"), r.get("type"), r.get("values") or "（空）"))
    if sk:
        names = sorted({(r.get("schema_name") or "") + "(" + (r.get("schema_guid") or "") + ")" for r in sk})
        print("所属schema " + "、".join(names))
        sch_names = {(r.get("schema_name") or "").strip() for r in sk}
        modes = []
        for r in _load_tsv("mode-schemas.tsv"):
            if sch_names & {(s or "").strip() for s in (r.get("schemas") or "").split("|")}:
                m = (r.get("mode") or "").strip()
                if m and m not in modes:
                    modes.append(m)
        if modes:
            shown = modes[:a.limit]
            print("出现在的模式（%d 个）%s%s"
                  % (len(modes), "、".join(shown), " …" if len(modes) > len(shown) else ""))
    if ev:
        for r in ev:
            print("合法值    %s" % (r.get("合法值原文") or "")[:70])
            if r.get("依据"):
                print("          依据 %s" % (r.get("依据") or "")[:70])
    if pl:
        for r in pl:
            print("层限制    只能写在「%s」（%s）" % (r.get("allowed_parents"), r.get("source") or ""))
    if not pl:
        print("层限制    （没有实机结论；不确定就写在「模式 > 综合」或该模式块里，别嵌套过深）")
    return 0


def cmd_hero(a):
    """列某英雄的设置页与键（data/hero-pages.tsv，1919 行，之前没人读）。"""
    name = a.name.strip()
    rows = [r for r in _load_tsv("hero-pages.tsv") if (r.get("owner") or "").strip() == name]
    if not rows:
        print("没有「%s」的英雄页数据。可用：" % name)
        owners = sorted({(r.get("owner") or "").strip() for r in _load_tsv("hero-pages.tsv") if r.get("owner")})
        print("  " + "、".join(owners[:30]) + (" …" if len(owners) > 30 else ""))
        return 1
    pages = {}
    for r in rows:
        pages.setdefault((r.get("page_no") or "", r.get("page") or ""), []).append(r)
    print("=== %s：%d 个设置页 ===" % (name, len(pages)))
    for (no, page), items in sorted(pages.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        seen, keys = set(), []
        for r in items:
            k = (r.get("key") or "").strip()
            if not k or k in seen:
                continue
            seen.add(k)
            keys.append(k)
        tpl = [k for k in keys if "%1$s" in k or "%s" in k]
        real = [k for k in keys if k not in tpl]
        print("\n[%s] %s（%d 个可写键）" % (no, page, len(real)))
        for k in real[:a.limit]:
            print("   ", k)
        if len(real) > a.limit:
            print("    …还有 %d 个，用 --limit 调大" % (len(real) - a.limit))
        if tpl:
            print("    （另有 %d 个模板键，如 %s —— 每个技能各一份）" % (len(tpl), tpl[0]))
    return 0


def cmd_settings(args):
    text = build_settings_block(args.mode, hero=args.hero, lobby=args.lobby, allow_all=not args.safe, teams=args.teams)
    if args.out:
        open(args.out, "w", encoding="utf-8", newline="").write(text.replace("\n", "\r\n"))
        print("已写入 %s" % args.out)
    else:
        print(text)
    return 0


def cmd_modes(args):
    pages = _load_pages("mode-pages.tsv")
    cnt = {}
    for r in pages:
        cnt[r["owner"]] = cnt.get(r["owner"], 0) + 1
    for name, n in sorted(cnt.items(), key=lambda x: -x[1]):
        print("%-16s %4d 条" % (name, n))
    return 0


if __name__ == "__main__":
    sys.exit(main())


