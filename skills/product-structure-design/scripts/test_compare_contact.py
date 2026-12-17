"""用三点假数据验证工况配对、指标反转和拒收条件。"""
import tempfile
import unittest
from pathlib import Path

from compare_contact import compare


class ContactTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.before = Path(folder.name) / "before.csv"
        self.after = Path(folder.name) / "after.csv"
        self.header = "腕围,拉力,网格,近,中,远\n"
        self.row = "a,1,基准,-0.1,-0.1,0.1\n"
        self.before.write_text(self.header + self.row + self.row.replace("a,", "b,"),
                               encoding="utf-8-sig")

    def compare_rows(self, rows, header=None):
        self.after.write_text((header or self.header) + rows, encoding="utf-8")
        return "\n".join(compare(self.before, self.after, ["腕围", "拉力", "网格"],
                                 3, {"网格": "基准"}, 0.01))

    def test_order_and_margin(self):
        result = self.compare_rows("b,1,基准,0.1,0.1,0.1\na,1,基准,-0.1,-0.1,-0.001\n"
                                   "a,1,细化,-1,-1,-1\n")
        self.assertIn("改前 全点接触 0 组，平均 2.00 点", result)
        self.assertIn("改后 全点接触 1 组，平均 1.50 点，全点压入超过 0.01 mm 有 0 组", result)
        self.assertIn("最浅压入 0.001 mm，远", result)

    def test_zero_and_swap(self):
        self.before.write_text(self.header + "a,1,基准,0,0,0\nb,1,基准,0,0,0.1\n",
                               encoding="utf-8")
        result = self.compare_rows("b,1,基准,0,0,0\n" + self.row)
        self.assertIn("新增 1 组，丢失 1 组", result)
        self.assertIn("最浅压入 0 mm", result)

    def test_bad_data(self):
        pair = self.row + self.row.replace("a,", "b,")
        for rows, header in [(self.row, None), (self.row * 2, None), ("", None),
                             (pair.replace("0.1", "nan"), None),
                             (pair, self.header.replace("近,中", "中,近")),
                             (pair, self.header.replace("近,中", "中,中"))]:
            with self.subTest(rows=rows, header=header), self.assertRaises(ValueError):
                self.compare_rows(rows, header)


if __name__ == "__main__":
    unittest.main()
