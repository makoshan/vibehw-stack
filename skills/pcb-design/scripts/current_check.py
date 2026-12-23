#!/usr/bin/env python3
"""KiCad 多层板电源/地网络直流压降、铜损与电流密度瓶颈（A/mm）求解器。

借鉴并重写自 hminhphi/kicad-pcb-workflow (MIT) 的 pcb-current-check，移除 PyMuPDF 依赖并扩展至 2/4/6+ 层板：
- 直接解析 .kicad_pcb 原生 S-expression（支持正背面任意角度封装焊盘、直/弧走线、通孔/盲埋孔与多层铺铜 filled_polygon，
  不修改源板一字节；若检测到目标网络含未填铜 zone 且本机有 kicad-cli，自动在临时副本重铺铜再读）；
- 按各层实际铜厚（--oz / --inner-oz 或板内 (setup (stackup ...))，外层默认 1 oz）与层间介质厚度构建二维网格电导 + 过孔串联桶壁电导，
  用雅可比预条件共轭梯度法（PCG）求解基尔霍夫直流电位场；
- 输出每个工况的最大压降 (mV)、整网铜损 (W)、最大线电流密度 (A/mm)、1oz 等效热应力密度 (A/mm @1oz)、超阈值面积 (mm²)
  与最热窄脖子物理坐标 (层, x, y mm)，并用纯标准库 zlib 直出多层并排热力图 PNG（零 Pillow/PyMuPDF 依赖）。

注意：本工具仅计算稳态直流铜皮薄片电阻（ρ = 1.72e-8 Ω·m，过孔镀铜壁厚 25 µm），不含交流趋肤效应、开关损耗、器件热阻与空气对流，
输出一律标明「直流计算值，非实测温升」。
"""

import argparse
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

import numpy as np

RHO_CU = 1.72e-8        # 退火铜电阻率 (Ω·m)
OZ_TO_M = 35e-6         # 1 oz 铜厚 (m)
VIA_PLATING_M = 25e-6   # 过孔孔壁镀铜厚度 (m)
SOLDERED_LEAD_G = 50.0  # 插装焊接引脚附加纵向电导 (S)


# ================================================================ 1. S-expression 迭代解析（零递归栈溢出风险）

def parse_sexpr(text):
    stack = [[]]
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch == '(':
            node = []
            stack[-1].append(node)
            stack.append(node)
            i += 1
        elif ch == ')':
            if len(stack) > 1:
                stack.pop()
            i += 1
        elif ch == '"':
            j = i + 1
            buf = []
            while j < n:
                c = text[j]
                if c == '\\' and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                elif c == '"':
                    j += 1
                    break
                else:
                    buf.append(c)
                    j += 1
            stack[-1].append(''.join(buf))
            i = j
        else:
            j = i
            while j < n and (not text[j].isspace()) and text[j] not in '()"':
                j += 1
            stack[-1].append(text[i:j])
            i = j
    return stack[0][0] if stack[0] else []


def find_children(node, tag):
    return [c for c in node[1:] if isinstance(c, list) and c and c[0] == tag]


def find_child(node, tag):
    for c in node[1:]:
        if isinstance(c, list) and c and c[0] == tag:
            return c
    return None


def _flt(tok, default=0.0):
    try:
        return float(tok)
    except (TypeError, ValueError):
        return default


# ================================================================ 2. KiCad 板几何与叠层提取

def kicad_rot(px, py, deg):
    """KiCad 板坐标旋转（Y 轴向下，角度逆时针为正）：dx = px*cos + py*sin, dy = -px*sin + py*cos。"""
    rad = math.radians(deg)
    c, s = math.cos(rad), math.sin(rad)
    return px * c + py * s, -px * s + py * c


def arc_3pt_polyline(p0, pm, p1, step_mm=0.15):
    x1, y1 = p0
    x2, y2 = pm
    x3, y3 = p1
    d = 2.0 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-9:
        return [p0, pm, p1]
    ux = ((x1 * x1 + y1 * y1) * (y2 - y3) + (x2 * x2 + y2 * y2) * (y3 - y1) + (x3 * x3 + y3 * y3) * (y1 - y2)) / d
    uy = ((x1 * x1 + y1 * y1) * (x3 - x2) + (x2 * x2 + y2 * y2) * (x1 - x3) + (x3 * x3 + y3 * y3) * (x2 - x1)) / d
    r = math.hypot(x1 - ux, y1 - uy)
    if r < 1e-6:
        return [p0, p1]
    a0 = math.atan2(y1 - uy, x1 - ux)
    am = math.atan2(y2 - uy, x2 - ux)
    a1 = math.atan2(y3 - uy, x3 - ux)
    ccw_m = (am - a0) % (2.0 * math.pi)
    ccw_1 = (a1 - a0) % (2.0 * math.pi)
    sweep = ccw_1 if ccw_m <= ccw_1 + 1e-9 else ccw_1 - 2.0 * math.pi
    n_seg = max(4, min(256, int(math.ceil(abs(sweep) * r / max(step_mm, 0.02)))))
    return [(ux + r * math.cos(a0 + sweep * k / n_seg), uy + r * math.sin(a0 + sweep * k / n_seg))
            for k in range(n_seg + 1)]


def find_kicad_cli():
    env_cli = os.environ.get('KICAD_CLI')
    if env_cli and Path(env_cli).is_file():
        return env_cli
    which_cli = shutil.which('kicad-cli')
    if which_cli:
        return which_cli
    mac_cli = Path('/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli')
    if mac_cli.is_file():
        return str(mac_cli)
    return None


def expand_layer_patterns(patterns, cu_layers):
    out = []
    cu_set = set(cu_layers)
    for pat in patterns:
        if pat == '*.Cu':
            for l in cu_layers:
                if l not in out:
                    out.append(l)
        elif pat == 'F&B.Cu':
            for l in (cu_layers[0], cu_layers[-1]):
                if l not in out:
                    out.append(l)
        elif pat.startswith('In') and '*' in pat:
            for l in cu_layers[1:-1]:
                if l not in out:
                    out.append(l)
        elif pat in cu_set and pat not in out:
            out.append(pat)
    return out


def load_kicad_board_model(board_path, allow_refill=True):
    board_path = Path(board_path).resolve()
    raw_text = board_path.read_text(encoding='utf-8')
    root = parse_sexpr(raw_text)
    if not root or root[0] != 'kicad_pcb':
        raise ValueError(f'{board_path}: 不是合法的 .kicad_pcb 文件')

    # 1) 铜层物理叠层顺序：KiCad 9/10 在 (layers ...) 中把 B.Cu 编号为 2、In1.Cu 编号为 4，
    #    严禁按内部整数 ID 排序把 B.Cu 插进内层之前；优先遵从 (setup (stackup ...)) 物理叠层，否则按 F.Cu -> In1..In30.Cu -> B.Cu 排序
    layers_node = find_child(root, 'layers')
    cu_id_map = {}
    if layers_node:
        for item in layers_node[1:]:
            if isinstance(item, list) and len(item) >= 2 and str(item[1]).endswith('.Cu'):
                cu_id_map[str(item[1])] = int(item[0])

    def _cu_phys_rank(nm):
        if nm == 'F.Cu':
            return (0, 0, nm)
        m_in = re.fullmatch(r'In(\d+)\.Cu', nm)
        if m_in:
            return (1, int(m_in.group(1)), nm)
        if nm == 'B.Cu':
            return (3, 0, nm)
        return (2, cu_id_map.get(nm, 999), nm)

    setup_node = find_child(root, 'setup')
    stackup_node = find_child(setup_node, 'stackup') if setup_node else None
    stackup_order = []
    if stackup_node:
        for item in stackup_node[1:]:
            if isinstance(item, list) and item and item[0] == 'layer' and len(item) >= 2:
                lnm = str(item[1])
                t_n = find_child(item, 'type')
                lt = str(t_n[1]).lower() if (t_n and len(t_n) >= 2) else ''
                if ('copper' in lt or lnm.endswith('.Cu')) and (not cu_id_map or lnm in cu_id_map) and lnm not in stackup_order:
                    stackup_order.append(lnm)

    if cu_id_map:
        rem = sorted([nm for nm in cu_id_map if nm not in stackup_order], key=_cu_phys_rank)
        cu_layers = (stackup_order + rem) if stackup_order else sorted(cu_id_map.keys(), key=_cu_phys_rank)
    else:
        cu_layers = stackup_order or ['F.Cu', 'B.Cu']
    layer_to_idx = {nm: idx for idx, nm in enumerate(cu_layers)}

    # 2) 板厚、各铜层铜厚与层间介质厚度
    board_thick_mm = 1.6
    gen_node = find_child(root, 'general')
    if gen_node:
        th_node = find_child(gen_node, 'thickness')
        if th_node and len(th_node) >= 2:
            board_thick_mm = max(0.05, _flt(th_node[1], 1.6))

    stackup_cu_mm = {}
    inter_dz_mm = []
    if stackup_node:
        seq_cu_seen = 0
        cur_diel = 0.0
        for item in stackup_node[1:]:
            if not (isinstance(item, list) and item and item[0] == 'layer' and len(item) >= 2):
                continue
            lname = str(item[1])
            t_node = find_child(item, 'type')
            th_node = find_child(item, 'thickness')
            ltype = str(t_node[1]).lower() if (t_node and len(t_node) >= 2) else ''
            th_val = _flt(th_node[1], 0.0) if (th_node and len(th_node) >= 2) else 0.0
            for sub in find_children(item, 'sublayer'):
                sth = find_child(sub, 'thickness')
                if sth and len(sth) >= 2:
                    th_val += _flt(sth[1], 0.0)
            if 'copper' in ltype or lname in layer_to_idx:
                if th_val > 0:
                    stackup_cu_mm[lname] = th_val
                if seq_cu_seen >= 1:
                    inter_dz_mm.append(max(0.02, cur_diel))
                cur_diel = 0.0
                seq_cu_seen += 1
            elif any(k in ltype for k in ('core', 'prepreg', 'dielectric')):
                cur_diel += max(0.0, th_val)

    n_cu = len(cu_layers)
    if len(inter_dz_mm) != max(0, n_cu - 1):
        avg_dz = board_thick_mm / max(1, n_cu - 1)
        inter_dz_mm = [max(0.02, avg_dz)] * max(0, n_cu - 1)

    # 3) 网络表：(net 1 "GND")
    net_id_to_name = {0: ''}
    all_net_names = set()
    for n_node in find_children(root, 'net'):
        if len(n_node) >= 3:
            nid = int(_flt(n_node[1], 0))
            nname = str(n_node[2])
            net_id_to_name[nid] = nname
            if nname:
                all_net_names.add(nname)

    def parse_item_net(node):
        nn = find_child(node, 'net_name')
        if nn and len(nn) >= 2 and str(nn[1]):
            all_net_names.add(str(nn[1]))
            return str(nn[1])
        n_sub = find_child(node, 'net')
        if not n_sub or len(n_sub) < 2:
            return ''
        if len(n_sub) >= 3:
            nm = str(n_sub[2])
            if nm:
                all_net_names.add(nm)
            return nm
        tok = str(n_sub[1])
        if re.fullmatch(r'[+-]?\d+', tok):
            return net_id_to_name.get(int(tok), '')
        if tok:
            all_net_names.add(tok)
        return tok

    # 4) 检查是否存在未填铜的铜区（若有且允许重铺，在隔离临时目录调用 kicad-cli 重铺后再读，绝不改动源板）
    zones_raw = find_children(root, 'zone')
    has_unfilled_cu_zone = False
    for zn in zones_raw:
        if find_child(zn, 'keepout') is not None:
            continue
        z_net = parse_item_net(zn)
        if not z_net:
            continue
        l_toks = []
        ln_single = find_child(zn, 'layer')
        if ln_single and len(ln_single) >= 2:
            l_toks.append(str(ln_single[1]))
        ln_multi = find_child(zn, 'layers')
        if ln_multi:
            l_toks.extend(str(x) for x in ln_multi[1:])
        if expand_layer_patterns(l_toks, cu_layers) and not find_children(zn, 'filled_polygon'):
            has_unfilled_cu_zone = True
            break

    refilled_in_temp = False
    if has_unfilled_cu_zone and allow_refill:
        cli = find_kicad_cli()
        if cli:
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                tmp_pcb = td_p / board_path.name
                shutil.copy2(board_path, tmp_pcb)
                for ext in ('.kicad_pro', '.kicad_dru'):
                    sib = board_path.with_suffix(ext)
                    if sib.is_file():
                        shutil.copy2(sib, td_p / sib.name)
                subprocess.run(
                    [cli, 'pcb', 'drc', '--refill-zones', '--save-board', '-o', str(td_p / 'drc.json'), str(tmp_pcb)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=180,
                )
                new_text = tmp_pcb.read_text(encoding='utf-8')
                new_root = parse_sexpr(new_text)
                if new_root and new_root[0] == 'kicad_pcb':
                    root = new_root
                    zones_raw = find_children(root, 'zone')
                    refilled_in_temp = True

    # 5) 提取板框包围盒（含圆弧极值点、整圆板框与封装内 Edge.Cuts 图元）、焊盘、走线、过孔与铺铜
    def _collect_outline_geom_pts(gn, xform_fn=None):
        out_p = []
        gtag_local = str(gn[0])
        tx = xform_fn if xform_fn is not None else (lambda px, py: (px, py))
        st_n = find_child(gn, 'start')
        md_n = find_child(gn, 'mid')
        en_n = find_child(gn, 'end')
        cn_n = find_child(gn, 'center')
        rd_n = find_child(gn, 'radius')
        if gtag_local in ('gr_arc', 'fp_arc') and st_n and md_n and en_n and len(st_n) >= 3 and len(md_n) >= 3 and len(en_n) >= 3:
            pa = tx(_flt(st_n[1]), _flt(st_n[2]))
            pm = tx(_flt(md_n[1]), _flt(md_n[2]))
            pb = tx(_flt(en_n[1]), _flt(en_n[2]))
            out_p.extend(arc_3pt_polyline(pa, pm, pb))
            return out_p
        if gtag_local in ('gr_circle', 'fp_circle') and cn_n and len(cn_n) >= 3 and ((en_n and len(en_n) >= 3) or (rd_n and len(rd_n) >= 2)):
            lcx, lcy = _flt(cn_n[1]), _flt(cn_n[2])
            bcx, bcy = tx(lcx, lcy)
            if rd_n and len(rd_n) >= 2:
                rad = abs(_flt(rd_n[1]))
            else:
                bex, bey = tx(_flt(en_n[1]), _flt(en_n[2]))
                rad = math.hypot(bex - bcx, bey - bcy)
            out_p.extend([(bcx - rad, bcy - rad), (bcx + rad, bcy + rad)])
            return out_p
        for ptag in ('start', 'mid', 'end', 'center'):
            pn = find_child(gn, ptag)
            if pn and len(pn) >= 3:
                out_p.append(tx(_flt(pn[1]), _flt(pn[2])))
        pts_n = find_child(gn, 'pts')
        if pts_n:
            for xy in find_children(pts_n, 'xy'):
                if len(xy) >= 3:
                    out_p.append(tx(_flt(xy[1]), _flt(xy[2])))
        return out_p

    edge_pts = []
    for gtag in ('gr_line', 'gr_rect', 'gr_arc', 'gr_circle', 'gr_poly'):
        for gn in find_children(root, gtag):
            ln = find_child(gn, 'layer')
            if ln and len(ln) >= 2 and str(ln[1]) == 'Edge.Cuts':
                edge_pts.extend(_collect_outline_geom_pts(gn))

    footprints = {}
    pads = []
    all_cu_pts = []
    for fp_node in find_children(root, 'footprint') + find_children(root, 'module'):
        at_n = find_child(fp_node, 'at')
        fx = _flt(at_n[1]) if (at_n and len(at_n) >= 2) else 0.0
        fy = _flt(at_n[2]) if (at_n and len(at_n) >= 3) else 0.0
        frot = _flt(at_n[3]) if (at_n and len(at_n) >= 4) else 0.0
        ref = ''
        val = ''
        for prop in find_children(fp_node, 'property'):
            if len(prop) >= 3 and prop[1] == 'Reference':
                ref = str(prop[2])
            elif len(prop) >= 3 and prop[1] == 'Value':
                val = str(prop[2])
        if not ref:
            for ft in find_children(fp_node, 'fp_text'):
                if len(ft) >= 3 and ft[1] == 'reference':
                    ref = str(ft[2])
                elif len(ft) >= 3 and ft[1] == 'value':
                    val = str(ft[2])
        if not ref:
            continue
        fp_name = str(fp_node[1]) if len(fp_node) >= 2 else ''
        for fgtag in ('fp_line', 'fp_rect', 'fp_arc', 'fp_circle', 'fp_poly'):
            for fgn in find_children(fp_node, fgtag):
                fln = find_child(fgn, 'layer')
                if fln and len(fln) >= 2 and str(fln[1]) == 'Edge.Cuts':
                    edge_pts.extend(_collect_outline_geom_pts(
                        fgn, lambda lx, ly, _fx=fx, _fy=fy, _fr=frot: (_fx + kicad_rot(lx, ly, _fr)[0], _fy + kicad_rot(lx, ly, _fr)[1])
                    ))
        fp_pads = []
        for p_node in find_children(fp_node, 'pad'):
            if len(p_node) < 4:
                continue
            p_num = str(p_node[1])
            p_type = str(p_node[2])   # smd | thru_hole | np_thru_hole | connect
            p_shape = str(p_node[3])  # circle | rect | roundrect | oval | trapezoid | custom
            pat = find_child(p_node, 'at')
            lpx = _flt(pat[1]) if (pat and len(pat) >= 2) else 0.0
            lpy = _flt(pat[2]) if (pat and len(pat) >= 3) else 0.0
            prot = _flt(pat[3]) if (pat and len(pat) >= 4) else 0.0
            dx_b, dy_b = kicad_rot(lpx, lpy, frot)
            bx, by = fx + dx_b, fy + dy_b

            sz_n = find_child(p_node, 'size')
            sx = _flt(sz_n[1], 0.1) if (sz_n and len(sz_n) >= 2) else 0.1
            sy = _flt(sz_n[2], sx) if (sz_n and len(sz_n) >= 3) else sx

            rd_delta_n = find_child(p_node, 'rect_delta')
            rect_dx = _flt(rd_delta_n[1], 0.0) if (rd_delta_n and len(rd_delta_n) >= 2) else 0.0
            rect_dy = _flt(rd_delta_n[2], 0.0) if (rd_delta_n and len(rd_delta_n) >= 3) else 0.0
            rr_n = find_child(p_node, 'roundrect_rratio')
            rr_ratio = max(0.0, min(0.5, _flt(rr_n[1], 0.25))) if (rr_n and len(rr_n) >= 2) else (0.25 if p_shape == 'roundrect' else 0.0)

            dr_n = find_child(p_node, 'drill')
            drill_x = drill_y = 0.0
            off_x = off_y = 0.0
            if dr_n and len(dr_n) >= 2:
                toks = [t for t in dr_n[1:] if not isinstance(t, list)]
                if toks and toks[0] == 'oval':
                    drill_x = _flt(toks[1]) if len(toks) >= 2 else 0.0
                    drill_y = _flt(toks[2], drill_x) if len(toks) >= 3 else drill_x
                elif toks:
                    drill_x = drill_y = _flt(toks[0], 0.0)
                off_n = find_child(dr_n, 'offset')
                if off_n and len(off_n) >= 3:
                    off_x, off_y = _flt(off_n[1]), _flt(off_n[2])

            odx, ody = kicad_rot(off_x, off_y, prot)
            cu_cx, cu_cy = bx + odx, by + ody

            ly_n = find_child(p_node, 'layers')
            p_layers = expand_layer_patterns([str(x) for x in (ly_n[1:] if ly_n else [])], cu_layers)
            p_net = parse_item_net(p_node)

            anchor_shape = 'rect'
            opts_n = find_child(p_node, 'options')
            if opts_n:
                anc_n = find_child(opts_n, 'anchor')
                if anc_n and len(anc_n) >= 2:
                    anchor_shape = str(anc_n[1])

            def _pad_pt_to_board(lx_mm, ly_mm):
                rx, ry = kicad_rot(lx_mm, ly_mm, prot)
                return (cu_cx + rx, cu_cy + ry)

            custom_polys = []
            custom_Strokes = []  # [(pts_list, width_mm), ...]
            custom_disks = []    # [(cx_mm, cy_mm, rad_mm), ...]
            unsupported_prims = []
            prims_n = find_child(p_node, 'primitives')
            if prims_n:
                for prim_item in prims_n[1:]:
                    if not (isinstance(prim_item, list) and prim_item):
                        continue
                    ptag = str(prim_item[0])
                    wd_n = find_child(prim_item, 'width')
                    pw = max(0.0, _flt(wd_n[1], 0.0)) if (wd_n and len(wd_n) >= 2) else 0.0
                    fl_n = find_child(prim_item, 'fill')
                    fl_tok = str(fl_n[1]).lower() if (fl_n and len(fl_n) >= 2) else 'yes'
                    is_filled = fl_tok not in ('none', 'no', 'false')

                    if ptag == 'gr_poly':
                        pts_n = find_child(prim_item, 'pts')
                        poly_b = [_pad_pt_to_board(_flt(xy[1]), _flt(xy[2]))
                                  for xy in (find_children(pts_n, 'xy') if pts_n else ()) if len(xy) >= 3]
                        if len(poly_b) >= 3:
                            if is_filled:
                                custom_polys.append(poly_b)
                            if pw > 0.0 or not is_filled:
                                custom_Strokes.append((poly_b + [poly_b[0]], max(pw, 0.02)))
                            for qx, qy in poly_b:
                                all_cu_pts.extend([(qx - pw, qy - pw), (qx + pw, qy + pw)])
                    elif ptag == 'gr_line':
                        st_n = find_child(prim_item, 'start')
                        en_n = find_child(prim_item, 'end')
                        if st_n and en_n and len(st_n) >= 3 and len(en_n) >= 3:
                            pa = _pad_pt_to_board(_flt(st_n[1]), _flt(st_n[2]))
                            pb = _pad_pt_to_board(_flt(en_n[1]), _flt(en_n[2]))
                            w_eff = max(pw, 0.02)
                            custom_Strokes.append(([pa, pb], w_eff))
                            all_cu_pts.extend([(pa[0] - w_eff, pa[1] - w_eff), (pa[0] + w_eff, pa[1] + w_eff),
                                               (pb[0] - w_eff, pb[1] - w_eff), (pb[0] + w_eff, pb[1] + w_eff)])
                    elif ptag == 'gr_arc':
                        st_n = find_child(prim_item, 'start')
                        md_n = find_child(prim_item, 'mid')
                        en_n = find_child(prim_item, 'end')
                        if st_n and md_n and en_n and len(st_n) >= 3 and len(md_n) >= 3 and len(en_n) >= 3:
                            pa = _pad_pt_to_board(_flt(st_n[1]), _flt(st_n[2]))
                            pm_pt = _pad_pt_to_board(_flt(md_n[1]), _flt(md_n[2]))
                            pb = _pad_pt_to_board(_flt(en_n[1]), _flt(en_n[2]))
                            apts = arc_3pt_polyline(pa, pm_pt, pb)
                            w_eff = max(pw, 0.02)
                            custom_Strokes.append((apts, w_eff))
                            for qx, qy in apts:
                                all_cu_pts.extend([(qx - w_eff, qy - w_eff), (qx + w_eff, qy + w_eff)])
                    elif ptag == 'gr_circle':
                        cn_n = find_child(prim_item, 'center')
                        en_n = find_child(prim_item, 'end')
                        rd_n = find_child(prim_item, 'radius')
                        if cn_n and len(cn_n) >= 3 and ((en_n and len(en_n) >= 3) or (rd_n and len(rd_n) >= 2)):
                            lcx, lcy = _flt(cn_n[1]), _flt(cn_n[2])
                            rad_c = _flt(rd_n[1]) if (rd_n and len(rd_n) >= 2) else math.hypot(_flt(en_n[1]) - lcx, _flt(en_n[2]) - lcy)
                            bcx, bcy = _pad_pt_to_board(lcx, lcy)
                            if is_filled:
                                r_tot = rad_c + 0.5 * pw
                                custom_disks.append((bcx, bcy, max(r_tot, 0.01)))
                            else:
                                w_eff = max(pw, 0.02)
                                ring_pts = [(bcx + rad_c * math.cos(2.0 * math.pi * k / 48),
                                             bcy + rad_c * math.sin(2.0 * math.pi * k / 48)) for k in range(49)]
                                custom_Strokes.append((ring_pts, w_eff))
                                r_tot = rad_c + 0.5 * w_eff
                            all_cu_pts.extend([(bcx - r_tot, bcy - r_tot), (bcx + r_tot, bcy + r_tot)])
                    elif ptag == 'gr_rect':
                        st_n = find_child(prim_item, 'start')
                        en_n = find_child(prim_item, 'end')
                        if st_n and en_n and len(st_n) >= 3 and len(en_n) >= 3:
                            x1, y1, x2, y2 = _flt(st_n[1]), _flt(st_n[2]), _flt(en_n[1]), _flt(en_n[2])
                            rcorners = [_pad_pt_to_board(px, py) for px, py in ((x1, y1), (x2, y1), (x2, y2), (x1, y2))]
                            if is_filled:
                                custom_polys.append(rcorners)
                            if pw > 0.0 or not is_filled:
                                custom_Strokes.append((rcorners + [rcorners[0]], max(pw, 0.02)))
                            for qx, qy in rcorners:
                                all_cu_pts.extend([(qx - pw, qy - pw), (qx + pw, qy + pw)])
                    elif ptag in ('layer', 'Uuid', 'uuid', 'tstamp'):
                        continue
                    else:
                        unsupported_prims.append(ptag)

            pad_rec = {
                'ref': ref, 'num': p_num, 'type': p_type, 'shape': p_shape,
                'anchor_shape': anchor_shape,
                'drill_x_mm': bx, 'drill_y_mm': by,
                'cx': cu_cx, 'cy': cu_cy, 'sx': sx, 'sy': sy, 'rot': prot,
                'rect_dx': rect_dx, 'rect_dy': rect_dy, 'rr_ratio': rr_ratio,
                'drill_dx': drill_x, 'drill_dy': drill_y,
                'layers': p_layers, 'net': p_net,
                'custom_polys': custom_polys,
                'custom_strokes': custom_Strokes,
                'custom_disks': custom_disks,
                'unsupported_prims': unsupported_prims,
                'value': val, 'footprint': fp_name,
            }
            if p_layers:
                pads.append(pad_rec)
                fp_pads.append(pad_rec)
                r_env = 0.5 * math.hypot(sx + abs(rect_dy), sy + abs(rect_dx))
                all_cu_pts.extend([(cu_cx - r_env, cu_cy - r_env), (cu_cx + r_env, cu_cy + r_env)])
        footprints[ref] = fp_pads

    tracks = []  # dict(pts=[(x,y),...], width=w, layer=lname, net=net)
    for seg in find_children(root, 'segment'):
        st = find_child(seg, 'start')
        en = find_child(seg, 'end')
        wd = find_child(seg, 'width')
        ln = find_child(seg, 'layer')
        if not (st and en and wd and ln and len(st) >= 3 and len(en) >= 3 and len(wd) >= 2 and len(ln) >= 2):
            continue
        lname = str(ln[1])
        if lname not in layer_to_idx:
            continue
        p0 = (_flt(st[1]), _flt(st[2]))
        p1 = (_flt(en[1]), _flt(en[2]))
        w = max(0.01, _flt(wd[1], 0.1))
        tracks.append({'pts': [p0, p1], 'width': w, 'layer': lname, 'net': parse_item_net(seg)})
        all_cu_pts.extend([(p0[0] - w, p0[1] - w), (p0[0] + w, p0[1] + w),
                           (p1[0] - w, p1[1] - w), (p1[0] + w, p1[1] + w)])

    for arc in find_children(root, 'arc'):
        st = find_child(arc, 'start')
        md = find_child(arc, 'mid')
        en = find_child(arc, 'end')
        wd = find_child(arc, 'width')
        ln = find_child(arc, 'layer')
        if not (st and md and en and wd and ln and len(st) >= 3 and len(md) >= 3 and len(en) >= 3):
            continue
        lname = str(ln[1])
        if lname not in layer_to_idx:
            continue
        w = max(0.01, _flt(wd[1], 0.1))
        pts = arc_3pt_polyline((_flt(st[1]), _flt(st[2])), (_flt(md[1]), _flt(md[2])), (_flt(en[1]), _flt(en[2])))
        tracks.append({'pts': pts, 'width': w, 'layer': lname, 'net': parse_item_net(arc)})
        for px, py in pts:
            all_cu_pts.extend([(px - w, py - w), (px + w, py + w)])

    vias = []  # dict(x, y, size, drill, lo_idx, hi_idx, net)
    for vn in find_children(root, 'via'):
        at_n = find_child(vn, 'at')
        sz_n = find_child(vn, 'size')
        dr_n = find_child(vn, 'drill')
        ly_n = find_child(vn, 'layers')
        if not (at_n and sz_n and dr_n and len(at_n) >= 3 and len(sz_n) >= 2 and len(dr_n) >= 2):
            continue
        vx, vy = _flt(at_n[1]), _flt(at_n[2])
        vsize = max(0.05, _flt(sz_n[1], 0.45))
        vdrill = max(0.02, _flt(dr_n[1], 0.25))
        if ly_n and len(ly_n) >= 3 and str(ly_n[1]) in layer_to_idx and str(ly_n[2]) in layer_to_idx:
            i0, i1 = layer_to_idx[str(ly_n[1])], layer_to_idx[str(ly_n[2])]
            lo_i, hi_i = min(i0, i1), max(i0, i1)
        else:
            lo_i, hi_i = 0, n_cu - 1
        vias.append({
            'x': vx, 'y': vy, 'size': vsize, 'drill': vdrill,
            'lo_idx': lo_i, 'hi_idx': hi_i, 'net': parse_item_net(vn),
        })
        all_cu_pts.extend([(vx - vsize, vy - vsize), (vx + vsize, vy + vsize)])

    zones = []  # dict(net, layer, polys=[[(x,y),...]], unfilled=bool)
    for zn in zones_raw:
        if find_child(zn, 'keepout') is not None:
            continue
        znet = parse_item_net(zn)
        l_toks = []
        ln_s = find_child(zn, 'layer')
        if ln_s and len(ln_s) >= 2:
            l_toks.append(str(ln_s[1]))
        ln_m = find_child(zn, 'layers')
        if ln_m:
            l_toks.extend(str(x) for x in ln_m[1:])
        z_layers = expand_layer_patterns(l_toks, cu_layers)
        if not z_layers:
            continue
        fps_nodes = find_children(zn, 'filled_polygon')
        if not fps_nodes:
            for zl in z_layers:
                zones.append({'net': znet, 'layer': zl, 'polys': [], 'unfilled': True})
            continue
        by_layer = {}
        for fpn in fps_nodes:
            fln = find_child(fpn, 'layer')
            flayer = str(fln[1]) if (fln and len(fln) >= 2) else z_layers[0]
            if flayer not in layer_to_idx:
                continue
            pts_n = find_child(fpn, 'pts')
            if not pts_n:
                continue
            poly = [(_flt(xy[1]), _flt(xy[2])) for xy in find_children(pts_n, 'xy') if len(xy) >= 3]
            if len(poly) >= 3:
                by_layer.setdefault(flayer, []).append(poly)
                all_cu_pts.extend(poly)
        for flayer, plist in by_layer.items():
            zones.append({'net': znet, 'layer': flayer, 'polys': plist, 'unfilled': False})

    # 联合板框轮廓采样点与全板铜图元包络，防止圆弧板框极值点之外或伸出板框的焊盘被栅格裁剪
    ref_pts = edge_pts + all_cu_pts
    if not ref_pts:
        raise ValueError(f'{board_path}: 未检出任何板框或铜几何')
    bbox = (
        min(p[0] for p in ref_pts), min(p[1] for p in ref_pts),
        max(p[0] for p in ref_pts), max(p[1] for p in ref_pts),
    )

    return {
        'path': str(board_path),
        'cu_layers': cu_layers,
        'layer_to_idx': layer_to_idx,
        'board_thick_mm': board_thick_mm,
        'stackup_cu_mm': stackup_cu_mm,
        'inter_dz_mm': inter_dz_mm,
        'all_nets': all_net_names,
        'footprints': footprints,
        'pads': pads,
        'tracks': tracks,
        'vias': vias,
        'zones': zones,
        'bbox': bbox,
        'refilled_in_temp': refilled_in_temp,
    }


# ================================================================ 3. 纯 NumPy 铜几何栅格化（零 PyMuPDF 依赖）

def raster_capsule(mask_2d, ox, oy, res, x0, y0, x1, y1, radius):
    ny, nx = mask_2d.shape
    c0 = max(0, int(math.floor((min(x0, x1) - radius - ox) / res)))
    c1 = min(nx - 1, int(math.ceil((max(x0, x1) + radius - ox) / res)))
    r0 = max(0, int(math.floor((min(y0, y1) - radius - oy) / res)))
    r1 = min(ny - 1, int(math.ceil((max(y0, y1) + radius - oy) / res)))
    if c0 > c1 or r0 > r1:
        return
    xs = ox + (np.arange(c0, c1 + 1, dtype=np.float64) + 0.5) * res
    ys = oy + (np.arange(r0, r1 + 1, dtype=np.float64) + 0.5) * res
    gx, gy = np.meshgrid(xs, ys)
    dx, dy = x1 - x0, y1 - y0
    l2 = dx * dx + dy * dy
    if l2 <= 1e-18:
        dist2 = (gx - x0) ** 2 + (gy - y0) ** 2
    else:
        t = np.clip(((gx - x0) * dx + (gy - y0) * dy) / l2, 0.0, 1.0)
        px = x0 + t * dx
        py = y0 + t * dy
        dist2 = (gx - px) ** 2 + (gy - py) ** 2
    mask_2d[r0:r1 + 1, c0:c1 + 1] |= (dist2 <= (radius + 1e-9) ** 2)
    # 细于栅格步长的走线（如 0.1 mm 栅格上的 0.08–0.10 mm BGA 扇出线）补中心线采样防漏格断线
    if radius < 0.55 * res:
        seg_len = math.sqrt(l2)
        n_s = max(1, int(math.ceil(seg_len / max(0.35 * res, 1e-6))))
        ts = np.linspace(0.0, 1.0, n_s + 1)
        rs_s = np.clip(np.floor((y0 + ts * dy - oy) / res).astype(np.int32), 0, ny - 1)
        cs_s = np.clip(np.floor((x0 + ts * dx - ox) / res).astype(np.int32), 0, nx - 1)
        mask_2d[rs_s, cs_s] = True


def raster_rot_rect(mask_2d, ox, oy, res, cx, cy, sx, sy, rot_deg, oval=False):
    if oval:
        if sx >= sy:
            half_s = 0.5 * (sx - sy)
            ax, ay = kicad_rot(-half_s, 0.0, rot_deg)
            bx, by = kicad_rot(half_s, 0.0, rot_deg)
            raster_capsule(mask_2d, ox, oy, res, cx + ax, cy + ay, cx + bx, cy + by, 0.5 * sy)
        else:
            half_s = 0.5 * (sy - sx)
            ax, ay = kicad_rot(0.0, -half_s, rot_deg)
            bx, by = kicad_rot(0.0, half_s, rot_deg)
            raster_capsule(mask_2d, ox, oy, res, cx + ax, cy + ay, cx + bx, cy + by, 0.5 * sx)
        return
    ny, nx = mask_2d.shape
    rmax = 0.5 * math.hypot(sx, sy)
    c0 = max(0, int(math.floor((cx - rmax - ox) / res)))
    c1 = min(nx - 1, int(math.ceil((cx + rmax - ox) / res)))
    r0 = max(0, int(math.floor((cy - rmax - oy) / res)))
    r1 = min(ny - 1, int(math.ceil((cy + rmax - oy) / res)))
    if c0 > c1 or r0 > r1:
        return
    xs = ox + (np.arange(c0, c1 + 1, dtype=np.float64) + 0.5) * res - cx
    ys = oy + (np.arange(r0, r1 + 1, dtype=np.float64) + 0.5) * res - cy
    gx, gy = np.meshgrid(xs, ys)
    # 逆变换回焊盘局部系：dx = ux*cos + uy*sin, dy = -ux*sin + uy*cos => ux = dx*cos - dy*sin, uy = dx*sin + dy*cos
    rad = math.radians(rot_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    ux = gx * ca - gy * sa
    uy = gx * sa + gy * ca
    mask_2d[r0:r1 + 1, c0:c1 + 1] |= (np.abs(ux) <= 0.5 * sx + 1e-9) & (np.abs(uy) <= 0.5 * sy + 1e-9)


def raster_polygon(mask_2d, ox, oy, res, poly):
    """扫描线奇偶填充任意闭合多边形（兼容 KiCad filled_polygon 钥匙孔带洞多边形）。"""
    if len(poly) < 3:
        return
    ny, nx = mask_2d.shape
    pts = np.asarray(poly, dtype=np.float64)
    min_y, max_y = float(pts[:, 1].min()), float(pts[:, 1].max())
    r0 = max(0, int(math.floor((min_y - oy) / res)))
    r1 = min(ny - 1, int(math.ceil((max_y - oy) / res)))
    if r0 > r1:
        return
    p0 = pts
    p1 = np.roll(pts, -1, axis=0)
    y0s, y1s = p0[:, 1], p1[:, 1]
    x0s, x1s = p0[:, 0], p1[:, 0]
    non_horiz = np.abs(y1s - y0s) > 1e-12
    y0s, y1s, x0s, x1s = y0s[non_horiz], y1s[non_horiz], x0s[non_horiz], x1s[non_horiz]
    if len(y0s) == 0:
        return
    ymin_e = np.minimum(y0s, y1s)
    ymax_e = np.maximum(y0s, y1s)
    slopes = (x1s - x0s) / (y1s - y0s)

    for r in range(r0, r1 + 1):
        yc = oy + (r + 0.5) * res + 1e-9  # 微小偏移避开顶点退化重数
        act = (ymin_e <= yc) & (yc < ymax_e)
        if not np.any(act):
            continue
        x_ints = np.sort(x0s[act] + (yc - y0s[act]) * slopes[act])
        for k in range(0, len(x_ints) - 1, 2):
            xa, xb = float(x_ints[k]), float(x_ints[k + 1])
            ca = max(0, int(math.ceil((xa - ox) / res - 0.5)))
            cb = min(nx - 1, int(math.floor((xb - ox) / res - 0.5)))
            if ca <= cb:
                mask_2d[r, ca:cb + 1] = True


def raster_pad_into(mask_2d, ox, oy, res, pad):
    if pad.get('unsupported_prims'):
        raise ValueError(
            f"焊盘 {pad['ref']}.{pad['num']} 含未支持的自定义图元 {sorted(set(pad['unsupported_prims']))}，拒绝按残缺几何求解"
        )
    shape = pad['shape']
    eff_shape = pad.get('anchor_shape', 'rect') if shape == 'custom' else shape
    if eff_shape == 'circle':
        raster_capsule(mask_2d, ox, oy, res, pad['cx'], pad['cy'], pad['cx'], pad['cy'], 0.5 * pad['sx'])
    elif eff_shape == 'oval':
        raster_rot_rect(mask_2d, ox, oy, res, pad['cx'], pad['cy'], pad['sx'], pad['sy'], pad['rot'], oval=True)
    elif eff_shape == 'rect':
        raster_rot_rect(mask_2d, ox, oy, res, pad['cx'], pad['cy'], pad['sx'], pad['sy'], pad['rot'], oval=False)
    elif eff_shape == 'roundrect':
        sx, sy = pad['sx'], pad['sy']
        rc = min(0.5 * sx, 0.5 * sy, pad.get('rr_ratio', 0.25) * min(sx, sy))
        if rc <= 0.25 * res:
            raster_rot_rect(mask_2d, ox, oy, res, pad['cx'], pad['cy'], sx, sy, pad['rot'], oval=False)
        else:
            hx, hy = 0.5 * sx - rc, 0.5 * sy - rc
            corners_c = [
                (hx, hy, 0.0, 0.5 * math.pi),
                (-hx, hy, 0.5 * math.pi, math.pi),
                (-hx, -hy, math.pi, 1.5 * math.pi),
                (hx, -hy, 1.5 * math.pi, 2.0 * math.pi),
            ]
            poly_rr = []
            for ccx, ccy, a0, a1 in corners_c:
                for step_i in range(7):
                    ang = a0 + (a1 - a0) * step_i / 6.0
                    rx, ry = kicad_rot(ccx + rc * math.cos(ang), ccy + rc * math.sin(ang), pad['rot'])
                    poly_rr.append((pad['cx'] + rx, pad['cy'] + ry))
            raster_polygon(mask_2d, ox, oy, res, poly_rr)
    elif eff_shape == 'trapezoid':
        # 经 KiCad 10 kicad-cli Outline4P 实测验证：rect_delta.x 锥化左右两侧高度，rect_delta.y 锥化上下两侧宽度
        sx, sy = pad['sx'], pad['sy']
        ddx, ddy = pad.get('rect_dx', 0.0), pad.get('rect_dy', 0.0)
        w_top = max(0.0, sx - ddy)
        w_bot = max(0.0, sx + ddy)
        h_left = max(0.0, sy + ddx)
        h_right = max(0.0, sy - ddx)
        local_4 = [
            (-0.5 * w_top, -0.5 * h_left),
            (0.5 * w_top, -0.5 * h_right),
            (0.5 * w_bot, 0.5 * h_right),
            (-0.5 * w_bot, 0.5 * h_left),
        ]
        poly_trap = [(pad['cx'] + kicad_rot(lx, ly, pad['rot'])[0],
                      pad['cy'] + kicad_rot(lx, ly, pad['rot'])[1]) for lx, ly in local_4]
        raster_polygon(mask_2d, ox, oy, res, poly_trap)
    else:
        raise ValueError(f"焊盘 {pad['ref']}.{pad['num']} 使用了未支持的焊盘形状 {eff_shape!r}")
    for cpoly in pad.get('custom_polys', ()):
        raster_polygon(mask_2d, ox, oy, res, cpoly)
    for pts_s, w_s in pad.get('custom_strokes', ()):
        rad_s = 0.5 * w_s
        for k in range(len(pts_s) - 1):
            raster_capsule(mask_2d, ox, oy, res, pts_s[k][0], pts_s[k][1], pts_s[k + 1][0], pts_s[k + 1][1], rad_s)
    for dcx, dcy, drad in pad.get('custom_disks', ()):
        raster_capsule(mask_2d, ox, oy, res, dcx, dcy, dcx, dcy, drad)


# ================================================================ 4. 多层直流电导场构建与 PCG 共轭梯度求解

def resolve_net_name(board, requested):
    all_nets = board['all_nets']
    if requested in all_nets:
        return requested
    stripped = requested.lstrip('/')
    cands = [nm for nm in all_nets if nm in (stripped, '/' + stripped)]
    if len(cands) == 1:
        return cands[0]
    if len(cands) > 1:
        raise ValueError(f'网络名 {requested!r} 存在歧义（板上同时存在 {sorted(cands)}），请写精确全名')
    raise ValueError(f'板上不存在网络 {requested!r}')


def resolve_layer_copper_oz(board, outer_oz_arg, inner_oz_arg):
    cu_layers = board['cu_layers']
    stackup_cu = board['stackup_cu_mm']
    oz_per_layer = []
    sources = []
    for idx, lname in enumerate(cu_layers):
        is_outer = (idx == 0 or idx == len(cu_layers) - 1)
        if is_outer and outer_oz_arg is not None:
            oz_per_layer.append(float(outer_oz_arg))
            sources.append(f'{lname}:{outer_oz_arg:g}oz(--oz)')
        elif (not is_outer) and inner_oz_arg is not None:
            oz_per_layer.append(float(inner_oz_arg))
            sources.append(f'{lname}:{inner_oz_arg:g}oz(--inner-oz)')
        elif (not is_outer) and outer_oz_arg is not None and lname not in stackup_cu:
            oz_per_layer.append(float(outer_oz_arg))
            sources.append(f'{lname}:{outer_oz_arg:g}oz(--oz)')
        elif lname in stackup_cu and stackup_cu[lname] > 0:
            oz_val = stackup_cu[lname] / 0.035
            oz_per_layer.append(oz_val)
            sources.append(f'{lname}:{oz_val:.2f}oz(stackup)')
        else:
            oz_per_layer.append(1.0)
            sources.append(f'{lname}:1oz(default)')
    return oz_per_layer, ', '.join(sources)


def write_png_rgb(path, rgb_uint8):
    """纯标准库 zlib + struct 写 8-bit RGB PNG（零 Pillow/PyMuPDF 依赖）。"""
    h, w, _ = rgb_uint8.shape
    raw_rows = b''.join(b'\x00' + rgb_uint8[r].tobytes() for r in range(h))

    def chunk(tag, payload):
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack('>I', len(payload)) + tag + payload + struct.pack('>I', crc)

    ihdr = struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)
    png_bytes = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr) + chunk(b'IDAT', zlib.compress(raw_rows, 6)) + chunk(b'IEND', b'')
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(png_bytes)


def render_heatmap_png(out_path, mask, j_eff_1oz, cu_layers, watch_thr, limit_thr):
    n_l, ny, nx = mask.shape
    gap = max(4, nx // 40)
    canvas = np.full((ny, n_l * nx + (n_l - 1) * gap, 3), 245, dtype=np.uint8)
    for li in range(n_l):
        x_off = li * (nx + gap)
        sub = canvas[:, x_off:x_off + nx, :]
        m = mask[li]
        j = j_eff_1oz[li]
        sub[~m] = (232, 234, 238)
        if not np.any(m):
            continue
        t_low = np.clip(j / max(watch_thr, 1e-6), 0.0, 1.0)
        t_mid = np.clip((j - watch_thr) / max(limit_thr - watch_thr, 1e-6), 0.0, 1.0)
        t_hi = np.clip((j - limit_thr) / max(limit_thr, 1e-6), 0.0, 1.0)

        r_ch = np.zeros_like(j)
        g_ch = np.zeros_like(j)
        b_ch = np.zeros_like(j)

        b1 = j <= watch_thr
        r_ch[b1] = 35 + 210 * t_low[b1]
        g_ch[b1] = 110 + 100 * t_low[b1]
        b_ch[b1] = 210 * (1.0 - 0.85 * t_low[b1])

        b2 = (j > watch_thr) & (j <= limit_thr)
        r_ch[b2] = 245
        g_ch[b2] = 210 * (1.0 - 0.85 * t_mid[b2])
        b_ch[b2] = 30 * (1.0 - t_mid[b2])

        b3 = j > limit_thr
        r_ch[b3] = 225 + 30 * t_hi[b3]
        g_ch[b3] = 25 * (1.0 - 0.5 * t_hi[b3])
        b_ch[b3] = 180 * t_hi[b3]

        rgb = np.stack([np.clip(r_ch, 0, 255), np.clip(g_ch, 0, 255), np.clip(b_ch, 0, 255)], axis=-1).astype(np.uint8)
        sub[m] = rgb[m]
    write_png_rgb(out_path, canvas)


def solve_case(board, case_cfg, oz_per_layer, res_mm=0.1, watch_thr=3.7, limit_thr=7.0, allow_unfilled=False, png_path=None):
    net = resolve_net_name(board, case_cfg['net'])
    cu_layers = board['cu_layers']
    layer_to_idx = board['layer_to_idx']
    n_l = len(cu_layers)

    unfilled_on_net = [z['layer'] for z in board['zones'] if z['net'] == net and z['unfilled']]
    if unfilled_on_net and not allow_unfilled:
        raise RuntimeError(
            f"网络 {net} 在层 {sorted(set(unfilled_on_net))} 上存在未填充的铺铜 (zone)，"
            "请先用 kicad-cli 重铺铜保存，或安装 kicad-cli 允许自动临时重铺"
        )

    bx0, by0, bx1, by1 = board['bbox']
    ox = bx0 - 2.0 * res_mm
    oy = by0 - 2.0 * res_mm
    w_mm = (bx1 - bx0) + 4.0 * res_mm
    h_mm = (by1 - by0) + 4.0 * res_mm
    nx = max(4, int(math.ceil(w_mm / res_mm)))
    ny = max(4, int(math.ceil(h_mm / res_mm)))

    mask = np.zeros((n_l, ny, nx), dtype=bool)

    for z in board['zones']:
        if z['net'] != net or z['unfilled']:
            continue
        li = layer_to_idx[z['layer']]
        for poly in z['polys']:
            raster_polygon(mask[li], ox, oy, res_mm, poly)

    for tr in board['tracks']:
        if tr['net'] != net:
            continue
        li = layer_to_idx[tr['layer']]
        pts = tr['pts']
        rad = 0.5 * tr['width']
        for k in range(len(pts) - 1):
            raster_capsule(mask[li], ox, oy, res_mm, pts[k][0], pts[k][1], pts[k + 1][0], pts[k + 1][1], rad)

    for p in board['pads']:
        if p['net'] != net:
            continue
        for lname in p['layers']:
            raster_pad_into(mask[layer_to_idx[lname]], ox, oy, res_mm, p)

    for v in board['vias']:
        if v['net'] != net:
            continue
        for li in range(v['lo_idx'], v['hi_idx'] + 1):
            raster_capsule(mask[li], ox, oy, res_mm, v['x'], v['y'], v['x'], v['y'], 0.5 * v['size'])

    def cell_rc(x_mm, y_mm):
        r = int(math.floor((y_mm - oy) / res_mm))
        c = int(math.floor((x_mm - ox) / res_mm))
        return max(0, min(ny - 1, r)), max(0, min(nx - 1, c))

    def _dilate8_2d(m2d):
        out = m2d.copy()
        out[1:, :] |= m2d[:-1, :]
        out[:-1, :] |= m2d[1:, :]
        out[:, 1:] |= m2d[:, :-1]
        out[:, :-1] |= m2d[:, 1:]
        out[1:, 1:] |= m2d[:-1, :-1]
        out[:-1, :-1] |= m2d[1:, 1:]
        out[1:, :-1] |= m2d[:-1, 1:]
        out[:-1, 1:] |= m2d[1:, :-1]
        return out

    def _build_hole_void(cx_mm, cy_mm, dx_mm, dy_mm, rot_deg):
        rx = max(0.0, 0.5 * dx_mm - 0.35 * res_mm)
        ry = max(0.0, 0.5 * dy_mm - 0.35 * res_mm)
        if rx <= 0.0 or ry <= 0.0:
            return None
        rmax = math.hypot(rx, ry) + 2.0 * res_mm
        c0 = max(0, int(math.floor((cx_mm - rmax - ox) / res_mm)))
        c1 = min(nx - 1, int(math.ceil((cx_mm + rmax - ox) / res_mm)))
        r0 = max(0, int(math.floor((cy_mm - rmax - oy) / res_mm)))
        r1 = min(ny - 1, int(math.ceil((cy_mm + rmax - oy) / res_mm)))
        if c0 > c1 or r0 > r1:
            return None
        hm = np.zeros((r1 - r0 + 1, c1 - c0 + 1), dtype=bool)
        raster_rot_rect(
            hm, ox + c0 * res_mm, oy + r0 * res_mm, res_mm,
            cx_mm, cy_mm, 2.0 * rx, 2.0 * ry, rot_deg, oval=True,
        )
        return (r0, c0, hm) if np.any(hm) else None

    # 纵向层间过孔/插装孔连接（锚定在孔环内壁周界网格上，并在所有镀铜/非镀铜钻孔内部按局部窗口挖空空气芯，防整板数组膨胀）
    inter_dz_m = [dz * 1e-3 for dz in board['inter_dz_mm']]
    vlinks = []  # [(rim_coords, lo_idx, hi_idx, eff_d_m, extra_lead_g), ...]
    void_cuts = []  # [(layer_indices, r0, c0, local_void_2d), ...]

    for v in board['vias']:
        span_ls = list(range(v['lo_idx'], v['hi_idx'] + 1))
        if v['net'] != net:
            v_void = _build_hole_void(v['x'], v['y'], v['drill'], v['drill'], 0.0)
            if v_void is not None:
                void_cuts.append((span_ls, v_void[0], v_void[1], v_void[2]))
            continue
        v_void = _build_hole_void(v['x'], v['y'], v['drill'], v['drill'], 0.0)
        if v_void is not None:
            vr0, vc0, vm = v_void
            vh, vw = vm.shape
            rim_m = _dilate8_2d(vm) & (~vm)
            # 仅对细于 1 像素宽的微孔环（如 0.1 mm 栅格上的 0.45/0.30 mm BGA 过孔）保证 1 像素闭合孔环不断裂
            if v['size'] > v['drill'] and 0.5 * (v['size'] - v['drill']) < res_mm:
                for li in span_ls:
                    mask[li, vr0:vr0 + vh, vc0:vc0 + vw] |= rim_m
            rim_coords = [(vr0 + int(rc[0]), vc0 + int(rc[1])) for rc in np.argwhere(rim_m)]
            void_cuts.append((span_ls, vr0, vc0, vm))
        else:
            rim_coords = [cell_rc(v['x'], v['y'])]
        vlinks.append((rim_coords, v['lo_idx'], v['hi_idx'], v['drill'] * 1e-3, 0.0))

    all_layer_idxs = list(range(n_l))
    for p in board['pads']:
        if p['drill_dx'] <= 0:
            continue
        p_void = _build_hole_void(p['drill_x_mm'], p['drill_y_mm'], p['drill_dx'], p['drill_dy'], p['rot'])
        if p['net'] != net or p['type'] == 'np_thru_hole':
            if p_void is not None:
                void_cuts.append((all_layer_idxs, p_void[0], p_void[1], p_void[2]))
            continue
        if p['type'] == 'thru_hole':
            l_idxs = sorted(layer_to_idx[ln] for ln in p['layers'])
            if p_void is not None:
                pr0, pc0, vm = p_void
                vh, vw = vm.shape
                rim_m = _dilate8_2d(vm) & (~vm)
                if ((p['sx'] > p['drill_dx'] and 0.5 * (p['sx'] - p['drill_dx']) < res_mm)
                        or (p['sy'] > p['drill_dy'] and 0.5 * (p['sy'] - p['drill_dy']) < res_mm)):
                    for li in l_idxs:
                        mask[li, pr0:pr0 + vh, pc0:pc0 + vw] |= rim_m
                rim_coords = [(pr0 + int(rc[0]), pc0 + int(rc[1])) for rc in np.argwhere(rim_m)]
                void_cuts.append((all_layer_idxs, pr0, pc0, vm))
            else:
                r, c = cell_rc(p['drill_x_mm'], p['drill_y_mm'])
                for li in l_idxs:
                    mask[li, r, c] = True
                rim_coords = [(r, c)]
            if len(l_idxs) >= 2:
                eff_d_m = 0.5 * (p['drill_dx'] + p['drill_dy']) * 1e-3
                vlinks.append((rim_coords, l_idxs[0], l_idxs[-1], eff_d_m, SOLDERED_LEAD_G))

    # 统一按局部切片扣除全部钻孔内部空腔（无论同网或异网、过孔或插装孔，钻孔开口内绝无平面薄片铜）
    for cut_ls, vr0, vc0, vm in void_cuts:
        vh, vw = vm.shape
        for li in cut_ls:
            sub_m = mask[li, vr0:vr0 + vh, vc0:vc0 + vw]
            sub_m[vm] = False

    def _pad_local_window(p):
        half_r = 0.5 * math.hypot(
            p['sx'] + abs(p.get('rect_dy', 0.0)),
            p['sy'] + abs(p.get('rect_dx', 0.0)),
        )
        min_x, max_x = p['cx'] - half_r, p['cx'] + half_r
        min_y, max_y = p['cy'] - half_r, p['cy'] + half_r
        for cpoly in p.get('custom_polys', ()):
            for px, py in cpoly:
                min_x, max_x = min(min_x, px), max(max_x, px)
                min_y, max_y = min(min_y, py), max(max_y, py)
        for pts_s, w_s in p.get('custom_strokes', ()):
            hw = 0.5 * w_s
            for px, py in pts_s:
                min_x, max_x = min(min_x, px - hw), max(max_x, px + hw)
                min_y, max_y = min(min_y, py - hw), max(max_y, py + hw)
        for dcx, dcy, drad in p.get('custom_disks', ()):
            min_x, max_x = min(min_x, dcx - drad), max(max_x, dcx + drad)
            min_y, max_y = min(min_y, dcy - drad), max(max_y, dcy + drad)
        pad_m = 2.0 * res_mm
        c0 = max(0, int(math.floor((min_x - pad_m - ox) / res_mm)))
        c1 = min(nx - 1, int(math.ceil((max_x + pad_m - ox) / res_mm)))
        r0 = max(0, int(math.floor((min_y - pad_m - oy) / res_mm)))
        r1 = min(ny - 1, int(math.ceil((max_y + pad_m - oy) / res_mm)))
        return r0, r1, c0, c1

    def select_terminal_coords(spec):
        if '.' not in spec:
            raise ValueError(f'端子格式须为 REF.PAD，实际: {spec!r}')
        ref, num = spec.rsplit('.', 1)
        fp_pads = board['footprints'].get(ref)
        if fp_pads is None:
            raise ValueError(f'端子 {spec}: 板上找不到封装位号 {ref}')
        matched = [p for p in fp_pads if p['num'] == num]
        if not matched:
            raise ValueError(f'端子 {spec}: 封装 {ref} 没有焊盘号 {num}')
        wrong_nets = sorted({p['net'] or '<未接网>' for p in matched if p['net'] != net})
        if wrong_nets:
            raise ValueError(f'端子 {spec}: 存在物理焊盘归属网络 {wrong_nets}，并非目标网络 {net}')
        indiv = []
        for p_idx, p in enumerate(matched):
            pr0, pr1, pc0, pc1 = _pad_local_window(p)
            ls_parts, rs_parts, cs_parts = [], [], []
            if pr0 <= pr1 and pc0 <= pc1:
                win_h, win_w = pr1 - pr0 + 1, pc1 - pc0 + 1
                sub_ox, sub_oy = ox + pc0 * res_mm, oy + pr0 * res_mm
                pm = np.zeros((win_h, win_w), dtype=bool)
                raster_pad_into(pm, sub_ox, sub_oy, res_mm, p)
                for lname in p['layers']:
                    li = layer_to_idx[lname]
                    p_hit = pm & mask[li, pr0:pr1 + 1, pc0:pc1 + 1]
                    if np.any(p_hit):
                        lr, lc = np.nonzero(p_hit)
                        ls_parts.append(np.full(len(lr), li, dtype=np.int32))
                        rs_parts.append((lr + pr0).astype(np.int32))
                        cs_parts.append((lc + pc0).astype(np.int32))
                    else:
                        cr, cc = cell_rc(p['cx'], p['cy'])
                        if mask[li, cr, cc]:
                            ls_parts.append(np.array([li], dtype=np.int32))
                            rs_parts.append(np.array([cr], dtype=np.int32))
                            cs_parts.append(np.array([cc], dtype=np.int32))
            label_p = f"{spec}[#{p_idx + 1}@({p['cx']:.2f},{p['cy']:.2f})]" if len(matched) > 1 else spec
            if not ls_parts:
                raise ValueError(f'端子 {label_p}: 未命中任何有效存活铜皮网格')
            coords_p = (np.concatenate(ls_parts), np.concatenate(rs_parts), np.concatenate(cs_parts))
            indiv.append((label_p, coords_p))
        return indiv

    ref_spec = str(case_cfg['ref']).strip()
    ref_specs = ref_spec.split()
    ref_sel = np.zeros_like(mask)
    ref_indivs = []
    for rs in ref_specs:
        indiv_list = select_terminal_coords(rs)
        for _lbl, (ls_p, rs_p, cs_p) in indiv_list:
            ref_sel[ls_p, rs_p, cs_p] = True
        ref_indivs.extend(indiv_list)

    raw_terms = case_cfg.get('terminals') or {}
    if not raw_terms:
        raise ValueError(f"工况 {case_cfg.get('name', net)}: terminals 不能为空")

    expanded_terms = []  # [(group_label, amps, [(pad_label, coords_p), ...])]
    seen_term_specs = set()
    for key_str, amps_val in raw_terms.items():
        amps = float(amps_val)
        if not math.isfinite(amps):
            raise ValueError(f'端子 {key_str} 的电流必须是有限数值')
        group_specs = str(key_str).split()
        if not group_specs:
            raise ValueError('terminals 存在空键名')
        member_coords = []
        for single_spec in group_specs:
            if single_spec in ref_specs:
                raise ValueError(f'端子 {single_spec} 不能同时作为参考零电位端 ref 与负载电流注入端')
            if single_spec in seen_term_specs:
                raise ValueError(f'端子 {single_spec} 在 terminals 中重复出现')
            seen_term_specs.add(single_spec)
            member_coords.extend(select_terminal_coords(single_spec))
        expanded_terms.append((' '.join(group_specs), amps, member_coords))

    # 仅保留与参考端连通的铜网格（沿孔环周界分配孔桶纵向电导，支持移除未用内层焊盘的跨层连续孔桶）
    seg_links = []  # (la, ra, ca, lb, rb, cb, g_siemens)
    total_board_t_m = max(board['board_thick_mm'] * 1e-3, 100e-6)
    for rim_coords, lo_i, hi_i, d_m, lead_g in vlinks:
        if not rim_coords:
            continue
        present_ls = [li for li in range(lo_i, hi_i + 1) if any(mask[li, r, c] for r, c in rim_coords)]
        if len(present_ls) < 2:
            continue
        for la, lb in zip(present_ls[:-1], present_ls[1:]):
            dz_m = sum(inter_dz_m[k] for k in range(la, lb) if k < len(inter_dz_m))
            if dz_m <= 0.0:
                dz_m = total_board_t_m * (lb - la) / max(1, n_l - 1)
            g_cyl = math.pi * max(d_m, 20e-6) * VIA_PLATING_M / (RHO_CU * max(dz_m, 20e-6))
            g_lead = lead_g * (total_board_t_m / max(dz_m, 20e-6)) if lead_g > 0 else 0.0
            g_tot = g_cyl + g_lead
            shared_rc = [(r, c) for r, c in rim_coords if mask[la, r, c] and mask[lb, r, c]]
            if shared_rc:
                g_per = g_tot / len(shared_rc)
                for r, c in shared_rc:
                    seg_links.append((la, r, c, lb, r, c, g_per))
            else:
                la_rc = [(r, c) for r, c in rim_coords if mask[la, r, c]]
                lb_rc = [(r, c) for r, c in rim_coords if mask[lb, r, c]]
                if la_rc and lb_rc:
                    seg_links.append((la, la_rc[0][0], la_rc[0][1], lb, lb_rc[0][0], lb_rc[0][1], g_tot))

    # 仅在正交两侧均无铜的纯 45° 细走线斜角步处启用对角邻接（宽铜皮正交已连通时不触发，保持五点拉普拉斯格式精确性）
    diag_nw_se = mask[:, :-1, :-1] & mask[:, 1:, 1:] & ~(mask[:, 1:, :-1] | mask[:, :-1, 1:])
    diag_ne_sw = mask[:, :-1, 1:] & mask[:, 1:, :-1] & ~(mask[:, :-1, :-1] | mask[:, 1:, 1:])

    # 从首个物理参考焊盘单点播种连通域遍历，确保参考端组内所有其余物理焊盘在板上真实连通后再施加零电位边界
    reach = np.zeros_like(mask)
    seed_l, seed_r, seed_c = ref_indivs[0][1]
    reach[seed_l, seed_r, seed_c] = True
    while True:
        prev_cnt = int(reach.sum())
        for _ in range(32):
            grown = reach.copy()
            grown[:, 1:, :] |= reach[:, :-1, :]
            grown[:, :-1, :] |= reach[:, 1:, :]
            grown[:, :, 1:] |= reach[:, :, :-1]
            grown[:, :, :-1] |= reach[:, :, 1:]
            grown[:, 1:, 1:] |= (reach[:, :-1, :-1] & diag_nw_se)
            grown[:, :-1, :-1] |= (reach[:, 1:, 1:] & diag_nw_se)
            grown[:, 1:, :-1] |= (reach[:, :-1, 1:] & diag_ne_sw)
            grown[:, :-1, 1:] |= (reach[:, 1:, :-1] & diag_ne_sw)
            reach = grown & mask
        for la, ra, ca, lb, rb, cb, _g in seg_links:
            if reach[la, ra, ca] or reach[lb, rb, cb]:
                reach[la, ra, ca] = True
                reach[lb, rb, cb] = True
        if int(reach.sum()) == prev_cnt:
            break

    for label_p, (ls_p, rs_p, cs_p) in ref_indivs:
        if not np.any(reach[ls_p, rs_p, cs_p]):
            raise RuntimeError(f'参考端组 {ref_spec} 内部物理焊盘 {label_p} 与主参考铜皮不连通')

    term_reach_coords = []
    b_rhs = np.zeros((n_l, ny, nx), dtype=np.float64)
    for group_label, amps, member_coords in expanded_terms:
        grp_flat = []
        member_reach = []
        for label_p, (ls_p, rs_p, cs_p) in member_coords:
            hit_p = reach[ls_p, rs_p, cs_p]
            if not np.any(hit_p):
                raise RuntimeError(f'端子 {label_p} 在网络 {net} 上与参考端 {ref_spec} 铜皮不连通（断路或铺铜未填）')
            hl, hr, hc = ls_p[hit_p], rs_p[hit_p], cs_p[hit_p]
            member_reach.append((label_p, (hl, hr, hc)))
            grp_flat.append(np.ravel_multi_index((hl, hr, hc), mask.shape))
        uniq_flat = np.unique(np.concatenate(grp_flat))
        ug_l, ug_r, ug_c = np.unravel_index(uniq_flat, mask.shape)
        b_rhs[ug_l, ug_r, ug_c] += amps / len(uniq_flat)
        term_reach_coords.append((group_label, amps, (ug_l, ug_r, ug_c), member_reach))

    g_sheets = np.array([oz * OZ_TO_M / RHO_CU for oz in oz_per_layer], dtype=np.float64)
    free_mask = reach & (~ref_sel)
    n_free = int(free_mask.sum())

    v_field = np.zeros((n_l, ny, nx), dtype=np.float64)
    if n_free > 0:
        idx_map = np.full((n_l, ny, nx), -1, dtype=np.int32)
        idx_map[free_mask] = np.arange(n_free, dtype=np.int32)

        # 构建稀疏边表 (u_free, v_free_or_neg1_for_dirichlet, g_conductance) 供快速矩阵向量积与雅可比预条件
        eu_list, ev_list, eg_list = [], [], []
        diag = np.zeros(n_free, dtype=np.float64)

        def _add_pair_edges(u_arr, w_arr, g_val):
            if len(u_arr) == 0:
                return
            both_f = (u_arr >= 0) & (w_arr >= 0)
            if np.any(both_f):
                uu, ww = u_arr[both_f], w_arr[both_f]
                np.add.at(diag, uu, g_val)
                np.add.at(diag, ww, g_val)
                eu_list.append(uu)
                ev_list.append(ww)
                eg_list.append(np.full(len(uu), g_val, dtype=np.float64))
            u_only = (u_arr >= 0) & (w_arr < 0)
            if np.any(u_only):
                np.add.at(diag, u_arr[u_only], g_val)
            w_only = (w_arr >= 0) & (u_arr < 0)
            if np.any(w_only):
                np.add.at(diag, w_arr[w_only], g_val)

        for li in range(n_l):
            gs = float(g_sheets[li])
            gd = 0.5 * gs
            rs, cs = np.nonzero(reach[li, :, :-1] & reach[li, :, 1:])
            _add_pair_edges(idx_map[li, rs, cs], idx_map[li, rs, cs + 1], gs)

            rs, cs = np.nonzero(reach[li, :-1, :] & reach[li, 1:, :])
            _add_pair_edges(idx_map[li, rs, cs], idx_map[li, rs + 1, cs], gs)

            rs, cs = np.nonzero(reach[li, :-1, :-1] & reach[li, 1:, 1:] & diag_nw_se[li])
            _add_pair_edges(idx_map[li, rs, cs], idx_map[li, rs + 1, cs + 1], gd)

            rs, cs = np.nonzero(reach[li, :-1, 1:] & reach[li, 1:, :-1] & diag_ne_sw[li])
            _add_pair_edges(idx_map[li, rs, cs + 1], idx_map[li, rs + 1, cs], gd)

        # 层间过孔边
        v_u, v_w, v_g = [], [], []
        for la, ra, ca, lb, rb, cb, g_val in seg_links:
            if not (reach[la, ra, ca] and reach[lb, rb, cb]):
                continue
            ua, ub = int(idx_map[la, ra, ca]), int(idx_map[lb, rb, cb])
            if ua >= 0 and ub >= 0:
                diag[ua] += g_val
                diag[ub] += g_val
                v_u.append(ua)
                v_w.append(ub)
                v_g.append(g_val)
            elif ua >= 0:
                diag[ua] += g_val
            elif ub >= 0:
                diag[ub] += g_val
        if v_u:
            eu_list.append(np.asarray(v_u, dtype=np.int32))
            ev_list.append(np.asarray(v_w, dtype=np.int32))
            eg_list.append(np.asarray(v_g, dtype=np.float64))

        eu = np.concatenate(eu_list) if eu_list else np.empty(0, dtype=np.int32)
        ev = np.concatenate(ev_list) if ev_list else np.empty(0, dtype=np.int32)
        eg = np.concatenate(eg_list) if eg_list else np.empty(0, dtype=np.float64)

        b_vec = b_rhs[free_mask]
        b_norm = float(np.linalg.norm(b_vec))
        x_vec = np.zeros(n_free, dtype=np.float64)

        if b_norm > 0.0:
            inv_diag = 1.0 / np.maximum(diag, 1e-18)

            def matvec(vec):
                y = diag * vec
                if len(eu):
                    diff = eg * (vec[eu] - vec[ev])
                    # y[eu] -= eg*vec[ev], y[ev] -= eg*vec[eu]  =>  diag*vec + ...
                    out = diag * vec
                    np.subtract.at(out, eu, eg * vec[ev])
                    np.subtract.at(out, ev, eg * vec[eu])
                    return out
                return y

            r_vec = b_vec - matvec(x_vec)
            z_vec = inv_diag * r_vec
            p_vec = z_vec.copy()
            rz_old = float(np.dot(r_vec, z_vec))
            max_iter = max(3000, min(40000, int(math.sqrt(n_free)) * 60))
            converged = False
            for _it in range(max_iter):
                if float(np.linalg.norm(r_vec)) <= 1e-8 * b_norm:
                    converged = True
                    break
                ap = matvec(p_vec)
                denom = float(np.dot(p_vec, ap))
                if denom <= 1e-30:
                    converged = float(np.linalg.norm(r_vec)) <= 1e-5 * b_norm
                    break
                alpha = rz_old / denom
                x_vec += alpha * p_vec
                r_vec -= alpha * ap
                if float(np.linalg.norm(r_vec)) <= 1e-8 * b_norm:
                    converged = True
                    break
                z_vec = inv_diag * r_vec
                rz_new = float(np.dot(r_vec, z_vec))
                p_vec = z_vec + (rz_new / max(rz_old, 1e-30)) * p_vec
                rz_old = rz_new
            if not converged:
                raise RuntimeError(f'网络 {net} 共轭梯度求解未在 {max_iter} 步内收敛')

        v_field[free_mask] = x_vec

    # 压降、铜损与各层线电流密度 J (A/mm) 及 1oz 等效热应力密度 J_1oz (A/mm @1oz)
    # 分组端子（如 "J3.1 J3.2"）先分别计算每个物理焊盘电位再取最坏压降，防止并联焊盘平均压降掩盖高阻单脚超标
    term_volts = {}
    pad_volts = {}
    for single_spec, amps, (ug_l, ug_r, ug_c), member_reach in term_reach_coords:
        term_volts[single_spec] = float(v_field[ug_l, ug_r, ug_c].mean())
        for label_p, (pl, pr, pc) in member_reach:
            pad_volts[label_p] = float(v_field[pl, pr, pc].mean())
    all_t_v = [0.0] + list(pad_volts.values())
    drop_from_ref_mv = max(abs(val) for val in pad_volts.values()) * 1e3
    span_drop_mv = (max(all_t_v) - min(all_t_v)) * 1e3
    worst_drop_mv = max(drop_from_ref_mv, span_drop_mv)

    loss_w = 0.0
    j_linear = np.zeros((n_l, ny, nx), dtype=np.float64)
    j_eff_1oz = np.zeros((n_l, ny, nx), dtype=np.float64)

    for li in range(n_l):
        gs = float(g_sheets[li])
        oz_l = max(float(oz_per_layer[li]), 1e-6)
        hx = reach[li, :, :-1] & reach[li, :, 1:]
        dv_x = np.where(hx, v_field[li, :, :-1] - v_field[li, :, 1:], 0.0)
        hy = reach[li, :-1, :] & reach[li, 1:, :]
        dv_y = np.where(hy, v_field[li, :-1, :] - v_field[li, 1:, :], 0.0)

        gd = 0.5 * gs
        hd1 = reach[li, :-1, :-1] & reach[li, 1:, 1:] & diag_nw_se[li]
        dv_d1 = np.where(hd1, v_field[li, :-1, :-1] - v_field[li, 1:, 1:], 0.0)
        hd2 = reach[li, :-1, 1:] & reach[li, 1:, :-1] & diag_ne_sw[li]
        dv_d2 = np.where(hd2, v_field[li, :-1, 1:] - v_field[li, 1:, :-1], 0.0)

        loss_w += float(gs * (np.sum(dv_x * dv_x) + np.sum(dv_y * dv_y)) + gd * (np.sum(dv_d1 * dv_d1) + np.sum(dv_d2 * dv_d2)))

        ix_cell = np.zeros((ny, nx), dtype=np.float64)
        cnt_x = np.zeros((ny, nx), dtype=np.float64)
        ix_edge = gs * np.abs(dv_x) / res_mm  # A/mm
        ix_cell[:, :-1] += ix_edge
        ix_cell[:, 1:] += ix_edge
        cnt_x[:, :-1] += hx
        cnt_x[:, 1:] += hx
        jx = np.where(cnt_x > 0, ix_cell / np.maximum(cnt_x, 1.0), 0.0)

        iy_cell = np.zeros((ny, nx), dtype=np.float64)
        cnt_y = np.zeros((ny, nx), dtype=np.float64)
        iy_edge = gs * np.abs(dv_y) / res_mm
        iy_cell[:-1, :] += iy_edge
        iy_cell[1:, :] += iy_edge
        cnt_y[:-1, :] += hy
        cnt_y[1:, :] += hy
        jy = np.where(cnt_y > 0, iy_cell / np.maximum(cnt_y, 1.0), 0.0)

        jl = np.hypot(jx, jy)
        if np.any(hd1) or np.any(hd2):
            id_cell = np.zeros((ny, nx), dtype=np.float64)
            cnt_d = np.zeros((ny, nx), dtype=np.float64)
            ie1 = gd * np.abs(dv_d1) / res_mm
            id_cell[:-1, :-1] += ie1
            id_cell[1:, 1:] += ie1
            cnt_d[:-1, :-1] += hd1
            cnt_d[1:, 1:] += hd1
            ie2 = gd * np.abs(dv_d2) / res_mm
            id_cell[:-1, 1:] += ie2
            id_cell[1:, :-1] += ie2
            cnt_d[:-1, 1:] += hd2
            cnt_d[1:, :-1] += hd2
            jd = np.where(cnt_d > 0, id_cell / np.maximum(cnt_d, 1.0), 0.0)
            jl = np.maximum(jl, jd)
        j_linear[li] = jl
        j_eff_1oz[li] = jl / oz_l

    for la, ra, ca, lb, rb, cb, g_val in seg_links:
        if reach[la, ra, ca] and reach[lb, rb, cb]:
            dv_v = float(v_field[la, ra, ca] - v_field[lb, rb, cb])
            loss_w += g_val * dv_v * dv_v

    flat_idx = int(np.argmax(j_eff_1oz))
    w_li, w_r, w_c = np.unravel_index(flat_idx, j_eff_1oz.shape)
    worst_x_mm = ox + (w_c + 0.5) * res_mm
    worst_y_mm = oy + (w_r + 0.5) * res_mm
    cell_area_mm2 = res_mm * res_mm

    inflow = sum(a for _, a, _, _ in term_reach_coords if a > 0)
    outflow = sum(-a for _, a, _, _ in term_reach_coords if a < 0)
    label_i = float(case_cfg.get('current', max(inflow, outflow)))

    if png_path:
        render_heatmap_png(png_path, reach, j_eff_1oz, cu_layers, watch_thr, limit_thr)

    return {
        'name': case_cfg.get('name') or net,
        'net': net,
        'ref': ref_spec,
        'current_a': round(label_i, 4),
        'drop_mv': round(worst_drop_mv, 3),
        'loss_w': round(loss_w, 5),
        'max_a_per_mm': round(float(j_linear.max()), 3),
        'max_a_per_mm_1oz_eq': round(float(j_eff_1oz.max()), 3),
        'area_above_watch_mm2': round(float((j_eff_1oz > watch_thr).sum()) * cell_area_mm2, 3),
        'area_above_limit_mm2': round(float((j_eff_1oz > limit_thr).sum()) * cell_area_mm2, 3),
        'worst_layer': cu_layers[int(w_li)],
        'worst_xy_mm': [round(worst_x_mm, 3), round(worst_y_mm, 3)],
        'terminal_volts_mv': {k: round(val * 1e3, 3) for k, val in term_volts.items()},
        'pad_volts_mv': {k: round(val * 1e3, 3) for k, val in pad_volts.items()},
        'png': str(png_path) if png_path else None,
        'computed_dc_only': True,
    }


def print_net_summary(board, only_nets=None):
    if only_nets:
        for req in only_nets:
            net = resolve_net_name(board, req)
            print(f'=== 网络 {net} 焊盘清单 ===')
            for p in sorted(board['pads'], key=lambda item: (item['ref'], item['num'])):
                if p['net'] == net:
                    print(f"  {p['ref']}.{p['num']:<4}  ({p['cx']:.3f}, {p['cy']:.3f}) mm  "
                          f"type={p['type']}  layers={','.join(p['layers'])}  val={p['value']}")
        return

    stats = {}
    for p in board['pads']:
        if p['net']:
            st = stats.setdefault(p['net'], {'pads': 0, 'len_mm': 0.0, 'max_w': 0.0, 'vias': 0, 'zones': 0})
            st['pads'] += 1
    for tr in board['tracks']:
        if tr['net']:
            st = stats.setdefault(tr['net'], {'pads': 0, 'len_mm': 0.0, 'max_w': 0.0, 'vias': 0, 'zones': 0})
            pts = tr['pts']
            st['len_mm'] += sum(math.hypot(pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1])
                                for k in range(len(pts) - 1))
            st['max_w'] = max(st['max_w'], tr['width'])
    for v in board['vias']:
        if v['net']:
            st = stats.setdefault(v['net'], {'pads': 0, 'len_mm': 0.0, 'max_w': 0.0, 'vias': 0, 'zones': 0})
            st['vias'] += 1
    for z in board['zones']:
        if z['net']:
            st = stats.setdefault(z['net'], {'pads': 0, 'len_mm': 0.0, 'max_w': 0.0, 'vias': 0, 'zones': 0})
            st['zones'] += 1

    ordered = sorted(stats.items(), key=lambda kv: (-kv[1]['zones'], -kv[1]['max_w'], -kv[1]['pads'], kv[0]))
    print(f"{'NET':<28} {'PADS':>5} {'ZONES':>5} {'VIAS':>5} {'MAX_W(mm)':>10} {'LEN(mm)':>10}")
    for nm, st in ordered:
        print(f"{nm:<28} {st['pads']:>5} {st['zones']:>5} {st['vias']:>5} {st['max_w']:>10.3f} {st['len_mm']:>10.2f}")


def main():
    ap = argparse.ArgumentParser(description='KiCad 多层板直流铜皮压降、损耗与窄脖子电流密度 (A/mm) 检查器')
    ap.add_argument('board', help='.kicad_pcb 板文件路径')
    ap.add_argument('cases', nargs='?', help='工况 JSON 文件路径（省略时须配 --list-nets 或 --list-pads）')
    ap.add_argument('filter', nargs='*', help='仅运行名称包含指定子串的工况')
    ap.add_argument('--list-nets', action='store_true', help='列出全板网络焊盘/铺铜/线宽统计')
    ap.add_argument('--list-pads', nargs='+', metavar='NET', help='列出指定网络的全部 REF.PAD 端子坐标')
    ap.add_argument('--oz', type=float, help='外层铜厚 (oz，默认读板 stackup，无则 1 oz)')
    ap.add_argument('--inner-oz', type=float, help='内层铜厚 (oz，默认读板 stackup)')
    ap.add_argument('--res', type=float, default=0.1, help='栅格分辨率 mm（默认 0.1 mm）')
    ap.add_argument('--watch', type=float, default=3.7, help='1oz 等效关注电流密度阈值 A/mm（默认 3.7）')
    ap.add_argument('--limit', type=float, default=7.0, help='1oz 等效上限电流密度阈值 A/mm（默认 7.0）')
    ap.add_argument('--out', help='热力图 PNG 输出目录（默认 <板目录>/build）')
    ap.add_argument('--json', help='输出 JSON 结果路径')
    ap.add_argument('--no-refill', action='store_true', help='禁止调用 kicad-cli 在临时副本上重铺未填铜 zone')
    ap.add_argument('--allow-unfilled', action='store_true', help='即使目标网存在未填充 zone 也按现有铜强行计算')
    ap.add_argument('--no-png', action='store_true', help='不生成热力图 PNG')
    args = ap.parse_args()

    try:
        if args.res <= 0:
            raise ValueError('--res 必须大于 0')
        if args.oz is not None and args.oz <= 0:
            raise ValueError('--oz 必须大于 0')
        if args.inner_oz is not None and args.inner_oz <= 0:
            raise ValueError('--inner-oz 必须大于 0')
        board = load_kicad_board_model(args.board, allow_refill=not args.no_refill)
        if args.list_pads:
            print_net_summary(board, only_nets=args.list_pads)
            return
        if args.list_nets:
            print_net_summary(board)
            return
        if not args.cases:
            ap.error('未指定 cases.json（若需探查网络请传 --list-nets 或 --list-pads <NET>）')

        input_paths = [Path(args.board).resolve(), Path(args.cases).resolve()]

        def check_output_path(path):
            # 同时比较路径和文件标识，涵盖软链与硬链。
            resolved = path.resolve()
            if any(resolved == source or (resolved.exists() and resolved.samefile(source))
                   for source in input_paths):
                raise ValueError(f'输出路径不能覆盖输入文件：{path}')

        json_path = Path(args.json) if args.json else None
        if json_path is not None:
            check_output_path(json_path)
        cfg = json.loads(Path(args.cases).read_text(encoding='utf-8'))
        oz_per_layer, oz_desc = resolve_layer_copper_oz(board, args.oz, args.inner_oz)
        out_dir = Path(args.out) if args.out else (Path(args.board).resolve().parent / 'build')

        print(f"[直流计算值 / 非实测温升] 铜层与铜厚: {oz_desc} · 栅格 {args.res:g} mm"
              + (' · 已在临时副本重铺铜' if board['refilled_in_temp'] else ''))
        if cfg.get('note'):
            print(f"工况说明: {cfg['note']}")

        cases = cfg.get('cases') or []
        if args.filter:
            cases = [c for c in cases if any(f in (c.get('name') or c.get('net', '')) for f in args.filter)]
        if not cases:
            raise ValueError('没有匹配的待测工况')

        jobs = []
        for case in cases:
            name = re.sub(r'[^A-Za-z0-9_.-]+', '_', str(case.get('name') or case['net']).strip('_')) or 'case'
            png_path = None if args.no_png else (out_dir / f'current_{name}.png')
            if png_path is not None:
                check_output_path(png_path)
            jobs.append((case, png_path))

        results = []
        print(f"{'CASE':<18} {'I(A)':>7} {'DROP(mV)':>10} {'LOSS(W)':>9} {'MAX(A/mm)':>10} "
              f"{'1oz_EQ':>8} {'>WATCH(mm²)':>11} {'>LIMIT(mm²)':>11}  WORST_SPOT")
        for c_item, png_p in jobs:
            res_item = solve_case(
                board, c_item, oz_per_layer, res_mm=args.res,
                watch_thr=args.watch, limit_thr=args.limit,
                allow_unfilled=args.allow_unfilled, png_path=png_p,
            )
            results.append(res_item)
            wx, wy = res_item['worst_xy_mm']
            print(f"{res_item['name']:<18} {res_item['current_a']:>7.2f} {res_item['drop_mv']:>10.2f} "
                  f"{res_item['loss_w']:>9.4f} {res_item['max_a_per_mm']:>10.2f} "
                  f"{res_item['max_a_per_mm_1oz_eq']:>8.2f} {res_item['area_above_watch_mm2']:>11.2f} "
                  f"{res_item['area_above_limit_mm2']:>11.2f}  {res_item['worst_layer']}@({wx:.2f},{wy:.2f})")

        if json_path is not None:
            check_output_path(json_path)
            json_path.parent.mkdir(parents=True, exist_ok=True)
            json_path.write_text(
                json.dumps({'copper': oz_desc, 'res_mm': args.res, 'cases': results}, ensure_ascii=False, indent=2) + '\n',
                encoding='utf-8',
            )
    except Exception as exc:
        print(f'current_check 失败: {exc}', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
