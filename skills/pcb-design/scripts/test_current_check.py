#!/usr/bin/env python3
"""current_check.py 正反例单元测试（覆盖欧姆定律解析解对齐、铺铜窄脖子热点定位、4 层内层并联过孔分流、铜厚缩放与断路阻断）。"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import current_check as CC


def build_synthetic_pcb(extra_items='', four_layer=False, stackup_1oz=True):
    layers_block = (
        '(layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))'
        if four_layer else
        '(layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))'
    )
    stackup_block = ''
    if stackup_1oz:
        if four_layer:
            stackup_block = '''
            (setup (stackup
              (layer "F.Cu" (type "copper") (thickness 0.035))
              (layer "dielectric 1" (type "prepreg") (thickness 0.2))
              (layer "In1.Cu" (type "copper") (thickness 0.035))
              (layer "dielectric 2" (type "core") (thickness 1.0))
              (layer "In2.Cu" (type "copper") (thickness 0.035))
              (layer "dielectric 3" (type "prepreg") (thickness 0.2))
              (layer "B.Cu" (type "copper") (thickness 0.035))
            ))'''
        else:
            stackup_block = '''
            (setup (stackup
              (layer "F.Cu" (type "copper") (thickness 0.035))
              (layer "dielectric 1" (type "core") (thickness 1.53))
              (layer "B.Cu" (type "copper") (thickness 0.035))
            ))'''
    return f'''(kicad_pcb (version 20240108) (generator "test")
      (general (thickness 1.6))
      {layers_block}
      {stackup_block}
      (net 0 "")
      (net 1 "VPWR")
      (net 2 "GND")
      (gr_rect (start -2 -4) (end 22 4) (layer "Edge.Cuts") (width 0.1))
      (footprint "Test:PAD" (layer "F.Cu") (at 0 0)
        (property "Reference" "J1" (at 0 0 0) (layer "F.SilkS"))
        (property "Value" "IN" (at 0 0 0) (layer "F.Fab"))
        (pad "1" smd rect (at 0 0) (size 2.0 2.0) (layers "F.Cu") (net 1 "VPWR"))
        (pad "2" smd rect (at 0 2.5) (size 1.0 1.0) (layers "F.Cu") (net 2 "GND"))
      )
      (footprint "Test:PAD" (layer "F.Cu") (at 20 0)
        (property "Reference" "J2" (at 0 0 0) (layer "F.SilkS"))
        (property "Value" "OUT" (at 0 0 0) (layer "F.Fab"))
        (pad "1" smd rect (at 0 0) (size 2.0 2.0) (layers "F.Cu") (net 1 "VPWR"))
      )
      {extra_items}
    )'''


class CurrentCheckTest(unittest.TestCase):
    def test_straight_bar_matches_analytical_sheet_resistance_and_2oz_halves_drop(self):
        # 2 mm 宽、中心距 20 mm（有效等效长度 ~18.7 mm ≈ 9.35 sq）的直铜带过 10 A：
        # 1 oz 薄片电阻 R_sq = 1.72e-8 / 35e-6 = 0.4914 mΩ/sq -> R ≈ 4.59 mΩ，10 A 压降 ≈ 45.9 mV，线密度 = 10A / 2mm = 5.0 A/mm
        bar = '''(zone (net 1) (net_name "VPWR") (layer "F.Cu")
          (filled_polygon (layer "F.Cu") (pts (xy 0 -1.0) (xy 20 -1.0) (xy 20 1.0) (xy 0 1.0)))
        )'''
        with tempfile.TemporaryDirectory() as td:
            pcb_p = Path(td) / 'bar.kicad_pcb'
            pcb_p.write_text(build_synthetic_pcb(bar), encoding='utf-8')
            board = CC.load_kicad_board_model(pcb_p, allow_refill=False)
            case = {'name': 'VPWR_10A', 'net': 'VPWR', 'ref': 'J1.1', 'terminals': {'J2.1': -10.0}}

            oz1, _ = CC.resolve_layer_copper_oz(board, None, None)
            png_p = Path(td) / 'heat.png'
            r1 = CC.solve_case(board, case, oz1, res_mm=0.1, png_path=png_p)
            self.assertTrue(png_p.is_file() and png_p.read_bytes().startswith(b'\x89PNG\r\n\x1a\n'))
            self.assertAlmostEqual(r1['drop_mv'], 45.95, delta=1.5)
            self.assertGreater(r1['max_a_per_mm'], 4.7)
            self.assertLess(r1['max_a_per_mm'], 6.2)

            # 2 oz 铜厚下压降与损耗与 1oz 等效热密度全部减半
            oz2, _ = CC.resolve_layer_copper_oz(board, 2.0, None)
            r2 = CC.solve_case(board, case, oz2, res_mm=0.1, png_path=None)
            self.assertAlmostEqual(r2['drop_mv'], r1['drop_mv'] * 0.5, delta=0.05)
            self.assertAlmostEqual(r2['loss_w'], r1['loss_w'] * 0.5, delta=0.002)
            self.assertAlmostEqual(r2['max_a_per_mm_1oz_eq'], r1['max_a_per_mm_1oz_eq'] * 0.5, delta=0.05)

    def test_pour_narrow_neck_flagged_at_exact_neck_coordinates(self):
        # 两块 4 mm 宽大铺铜在 x=9..11 mm 被缩窄成 0.4 mm 宽细脖子，过 8 A 时细脖子线密度 ~20 A/mm >> limit 7 A/mm
        necked = '''
        (zone (net 1) (net_name "VPWR") (layer "F.Cu")
          (filled_polygon (layer "F.Cu") (pts (xy -1 -2.0) (xy 9.0 -2.0) (xy 9.0 2.0) (xy -1 2.0)))
          (filled_polygon (layer "F.Cu") (pts (xy 11.0 -2.0) (xy 21 -2.0) (xy 21 2.0) (xy 11.0 2.0)))
          (filled_polygon (layer "F.Cu") (pts (xy 8.8 -0.2) (xy 11.2 -0.2) (xy 11.2 0.2) (xy 8.8 0.2)))
        )'''
        with tempfile.TemporaryDirectory() as td:
            pcb_p = Path(td) / 'neck.kicad_pcb'
            pcb_p.write_text(build_synthetic_pcb(necked), encoding='utf-8')
            board = CC.load_kicad_board_model(pcb_p, allow_refill=False)
            oz1, _ = CC.resolve_layer_copper_oz(board, 1.0, None)
            res = CC.solve_case(
                board,
                {'name': 'NECK', 'net': 'VPWR', 'ref': 'J1.1', 'terminals': {'J2.1': -8.0}},
                oz1, res_mm=0.1, watch_thr=3.7, limit_thr=7.0,
            )
            self.assertGreater(res['max_a_per_mm_1oz_eq'], 15.0)
            self.assertGreater(res['area_above_limit_mm2'], 0.5)
            wx, wy = res['worst_xy_mm']
            self.assertTrue(8.5 <= wx <= 11.5 and abs(wy) <= 0.5, f'最热点应落在窄脖子处，实际: {(wx, wy)}')

    def test_four_layer_inner_plane_parallel_vias_reduce_drop(self):
        # 4 层板：在 In1.Cu 并联一条同宽电源平面并用过孔在两端缝合，总压降显著低于单层 F.Cu
        top_only = '(segment (start 0 0) (end 20 0) (width 1.0) (layer "F.Cu") (net 1))'
        with_in1 = top_only + '''
        (segment (start 0 0) (end 20 0) (width 1.0) (layer "In1.Cu") (net 1))
        (via (at 0.5 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))
        (via (at 19.5 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))
        '''
        with tempfile.TemporaryDirectory() as td:
            p1 = Path(td) / 'l1.kicad_pcb'
            p2 = Path(td) / 'l1_in1.kicad_pcb'
            p1.write_text(build_synthetic_pcb(top_only, four_layer=True), encoding='utf-8')
            p2.write_text(build_synthetic_pcb(with_in1, four_layer=True), encoding='utf-8')
            b1 = CC.load_kicad_board_model(p1, allow_refill=False)
            b2 = CC.load_kicad_board_model(p2, allow_refill=False)
            case = {'name': 'PAR', 'net': '/VPWR', 'ref': 'J1.1', 'terminals': {'J2.1': -4.0}}
            r1 = CC.solve_case(b1, case, [1, 1, 1, 1], res_mm=0.1)
            r2 = CC.solve_case(b2, case, [1, 1, 1, 1], res_mm=0.1)
            self.assertLess(r2['drop_mv'], r1['drop_mv'] * 0.62)

    def test_disconnected_terminal_or_wrong_pad_net_fails_closed_cli(self):
        # 反例 1：J1.1 与 J2.1 未连任何走线/铺铜 -> CLI 必须非 0 退出报错
        # 反例 2：把属于 GND 的 J1.2 写进 VPWR 工况 -> CLI 必须非 0 退出报错
        with tempfile.TemporaryDirectory() as td:
            pcb_p = Path(td) / 'open.kicad_pcb'
            pcb_p.write_text(build_synthetic_pcb(''), encoding='utf-8')
            c_open = Path(td) / 'open.json'
            c_open.write_text(json.dumps({'cases': [{'name': 'OP', 'net': 'VPWR', 'ref': 'J1.1', 'terminals': {'J2.1': -2}}]}),
                              encoding='utf-8')
            proc1 = subprocess.run([sys.executable, '-B', str(SCRIPT_DIR / 'current_check.py'),
                                    str(pcb_p), str(c_open), '--no-png'], capture_output=True, text=True)
            self.assertNotEqual(proc1.returncode, 0)
            self.assertIn('不连通', proc1.stderr)

            c_wrong = Path(td) / 'wrong.json'
            c_wrong.write_text(json.dumps({'cases': [{'name': 'WR', 'net': 'VPWR', 'ref': 'J1.1', 'terminals': {'J1.2': -2}}]}),
                               encoding='utf-8')
            proc2 = subprocess.run([sys.executable, '-B', str(SCRIPT_DIR / 'current_check.py'),
                                    str(pcb_p), str(c_wrong), '--no-png'], capture_output=True, text=True)
            self.assertNotEqual(proc2.returncode, 0)
            self.assertIn('GND', proc2.stderr)

    def test_grouped_multipad_terminal_does_not_multiply_current_and_tht_skips_unused_inner_layers(self):
        # 1) 4 层板上移除未用内层焊盘的插装孔 (layers "F.Cu" "B.Cu") 必须能跨过无铜内层导通到 B.Cu
        # 2) 多引脚并联端子 "J3.1 J3.2": -10.0 总注入电流必须为 10 A（严禁翻倍成 20 A），且若其中一脚悬空必须报错
        extra = '''
        (footprint "Test:THT_OUT" (layer "B.Cu") (at 20 0 180)
          (property "Reference" "J3" (at 0 0 0) (layer "B.SilkS"))
          (property "Value" "THT" (at 0 0 0) (layer "B.Fab"))
          (pad "1" thru_hole circle (at 0 -1.0 180) (size 1.6 1.6) (drill 0.8) (layers "F.Cu" "B.Cu") (net 1 "VPWR"))
          (pad "2" thru_hole circle (at 0 1.0 180) (size 1.6 1.6) (drill 0.8) (layers "F.Cu" "B.Cu") (net 1 "VPWR"))
          (pad "3" thru_hole circle (at 0 3.0 180) (size 1.6 1.6) (drill 0.8) (layers "F.Cu" "B.Cu") (net 1 "VPWR"))
        )
        (segment (start 0 0) (end 10 0) (width 2.0) (layer "F.Cu") (net 1))
        (via (at 10 0) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1))
        (segment (start 10 0) (end 20 -1.0) (width 2.0) (layer "B.Cu") (net 1))
        (segment (start 10 0) (end 20 1.0) (width 2.0) (layer "B.Cu") (net 1))
        '''
        with tempfile.TemporaryDirectory() as td:
            pcb_p = Path(td) / 'tht4.kicad_pcb'
            pcb_p.write_text(build_synthetic_pcb(extra, four_layer=True), encoding='utf-8')
            board = CC.load_kicad_board_model(pcb_p, allow_refill=False)
            r_grp = CC.solve_case(
                board,
                {'name': 'GRP10A', 'net': 'VPWR', 'ref': 'J1.1', 'terminals': {'J3.1 J3.2': -10.0}},
                [1, 1, 1, 1], res_mm=0.1,
            )
            r_split = CC.solve_case(
                board,
                {'name': 'SPLIT10A', 'net': 'VPWR', 'ref': 'J1.1', 'terminals': {'J3.1': -5.0, 'J3.2': -5.0}},
                [1, 1, 1, 1], res_mm=0.1,
            )
            self.assertEqual(r_grp['current_a'], 10.0)
            self.assertAlmostEqual(r_grp['drop_mv'], r_split['drop_mv'], delta=0.5)

            # 若并联组里混入未布线的 J3.3，必须阻断报错
            with self.assertRaises(RuntimeError):
                CC.solve_case(
                    board,
                    {'name': 'UNROUTED_PIN', 'net': 'VPWR', 'ref': 'J1.1', 'terminals': {'J3.1 J3.3': -10.0}},
                    [1, 1, 1, 1], res_mm=0.1,
                )

    def test_cli_rejects_input_overwrite_and_nonfinite_current(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            board = root / 'board.kicad_pcb'
            board.write_text(build_synthetic_pcb(
                '(segment (start 0 0) (end 20 0) (width 1.6) (layer "F.Cu") (net 1))'
            ), encoding='utf-8')
            cfg = root / 'cases.json'
            case = {'net': 'VPWR', 'ref': 'J1.1', 'terminals': {'J2.1': -10.0}}
            cfg.write_text(json.dumps({'cases': [case]}), encoding='utf-8')
            command = [sys.executable, str(CC.__file__), str(board), str(cfg), '--no-png']
            paths = {path: path.read_bytes() for path in (board, cfg)}
            alias = root / 'board-alias.json'
            os.link(board, alias)
            for output in (board, cfg, alias):
                with self.subTest(output=output.name):
                    result = subprocess.run(command + ['--json', str(output)], capture_output=True, text=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('输出路径不能覆盖输入文件', result.stderr)
                    self.assertEqual({path: path.read_bytes() for path in paths}, paths)

            case['terminals']['J2.1'] = 'NaN'
            cfg.write_text(json.dumps({'cases': [case]}), encoding='utf-8')
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('有限数值', result.stderr)

    def test_kicad10_layer_id_order_b_cu_id2_and_thin_45deg_fanout_connected(self):
        # KiCad 9/10 将 B.Cu 编号为 2、In1.Cu 编号为 4、In2.Cu 编号为 6：必须按物理叠层 F->In1->In2->B 排序，
        # 使 (layers "F.Cu" "B.Cu") 通孔过孔连通 In2.Cu 内电层，且 0.10 mm 宽 45° 细扇出走线在 0.10 mm 栅格不断线
        pcb_k10 = '''(kicad_pcb (version 20240108) (generator "kicad10")
          (general (thickness 1.6))
          (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (25 "Edge.Cuts" user))
          (net 0 "") (net 1 "3V3")
          (gr_rect (start -1 -1) (end 12 6) (layer "Edge.Cuts") (width 0.1))
          (footprint "T:P" (layer "F.Cu") (at 0 0)
            (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS"))
            (pad "1" smd rect (at 0 0) (size 0.25 0.25) (layers "F.Cu") (net 1 "3V3"))
          )
          (footprint "T:P" (layer "B.Cu") (at 10 4)
            (property "Reference" "J1" (at 0 0 0) (layer "B.SilkS"))
            (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "B.Cu") (net 1 "3V3"))
          )
          (segment (start 0 0) (end 1.2 1.2) (width 0.10) (layer "F.Cu") (net 1))
          (via (at 1.2 1.2) (size 0.45) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))
          (zone (net 1) (net_name "3V3") (layer "In2.Cu")
            (filled_polygon (layer "In2.Cu") (pts (xy 0.8 0.8) (xy 10.5 0.8) (xy 10.5 4.5) (xy 0.8 4.5)))
          )
          (via (at 10 4) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))
        )'''
        with tempfile.TemporaryDirectory() as td:
            pcb_p = Path(td) / 'k10.kicad_pcb'
            pcb_p.write_text(pcb_k10, encoding='utf-8')
            board = CC.load_kicad_board_model(pcb_p, allow_refill=False)
            self.assertEqual(board['cu_layers'], ['F.Cu', 'In1.Cu', 'In2.Cu', 'B.Cu'])
            res = CC.solve_case(
                board,
                {'name': 'K10_3V3', 'net': '3V3', 'ref': 'J1.1', 'terminals': {'U1.1': -0.5}},
                [1, 1, 1, 1], res_mm=0.1,
            )
            self.assertGreater(res['drop_mv'], 1.0)

    def test_row_of_same_net_plated_vias_preserves_drilled_voids_and_increases_neck_density(self):
        # Codex PR #69 P2-1 回归：单层 4 mm 宽铺铜带被一列 3 颗同网大镀铜过孔（钻孔 1.0 mm）截去 75% 截面宽度（另一层无并联铜皮）时，
        # 镀铜过孔内部钻孔空腔必须被挖空而不充当平面实心铜，使孔间窄筋压降与峰值线电流密度显著上升
        bar_solid = '''(zone (net 1) (net_name "VPWR") (layer "F.Cu")
          (filled_polygon (layer "F.Cu") (pts (xy -1 -2.0) (xy 21 -2.0) (xy 21 2.0) (xy -1 2.0)))
        )'''
        vias_fence = bar_solid + '''
        (via (at 10.0 -1.3) (size 1.2) (drill 1.0) (layers "F.Cu" "B.Cu") (net 1))
        (via (at 10.0  0.0) (size 1.2) (drill 1.0) (layers "F.Cu" "B.Cu") (net 1))
        (via (at 10.0  1.3) (size 1.2) (drill 1.0) (layers "F.Cu" "B.Cu") (net 1))
        '''
        with tempfile.TemporaryDirectory() as td:
            p_solid = Path(td) / 'solid.kicad_pcb'
            p_holes = Path(td) / 'holes.kicad_pcb'
            p_solid.write_text(build_synthetic_pcb(bar_solid), encoding='utf-8')
            p_holes.write_text(build_synthetic_pcb(vias_fence), encoding='utf-8')
            b_solid = CC.load_kicad_board_model(p_solid, allow_refill=False)
            b_holes = CC.load_kicad_board_model(p_holes, allow_refill=False)
            case = {'name': 'FENCE', 'net': 'VPWR', 'ref': 'J1.1', 'terminals': {'J2.1': -12.0}}
            r_solid = CC.solve_case(b_solid, case, [1.0, 1.0], res_mm=0.1)
            r_holes = CC.solve_case(b_holes, case, [1.0, 1.0], res_mm=0.1)
            self.assertGreater(r_holes['drop_mv'], r_solid['drop_mv'] * 1.08)
            self.assertGreater(r_holes['max_a_per_mm'], r_solid['max_a_per_mm'] * 1.8)

    def test_duplicate_pad_numbers_in_footprint_require_every_physical_pad_connected(self):
        # Codex PR #69 P2-2 回归：同一封装内含多个同名物理焊盘（如两个 pad "1" 并联）时，
        # 若仅布通其中一个而另一个悬空，必须报不连通错误阻断，全部布通后方可求解
        one_routed = '''
        (footprint "Test:DUAL_PAD1" (layer "F.Cu") (at 12 0)
          (property "Reference" "Q1" (at 0 0 0) (layer "F.SilkS"))
          (pad "1" smd rect (at 0 -1.5) (size 1.0 1.0) (layers "F.Cu") (net 1 "VPWR"))
          (pad "1" smd rect (at 0  1.5) (size 1.0 1.0) (layers "F.Cu") (net 1 "VPWR"))
        )
        (segment (start 0 0) (end 12 -1.5) (width 1.0) (layer "F.Cu") (net 1))
        '''
        both_routed = one_routed + '(segment (start 0 0) (end 12 1.5) (width 1.0) (layer "F.Cu") (net 1))'
        with tempfile.TemporaryDirectory() as td:
            p_half = Path(td) / 'half.kicad_pcb'
            p_full = Path(td) / 'full.kicad_pcb'
            p_half.write_text(build_synthetic_pcb(one_routed), encoding='utf-8')
            p_full.write_text(build_synthetic_pcb(both_routed), encoding='utf-8')
            b_half = CC.load_kicad_board_model(p_half, allow_refill=False)
            b_full = CC.load_kicad_board_model(p_full, allow_refill=False)
            case = {'name': 'Q1_1', 'net': 'VPWR', 'ref': 'J1.1', 'terminals': {'Q1.1': -4.0}}
            with self.assertRaises(RuntimeError):
                CC.solve_case(b_half, case, [1.0, 1.0], res_mm=0.1)
            r_ok = CC.solve_case(b_full, case, [1.0, 1.0], res_mm=0.1)
            self.assertEqual(r_ok['current_a'], 4.0)

    def test_disconnected_multi_pad_reference_terminal_fails_closed(self):
        # Codex PR #69 二审 P2 回归：当参考端 ref 包含多个物理焊盘（同名多焊盘或空格分组焊盘）且其中一个物理焊盘处于悬空孤岛时，
        # 严禁从整组 ref_sel 同时播种掩盖参考端内部断路（避免负载只连到悬空参考孤岛被假钳位为零电位放行）
        split_ref = '''
        (footprint "Test:DUAL_REF" (layer "F.Cu") (at 5 0)
          (property "Reference" "J_IN" (at 0 0 0) (layer "F.SilkS"))
          (pad "1" smd rect (at 0 -2.0) (size 1.0 1.0) (layers "F.Cu") (net 1 "VPWR"))
          (pad "1" smd rect (at 0  2.0) (size 1.0 1.0) (layers "F.Cu") (net 1 "VPWR"))
        )
        (segment (start 5 2.0) (end 20 0) (width 1.0) (layer "F.Cu") (net 1))
        '''
        joined_ref = split_ref + '(segment (start 5 -2.0) (end 5 2.0) (width 1.0) (layer "F.Cu") (net 1))'
        with tempfile.TemporaryDirectory() as td:
            p_split = Path(td) / 'split_ref.kicad_pcb'
            p_join = Path(td) / 'join_ref.kicad_pcb'
            p_split.write_text(build_synthetic_pcb(split_ref), encoding='utf-8')
            p_join.write_text(build_synthetic_pcb(joined_ref), encoding='utf-8')
            b_split = CC.load_kicad_board_model(p_split, allow_refill=False)
            b_join = CC.load_kicad_board_model(p_join, allow_refill=False)
            case = {'name': 'REF_CHK', 'net': 'VPWR', 'ref': 'J_IN.1', 'terminals': {'J2.1': -5.0}}
            with self.assertRaises(RuntimeError):
                CC.solve_case(b_split, case, [1.0, 1.0], res_mm=0.1)
            r_ok = CC.solve_case(b_join, case, [1.0, 1.0], res_mm=0.1)
            self.assertEqual(r_ok['current_a'], 5.0)

    def test_custom_pad_non_polygon_primitives_line_arc_circle_conduct_to_far_end(self):
        # Codex PR #69 三审 P2 回归：自定义焊盘 (pad ... custom (primitives (gr_line ...) (gr_arc ...) (gr_circle ...)))
        # 的非多边形铜图元必须完整栅格化（例如 1 mm 锚点通过 10 mm gr_line + gr_circle 延伸到 x=10 mm 接外部走线），未知图元须失败闭合
        custom_ok = '''
        (footprint "Test:CUSTOM_SHUNT" (layer "F.Cu") (at 5 0)
          (property "Reference" "SH1" (at 0 0 0) (layer "F.SilkS"))
          (pad "1" smd custom (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 1 "VPWR")
            (options (clearance outline) (anchor circle))
            (primitives
              (gr_line (start 0 0) (end 8.0 0) (width 1.2))
              (gr_arc (start 8.0 0) (mid 9.0 0.4) (end 10.0 0) (width 1.2))
              (gr_circle (center 10.0 0) (end 10.8 0) (width 0.1) (fill yes))
            )
          )
        )
        (segment (start 0 0) (end 5 0) (width 1.2) (layer "F.Cu") (net 1))
        (segment (start 15 0) (end 20 0) (width 1.2) (layer "F.Cu") (net 1))
        '''
        custom_bad = custom_ok.replace('(gr_circle (center 10.0 0) (end 10.8 0) (width 0.1) (fill yes))',
                                       '(gr_curve (pts (xy 0 0) (xy 1 1) (xy 2 0) (xy 3 0)) (width 0.5))')
        with tempfile.TemporaryDirectory() as td:
            p_ok = Path(td) / 'cust_ok.kicad_pcb'
            p_bad = Path(td) / 'cust_bad.kicad_pcb'
            p_ok.write_text(build_synthetic_pcb(custom_ok), encoding='utf-8')
            p_bad.write_text(build_synthetic_pcb(custom_bad), encoding='utf-8')
            b_ok = CC.load_kicad_board_model(p_ok, allow_refill=False)
            case = {'name': 'CUST', 'net': 'VPWR', 'ref': 'J1.1', 'terminals': {'J2.1': -6.0}}
            res = CC.solve_case(b_ok, case, [1.0, 1.0], res_mm=0.1)
            self.assertGreater(res['drop_mv'], 10.0)

            b_bad = CC.load_kicad_board_model(p_bad, allow_refill=False)
            with self.assertRaises(ValueError):
                CC.solve_case(b_bad, case, [1.0, 1.0], res_mm=0.1)

    def test_edge_cuts_arc_extrema_and_trapezoid_pad_tapered_geometry(self):
        # Codex PR #69 四审 P2 回归：
        # 1) Edge.Cuts 圆弧在 start/mid/end 之间达到极值 y=10 mm 时，包围盒必须包含真实圆弧极值，不裁剪贴弧端子与走线；
        # 2) trapezoid 梯形焊盘 (size 4.0 2.0) (rect_delta 0.0 2.0) 底边宽 6.0 mm（x=±3.0, y=+1.0）、顶边宽 2.0 mm（x=±1.0, y=-1.0），
        #    接在宽底角 (x=+2.8, y=+0.9) 的走线必须导通，而接在窄顶外侧空白角 (x=+2.8, y=-0.9) 的孤立焊盘必须保持断开不误短路
        pcb_arc_trap = '''(kicad_pcb (version 20240108) (generator "test")
          (general (thickness 1.6))
          (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
          (net 0 "") (net 1 "VPWR")
          (gr_arc (start 5.0 -8.660254) (mid 10.0 0.0) (end -5.0 8.660254) (layer "Edge.Cuts") (width 0.1))
          (gr_line (start -5.0 8.660254) (end -5.0 -8.660254) (layer "Edge.Cuts") (width 0.1))
          (gr_line (start -5.0 -8.660254) (end 5.0 -8.660254) (layer "Edge.Cuts") (width 0.1))
          (footprint "T:TRAP" (layer "F.Cu") (at 0 0 0)
            (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS"))
            (pad "1" smd trapezoid (at 0 0 0) (size 4.0 2.0) (rect_delta 0.0 2.0) (layers "F.Cu") (net 1 "VPWR"))
          )
          (footprint "T:WIDE_END" (layer "F.Cu") (at 0 9.6 0)
            (property "Reference" "J_ARC" (at 0 0 0) (layer "F.SilkS"))
            (pad "1" smd rect (at 0 0 0) (size 0.6 0.6) (layers "F.Cu") (net 1 "VPWR"))
          )
          (footprint "T:EMPTY_CORNER" (layer "F.Cu") (at 2.8 -0.9 0)
            (property "Reference" "J_MISS" (at 0 0 0) (layer "F.SilkS"))
            (pad "1" smd rect (at 0 0 0) (size 0.3 0.3) (layers "F.Cu") (net 1 "VPWR"))
          )
          (segment (start 2.8 0.9) (end 2.8 9.6) (width 0.4) (layer "F.Cu") (net 1))
          (segment (start 2.8 9.6) (end 0.0 9.6) (width 0.4) (layer "F.Cu") (net 1))
        )'''
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'arc_trap.kicad_pcb'
            p.write_text(pcb_arc_trap, encoding='utf-8')
            board = CC.load_kicad_board_model(p, allow_refill=False)
            self.assertGreaterEqual(board['bbox'][3], 9.95)
            res = CC.solve_case(
                board,
                {'name': 'TRAP_WIDE', 'net': 'VPWR', 'ref': 'U1.1', 'terminals': {'J_ARC.1': -2.0}},
                [1.0, 1.0], res_mm=0.1,
            )
            self.assertGreater(res['drop_mv'], 5.0)
            # 梯形窄顶外侧空白角 (2.8, -0.9) 绝不应被假矩形填充搭通
            with self.assertRaises(RuntimeError):
                CC.solve_case(
                    board,
                    {'name': 'TRAP_NARROW_GAP', 'net': 'VPWR', 'ref': 'U1.1', 'terminals': {'J_MISS.1': -1.0}},
                    [1.0, 1.0], res_mm=0.1,
                )

    def test_large_board_with_many_vias_uses_cropped_slices(self):
        # Codex PR #69 五审 P2 回归：200×200 mm 大板上分布 1,200 颗异网/同网过孔时，
        # 钻孔空腔与端子掩码均按局部包围盒窗口/稀疏坐标存储，不分配千份整板 (ny, nx) 布尔数组
        vias_sexp = []
        for idx in range(1200):
            vx = 2.0 + (idx % 60) * 3.0
            vy = 2.0 + (idx // 60) * 9.0
            vnet = 1 if (idx % 10 == 0) else 2
            vias_sexp.append(f'(via (at {vx:.2f} {vy:.2f}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net {vnet}))')
        large_pcb = f'''(kicad_pcb (version 20240108) (generator "test")
          (general (thickness 1.6))
          (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
          (net 0 "") (net 1 "VPWR") (net 2 "GND")
          (gr_rect (start 0 0) (end 200 200) (layer "Edge.Cuts") (width 0.1))
          (footprint "T:P" (layer "F.Cu") (at 1 10 0)
            (property "Reference" "J1" (at 0 0 0) (layer "F.SilkS"))
            (pad "1" smd rect (at 0 0 0) (size 2.0 2.0) (layers "F.Cu") (net 1 "VPWR"))
          )
          (footprint "T:P" (layer "F.Cu") (at 31 10 0)
            (property "Reference" "J2" (at 0 0 0) (layer "F.SilkS"))
            (pad "1" smd rect (at 0 0 0) (size 2.0 2.0) (layers "F.Cu") (net 1 "VPWR"))
          )
          (segment (start 1 10) (end 31 10) (width 2.0) (layer "F.Cu") (net 1))
          {' '.join(vias_sexp)}
        )'''
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'large_vias.kicad_pcb'
            p.write_text(large_pcb, encoding='utf-8')
            board = CC.load_kicad_board_model(p, allow_refill=False)
            res = CC.solve_case(
                board,
                {'name': 'LARGE_200MM', 'net': 'VPWR', 'ref': 'J1.1', 'terminals': {'J2.1': -5.0}},
                [1.0, 1.0], res_mm=0.1,
            )
            # 有效长度约 28 mm、宽 2.0 mm（约 14 方块 × 0.493 mΩ/sq × 5 A ≈ 34.5 mV + 焊盘扩散电阻 ≈ 35.6 mV）
            self.assertAlmostEqual(res['drop_mv'], 35.6, delta=4.0)

    def test_grouped_terminal_worst_drop_not_masked_by_group_average(self):
        # Codex PR #69 六审 P2 回归：并联分组端子 "J3.1 J3.2" 经不对称阻抗走线（J3.1 宽 2.0 mm、J3.2 细 0.4 mm）时，
        # drop_mv 必须按更差物理焊盘 J3.2 的压降报告，不被组平均压降掩盖
        asym = '''
        (footprint "Test:CONN2" (layer "F.Cu") (at 20 0)
          (property "Reference" "J3" (at 0 0 0) (layer "F.SilkS"))
          (pad "1" smd rect (at 0 -4) (size 2.0 2.0) (layers "F.Cu") (net 1 "VPWR"))
          (pad "2" smd rect (at 0 4) (size 2.0 2.0) (layers "F.Cu") (net 1 "VPWR"))
        )
        (segment (start 0 0) (end 0 -4) (width 2.0) (layer "F.Cu") (net 1))
        (segment (start 0 -4) (end 20 -4) (width 2.0) (layer "F.Cu") (net 1))
        (segment (start 0 0) (end 0 4) (width 0.4) (layer "F.Cu") (net 1))
        (segment (start 0 4) (end 20 4) (width 0.4) (layer "F.Cu") (net 1))
        '''
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'asym_grp.kicad_pcb'
            p.write_text(build_synthetic_pcb(asym), encoding='utf-8')
            board = CC.load_kicad_board_model(p, allow_refill=False)
            res = CC.solve_case(
                board,
                {'name': 'ASYM_GRP', 'net': 'VPWR', 'ref': 'J1.1', 'terminals': {'J3.1 J3.2': -10.0}},
                [1.0, 1.0], res_mm=0.1,
            )
            avg_mv = abs(res['terminal_volts_mv']['J3.1 J3.2'])
            pad2_mv = abs(res['pad_volts_mv']['J3.2'])
            self.assertGreater(pad2_mv, avg_mv + 20.0)
            self.assertGreaterEqual(res['drop_mv'], pad2_mv - 0.01)


if __name__ == '__main__':
    unittest.main()
