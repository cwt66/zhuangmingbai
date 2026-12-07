# -*- coding: utf-8 -*-
"""Excel 导入回归：凭报价明细选表，并保留可核对的数值。"""
import io
import os
import sys
import tempfile
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
import perception  # noqa: E402
import xlsx  # noqa: E402


class TestXlsxMultiSheet(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="zmb_xlsx_parse_")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_selects_quote_sheet_by_evidence(self):
        path = os.path.join(self.tmp, "multi.xlsx")
        quote = [["项目名称", "单位", "数量", "单价", "合价"],
                 ["拆墙", "㎡", 10, 50, 500],
                 ["水电", "项", 1, 8000, 8000],
                 ["油漆", "㎡", 80, 35, 2800]]
        xlsx.write_xlsx(path, [
            ("说明", [["说明"]] * 12, [20]),
            ("空白模板", [quote[0]], [10] * 5),
            ("报价", quote, [10] * 5),
        ])
        with open(path, "rb") as f:
            rows = perception._xlsx_to_rows(f.read())
        self.assertGreaterEqual(len(rows), 4)
        self.assertEqual(rows[0].get("A"), "项目名称")
        self.assertEqual(rows[1].get("A"), "拆墙")

        xlsx.write_xlsx(path, [("施工", quote[:2], [10] * 5), ("主材", quote[0:1] + quote[2:], [10] * 5)])
        with open(path, "rb") as f, self.assertRaisesRegex(perception.PerceptionError, "多张报价明细表.*施工.*主材"):
            perception._xlsx_to_rows(f.read())

    def test_single_sheet(self):
        path = os.path.join(self.tmp, "one.xlsx")
        xlsx.write_xlsx(path, [("Sheet1", [["A", "B"], [1, 2]], [10, 10])])
        with open(path, "rb") as f:
            rows = perception._xlsx_to_rows(f.read())
        self.assertEqual(rows[0], {"A": "A", "B": "B"})

        xlsx.write_xlsx(path, [("报价", [["项目名称", "单位", "数量", "单价", "合价"],
                                       ["拆墙", "㎡", 10, 50, 500]], [10] * 5)])
        for value in ("5E+2", "0", ""):
            with self.subTest(formula_cache=value):
                output = io.BytesIO()
                with zipfile.ZipFile(path) as original, zipfile.ZipFile(output, "w") as book:
                    for name in original.namelist():
                        blob = original.read(name)
                        if name == "xl/worksheets/sheet1.xml":
                            blob = blob.replace(b"<v>500</v>", f"<f>C2*D2</f><v>{value}</v>".encode())
                        book.writestr(name, blob)
                if not value:
                    with self.assertRaisesRegex(perception.PerceptionError, "报价.*E2.*缺少可用计算值"):
                        perception._xlsx_to_rows(output.getvalue())
                else:
                    rows, _ = perception.rows_to_quote(perception._xlsx_to_rows(output.getvalue()))
                    self.assertEqual(rows[0]["合价"], float(value))

        xlsx.write_xlsx(path, [("缺合价", [["序号", "项目名称", "单位", "数量", "单价"],
                                         [1, "拆墙", "㎡", 10, 50]], [10] * 5)])
        with self.assertRaisesRegex(perception.PerceptionError, "缺少可识别的数量或合价列"):
            perception.perceive(path, provider="file")


if __name__ == "__main__":
    unittest.main()
