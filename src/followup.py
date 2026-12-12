# -*- coding: utf-8 -*-
"""问询闭环：对方回了新版报价之后，逐条核对「问的事到底改了没有」。

## 为什么这件事值得单独做

问询单发出去以后，业主拿到一份「已修改」的新版，通常只会看总价——
但总价降了不等于问的问题解决了：可能把问的漏项补上、同时把别的单价调高，
也可能只是删了一行重复计价、其余一字未动。

这个模块把「问询单」当成施工里的 **punch list（整改清单）**：
每条问询可判为已落实、未落实或待人工确认。可以自动判定的条目给出原表依据。

## 三条纪律

1. **只核对事实，不评价答复**：写「闭水试验已单列（第 132 行）」，
   不写「对方很有诚意」；写「乳胶漆单价由 18 调到 22」，不写「涨价不合理」。
2. **判定必须能指回原表**：每条状态都带行号 / 金额 / 条款原文，无法核对的标 `unknown`，
   不猜。
3. **单独列出「新增问题」**：对方补了 A 却顺手加了 B，只报「落实率 80%」会掩盖 B。
   这一条学 reviewdog 的 `filter-mode=added`——只关心这次改动新引入的东西。
"""
import math
from collections import defaultdict

try:  # 支持 `from src import followup` 与 sys.path 里直接 `import followup`
    from . import pipeline
except ImportError:  # pragma: no cover
    import pipeline

STATUS_CN = {"resolved": "已落实", "open": "未落实", "unknown": "待人工确认"}
PROVISIONAL = ("暂定", "暂估", "待定", "按实结算", "按实际", "据实", "多退少补", "另计", "另收",
               "以实际为准", "按现场", "实测", "另算", "不含", "不包括")


def _rows_by_cid(quote):
    out = defaultdict(list)
    for r in (quote.get("rows") or []):
        if r.get("cid"):
            out[r["cid"]].append(r)
    return out


def _line_identity(row):
    # 单价和行号可以变。名称、规格或计价单位变化时需要人工确认是否仍为同一行。
    return (str(row.get("name") or "").strip(),
            " ".join(str(row.get("spec") or "").split()),
            pipeline.norm_unit(row.get("unit")))


def _money(x):
    try:
        return "{:,.2f}".format(float(x))
    except (TypeError, ValueError):
        return "—"


def _lines_of(rows):
    return "、".join(str(r.get("no")) for r in rows)


def _arithmetic(item, before_rows, after_rows):
    source = str(item.get("line") or "")
    if not source or "…" in source:
        return "unknown", "原版算术警示的明细序号不完整，请逐行复核"
    line_ids = source.split(",")
    originals = [r for r in before_rows if str(r.get("no")) in line_ids]
    if len(originals) != len(line_ids) or len({str(r.get("no")) for r in originals}) != len(line_ids):
        return "unknown", "原版序号 %s 缺失或重复，请确认对应明细" % source

    before_keys = [_line_identity(r) for r in before_rows]
    after_index = defaultdict(list)
    for row in after_rows:
        after_index[_line_identity(row)].append(row)
    matched, uncertain, differences = [], [], []
    for original in originals:
        key = _line_identity(original)
        options = after_index.get(key) or []
        if not all((key[0], key[2])) or before_keys.count(key) != 1 or len(options) != 1:
            uncertain.append(original)
            continue
        row = options[0]
        delta = pipeline.line_arithmetic_difference(row)
        if delta is None or not math.isfinite(delta) or row["amount"] <= 0:
            uncertain.append(original)
            continue
        matched.append(row)
        if abs(delta) > 1:
            differences.append("新版序号 %s 相差 %s 元" % (row.get("no"), _money(delta)))
    origin = "原版序号 %s" % _lines_of(originals)
    if differences:
        return "open", "%s；%s" % (origin, "，".join(differences))
    if uncertain:
        return "unknown", "%s；序号 %s 的对应明细缺失、不唯一或金额不完整" % (
            origin, _lines_of(uncertain))
    return "resolved", "%s → 新版序号 %s；数量 × 单价与合价的差额在 1 元内" % (
        origin, _lines_of(matched))


def _judge(item, rows, before_rows, after_rows, after_res):
    """返回 (status, evidence)。每一支都必须能说清「凭哪一行判的」。"""
    kind = item.get("kind")
    cid = item.get("cid")
    recon = after_res.get("recon") or {}

    if kind == "unit_review":
        # 单位可以改，行号可以重排。仅用唯一的同名、同规格行核销，不能靠空 cid 匹配。
        key = _line_identity(item)[:2]
        originals = [r for r in before_rows if _line_identity(r)[:2] == key]
        matches = [r for r in after_rows if _line_identity(r)[:2] == key]
        if len(matches) != 1 or len(originals) > 1 or not key[0]:
            return "unknown", "同名同规格的明细缺失或不唯一，请人工确认施工范围"
        row = matches[0]
        actual = pipeline.pricing_unit(row.get("unit"))
        expected = pipeline.pricing_unit(item.get("expected_unit"))
        source = f'新版序号 {row["no"]}，单位「{row.get("unit") or "未列"}」'
        if actual not in {"㎡", "m"} or expected not in {"㎡", "m"}:
            return "unknown", source + "，请人工确认计量方式"
        if actual != expected:
            return "open", source + "，仍需核对折算依据"
        delta = pipeline.line_arithmetic_difference(row)
        if (delta is None or not math.isfinite(delta) or abs(delta) > 1 or row["amount"] <= 0
                or any(word in pipeline._row_text(row) for word in PROVISIONAL)):
            return "unknown", source + "，工程量、金额或计价范围仍待确认"
        return "resolved", source + "，单位已与参考口径一致，数量和单价可复算"

    if kind == "missing":
        rs = rows.get(cid) or []
        if cid and any(x.get("cid") == cid and x.get("expected_unit")
                       for x in after_res.get("risks", [])):
            return "unknown", "新版序号 %s 的计量单位仍待核对" % _lines_of(rs)
        if not rs:
            # 宁可漏判也不替对方说「补过了」：概念对不上时交给人工
            return "open", "新版未找到同一概念（%s）的条目；若对方换了写法，请人工核对" % (cid or "—")
        positive = [r for r in rs if r["amount"] > 0 and r.get("align_conf", 0) >= 0.90
                    and not any(p in pipeline._row_text(r) for p in PROVISIONAL)]
        if positive and not any(m.get("cid") == cid for m in after_res.get("missing", [])):
            amt = sum(r["amount"] for r in positive)
            return "resolved", "新版序号 %s 已单列，金额 %s 元" % (_lines_of(positive), _money(amt))
        return "unknown", "新版序号 %s 的同类明细存在金额、范围或工序识别待确认项" % _lines_of(rs)

    if kind == "duplicate":
        if not cid:
            return "unknown", "该重复项没有概念锚点，无法机读比对"
        # 用引擎在新版上的结论，而不是数行数：同一概念可能合法拆成多行（分部位）
        left = [d for d in (after_res.get("duplicates") or []) if d.get("cid") == cid]
        if left:
            return "open", "新版仍判为重复（序号 %s）" % "、".join(
                str(x) for x in (left[0].get("lines") or []))
        retained = rows.get(cid) or []
        if len(retained) != 1 or retained[0].get("align_conf", 0) < 0.90 or retained[0]["amount"] <= 0:
            return "unknown", "新版未找到唯一、明确计价的同一工序，请手工确认合并范围"
        return "resolved", "新版保留一行明确计价的同工序明细（序号 %s）" % _lines_of(retained)

    if kind == "arithmetic":
        return _arithmetic(item, before_rows, after_rows)

    if kind == "recon":
        grand = recon.get("grand")
        delta = recon.get("diff")
        if not grand or delta is None or recon.get("discount_ambiguous"):
            return "unknown", "新版缺少可核对的印刷合计，或减项口径仍待确认"
        source = f"新版合计序号 {grand.get('no') or '—'}，与计算值相差 {_money(delta)} 元"
        if recon.get("ok") is True:
            return "resolved", source + "，在对账容差内"
        return "open", source

    if kind == "unit":
        rs = rows.get(cid) or []
        dims = {pipeline.unit_dim(r.get("unit")) for r in rs}
        known = dims - {None, "item"}
        target = set(item.get("target_dims") or [])
        previous_count = sum(r.get("cid") == cid for r in before_rows)
        if len(known) > 1:
            return "open", "新版序号 %s 仍混用 %s" % (_lines_of(rs), " / ".join(sorted(known)))
        if (not known or dims != known or len(rs) < previous_count
                or any(r.get("align_conf", 0) < 0.90 for r in rs)):
            return "unknown", "新版同类明细缺失、减少或计量口径不清，请确认改动范围"
        if item.get("cross_quote") and len(target) != 1:
            return "unknown", "其他报价的参照量纲不唯一，需要人工确认折算关系"
        if target and known != target:
            return "open", "新版序号 %s 的单位仍与约定的比对口径不同" % _lines_of(rs)
        return "resolved", "新版序号 %s 已统一为 %s" % (
            _lines_of(rs), " / ".join(dict.fromkeys(r["unit"] for r in rs)))

    if kind == "obligation":
        category = item.get("obligation_id")
        patterns = item.get("patterns") or []
        current = next((x for x in after_res.get("obligations", []) if category and x.get("id") == category), None)
        if current:
            return "open", "新版序号 %s 仍写有「%s」" % (
                "、".join(map(str, current.get("lines") or [])), "、".join(current.get("patterns") or []))
        hits = [r for r in after_rows if any(p in pipeline._row_text(r) for p in patterns if p)]
        if hits:
            return "open", "新版序号 %s 仍有原问询措辞" % _lines_of(hits)
        return "unknown", "原措辞已变更，请核对新版是否书面明确了结算范围、上限或责任"

    return "unknown", "该条目没有可机读的锚点（旧版问询单），请人工核对"


def _risk_key(x):
    """风险的「身份」。分组条目的 line 是一串行号（`7,23,27…`），
    只要单据多一行它就会变——按 (rule, line) 比会把「行号集合变了」误报成新问题。"""
    line = str(x.get("line") or "")
    if x.get("cid"):
        return (x.get("rule"), "cid:" + str(x["cid"]))
    if "," in line or "行" in line:
        return (x.get("rule"), "group")
    return (x.get("rule"), line)


def _signature(res):
    """新版 - 旧版 的差异键：只比「问题本身」，不比金额措辞。"""
    miss = {m.get("cid") for m in (res.get("missing") or []) if m.get("cid")}
    dup = {d.get("cid") for d in (res.get("duplicates") or []) if d.get("cid")}
    risk = {_risk_key(x) for x in (res.get("risks") or [])}
    return {"missing": miss, "duplicates": dup, "risks": risk}


def _new_findings(before_res, after_res):
    if not before_res:
        return []
    b, a = _signature(before_res), _signature(after_res)
    out = []
    for m in after_res.get("missing") or []:
        if m.get("cid") and m["cid"] not in b["missing"]:
            out.append({"kind": "missing", "subject": m.get("concept") or m.get("name"),
                        "detail": "新版新增漏项"})
    for d in after_res.get("duplicates") or []:
        if d.get("cid") and d["cid"] not in b["duplicates"]:
            out.append({"kind": "duplicate", "subject": d.get("concept"),
                        "detail": "新版新增重复计价 %s 元" % _money(d.get("amount"))})
    for x in after_res.get("risks") or []:
        if _risk_key(x) not in b["risks"]:
            out.append({"kind": x.get("rule") or "risk",
                        "subject": x.get("concept") or ("第 %s 行" % x.get("line")),
                        "detail": "新版新出现的口径/算术风险 %s 元" % _money(x.get("amount"))})
    return out


def check(inq, after_quote, after_res, before_res=None):
    """逐条核对问询单在新版里是否落实。

    inq：`inquiry.build()` 的产物（含 kind / cid / line / patterns 锚点）
    after_quote / after_res：新版报价与它的 `audit()` 结果
    before_res：旧版 audit 结果；给了它才能报「新增问题」
    """
    rows = _rows_by_cid(after_quote)
    after_rows = after_quote.get("rows") or []
    before_rows = ((before_res or {}).get("quote") or {}).get("rows") or []

    items, counts = [], {"resolved": 0, "open": 0, "unknown": 0}
    for sec in inq["sections"]:
        for it in sec["items"]:
            status, ev = _judge(it, rows, before_rows, after_rows, after_res)
            counts[status] = counts.get(status, 0) + 1
            items.append({"no": len(items) + 1, "section": sec["title"],
                          "subject": it["subject"], "kind": it.get("kind") or "unknown",
                          "status": status, "evidence": ev})

    judged = counts["resolved"] + counts["open"]
    before_total = inq["meta"].get("declared_total")
    after_total = after_quote.get("total")
    return {
        "meta": {
            "before_label": inq["meta"].get("quote_label"),
            "quote_reference": inq["meta"].get("quote_reference"),
            "after_label": after_quote.get("label"),
            "before_total": before_total,
            "after_total": after_total,
            "delta": (None if before_total is None or after_total is None
                      else round(float(after_total) - float(before_total), 2)),
        },
        "items": items,
        "summary": {
            "total": len(items),
            "resolved": counts["resolved"],
            "open": counts["open"],
            "unknown": counts["unknown"],
            "rate": round(counts["resolved"] / judged, 3) if judged else None,
        },
        "new_findings": _new_findings(before_res, after_res),
        "new_findings_checked": before_res is not None,
        "limits": "落实率只统计可自动核对的事项。工序缺失、明细无法唯一配对或条款仅改字时，需要人工核对。",
    }


def to_markdown(r):
    m, s = r["meta"], r["summary"]
    rate = "—" if s["rate"] is None else "%d%%" % round(s["rate"] * 100)
    L = ["# 问询落实情况核对", "",
         "> 旧版：%s｜%s 元；新版：%s｜%s 元；差额 **%s** 元" % (
             m["before_label"] or "—", _money(m["before_total"]),
             m["after_label"] or "—", _money(m["after_total"]),
             f'{m["delta"]:+,.2f}' if m["delta"] is not None else "—"),
         "> 原版核对编号 %s" % (m.get("quote_reference") or "—"),
         "", "共 %d 条问询：**已落实 %d / 未落实 %d / 待人工确认 %d**，落实率 %s。" % (
             s["total"], s["resolved"], s["open"], s["unknown"], rate), "",
         "| # | 问询条目 | 状态 | 依据 |", "|---:|---|---|---|"]
    for it in r["items"]:
        L.append("| %d | %s | %s | %s |" % (
            it["no"], it["subject"], STATUS_CN.get(it["status"], it["status"]), it["evidence"]))
    L.append("")
    if r["new_findings"]:
        L.append("## 新版新增的问题（%d 项）" % len(r["new_findings"]))
        L.append("")
        for x in r["new_findings"]:
            L.append("- **%s**：%s" % (x["subject"], x["detail"]))
        L.append("")
    else:
        L.append("本次规则未识别到新增问题。" if r["new_findings_checked"] else "缺少原版审计，尚未检查新增问题。")
        L.append("")
    L.append("---")
    L.append("")
    L.append("> %s" % r["limits"])
    return "\n".join(L) + "\n"


def _esc(s):
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _delta_phrase(delta):
    """总价怎么变的——必须和数据同向。

    页面原来写死「总价降了不等于问题解决了」，而演示数据其实是 **+664**。
    一句和数字反向的话，比不说更糟：评委一眼就能看出我们没核对过自己的输出。
    """
    if not isinstance(delta, (int, float)):
        return "总价无法比较"
    if delta > 0:
        return '总价还涨了 <b class="up">%s 元</b>' % _money(abs(delta))
    if delta < 0:
        return '总价降了 <b class="down">%s 元</b>' % _money(abs(delta))
    return "总价没变"


def to_html(r, top_html=""):
    """网页版：和问询单同一套视觉（IKB × 纸白 × 墨黑），可直接 Ctrl/⌘+P 存 PDF。

    top_html：可选的一段说明 / 上传入口（放在摘要之后、明细表之前）。
    结果页与上传入口放一起——否则用户看完演示，还要自己找去哪传自己的两版。
    """
    m, s = r["meta"], r["summary"]
    rate = "—" if s["rate"] is None else "%d%%" % round(s["rate"] * 100)
    delta = m["delta"]
    css = """
:root{--ink:#0A0A0A;--paper:#FAFAF8;--ikb:#002FA7;--grey:#6B7280;--hair:#E4E2DC;--faint:#8A877F;
--ok:#0F5132;--okbg:#E7F3EC;--open:#8A4B0F;--openbg:#FBEFE2;--unk:#4B5563;--unkbg:#EEF0F3}
*{box-sizing:border-box}
body{font-family:-apple-system,"PingFang SC","Helvetica Neue",sans-serif;background:var(--paper);
 color:var(--ink);margin:0;line-height:1.75;font-size:14px}
.masthead{background:var(--ikb);color:#fff;padding:10px 48px;display:flex;justify-content:space-between}
.masthead .brand{font-weight:700;letter-spacing:.12em;font-size:13px}
.wrap{max-width:1000px;margin:0 auto;padding:0 48px 56px}
h1{font-size:30px;margin:34px 0 6px;letter-spacing:-.01em}
.sub{color:var(--faint);font-size:13px}
.chips{display:flex;gap:10px;flex-wrap:wrap;margin:22px 0 6px}
.chip{background:#fff;border:1px solid var(--hair);border-radius:2px;padding:12px 16px;min-width:118px}
.chip .n{font-size:24px;font-weight:700;line-height:1.2}
.chip .t{font-size:12px;color:var(--grey)}
.chip.rate .n{color:var(--ikb)}
.lead{margin:14px 0 4px;font-size:15px}
.lead b{font-size:17px}
/* 涨红跌绿：这是中国用户看报价的习惯 */
.lead b.up{color:#B33A2B}
.lead b.down{color:#0F5132}
table{width:100%;border-collapse:collapse;margin:18px 0 8px;font-size:13px}
th{text-align:left;color:var(--grey);font-weight:600;border-bottom:1px solid var(--ink);
 padding:8px 6px;font-size:12px;letter-spacing:.03em}
td{border-bottom:1px solid var(--hair);padding:9px 6px;vertical-align:top}
td.no{width:36px;color:var(--faint)}
td.st{width:96px}
.badge{display:inline-block;font-size:12px;padding:2px 8px;border-radius:2px;white-space:nowrap}
.badge.resolved{background:var(--okbg);color:var(--ok)}
.badge.open{background:var(--openbg);color:var(--open)}
.badge.unknown{background:var(--unkbg);color:var(--unk)}
.ev{color:var(--grey)}
h2{font-size:15px;margin:30px 0 8px;letter-spacing:.04em}
ul.new{margin:6px 0 0;padding-left:20px;color:var(--grey)}
.note{background:#fff;border-left:4px solid var(--ikb);padding:12px 16px;color:var(--grey);
 font-size:12.5px;margin:22px 0}
footer{margin-top:34px;border-top:1px solid var(--hair);padding-top:12px;color:var(--faint);font-size:12px}
@media print{body{background:#fff}.wrap{padding:0}.masthead{background:#fff;color:var(--ink);
 border-bottom:2px solid var(--ikb)}}
"""
    parts = [
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>问询落实情况核对 · %s → %s</title><style>%s</style></head><body>" % (
            _esc(m["before_label"]), _esc(m["after_label"]), css),
        '<div class="masthead"><div class="brand">装明白 · 问询落实核对</div>'
        '<div style="font-size:12px">只核对事实，不评价答复</div></div>',
        '<div class="wrap">',
        "<h1>问询落实情况核对</h1>",
        '<div class="sub">旧版 %s（%s 元）→ 新版 %s（%s 元）</div>' % (
            _esc(m["before_label"]), _money(m["before_total"]),
            _esc(m["after_label"]), _money(m["after_total"])),
        '<div class="sub">原版核对编号 <code>%s</code></div>' % _esc(m.get("quote_reference") or "—"),
        '<div class="chips">',
        '<div class="chip"><div class="n">%d</div><div class="t">问询条目</div></div>' % s["total"],
        '<div class="chip"><div class="n">%d</div><div class="t">已落实</div></div>' % s["resolved"],
        '<div class="chip"><div class="n">%d</div><div class="t">未落实</div></div>' % s["open"],
        '<div class="chip"><div class="n">%d</div><div class="t">待人工确认</div></div>' % s["unknown"],
        '<div class="chip rate"><div class="n">%s</div><div class="t">落实率（可自动核对）</div></div>' % rate,
        "</div>",
        '<p class="lead">%s——但总价变化不等于问的问题解决了，要看下面这一列。</p>'
        % _delta_phrase(delta),
        top_html,
        "<table><thead><tr><th>#</th><th>问询条目</th><th>状态</th><th>依据</th></tr></thead><tbody>",
    ]
    for it in r["items"]:
        parts.append(
            '<tr><td class="no">%d</td><td>%s</td><td class="st">'
            '<span class="badge %s">%s</span></td><td class="ev">%s</td></tr>' % (
                it["no"], _esc(it["subject"]), _esc(it["status"]),
                _esc(STATUS_CN.get(it["status"], it["status"])), _esc(it["evidence"])))
    parts.append("</tbody></table>")
    if r["new_findings"]:
        parts.append("<h2>新版新增的问题（%d 项）</h2><ul class=\"new\">" % len(r["new_findings"]))
        for x in r["new_findings"]:
            parts.append("<li><b>%s</b>：%s</li>" % (_esc(x["subject"]), _esc(x["detail"])))
        parts.append("</ul>")
    else:
        message = "本次规则未识别到新增问题。" if r["new_findings_checked"] else "缺少原版审计，尚未检查新增问题。"
        parts.append(f'<h2>新版新增的问题</h2><p class="ev">{message}</p>')
    parts.append('<div class="note">%s</div>' % _esc(r["limits"]))
    parts.append("<footer>本页由装明白按两版报价原文生成；每条状态都可回到新版的对应行号核对。"
                 "落实不等于质量合格——它只说明「问到的那件事，原文变了没有」。</footer>")
    parts.append("</div></body></html>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# 自测：双向断言。重点不是「能判出已落实」，而是
# **没改的绝不能被判成已落实**——那等于替对方背书。
# ---------------------------------------------------------------------------

def _q(label, total, rows):
    return {"label": label, "total": total, "rows": rows}


def _row(no, name, cid, unit="m2", amount=100.0, spec=""):
    return {"no": str(no), "name": name, "spec": spec, "note": "",
            "unit": unit, "qty": 1.0, "price": amount, "amount": amount, "cid": cid,
            "align_conf": 0.98}


def _inq(items):
    return {"meta": {"quote_label": "旧版", "declared_total": 10000.0},
            "sections": [{"title": "一、测试", "intro": "", "items": items}]}


def self_test():
    results = []

    def case(name, ok, detail=""):
        results.append({"name": name, "status": "pass" if ok else "fail", "detail": detail})

    # 1) 锚点必须齐：问询单每种条目都要带 kind，否则闭环核不了
    try:
        try:
            from . import inquiry as _inquiry_mod
        except ImportError:
            import inquiry as _inquiry_mod
        fake_res = {
            "missing": [{"concept": "闭水试验", "cid": "c1", "tier": "review", "ref_amount": None}],
            "duplicates": [{"concept": "地面找平", "cid": "c2", "amount": 98, "lines": ["57"],
                            "evidence": {"basis": ""}}],
            "risks": [{"rule": "R8_arithmetic", "line": "3", "amount": 5,
                       "cid": "c3", "evidence": {"basis": ""}}],
            "recon": {"ok": False, "diff": 5, "detail_sum": 1, "fee_sum": 1, "grand": {"amount": 2}},
            "obligations": [{"title": "按实结算", "confirm": "？", "patterns": ["按实结算"],
                             "amount": 100}],
            "cross_unit": [],
        }
        built = _inquiry_mod.build({"label": "甲", "total": 1}, fake_res)
        kinds = [it.get("kind") for s in built["sections"] for it in s["items"]]
        case("问询单每种条目都带 kind 锚点", all(kinds) and len(kinds) >= 5, str(kinds))
    except Exception as e:  # noqa: BLE001
        case("问询单每种条目都带 kind 锚点", False, repr(e))

    # 2) 漏项补齐 → 已落实；没补 → 未落实（负向）
    q_done = _q("新版", 10100.0, [_row(1, "闭水试验", "c1", amount=150.0)])
    q_same = _q("新版", 10000.0, [_row(9, "别的东西", "c9")])
    it = [{"no": 1, "subject": "闭水试验", "kind": "missing", "cid": "c1"}]
    r1 = check(_inq(it), q_done, {"missing": [], "duplicates": [], "risks": [], "recon": {}})
    r2 = check(_inq(it), q_same, {"missing": [], "duplicates": [], "risks": [], "recon": {}})
    case("补上了 → 已落实", r1["items"][0]["status"] == "resolved", r1["items"][0]["evidence"])
    case("没补 → 未落实（不许替对方说改好了）", r2["items"][0]["status"] == "open",
         r2["items"][0]["evidence"])

    # 3) 重复计价：合并成 1 行才算落实，剩 2 行不算
    dup = [{"no": 1, "subject": "地面找平", "kind": "duplicate", "cid": "c2"}]
    one = _q("新版", 10000.0, [_row(57, "地面找平", "c2")])
    two = _q("新版", 10000.0, [_row(57, "地面找平", "c2"), _row(58, "地面找平", "c2")])
    d1 = check(_inq(dup), one, {"duplicates": [], "risks": [], "recon": {}})
    d2 = check(_inq(dup), two,
               {"duplicates": [{"cid": "c2", "lines": ["57", "58"]}], "risks": [], "recon": {}})
    case("引擎已不判重复 → 已落实", d1["items"][0]["status"] == "resolved")
    case("引擎仍判重复 → 未落实", d2["items"][0]["status"] == "open")
    case("重复项没有 cid → 标 unknown，不猜",
         check(_inq([{"no": 1, "subject": "x", "kind": "duplicate", "cid": None}]),
               one, {"duplicates": [], "risks": [], "recon": {}})["items"][0]["status"] == "unknown")

    # 4) 口径：统一为一种量纲才算落实
    unit = [{"no": 1, "subject": "踢脚线", "kind": "unit", "cid": "c4"}]
    uni = _q("新版", 1, [_row(1, "踢脚线", "c4", unit="m"), _row(2, "踢脚线", "c4", unit="M")])
    mixed = _q("新版", 1, [_row(1, "踢脚线", "c4", unit="m"), _row(2, "踢脚线", "c4", unit="根")])
    u1 = check(_inq(unit), uni, {"risks": [], "recon": {}})
    u2 = check(_inq(unit), mixed, {"risks": [], "recon": {}})
    case("同量纲不同写法 → 已落实", u1["items"][0]["status"] == "resolved",
         u1["items"][0]["evidence"])
    case("仍是两种量纲 → 未落实", u2["items"][0]["status"] == "open")
    # m 与 M 必须被认成同一量纲，否则又会像 R5 那样误报
    case("m/M 大小写不算两种口径",
         len({pipeline.unit_dim("m"), pipeline.unit_dim("M")} - {None}) == 1)

    # 5) 开口条款：只换措辞不能关掉问题
    ob = [{"no": 1, "subject": "按实结算", "kind": "obligation", "patterns": ["按实结算"]}]
    gone = _q("新版", 1, [_row(1, "水电改造", "c5", spec="按图施工")])
    still = _q("新版", 1, [_row(1, "水电改造", "c5", spec="按实结算，多退少补")])
    o1 = check(_inq(ob), gone, {"risks": [], "recon": {}})
    o2 = check(_inq(ob), still, {"risks": [], "recon": {}})
    case("条款原词已删除 → 待人工确认", o1["items"][0]["status"] == "unknown")
    case("条款仍出现 → 未落实", o2["items"][0]["status"] == "open")

    # 6) 算术：新版该行仍错 → 未落实
    ar = [{"no": 1, "subject": "第 3 行", "kind": "arithmetic", "line": "3"}]
    original_row = dict(_row(3, "地面找平", "c2"), price=95.0)
    raw_before = {"quote": _q("旧版", 100, [original_row])}

    def arithmetic(rows, before=raw_before, items=ar):
        return check(_inq(items), _q("新版", 100, rows), {"risks": []}, before_res=before)["items"][0]

    moved = dict(original_row, no="12")
    fixed = dict(moved, price=100.0)
    case("仍有算术差额但换序号 → 未落实", arithmetic([moved])["status"] == "open")
    corrected = arithmetic([fixed])
    case("已改且换序号 → 以新版位置为证", corrected["status"] == "resolved" and "12" in corrected["evidence"])
    case("仅删错行 → 待人工确认", arithmetic([])["status"] == "unknown")
    case("序号复用但项目不同 → 待人工确认",
         arithmetic([_row(3, "墙面找平", "c3")])["status"] == "unknown")
    case("同名同口径多行 → 待人工确认",
         arithmetic([fixed, dict(fixed, no="13")])["status"] == "unknown")
    case("原版同口径多行 → 待人工确认", arithmetic(
        [fixed], {"quote": _q("旧版", 200, [original_row, dict(original_row, no="4")])}
    )["status"] == "unknown")
    case("工程量或单价缺失 → 待人工确认", arithmetic([dict(fixed, qty=0)])["status"] == "unknown")
    case("截断的聚合警示 → 待人工确认",
         arithmetic([fixed], items=[dict(ar[0], line="3,4,5…")])["status"] == "unknown")

    blank = _q("新版", 0, [])
    case("删重复工序 → 待人工确认", check(
        _inq(dup), blank, {"duplicates": []})["items"][0]["status"] == "unknown")
    case("删计量工序 → 待人工确认", check(_inq(unit), blank, {})["items"][0]["status"] == "unknown")
    clash = _inq([dict(unit[0], cross_quote=True, target_dims=["area"])])
    case("跨单量纲仍不同 → 未落实", check(clash, uni, {})["items"][0]["status"] == "open")
    case("量纲未知的行 → 待人工确认",
         check(_inq(unit), _q("新版", 1, [_row(1, "踢脚线", "c4", unit="?")]), {})["items"][0]["status"] == "unknown")
    recon_inq = _inq([{"kind": "recon", "subject": "印刷合计"}])
    case("删印刷合计 → 待人工确认", check(
        recon_inq, blank, {"recon": {"ok": None, "diff": None}})["items"][0]["status"] == "unknown")
    case("确有印刷合计且已对账 → 已落实", check(
        recon_inq, blank, {"recon": {"grand": {"no": "14"}, "ok": True, "diff": 0}})["items"][0]["status"] == "resolved")
    case("开口条款换同类措辞 → 未落实", check(
        _inq([dict(ob[0], obligation_id="ob_settle_actual")]), gone,
        {"obligations": [{"id": "ob_settle_actual", "lines": ["8"], "patterns": ["以实际为准"]}]}
    )["items"][0]["status"] == "open")
    case("低置信工序与暂估行保留人工核对", all(check(_inq(it), _q("新版", 100, [row]), {})["items"][0]["status"]
         == "unknown" for row in (dict(q_done["rows"][0], align_conf=0.80), dict(q_done["rows"][0], note="暂估"))))

    # 7) 新增问题必须单列：补了闭水试验，但多了一条漏项，不能被 100% 掩盖
    before = {"missing": [{"cid": "c1", "concept": "闭水试验"}], "duplicates": [], "risks": []}
    after = {"missing": [{"cid": "c7", "concept": "成品保护"}], "duplicates": [], "risks": []}
    r7 = check(_inq(it), q_done, after, before_res=before)
    case("新版新增漏项被单列",
         any(x["kind"] == "missing" for x in r7["new_findings"]),
         str(r7["new_findings"]))
    # 8) 旧版就有的问题不能算「新增」
    r8 = check(_inq(it), q_done, before, before_res=before)
    case("旧版已有的问题不算新增", not r8["new_findings"], str(r8["new_findings"]))

    # 9) 落实率只按「能判的」算，unknown 不掺进分母
    mixed_inq = _inq(it + [{"no": 2, "subject": "旧条目", "kind": None}])
    r9 = check(mixed_inq, q_done, {"risks": [], "recon": {}})
    case("unknown 不进落实率分母",
         r9["summary"]["unknown"] == 1 and r9["summary"]["rate"] == 1.0,
         str(r9["summary"]))

    # 10) 空问询单不许冒出「100%」
    empty = check(_inq([]), q_done, {"risks": [], "recon": {}})
    case("没有问询时不报落实率", empty["summary"]["rate"] is None, str(empty["summary"]))

    # 11) 网页版与 markdown 同源：同一份结果，两边都要有这条状态
    html = to_html(r1)
    case("HTML 含落实率与状态徽标",
         "落实率" in html and "已落实" in html and "badge resolved" in html)
    case("HTML 行数 = 条目数 + 表头",
         html.count("<tr>") == r1["summary"]["total"] + 1, str(html.count("<tr>")))
    # 12) 报价单里的项目名会原样进 HTML——必须转义，否则一张单据就能注入脚本
    xss = check(_inq([{"no": 1, "subject": "<script>alert(1)</script>",
                       "kind": "missing", "cid": "c1"}]), q_done, {"risks": [], "recon": {}})
    case("HTML 转义用户文本", "<script>" not in to_html(xss))

    # 13) 总价方向必须和数据一致：涨了不能说「降了」
    up_html = to_html(r1)  # before 10000 → after 10100（+100）
    down_html = to_html(check(_inq(it), _q("新版", 9900.0, [_row(1, "闭水试验", "c1")]),
                              {"risks": [], "recon": {}}))
    case("总价上涨 → 文案说涨，不许说降",
         "涨了" in up_html and "降了" not in up_html)
    case("总价下降 → 文案说降", "降了" in down_html and "涨了" not in down_html)
    case("总价持平 → 说没变", "总价没变" in to_html(
        check(_inq(it), _q("新版", 10000.0, [_row(1, "闭水试验", "c1")]),
              {"risks": [], "recon": {}})))

    # 14) 上传入口与结果同页：表单只能出现一次，且必须在明细表之前
    with_form = to_html(r1, top_html='<form action="/followup"></form>')
    case("上传表单在结果页且只出现一次",
         with_form.count("<form") == 1
         and with_form.find("<form") < with_form.find("<table"))
    case("不传表单时页面干净", "<form" not in html)

    failed = [r for r in results if r["status"] != "pass"]
    return {"self_test": "PASS" if not failed else "FAIL",
            "checks": len(results), "passed": len(results) - len(failed),
            "results": results,
            "violations": [r["name"] for r in failed]}


def main(argv=None):
    import argparse
    import json
    ap = argparse.ArgumentParser(description="问询闭环核验自测")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if not a.self_test:
        ap.error("目前只支持 --self-test；核对请用 scripts/check_followup.py")
    out = self_test()
    if a.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        for r in out["results"]:
            print("  %s %s%s" % ("✓" if r["status"] == "pass" else "✗", r["name"],
                                 ("  ← " + r["detail"]) if r["status"] != "pass" else ""))
        print("%s 问询闭环双向断言 %d/%d" % (out["self_test"], out["passed"], out["checks"]))
    return 0 if out["self_test"] == "PASS" else 1


if __name__ == "__main__":
    import sys
    sys.exit(main())
