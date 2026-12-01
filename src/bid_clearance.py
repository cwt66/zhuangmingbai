# -*- coding: utf-8 -*-
"""装明白 · 多单工程清标与异常报价分析引擎（纯标准库，零第三方依赖）。

定位
----
内核 13 条规则（data/rules_v0.json）负责单份报价单的确定性审计并锁定冻结指纹；
本模块在内核输出之上做「跨多单清标（Bid Clearance）」与「报价可核对质量分」分析，
完全解耦、零修改内核指纹，覆盖工程清标 6 项高频核验：

  C1 不平衡报价预警（Unbalanced Bid）：同一标准工序跨 >=2 家报价时，单价偏离中位数 >= 40%
  C2 零/负单价红线（Zero / Negative Price）：单价 <= 0 或合价 < 0 且非明确赠送项
  C3 恶意拆项聚集度（Split-Item Density）：同一标准工序被拆成 >= 3 行分别计费
  C4 开口条款敞口占比（Open-Clause Exposure）：含「按实结算/暂定/另计」等表述的行项金额占比
  C5 真实成本排序（True-Cost Ranking）：名义总价 vs 补漏 + 剔重后的真实成本与低价反超识别
  C6 可核对质量分（Auditability Quality Score, 0-100）：对齐率/单位规范/开口率/算术零误差
  C7 单单量纲错写红线（Unit Dimension Mismatch）：单份单据内将面积工序（㎡）错写成长度（m/米）或反向错写（补齐红队 A3 盲区）

边界声明：质量分度量「报价单有多透明、多可核对」，**不判断市场价贵不贵**。

用法：
    python3 src/bid_clearance.py --self-test --json
"""
import argparse
import hashlib
import json
import os
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import pipeline  # noqa: E402

OPEN_CLAUSE_KEYWORDS = (
    "按实结算", "按实际", "按现场", "暂定", "据实",
    "以实际为准", "多退少补", "另计", "实测", "另算",
)
GIFT_KEYWORDS = ("赠送", "免费", "含在总价", "优惠减免", "免收")
AREA_UNITS = {"㎡", "m2", "m²", "平米", "平方米", "平方"}
LENGTH_UNITS = {"m", "米", "延米", "延长米"}
UNBALANCED_RATIO = 0.40  # 偏离跨单中位数 >= 40% 触发不平衡报价预警


def _concept_default_unit(onto, cid):
    if not cid:
        return ""
    for attr in ("items", "concepts", "by_id"):
        table = getattr(onto, attr, None)
        if isinstance(table, dict) and cid in table:
            entry = table[cid]
            if isinstance(entry, dict):
                return str(entry.get("u") or entry.get("unit") or "").strip()
    return ""


def _unit_dim(u):
    u_low = str(u or "").strip().lower()
    if u_low in AREA_UNITS or u in AREA_UNITS:
        return "area"
    if u_low in LENGTH_UNITS or u in LENGTH_UNITS:
        return "length"
    return ""


def _norm_unit(u):
    """归一计价单位，确保 C1 不平衡报价只在同单位之间比单价（避免 套 vs 米 误报）。"""
    s = str(u or "").strip()
    sl = s.lower()
    if sl in AREA_UNITS or s in AREA_UNITS:
        return "㎡"
    if sl in LENGTH_UNITS or s in LENGTH_UNITS:
        return "m"
    if s in ("套", "樘"):
        return "套"
    if s in ("个", "只", "组", "位", "点"):
        return "个"
    return s or "未知"


def _safe_float(val, default=0.0):
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _load_engine_assets():
    onto = pipeline.Ontology(os.path.join(pipeline.DATA, "ontology_v0.json"))
    with open(os.path.join(pipeline.DATA, "templates_v0.json"), encoding="utf-8") as f:
        templates = json.load(f)
    with open(os.path.join(pipeline.DATA, "rules_v0.json"), encoding="utf-8") as f:
        rules = json.load(f)
    cover_path = os.path.join(pipeline.DATA, "coverage_v0.json")
    coverage = None
    if os.path.exists(cover_path):
        with open(cover_path, encoding="utf-8") as f:
            coverage = json.load(f)
    return onto, templates, rules, coverage


def analyze_clearance(quotes, audit_result=None, onto=None):
    """对 2~N 份已解析的 Quote 对象执行清标分析。

    参数
    ----
    quotes : list[dict]
        每份单据包含 {"name": str, "items": list[dict]}，与 pipeline.load_quote 格式一致。
    audit_result : dict | None
        若已跑过 pipeline.audit_quotes，可直接传入复用；否则内部按默认配置运行。
    onto : pipeline.Ontology | None
        可选工序本体实例。
    """
    if not quotes:
        raise ValueError("清标分析至少需要 1 份报价单")

    if onto is None or audit_result is None:
        loaded_onto, templates, rules, coverage = _load_engine_assets()
        if onto is None:
            onto = loaded_onto
        if audit_result is None:
            indexed = [
                q if "index" in q else pipeline.build_line_index(
                    {"label": q.get("label") or q.get("name") or "quote", "rows": q.get("rows") or q.get("items") or []},
                    onto,
                )
                for q in quotes
            ]
            audit_result = pipeline.audit(indexed, onto, templates, rules, coverage)

    # 1. 收集每份报价单的归一化行项与概念单价分布
    concept_unit_prices = defaultdict(list)  # cid -> [(quote_name, row_no, item_name, unit_price, unit)]
    per_quote_stats = {}

    for q in quotes:
        qname = q.get("label") or q.get("name") or "quote"
        items = q.get("rows") or q.get("items") or []
        total_amount = 0.0
        open_clause_amount = 0.0
        open_clause_rows = []
        zero_price_rows = []
        unit_dim_alerts = []
        arith_error_rows = []
        concept_rows = defaultdict(list)
        aligned_count = 0
        unit_ok_count = 0

        for idx, it in enumerate(items, start=1):
            row_no = it.get("row") or it.get("no") or idx
            name = str(it.get("name") or it.get("item") or "").strip()
            spec = str(it.get("spec") or it.get("remark") or it.get("note") or "").strip()
            unit = str(it.get("unit") or "").strip()
            qty = _safe_float(it.get("qty"), 0.0)
            unit_price = _safe_float(it.get("unit_price") if it.get("unit_price") is not None else it.get("price"), 0.0)
            amount = _safe_float(it.get("amount"), round(qty * unit_price, 2))
            total_amount += max(amount, 0.0)

            full_text = f"{name} {spec}"

            # 本体对齐
            match = onto.align(name)
            cid = match[0] if isinstance(match, tuple) else (match.get("cid") if isinstance(match, dict) else match)
            if cid:
                aligned_count += 1
                concept_rows[cid].append((row_no, name, unit_price, amount, unit))
                # C7 单单量纲错写红线（㎡ ↔ m 跨量纲，补齐红队 A3 盲区）
                expected_u = _concept_default_unit(onto, cid)
                exp_dim, got_dim = _unit_dim(expected_u), _unit_dim(unit)
                if exp_dim and got_dim and exp_dim != got_dim:
                    unit_dim_alerts.append({
                        "rule_id": "C7_unit_dimension_mismatch",
                        "quote": qname,
                        "row": row_no,
                        "cid": cid,
                        "item": name,
                        "expected_unit": expected_u,
                        "actual_unit": unit,
                        "basis": f"标准工序 {cid} 默认量纲为 {expected_u}（{exp_dim}），该行误写为 {unit}（{got_dim}），存在数量级偏差风险",
                    })
                if unit_price > 0:
                    nu = _norm_unit(unit)
                    concept_unit_prices[(cid, nu)].append({
                        "quote": qname,
                        "row": row_no,
                        "name": name,
                        "unit_price": round(unit_price, 2),
                        "unit": unit,
                        "norm_unit": nu,
                    })

            # 单位规范性（非空且不把面积/长度类粗暴写成“项”）
            if unit and unit not in ("项", "套", "批"):
                unit_ok_count += 1
            elif unit and cid is None:
                unit_ok_count += 1

            # C2 零/负单价红线
            is_gift = any(k in full_text for k in GIFT_KEYWORDS)
            if (unit_price <= 0 or amount < 0) and not is_gift and name:
                zero_price_rows.append({
                    "rule_id": "C2_zero_or_negative_price",
                    "quote": qname,
                    "row": row_no,
                    "item": name,
                    "unit_price": round(unit_price, 2),
                    "amount": round(amount, 2),
                    "basis": "单价 <= 0 或合价 < 0 且未标注赠送/减免，存在后期补价或漏算风险",
                })

            # C4 开口条款检测
            hit_kw = [k for k in OPEN_CLAUSE_KEYWORDS if k in full_text]
            if hit_kw:
                open_clause_amount += max(amount, 0.0)
                open_clause_rows.append({
                    "row": row_no,
                    "item": name,
                    "keywords": hit_kw,
                    "amount": round(amount, 2),
                })

            # 算术一致性检查（用于质量分）
            if qty > 0 and unit_price > 0 and amount > 0:
                if abs(qty * unit_price - amount) > max(1.0, amount * 0.01):
                    arith_error_rows.append(row_no)

        # C3 恶意拆项聚集度（同一概念拆成 >= 3 行）
        split_clusters = []
        for cid, rows in concept_rows.items():
            if len(rows) >= 3:
                split_clusters.append({
                    "rule_id": "C3_split_item_density",
                    "quote": qname,
                    "cid": cid,
                    "line_count": len(rows),
                    "rows": [r[0] for r in rows],
                    "total_amount": round(sum(r[3] for r in rows), 2),
                    "basis": f"同一标准工序 {cid} 被拆分为 {len(rows)} 行分别计费，建议核对是否存在拆项加价",
                })

        n_items = max(len(items), 1)
        align_rate = aligned_count / n_items
        unit_rate = unit_ok_count / n_items
        open_ratio = (open_clause_amount / total_amount) if total_amount > 0 else 0.0
        open_line_ratio = len(open_clause_rows) / n_items
        arith_ok_rate = 1.0 - (len(arith_error_rows) / n_items)

        # C6 可核对质量分（0-100，确定性加权，不含任何价格主观判断）
        quality_score = round(
            100.0 * (
                0.35 * align_rate
                + 0.25 * unit_rate
                + 0.25 * max(0.0, 1.0 - max(open_ratio, open_line_ratio))
                + 0.15 * arith_ok_rate
            ),
            1,
        )

        # 结合内核审计结果提取漏项补价与重复剔除
        ar = audit_result.get(qname, {}) if isinstance(audit_result, dict) else {}
        nominal_total = _safe_float(ar.get("total"), round(total_amount, 2))
        missing_est = _safe_float(ar.get("missing_cost"), 0.0)
        dup_est = _safe_float(
            ar.get("duplicate_cut") if ar.get("duplicate_cut") is not None else ar.get("dup_cost"),
            0.0,
        )
        true_cost = _safe_float(ar.get("effective"), round(nominal_total + missing_est - dup_est, 2))

        exposure_level = "high" if open_ratio >= 0.20 else ("medium" if open_ratio >= 0.10 else "low")

        per_quote_stats[qname] = {
            "quote": qname,
            "item_count": len(items),
            "nominal_total": round(nominal_total, 2),
            "missing_est": round(missing_est, 2),
            "duplicate_deduct": round(dup_est, 2),
            "true_cost_est": true_cost,
            "align_rate": round(align_rate, 4),
            "open_clause_count": len(open_clause_rows),
            "open_clause_amount": round(open_clause_amount, 2),
            "open_clause_ratio": round(open_ratio, 4),
            "open_exposure_level": exposure_level,
            "zero_price_count": len(zero_price_rows),
            "split_cluster_count": len(split_clusters),
            "unit_dim_mismatch_count": len(unit_dim_alerts),
            "quality_score": quality_score,
            "zero_price_alerts": zero_price_rows,
            "split_clusters": split_clusters,
            "unit_dim_alerts": unit_dim_alerts,
            "open_clause_rows": open_clause_rows,
        }

    # 2. C1 跨单不平衡报价预警（同一概念 + 同一归一单位在 >= 2 家出现，按中位数计算偏离度）
    unbalanced_alerts = []
    for (cid, norm_u), entries in sorted(concept_unit_prices.items()):
        unique_quotes = {e["quote"] for e in entries}
        if len(unique_quotes) < 2:
            continue
        prices = [e["unit_price"] for e in entries]
        med = statistics.median(prices)
        if med <= 0:
            continue
        for e in entries:
            dev = (e["unit_price"] - med) / med
            if abs(dev) >= UNBALANCED_RATIO:
                direction = "畸高(高价抢跑)" if dev > 0 else "畸低(低价引流风险)"
                unbalanced_alerts.append({
                    "rule_id": "C1_unbalanced_bid",
                    "cid": cid,
                    "quote": e["quote"],
                    "row": e["row"],
                    "item": e["name"],
                    "unit": e["unit"],
                    "norm_unit": norm_u,
                    "unit_price": e["unit_price"],
                    "median_price": round(med, 2),
                    "deviation_pct": round(dev * 100.0, 1),
                    "direction": direction,
                    "basis": f"同工序同单位({norm_u})跨单中位单价 {med:.2f}，该项偏离 {dev*100:+.1f}%（阈值 ±{int(UNBALANCED_RATIO*100)}%）",
                })

    # 3. C5 真实成本排序 & 低价反超识别
    ranking_by_nominal = sorted(per_quote_stats.values(), key=lambda x: x["nominal_total"])
    ranking_by_true = sorted(per_quote_stats.values(), key=lambda x: x["true_cost_est"])
    low_price_reversal = False
    if len(ranking_by_nominal) >= 2:
        low_price_reversal = ranking_by_nominal[0]["quote"] != ranking_by_true[0]["quote"]

    payload = {
        "schema": "zmb.bid_clearance.v1",
        "quote_count": len(quotes),
        "boundary": "质量分度量报价透明与可核对程度；不平衡报价仅基于本次输入多单的跨单中位数，不代表全市场定额价。",
        "ranking_by_true_cost": [
            {
                "rank": i + 1,
                "quote": q["quote"],
                "nominal_total": q["nominal_total"],
                "true_cost_est": q["true_cost_est"],
                "quality_score": q["quality_score"],
                "open_exposure_level": q["open_exposure_level"],
            }
            for i, q in enumerate(ranking_by_true)
        ],
        "low_price_reversal": low_price_reversal,
        "unbalanced_count": len(unbalanced_alerts),
        "unbalanced_alerts": unbalanced_alerts,
        "quotes": per_quote_stats,
    }
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    payload["clearance_fingerprint"] = digest
    return payload


def clearance_from_paths(paths, template_key="old_house", scope="full"):
    """从 CSV/XLSX 路径列表加载并运行清标分析。"""
    onto, templates, rules, coverage = _load_engine_assets()
    quotes = []
    for p in paths:
        label = Path(p).stem
        q = pipeline.build_line_index(pipeline.load_quote(str(p), label), onto)
        quotes.append(q)
    audit_res = pipeline.audit(quotes, onto, templates, rules, coverage, template_key=template_key, scope=scope)
    return analyze_clearance(quotes, audit_result=audit_res, onto=onto)


def self_test():
    """双向断言自测：注入异常必拦 + 干净对照必零误报 + 指纹确定性。"""
    checks = []
    onto = pipeline.Ontology(os.path.join(pipeline.DATA, "ontology_v0.json"))

    # 1. 正向注入：不平衡报价 + 零单价 + 恶意拆项(3行) + 开口条款(>20%)
    q_a = {
        "name": "A规范公司",
        "items": [
            {"row": 1, "name": "墙面乳胶漆", "unit": "㎡", "qty": 100, "unit_price": 45, "amount": 4500},
            {"row": 2, "name": "客餐厅地砖铺贴", "unit": "㎡", "qty": 50, "unit_price": 80, "amount": 4000},
            {"row": 3, "name": "卫生间防水", "unit": "㎡", "qty": 20, "unit_price": 65, "amount": 1300},
        ],
    }
    q_b = {
        "name": "B异常公司",
        "items": [
            {"row": 1, "name": "墙面乳胶漆", "unit": "㎡", "qty": 100, "unit_price": 120, "amount": 12000},
            {"row": 2, "name": "客餐厅地砖铺贴", "unit": "㎡", "qty": 50, "unit_price": 0, "amount": 0},
            {"row": 3, "name": "卫生间防水施工", "unit": "㎡", "qty": 10, "unit_price": 60, "amount": 600},
            {"row": 4, "name": "卫生间防水涂刷", "unit": "㎡", "qty": 5, "unit_price": 60, "amount": 300},
            {"row": 5, "name": "卫生间防水材料", "unit": "㎡", "qty": 5, "unit_price": 60, "amount": 300},
            {"row": 6, "name": "水电改造", "unit": "项", "qty": 1, "unit_price": 5000, "amount": 5000, "remark": "按实结算"},
            {"row": 7, "name": "客餐厅地砖铺贴", "unit": "m", "qty": 50, "unit_price": 80, "amount": 4000},
        ],
    }
    res = analyze_clearance([q_a, q_b], audit_result={}, onto=onto)
    checks.append(("C1_unbalanced_detected", res["unbalanced_count"] >= 1))
    checks.append(("C2_zero_price_detected", res["quotes"]["B异常公司"]["zero_price_count"] == 1))
    checks.append(("C3_split_cluster_detected", res["quotes"]["B异常公司"]["split_cluster_count"] >= 1))
    checks.append(("C4_open_clause_high", res["quotes"]["B异常公司"]["open_exposure_level"] == "high"))
    checks.append(("C6_quality_ordering", res["quotes"]["A规范公司"]["quality_score"] > res["quotes"]["B异常公司"]["quality_score"]))
    checks.append(("C7_unit_dim_mismatch_detected", res["quotes"]["B异常公司"]["unit_dim_mismatch_count"] >= 1))

    # 2. 负向对照：两份完全一致的规范报价必须零告警
    q_c1 = {"name": "C1", "items": list(q_a["items"])}
    q_c2 = {"name": "C2", "items": list(q_a["items"])}
    clean = analyze_clearance([q_c1, q_c2], audit_result={}, onto=onto)
    checks.append(("clean_zero_unbalanced", clean["unbalanced_count"] == 0))
    checks.append(("clean_zero_price_alerts", clean["quotes"]["C1"]["zero_price_count"] == 0))
    checks.append(("clean_zero_split_clusters", clean["quotes"]["C1"]["split_cluster_count"] == 0))
    checks.append(("clean_zero_unit_dim_alerts", clean["quotes"]["C1"]["unit_dim_mismatch_count"] == 0))

    # 3. 负向对照：跨单位（套 vs 米）不得误报为不平衡报价
    q_u1 = {"name": "U1", "items": [{"row": 1, "name": "门套", "unit": "套", "qty": 3, "unit_price": 1800, "amount": 5400}]}
    q_u2 = {"name": "U2", "items": [{"row": 1, "name": "门套", "unit": "m", "qty": 15, "unit_price": 130, "amount": 1950}]}
    cross_unit = analyze_clearance([q_u1, q_u2], audit_result={}, onto=onto)
    checks.append(("cross_unit_no_false_unbalanced", cross_unit["unbalanced_count"] == 0))

    # 4. 确定性指纹：同输入跑两次必须逐字节一致
    res2 = analyze_clearance([q_a, q_b], audit_result={}, onto=onto)
    checks.append(("deterministic_fingerprint", res["clearance_fingerprint"] == res2["clearance_fingerprint"]))

    passed = sum(1 for _, ok in checks if ok)
    return {
        "self_test": "PASS" if passed == len(checks) else "FAIL",
        "passed": passed,
        "checks": len(checks),
        "details": [{"name": k, "ok": ok} for k, ok in checks],
        "sample_fingerprint": res["clearance_fingerprint"],
    }


def main():
    ap = argparse.ArgumentParser(description="装明白多单工程清标分析")
    ap.add_argument("paths", nargs="*", help="待清标对比的 2~4 份报价单路径")
    ap.add_argument("--self-test", action="store_true", help="运行双向断言自测")
    ap.add_argument("--json", action="store_true", help="JSON 输出")
    args = ap.parse_args()

    if args.self_test:
        out = self_test()
        print(json.dumps(out, ensure_ascii=False, indent=2))
        sys.exit(0 if out["self_test"] == "PASS" else 1)

    if not args.paths:
        ap.error("请提供报价单路径，或使用 --self-test")

    out = clearance_from_paths(args.paths)
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
