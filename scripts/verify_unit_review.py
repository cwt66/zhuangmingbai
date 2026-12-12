"""用合成报价验证从计量提示到两版核对的全过程，可导出离线演示材料。"""
import argparse
import csv
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import bid_clearance as clearance
import followup
import inquiry
import pipeline


def require(ok, message):
    if not ok:
        raise ValueError(message)


def verify(folder):
    folder.mkdir(parents=True, exist_ok=True)
    with (ROOT / "data/samples/company_a.csv").open(encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    target, = [row for row in rows if row["项目名称"] == "地面找平"]
    require(target["序号"] == "13" and target["数量"] == "58", "演示底单已变更，请重新核对")
    assets = clearance._load_engine_assets()

    def run(label, unit, price, total):
        path = folder / (label + ".csv")
        target.update(单位=unit, 单价=price, 合价=total)
        with path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        quote = clearance.load_structured_quote(path, label, assets[0])
        report = pipeline.audit([quote], *assets)[label]
        return quote, report

    q, r = run("00_模拟原单", "m", 36, 2088)
    inq = inquiry.build(q, r)
    units = [item for sec in inq["sections"] for item in sec["items"] if item["kind"] == "unit_review"]
    require([(x["line"], x["expected_unit"]) for x in units] == [("13", "㎡")], "未准确定位第 13 行")
    require("单位" in inquiry.to_html(inq), "问询单缺少单位说明")
    (folder / "00_原单问询.html").write_text(inquiry.to_html(inq), encoding="utf-8")
    cases = [
        ("01_只改价格", "m", 35, 2030, "open"),
        ("02_单位改正但合价有误", "㎡", 35, 2088, "unknown"),
        ("03_单位与金额均已核实", "m²", 35, 2030, "resolved"),
    ]
    for label, unit, price, total, expected in cases:
        updated, report = run(label, unit, price, total)
        result = followup.check(inq, updated, report, before_res=r)
        item, = [x for x in result["items"] if x["kind"] == "unit_review"]
        require(item["status"] == expected, f"{label} 判定与预期不符")
        require("13" in item["evidence"], "复核结果未提供行号")
        print(label, followup.STATUS_CN[expected], item["evidence"])
        (folder / (label + ".html")).write_text(followup.to_html(result), encoding="utf-8")

    # 同一异常报价不得抬高另一家的补项金额。
    other = dict(q, label="未列找平", rows=[x for x in q["rows"] if x["no"] != "13"])
    other["total"] = round(sum(x["amount"] for x in other["rows"]), 2)
    other["recon"] = pipeline.reconcile(other["rows"], other["summary_rows"])
    audit = pipeline.audit([q, other], *assets)
    missing, = [m for m in audit["未列找平"]["missing"] if m["cid"] == "level_floor"]
    require(missing["ref_amount"] is None and missing["ref_basis"] == "hold", "冲突报价被用作补项参照")
    clean = pipeline.audit([q, other, updated], *assets)
    priced, = [m for m in clean["未列找平"]["missing"] if m["cid"] == "level_floor"]
    require(priced["ref_source"] == [{"quote": updated["label"], "amount": 2030}], "正常参照被污染")
    print("同批补项估算通过，仅使用已确认的报价")
    # 清标也接受未经过 CSV 解析的行。折让明细需与引擎采用同一个带符号总价。
    raw = [{"name": "甲", "items": [
        {"row": 13, "item": "地面找平", "unit": "m", "qty": 58, "unit_price": 36},
        {"row": 14, "item": "明细折让", "unit": "项", "qty": 1, "unit_price": -100},
    ]}]
    stats = clearance.analyze_clearance(raw)["quotes"]["甲"]
    require(stats["nominal_total"] == 1988 and stats["unit_dim_mismatch_count"] == 1,
            "清标简写行的签约金额或单位判断异常")
    require("cid" not in raw[0]["items"][0], "清标修改了调用方传入的数据")
    require(stats["true_cost_est"] == round(1988 + stats["missing_est"] - stats["duplicate_deduct"], 2),
            "清标总价与调整项目不一致")
    return inq["meta"]["quote_reference"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", type=Path, help="另存 CSV 原单、回单与 HTML 核对结果")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        reference = verify(args.export or Path(tmp))
    print("原版核对编号", reference)
