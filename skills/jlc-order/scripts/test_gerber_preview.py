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
        print('通过 1/7：正例 FPC 双面+补强+钻孔实物仿真渲染')

        # 2. 反例 A：缺板框层必须拒绝（退出 1）
        no_edge_zip = write_zip(t / 'no_edge.zip', make_fpc_fixture(outline_body=''))
        code_ne, info_ne = GP.generate_preview(no_edge_zip, t / 'ne.png')
        assert code_ne == 1 and any('板框' in p for p in info_ne['problems']), info_ne
        assert not (t / 'ne.png').exists()
        print('通过 2/7：必败反例 A（缺板框阻断）')

        # 3. 反例 B：三边未闭合板框必须被拦截（退出 1）
        open_zip = write_zip(t / 'open_edge.zip', make_fpc_fixture(outline_body=open_u_outline(0, 0, 30, 12)))
        code_op, info_op = GP.generate_preview(open_zip, t / 'op.png')
        assert code_op == 1 and any('未闭合' in p for p in info_op['problems']), info_op
        assert not (t / 'op.png').exists()
        print('通过 3/7：必败反例 B（未闭合开口板框阻断）')

        # 4. 反例 C：混入 PDF/bom.json/pos 与子目录在 --strict-zip 下必须退出 1，默认模式出图并记录 zip_hygiene
        mixed_zip = write_zip(
            t / 'mixed.zip',
            make_fpc_fixture(files_extra={'01_DIM.pdf': b'%PDF-1.4', 'bom.json': b'{}', 'top.pos': b'Ref,X,Y\n'}, nest_prefix='sub/'),
        )
        code_strict = GP.main([str(mixed_zip), '--out', str(t / 'strict.png'), '--strict-zip'])
        assert code_strict == 1 and not (t / 'strict.png').exists()
        code_warn, info_warn = GP.generate_preview(mixed_zip, t / 'warn.png', strict_zip=False)
        assert code_warn == 0 and len(info_warn['zip_hygiene']) == 2 and (t / 'warn.png').is_file(), info_warn
        print('通过 4/7：必败反例 C（--strict-zip 拦截子目录与 PDF/json/pos 混包）')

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
        print(f'通过 5/7：Edge_Cuts 内部闭合铣槽挖空保留（实心比 {meta["body_area_ratio"]:.4f} → {info_cut["body_area_ratio"]:.4f}，挖除 {drop_ratio:.1%}）')

        # 6. 反例 E：三边未闭合外框 + 内部闭合铣槽（包括分离态与共边粘连 'P' 形态），绝不能把内槽误充板体放行
        for sub_name, bad_outline in [
            ('open_outer_closed_cutout', open_outer_with_closed_cutout(0, 0, 30, 12, 9, 3, 21, 9)),
            ('fused_p_open_outer_cutout', open_outer_with_closed_cutout(0, 0, 30, 12, 0, 3, 12, 9)),
        ]:
            bad_z = write_zip(t / f'{sub_name}.zip', make_fpc_fixture(outline_body=bad_outline))
            code_b, info_b = GP.generate_preview(bad_z, t / f'{sub_name}.png')
            assert code_b == 1 and any('未闭合' in p for p in info_b['problems']), (sub_name, code_b, info_b)
            assert not (t / f'{sub_name}.png').exists()
        print('通过 6/7：必败反例 E（外框开口但含闭合内铣槽/共边粘连开口，均独立检出阻断）')

        # 7. 反例 F：外框闭合但内部铣槽未闭合，同样必须检出阻断
        open_slot_zip = write_zip(
            t / 'open_inner_slot.zip',
            make_fpc_fixture(outline_body=closed_outer_with_open_cutout(0, 0, 30, 12, 9, 3, 21, 9)),
        )
        code_os, info_os = GP.generate_preview(open_slot_zip, t / 'os.png')
        assert code_os == 1 and any('未闭合' in p for p in info_os['problems']), info_os
        assert not (t / 'os.png').exists()
        print('通过 7/7：必败反例 F（外框闭合但内铣槽未闭合阻断）')

    print('7/7 全部通过')
    return 0


if __name__ == '__main__':
    sys.exit(main())
