#!/usr/bin/env python3
"""gerber_netlist_check.py 正反例自检（含必红故障注入：100 nm 铜丝短接、20 um 负片细缝割断铺铜/走线、过孔误入 NPTH、原理图换脚未重导、跳线 Net-Tie 局部性与空包阻断）。"""
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gerber_netlist_check as G


def _mm_coord(v_mm):
    return f'{int(round(v_mm * 1_000_000))}'


def make_gerber_header(layer_fn='Copper,L1,Top'):
    return '\n'.join([
        f'%TF.FileFunction,{layer_fn}*%',
        '%TF.FilePolarity,Positive*%',
        '%FSLAX46Y46*%',
        '%MOMM*%',
        '%LPD*%',
        '%AMRoundRect*',
        '0 Rounded rect*',
        '4,1,4,$2,$3,$4,$5,$6,$7,$8,$9,$2,$3,0*',
        '1,1,$1+$1,$2,$3*',
        '1,1,$1+$1,$4,$5*',
        '1,1,$1+$1,$6,$7*',
        '1,1,$1+$1,$8,$9*',
        '20,1,$1+$1,$2,$3,$4,$5,0*',
        '20,1,$1+$1,$4,$5,$6,$7,0*',
        '20,1,$1+$1,$6,$7,$8,$9,0*',
        '20,1,$1+$1,$8,$9,$2,$3,0*%',
        '%ADD10C,0.600000*%',
        '%ADD11C,0.250000*%',
        '%ADD12C,0.000100*%',  # 100 nm 极细铜丝孔径（小于任何常规栅格步长）
        '%ADD13RoundRect,0.050000X-0.250000X-0.200000X0.250000X-0.200000X0.250000X0.200000X-0.250000X0.200000*%',
        'G01*',
    ]) + '\n'


def flash_pad(ap, x_mm, y_mm, part='', pin='', net=''):
    lines = [f'D{ap}*']
    if part and pin:
        lines.append(f'%TO.P,{part},{pin}*%')
    elif part:
        lines.append(f'%TO.C,{part}*%')
    if net:
        lines.append(f'%TO.N,{net}*%')
    lines.append(f'X{_mm_coord(x_mm)}Y{_mm_coord(y_mm)}D03*')
    if part or pin or net:
        lines.append('%TD*%')
    return '\n'.join(lines) + '\n'


def draw_track(ap, x0, y0, x1, y1, part='', net=''):
    lines = [f'D{ap}*']
    if part:
        lines.append(f'%TO.C,{part}*%')
    if net:
        lines.append(f'%TO.N,{net}*%')
    lines.append(f'X{_mm_coord(x0)}Y{_mm_coord(y0)}D02*')
    lines.append(f'X{_mm_coord(x1)}Y{_mm_coord(y1)}D01*')
    if part or net:
        lines.append('%TD*%')
    return '\n'.join(lines) + '\n'


def draw_region(pts_mm, dark=True, part='', net=''):
    lines = ['%LPD*%' if dark else '%LPC*%']
    if part:
        lines.append(f'%TO.C,{part}*%')
    if net:
        lines.append(f'%TO.N,{net}*%')
    lines.append('G36*')
    x0, y0 = pts_mm[0]
    lines.append(f'X{_mm_coord(x0)}Y{_mm_coord(y0)}D02*')
    for px, py in pts_mm[1:]:
        lines.append(f'X{_mm_coord(px)}Y{_mm_coord(py)}D01*')
    lines.append(f'X{_mm_coord(x0)}Y{_mm_coord(y0)}D01*')
    lines.append('G37*')
    if not dark:
        lines.append('%LPD*%')
    if part or net:
        lines.append('%TD*%')
    return '\n'.join(lines) + '\n'


def make_excellon(holes, plated=True, span=None):
    fn_kind = 'Plated' if plated else 'NonPlated'
    kind_tag = 'PTH' if plated else 'NPTH'
    span_s = f'{span[0]},{span[1]}' if span else '1,4'
    lines = [
        'M48',
        f'; #@! TF.FileFunction,{fn_kind},{span_s},{kind_tag}',
        'METRIC,TZ',
        'FMAT,2',
    ]
    dias = sorted({round(h[2], 4) for h in holes})
    tmap = {}
    for idx, d in enumerate(dias, 1):
        tmap[d] = idx
        lines.append(f'T{idx}C{d:.4f}')
    lines.append('%')
    lines.append('G90')
    lines.append('G05')
    for hx, hy, hd in holes:
        tid = tmap[round(hd, 4)]
        lines.append(f'T{tid}')
        lines.append(f'X{hx:.4f}Y{hy:.4f}')
    lines.append('M30')
    return '\n'.join(lines) + '\n'


def build_base_4layer_files(sliver_short=False, speck_short=False, lpc_pour_cut=False,
                            lpc_track_cut=False, via_in_npth=False, add_jumper=False,
                            short_after_jumper=False):
    """生成 4 层基准测试板：
    - VCC: R1.1 (0, 0) Top -> 顶层走线 -> U1.1 (4, 0) Top
    - SIG1: R1.2 (0, 1.5) Top -> 顶层过孔盘 (2, 1.5) -> PTH 过孔 (2, 1.5) -> 底层走线 -> U1.2 (4, 1.5) Bot
    - GND: C1.1 (0, 4) Top 与 U1.3 (4, 4) Top 由顶层 G36 铺铜区域 (x in [-0.5, 4.5], y in [3.2, 4.8]) 连通；
           另经 PTH 过孔 (2, 4) 连到 L2 内电层铺铜
    """
    top = [make_gerber_header('Copper,L1,Top')]
    # 焊盘（含 RoundRect 宏验证）
    top.append(flash_pad(13, 0.0, 0.0, 'R1', '1', 'VCC'))
    top.append(flash_pad(13, 4.0, 0.0, 'U1', '1', 'VCC'))
    top.append(flash_pad(10, 0.0, 1.5, 'R1', '2', 'SIG1'))
    top.append(flash_pad(10, 2.0, 1.5, '', '', 'SIG1'))  # 过孔焊盘
    top.append(flash_pad(10, 0.0, 4.0, 'C1', '1', 'GND'))
    top.append(flash_pad(10, 4.0, 4.0, 'U1', '3', 'GND'))
    # VCC 顶层走线
    top.append(draw_track(11, 0.0, 0.0, 4.0, 0.0, net='VCC'))
    # SIG1 顶层到过孔走线
    top.append(draw_track(11, 0.0, 1.5, 2.0, 1.5, net='SIG1'))
    # GND 顶层凹形铺铜（带中间避空凹槽）
    top.append(draw_region([(-0.5, 3.2), (4.5, 3.2), (4.5, 4.8), (2.6, 4.8),
                            (2.6, 3.6), (1.4, 3.6), (1.4, 4.8), (-0.5, 4.8)], dark=True, net='GND'))
    top.append(flash_pad(10, 2.0, 3.4, '', '', 'GND'))

    if add_jumper:
        # JP1 连接 SIG1 与 AUX：JP1.1 [SIG1] @ (0, 2.4)，JP1.2 [AUX] @ (1.0, 2.4)，由 JP1 自身无引脚铜皮桥接
        top.append(flash_pad(10, 0.0, 2.4, 'JP1', '1', 'SIG1'))
        top.append(flash_pad(10, 1.0, 2.4, 'JP1', '2', 'AUX'))
        top.append(flash_pad(10, 3.0, 2.4, 'TP1', '1', 'AUX'))
        top.append(draw_track(11, 0.0, 1.5, 0.0, 2.4, net='SIG1'))
        top.append(draw_track(11, 1.0, 2.4, 3.0, 2.4, net='AUX'))
        top.append(draw_track(11, 0.0, 2.4, 1.0, 2.4, part='JP1'))
        if short_after_jumper:
            # AUX 在板外别处误短接到 GND
            top.append(draw_track(11, 3.0, 2.4, 3.5, 3.4, net='AUX'))

    if sliver_short:
        # 100 nm 极细铜丝将 R1.2 [SIG1] 短接到 VCC 走线
        top.append(draw_track(12, 0.0, 1.5, 0.0, 0.0))
    if speck_short:
        # 240 x 50 um 微小铜斑桥接 VCC (y=0) 与额外近邻测试盘
        top.append(draw_region([(1.8, -0.05), (2.2, -0.05), (2.2, 1.55), (1.8, 1.55)], dark=True))
    if lpc_pour_cut:
        # 20 um 负片细缝彻底切断 GND 顶层铺铜（且阻断过孔）
        top.append(draw_region([(0.99, 3.1), (1.01, 3.1), (1.01, 4.9), (0.99, 4.9)], dark=False))
    if lpc_track_cut:
        # 20 um 负片细缝切断 VCC 顶层走线（测 Prim::Clip）
        top.append(draw_region([(1.99, -0.5), (2.01, -0.5), (2.01, 0.5), (1.99, 0.5)], dark=False))
    top.append('M02*\n')

    in1 = [
        make_gerber_header('Copper,L2,Inr'),
        draw_region([(-0.5, 3.1), (4.5, 3.1), (4.5, 4.9), (-0.5, 4.9)], dark=True, net='GND'),
    ]
    if lpc_pour_cut:
        in1.append(draw_region([(0.99, 3.0), (1.01, 3.0), (1.01, 5.0), (0.99, 5.0)], dark=False))
    in1.append('M02*\n')

    in2 = [
        make_gerber_header('Copper,L3,Inr'),
        flash_pad(10, 2.0, 1.5, '', '', 'SIG1'),
        'M02*\n',
    ]

    bot = [
        make_gerber_header('Copper,L4,Bot'),
        flash_pad(10, 2.0, 1.5, '', '', 'SIG1'),
        flash_pad(10, 4.0, 1.5, 'U1', '2', 'SIG1'),
        draw_track(11, 2.0, 1.5, 4.0, 1.5, net='SIG1'),
        'M02*\n',
    ]

    pth_holes = [(2.0, 3.4, 0.3)]
    npth_holes = [(-1.0, -1.0, 1.0)]
    if via_in_npth:
        npth_holes.append((2.0, 1.5, 0.3))
    else:
        pth_holes.append((2.0, 1.5, 0.3))

    return {
        'board-F_Cu.gtl': ''.join(top),
        'board-In1_Cu.g1': ''.join(in1),
        'board-In2_Cu.g2': ''.join(in2),
        'board-B_Cu.gbl': ''.join(bot),
        'board-PTH.drl': make_excellon(pth_holes, plated=True, span=(1, 4)),
        'board-NPTH.drl': make_excellon(npth_holes, plated=False, span=(1, 4)),
    }


def write_zip(tmpdir, files):
    Path(tmpdir).mkdir(parents=True, exist_ok=True)
    zp = Path(tmpdir) / 'fab.zip'
    with zipfile.ZipFile(zp, 'w') as z:
        for k, v in files.items():
            z.writestr(k, v)
    return zp


class GerberNetlistIsoTest(unittest.TestCase):
    def test_clean_4layer_certified_and_cli_exit_0(self):
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, build_base_4layer_files())
            rep = G.check_gerber_iso(zp, audit=True)
            self.assertEqual(rep['verdict'], 'CERTIFIED', G.format_report(rep))
            self.assertTrue(rep['forest_ok'])
            self.assertTrue(rep['audited'])
            self.assertEqual(len(rep['shorts']), 0)
            self.assertEqual(len(rep['opens']), 0)
            res = subprocess.run([sys.executable, '-B', G.__file__, str(zp), '--audit'],
                                 capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn('CERTIFIED', res.stdout)

    def test_100nm_sliver_short_must_fail(self):
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, build_base_4layer_files(sliver_short=True))
            rep = G.check_gerber_iso(zp, audit=True)
            self.assertEqual(rep['verdict'], 'FAILED')
            self.assertEqual(len(rep['shorts']), 1)
            self.assertTrue(rep['shorts'][0]['checked'])
            self.assertEqual({rep['shorts'][0]['net_a'], rep['shorts'][0]['net_b']}, {'VCC', 'SIG1'})

    def test_region_speck_short_must_fail(self):
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, build_base_4layer_files(speck_short=True))
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED')
            self.assertGreaterEqual(len(rep['shorts']), 1)
            self.assertTrue(all(s['checked'] for s in rep['shorts']))

    def test_20um_lpc_hairline_cut_on_pour_and_track_must_fail(self):
        with tempfile.TemporaryDirectory() as td:
            zp_pour = write_zip(td, build_base_4layer_files(lpc_pour_cut=True))
            rep_p = G.check_gerber_iso(zp_pour, audit=True)
            self.assertEqual(rep_p['verdict'], 'FAILED')
            self.assertEqual([o['net'] for o in rep_p['opens']], ['GND'])

        with tempfile.TemporaryDirectory() as td:
            zp_trk = write_zip(td, build_base_4layer_files(lpc_track_cut=True))
            rep_t = G.check_gerber_iso(zp_trk, audit=True)
            self.assertEqual(rep_t['verdict'], 'FAILED')
            self.assertEqual([o['net'] for o in rep_t['opens']], ['VCC'])

    def test_via_in_npth_drill_file_must_fail_open(self):
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, build_base_4layer_files(via_in_npth=True))
            rep = G.check_gerber_iso(zp, audit=True)
            self.assertEqual(rep['verdict'], 'FAILED')
            self.assertEqual([o['net'] for o in rep['opens']], ['SIG1'])

    def test_schematic_netlist_pin_swap_vs_stale_gerber_must_fail(self):
        kicad_net = """(export (version "E")
          (nets
            (net (code "1") (name "VCC") (node (ref "R1") (pin "1")) (node (ref "U1") (pin "3")))
            (net (code "2") (name "SIG1") (node (ref "R1") (pin "2")) (node (ref "U1") (pin "2")))
            (net (code "3") (name "GND") (node (ref "C1") (pin "1")) (node (ref "U1") (pin "1")))
          ))"""
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, build_base_4layer_files())
            np = Path(td) / 'sch.net'
            np.write_text(kicad_net, encoding='utf-8')
            rep = G.check_gerber_iso(zp, netlist_path=np)
            self.assertEqual(rep['verdict'], 'FAILED')
            self.assertGreaterEqual(len(rep['shorts']), 2)
            self.assertGreaterEqual(len(rep['opens']), 2)

    def test_local_net_tie_passes_but_external_short_still_fails(self):
        with tempfile.TemporaryDirectory() as td:
            zp_ok = write_zip(td, build_base_4layer_files(add_jumper=True, short_after_jumper=False))
            rep_ok = G.check_gerber_iso(zp_ok, audit=True)
            self.assertEqual(rep_ok['verdict'], 'CERTIFIED', G.format_report(rep_ok))
            self.assertEqual(len(rep_ok['ties']), 1)
            self.assertIn('JP1', rep_ok['ties'][0])

        with tempfile.TemporaryDirectory() as td:
            zp_bad = write_zip(td, build_base_4layer_files(add_jumper=True, short_after_jumper=True))
            rep_bad = G.check_gerber_iso(zp_bad, audit=True)
            self.assertEqual(rep_bad['verdict'], 'FAILED')
            self.assertGreaterEqual(len(rep_bad['shorts']), 1)

    def test_non_x2_gerber_fails_closed_without_d356_and_passes_with_d356(self):
        raw = build_base_4layer_files()
        stripped = {k: '\n'.join(ln for ln in v.splitlines() if not ln.startswith(('%TO.', '%TD'))) + '\n'
                    for k, v in raw.items()}
        # 构造含 6 字符位号截断（V4_C101/V4_C102 同被截为 V4_C10）与 P NNAME 长网名别名的 IPC-D-356A
        def c01mil(mm_v):
            v = int(round(mm_v / 0.00254))
            return f'{"+" if v >= 0 else "-"}{abs(v):06d}'

        d356_lines = [
            'P  CODE 00',
            'P  UNITS CUST 0',
            'P  NNAME0         LONG_SIG1_BUS_NET',
            f'327VCC              V4_C10-1          A01X{c01mil(0.0)}Y{c01mil(0.0)}X0100Y0100R000S2',
            f'327VCC              U1    -1          A01X{c01mil(4.0)}Y{c01mil(0.0)}X0100Y0100R000S2',
            f'327NNAME0           V4_C10-2          A01X{c01mil(0.0)}Y{c01mil(1.5)}X0100Y0100R000S2',
            f'327NNAME0           U1    -2          A04X{c01mil(4.0)}Y{c01mil(1.5)}X0100Y0100R000S1',
            f'327GND              C1    -1          A01X{c01mil(0.0)}Y{c01mil(4.0)}X0100Y0100R000S2',
            f'327GND              U1    -3          A01X{c01mil(4.0)}Y{c01mil(4.0)}X0100Y0100R000S2',
            '999',
        ]
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, stripped)
            rep_no_d356 = G.check_gerber_iso(zp)
            self.assertEqual(rep_no_d356['verdict'], 'FAILED')
            self.assertEqual(rep_no_d356['pads'], 0)

            dp = Path(td) / 'board.d356'
            dp.write_text('\n'.join(d356_lines) + '\n', encoding='utf-8')
            rep_d356 = G.check_gerber_iso(zp, d356_path=dp, audit=True)
            self.assertEqual(rep_d356['verdict'], 'CERTIFIED', G.format_report(rep_d356))
            self.assertEqual(rep_d356['pads'], 6)
            self.assertEqual(rep_d356['nets_expected'], 3)

    def test_unexpanded_step_repeat_or_unknown_macro_fails_closed_inconclusive(self):
        files = build_base_4layer_files()
        files['board-F_Cu.gtl'] = files['board-F_Cu.gtl'].replace('G01*\n', 'G01*\n%SRX2Y1I5.0J0*%\n%SR*%\n', 1)
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, files)
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'INCONCLUSIVE')
            self.assertTrue(any('SR' in u for u in rep['undecided']))
            res = subprocess.run([sys.executable, '-B', G.__file__, str(zp)],
                                 capture_output=True, text=True)
            self.assertEqual(res.returncode, 1)

    def test_ls_scale_and_unknown_extended_commands_caught(self):
        # Codex P1 复现：%LS2*% 将两个间距 0.8 mm 的 0.6 mm 圆焊盘放大为 1.2 mm 导致实际短路，必须检出 SHORT
        files = build_base_4layer_files()
        extra = (
            '%LS2.0*%\n'
            + flash_pad(10, 10.0, 10.0, 'TP_A', '1', 'VCC')
            + flash_pad(10, 10.8, 10.0, 'TP_B', '1', 'GND')
            + '%LS1.0*%\n'
            + draw_track(11, 4.0, 0.0, 10.0, 10.0, net='VCC')
            + draw_track(11, 4.0, 4.0, 10.8, 10.0, net='GND')
        )
        files['board-F_Cu.gtl'] = files['board-F_Cu.gtl'].replace('M02*\n', extra + 'M02*\n')
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, files)
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertGreaterEqual(len(rep['shorts']), 1)

        # 未支持的旧版镜像/缩放扩展指令（如 %SF*% / %MI*%）必须失败闭合为 INCONCLUSIVE
        files_sf = build_base_4layer_files()
        files_sf['board-F_Cu.gtl'] = files_sf['board-F_Cu.gtl'].replace('G01*\n', 'G01*\n%SFA2.0B2.0*%\n', 1)
        with tempfile.TemporaryDirectory() as td:
            zp_sf = write_zip(td, files_sf)
            rep_sf = G.check_gerber_iso(zp_sf)
            self.assertEqual(rep_sf['verdict'], 'INCONCLUSIVE')
            self.assertTrue(any('SF' in u for u in rep_sf['undecided']))

    def test_npth_drill_cutting_through_trace_must_fail_open(self):
        # Codex P1 复现：0.5 mm NPTH 非镀孔在 (2.0, 0.0) 钻断 0.25 mm 宽的顶层 VCC 走线，必须报 OPEN
        files = build_base_4layer_files()
        files['board-NPTH.drl'] = make_excellon([(2.0, 0.0, 0.5)], plated=False, span=(1, 4))
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, files)
            rep = G.check_gerber_iso(zp, audit=True)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual([o['net'] for o in rep['opens']], ['VCC'])

    def test_arc_trace_short_and_clean_arc_bounded(self):
        # Codex P1 复现：半径 10 mm、线宽 0.01 mm 的半圆弧走线与位于真实圆弧 85 度处的异网微焊盘短接，不得漏判为 CERTIFIED
        import math as _m
        r = 10.0
        px = r * _m.cos(_m.radians(85.0))
        py = r * _m.sin(_m.radians(85.0))
        top_short = ''.join([
            make_gerber_header('Copper,L1,Top'),
            '%ADD20C,0.010000*%\n',
            flash_pad(10, 10.0, 0.0, 'R1', '1', 'ARC_NET'),
            flash_pad(10, -10.0, 0.0, 'R1', '2', 'ARC_NET'),
            'D20*\nG75*\n',
            f'X{_mm_coord(10.0)}Y{_mm_coord(0.0)}D02*\n',
            f'G03X{_mm_coord(-10.0)}Y{_mm_coord(0.0)}I{_mm_coord(-10.0)}J0D01*\n',
            'G01*\n',
            flash_pad(20, px, py, 'TP_S', '1', 'OTHER_NET'),
            'M02*\n',
        ])
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'board-F_Cu.gtl': top_short})
            rep = G.check_gerber_iso(zp)
            self.assertIn(rep['verdict'], ('FAILED', 'INCONCLUSIVE'), G.format_report(rep))
            self.assertNotEqual(rep['verdict'], 'CERTIFIED')

        # 留足净空的干净圆弧走线（MUST 与 MAY 均导通且与异网分离）应正常判 CERTIFIED
        top_clean = top_short.replace(
            flash_pad(20, px, py, 'TP_S', '1', 'OTHER_NET'),
            flash_pad(10, 0.0, 12.0, 'TP_S', '1', 'OTHER_NET'),
        )
        with tempfile.TemporaryDirectory() as td:
            zp_ok = write_zip(td, {'board-F_Cu.gtl': top_clean})
            rep_ok = G.check_gerber_iso(zp_ok, audit=True)
            self.assertEqual(rep_ok['verdict'], 'CERTIFIED', G.format_report(rep_ok))

        # G36..G37 曲线边界铺铜区域同样按弓高误差带做 MUST/MAY 夹逼：85 度弧顶贴异网微焊盘不得假绿
        curved_reg = ''.join([
            make_gerber_header('Copper,L1,Top'),
            '%ADD20C,0.010000*%\n',
            flash_pad(10, 8.0, 1.0, 'R1', '1', 'REG_NET'),
            flash_pad(10, -8.0, 1.0, 'R1', '2', 'REG_NET'),
            'G36*\nG75*\n',
            f'X{_mm_coord(10.0)}Y{_mm_coord(0.0)}D02*\n',
            f'G03X{_mm_coord(-10.0)}Y{_mm_coord(0.0)}I{_mm_coord(-10.0)}J0D01*\n',
            'G01*\n',
            f'X{_mm_coord(10.0)}Y{_mm_coord(0.0)}D01*\n',
            'G37*\n',
            flash_pad(20, px, py, 'TP_S', '1', 'OTHER_NET'),
            'M02*\n',
        ])
        with tempfile.TemporaryDirectory() as td:
            zp_reg = write_zip(td, {'board-F_Cu.gtl': curved_reg})
            rep_reg = G.check_gerber_iso(zp_reg)
            self.assertIn(rep_reg['verdict'], ('FAILED', 'INCONCLUSIVE'), G.format_report(rep_reg))

    def test_macro_clear_primitive_does_not_erase_prior_layer_copper(self):
        # Codex 二审复现：宏内 exposure=0 负片只挖除该闪光孔径自身，绝不能擦断层上此前画好的短路走线
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            '%AMSlotDisc*\n1,1,1.0,0,0*\n21,0,0.2,3.0,0,0,0*%\n',
            '%ADD25SlotDisc*%\n',
            flash_pad(10, -1.5, 1.0, 'R1', '1', 'NET_A'),
            flash_pad(10, 1.5, 1.0, 'R2', '1', 'NET_B'),
            draw_track(11, -1.5, 1.0, 1.5, 1.0),  # 真实短路在 y=1.0 mm
            flash_pad(25, 0.0, 0.0, 'TP_M', '1', 'NET_M'),  # 宏内 clear 伸到 y=1.5，但圆本体仅到 y=0.5，不得切断 y=1.0 走线
            'M02*\n',
        ])
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'board-F_Cu.gtl': top})
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual(len(rep['shorts']), 1)

    def test_standard_aperture_center_hole_preserved_on_flash(self):
        # Codex 二审复现：%ADD20C,2X1*% 中心带 1 mm 圆孔，位于 (0,0) 的 0.1 mm 焊盘悬在孔内未与 (0.9,0) 环铜导通
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            '%ADD20C,2.000000X1.000000*%\n',
            '%ADD21C,0.100000*%\n',
            'D20*\nX0Y0D03*\n',
            flash_pad(21, 0.0, 0.0, 'P1', '1', 'SIG'),
            flash_pad(21, 0.9, 0.0, 'P2', '1', 'SIG'),
            'M02*\n',
        ])
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'board-F_Cu.gtl': top})
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual([o['net'] for o in rep['opens']], ['SIG'])

    def test_obround_d01_stroke_does_not_fill_square_corners(self):
        # Codex 二审复现：2x1 mm 不等长椭圆孔径 D01 拉线不得按矩形外包围盒填充圆角外侧假判导通
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            '%ADD22O,2.000000X1.000000*%\n',
            '%ADD21C,0.100000*%\n',
            'D22*\nX0Y0D02*\n',
            f'X{_mm_coord(2.0)}Y0D01*\n',
            flash_pad(21, -0.95, 0.45, 'P1', '1', 'SIG'),
            flash_pad(21, 2.0, 0.0, 'P2', '1', 'SIG'),
            'M02*\n',
        ])
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'board-F_Cu.gtl': top})
            rep = G.check_gerber_iso(zp)
            self.assertNotEqual(rep['verdict'], 'CERTIFIED', G.format_report(rep))

    def test_d356_with_netlist_requires_full_schematic_pin_coverage(self):
        # Codex 二审复现：同时传 --d356 与 --netlist 时，D356 漏掉的原理图引脚必须记入 missing 并判 FAILED
        raw = build_base_4layer_files()
        stripped = {k: '\n'.join(ln for ln in v.splitlines() if not ln.startswith(('%TO.', '%TD'))) + '\n'
                    for k, v in raw.items()}
        partial_d356 = '\n'.join([
            'P  CODE 00',
            'P  UNITS CUST 0',
            '327VCC              R1    -1          A01X+000000Y+000000X0100Y0100R000S2',
            '999',
        ]) + '\n'
        full_net = 'VCC: R1.1 U1.1\nSIG1: R1.2 U1.2\nGND: C1.1 U1.3 MISSING.1\n'
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, stripped)
            dp = Path(td) / 'partial.d356'
            np = Path(td) / 'full.net'
            dp.write_text(partial_d356, encoding='utf-8')
            np.write_text(full_net, encoding='utf-8')
            rep = G.check_gerber_iso(zp, netlist_path=np, d356_path=dp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertIn('U1.1', rep['missing'])
            self.assertIn('MISSING.1', rep['missing'])

    def test_lpc_clear_flash_with_center_hole_preserves_clip_constraints(self):
        # Codex 三审复现：%LPC*% 闪光带中心孔孔径 %ADD20C,2X1*% 时，1 mm 孔内的走线必须保留并检出跨过孔短路
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            '%ADD21C,0.400000*%\n',
            flash_pad(21, -0.3, 0.0, 'R1', '1', 'NET_A'),
            flash_pad(21, 0.3, 0.0, 'R2', '1', 'NET_B'),
            'M02*\n',
        ])
        bot = ''.join([
            make_gerber_header('Copper,L2,Bot'),
            '%ADD20C,2.000000X1.000000*%\n',
            '%ADD22C,0.200000*%\n',
            draw_track(22, -0.8, 0.0, 0.8, 0.0),
            '%LPC*%\nD20*\nX0Y0D03*\n%LPD*%\n',
            'M02*\n',
        ])
        pth = make_excellon([(-0.3, 0.0, 0.25), (0.3, 0.0, 0.25)], plated=True, span=(1, 2))
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'b-F_Cu.gtl': top, 'b-B_Cu.gbl': bot, 'b-PTH.drl': pth})
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual(len(rep['shorts']), 1)

    def test_unlisted_manufacturing_pin_fails_closed(self):
        # Codex 三审复现：外部 --netlist 漏列制板文件中的焊盘（如 EXTRA.1）必须判 FAILED，不得放过子集假绿
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            flash_pad(10, 0.0, 0.0, 'R1', '1', 'A'),
            flash_pad(10, 1.0, 0.0, 'EXTRA', '1', 'B'),
            draw_track(11, 0.0, 0.0, 1.0, 0.0),
            'M02*\n',
        ])
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'b-F_Cu.gtl': top})
            np = Path(td) / 'sub.net'
            np.write_text('A: R1.1\n', encoding='utf-8')
            rep = G.check_gerber_iso(zp, netlist_path=np)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertIn('EXTRA.1', rep['unlisted'])

    def test_oversized_pth_drill_destroying_pads_must_fail(self):
        # Codex 三审复现：(0, 0.5) 处 2 mm 镀铜钻孔完全钻毁 (0,0) 与 (0,1) 的两颗 0.6 mm 焊盘，X2 与 --d356 均须判 FAILED
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            flash_pad(10, 0.0, 0.0, 'P1', '1', 'SIG'),
            flash_pad(10, 0.0, 1.0, 'P2', '1', 'SIG'),
            flash_pad(10, 0.0, 1.6, 'P3', '1', 'SIG'),
            'M02*\n',
        ])
        bot = make_gerber_header('Copper,L2,Bot') + 'M02*\n'
        pth = make_excellon([(0.0, 0.5, 2.0)], plated=True, span=(1, 2))
        d356 = '\n'.join([
            'P  CODE 00',
            'P  UNITS SI',
            '317SIG              P1    -1          A00X+000000Y+000000X0600Y0600R000S0',
            '317SIG              P2    -1          A00X+000000Y+001000X0600Y0600R000S0',
            '327SIG              P3    -1          A01X+000000Y+001600X0600Y0600R000S0',
            '999',
        ]) + '\n'
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'b-F_Cu.gtl': top, 'b-B_Cu.gbl': bot, 'b-PTH.drl': pth})
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual(sorted(rep['missing']), ['P1.1', 'P2.1'])
            dp = Path(td) / 'destroyed.d356'
            dp.write_text(d356, encoding='utf-8')
            rep_d356 = G.check_gerber_iso(zp, d356_path=dp)
            self.assertEqual(rep_d356['verdict'], 'FAILED', G.format_report(rep_d356))
            self.assertEqual(len(rep_d356['missing']), 2)

    def test_via_in_pad_with_larger_annular_ring_passes_while_unringed_drill_fails(self):
        # 实板 BGA 盘中孔对照：0.275 mm 贴片焊盘叠在 0.45 mm 存活过孔焊盘 + 0.30 mm 镀铜孔内时导通通过；去掉 0.45 mm 孔环必判缺焊盘 FAILED
        def build_vip(with_via_ring):
            top_parts = [
                make_gerber_header('Copper,L1,Top'),
                '%ADD30C,0.275000*%\n',
                '%ADD31C,0.450000*%\n',
                flash_pad(30, 0.0, 0.0, 'U13', 'F2', 'MCU_XL2'),
            ]
            if with_via_ring:
                top_parts.append(f'D31*\nX{_mm_coord(0.01)}Y0D03*\n')
            top_parts.append('M02*\n')
            bot = ''.join([
                make_gerber_header('Copper,L2,Bot'),
                '%ADD31C,0.450000*%\n',
                '%ADD32C,0.100000*%\n',
                f'D31*\nX{_mm_coord(0.01)}Y0D03*\n',
                draw_track(32, 0.01, 0.0, 2.0, 0.0),
                flash_pad(10, 2.0, 0.0, 'Y1', '2', 'MCU_XL2'),
                'M02*\n',
            ])
            pth = make_excellon([(0.01, 0.0, 0.30)], plated=True, span=(1, 2))
            return {'b-F_Cu.gtl': ''.join(top_parts), 'b-B_Cu.gbl': bot, 'b-PTH.drl': pth}

        with tempfile.TemporaryDirectory() as td:
            zp_ok = write_zip(Path(td) / 'ok', build_vip(with_via_ring=True))
            rep_ok = G.check_gerber_iso(zp_ok)
            self.assertEqual(rep_ok['verdict'], 'CERTIFIED', G.format_report(rep_ok))

            zp_bad = write_zip(Path(td) / 'bad', build_vip(with_via_ring=False))
            rep_bad = G.check_gerber_iso(zp_bad)
            self.assertEqual(rep_bad['verdict'], 'FAILED', G.format_report(rep_bad))
            self.assertEqual(rep_bad['missing'], ['U13.F2'])

    def test_nc_or_empty_net_pin_shorted_to_signal_must_fail(self):
        # 悬空引脚（N/C、unconnected-* 或空 %TO.N,*%）若在铜皮上意外短接到信号网或另一悬空脚，必须检出 SHORT 判 FAILED
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            flash_pad(10, 0.0, 0.0, 'R1', '1', 'VCC'),
            flash_pad(10, 2.0, 0.0, 'R2', '1', 'VCC'),
            flash_pad(10, 1.0, 0.0, 'U1', '99', 'unconnected-(U1-Pad99)'),
            draw_track(11, 0.0, 0.0, 2.0, 0.0),
            'M02*\n',
        ])
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'b-F_Cu.gtl': top})
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual(len(rep['shorts']), 1)

    def test_multisegment_excellon_npth_route_severs_trace_must_fail(self):
        # Codex 四审复现：M15..G01..M16 多折线 NPTH 铣槽 (2,-1)->(2,1)->(10,1) 第一段铣断 (0,0)->(4,0) 走线，不得折叠成对角线漏报
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            flash_pad(10, 0.0, 0.0, 'R1', '1', 'SIG'),
            flash_pad(10, 4.0, 0.0, 'R2', '1', 'SIG'),
            draw_track(11, 0.0, 0.0, 4.0, 0.0),
            'M02*\n',
        ])
        npth_route = '\n'.join([
            'M48',
            ';TF.FileFunction,NonPlated,1,1,NPTH',
            'METRIC,TZ',
            'T1C0.500',
            '%',
            'T1',
            'G00X2.000Y-1.000',
            'M15',
            'G01X2.000Y1.000',
            'G01X10.000Y1.000',
            'M16',
            'M30',
        ]) + '\n'
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'b-F_Cu.gtl': top, 'b-NPTH.drl': npth_route})
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual([o['net'] for o in rep['opens']], ['SIG'])

    def test_d356_through_hole_rejects_blind_drill_missing_bottom_connection(self):
        # Codex 四审复现：4 层板 D356 317/A00 通孔测试点若仅有 L1-L2 盲孔导通顶层而底层焊盘悬空，必须检出 OPEN 判 FAILED
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            '%ADD25C,1.200000*%\n',
            'D25*\nX0Y0D03*\n',
            f'X{_mm_coord(5.0)}Y0D03*\n',
            draw_track(11, 0.0, 0.0, 5.0, 0.0),
            'M02*\n',
        ])
        in1 = make_gerber_header('Copper,L2,Inr') + 'M02*\n'
        in2 = make_gerber_header('Copper,L3,Inr') + 'M02*\n'
        bot = ''.join([
            make_gerber_header('Copper,L4,Bot'),
            '%ADD25C,1.200000*%\n',
            'D25*\nX0Y0D03*\n',
            f'X{_mm_coord(5.0)}Y0D03*\n',
            'M02*\n',
        ])
        blind_pth = make_excellon([(0.0, 0.0, 0.6), (5.0, 0.0, 0.6)], plated=True, span=(1, 2))
        d356 = '\n'.join([
            'P  CODE 00',
            'P  UNITS SI',
            '317SIG              J1    -1          A00X+000000Y+000000X1200Y1200R000S0',
            '317SIG              J2    -1          A00X+005000Y+000000X1200Y1200R000S0',
            '999',
        ]) + '\n'
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {
                'b-F_Cu.gtl': top, 'b-In1.g1': in1, 'b-In2.g2': in2, 'b-B_Cu.gbl': bot,
                'b-blind-PTH.drl': blind_pth,
            })
            dp = Path(td) / 'tht_blind.d356'
            dp.write_text(d356, encoding='utf-8')
            rep = G.check_gerber_iso(zp, d356_path=dp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual([o['net'] for o in rep['opens']], ['SIG'])


    def test_offset_polygon_macro_rotates_about_macro_origin(self):
        # Codex 五审复现：孔径宏图元 5（正多边形）带非零中心 (1,0) 与旋转角 90° 时必须绕宏原点 (0,0) 旋至 (0,1) 检出与 (0,1) 处异网焊盘短路
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            '%AMOffPoly*5,1,6,1.0,0.0,0.6,90*%\n',
            '%ADD28OffPoly*%\n',
            flash_pad(28, 0.0, 0.0, 'U1', '1', 'NET_A'),
            flash_pad(10, 0.0, 1.0, 'U2', '1', 'NET_B'),
            'M02*\n',
        ])
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'b-F_Cu.gtl': top})
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual(len(rep['shorts']), 1)


    def test_npth_slot_slicing_pth_barrel_in_half_must_fail_open(self):
        # Codex 六审复现：原点 1 mm PTH 镀铜孔被 (0,-2)->(0,2) 宽 0.4 mm 的 NPTH 铣槽劈成左右两瓣独立孔壁，顶层连左壁、底层连右壁必须判 OPEN FAILED
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            flash_pad(10, -3.0, 0.0, 'R1', '1', 'SIG'),
            draw_track(11, -3.0, 0.0, -0.45, 0.0),
            'M02*\n',
        ])
        bot = ''.join([
            make_gerber_header('Copper,L2,Bot'),
            flash_pad(10, 3.0, 0.0, 'R2', '1', 'SIG'),
            draw_track(11, 0.45, 0.0, 3.0, 0.0),
            'M02*\n',
        ])
        pth = make_excellon([(0.0, 0.0, 1.0)], plated=True, span=(1, 2))
        npth_slot = '\n'.join([
            'M48',
            ';TF.FileFunction,NonPlated,1,2,NPTH',
            'METRIC,TZ',
            'T1C0.400',
            '%',
            'T1',
            'X0.000Y-2.000G85X0.000Y2.000',
            'M30',
        ]) + '\n'
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {
                'b-F_Cu.gtl': top, 'b-B_Cu.gbl': bot,
                'b-PTH.drl': pth, 'b-NPTH.drl': npth_slot,
            })
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual([o['net'] for o in rep['opens']], ['SIG'])


    def test_excellon_modal_g00_rapid_does_not_drill_hole(self):
        # Codex 七审复现：G00 开启铣槽快速定位模态后，跟在 G00 后的纯坐标行仍属快速移动，严禁误当钻孔导致两异网焊盘假短路
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            flash_pad(10, 0.0, 0.0, 'R1', '1', 'NET_A'),
            'M02*\n',
        ])
        bot = ''.join([
            make_gerber_header('Copper,L2,Bot'),
            flash_pad(10, 0.0, 0.0, 'R2', '1', 'NET_B'),
            'M02*\n',
        ])
        pth_rout = '\n'.join([
            'M48',
            ';TF.FileFunction,Plated,1,2,PTH',
            'METRIC,TZ',
            'T1C0.600',
            '%',
            'T1',
            'G00X5.000Y5.000',
            'X0.000Y0.000',
            'X5.000Y0.000',
            'M15',
            'G01X6.000Y0.000',
            'M16',
            'M30',
        ]) + '\n'
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'b-F_Cu.gtl': top, 'b-B_Cu.gbl': bot, 'b-PTH.drl': pth_rout})
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'CERTIFIED', G.format_report(rep))

    def test_profile_internal_cutout_severs_trace_must_fail_open(self):
        # Codex 七审复现：Profile/Edge.Cuts 闭合内铣槽 (1.75..2.25, -1..1) 铣断 (0,0)->(4,0) 走线，必须检出 OPEN FAILED
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            flash_pad(10, 0.0, 0.0, 'R1', '1', 'SIG'),
            flash_pad(10, 4.0, 0.0, 'R2', '1', 'SIG'),
            draw_track(11, 0.0, 0.0, 4.0, 0.0),
            'M02*\n',
        ])
        profile = ''.join([
            make_gerber_header('Profile,NP'),
            '%ADD10C,0.050000*%\n',
            draw_track(10, -2.0, -3.0, 6.0, -3.0),
            draw_track(10, 6.0, -3.0, 6.0, 3.0),
            draw_track(10, 6.0, 3.0, -2.0, 3.0),
            draw_track(10, -2.0, 3.0, -2.0, -3.0),
            draw_track(10, 1.75, -1.0, 2.25, -1.0),
            draw_track(10, 2.25, -1.0, 2.25, 1.0),
            draw_track(10, 2.25, 1.0, 1.75, 1.0),
            draw_track(10, 1.75, 1.0, 1.75, -1.0),
            'M02*\n',
        ])
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'b-F_Cu.gtl': top, 'b-Edge_Cuts.gm1': profile})
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual([o['net'] for o in rep['opens']], ['SIG'])


    def test_excellon_g01_without_m15_tool_down_does_not_cut_slot(self):
        # Codex 八审复现：Excellon 未执行 M15 下刀前，G00->G01 抬刀移动严禁挖除铜皮掩盖异网短路
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            flash_pad(10, 0.0, 0.0, 'R1', '1', 'NET_A'),
            flash_pad(10, 4.0, 0.0, 'R2', '1', 'NET_B'),
            draw_track(11, 0.0, 0.0, 4.0, 0.0),
            'M02*\n',
        ])
        npth_up = '\n'.join([
            'M48',
            ';TF.FileFunction,NonPlated,1,1,NPTH',
            'METRIC,TZ',
            'T1C0.500',
            '%',
            'T1',
            'G00X2.000Y-1.000',
            'G01X2.000Y1.000',
            'M30',
        ]) + '\n'
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'b-F_Cu.gtl': top, 'b-NPTH.drl': npth_up})
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual(len(rep['shorts']), 1)

    def test_wide_profile_stroke_does_not_erase_board_edge_short(self):
        # Codex 八审复现：Profile 外框底边 y=0 用 0.6 mm 宽画笔描绘时，紧贴板边内侧 y=0.1 mm 的异网短路走线必须保留检出 SHORT
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            flash_pad(10, 0.0, 1.0, 'R1', '1', 'NET_A'),
            flash_pad(10, 4.0, 1.0, 'R2', '1', 'NET_B'),
            draw_track(11, 0.0, 1.0, 0.0, 0.1),
            draw_track(11, 0.0, 0.1, 4.0, 0.1),
            draw_track(11, 4.0, 0.1, 4.0, 1.0),
            'M02*\n',
        ])
        profile = ''.join([
            make_gerber_header('Profile,NP'),
            '%ADD10C,0.600000*%\n',
            draw_track(10, -2.0, 0.0, 6.0, 0.0),
            draw_track(10, 6.0, 0.0, 6.0, 4.0),
            draw_track(10, 6.0, 4.0, -2.0, 4.0),
            draw_track(10, -2.0, 4.0, -2.0, 0.0),
            'M02*\n',
        ])
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'b-F_Cu.gtl': top, 'b-Edge_Cuts.gm1': profile})
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual(len(rep['shorts']), 1)


    def test_concave_u_shaped_profile_notch_severs_crossing_trace(self):
        # Codex 九审复现：U 形凹口外框 (0,0)->(10,0)->(10,10)->(6,10)->(6,4)->(4,4)->(4,10)->(0,10) 中，
        # 横穿凹口 (2,7)->(8,7) 的走线虽然其包围盒四角都在板内，仍必须被凹口补集裁断判 OPEN FAILED
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            flash_pad(10, 2.0, 7.0, 'R1', '1', 'SIG'),
            flash_pad(10, 8.0, 7.0, 'R2', '1', 'SIG'),
            draw_track(11, 2.0, 7.0, 8.0, 7.0),
            'M02*\n',
        ])
        u_pts = [(0, 0), (10, 0), (10, 10), (6, 10), (6, 4), (4, 4), (4, 10), (0, 10)]
        prof_lines = [make_gerber_header('Profile,NP'), '%ADD10C,0.050000*%\n']
        for k in range(len(u_pts)):
            ax, ay = u_pts[k]
            bx, by = u_pts[(k + 1) % len(u_pts)]
            prof_lines.append(draw_track(10, ax, ay, bx, by))
        prof_lines.append('M02*\n')
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'b-F_Cu.gtl': top, 'b-Edge_Cuts.gm1': ''.join(prof_lines)})
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual([o['net'] for o in rep['opens']], ['SIG'])

    def test_curved_g02_g03_profile_cutout_loop_recognized_and_severs_trace(self):
        # Codex 九审复现：G75+G02 整圆圆弧绘制的内铣孔圆环 (中心 (2,0), 半径 0.6 mm) 必须去重合并 MUST/MAY 弦段，识别闭合环并切断走线
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            flash_pad(10, 0.0, 0.0, 'R1', '1', 'SIG'),
            flash_pad(10, 4.0, 0.0, 'R2', '1', 'SIG'),
            draw_track(11, 0.0, 0.0, 4.0, 0.0),
            'M02*\n',
        ])
        profile = ''.join([
            make_gerber_header('Profile,NP'),
            '%ADD10C,0.050000*%\n',
            draw_track(10, -2.0, -3.0, 6.0, -3.0),
            draw_track(10, 6.0, -3.0, 6.0, 3.0),
            draw_track(10, 6.0, 3.0, -2.0, 3.0),
            draw_track(10, -2.0, 3.0, -2.0, -3.0),
            f'D10*\nG75*\nX{_mm_coord(1.4)}Y0D02*\nG02X{_mm_coord(1.4)}Y0I{_mm_coord(0.6)}J0D01*\nG01*\n',
            'M02*\n',
        ])
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'b-F_Cu.gtl': top, 'b-Edge_Cuts.gm1': profile})
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual([o['net'] for o in rep['opens']], ['SIG'])

    def test_curved_semicircle_outer_profile_preserves_crescent_short_in_may(self):
        # Codex 十审复现 1：R=10 mm 半圆外框 (y >= 0) 在离散弦与真圆弧之间存在 ~1 um 弓高月牙带，
        # 穿行在该月牙带内（全部处于真半圆板内）的 100 nm 异网细走线绝不能从 MAY 被抹掉而假绿 CERTIFIED
        # R=10 mm，取顶弧中点附近弦外的 y = 9.9997 mm（距圆心 < 9.99975 mm < 10.0000 mm，严格在板内）
        top = ''.join([
            '%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,L1,Top*%\n%LPD*%\n',
            '%ADD10C,0.400000*%\n',
            '%ADD11C,0.000100*%\n',  # 100 nm 细丝
            flash_pad(10, -1.0, 9.0, 'R1', '1', 'NET_A'),
            flash_pad(10, 1.0, 9.0, 'R2', '1', 'NET_B'),
            draw_track(11, -1.0, 9.0, -0.05, 9.99975),
            draw_track(11, -0.05, 9.99975, 0.05, 9.99975),
            draw_track(11, 0.05, 9.99975, 1.0, 9.0),
            'M02*\n',
        ])
        # 同时测试 %ADD10C,0*% 零宽轮廓画笔绘制 R=10 mm 半圆外框
        profile = ''.join([
            make_gerber_header('Profile,NP'),
            '%ADD10C,0.000000*%\n',
            f'D10*\nG01*\nX{_mm_coord(-10.0)}Y0D02*\nX{_mm_coord(10.0)}Y0D01*\n',
            f'G75*\nG03X{_mm_coord(-10.0)}Y0I{_mm_coord(-10.0)}J0D01*\nG01*\n',
            'M02*\n',
        ])
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'b-F_Cu.gtl': top, 'b-Edge_Cuts.gm1': profile})
            rep = G.check_gerber_iso(zp)
            self.assertNotEqual(rep['verdict'], 'CERTIFIED', G.format_report(rep))
            self.assertTrue(rep['shorts'] or rep['undecided'], G.format_report(rep))

    def test_negative_ipneg_plane_uses_board_profile_extent_and_fails_closed_without_profile(self):
        # Codex 十审复现 2：顶层 (-2,0) NET_A 与 (2,0) NET_B 通过镀铜孔连到底层 %IPNEG*% 负片铜平面，
        # 底层仅在 x=-0.5..0.5, y=-1..1 挖空隔离槽，而外板框为 ±5 mm -> 铜平面从 y=±1..±5 绕行短接，必须报 SHORT；
        # 若缺省外板框则必须失败闭合报 UNDECIDED，严禁按已绘图元包围盒截断判 CERTIFIED
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            flash_pad(10, -2.0, 0.0, 'R1', '1', 'NET_A'),
            flash_pad(10, 2.0, 0.0, 'R2', '1', 'NET_B'),
            'M02*\n',
        ])
        bot_neg = ''.join([
            '%FSLAX46Y46*%\n%MOMM*%\n%TF.FileFunction,Copper,L2,Bot*%\n%IPNEG*%\n%LPD*%\n',
            'G36*\n',
            f'X{_mm_coord(-0.5)}Y{_mm_coord(-1.0)}D02*\n',
            f'X{_mm_coord(0.5)}Y{_mm_coord(-1.0)}D01*\n',
            f'X{_mm_coord(0.5)}Y{_mm_coord(1.0)}D01*\n',
            f'X{_mm_coord(-0.5)}Y{_mm_coord(1.0)}D01*\n',
            f'X{_mm_coord(-0.5)}Y{_mm_coord(-1.0)}D01*\n',
            'G37*\n',
            'M02*\n',
        ])
        pth = make_excellon([(-2.0, 0.0, 0.30), (2.0, 0.0, 0.30)], plated=True, span=(1, 2))
        profile = ''.join([
            make_gerber_header('Profile,NP'),
            '%ADD10C,0.050000*%\n',
            draw_track(10, -5.0, -5.0, 5.0, -5.0),
            draw_track(10, 5.0, -5.0, 5.0, 5.0),
            draw_track(10, 5.0, 5.0, -5.0, 5.0),
            draw_track(10, -5.0, 5.0, -5.0, -5.0),
            'M02*\n',
        ])
        with tempfile.TemporaryDirectory() as td:
            zp_with_prof = write_zip(td, {
                'b-F_Cu.gtl': top, 'b-B_Cu.gbl': bot_neg,
                'b-PTH.drl': pth, 'b-Edge_Cuts.gm1': profile,
            })
            rep1 = G.check_gerber_iso(zp_with_prof)
            self.assertEqual(rep1['verdict'], 'FAILED', G.format_report(rep1))
            self.assertEqual(len(rep1['shorts']), 1, G.format_report(rep1))

            zp_no_prof = Path(td) / 'noprof.zip'
            import zipfile
            with zipfile.ZipFile(zp_no_prof, 'w') as zf:
                zf.writestr('b-F_Cu.gtl', top)
                zf.writestr('b-B_Cu.gbl', bot_neg)
                zf.writestr('b-PTH.drl', pth)
            rep2 = G.check_gerber_iso(zp_no_prof)
            self.assertEqual(rep2['verdict'], 'INCONCLUSIVE', G.format_report(rep2))

    def test_misaligned_outer_profile_outside_all_copper_must_fail_not_flip_to_cutout(self):
        # Codex 十一审复现：唯一闭合 Profile 外框 (0..1, -1..1) 与位于外框之外的焊盘 (2,0)-(4,0) 错位时，
        # 严禁按铜对象数量启发式将唯一外框反转猜成内铣孔放行 CERTIFIED，必须裁除框外铜皮检出缺焊盘 FAILED
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            flash_pad(10, 2.0, 0.0, 'R1', '1', 'SIG'),
            flash_pad(10, 4.0, 0.0, 'R2', '1', 'SIG'),
            draw_track(11, 2.0, 0.0, 4.0, 0.0),
            'M02*\n',
        ])
        profile = ''.join([
            make_gerber_header('Profile,NP'),
            '%ADD10C,0.050000*%\n',
            draw_track(10, 0.0, -1.0, 1.0, -1.0),
            draw_track(10, 1.0, -1.0, 1.0, 1.0),
            draw_track(10, 1.0, 1.0, 0.0, 1.0),
            draw_track(10, 0.0, 1.0, 0.0, -1.0),
            'M02*\n',
        ])
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'b-F_Cu.gtl': top, 'b-Edge_Cuts.gm1': profile})
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual(sorted(rep['missing']), ['R1.1', 'R2.1'], G.format_report(rep))

    def test_d356_cust_1_metric_units_anchored_in_mm_not_imperial(self):
        # Codex 十二审复现：IPC-D-356A 规范定义 "P  UNITS CUST 1" 为公制毫米（0.001 mm = 1000 nm）；
        # 同网两焊盘分别位于 0 mm 与 1 mm 且断开，同时 0 mm 焊盘有走线延伸到 2.54 mm 时，CUST 1 必须按 1 mm 锚定并报 OPEN FAILED
        top_no_x2 = ''.join([
            '%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\n',
            '%ADD10C,0.400000*%\n%ADD11C,0.200000*%\n',
            f'D10*\nX{_mm_coord(0.0)}Y0D03*\n',
            f'X{_mm_coord(1.0)}Y0D03*\n',
            draw_track(11, 0.0, 0.0, 0.0, 1.5),
            draw_track(11, 0.0, 1.5, 2.54, 1.5),
            draw_track(11, 2.54, 1.5, 2.54, 0.0),
            'M02*\n',
        ])
        d356_cust1 = '\n'.join([
            'P  JOB CUST1_MM',
            'P  UNITS CUST 1',
            '327SIG              R1    -1          A01X+000000Y+000000X0400Y0400R000S2',
            '327SIG              R2    -1          A01X+001000Y+000000X0400Y0400R000S2',
            '999',
        ]) + '\n'
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'b-F_Cu.gtl': top_no_x2})
            dp = Path(td) / 'cust1.d356'
            dp.write_text(d356_cust1, encoding='utf-8')
            rep = G.check_gerber_iso(zp, d356_path=dp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual([o['net'] for o in rep['opens']], ['SIG'], G.format_report(rep))

            dp_bad_u = Path(td) / 'bad_units.d356'
            dp_bad_u.write_text(d356_cust1.replace('CUST 1', 'CUST 9'), encoding='utf-8')
            rep_bad = G.check_gerber_iso(zp, d356_path=dp_bad_u)
            self.assertEqual(rep_bad['verdict'], 'FAILED', G.format_report(rep_bad))
            self.assertTrue(rep_bad['problems'], G.format_report(rep_bad))

    def test_td_p_clears_to_p_component_and_does_not_manufacture_net_tie(self):
        # Codex 十三审复现：仅设置 %TO.P,U1,1*%（未设 %TO.C*%）并在闪光后用 %TD.P*% + %TD.N*% 清除引脚与网络属性时，
        # 后续普通走线绝不能残留 part='U1', pin='' 被误判成 Net-Tie 豁免 U1.1 (NET_A) 与 U1.2 (NET_B) 的异网短路
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            f'%TO.P,U1,1*%\n%TO.N,NET_A*%\nD10*\nX{_mm_coord(0.0)}Y0D03*\n%TD.P*%\n%TD.N*%\n',
            f'%TO.P,U1,2*%\n%TO.N,NET_B*%\nD10*\nX{_mm_coord(3.0)}Y0D03*\n%TD.P*%\n%TD.N*%\n',
            draw_track(11, 0.0, 0.0, 3.0, 0.0),
            'M02*\n',
        ])
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'b-F_Cu.gtl': top})
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual(len(rep['shorts']), 1, G.format_report(rep))
            self.assertEqual(rep['ties'], [], G.format_report(rep))

    def test_excellon_g93_sets_work_zero_without_drilling_and_unknown_g_m_fail_closed(self):
        # Codex 十四审复现：Excellon G93X2.0Y0.0 仅平移工件零点，绝不产生钻孔挖断 (0,0)-(4,0) 上的异网短路走线；
        # 且未知 G/M 指令（如 G82 / M80 镜像）必须记 incomplete 失败闭合且绝不产出虚构钻孔
        top_short = ''.join([
            make_gerber_header('Copper,L1,Top'),
            flash_pad(10, 0.0, 0.0, 'R1', '1', 'NET_A'),
            flash_pad(10, 4.0, 0.0, 'R2', '1', 'NET_B'),
            draw_track(11, 0.0, 0.0, 4.0, 0.0),
            'M02*\n',
        ])
        npth_g93 = '\n'.join([
            'M48',
            ';TF.FileFunction,NonPlated,1,1,NPTH',
            'METRIC,TZ',
            'T1C0.500',
            '%',
            'G90',
            'G05',
            'T1',
            'G93X2.000Y0.000',
            'M30',
        ]) + '\n'
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'b-F_Cu.gtl': top_short, 'b-NPTH.drl': npth_g93})
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual(len(rep['shorts']), 1, G.format_report(rep))

            # 未知 G 指令 G82X2.0Y0.0 同样不得产生虚构钻孔掩盖短路
            zp_g82 = write_zip(Path(td) / 'g82', {
                'b-F_Cu.gtl': top_short,
                'b-NPTH.drl': npth_g93.replace('G93X2.000Y0.000', 'G82X2.000Y0.000'),
            })
            rep_g82 = G.check_gerber_iso(zp_g82)
            self.assertEqual(rep_g82['verdict'], 'FAILED', G.format_report(rep_g82))
            self.assertEqual(len(rep_g82['shorts']), 1, G.format_report(rep_g82))

    def test_excellon_comment_file_format_3_4_and_kicad_format_comment_honored(self):
        # Codex 十五审复现：Excellon 头部注释 ";FILE_FORMAT=3:4" + "METRIC,TZ" 下 X20000Y0 代表 2.0000 mm（而非默认 3:3 的 20 mm），
        # 位于 (2.0, 0) 的 0.5 mm NPTH 钻孔必须切断 (0,0)-(4,0) 的 0.25 mm 同网走线并报 OPEN FAILED；KiCad ";FORMAT={3:4/...}" 同理
        top_sig = ''.join([
            make_gerber_header('Copper,L1,Top'),
            flash_pad(10, 0.0, 0.0, 'R1', '1', 'SIG'),
            flash_pad(10, 4.0, 0.0, 'R2', '1', 'SIG'),
            draw_track(11, 0.0, 0.0, 4.0, 0.0),
            'M02*\n',
        ])
        npth_ff34 = '\n'.join([
            'M48',
            ';TF.FileFunction,NonPlated,1,1,NPTH',
            ';FILE_FORMAT=3:4',
            'METRIC,TZ',
            'T1C0.500',
            '%',
            'G90',
            'G05',
            'T1',
            'X20000Y0',
            'M30',
        ]) + '\n'
        npth_kicad_lz = '\n'.join([
            'M48',
            ';TF.FileFunction,NonPlated,1,1,NPTH',
            ';FORMAT={3:4/ absolute / metric / suppress trailing}',
            'METRIC,LZ',
            'T1C0.500',
            '%',
            'G90',
            'G05',
            'T1',
            'X002Y000',
            'M30',
        ]) + '\n'
        with tempfile.TemporaryDirectory() as td:
            zp1 = write_zip(Path(td) / 'ff34', {'b-F_Cu.gtl': top_sig, 'b-NPTH.drl': npth_ff34})
            rep1 = G.check_gerber_iso(zp1)
            self.assertEqual(rep1['verdict'], 'FAILED', G.format_report(rep1))
            self.assertEqual([o['net'] for o in rep1['opens']], ['SIG'], G.format_report(rep1))

            zp2 = write_zip(Path(td) / 'kf_lz', {'b-F_Cu.gtl': top_sig, 'b-NPTH.drl': npth_kicad_lz})
            rep2 = G.check_gerber_iso(zp2)
            self.assertEqual(rep2['verdict'], 'FAILED', G.format_report(rep2))
            self.assertEqual([o['net'] for o in rep2['opens']], ['SIG'], G.format_report(rep2))

    def test_overlapping_component_pads_with_one_sided_pinless_speck_not_exempted_as_net_tie(self):
        # Codex 十六审复现：同器件异网焊盘 U1.1 (NET_A, 0,0) 与 U1.2 (NET_B, 0.5,0) 直接重叠短路（直径 0.6 mm），
        # 即使旁边有一块仅触碰 U1.1 的 TO.C,U1 无引脚铜皮 (-0.25,0, 直径 0.1 mm)，因无引脚铜本身并未跨接两焊盘，严禁豁免为 Net-Tie
        top = ''.join([
            make_gerber_header('Copper,L1,Top'),
            '%ADD20C,0.600000*%\n%ADD21C,0.100000*%\n',
            f'%TO.C,U1*%\n%TO.P,U1,1*%\n%TO.N,NET_A*%\nD20*\nX{_mm_coord(0.0)}Y0D03*\n',
            f'%TO.P,U1,2*%\n%TO.N,NET_B*%\nD20*\nX{_mm_coord(0.5)}Y0D03*\n',
            f'%TD.P*%\n%TD.N*%\nD21*\nX{_mm_coord(-0.25)}Y0D03*\n%TD*%\n',
            'M02*\n',
        ])
        with tempfile.TemporaryDirectory() as td:
            zp = write_zip(td, {'b-F_Cu.gtl': top})
            rep = G.check_gerber_iso(zp)
            self.assertEqual(rep['verdict'], 'FAILED', G.format_report(rep))
            self.assertEqual(len(rep['shorts']), 1, G.format_report(rep))
            self.assertEqual(rep['ties'], [], G.format_report(rep))


if __name__ == '__main__':
    unittest.main()
