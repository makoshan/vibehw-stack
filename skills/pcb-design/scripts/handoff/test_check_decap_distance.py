"""以真实 KiCad 板文件从命令入口验证距离、回流网、面别和漏项。"""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import pcbnew as k


class DecapDistanceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.board = k.BOARD()
        self.path = Path(temp.name) / "test.kicad_pcb"
        self.nets = {}
        self.footprint("U1", [("VDD", 0), ("VDD2", 0), ("AGND", 0)])

    def footprint(self, ref, pads, back=False, dnp=False):
        fp = k.FOOTPRINT(self.board)
        fp.SetReference(ref)
        fp.SetLayer(k.B_Cu if back else k.F_Cu)
        if dnp:
            fp.SetAttributes(k.FP_DNP)
        for i, (rail, x) in enumerate(pads):
            if rail not in self.nets:
                self.nets[rail] = k.NETINFO_ITEM(self.board, rail)
                self.board.Add(self.nets[rail])
            pad = k.PAD(fp)
            pad.SetNumber(str(i + 1))
            pad.SetNet(self.nets[rail])
            pad.SetPosition(k.VECTOR2I(round(x * 1e6), 0))
            fp.Add(pad)
        self.board.Add(fp)

    def run_board(self, *args):
        k.SaveBoard(str(self.path), self.board)
        tool = Path(__file__).with_name("check_decap_distance.py")
        return subprocess.run([sys.executable, str(tool), str(self.path), *args,
                               "--power", "VDD", "--ground", "AGND"],
                              text=True, capture_output=True)

    def test_gate_and_rounding(self):
        self.footprint("C1", [("VDD", 2.004), ("AGND", 3)])
        self.assertEqual(self.run_board("2.004").returncode, 0)
        r = self.run_board("2")
        self.assertEqual(r.returncode, 1)
        self.assertIn("超限", r.stdout)
        self.assertEqual(self.run_board().returncode, 0)

    def test_partial_coverage(self):
        self.footprint("C1", [("VDD", 1), ("AGND", 2)])
        r = self.run_board("100", "--power", "VDD2")
        self.assertEqual(r.returncode, 1)
        self.assertIn("VDD2 缺候选电容", r.stdout)

    def test_no_bypass_or_dnp(self):
        self.footprint("C1", [("VDD", 1), ("VDD2", 2)])
        self.footprint("C2", [("VDD", 0.5), ("AGND", 0)], dnp=True)
        self.assertEqual(self.run_board("2").returncode, 1)

    def test_side_and_all_rows(self):
        self.footprint("C1", [("VDD", 0.1), ("AGND", 0)], back=True)
        self.footprint("U2", [("VDD", 0)] * 9)
        r = self.run_board("2")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.count("异面"), 11)  # 表头加十个焊盘
        self.assertEqual(self.run_board("2", "--same-side").returncode, 1)
        self.footprint("C2", [("VDD", 1.5), ("AGND", 0)])
        self.assertEqual(self.run_board("2", "--same-side").returncode, 0)

    def test_missing_board(self):
        tool = Path(__file__).with_name("check_decap_distance.py")
        r = subprocess.run([sys.executable, str(tool), str(self.path), "--power", "VDD"],
                           text=True, capture_output=True)
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)

    def test_unknown_net_or_invalid_limit(self):
        for args in [("nan",), ("inf",), ("-1",), ("2", "--power", "UNKNOWN"),
                     ("2", "--ground", "MISSING")]:
            with self.subTest(args=args):
                self.assertEqual(self.run_board(*args).returncode, 2)


if __name__ == "__main__":
    unittest.main()
