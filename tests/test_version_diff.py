# -*- coding: utf-8 -*-
"""两版报价对比的锁：配对要靠本体，差额要能对上账。

背景：业主最常问的第二句话是「你上次报 15 万，这次怎么 17 万，多在哪」。
这一层如果只按文本 diff，会把「拆墙 / 墙体拆除」当成两行；如果只比总价，
又说不出多在哪。所以这里锁四件事：

1. **同义叫法必须配成一对**（靠 cid，不靠字面）；
2. **增 − 减 + 同项调整 = 账面差额**，一分不差；
3. **单位变了不比金额**（m → ㎡ 单列），避免把量纲错误算成涨价；
4. 多行按明细证据配对，无法唯一匹配的账面差额留待复核。
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import version_diff as V  # noqa: E402


def _row(no, name, unit, qty, price, amount, cid=None):
    return {"no": str(no), "name": name, "spec": "", "unit": unit,
            "qty": qty, "price": price, "amount": amount, "note": "", "cid": cid}


def _quote(label, rows):
    return {"label": label, "file": label + ".csv", "rows": rows,
            "summary_rows": [], "total": sum(r["amount"] for r in rows)}


class TestVersionDiff(unittest.TestCase):
    def test_add_remove_change_adds_up(self):
        q1 = _quote("v1", [_row(1, "拆墙", "㎡", 10, 50, 500, "demo_wall"),
                           _row(2, "防水", "㎡", 20, 80, 1600, "waterproof"),
                           _row(3, "墙面粉刷", "㎡", 100, 30, 3000)])
        q2 = _quote("v2", [_row(1, "拆墙", "㎡", 12, 50, 600, "demo_wall"),
                           _row(2, "防水", "㎡", 20, 90, 1800, "waterproof"),
                           _row(3, "瓷砖铺贴", "㎡", 40, 120, 4800, "tile_wall")])
        d = V.diff(q1, q2)
        s = d["summary"]
        self.assertEqual(s["counts"], {"added": 1, "removed": 1, "changed": 2,
                                       "unchanged": 0, "unit_mismatch": 0})
        self.assertEqual(s["added_amount"], 4800)
        self.assertEqual(s["removed_amount"], 3000)
        self.assertEqual(s["changed_delta"], 300)
        self.assertEqual(s["delta"], 2100)
        self.assertAlmostEqual(s["unexplained"], 0.0, places=6)

    def test_aliases_match_by_concept(self):
        """「拆墙」与「墙体拆除」是同一概念，不能算成一增一减。"""
        q1 = _quote("v1", [_row(1, "拆墙", "㎡", 10, 50, 500, "demo_wall")])
        q2 = _quote("v2", [_row(1, "墙体拆除", "㎡", 10, 50, 500, "demo_wall")])
        d = V.diff(q1, q2)
        self.assertEqual(d["added"], [])
        self.assertEqual(d["removed"], [])
        self.assertEqual(d["changed"], [])
        self.assertEqual(d["summary"]["counts"]["unchanged"], 1)

    def test_name_fallback_when_no_cid(self):
        """没有 cid 时退回规范化名称：全角/空格/括号差异不应拆成两条。"""
        q1 = _quote("v1", [_row(1, "成品保护（门）", "项", 1, 200, 200, None)])
        q2 = _quote("v2", [_row(1, "成品保护(门)", "项", 2, 200, 400, None)])
        d = V.diff(q1, q2)
        self.assertEqual(len(d["changed"]), 1)
        self.assertEqual(d["summary"]["changed_delta"], 200)

    def test_unit_change_not_netted(self):
        """单位从 m 变 ㎡：金额不可直接相减，必须单列。"""
        q1 = _quote("v1", [_row(1, "踢脚线", "m", 10, 30, 300, "skirting")])
        q2 = _quote("v2", [_row(1, "踢脚线", "㎡", 10, 30, 300, "skirting")])
        d = V.diff(q1, q2)
        self.assertEqual(d["summary"]["counts"]["unit_mismatch"], 1)
        self.assertEqual(d["summary"]["changed_delta"], 0)
        self.assertEqual(d["summary"]["unexplained"], 0)

        with self.subTest("计价单位变化且金额不同"):
            q2["rows"][0]["amount"] = 380
            q2["total"] = 380
            s = V.diff(q1, q2)["summary"]
            self.assertEqual((s["pending_delta"], s["changed_delta"], s["unexplained"]), (80, 0, 0))

        with self.subTest("平方米等值写法"):
            a = _quote("v1", [_row(1, "乳胶漆", "㎡", 10, 50, 500, "topcoat")])
            b = _quote("v2", [_row(1, "乳胶漆", "平方米", 10, 54, 540, "topcoat")])
            d = V.diff(a, b)
            self.assertEqual(d["unit_mismatch"], [])
            self.assertEqual(d["summary"]["changed_delta"], 40)

    def test_duplicate_concept_pairs_by_line_evidence(self):
        """同一概念两行可按不同工程量及明细口径定位。"""
        q1 = _quote("v1", [_row(1, "防水", "㎡", 10, 80, 800, "waterproof"),
                           _row(2, "防水", "㎡", 20, 80, 1600, "waterproof")])
        q2 = _quote("v2", [_row(1, "防水", "㎡", 10, 90, 900, "waterproof"),
                           _row(2, "防水", "㎡", 20, 90, 1800, "waterproof")])
        d = V.diff(q1, q2)
        self.assertEqual(len(d["changed"]), 2)
        self.assertEqual(d["summary"]["changed_delta"], 300)
        self.assertEqual(d["added"], [])

        with self.subTest("原明细重新排序并重新编号"):
            left = [dict(q1["rows"][0], spec="主卧"), dict(q1["rows"][1], spec="客厅")]
            right = [dict(left[1], no="5"), dict(left[0], no="6")]
            d = V.diff(_quote("v1", left), _quote("v2", right))
            self.assertEqual(d["changed"], [])
            self.assertEqual(d["summary"]["counts"]["unchanged"], 2)

        with self.subTest("不同部位无法唯一配对"):
            right = [dict(q2["rows"][0], spec="次卧"), dict(q2["rows"][1], spec="餐厅")]
            d = V.diff(_quote("v1", left), _quote("v2", right))
            self.assertEqual(d["changed"], [])
            self.assertEqual(d["summary"]["pending_delta"], 300)
            self.assertEqual(d["summary"]["unexplained"], 0)
            self.assertIn("配对或施工范围待复核", V.to_html(d))

        with self.subTest("相同名称改变规格"):
            other = dict(left[0], spec="改用另一型号", amount=850)
            d = V.diff(_quote("v1", left[:1]), _quote("v2", [other]))
            self.assertEqual(d["changed"], [])
            self.assertEqual(d["summary"]["pending_delta"], 50)
            self.assertIn("原版明细", V.to_markdown(d))

        with self.subTest("两个同工序无标签同工程量，无法验证逐行涨幅"):
            left_blank = [q1["rows"][0], dict(q1["rows"][0], no="9")]
            right_blank = [q2["rows"][0], dict(q2["rows"][0], no="9")]
            d = V.diff(_quote("v1", left_blank), _quote("v2", right_blank))
            self.assertEqual(d["summary"]["pending_delta"], 200)
            self.assertEqual(d["changed"], [])

    def test_identical_quotes_zero_delta(self):
        rows = [_row(1, "拆墙", "㎡", 10, 50, 500, "demo_wall")]
        d = V.diff(_quote("v1", list(rows)), _quote("v2", list(rows)))
        self.assertEqual(d["summary"]["delta"], 0)
        self.assertEqual(d["summary"]["change_rate"], 0)
        self.assertEqual(d["summary"]["counts"]["unchanged"], 1)

    def test_rates(self):
        q1 = _quote("v1", [_row(1, "拆墙", "㎡", 10, 50, 500, "demo_wall")])
        q2 = _quote("v2", [_row(1, "拆墙", "㎡", 10, 60, 600, "demo_wall")])
        s = V.diff(q1, q2)["summary"]
        self.assertAlmostEqual(s["net_rate"], 0.2, places=4)     # 净涨 20%
        self.assertAlmostEqual(s["change_rate"], 0.2, places=4)  # 变动幅度 20%
        with self.subTest("原价为零，没有变化率基数"):
            d = V.diff(_quote("v1", []), q2)
            self.assertIsNone(d["summary"]["net_rate"])
            self.assertIn("（—）", V.to_markdown(d))

        with self.subTest("仅修改合价"):
            revised = _quote("v2", [dict(q1["rows"][0], no="8", amount=540.01)])
            d = V.diff(q1, revised)
            change = d["changed"][0]
            self.assertEqual((change["no1"], change["no2"], change["reason"]), ("1", "8", "合价单独变动"))
            self.assertEqual(d["summary"]["changed_delta"], 40.01)
            self.assertEqual(d["summary"]["unexplained"], 0)

        with self.subTest("只能解释明细的变化，避免吞掉真实余差"):
            inconsistent = dict(q2, total=600.01)
            self.assertEqual(V.diff(q1, inconsistent)["summary"]["unexplained"], 0.01)

        with self.subTest("仅修改备注同样可见"):
            revised = _quote("v2", [dict(q1["rows"][0], note="垃圾外运另计")])
            d = V.diff(q1, revised)
            self.assertEqual(d["changed"][0]["reason"], "备注变更")
            self.assertIn("垃圾外运另计", V.to_html(d))

    def test_html_renders_css_percent(self):
        """CSS 里的 `width:100%` 曾把 %-模板打断（ValueError），锁住它。"""
        q1 = _quote("v1", [_row(1, "拆墙", "㎡", 10, 50, 500, "demo_wall")])
        q2 = _quote("v2", [_row(1, "拆墙", "㎡", 12, 50, 600, "demo_wall")])
        html = V.to_html(V.diff(q1, q2), banner="演示用")
        self.assertIn("width:100%", html)
        self.assertIn("+100.00", html)
        self.assertIn("演示用", html)

    def test_html_escapes_names(self):
        q1 = _quote("v1", [])
        q2 = _quote("v2", [_row("<object>", "<script>x</script>", "项", 1, 1, 1, None)])
        html = V.to_html(V.diff(q1, q2))
        self.assertNotIn("<script>x</script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<object>", html)
        self.assertIn("&lt;object&gt;", html)

    def test_markdown_has_scope_and_numbers(self):
        q1 = _quote("v1", [_row(1, "拆墙", "㎡", 10, 50, 500, "demo_wall")])
        q2 = _quote("v2", [_row(1, "拆墙", "㎡", 12, 50, 600, "demo_wall")])
        md = V.to_markdown(V.diff(q1, q2))
        self.assertIn("两版报价对比", md)
        self.assertIn("不做跨公司比价", md)
        self.assertIn("100.00", md)


if __name__ == "__main__":
    unittest.main()
