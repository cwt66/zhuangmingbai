# -*- coding: utf-8 -*-
"""同一工程的两版报价对照，区分可核验的金额变化与待复核的明细。"""
from collections import defaultdict
import math
import re
import unicodedata

try:
    from . import money, pipeline
except ImportError:
    import money
    import pipeline


LOCATION_TERMS = ("墙面", "顶面", "天花", "地面", "厨房", "卫生间", "阳台",
                  "主卧", "次卧", "客厅", "餐厅", "玄关", "过道")


def _content(value):
    return "".join(unicodedata.normalize("NFKC", str(value or "")).split()).casefold()


def _key(row):
    cid = row.get("cid")
    if cid and (row.get("align_conf", 1) or 0) >= 0.90:
        return "cid:" + str(cid)
    return "name:" + _content(row.get("name"))


def _num(row, field):
    try:
        value = float(row.get(field) or 0)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value):
        raise ValueError("报价金额和工程量必须是有限数值")
    return value


def _amount(row):
    return money.q2(_num(row, "amount"))


def _brief(row):
    return {
        "no": str(row.get("no") or ""), "name": row.get("name") or "",
        "spec": row.get("spec") or "", "note": row.get("note") or "", "cid": row.get("cid"),
        "unit": row.get("unit") or "", "qty": _num(row, "qty"),
        "price": _num(row, "price"), "amount": float(_amount(row)),
    }


def _signature(row):
    return (_content(row.get("name")), _content(row.get("spec")), _content(row.get("note")),
            pipeline.pricing_unit(row.get("unit")))


def _index(rows, key):
    grouped = defaultdict(list)
    for pos, row in enumerate(rows):
        grouped[key(row)].append(pos)
    return grouped


def _take_matches(before, after, key, *, equivalent=False):
    """先匹配明确的明细，剩余项交给下一层证据。"""
    indexed_before = _index(before, key)
    indexed_after = _index(after, key)
    pairs, used_before, used_after = [], set(), set()
    for identity, left in indexed_before.items():
        right = indexed_after.get(identity, [])
        if not right or len(left) != len(right) or (len(left) != 1 and not equivalent):
            continue
        for i, j in zip(left, right):
            pairs.append((before[i], after[j]))
            used_before.add(i)
            used_after.add(j)
    return (pairs, [r for i, r in enumerate(before) if i not in used_before],
            [r for j, r in enumerate(after) if j not in used_after])


def _pair_group(before, after):
    if not before or not after:
        return [], before, after
    if len(before) == len(after) == 1:
        return [(before[0], after[0])], [], []

    def exact(row):
        return (*_signature(row), _num(row, "qty"), _num(row, "price"), _amount(row))

    pairs, before, after = _take_matches(before, after, exact, equivalent=True)
    for key in (lambda row: (*_signature(row), _num(row, "qty")), _signature,
                lambda row: _signature(row)[:2]):
        matched, before, after = _take_matches(before, after, key)
        pairs.extend(matched)
    return pairs, before, after


def _different_scope(before, after):
    if _content(before.get("spec")) != _content(after.get("spec")):
        return True
    a, b = _content(before.get("name")), _content(after.get("name"))
    if a == b:
        return False
    def qualifiers(name):
        return re.findall(r"\([^)]*\)", name), tuple(t for t in LOCATION_TERMS if t in name)

    return qualifiers(a) != qualifiers(b)


def _total(quote, rows):
    total = quote.get("total")
    if total is not None and total != "":
        return money.q2(_num(quote, "total"))
    return sum((_amount(row) for row in rows), money.q2(0))


def diff(q1, q2):
    """按确定性证据配对，保留两版序号并提供逐分可复算的差额分解。"""
    rows1, rows2 = q1.get("rows") or [], q2.get("rows") or []
    g1, g2 = _index(rows1, _key), _index(rows2, _key)
    added, removed, changed, unit_mismatch, pending = [], [], [], [], []
    unchanged = 0
    pending_delta = money.q2(0)

    def hold(left, right, reason):
        nonlocal pending_delta
        delta = sum((_amount(row) for row in right), money.q2(0)) - sum(
            (_amount(row) for row in left), money.q2(0))
        pending_delta += delta
        pending.append({"before": [_brief(row) for row in left], "after": [_brief(row) for row in right],
                        "delta_amount": float(delta), "reason": reason})

    for key in dict.fromkeys((*g1, *g2)):
        a = [rows1[i] for i in g1.get(key, [])]
        b = [rows2[j] for j in g2.get(key, [])]
        pairs, old_rest, new_rest = _pair_group(a, b)

        if old_rest and new_rest:
            hold(old_rest, new_rest, "同工序剩余明细无法唯一配对，请确认部位与范围")
        else:
            added.extend(map(_brief, new_rest))
            removed.extend(map(_brief, old_rest))

        for r1, r2 in pairs:
            u1, u2 = r1.get("unit") or "", r2.get("unit") or ""
            d_amt = _amount(r2) - _amount(r1)
            d_qty = _num(r2, "qty") - _num(r1, "qty")
            d_price = _num(r2, "price") - _num(r1, "price")
            item = {
                "no1": str(r1.get("no") or ""), "no2": str(r2.get("no") or ""),
                "cid": r2.get("cid") or r1.get("cid"), "name": r2.get("name") or r1.get("name") or "",
                "unit1": u1, "unit2": u2, "qty1": _num(r1, "qty"), "qty2": _num(r2, "qty"),
                "amount1": float(_amount(r1)), "amount2": float(_amount(r2)),
                "delta_amount": float(d_amt),
            }
            if pipeline.pricing_unit(u1) != pipeline.pricing_unit(u2) or (
                    not u1.strip() and not u2.strip() and (abs(d_qty) >= 1e-9 or abs(d_price) >= 1e-9 or d_amt)):
                unit_mismatch.append(dict(item, note="计价单位不一致或缺失"))
                pending_delta += d_amt
                continue
            if _different_scope(r1, r2):
                hold([r1], [r2], "规格或施工部位变化，请确认新版是否沿用原施工范围")
                continue
            note_changed = _content(r1.get("note")) != _content(r2.get("note"))
            reason = _reason(d_qty, d_price, d_amt, note_changed)
            if not reason:
                unchanged += 1
                continue
            changed.append(dict(item, unit=u2 or u1, price1=_num(r1, "price"), price2=_num(r2, "price"),
                                delta_qty=round(d_qty, 4), delta_price=round(d_price, 4), reason=reason,
                                note1=r1.get("note") or "", note2=r2.get("note") or ""))

    total1, total2 = _total(q1, rows1), _total(q2, rows2)
    added_amount = money.sum2(x["amount"] for x in added)
    removed_amount = money.sum2(x["amount"] for x in removed)
    changed_delta = money.sum2(x["delta_amount"] for x in changed)
    explained = added_amount - removed_amount + changed_delta
    ledger_delta = total2 - total1
    unreconciled = ledger_delta - explained - pending_delta
    movement = money.sum2(abs(x["amount"]) for x in [*added, *removed]) + money.sum2(
        abs(x["delta_amount"]) for x in changed)
    base = abs(total1)
    return {
        "v1": {"label": q1.get("label") or "v1", "file": q1.get("file") or "",
               "rows": len(rows1), "total": float(total1)},
        "v2": {"label": q2.get("label") or "v2", "file": q2.get("file") or "",
               "rows": len(rows2), "total": float(total2)},
        "added": sorted(added, key=lambda x: -x["amount"]),
        "removed": sorted(removed, key=lambda x: -x["amount"]),
        "changed": sorted(changed, key=lambda x: -abs(x["delta_amount"])),
        "unit_mismatch": unit_mismatch,
        "pending": pending,
        "summary": {
            "total1": float(total1), "total2": float(total2), "delta": float(ledger_delta),
            "added_amount": float(added_amount), "removed_amount": float(removed_amount),
            "changed_delta": float(changed_delta), "explained_delta": float(explained),
            "pending_delta": float(pending_delta), "unexplained": float(unreconciled),
            "net_rate": round(float(ledger_delta / base), 4) if base else None,
            "change_rate": round(float(movement / base), 4) if base else None,
            "counts": {"added": len(added), "removed": len(removed), "changed": len(changed),
                       "unchanged": unchanged, "unit_mismatch": len(unit_mismatch)},
        },
        "method": {
            "match_by": "同工序多行按明细名称、规格、单位及计价证据配对",
            "unit_rule": "单位、规格或部位无法核实时，账面差额列入待复核",
            "scope": "仅同一项目、同一计价口径的两版对比，不做跨公司比价",
            "note": "账面差额反映明细合计变动，仍需确认工程范围与计价约定",
        },
    }


def _reason(d_qty, d_price, d_amount, note_changed):
    parts = []
    if abs(d_qty) >= 1e-9:
        parts.append("工程量增加" if d_qty > 0 else "工程量减少")
    if abs(d_price) >= 1e-9:
        parts.append("单价上调" if d_price > 0 else "单价下调")
    if d_amount and not parts:
        parts.append("合价单独变动")
    if note_changed:
        parts.append("备注变更")
    return "＋".join(parts)


def to_markdown(d):
    """给 CLI / 报告用的 Markdown 摘要。"""
    s = d["summary"]
    lines = [
        "# 两版报价对比",
        "",
        "| 项 | %s | %s |" % (d["v1"]["label"], d["v2"]["label"]),
        "|---|---:|---:|",
        "| 行项数 | %d | %d |" % (d["v1"]["rows"], d["v2"]["rows"]),
        "| 明细合计 | %s | %s |" % (_money(s["total1"]), _money(s["total2"])),
        "",
        "**账面差额 %s（%s）**。增项 %s / 减项 %s / 同项调整 %s。"
        % (_money(s["delta"]), _rate(s["net_rate"]),
           _money(s["added_amount"]), _money(s["removed_amount"]),
           _money(s["changed_delta"])),
        "",
        "已核对差额 %s 元 + 待复核账面差额 %s 元 + 对账余差 %s 元 = 账面差额 %s 元。"
        % (_money(s["explained_delta"]), _money(s.get("pending_delta")), _money(s["unexplained"]),
           _money(s["delta"])),
        "",
    ]
    if d["added"]:
        lines += ["## 增项（%s 没有、%s 有）" % (d["v1"]["label"], d["v2"]["label"]), "", "| 行 | 项目 | 单位 | 数量 | 单价 | 金额 |", "|---:|---|---|---:|---:|---:|"]
        for x in d["added"]:
            lines.append("| %s | %s | %s | %g | %s | %s |"
                         % (x["no"], x["name"], x["unit"], x["qty"], _money(x["price"]), _money(x["amount"])))
        lines.append("")
    if d["removed"]:
        lines += ["## 减项（%s 有、%s 没有）" % (d["v1"]["label"], d["v2"]["label"]), "", "| 行 | 项目 | 单位 | 数量 | 单价 | 金额 |", "|---:|---|---|---:|---:|---:|"]
        for x in d["removed"]:
            lines.append("| %s | %s | %s | %g | %s | %s |"
                         % (x["no"], x["name"], x["unit"], x["qty"], _money(x["price"]), _money(x["amount"])))
        lines.append("")
    if d["changed"]:
        lines += ["## 同项变化", "", "| 原序号 → 新序号 | 项目 | 数量 | 单价 | 金额 | 差额 | 原因 |",
                  "|---|---|---|---|---:|---:|---|"]
        for x in d["changed"]:
            reason = x["reason"]
            if _content(x.get("note1")) != _content(x.get("note2")):
                notes = [str(x.get(key) or "—").replace("|", "\\|").replace("\n", " ")
                         for key in ("note1", "note2")]
                reason += "（%s → %s）" % tuple(notes)
            lines.append("| %s | %s | %g → %g | %s → %s | %s → %s | %s | %s |"
                         % (_sequence(x), x["name"], x["qty1"], x["qty2"], _money(x["price1"]), _money(x["price2"]),
                            _money(x["amount1"]), _money(x["amount2"]),
                            ("%+.2f" % x["delta_amount"]), reason))
        lines.append("")
    if d["unit_mismatch"]:
        lines += ["## 计价单位待复核", "", "| 原序号 → 新序号 | 项目 | 单位 | 金额 |", "|---|---|---|---:|"]
        for x in d["unit_mismatch"]:
            lines.append("| %s | %s | %s → %s | %s → %s |" % (
                _sequence(x), x["name"], x["unit1"] or "未填", x["unit2"] or "未填",
                _money(x["amount1"]), _money(x["amount2"])))
        lines.append("")
    if d.get("pending"):
        lines += ["## 配对或施工范围待复核", "", "| 原版明细 | 新版明细 | 账面差额 | 核对事项 |",
                  "|---|---|---:|---|"]
        for x in d["pending"]:
            lines.append("| %s | %s | %s | %s |" %
                         (_describe(x["before"]), _describe(x["after"]), _money(x["delta_amount"]), x["reason"]))
        lines.append("")
    lines += ["---", "", "口径：%s；%s。" % (d["method"]["scope"], d["method"]["unit_rule"])]
    return "\n".join(lines) + "\n"


def _money(x):
    return "{:,.2f}".format(float(x or 0))


def _rate(value):
    return "—" if value is None else f"{value:+.2%}"


def _sequence(item):
    return f'{item.get("no1") or "—"} → {item.get("no2") or "—"}'


def _describe(rows):
    return " / ".join(f'{row["no"] or "—"} {row["name"]} {row["spec"]}（{_money(row["amount"])} 元）'
                    for row in rows) or "—"


def to_html(d, banner="", top_html=""):
    """一页可打印的对比报告（与审计报告同一视觉体系：IKB × 纸白 × 墨黑）。"""
    s = d["summary"]
    c = s["counts"]

    def money(x):
        return "{:,.2f}".format(float(x or 0))

    def diff_cls(x):
        return "up" if x > 0 else ("down" if x < 0 else "")

    def rows_added():
        if not d["added"]:
            return '<tr><td colspan="6" class="empty">无增项</td></tr>'
        out = []
        for x in d["added"]:
            out.append("<tr><td class='num'>%s</td><td>%s</td><td>%s</td><td class='num'>%g</td>"
                       "<td class='num'>%s</td><td class='num'>%s</td></tr>"
                       % (_esc(x["no"]), _esc(x["name"]), _esc(x["unit"]), x["qty"],
                          money(x["price"]), money(x["amount"])))
        return "".join(out)

    def rows_removed():
        if not d["removed"]:
            return '<tr><td colspan="6" class="empty">无减项</td></tr>'
        out = []
        for x in d["removed"]:
            out.append("<tr><td class='num'>%s</td><td>%s</td><td>%s</td><td class='num'>%g</td>"
                       "<td class='num'>%s</td><td class='num'>%s</td></tr>"
                       % (_esc(x["no"]), _esc(x["name"]), _esc(x["unit"]), x["qty"],
                          money(x["price"]), money(x["amount"])))
        return "".join(out)

    def rows_changed():
        if not d["changed"]:
            return '<tr><td colspan="7" class="empty">无同项变化</td></tr>'
        out = []
        for x in d["changed"]:
            reason = _esc(x["reason"])
            if _content(x.get("note1")) != _content(x.get("note2")):
                reason += "<br>%s → %s" % (_esc(x.get("note1") or "—"), _esc(x.get("note2") or "—"))
            out.append("<tr><td>%s</td><td>%s</td><td class='num'>%g → %g</td><td class='num'>%s → %s</td>"
                       "<td class='num'>%s → %s</td><td class='num %s'>%+.2f</td><td>%s</td></tr>"
                       % (_esc(_sequence(x)), _esc(x["name"]), x["qty1"], x["qty2"], money(x["price1"]), money(x["price2"]),
                          money(x["amount1"]), money(x["amount2"]), diff_cls(x["delta_amount"]),
                          x["delta_amount"], reason))
        return "".join(out)

    def rows_unit():
        if not d["unit_mismatch"]:
            return ""
        out = ["<h2>计价单位待复核</h2>",
               "<table><thead><tr><th>原序号 → 新序号</th><th>项目</th><th>单位</th><th class='num'>金额</th></tr></thead><tbody>"]
        for x in d["unit_mismatch"]:
            out.append("<tr><td>%s</td><td>%s</td><td>%s → %s</td><td class='num'>%s → %s</td></tr>"
                       % (_esc(_sequence(x)), _esc(x["name"]), _esc(x["unit1"] or "未填"), _esc(x["unit2"] or "未填"),
                          money(x["amount1"]), money(x["amount2"])))
        out.append("</tbody></table>")
        return "".join(out)

    review_count = len(d["unit_mismatch"]) + len(d.get("pending", []))
    pending_rows = "".join("<tr><td>%s</td><td>%s</td><td class='num'>%s</td><td>%s</td></tr>" %
                           (_esc(_describe(x["before"])), _esc(_describe(x["after"])),
                            money(x["delta_amount"]), _esc(x["reason"])) for x in d.get("pending", []))
    pending_table = ("<h2>配对或施工范围待复核</h2><table><thead><tr><th>原版明细</th>"
                     "<th>新版明细</th><th>账面差额</th><th>核对事项</th></tr></thead>"
                     f"<tbody>{pending_rows}</tbody></table>") if pending_rows else ""
    banner_html = ('<div class="banner">%s</div>' % _esc(banner)) if banner else ""

    return """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>装明白 · 两版报价对比</title>
<style>
:root{--ink:#0A0A0A;--paper:#FAFAF8;--ikb:#002FA7;--grey:#6B7280;--hair:#E4E2DC;--faint:#8A877F;
--up:#B33A2B;--down:#2F7A4F}
*{box-sizing:border-box}
body{font-family:-apple-system,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
background:var(--paper);color:var(--ink);margin:0;line-height:1.7;font-size:14px}
.masthead{background:var(--ikb);color:#fff;padding:10px 48px;display:flex;justify-content:space-between;
font-size:12px;letter-spacing:.12em}
.wrap{max-width:980px;margin:0 auto;padding:0 48px 64px}
h1{font-size:31px;margin:34px 0 6px;letter-spacing:-.01em;font-weight:600}
h2{font-size:15px;margin:34px 0 10px;padding-bottom:6px;border-bottom:1px solid var(--hair);font-weight:600}
.sub{color:var(--faint);font-size:13px}
.banner{margin:18px 0 0;padding:11px 14px;border-left:3px solid var(--ikb);background:#F1F3F9;
color:#33405C;font-size:13px}
.stats{display:flex;gap:26px;margin:24px 0 4px;flex-wrap:wrap}
.stat{min-width:120px}
.stat .k{font-size:11px;color:var(--faint);letter-spacing:.06em}
.stat .v{font-size:30px;font-variant-numeric:tabular-nums;letter-spacing:-.02em}
.stat .v.up{color:var(--up)} .stat .v.down{color:var(--down)}
.recon{margin-top:18px;padding:12px 14px;background:#fff;border:1px solid var(--hair);font-size:13px}
.recon b{font-variant-numeric:tabular-nums}
.tag{display:inline-block;padding:1px 8px;border:1px solid var(--hair);border-radius:10px;
font-size:11px;color:var(--grey);margin-left:8px}
table{width:100%%;border-collapse:collapse;margin:8px 0 4px;font-size:13px}
th{text-align:left;font-weight:500;color:var(--grey);font-size:11.5px;letter-spacing:.04em;
padding:6px 8px;border-bottom:1px solid var(--hair)}
td{padding:7px 8px;border-bottom:1px solid #F0EEE9;vertical-align:top}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
td.up{color:var(--up)} td.down{color:var(--down)}
td.empty{color:var(--faint);text-align:center;padding:14px}
.foot{margin-top:36px;padding-top:14px;border-top:1px solid var(--hair);color:var(--faint);font-size:12px}
.foot code{font-family:ui-monospace,Menlo,monospace;background:#F2F1EC;padding:1px 5px}
@media print{.masthead{-webkit-print-color-adjust:exact;print-color-adjust:exact}
.wrap{max-width:none;padding:0 24px}body{font-size:12px}}
</style></head><body>
<div class="masthead"><span>装明白 · 可计算审计</span><span>两版对比</span></div>
<div class="wrap">
<h1>从「%(l1)s」到「%(l2)s」，多在哪</h1>
<div class="sub">%(f1)s（%(r1)d 行） → %(f2)s（%(r2)d 行）｜明细合计 %(t1)s → %(t2)s</div>
%(banner)s
%(top)s
<div class="stats">
  <div class="stat"><div class="k">账面差额</div><div class="v %(dcls)s">%(delta)s</div></div>
  <div class="stat"><div class="k">净变化率</div><div class="v %(dcls)s">%(net)s</div></div>
  <div class="stat"><div class="k">增项</div><div class="v">%(add)s</div></div>
  <div class="stat"><div class="k">减项</div><div class="v">%(rem)s</div></div>
  <div class="stat"><div class="k">同项调整</div><div class="v">%(chg)s</div></div>
</div>
<div class="recon">
已核对差额 <b>%(expl)s</b> + 待复核账面差额 <b>%(pending)s</b> + 对账余差 <b>%(residual)s</b> = 账面差额 <b>%(delta)s</b> 元。
<span class="tag">增 %(cn_add)d · 减 %(cn_rem)d · 改 %(cn_chg)d · 未变 %(cn_same)d</span>
%(review)s
</div>

<h2>增项（原版没有、新版有）</h2>
<table><thead><tr><th>行</th><th>项目</th><th>单位</th><th class="num">数量</th>
<th class="num">单价</th><th class="num">金额</th></tr></thead><tbody>%(rows_add)s</tbody></table>

<h2>减项（原版有、新版没有）</h2>
<table><thead><tr><th>行</th><th>项目</th><th>单位</th><th class="num">数量</th>
<th class="num">单价</th><th class="num">金额</th></tr></thead><tbody>%(rows_rem)s</tbody></table>

<h2>同项变化</h2>
<table><thead><tr><th>原序号 → 新序号</th><th>项目</th><th class="num">数量</th><th class="num">单价</th>
<th class="num">金额</th><th class="num">差额</th><th>原因</th></tr></thead><tbody>%(rows_chg)s</tbody></table>
%(rows_unit)s
%(pending_table)s

<div class="foot">
口径：%(scope)s。%(unit_rule)s。配对方式：%(match_by)s。<br>
差额是<b>账面差额</b>，不是应赔金额；本页不判断哪一版更合理，也不做跨公司比价。
生成命令：<code>python3 scripts/diff_quotes.py a.csv b.csv</code>
</div>
</div></body></html>""" % {
        "l1": _esc(d["v1"]["label"]), "l2": _esc(d["v2"]["label"]),
        "f1": _esc(d["v1"]["file"]), "f2": _esc(d["v2"]["file"]),
        "r1": d["v1"]["rows"], "r2": d["v2"]["rows"],
        "t1": money(s["total1"]), "t2": money(s["total2"]),
        "banner": banner_html, "top": top_html,
        "dcls": diff_cls(s["delta"]),
        "delta": ("%+.2f" % s["delta"]), "net": _rate(s["net_rate"]),
        "add": money(s["added_amount"]), "rem": money(s["removed_amount"]),
        "chg": money(s["changed_delta"]),
        "expl": money(s["explained_delta"]),
        "pending": money(s.get("pending_delta")), "residual": money(s["unexplained"]),
        "review": (f'<p>仍有 {review_count} 组明细需要人工确认。</p>' if review_count else "") +
                  ('<p>请核对明细合计与逐行金额的取整方式。</p>' if s["unexplained"] else ""),
        "cn_add": c["added"], "cn_rem": c["removed"], "cn_chg": c["changed"], "cn_same": c["unchanged"],
        "rows_add": rows_added(), "rows_rem": rows_removed(), "rows_chg": rows_changed(),
        "rows_unit": rows_unit(), "pending_table": pending_table,
        "scope": _esc(d["method"]["scope"]), "unit_rule": _esc(d["method"]["unit_rule"]),
        "match_by": _esc(d["method"]["match_by"]),
    }


def _esc(s):
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
