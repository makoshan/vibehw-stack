#!/usr/bin/env python3
"""从最终上传嘉立创的 Gerber 压缩包（或目录）零信任生成正反面彩色实物仿真预览图 PNG。

为什么需要本工具：
  嘉立创订单列表（pcbOrderList）与详情弹窗前端硬编码 `orderStatus == 4(生产中) || 5(已发货)` 才展示
  `showPicsUrl` 生产稿缩略图；所有停在未付款（待审核 / 待付款）的新单与换单在平台列表 100% 恒显「暂无实物仿真图」。
  下单/换单后请用户核对或付款前，必须对最终上传的 .zip（优先用订单「下载工程文件」回读的客户原件 .zip）运行本脚本，
  随报告直接展示正反面实物仿真预览图（正面直视 + 背面水平翻板直视 + 露金开窗 + 钻孔穿透 + FPC 补强高亮 + 事实指纹）。

纯 Python 标准库实现，调用本机 `gerbv` + `magick` + `rsvg-convert`（无 `rsvg-convert` 时自动退化为纯 `magick`）。

用法：
  python3 gerber_preview.py <gerber.zip 或目录> --out preview.png [--substrate auto|fpc|fr4-green|fr4-black|fr4-blue|fr4-white]
                            [--finish enig|hasl] [--strict-zip] [--json-out report.json]

退出码：
  0 = 成功生成预览图
  1 = 制板包存在阻断问题（缺铜层、缺板框、板框未闭合漏水，或 --strict-zip 下检出混包/子目录）
  2 = 参数错误或缺少外部渲染命令（gerbv / magick）
"""
import argparse
import base64
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fab_facts as F  # noqa: E402

THEMES = {
    'fpc': {
        'label': 'FPC 黄色覆盖膜 + 沉金',
        'sub': '#BD7418',
        'cu_cov': '#E39B38',
        'sub_open': '#9A5B10',
        'stiff_fill': '#0284C7',
        'stiff_edge': '#0369A1',
        'silk': '#FFFFFF',
    },
    'fr4-green': {
        'label': 'FR-4 绿油',
        'sub': '#0F512A',
        'cu_cov': '#1F8548',
        'sub_open': '#7A8B48',
        'stiff_fill': '#0284C7',
        'stiff_edge': '#0369A1',
        'silk': '#F8FAFC',
    },
    'fr4-black': {
        'label': 'FR-4 哑光黑',
        'sub': '#1B1E23',
        'cu_cov': '#323944',
        'sub_open': '#6E7652',
        'stiff_fill': '#38BDF8',
        'stiff_edge': '#0284C7',
        'silk': '#F8FAFC',
    },
    'fr4-blue': {
        'label': 'FR-4 蓝油',
        'sub': '#103F7E',
        'cu_cov': '#2166BE',
        'sub_open': '#7A8B48',
        'stiff_fill': '#F59E0B',
        'stiff_edge': '#D97706',
        'silk': '#F8FAFC',
    },
    'fr4-white': {
        'label': 'FR-4 白油',
        'sub': '#E5E7EB',
        'cu_cov': '#CBD5E1',
        'sub_open': '#9CA3AF',
        'stiff_fill': '#0284C7',
        'stiff_edge': '#0369A1',
        'silk': '#111827',
    },
}

FINISH_COLORS = {
    'enig': ('#FFE066', '沉金 ENIG'),
    'hasl': ('#DCE3EA', '喷锡 HASL'),
}


def find_bin(name):
    for prefix in ('', '/opt/homebrew/bin/', '/usr/local/bin/'):
        p = shutil.which(prefix + name) if not prefix else (prefix + name if Path(prefix + name).is_file() else None)
        if p:
            return p
    return None


def classify_visual_layers(files):
    """识别正反铜、阻焊/覆盖膜、丝印、板框与 FPC 补强层。"""
    layers = {
        'top_cu': [], 'bot_cu': [],
        'top_mask': [], 'bot_mask': [],
        'top_silk': [], 'bot_silk': [],
        'outline': [],
        'stiff_top': [], 'stiff_bot': [],
        'drill_holes': [],
    }
    for name, data in sorted(files.items()):
        if name.lower().endswith('.gbrjob'):
            continue
        text = F.text_of(data)
        if F.is_excellon(name, text):
            hs, _ = F.excellon(text, name)
            layers['drill_holes'].extend(hs)
            continue
        base = name.rsplit('/', 1)[-1]
        low = base.lower()
        stem = low.rsplit('.', 1)[0]
        ext = low.rsplit('.', 1)[-1] if '.' in low else ''
        is_gerber_like = bool((F.GERBER_EXT.search(low) or ext in ('gtsl', 'gbsl')) and re.search(r'%FS|%MO|D0?[123]\*', text))
        if not is_gerber_like:
            continue
        fn = F.x2_function(text).lower()

        # 优先识别 FPC 补强层（避免被其他规则吞掉）
        if ext == 'gtsl' or 'topstiffener' in stem or re.search(r'(top|front)[-_.]?(pi|stiff)', stem):
            layers['stiff_top'].append(name)
            continue
        if ext == 'gbsl' or 'bottomstiffener' in stem or re.search(r'(back|bot|bottom)[-_.]?(pi|stiff)', stem):
            layers['stiff_bot'].append(name)
            continue
        if re.search(r'(stiffener|reinforce|[-_.]pi[-_.\d]|user[_.]?[12])', stem):
            # 未显式标 top 的 User_1/PI 补强层默认归背面补强（FPC 金手指背补强惯例），并在标签中保留原文件名
            layers['stiff_bot'].append(name)
            continue

        role = F.layer_role(name, fn)
        if role:
            if role[0] == 'copper':
                if role[2] == 'top':
                    layers['top_cu'].append(name)
                elif role[2] == 'bot':
                    layers['bot_cu'].append(name)
                continue
            if role[0] == 'outline':
                layers['outline'].append(name)
                continue
            if role[0] == 'paste':
                continue

        # 阻焊 / 覆盖膜开窗
        if fn.startswith('soldermask'):
            layers['bot_mask' if ',bot' in fn else 'top_mask'].append(name)
            continue
        if ext == 'gts' or re.search(r'(^|[-_.])f[._]mask$|topsoldermask', stem):
            layers['top_mask'].append(name)
            continue
        if ext == 'gbs' or re.search(r'(^|[-_.])b[._]mask$|bottomsoldermask', stem):
            layers['bot_mask'].append(name)
            continue

        # 丝印
        if fn.startswith('legend'):
            layers['bot_silk' if ',bot' in fn else 'top_silk'].append(name)
            continue
        if ext == 'gto' or re.search(r'(^|[-_.])f[._]silk|topsilkscreen', stem):
            layers['top_silk'].append(name)
            continue
        if ext == 'gbo' or re.search(r'(^|[-_.])b[._]silk|bottomsilkscreen', stem):
            layers['bot_silk'].append(name)
            continue
    return layers


def write_synth_drill_gerber(holes, dst_path):
    """将 fab_facts 解析并去重后的毫米坐标钻孔/槽孔写成标准 RS-274X 光绘层，消除 Excellon 格式歧义。"""
    seen = set()
    uniq = []
    for h in holes:
        dia = round(float(h['dia']), 4)
        if dia <= 0:
            continue
        x1, y1 = round(float(h['x']), 4), round(float(h['y']), 4)
        x2, y2 = round(float(h.get('x2', x1)), 4), round(float(h.get('y2', y1)), 4)
        key = (dia, x1, y1, x2, y2, bool(h.get('slot')))
        if key not in seen:
            seen.add(key)
            uniq.append((dia, x1, y1, x2, y2, bool(h.get('slot'))))
    if not uniq:
        return False

    dias = sorted({u[0] for u in uniq})
    ap_map = {d: 10 + idx for idx, d in enumerate(dias)}
    lines = ['%FSLAX46Y46*%', '%MOMM*%', '%LPD*%', 'G01*']
    for d, code in ap_map.items():
        lines.append(f'%ADD{code}C,{d:.4f}*%')
    cur = None
    um = lambda v: str(int(round(v * 1e6)))
    for dia, x1, y1, x2, y2, is_slot in uniq:
        code = ap_map[dia]
        if code != cur:
            lines.append(f'D{code}*')
            cur = code
        if is_slot and (abs(x1 - x2) > 1e-6 or abs(y1 - y2) > 1e-6):
            lines.append(f'X{um(x1)}Y{um(y1)}D02*')
            lines.append(f'X{um(x2)}Y{um(y2)}D01*')
        else:
            lines.append(f'X{um(x1)}Y{um(y1)}D03*')
    lines.append('M02*')
    dst_path.write_text('\n'.join(lines) + '\n', encoding='ascii')
    return True


def raster_gerber(gerbv_bin, gbr_paths, out_png, origin_in, win_in, dpi):
    cmd = [
        gerbv_bin, '-q', '-x', 'png',
        '-D', str(dpi), '-B', '0',
        '-O', f'{origin_in[0]:.6f}x{origin_in[1]:.6f}',
        '-W', f'{win_in[0]:.6f}x{win_in[1]:.6f}',
        '-b', '#000000',
    ]
    for _ in gbr_paths:
        cmd.extend(['-f', '#ffffff'])
    cmd.extend(['-o', str(out_png)])
    cmd.extend(str(p) for p in gbr_paths)
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def img_mean(magick_bin, png_path):
    out = subprocess.check_output([magick_bin, str(png_path), '-format', '%[fx:mean]', 'info:'], text=True).strip()
    return float(out or '0')


def img_size(magick_bin, png_path):
    out = subprocess.check_output([magick_bin, str(png_path), '-format', '%wx%h', 'info:'], text=True).strip()
    w, h = out.split('x')
    return int(w), int(h)


def make_black(magick_bin, w, h, dst):
    subprocess.run([magick_bin, '-size', f'{w}x{h}', 'xc:black', str(dst)], check=True)


def bool_op(magick_bin, a, b, compose, dst):
    subprocess.run([magick_bin, str(a), str(b), '-compose', compose, '-composite', str(dst)], check=True)


def render_side(magick_bin, w, h, theme, pad_hex, masks, flip_x, out_png, tmp_dir, tag):
    """按物理叠层合成单面视图：网格底 -> 板材底色 -> 盖油暗铜 -> 无铜开窗 -> 露金焊盘 -> 丝印(扣开窗) -> 补强高亮 -> 板框线。"""
    m_solid = masks['solid']
    m_outline = masks['outline']
    m_cu = masks['cu']
    m_mask = masks['mask']
    m_silk = masks['silk']
    m_stiff = masks['stiff']

    p_cu_solid = tmp_dir / f'{tag}_cu_solid.png'
    p_open_bare = tmp_dir / f'{tag}_open_bare.png'
    p_pad_gold = tmp_dir / f'{tag}_pad_gold.png'
    p_silk_trim = tmp_dir / f'{tag}_silk_trim.png'

    bool_op(magick_bin, m_solid, m_cu, 'Multiply', p_cu_solid)
    # 开窗裸基材 = solid * mask - cu
    p_tmp = tmp_dir / f'{tag}_tmp.png'
    bool_op(magick_bin, m_solid, m_mask, 'Multiply', p_tmp)
    bool_op(magick_bin, p_tmp, m_cu, 'MinusSrc', p_open_bare)
    # 露金焊盘 = solid * cu * mask
    bool_op(magick_bin, p_cu_solid, m_mask, 'Multiply', p_pad_gold)
    # 丝印裁除开窗 = solid * silk - mask
    bool_op(magick_bin, m_solid, m_silk, 'Multiply', p_tmp)
    bool_op(magick_bin, p_tmp, m_mask, 'MinusSrc', p_silk_trim)

    # 底图（工程浅灰底，孔洞处自然露出该底色）
    canvas = tmp_dir / f'{tag}_canvas.png'
    subprocess.run([magick_bin, '-size', f'{w}x{h}', 'xc:#E8EEF5', str(canvas)], check=True)

    def paint_layer(color_hex, mask_png, opacity=100):
        colored = tmp_dir / f'{tag}_col.png'
        alpha_mask = mask_png
        if opacity < 100:
            alpha_mask = tmp_dir / f'{tag}_alpha.png'
            subprocess.run([magick_bin, str(mask_png), '-evaluate', 'Multiply', f'{opacity / 100.0:.3f}', str(alpha_mask)], check=True)
        subprocess.run([
            magick_bin, str(canvas),
            '(', '-size', f'{w}x{h}', f'xc:{color_hex}', str(alpha_mask), '-alpha', 'Off', '-compose', 'CopyOpacity', '-composite', ')',
            '-compose', 'Over', '-composite', str(canvas),
        ], check=True)

    paint_layer(theme['sub'], m_solid, 100)
    paint_layer(theme['cu_cov'], p_cu_solid, 100)
    paint_layer(theme['sub_open'], p_open_bare, 100)
    paint_layer(pad_hex, p_pad_gold, 100)
    paint_layer(theme['silk'], p_silk_trim, 96)

    if m_stiff is not None:
        p_stiff_in = tmp_dir / f'{tag}_stiff_in.png'
        p_stiff_edge = tmp_dir / f'{tag}_stiff_edge.png'
        bool_op(magick_bin, m_solid, m_stiff, 'Multiply', p_stiff_in)
        subprocess.run([magick_bin, str(p_stiff_in), '-morphology', 'EdgeOut', 'Disk:2.0', str(p_stiff_edge)], check=True)
        paint_layer(theme['stiff_fill'], p_stiff_in, 32)
        paint_layer(theme['stiff_edge'], p_stiff_edge, 95)

    # 叠一层柔和板框边线增强立体边界
    paint_layer('#0F172A', m_outline, 38)

    if flip_x:
        subprocess.run([magick_bin, str(canvas), '-flop', str(out_png)], check=True)
    else:
        shutil.copyfile(canvas, out_png)


def compose_sheet_svg(meta, theme, pad_hex, finish_label, top_png, bot_png, img_w, img_h):
    """用矢量中文工程图签包装正反面高清渲染图，输出 SVG 文本。"""
    top_b64 = base64.b64encode(top_png.read_bytes()).decode('ascii')
    bot_b64 = base64.b64encode(bot_png.read_bytes()).decode('ascii')

    pad_x = 32
    card_w = max(1160, img_w + 48)
    sheet_w = card_w + pad_x * 2
    disp_w = card_w - 32
    disp_h = int(round(img_h * (disp_w / float(img_w))))

    hygiene = meta['zip_hygiene']
    warn_h = (28 + 20 * len(hygiene)) if hygiene else 0
    hdr_h = 112
    card_hdr = 38
    gap = 22
    ftr_h = 40
    top_card_y = hdr_h + (warn_h + 14 if hygiene else 0)
    top_card_h = card_hdr + disp_h + 18
    bot_card_y = top_card_y + top_card_h + gap
    bot_card_h = card_hdr + disp_h + 18
    sheet_h = bot_card_y + bot_card_h + ftr_h + 16

    esc = html.escape
    stiff_note = '、'.join(meta['stiffener_files']) if meta['stiffener_files'] else '无独立补强层'
    drill_d = meta['drill']
    hole_detail = '，'.join(f'Ø{k}×{v}' for k, v in drill_d['pth_by_dia'].items()) or '0'

    warn_svg = ''
    if hygiene:
        wy = hdr_h
        lines_svg = ''.join(
            f'<text x="{pad_x + 16}" y="{wy + 38 + idx * 19}" font-size="13" fill="#9A3412">• {esc(msg)}</text>'
            for idx, msg in enumerate(hygiene)
        )
        warn_svg = f'''
  <rect x="{pad_x}" y="{wy}" width="{card_w}" height="{warn_h}" rx="6" fill="#FFF7ED" stroke="#EA580C" stroke-width="1.5"/>
  <text x="{pad_x + 14}" y="{wy + 20}" font-size="13.5" font-weight="700" fill="#C2410C">打包规范提示（混包易触发嘉立创自动转 Gerber 失败与 SMT 预览缺失）：</text>
  {lines_svg}'''

    return f'''<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="{sheet_w}" height="{sheet_h}" viewBox="0 0 {sheet_w} {sheet_h}" font-family="-apple-system, BlinkMacSystemFont, 'PingFang SC', 'Hiragino Sans GB', 'Noto Sans CJK SC', sans-serif">
  <rect width="{sheet_w}" height="{sheet_h}" fill="#F8FAFC"/>
  <rect x="{pad_x}" y="16" width="{card_w}" height="82" rx="8" fill="#0F172A"/>
  <text x="{pad_x + 20}" y="46" font-size="20" font-weight="700" fill="#F8FAFC">嘉立创上传包零信任实物仿真预览 · {esc(meta["file_name"])}</text>
  <text x="{pad_x + 20}" y="70" font-size="13.5" fill="#CBD5E1">外形 {meta["width_mm"]:.2f} × {meta["height_mm"]:.2f} mm  |  {meta["copper_layers"]} 层铜  |  镀铜孔 {drill_d["pth_holes"]}（{esc(hole_detail)}） 非镀铜孔 {drill_d["npth_holes"]}  |  补强层：{esc(stiff_note)}</text>
  <text x="{pad_x + 20}" y="89" font-size="12" fill="#94A3B8" font-family="ui-monospace, Menlo, monospace">SHA-256: {meta["sha256_12"]}  |  工艺配色：{esc(theme["label"])}（{esc(finish_label)}）  |  数据源：直接解压送审/回读原包光绘重建</text>
  {warn_svg}
  <!-- Top View -->
  <rect x="{pad_x}" y="{top_card_y}" width="{card_w}" height="{top_card_h}" rx="8" fill="#FFFFFF" stroke="#CBD5E1" stroke-width="1.5"/>
  <rect x="{pad_x}" y="{top_card_y}" width="{card_w}" height="{card_hdr}" rx="8" fill="#F1F5F9"/>
  <text x="{pad_x + 16}" y="{top_card_y + 24}" font-size="15" font-weight="700" fill="#0F172A">A  正面实物仿真 · Top View（正面直视：核对金手指第 1 脚、电极开窗露金、丝印朝向与过孔落区）</text>
  <image x="{pad_x + 16}" y="{top_card_y + card_hdr + 8}" width="{disp_w}" height="{disp_h}" href="data:image/png;base64,{top_b64}"/>

  <!-- Bottom View -->
  <rect x="{pad_x}" y="{bot_card_y}" width="{card_w}" height="{bot_card_h}" rx="8" fill="#FFFFFF" stroke="#CBD5E1" stroke-width="1.5"/>
  <rect x="{pad_x}" y="{bot_card_y}" width="{card_w}" height="{card_hdr}" rx="8" fill="#F1F5F9"/>
  <text x="{pad_x + 16}" y="{bot_card_y + 24}" font-size="15" font-weight="700" fill="#0F172A">B  背面实物仿真 · Bottom View（水平翻板直视，左↔右已按真实翻面镜像：核对背面 PI 补强区、背铜禁布与正字丝印）</text>
  <image x="{pad_x + 16}" y="{bot_card_y + card_hdr + 8}" width="{disp_w}" height="{disp_h}" href="data:image/png;base64,{bot_b64}"/>

  <!-- Legend -->
  <g transform="translate({pad_x + 8}, {bot_card_y + bot_card_h + 24})" font-size="12.5" fill="#334155">
    <rect x="0" y="-11" width="16" height="14" rx="2" fill="{pad_hex}" stroke="#92400E" stroke-width="0.8"/>
    <text x="22" y="0">阻焊/覆盖膜开窗露金（焊盘/金手指）</text>
    <rect x="250" y="-11" width="16" height="14" rx="2" fill="{theme["cu_cov"]}"/>
    <text x="272" y="0">阻焊/覆盖膜下走线与铜皮</text>
    <rect x="445" y="-11" width="16" height="14" rx="2" fill="{theme["sub"]}"/>
    <text x="467" y="0">无铜基材区</text>
    <rect x="560" y="-11" width="16" height="14" rx="2" fill="{theme["stiff_fill"]}" fill-opacity="0.38" stroke="{theme["stiff_edge"]}" stroke-width="1.5"/>
    <text x="582" y="0">PI/钢片补强区域高亮</text>
    <rect x="735" y="-11" width="16" height="14" rx="2" fill="#E8EEF5" stroke="#64748B" stroke-width="1"/>
    <text x="757" y="0">真实钻孔/铣槽穿透区</text>
  </g>
</svg>
'''


def generate_preview(src, out_png, substrate='auto', finish='enig', strict_zip=False, json_out=None):
    src_path = Path(src)
    if not src_path.exists():
        raise FileNotFoundError(f'{src} 不存在')
    gerbv_bin = find_bin('gerbv')
    magick_bin = find_bin('magick') or find_bin('convert')
    rsvg_bin = find_bin('rsvg-convert')
    if not gerbv_bin or not magick_bin:
        raise RuntimeError('缺少外部命令 gerbv 或 magick（请确认 /opt/homebrew/bin 已安装 gerbv 与 imagemagick）')

    f = F.facts(src_path, strict_zip=strict_zip)
    if f['problems']:
        return 1, {'problems': f['problems'], 'warnings': f['warnings'], 'zip_hygiene': f['zip_hygiene']}

    files = F.load_files(src_path)
    vis = classify_visual_layers(files)
    if not vis['outline']:
        return 1, {'problems': ['未找到板框层'], 'warnings': f['warnings'], 'zip_hygiene': f['zip_hygiene']}

    if substrate == 'auto':
        has_stiff = bool(vis['stiff_top'] or vis['stiff_bot'])
        substrate = 'fpc' if ('fpc' in src_path.name.lower() or has_stiff) else 'fr4-green'
    theme = THEMES[substrate]
    pad_hex, finish_label = FINISH_COLORS[finish]

    o = f['outline']
    w_mm, h_mm = float(o['width_mm']), float(o['height_mm'])
    if w_mm <= 0.1 or h_mm <= 0.1:
        return 1, {'problems': [f'板框尺寸异常：{w_mm}×{h_mm} mm'], 'warnings': f['warnings'], 'zip_hygiene': f['zip_hygiene']}

    margin_mm = max(2.0, min(6.0, max(w_mm, h_mm) * 0.03))
    x0_in = (float(o['x_min']) - margin_mm) / 25.4
    y0_in = (float(o['y_min']) - margin_mm) / 25.4
    win_w_in = (w_mm + 2 * margin_mm) / 25.4
    win_h_in = (h_mm + 2 * margin_mm) / 25.4
    # 控制单面板图宽度在 1350..1850 px 之间，兼顾细密 0.10mm 走线可读性与速度
    dpi = int(max(180, min(900, round(1600.0 / max(win_w_in, 0.25)))))
    if win_h_in * dpi < 300:
        dpi = int(min(1000, round(320.0 / max(win_h_in, 0.1))))

    if src_path.is_file():
        sha12 = hashlib.sha256(src_path.read_bytes()).hexdigest()[:12]
    else:
        h_obj = hashlib.sha256()
        for k in sorted(files):
            h_obj.update(k.encode('utf-8'))
            h_obj.update(files[k])
        sha12 = h_obj.hexdigest()[:12]

    with tempfile.TemporaryDirectory(prefix='jlc-prev-') as td:
        tmp = Path(td)
        staged = {}
        for idx, (name, raw) in enumerate(sorted(files.items())):
            ext = ('.' + name.rsplit('.', 1)[-1].lower()) if '.' in name else '.gbr'
            p = tmp / f'in_{idx:03d}{ext}'
            p.write_bytes(raw)
            staged[name] = p

        # 1. 板框光栅化 + 边界泛洪填充校验闭合性
        m_outline = tmp / 'm_outline.png'
        raster_gerber(gerbv_bin, [staged[n] for n in vis['outline']], m_outline, (x0_in, y0_in), (win_w_in, win_h_in), dpi)
        im_w, im_h = img_size(magick_bin, m_outline)

        m_body = tmp / 'm_body.png'
        # 轻度闭运算消除亚微米端点舍入缝（如 30nm D02 抬笔），而真缺边开口（>0.3mm）仍会漏水检出
        subprocess.run([
            magick_bin, str(m_outline),
            '-threshold', '10%', '-morphology', 'Close', 'Disk:1.5',
            '-bordercolor', 'black', '-border', '2',
            '-fill', '#ff00ff', '-draw', 'color 0,0 floodfill',
            '-shave', '2x2',
            '-fill', 'white', '-opaque', 'black',
            '-fill', 'black', '-opaque', '#ff00ff',
            str(m_body),
        ], check=True)

        outline_ratio = img_mean(magick_bin, m_outline)
        body_ratio = img_mean(magick_bin, m_body)
        # 闭合板框填充后的实心面积必定显著大于轮廓细线面积
        if body_ratio < max(0.03, outline_ratio * 2.2):
            return 1, {
                'problems': [f'板框未闭合（轮廓占比 {outline_ratio:.4f}，填充后 {body_ratio:.4f}），嘉立创平台无法生成仿真图与外形'],
                'warnings': f['warnings'],
                'zip_hygiene': f['zip_hygiene'],
            }

        # 2. 钻孔层（统一走 fab_facts 毫米坐标转标准 Gerber，彻底规避 Excellon 前导零歧义）
        m_drill = tmp / 'm_drill.png'
        synth_drl = tmp / 'synth_drill.gbr'
        if write_synth_drill_gerber(vis['drill_holes'], synth_drl):
            raster_gerber(gerbv_bin, [synth_drl], m_drill, (x0_in, y0_in), (win_w_in, win_h_in), dpi)
        else:
            make_black(magick_bin, im_w, im_h, m_drill)

        m_solid = tmp / 'm_solid.png'
        bool_op(magick_bin, m_body, m_drill, 'MinusSrc', m_solid)

        def layer_mask(key, tag_name):
            dst = tmp / f'm_{tag_name}.png'
            if vis[key]:
                raster_gerber(gerbv_bin, [staged[n] for n in vis[key]], dst, (x0_in, y0_in), (win_w_in, win_h_in), dpi)
            else:
                make_black(magick_bin, im_w, im_h, dst)
            return dst

        top_png = tmp / 'top_view.png'
        bot_png = tmp / 'bot_view.png'
        render_side(
            magick_bin, im_w, im_h, theme, pad_hex,
            masks={
                'solid': m_solid,
                'outline': m_outline,
                'cu': layer_mask('top_cu', 'top_cu'),
                'mask': layer_mask('top_mask', 'top_mask'),
                'silk': layer_mask('top_silk', 'top_silk'),
                'stiff': layer_mask('stiff_top', 'stiff_top') if vis['stiff_top'] else None,
            },
            flip_x=False, out_png=top_png, tmp_dir=tmp, tag='top',
        )
        render_side(
            magick_bin, im_w, im_h, theme, pad_hex,
            masks={
                'solid': m_solid,
                'outline': m_outline,
                'cu': layer_mask('bot_cu', 'bot_cu'),
                'mask': layer_mask('bot_mask', 'bot_mask'),
                'silk': layer_mask('bot_silk', 'bot_silk'),
                'stiff': layer_mask('stiff_bot', 'stiff_bot') if vis['stiff_bot'] else None,
            },
            flip_x=True, out_png=bot_png, tmp_dir=tmp, tag='bot',
        )

        stiff_names = [n.rsplit('/', 1)[-1] for n in (vis['stiff_top'] + vis['stiff_bot'])]
        meta = {
            'file_name': src_path.name,
            'sha256_12': sha12,
            'substrate': substrate,
            'finish': finish,
            'width_mm': w_mm,
            'height_mm': h_mm,
            'copper_layers': f['copper_layers'],
            'drill': f['drill'],
            'stiffener_files': stiff_names,
            'body_area_ratio': round(body_ratio, 4),
            'panel_pixel_size': [im_w, im_h],
            'zip_hygiene': f['zip_hygiene'],
            'warnings': f['warnings'],
            'problems': [],
        }

        out_path = Path(out_png)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        svg_file = tmp / 'sheet.svg'
        svg_file.write_text(compose_sheet_svg(meta, theme, pad_hex, finish_label, top_png, bot_png, im_w, im_h), encoding='utf-8')
        if rsvg_bin:
            subprocess.run([rsvg_bin, str(svg_file), '-o', str(out_path)], check=True)
        else:
            subprocess.run([magick_bin, str(top_png), str(bot_png), '-append', str(out_path)], check=True)
        meta['output_png'] = str(out_path)
        meta['output_size'] = list(img_size(magick_bin, out_path))

    if json_out:
        Path(json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(json_out).write_text(json.dumps(meta, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return 0, meta


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('src', help='上传嘉立创的 Gerber .zip 或目录')
    ap.add_argument('--out', required=True, help='输出正反面实物仿真预览图 PNG 路径')
    ap.add_argument('--substrate', choices=['auto', *THEMES.keys()], default='auto', help='基材与阻焊颜色（默认 auto 自动识别 FPC/FR-4）')
    ap.add_argument('--finish', choices=list(FINISH_COLORS.keys()), default='enig', help='焊盘表面处理配色（默认 enig 沉金）')
    ap.add_argument('--strict-zip', action='store_true', help='若 zip 含子目录、PDF/TXT 说明混包或非 ASCII 文件名则报错退出 1')
    ap.add_argument('--json-out', help='输出预览元数据 JSON 路径')
    args = ap.parse_args(argv)
    try:
        code, info = generate_preview(
            args.src, args.out,
            substrate=args.substrate, finish=args.finish,
            strict_zip=args.strict_zip, json_out=args.json_out,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(f'预览生成失败：{exc}', file=sys.stderr)
        return 2
    if code != 0:
        for p in info.get('problems', []):
            print(f'阻断问题：{p}', file=sys.stderr)
        return code
    print(f'已生成实物仿真预览：{info["output_png"]}（{info["output_size"][0]}×{info["output_size"][1]} px，'
          f'{info["width_mm"]:.2f}×{info["height_mm"]:.2f} mm，{info["copper_layers"]} 层，SHA-256 前缀 {info["sha256_12"]}）')
    for w in info.get('zip_hygiene', []):
        print(f'打包提示：{w}', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
