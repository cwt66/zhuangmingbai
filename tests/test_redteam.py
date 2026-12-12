# -*- coding: utf-8 -*-
"""逐项锁定红队样例和容易误报的正常对照。"""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "eval"))
import pipeline as P  # noqa: E402
import redteam as RT  # noqa: E402

DATA = os.path.join(ROOT, "data")


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = RT._env()


class TestBlocked(_Base):
    """检查每个样例对应的实际证据。"""

    def test_A1_synonym_duplicate(self):
        """换个近义名再列一次 → 要归到同一概念，并判重复。"""
        verdict, detail = RT.a1_synonym_duplicate(self.env)
        self.assertEqual(verdict, "拦住", detail)
        self.assertIn("重复结论 1 条", detail)

    def test_A2_alias_noise(self):
        """空格 + 全角括号 + 「（同款）」→ 仍要判重复。"""
        verdict, detail = RT.a2_alias_with_space(self.env)
        self.assertEqual(verdict, "拦住", detail)

    def test_A4_qty_without_price(self):
        """有工程量、单价 0 → R9 必须报出来。"""
        verdict, detail = RT.a4_qty_without_price(self.env)
        self.assertEqual(verdict, "拦住", detail)
        self.assertIn("R9_qty_unit", detail)

    def test_A5_hidden_in_summary(self):
        """漏项伪装成表尾「××处理费」→ 不许误判成漏项。"""
        verdict, _ = RT.a5_hidden_in_summary(self.env)
        self.assertEqual(verdict, "拦住")

    def test_A6_missing_in_note(self):
        """漏项只写在备注 → 第二路证据词要救回来。"""
        verdict, _ = RT.a6_missing_in_note(self.env)
        self.assertEqual(verdict, "拦住")

    def test_A7_split_discount(self):
        """优惠拆负数+正数两行 → 对账仍要闭合。"""
        verdict, detail = RT.a7_split_discount(self.env)
        self.assertEqual(verdict, "拦住", detail)

    def test_A8_zero_qty_nonzero_amount(self):
        """数量 0 合价 800 → 必须报。"""
        verdict, detail = RT.a8_zero_qty_nonzero_amount(self.env)
        self.assertEqual(verdict, "拦住", detail)


    def test_A3_unit_switch(self):
        """定位单位冲突，保留正常延米计价，并验证改价问询。"""
        import inquiry
        import followup
        import bid_clearance

        verdict, detail = RT.a3_unit_switch(self.env)
        self.assertEqual(verdict, "拦住", detail)
        for name, unit, expected in [
            ("墙面粉刷", "m", "㎡"), ("天花粉刷（两遍）", "延长米", "㎡"),
            ("乳胶漆", "Ｍ", "㎡"), ("踢脚线", "ｍ²", "m"),
            ("柜体定制", "延米", None), ("吊柜", "M", None), ("美缝", "米", None),
            ("墙面粉刷", "Ｍ ２", None), ("地面找平", "平方", None),
            ("踢脚线", "延长米", None), ("墙面找平", "未知", None),
            ("打拆墙体", "m", None), ("未知施工", "m", None),
        ]:
            with self.subTest(name=name, unit=unit):
                q, r = RT._audit_csv(RT.HEAD + f"{name},常规,{unit},50,38,1900,\n", self.env)
                risks = [x for x in r["risks"] if x.get("expected_unit")]
                self.assertEqual([x["expected_unit"] for x in risks], [expected] if expected else [])
                self.assertEqual(q["total"], 1900)
                result = bid_clearance.analyze_clearance([q], audit_result={}, onto=self.env[0])
                alerts = result["quotes"]["红队"]["unit_dim_alerts"]
                self.assertEqual([x["expected_unit"] for x in alerts], [expected] if expected else [])

        q, r = RT._audit_csv(RT.HEAD + "墙面粉刷,立邦,m,50,38,1900,\n", self.env)
        self.assertIn("计量口径待核对", P.build_html([q], {"红队": r}))
        paint = next(m for m in r["missing"] if m["cid"] == "topcoat")
        self.assertIsNone(paint["ref_amount"])
        self.assertEqual(paint["tier"], "review")
        forecast = next(x for x in r["addon_forecast"]["items"] if x["id"] == "af_missing_topcoat")
        self.assertIsNone(forecast["amount_range"])
        inq = inquiry.build(q, r)
        for unit, amount, status in [("m", 1900, "open"), ("M²", 1900, "resolved"),
                                      ("平方米", 1750, "unknown"), ("项", 1900, "unknown")]:
            with self.subTest(after=unit):
                new, result = RT._audit_csv(RT.HEAD + f"墙面粉刷,立邦,{unit},50,38,{amount},\n", self.env)
                out = followup.check(inq, new, result, before_res=r)
                self.assertEqual([x["status"] for x in out["items"] if x["kind"] == "unit_review"], [status])


class TestConfusable(unittest.TestCase):
    """易混词表本身的锁。"""

    def test_confusable_table_loaded(self):
        self.assertGreaterEqual(len(P.CONFUSABLE_PAIRS), 10, "易混词表没加载到")

    def test_tile_floor_not_misread_as_drain(self):
        """『地砖安装』不许被编辑距离判成『地漏安装』——这是红队 A1 的原始 bug。"""
        onto = P.Ontology(os.path.join(DATA, "ontology_v0.json"))
        cid, conf, how = onto.align("地砖安装")
        self.assertEqual(cid, "tile_floor", "被误认为：%s（%s）" % (cid, how))

    def test_opposite_pairs_still_distinguished(self):
        """易混词不能把真正不同的工序也归一了。"""
        onto = P.Ontology(os.path.join(DATA, "ontology_v0.json"))
        self.assertEqual(onto.align("地漏安装")[0], "floor_drain")
        self.assertEqual(onto.align("墙面涂料")[0], "topcoat")
        self.assertEqual(onto.align("顶面涂料")[0], "topcoat")

    def test_zhaoping_vs_zhaopo(self):
        """找平与找坡只差一字，必须分开。"""
        onto = P.Ontology(os.path.join(DATA, "ontology_v0.json"))
        a = onto.align("地面找平")[0]
        b = onto.align("地面找坡")[0]
        self.assertNotEqual(a, b, "找平与找坡被判成同一概念")

    def test_variant_residual_strips_trade_verbs(self):
        """剥掉施工动词后，同一工序的不同说法残差相等。"""
        onto = P.Ontology(os.path.join(DATA, "ontology_v0.json"))
        r1 = P._variant_residual(onto, {"name": "地砖铺贴", "cid": "tile_floor"})
        r2 = P._variant_residual(onto, {"name": "地砖安装", "cid": "tile_floor"})
        self.assertEqual(r1, r2)

    def test_variant_residual_keeps_location(self):
        """部位词必须留下——否则顶面和墙面会被判成重复。"""
        onto = P.Ontology(os.path.join(DATA, "ontology_v0.json"))
        r1 = P._variant_residual(onto, {"name": "墙面涂料", "cid": "topcoat"})
        r2 = P._variant_residual(onto, {"name": "顶面涂料", "cid": "topcoat"})
        self.assertNotEqual(r1, r2)

    def test_null_paren_is_stripped(self):
        """「（同款）」不区分工序，要剥掉；「（主卧）」要留下。"""
        onto = P.Ontology(os.path.join(DATA, "ontology_v0.json"))
        a = P._variant_residual(onto, {"name": "地砖铺贴（同款）", "cid": "tile_floor"})
        b = P._variant_residual(onto, {"name": "地砖铺贴", "cid": "tile_floor"})
        self.assertEqual(a, b)
        c = P._variant_residual(onto, {"name": "柜（主卧）", "cid": "cabinet"})
        d = P._variant_residual(onto, {"name": "柜（次卧）", "cid": "cabinet"})
        self.assertNotEqual(c, d)


class TestNoRegression(unittest.TestCase):
    """修红队漏洞不许动摇真实单据的判定。"""

    def test_corpus_exclusions_unchanged(self):
        """全库变体排除仍是 72 组——说明只是把「换说法绕过」堵了，没伤到真实变体。"""
        env = RT._env()
        docs = [("sh_zhuoguan_halfpack.csv", "篱笆", "old_house"),
                ("huaxibeian_newhouse.csv", "花溪", "new_house"),
                ("szxinxin_clinic_pdf.csv", "诊所", "new_house"),
                ("feitai_budget.csv", "翡翠台", "old_house"),
                ("guijiao_124_basic.csv", "124㎡", "new_house")]
        total = 0
        dups = 0
        for f, l, t in docs:
            q = P.build_line_index(P.load_quote(os.path.join(DATA, "real", f), l), env[0])
            r = P.audit([q], env[0], env[1], env[2], env[3], template_key=t)[l]
            total += r["dup_excluded"]
            dups += len(r["duplicates"])
        self.assertEqual(total, 72)
        self.assertEqual(dups, 4)

    def test_gift_rows_still_silent(self):
        """加了「有量无价」之后，赠品仍不许被报（否则误伤促销写法）。"""
        d = tempfile.mkdtemp()
        p = os.path.join(d, "q.csv")
        with open(p, "w", encoding="utf-8-sig") as f:
            f.write("项目名称,单位,数量,单价,合价\n"
                    "地砖铺贴,m2,40,120,4800\n"
                    "（赠送）开关面板,个,20,0,0\n")
        env = RT._env()
        q = P.build_line_index(P.load_quote(p, "赠"), env[0])
        r = P.audit([q], env[0], env[1], env[2], env[3], template_key="old_house")["赠"]
        bad = [x for x in r["risks"] if x["rule"] == "R9_qty_unit" and "开关面板" in (x.get("concept") or "")]
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
