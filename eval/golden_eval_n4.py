# -*- coding: utf-8 -*-
"""扩展黄金标注评测（n=4 份真实家装单据，134 个标准工序项）。

定位
----
- `eval/golden_eval.py` 锁定历史 n=2 基线（feitai + guijiao124），供主张台账与门禁复算；
- 扩展纳入 sh_zhuoguan 与 huaxibeian 的单人初标，汇总 2 份双人标注及 2 份单人初标的结果，
  输出精确率、召回率与 Wilson 95% CI。标注状态与分歧见 kappa_report_20261129.md。

用法：
    python3 eval/golden_eval_n4.py
"""
import csv
import json
import os
import sys
from collections import Counter

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(BASE, "src"))
sys.path.insert(0, os.path.join(BASE, "eval"))

from pipeline import DATA, Ontology, audit, build_line_index, load_quote  # noqa: E402
import golden_eval as ge  # noqa: E402

DOCS_N4 = [
    ("feitai", "feitai_budget.csv", "old_house", "full", "eval/golden_labels_feitai.csv"),
    ("guijiao124", "guijiao_124_basic.csv", "new_house", "base", "eval/golden_labels_guijiao124.csv"),
    ("sh_zhuoguan", "sh_zhuoguan_halfpack.csv", "old_house", "full", "eval/labels/sh_zhuoguan.cwt.labels.csv"),
    ("huaxibeian", "huaxibeian_newhouse.csv", "new_house", "full", "eval/labels/huaxibeian.cwt.labels.csv"),
]


def run():
    onto = Ontology(os.path.join(DATA, "ontology_v0.json"))
    templates = json.load(open(os.path.join(DATA, "templates_v0.json"), encoding="utf-8"))
    rules = json.load(open(os.path.join(DATA, "rules_v0.json"), encoding="utf-8"))
    coverage = json.load(open(os.path.join(DATA, "coverage_v0.json"), encoding="utf-8"))

    rows = []
    totals = {"auto": Counter(), "all": Counter()}
    for slug, fn, tpl, scope, gpath in DOCS_N4:
        q = [build_line_index(load_quote(os.path.join(DATA, "real", fn), slug), onto)]
        res = audit(q, onto, templates, rules, coverage, template_key=tpl, scope=scope)[slug]
        with open(os.path.join(BASE, gpath), encoding="utf-8-sig", newline="") as f:
            states = {g["cid"]: g["golden_state"] for g in csv.DictReader(f)}
        gm = sum(state == "missing" for state in states.values())
        for mode in ("auto", "all"):
            pred = {m["cid"] for m in res["missing"] if mode == "all" or m["tier"] == "auto"}
            hits = Counter(states.get(cid) for cid in pred)
            tp, fp = hits["missing"], hits["present"]
            counts = {"gm": gm, "pred": len(pred), "tp": tp, "fp": fp, "fn": gm - tp,
                      "na_conflict": hits["not_applicable"],
                      "unscored": len(pred) - tp - fp - hits["not_applicable"]}
            totals[mode].update(counts)
            p = round(tp / (tp + fp), 3) if (tp + fp) else None
            r = round(tp / gm, 3) if gm else None
            rows.append({"doc": slug, "mode": mode, **counts, "p": p, "r": r,
                         "na_conflict_ids": sorted(cid for cid in pred if states.get(cid) == "not_applicable")})

    summary = {}
    for mode, counts in totals.items():
        tp, fp, gm = counts["tp"], counts["fp"], counts["gm"]
        summary[mode] = {
            **counts,
            "precision": round(tp / (tp + fp), 3) if (tp + fp) else None,
            "precision_ci": ge.wilson(tp, tp + fp),
            "confirmed_share": round(tp / counts["pred"], 3) if counts["pred"] else None,
            "recall": round(tp / gm, 3) if gm else None,
            "recall_ci": ge.wilson(tp, gm),
        }
    return {"docs": rows, "summary": summary}


if __name__ == "__main__":
    out = run()
    print(json.dumps(out, ensure_ascii=False, indent=2))
