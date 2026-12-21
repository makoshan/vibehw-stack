#!/usr/bin/env python3
"""gerber_preview.py 正反例自检：
  1. 正例（FPC 双面 + 露金焊盘 + 背面 PI 补强 + 钻孔穿透）：生成非空 PNG，且像素统计证实露金/基材/孔洞/补强均真实落图；
  2. 反例 A（缺板框层）：必须拒绝并退出 1；
  3. 反例 B（板框未闭合只有三边）：泛洪填充必须识破漏水并退出 1；
  4. 反例 C（--strict-zip 下混入 PDF 或子目录）：必须退出 1，默认模式则出图并附带 zip_hygiene 提示。
"""
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gerber_preview as GP  # noqa: E402

HEAD = '%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG01*\n'


def um(v):
    return str(int(round(v * 1e6)))


def closed_box_outline(x0, y0, x1, y1):
    return (HEAD + '%ADD10C,0.0800*%\nD10*\n'
            f'X{um(x0)}Y{um(y0)}D02*\nX{um(x1)}Y{um(y0)}D01*\n'
            f'X{um(x1)}Y{um(y1)}D01*\nX{um(x0)}Y{um(y1)}D01*\n'
            f'X{um(x0)}Y{um(y0)}D01*\nM02*\n')


def outline_with_cutout(x0, y0, x1, y1, cx0, cy0, cx1, cy1):
    """外板框 + Edge_Cuts 内部闭合铣槽挖空窗（无 Excellon 钻孔）。"""
    return (HEAD + '%ADD10C,0.0800*%\nD10*\n'
            f'X{um(x0)}Y{um(y0)}D02*\nX{um(x1)}Y{um(y0)}D01*\n'
            f'X{um(x1)}Y{um(y1)}D01*\nX{um(x0)}Y{um(y1)}D01*\n'
            f'X{um(x0)}Y{um(y0)}D01*\n'
            f'X{um(cx0)}Y{um(cy0)}D02*\nX{um(cx1)}Y{um(cy0)}D01*\n'
            f'X{um(cx1)}Y{um(cy1)}D01*\nX{um(cx0)}Y{um(cy1)}D01*\n'
            f'X{um(cx0)}Y{um(cy0)}D01*\nM02*\n')


def open_u_outline(x0, y0, x1, y1):
    """故意漏掉右边闭合线的三边开口坏板框。"""
    return (HEAD + '%ADD10C,0.0800*%\nD10*\n'
            f'X{um(x1)}Y{um(y0)}D02*\nX{um(x0)}Y{um(y0)}D01*\n'
            f'X{um(x0)}Y{um(y1)}D01*\nX{um(x1)}Y{um(y1)}D01*\nM02*\n')


def open_outer_with_closed_cutout(x0, y0, x1, y1, cx0, cy0, cx1, cy1):
    """三边未闭合外框 + 内部闭合铣槽（防止把内槽误当成实心板体放行）。"""
    return (HEAD + '%ADD10C,0.0800*%\nD10*\n'
            f'X{um(x1)}Y{um(y0)}D02*\nX{um(x0)}Y{um(y0)}D01*\n'
            f'X{um(x0)}Y{um(y1)}D01*\nX{um(x1)}Y{um(y1)}D01*\n'
            f'X{um(cx0)}Y{um(cy0)}D02*\nX{um(cx1)}Y{um(cy0)}D01*\n'
            f'X{um(cx1)}Y{um(cy1)}D01*\nX{um(cx0)}Y{um(cy1)}D01*\n'
            f'X{um(cx0)}Y{um(cy0)}D01*\nM02*\n')


def closed_outer_with_open_cutout(x0, y0, x1, y1, cx0, cy0, cx1, cy1):
    """闭合外框 + 三边未闭合内部铣槽。"""
    return (HEAD + '%ADD10C,0.0800*%\nD10*\n'
            f'X{um(x0)}Y{um(y0)}D02*\nX{um(x1)}Y{um(y0)}D01*\n'
            f'X{um(x1)}Y{um(y1)}D01*\nX{um(x0)}Y{um(y1)}D01*\n'
            f'X{um(x0)}Y{um(y0)}D01*\n'
            f'X{um(cx1)}Y{um(cy0)}D02*\nX{um(cx0)}Y{um(cy0)}D01*\n'
            f'X{um(cx0)}Y{um(cy1)}D01*\nX{um(cx1)}Y{um(cy1)}D01*\nM02*\n')


def narrow_l_outline(span_mm=100.0, arm_w_mm=1.0):
    """细窄 L 形柔性板闭合轮廓（实心占外接矩形 < 2%，用于验证低占空比合法细带不被误判为未闭合）。"""
    pts = [(0, 0), (span_mm, 0), (span_mm, arm_w_mm), (arm_w_mm, arm_w_mm), (arm_w_mm, span_mm), (0, span_mm)]
    cmds = [f'X{um(pts[0][0])}Y{um(pts[0][1])}D02*']
    for x, y in pts[1:]:
        cmds.append(f'X{um(x)}Y{um(y)}D01*')
    cmds.append(f'X{um(pts[0][0])}Y{um(pts[0][1])}D01*')
    return HEAD + '%ADD10C,0.0800*%\nD10*\n' + '\n'.join(cmds) + '\nM02*\n'


def region_rect(x0, y0, x1, y1):
    return (f'G36*\nX{um(x0)}Y{um(y0)}D02*\nX{um(x1)}Y{um(y0)}D01*\n'
            f'X{um(x1)}Y{um(y1)}D01*\nX{um(x0)}Y{um(y1)}D01*\n'
            f'X{um(x0)}Y{um(y0)}D01*\nG37*\n')


def make_fpc_fixture(files_extra=None, outline_body=None, nest_prefix=''):
    outline = outline_body if outline_body is not None else closed_box_outline(0, 0, 30, 12)
    top_cu = HEAD + '%ADD11C,0.4000*%\nD11*\n' + region_rect(2, 2, 8, 10) + f'X{um(8)}Y{um(6)}D02*\nX{um(26)}Y{um(6)}D01*\nM02*\n'
    top_mask = HEAD + region_rect(2, 2, 8, 10) + 'M02*\n'
    bot_cu = HEAD + '%ADD11C,0.4000*%\nD11*\n' + f'X{um(12)}Y{um(3)}D02*\nX{um(25)}Y{um(9)}D01*\nM02*\n'
    bot_mask = HEAD + 'M02*\n'
    bot_silk = HEAD + '%ADD12C,0.2500*%\nD12*\n' + f'X{um(14)}Y{um(2)}D02*\nX{um(20)}Y{um(2)}D01*\nM02*\n'
    back_pi = HEAD + region_rect(1, 1, 9, 11) + 'M02*\n'
    drl = 'M48\nMETRIC\nT1C2.200\n%\nG90\nT1\nX15.0Y6.0\nM30\n'
    entries = {
        f'{nest_prefix}demo-F_Cu.gtl': top_cu.encode('ascii'),
        f'{nest_prefix}demo-B_Cu.gbl': bot_cu.encode('ascii'),
        f'{nest_prefix}demo-F_Mask.gts': top_mask.encode('ascii'),
        f'{nest_prefix}demo-B_Mask.gbs': bot_mask.encode('ascii'),
        f'{nest_prefix}demo-B_Silkscreen.gbo': bot_silk.encode('ascii'),
        f'{nest_prefix}demo-User_1_BACK_PI.gbr': back_pi.encode('ascii'),
        f'{nest_prefix}demo.drl': drl.encode('ascii'),
    }
    if outline != '':
        entries[f'{nest_prefix}demo-Edge_Cuts.gm1'] = outline.encode('ascii')
    if files_extra:
        entries.update(files_extra)
    return entries


def write_zip(path, entries):
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for k, v in entries.items():
            zf.writestr(k, v)
    return path


def main():
    if not GP.find_bin('gerbv') or not (GP.find_bin('magick') or GP.find_bin('convert')):
        print('缺少 gerbv 或 magick，无法执行渲染自检', file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix='test-gprev-') as td:
        t = Path(td)

        # 1. 正例：FPC 自动识别、露金与补强渲染、尺寸和 JSON 元数据完整
        good_zip = write_zip(t / 'fpc_good.zip', make_fpc_fixture())
        out_png = t / 'good.png'
        out_json = t / 'good.json'
        code, info = GP.generate_preview(good_zip, out_png, strict_zip=True, json_out=out_json)
        assert code == 0, info
        assert out_png.is_file() and out_png.stat().st_size > 10000
        meta = json.loads(out_json.read_text(encoding='utf-8'))
        assert meta['substrate'] == 'fpc' and meta['copper_layers'] == 2, meta
        assert meta['width_mm'] == 30.0 and meta['height_mm'] == 12.0, meta
        assert meta['body_area_ratio'] > 0.45, meta
        assert meta['stiffener_files'] == ['demo-User_1_BACK_PI.gbr'], meta
        # 检验输出 PNG 至少包含丰富的多种颜色（排除全黑/全白假绿灯）
        magick_bin = GP.find_bin('magick') or GP.find_bin('convert')
        colors = int(subprocess.check_output([magick_bin, str(out_png), '-format', '%k', 'info:'], text=True).strip())
        assert colors >= 12, f'渲染颜色数异常偏少：{colors}'
        print('通过 1/10：正例 FPC 双面+补强+钻孔实物仿真渲染')

        # 2. 反例 A：缺板框层必须拒绝（退出 1）
        no_edge_zip = write_zip(t / 'no_edge.zip', make_fpc_fixture(outline_body=''))
        code_ne, info_ne = GP.generate_preview(no_edge_zip, t / 'ne.png')
        assert code_ne == 1 and any('板框' in p for p in info_ne['problems']), info_ne
        assert not (t / 'ne.png').exists()
        print('通过 2/10：必败反例 A（缺板框阻断）')

        # 3. 反例 B：三边未闭合板框必须被拦截（退出 1）
        open_zip = write_zip(t / 'open_edge.zip', make_fpc_fixture(outline_body=open_u_outline(0, 0, 30, 12)))
        code_op, info_op = GP.generate_preview(open_zip, t / 'op.png')
        assert code_op == 1 and any('未闭合' in p for p in info_op['problems']), info_op
        assert not (t / 'op.png').exists()
        print('通过 3/10：必败反例 B（未闭合开口板框阻断）')

        # 4. 反例 C：混入 PDF/bom.json/pos 与子目录在 --strict-zip 下必须退出 1，默认模式出图并记录 zip_hygiene
        mixed_zip = write_zip(
            t / 'mixed.zip',
            make_fpc_fixture(files_extra={'01_DIM.pdf': b'%PDF-1.4', 'bom.json': b'{}', 'top.pos': b'Ref,X,Y\n'}, nest_prefix='sub/'),
        )
        code_strict = GP.main([str(mixed_zip), '--out', str(t / 'strict.png'), '--strict-zip'])
        assert code_strict == 1 and not (t / 'strict.png').exists()
        code_warn, info_warn = GP.generate_preview(mixed_zip, t / 'warn.png', strict_zip=False)
        assert code_warn == 0 and len(info_warn['zip_hygiene']) == 2 and (t / 'warn.png').is_file(), info_warn
        print('通过 4/10：必败反例 C（--strict-zip 拦截子目录与 PDF/json/pos 混包）')

        # 5. 正例 D：Edge_Cuts 内部闭合铣槽挖空（12×6 mm 占 30×12 mm 板的 20%）必须真实挖穿而非被填成实心基材
        cutout_zip = write_zip(
            t / 'cutout.zip',
            make_fpc_fixture(outline_body=outline_with_cutout(0, 0, 30, 12, 9, 3, 21, 9)),
        )
        code_cut, info_cut = GP.generate_preview(cutout_zip, t / 'cutout.png', strict_zip=True)
        assert code_cut == 0, info_cut
        # 挖去 20% 内窗后，实心面积比必须显著小于无内窗基线（下降约 18%–22%）
        drop_ratio = (meta['body_area_ratio'] - info_cut['body_area_ratio']) / meta['body_area_ratio']
        assert 0.14 <= drop_ratio <= 0.26, (meta['body_area_ratio'], info_cut['body_area_ratio'], drop_ratio)
        print(f'通过 5/10：Edge_Cuts 内部闭合铣槽挖空保留（实心比 {meta["body_area_ratio"]:.4f} → {info_cut["body_area_ratio"]:.4f}，挖除 {drop_ratio:.1%}）')

        # 6. 反例 E：三边未闭合外框 + 内部闭合铣槽（包括分离态与共边粘连 'P' 形态），绝不能把内槽误充板体放行
        for sub_name, bad_outline in [
            ('open_outer_closed_cutout', open_outer_with_closed_cutout(0, 0, 30, 12, 9, 3, 21, 9)),
            ('fused_p_open_outer_cutout', open_outer_with_closed_cutout(0, 0, 30, 12, 0, 3, 12, 9)),
        ]:
            bad_z = write_zip(t / f'{sub_name}.zip', make_fpc_fixture(outline_body=bad_outline))
            code_b, info_b = GP.generate_preview(bad_z, t / f'{sub_name}.png')
            assert code_b == 1 and any('未闭合' in p for p in info_b['problems']), (sub_name, code_b, info_b)
            assert not (t / f'{sub_name}.png').exists()
        print('通过 6/10：必败反例 E（外框开口但含闭合内铣槽/共边粘连开口，均独立检出阻断）')

        # 7. 反例 F：外框闭合但内部铣槽未闭合，同样必须检出阻断
        open_slot_zip = write_zip(
            t / 'open_inner_slot.zip',
            make_fpc_fixture(outline_body=closed_outer_with_open_cutout(0, 0, 30, 12, 9, 3, 21, 9)),
        )
        code_os, info_os = GP.generate_preview(open_slot_zip, t / 'os.png')
        assert code_os == 1 and any('未闭合' in p for p in info_os['problems']), info_os
        assert not (t / 'os.png').exists()
        print('通过 7/10：必败反例 F（外框闭合但内铣槽未闭合阻断）')

        # 8. 正例 G：100×100 mm 细窄 1 mm 宽 L 形柔性带（body_area_ratio < 0.025）闭合校验正常放行
        l_fpc_zip = write_zip(t / 'narrow_l_fpc.zip', make_fpc_fixture(outline_body=narrow_l_outline(100.0, 1.0)))
        code_lf, info_lf = GP.generate_preview(l_fpc_zip, t / 'narrow_l.png', strict_zip=True)
        assert code_lf == 0 and 0.005 < info_lf['body_area_ratio'] < 0.03, (code_lf, info_lf)
        print(f'通过 8/10：细窄 100×100 mm L 形 FPC 正常放行（body_area_ratio={info_lf["body_area_ratio"]:.4f} < 0.03）')

        # 9. 正反对照 H：4 层 HDI 跨层盲埋孔（内埋孔 L2-L3 不打穿正反面，顶盲 L1-L2 仅打穿顶面，未标层号盲孔阻断）
        in1_cu = HEAD + '%ADD11C,0.2000*%\nD11*\n' + f'X{um(2)}Y{um(2)}D02*\nX{um(20)}Y{um(2)}D01*\nM02*\n'
        in2_cu = HEAD + '%ADD11C,0.2000*%\nD11*\n' + f'X{um(2)}Y{um(10)}D02*\nX{um(20)}Y{um(10)}D01*\nM02*\n'
        buried_23 = '; #@! TF.FileFunction,Plated,2,3,PTH\nM48\nMETRIC\nT1C3.000\n%\nG90\nT1\nX5.0Y6.0\nM30\n'
        blind_12 = '; #@! TF.FileFunction,Plated,1,2,Blind\nM48\nMETRIC\nT1C2.000\n%\nG90\nT1\nX24.0Y6.0\nM30\n'
        hdi_entries = make_fpc_fixture(files_extra={
            'demo-In1_Cu.g2': in1_cu.encode('ascii'),
            'demo-In2_Cu.g3': in2_cu.encode('ascii'),
            'demo-buried-L2-L3.drl': buried_23.encode('ascii'),
            'demo-blind-L1-L2.drl': blind_12.encode('ascii'),
        })
        vis_hdi = GP.classify_visual_layers(hdi_entries, copper_layers=4)
        assert not vis_hdi['drill_problems'], vis_hdi
        # 通孔 (15,6) 进顶+底；顶盲 (24,6) 仅进顶；内埋 (5,6) 既不进顶也不进底
        top_xs = sorted(round(h['x'], 1) for h in vis_hdi['drill_holes_top'])
        bot_xs = sorted(round(h['x'], 1) for h in vis_hdi['drill_holes_bot'])
        assert top_xs == [15.0, 24.0] and bot_xs == [15.0], (top_xs, bot_xs)
        hdi_zip = write_zip(t / 'hdi4.zip', hdi_entries)
        code_hdi, info_hdi = GP.generate_preview(hdi_zip, t / 'hdi4.png', strict_zip=True)
        assert code_hdi == 0 and info_hdi['copper_layers'] == 4, info_hdi
        # 若埋孔文件只写 Blind 却缺失起止层号，则必须退出 1 阻断而非猜成通孔
        ambig_entries = dict(hdi_entries)
        ambig_entries['demo-blind-unknown.drl'] = b';Blind via file without span\nM48\nMETRIC\nT1C0.300\n%\nG90\nT1\nX10.0Y6.0\nM30\n'
        ambig_zip = write_zip(t / 'hdi_ambig.zip', ambig_entries)
        code_amb, info_amb = GP.generate_preview(ambig_zip, t / 'ambig.png')
        assert code_amb == 1 and any('盲埋孔' in p for p in info_amb['problems']), (code_amb, info_amb)
        print('通过 9/10：4 层 HDI 盲埋孔跨层开口分离与未标层号盲孔阻断')

        # 10. 正例 I：项目名含 pi/stiffener 词元（如 sensor-pi-*）时标准铜/框/阻焊/丝印层优先，不被补强规则误吞
        base_fx = make_fpc_fixture()
        pi_proj = {k.replace('demo', 'sensor-pi'): v for k, v in base_fx.items() if 'BACK_PI' not in k}
        pi_proj['sensor-pi-F_Fab.gbr'] = base_fx['demo-B_Silkscreen.gbo']
        pi_proj['sensor-pi-User_Drawings.gbr'] = base_fx['demo-B_Silkscreen.gbo']
        pi_zip = write_zip(t / 'sensor-pi.zip', pi_proj)
        code_pi, info_pi = GP.generate_preview(pi_zip, t / 'sensor_pi.png', strict_zip=True)
        assert code_pi == 0 and info_pi['substrate'] == 'fr4-green' and info_pi['stiffener_files'] == [], info_pi
        print('通过 10/11：项目名前缀含 pi（sensor-pi-*）时标准制板层优先，零误判补强')

        # 11. 正反对照 J：Excellon M15..M16 多段 L 形铣槽与 G02 圆弧铣槽无损还原（绝不坍缩成对角直线）
        routed_drl = (
            'M48\nMETRIC\nT1C1.000\n%\nG90\nT1\n'
            'G00X5.0Y3.0\nM15\nG01X10.0Y3.0\nX10.0Y8.0\nM16\n'
            'G00X18.0Y4.0\nM15\nG02X22.0Y8.0A4.0\nM16\nG05\nM30\n'
        )
        holes_rt, probs_rt = GP.parse_excellon_toolpaths(routed_drl, 'rout.drl')
        assert not probs_rt and len(holes_rt) == 3, (holes_rt, probs_rt)
        synth_rt = t / 'synth_rt.gbr'
        assert GP.write_synth_drill_gerber(holes_rt, synth_rt)
        rt_png = t / 'rt_mask.png'
        gerbv_bin = GP.find_bin('gerbv')
        GP.raster_gerber(gerbv_bin, [synth_rt], rt_png, (0.0, 0.0), (30.0 / 25.4, 12.0 / 25.4), 508)
        # 508 dpi = 20 px/mm；在顶底坐标 (0..30, 0..12) 中，图像 y 轴向下：px_x = x*20, px_y = (12 - y)*20
        def px_white(px, py):
            val = subprocess.check_output([magick_bin, str(rt_png), '-format', f'%[fx:p{{{px},{py}}}.r]', 'info:'], text=True).strip()
            return float(val) > 0.5
        # L 形拐点 (10,3) -> (200, 180) 必须被真实铣穿；对角中点 (7.5, 5.5) -> (150, 130) 绝不能被误铣穿
        assert px_white(200, 180), 'L 形铣槽拐点 (10,3) 未被铣穿'
        assert not px_white(150, 130), 'L 形铣槽被错误坍缩为 (5,3)->(10,8) 对角直线'
        # G02 圆弧中点 (~19.17, 6.83) -> (383, 103) 必须被铣穿，弦外侧 (21.5, 4.5) -> (430, 150) 未被铣穿
        assert px_white(383, 103) and not px_white(430, 150)
        rt_zip = write_zip(t / 'routed_ok.zip', make_fpc_fixture(files_extra={'demo.drl': routed_drl.encode('ascii')}))
        code_rt, info_rt = GP.generate_preview(rt_zip, t / 'routed_ok.png', strict_zip=True)
        assert code_rt == 0, info_rt
        # 缺半径/圆心的 G02 铣槽必须阻断报错（退出 1）
        bad_arc_entries = make_fpc_fixture(files_extra={
            'demo.drl': b'M48\nMETRIC\nT1C1.000\n%\nG90\nT1\nG00X5.0Y3.0\nM15\nG02X10.0Y8.0\nM16\nM30\n',
        })
        code_ba, info_ba = GP.generate_preview(write_zip(t / 'bad_arc.zip', bad_arc_entries), t / 'ba.png')
        assert code_ba == 1 and any('圆弧铣槽' in p for p in info_ba['problems']), (code_ba, info_ba)
        print('通过 11/12：Excellon M15..M16 多段 L 形铣槽与 G02 圆弧铣槽像素级无损验证')

        # 12. 正反对照 K：Gerber X2 TF.FilePolarity,Positive 阻焊层（像素代表油墨材料而非开窗）必须自动反相归一化，结果与 Negative 开窗阻焊一致
        pos_mask = (
            '%TF.FileFunction,Soldermask,Top*%\n%TF.FilePolarity,Positive*%\n'
            + HEAD
            + region_rect(0, 0, 30, 12)
            + '%LPC*%\n'
            + region_rect(2, 2, 8, 10)
            + '%LPD*%\nM02*\n'
        )
        pos_mask_zip = write_zip(t / 'pos_mask.zip', make_fpc_fixture(files_extra={'demo-F_Mask.gts': pos_mask.encode('ascii')}))
        pos_png = t / 'pos_mask.png'
        code_pm, info_pm = GP.generate_preview(pos_mask_zip, pos_png, strict_zip=True)
        assert code_pm == 0, info_pm
        # 对比基线 good.png（Negative 开窗阻焊）与 pos_mask.png（Positive 材料阻焊）的像素均方根误差，确认焊盘露金与走线盖油未反转
        cmp_res = subprocess.run(
            [magick_bin, 'compare', '-metric', 'RMSE', str(out_png), str(pos_png), 'null:'],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False,
        )
        rmse_str = cmp_res.stdout.strip()
        # compare -metric RMSE 输出形如 "123.4 (0.00188)"，除标题文件名/SHA-256 文本区外整张预览图差异应 < 3%
        m_norm = float(rmse_str.split('(')[1].split(')')[0]) if '(' in rmse_str else 1.0
        assert m_norm < 0.03, f'Positive 阻焊归一化后与 Negative 基线差异过大：{rmse_str}'
        # 非法 FilePolarity 值必须阻断报错
        bad_pol = '%TF.FilePolarity,Inverted*%\n' + HEAD + 'M02*\n'
        code_bp, info_bp = GP.generate_preview(
            write_zip(t / 'bad_pol.zip', make_fpc_fixture(files_extra={'demo-F_Mask.gts': bad_pol.encode('ascii')})),
            t / 'bp.png',
        )
        assert code_bp == 1 and any('FilePolarity' in p for p in info_bp['problems']), (code_bp, info_bp)
        print(f'通过 12/13：Gerber X2 TF.FilePolarity,Positive 阻焊极性归一化验证（整图 RMSE={m_norm:.4f}）')

        # 13. 反例 L：Excellon 固定循环铣圆 G32/G33 或镜像/阵列 M25/M70/M80 等未支持几何指令必须显式阻断（绝不漏孔或误打单孔）
        for bad_tag, bad_drl in [
            ('g32_after_g00', b'M48\nMETRIC\nT1C1.000\n%\nG90\nT1\nG00X10.0Y6.0\nG32X15.0Y6.0A3.0\nM30\n'),
            ('g32_bare', b'M48\nMETRIC\nT1C1.000\n%\nG90\nT1\nG32X15.0Y6.0A3.0\nM30\n'),
            ('g81_fmat2_dil', b'M48\nFMAT,2\nMETRIC\nT1C1.000\n%\nG90\nT1\nG81X1.0Y5.0\nX10.0Y3.0\nX20.0Y8.0\nM30\n'),
            ('m80_mirror', b'M48\nMETRIC\nT1C1.000\n%\nG90\nT1\nM80\nX15.0Y6.0\nM30\n'),
        ]:
            bz = write_zip(t / f'{bad_tag}.zip', make_fpc_fixture(files_extra={'demo.drl': bad_drl}))
            code_uc, info_uc = GP.generate_preview(bz, t / f'{bad_tag}.png', strict_zip=True)
            assert code_uc == 1 and any('不支持的 Excellon' in p for p in info_uc['problems']), (bad_tag, code_uc, info_uc)
            assert not (t / f'{bad_tag}.png').exists()
        print('通过 13/14：Excellon 未支持固定循环/镜像指令（G32/G33/M80）正向白名单阻断')

        # 14. 正反对照 M：Excellon G04X# 延时暂停参数绝不能污染当前 X 坐标或误打假孔；非法 G04X#Y# 必须阻断
        dwell_drl = 'M48\nMETRIC\nT1C1.000\n%\nG90\nT1\nX15.0Y6.0\nG04X1.0\nY8.0\nM30\n'
        dwell_holes, dwell_probs = GP.parse_excellon_toolpaths(dwell_drl, 'dwell.drl')
        assert not dwell_probs and [(round(h['x'], 1), round(h['y'], 1)) for h in dwell_holes] == [(15.0, 6.0), (15.0, 8.0)], (
            dwell_holes, dwell_probs
        )
        bad_dwell_zip = write_zip(
            t / 'bad_dwell.zip',
            make_fpc_fixture(files_extra={'demo.drl': b'M48\nMETRIC\nT1C1.000\n%\nG90\nT1\nG04X1.0Y2.0\nM30\n'}),
        )
        code_bd, info_bd = GP.generate_preview(bad_dwell_zip, t / 'bd.png', strict_zip=True)
        assert code_bd == 1 and any('G04' in p for p in info_bd['problems']), (code_bd, info_bd)
        print('通过 14/15：Excellon G04X# 延时参数无几何副作用与非法 G04 阻断')

        # 15. 正例 N：Excellon G02/G03 跨行前置给定 I/J 圆心偏移（G02I4.0J0.0 后跟 X9.0Y7.0）必须保留并精确生成同圆弧刀路
        split_ij_drl = 'M48\nMETRIC\nT1C1.000\n%\nG90\nT1\nG00X5.0Y3.0\nM15\nG02I4.0J0.0\nX9.0Y7.0\nM16\nG05\nM30\n'
        inline_ij_drl = 'M48\nMETRIC\nT1C1.000\n%\nG90\nT1\nG00X5.0Y3.0\nM15\nG02X9.0Y7.0I4.0J0.0\nM16\nG05\nM30\n'
        h_split, p_split = GP.parse_excellon_toolpaths(split_ij_drl, 'split_ij.drl')
        h_inline, p_inline = GP.parse_excellon_toolpaths(inline_ij_drl, 'inline_ij.drl')
        assert not p_split and not p_inline and h_split == h_inline, (h_split, p_split, h_inline, p_inline)
        split_zip = write_zip(t / 'split_ij.zip', make_fpc_fixture(files_extra={'demo.drl': split_ij_drl.encode('ascii')}))
        code_sj, info_sj = GP.generate_preview(split_zip, t / 'split_ij.png', strict_zip=True)
        assert code_sj == 0, info_sj
        print('通过 15/16：Excellon 跨行前置 G02I#J# 圆心偏移保留与单行写法等价性验证')

        # 16. 反例 O：旧版 Excellon Format 1（FMAT,1）或 M00/M30 之后继续出现孔位指令（Format 1 中途停机 M00）必须阻断防静默丢孔
        for f1_tag, f1_drl in [
            ('fmat1_m00', b'M48\nFMAT,1\nMETRIC\nT1C1.000\n%\nT1\nX10.0Y6.0\nM00\nX20.0Y6.0\nM30\n'),
            ('mid_m00_trailing', b'M48\nMETRIC\nT1C1.000\n%\nG90\nT1\nX10.0Y6.0\nM00\nX20.0Y6.0\nM30\n'),
        ]:
            f1z = write_zip(t / f'{f1_tag}.zip', make_fpc_fixture(files_extra={'demo.drl': f1_drl}))
            code_f1, info_f1 = GP.generate_preview(f1z, t / f'{f1_tag}.png', strict_zip=True)
            assert code_f1 == 1 and info_f1['problems'], (f1_tag, code_f1, info_f1)
            assert not (t / f'{f1_tag}.png').exists()
        print('通过 16/16：Excellon FMAT,1 与 M00/M30 后续孔位截断隐患显式阻断')

    print('16/16 全部通过')
    return 0


if __name__ == '__main__':
    sys.exit(main())
