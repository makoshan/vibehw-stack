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
from collections import deque
import hashlib
import html
import json
import math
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


def parse_excellon_toolpaths(text, name):
    """无损解析 Excellon 钻孔与铣槽完整刀路（含单孔、R 重复孔、G85 槽孔、M15..M16 多段折线与 G02/G03 圆弧铣槽）。

    返回: (holes, problems)
      hole 为 dict(dia, x, y, slot, pts=[...])；多段/圆弧铣槽完整保留全部折点 pts，
      遇到缺少半径/圆心的圆弧或半径补偿等无法无损还原的指令时写入 problems 阻断报错。
    """
    unit, int_dec, zeros = 1.0, None, None
    tools, cur = {}, None
    holes, problems = [], []
    x = y = 0.0
    ox = oy = 0.0
    incremental = False
    routing = False
    plunged = False
    saw_m15 = False
    interp = 'drill'
    arc_rad = None
    pending_i = None
    pending_j = None
    raw_up_lines = [ln.strip().upper() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith(';')]
    has_m48 = 'M48' in raw_up_lines[:40]
    has_hdr_end = any(ln in ('%', 'M95') for ln in raw_up_lines)
    if has_m48 and not has_hdr_end:
        return [], [f'{name}: 含 M48 头声明但缺少 % 或 M95 头结束符']
    header = has_m48 or has_hdr_end
    ended_by = None

    def num(s):
        neg = s.startswith('-')
        s = s.lstrip('+-')
        if '.' in s:
            v = float(s)
        else:
            i, d = int_dec or ((2, 4) if unit != 1.0 else (3, 3))
            if zeros == 'LZ':
                s = s.ljust(i + d, '0')
            v = int(s) / 10 ** d if s else 0.0
        return (-v if neg else v) * unit

    for raw in text.splitlines():
        s = raw.strip()
        if not s:
            continue
        if s.startswith(';'):
            u_c = s.upper().replace(' ', '')
            mf = re.search(r';FILE_FORMAT=(\d+):(\d+)', u_c)
            if mf and int_dec is None:
                int_dec = (int(mf.group(1)), int(mf.group(2)))
            continue
        u = s.upper()
        if ended_by is not None:
            if u in ('%', 'M30', 'M00'):
                continue
            problems.append(f'{name}: 结束指令 {ended_by} 之后仍存在指令 {u}（疑似 Format 1 中途停机 M00），拒绝截断丢孔')
            break
        m = re.match(r'(METRIC|INCH)(?:,(LZ|TZ))?(?:,(0*)\.(0*))?', u)
        if m:
            unit = 25.4 if m.group(1) == 'INCH' else 1.0
            zeros = m.group(2) or zeros
            if m.group(3) is not None:
                int_dec = (len(m.group(3)), len(m.group(4)))
            continue
        if u in ('M48',):
            header = True
            continue
        if u in ('%', 'M95'):
            header = False
            continue
        if u in ('M30', 'M00'):
            if pending_i is not None or pending_j is not None:
                problems.append(f'{name}: 悬空的圆心偏移 I/J 未跟随圆弧终点即结束 {u}')
                pending_i = pending_j = None
            ended_by = u
            continue
        if u == 'M71':
            unit = 1.0
            continue
        if u == 'M72':
            unit = 25.4
            continue
        if u in ('ICI,ON', 'G91'):
            incremental = True
            continue
        if u in ('ICI,OFF', 'G90'):
            incremental = False
            continue

        m = re.fullmatch(r'T0*(\d+)(?:[FSBHZ][\d.]+)*C([\d.]+)(?:[FSBHZ][\d.]+)*', u)
        if m:
            tools[m.group(1)] = float(m.group(2)) * unit
            if not header:
                cur = m.group(1)
            continue
        m = re.fullmatch(r'T0*(\d+)', u)
        if m:
            cur = m.group(1) if m.group(1) != '0' else None
            continue
        if header and re.fullmatch(r'FMAT,1', u):
            problems.append(f'{name}: 不支持旧版 Excellon Format 1（FMAT,1），请导出 Format 2 钻孔文件')
            continue
        if header and re.fullmatch(r'(?:FMAT,2|VER,\d+|DETECT,(?:ON|OFF)|ATC,(?:ON|OFF))', u):
            continue

        if u == 'G05':
            if pending_i is not None or pending_j is not None:
                problems.append(f'{name}: 悬空的圆心偏移 I/J 未跟随圆弧终点即切回 G05')
                pending_i = pending_j = None
            routing = False
            plunged = False
            interp = 'drill'
            continue
        if u == 'M15':
            saw_m15 = True
            routing = True
            plunged = True
            if interp in ('drill', 'G00'):
                interp = 'G01'
            continue
        if u in ('M16', 'M17'):
            if pending_i is not None or pending_j is not None:
                problems.append(f'{name}: 悬空的圆心偏移 I/J 未跟随圆弧终点即抬刀 {u}')
                pending_i = pending_j = None
            plunged = False
            continue
        if re.fullmatch(r'M0*47(?:,.*)?', u):
            continue
        if u.startswith('M'):
            problems.append(f'{name}: 不支持的 Excellon M 指令 {u}，拒绝生成可能失真的预览掩模')
            continue

        # G04 / G04X# 为纯粹暂停延时（X# 表示秒数而非坐标），必须独立吞掉且绝不改动当前 (x, y) 或产生孔位
        if re.fullmatch(r'G0*4(?:X[+-]?[\d.]+)?', u):
            continue

        rep = re.match(r'R0*(\d+)(.*)$', u)
        if rep:
            cnt = int(rep.group(1))
            rep_tail = rep.group(2)
            rep_left = re.sub(r'[XY][+-]?[\d.]+|\s+', '', rep_tail)
            rc = dict(re.findall(r'([XY])([+-]?[\d.]+)', rep_tail))
            if routing or not rc or rep_left or not cur:
                problems.append(f'{name}: 不支持的铣槽或异常重复指令 {u}')
                continue
            if cur not in tools:
                problems.append(f'{name}: 使用了未定义刀具 T{cur}')
                continue
            dx = num(rc['X']) if 'X' in rc else 0.0
            dy = num(rc['Y']) if 'Y' in rc else 0.0
            dia = tools[cur]
            for _ in range(cnt):
                x += dx
                y += dy
                if dia > 0:
                    holes.append({'dia': dia, 'x': x, 'y': y, 'slot': False})
            continue

        g85 = re.match(r'(.*?)G85(.*)', u)
        if g85:
            g85_l = re.sub(r'[XY][+-]?[\d.]+|\s+', '', g85.group(1))
            g85_r = re.sub(r'[XY][+-]?[\d.]+|\s+', '', g85.group(2))
            c1 = dict(re.findall(r'([XY])([+-]?[\d.]+)', g85.group(1)))
            c2 = dict(re.findall(r'([XY])([+-]?[\d.]+)', g85.group(2)))
            if g85_l or g85_r or not c1 or not c2 or not cur:
                problems.append(f'{name}: 异常 G85 槽孔指令 {u}')
                continue
            if incremental:
                x1 = x + (num(c1['X']) if 'X' in c1 else 0.0)
                y1 = y + (num(c1['Y']) if 'Y' in c1 else 0.0)
                x2 = x1 + (num(c2['X']) if 'X' in c2 else 0.0)
                y2 = y1 + (num(c2['Y']) if 'Y' in c2 else 0.0)
            else:
                x1 = (ox + num(c1['X'])) if 'X' in c1 else x
                y1 = (oy + num(c1['Y'])) if 'Y' in c1 else y
                x2 = (ox + num(c2['X'])) if 'X' in c2 else x1
                y2 = (oy + num(c2['Y'])) if 'Y' in c2 else y1
            if cur not in tools:
                problems.append(f'{name}: 使用了未定义刀具 T{cur}')
            else:
                holes.append({'dia': tools[cur], 'x': x1, 'y': y1, 'x2': x2, 'y2': y2, 'slot': True, 'pts': [(x1, y1), (x2, y2)]})
            x, y = x2, y2
            continue

        body = u
        unsupported_cmd = False
        while True:
            gm = re.match(r'G0*(\d+)(.*)', body)
            if not gm:
                break
            gcode = int(gm.group(1))
            body = gm.group(2)
            if gcode == 0:
                routing = True
                plunged = False
                interp = 'G00'
            elif gcode in (1, 2, 3):
                routing = True
                interp = f'G0{gcode}'
            elif gcode == 5:
                routing = False
                plunged = False
                interp = 'drill'
            elif gcode == 90:
                incremental = False
            elif gcode == 91:
                incremental = True
            else:
                problems.append(f'{name}: 不支持的 Excellon G 指令 G{gcode:02d}（{u}），拒绝生成可能失真的预览掩模')
                unsupported_cmd = True
                break
        if unsupported_cmd:
            continue

        leftover = re.sub(r'[XYIJA][+-]?[\d.]+|\s+', '', body)
        if leftover:
            problems.append(f'{name}: 未识别的 Excellon 指令 {u}，拒绝生成可能失真的预览掩模')
            continue

        pairs = re.findall(r'([XYIJA])([+-]?[\d.]+)', body)
        if len(pairs) != len({k for k, _ in pairs}):
            problems.append(f'{name}: 同一行含重复坐标轴参数 {u}')
            continue
        c = dict(pairs)
        if ('I' in c or 'J' in c) and not routing:
            problems.append(f'{name}: 钻孔模式不可携带圆心偏移 I/J（{u}）')
            continue
        if 'I' in c:
            pending_i = num(c['I'])
        if 'J' in c:
            pending_j = num(c['J'])
        if 'A' in c:
            if not routing:
                problems.append(f'{name}: 钻孔模式不支持圆弧半径参数 A（{u}）')
                continue
            arc_rad = abs(num(c['A']))
            if 'I' not in c and 'J' not in c:
                pending_i = pending_j = None
        if 'X' not in c and 'Y' not in c:
            continue

        if (pending_i is not None or pending_j is not None) and interp not in ('G02', 'G03'):
            problems.append(f'{name}: 非圆弧铣槽指令 {interp} 不可携带圆心偏移 I/J（{u}）')
            pending_i = pending_j = None
            continue

        if incremental:
            nx = x + (num(c['X']) if 'X' in c else 0.0)
            ny = y + (num(c['Y']) if 'Y' in c else 0.0)
        else:
            nx = (ox + num(c['X'])) if 'X' in c else x
            ny = (oy + num(c['Y'])) if 'Y' in c else y

        if not routing:
            if cur:
                if cur not in tools:
                    problems.append(f'{name}: 使用了未定义刀具 T{cur}')
                else:
                    holes.append({'dia': tools[cur], 'x': nx, 'y': ny, 'slot': False})
            x, y = nx, ny
            continue

        is_cutting = (interp in ('G01', 'G02', 'G03')) and (plunged or not saw_m15)
        if not is_cutting:
            x, y = nx, ny
            continue

        if not cur or cur not in tools:
            problems.append(f'{name}: 铣槽刀路缺少有效刀具定义（T{cur or "?"}）')
            x, y = nx, ny
            continue
        dia = tools[cur]

        if interp == 'G01':
            holes.append({'dia': dia, 'x': x, 'y': y, 'x2': nx, 'y2': ny, 'slot': True, 'pts': [(x, y), (nx, ny)]})
        else:
            cw = (interp == 'G02')
            if pending_i is not None or pending_j is not None:
                cx = x + (pending_i if pending_i is not None else 0.0)
                cy = y + (pending_j if pending_j is not None else 0.0)
                pending_i = pending_j = None
                r0 = math.hypot(x - cx, y - cy)
                r1 = math.hypot(nx - cx, ny - cy)
                if r0 < 1e-6 or abs(r0 - r1) > max(0.05, r0 * 0.05):
                    problems.append(f'{name}: 圆弧铣槽 {interp} 圆心半径不一致（{r0:.3f} vs {r1:.3f} mm）')
                    x, y = nx, ny
                    continue
            elif arc_rad is not None and arc_rad > 1e-6:
                chord = math.hypot(nx - x, ny - y)
                if chord < 1e-6 or chord > 2.0 * arc_rad + 1e-3:
                    problems.append(f'{name}: 圆弧铣槽 {interp} 弦长 {chord:.3f} mm 与半径 A={arc_rad:.3f} mm 不匹配')
                    x, y = nx, ny
                    continue
                mx, my = 0.5 * (x + nx), 0.5 * (y + ny)
                half_c = 0.5 * chord
                h_dist = math.sqrt(max(0.0, arc_rad * arc_rad - half_c * half_c))
                ux, uy = (nx - x) / chord, (ny - y) / chord
                if cw:
                    cx, cy = mx + h_dist * uy, my - h_dist * ux
                else:
                    cx, cy = mx - h_dist * uy, my + h_dist * ux
            else:
                problems.append(f'{name}: 圆弧铣槽 {interp} 缺少圆心偏移 I/J 或半径 A')
                x, y = nx, ny
                continue

            r_arc = math.hypot(x - cx, y - cy)
            a0 = math.atan2(y - cy, x - cx)
            a1 = math.atan2(ny - cy, nx - cx)
            if math.hypot(nx - x, ny - y) < 1e-6:
                sweep = 2.0 * math.pi
            elif cw:
                sweep = (a0 - a1) % (2.0 * math.pi)
            else:
                sweep = (a1 - a0) % (2.0 * math.pi)
            n_seg = max(16, int(math.ceil(sweep / 0.05)))
            pts = [(x, y)]
            for k_seg in range(1, n_seg):
                ang = (a0 - sweep * k_seg / n_seg) if cw else (a0 + sweep * k_seg / n_seg)
                pts.append((cx + r_arc * math.cos(ang), cy + r_arc * math.sin(ang)))
            pts.append((nx, ny))
            holes.append({'dia': dia, 'x': x, 'y': y, 'x2': nx, 'y2': ny, 'slot': True, 'pts': pts})
        x, y = nx, ny

    return holes, problems


def parse_drill_span(name, text, copper_layers):
    """解析 Excellon 钻孔文件的起止铜层跨度 (l_start, l_end)，1 为顶层，copper_layers 为底层。

    支持 Gerber X2 `TF.FileFunction,Plated,<a>,<b>,...`、`;LAYER=<a>..<b>` 头注释及 KiCad / 嘉立创EDA
    盲埋孔文件名（如 `*-F_Cu-In1_Cu.drl`、`*-In1_Cu-In2_Cu.drl`、`*-L1-L2.drl`、`*Blind_1-2.DRL`）。
    若显式声明 Blind/Buried 却缺失起止层号或层号越界，返回 `(None, 错误信息)` 由上层阻断报错。
    """
    n_cu = max(1, int(copper_layers or 1))
    base = name.rsplit('/', 1)[-1]
    low = base.lower()
    stem = low.rsplit('.', 1)[0]

    span = None
    explicit_partial = False
    for raw in text.splitlines()[:80]:
        s = raw.strip()
        if s in ('%', 'M95'):
            break
        if not s.startswith(';'):
            continue
        u = s.upper().replace(' ', '')
        m = re.search(r'TF\.FILEFUNCTION,(?:NONPLATED|PLATED),(\d+),(\d+)', u)
        if m:
            span = (int(m.group(1)), int(m.group(2)))
            break
        m = re.search(r';LAYERS?=L?(\d+)(?:\.\.|[-:,/])L?(\d+)', u)
        if m:
            span = (int(m.group(1)), int(m.group(2)))
            break
        if re.search(r'\b(BLIND|BURIED)\b', s, re.I):
            explicit_partial = True

    if span is None:
        m = re.search(r'(?:^|[-_.])f[._]cu[-_]+in(\d+)[._]cu(?:$|[-_.])', stem)
        if m:
            span = (1, int(m.group(1)) + 1)
        m = (span is None) and re.search(r'(?:^|[-_.])in(\d+)[._]cu[-_]+in(\d+)[._]cu(?:$|[-_.])', stem)
        if m:
            span = (int(m.group(1)) + 1, int(m.group(2)) + 1)
        m = (span is None) and re.search(r'(?:^|[-_.])in(\d+)[._]cu[-_]+b[._]cu(?:$|[-_.])', stem)
        if m:
            span = (int(m.group(1)) + 1, n_cu)
        m = (span is None) and re.search(r'(?:^|[-_.])f[._]cu[-_]+b[._]cu(?:$|[-_.])', stem)
        if m:
            span = (1, n_cu)
        m = (span is None) and re.search(r'(?:^|[-_.])l(\d+)[-_.]l(\d+)(?:$|[-_.])', stem)
        if m:
            span = (int(m.group(1)), int(m.group(2)))
        m = (span is None) and re.search(r'(?:blind|buried)[-_a-z]*?l?(\d+)[-_.]l?(\d+)(?:$|[-_.])', stem)
        if m:
            span = (int(m.group(1)), int(m.group(2)))

    if re.search(r'(?:^|[^a-z])(blind|buried)(?:[^a-z]|$)', stem):
        explicit_partial = True

    if span is not None:
        a, b = min(span[0], span[1]), max(span[0], span[1])
        if a < 1 or b > n_cu:
            return None, f'{name}: 钻孔跨层 L{a}-L{b} 超出总铜层数 1..{n_cu}'
        if n_cu > 1 and a == b:
            return None, f'{name}: 钻孔起止铜层相同（L{a}-L{b}），无效跨层'
        return (a, b), None

    if explicit_partial:
        return None, f'{name}: 盲埋孔钻孔文件未标明起止层号（如 TF.FileFunction,Plated,1,2,Blind 或 L1-L2），无法确定正反面开口'

    return (1, n_cu), None


def x2_polarity(text):
    """提取 Gerber X2 `TF.FilePolarity`（`positive` 或 `negative`，未声明返回 `''`）。"""
    cleaned = re.sub(r'(?m)^\s*G0?4(?!\s*#@!)\b[^*]*\*', '', text)
    m = (re.search(r'%TF\.FilePolarity,([^*%]*)\*?%', cleaned, re.I)
         or re.search(r'G04\s*#@!\s*TF\.FilePolarity,([^*]*)\*', cleaned, re.I))
    return m.group(1).strip().lower() if m else ''


def classify_visual_layers(files, copper_layers=None):
    """识别正反铜、阻焊/覆盖膜、丝印、板框、FPC 补强层及按跨层区分顶/底面开口的钻孔。"""
    if copper_layers is None:
        n_cu = 0
        for name, data in files.items():
            if name.lower().endswith('.gbrjob'):
                continue
            txt = F.text_of(data)
            if F.is_excellon(name, txt):
                continue
            if F.GERBER_EXT.search(name) and re.search(r'%FS|%MO|D0?[123]\*', txt):
                r = F.layer_role(name, F.x2_function(txt))
                if r and r[0] == 'copper':
                    n_cu += 1
        copper_layers = max(1, n_cu)
    else:
        copper_layers = max(1, int(copper_layers))

    layers = {
        'top_cu': [], 'bot_cu': [],
        'top_mask': [], 'bot_mask': [],
        'top_silk': [], 'bot_silk': [],
        'outline': [],
        'stiff_top': [], 'stiff_bot': [],
        'drill_holes': [],
        'drill_holes_top': [],
        'drill_holes_bot': [],
        'drill_problems': [],
        'polarities': {},
    }
    for name, data in sorted(files.items()):
        if name.lower().endswith('.gbrjob'):
            continue
        text = F.text_of(data)
        if F.is_excellon(name, text):
            span, span_err = parse_drill_span(name, text, copper_layers)
            if span_err:
                layers['drill_problems'].append(span_err)
                continue
            hs, drl_probs = parse_excellon_toolpaths(text, name)
            if drl_probs:
                layers['drill_problems'].extend(drl_probs)
                continue
            layers['drill_holes'].extend(hs)
            if span[0] == 1:
                layers['drill_holes_top'].extend(hs)
            if span[1] == copper_layers:
                layers['drill_holes_bot'].extend(hs)
            continue
        base = name.rsplit('/', 1)[-1]
        low = base.lower()
        stem = low.rsplit('.', 1)[0]
        ext = low.rsplit('.', 1)[-1] if '.' in low else ''
        is_gerber_like = bool((F.GERBER_EXT.search(low) or ext in ('gtsl', 'gbsl')) and re.search(r'%FS|%MO|D0?[123]\*', text))
        if not is_gerber_like:
            continue
        fn = F.x2_function(text).lower()
        pol = x2_polarity(text)
        if pol and pol not in ('positive', 'negative'):
            layers['drill_problems'].append(f'{name}: 非法 TF.FilePolarity 值 {pol!r}（仅支持 Positive 或 Negative）')
            continue
        if pol:
            layers['polarities'][name] = pol

        # 1. 标准制板层（铜层、板框、钢网、阻焊、丝印、装配/胶水/Courtyard）优先判定，防止项目名含 pi/stiff 词元误吞标准层
        if ext == 'gtsl':
            layers['stiff_top'].append(name)
            continue
        if ext == 'gbsl':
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
                if pol == 'negative':
                    layers['drill_problems'].append(f'{name}: 板框层不支持 TF.FilePolarity,Negative')
                    continue
                cleaned_o = re.sub(r'(?m)^\s*G0?4\b[^*]*\*', '', text)
                if re.search(r'%SR(?:X(?!1Y1\*)[\d]+|Y(?!1\*)[\d]+)|%AB\d+', cleaned_o):
                    layers['drill_problems'].append(f'{name}: 板框层含 %SR/%AB 阶梯重复或块孔径，外接包络无法静态展开')
                    continue
                layers['outline'].append(name)
                continue
            if role[0] == 'paste':
                continue

        # 阻焊 / 覆盖膜开窗
        if fn.startswith('soldermask') and (',bot' in fn or ',top' in fn):
            layers['bot_mask' if ',bot' in fn else 'top_mask'].append(name)
            continue
        if ext == 'gts' or re.search(r'(^|[-_.])f[._]mask$|topsoldermask', stem):
            layers['top_mask'].append(name)
            continue
        if ext == 'gbs' or re.search(r'(^|[-_.])b[._]mask$|bottomsoldermask', stem):
            layers['bot_mask'].append(name)
            continue

        # 丝印
        if fn.startswith('legend') and (',bot' in fn or ',top' in fn):
            layers['bot_silk' if ',bot' in fn else 'top_silk'].append(name)
            continue
        if ext == 'gto' or re.search(r'(^|[-_.])f[._]silk|topsilkscreen', stem):
            layers['top_silk'].append(name)
            continue
        if ext == 'gbo' or re.search(r'(^|[-_.])b[._]silk|bottomsilkscreen', stem):
            layers['bot_silk'].append(name)
            continue

        # 常见非补强辅助层（装配图、贴片胶、Courtyard、纯尺寸注释层）直接跳过
        if fn.startswith(('glue', 'assemblydrawing', 'component', 'fab', 'courtyard')) or re.search(
            r'(^|[-_.])([fb][._](fab|adhes|crtyd)|user[._](drawings|comments|eco[12]))$', stem
        ):
            continue

        # 2. 仅对未归入标准制板层的剩余光绘识别 FPC 补强层（PI 词元须带补强/面别上下文，避免误伤 sensor-pi-* 项目前缀）
        is_stiff = bool(
            re.search(
                r'(stiffener|reinforce|(?:back|bot|bottom|top|front|stiff|user[_.]?\d+)[-_.]*pi(?![a-z])|(?<![a-z0-9])pi[-_.]*(?:stiff|reinforce|total\d*))',
                stem,
            )
        )
        if is_stiff:
            top_hits = list(re.finditer(r'topstiffener|frontstiffener|(?:^|[-_.])(top|front|f)(?:$|[-_.])', stem))
            bot_hits = list(re.finditer(r'bottomstiffener|backstiffener|(?:^|[-_.])(back|bot|bottom|b)(?:$|[-_.])', stem))
            top_pos = top_hits[-1].start() if top_hits else -1
            bot_pos = bot_hits[-1].start() if bot_hits else -1
            if top_pos > bot_pos:
                layers['stiff_top'].append(name)
            else:
                layers['stiff_bot'].append(name)
            continue
    return layers


def write_synth_drill_gerber(holes, dst_path):
    """将完整钻孔与多段/圆弧铣槽刀路写成标准 RS-274X 光绘层，消除 Excellon 格式歧义与折点丢失。"""
    seen = set()
    uniq = []
    for h in holes:
        dia = round(float(h['dia']), 4)
        if dia <= 0:
            continue
        is_slot = bool(h.get('slot'))
        raw_pts = h.get('pts')
        if is_slot and raw_pts and len(raw_pts) >= 2:
            pts = tuple((round(float(px), 4), round(float(py), 4)) for px, py in raw_pts)
        elif is_slot:
            x1, y1 = round(float(h['x']), 4), round(float(h['y']), 4)
            x2, y2 = round(float(h.get('x2', x1)), 4), round(float(h.get('y2', y1)), 4)
            pts = ((x1, y1), (x2, y2))
        else:
            pts = ((round(float(h['x']), 4), round(float(h['y']), 4)),)
        key = (dia, is_slot, pts)
        if key not in seen:
            seen.add(key)
            uniq.append((dia, is_slot, pts))
    if not uniq:
        return False

    dias = sorted({u[0] for u in uniq})
    ap_map = {d: 10 + idx for idx, d in enumerate(dias)}
    lines = ['%FSLAX46Y46*%', '%MOMM*%', '%LPD*%', 'G01*']
    for d, code in ap_map.items():
        lines.append(f'%ADD{code}C,{d:.4f}*%')
    cur = None
    um = lambda v: str(int(round(v * 1e6)))
    for dia, is_slot, pts in uniq:
        code = ap_map[dia]
        if code != cur:
            lines.append(f'D{code}*')
            cur = code
        if is_slot and len(pts) >= 2 and any(abs(px - pts[0][0]) > 1e-6 or abs(py - pts[0][1]) > 1e-6 for px, py in pts[1:]):
            lines.append(f'X{um(pts[0][0])}Y{um(pts[0][1])}D02*')
            for px, py in pts[1:]:
                lines.append(f'X{um(px)}Y{um(py)}D01*')
        else:
            lines.append(f'X{um(pts[0][0])}Y{um(pts[0][1])}D03*')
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


def build_even_odd_body_mask(magick_bin, m_outline_png, m_body_png, tmp_dir, dpi=300):
    """基于 (8,4) 数字拓扑黑白游程二部图的奇偶嵌套深度构造实心板体掩模，并逐轮廓独立校验闭合性。

    1. 白轮廓走 8-连通、黑背景走 4-连通（离散 Jordan 闭曲线定理严格成立）：
       每一条独立的白色轮廓分量必须至少分隔 2 个不同的黑色连通域（拦截任何游离未闭合外框或未闭合内铣槽，
       即使外框开口同时内部存在闭合铣槽也不会误把铣槽当成板体放行）。
    2. 逐像素沿轮廓短轴方向检查两侧黑域分隔性（拦截开口轮廓与闭合回路粘连成 'P' 形的单侧悬空边）。
    3. 闭合校验通过后，按二部图 BFS 奇偶深度（depth=0 板外，depth=1 板体，depth=2 内铣槽挖空，depth=3 槽内岛）生成掩模。
    返回: (body_ratio, closure_problem)，闭合正常时 closure_problem 为 None。
    """
    closed_pgm = tmp_dir / 'outline_closed.pgm'
    subprocess.run([
        magick_bin, str(m_outline_png),
        '-colorspace', 'Gray', '-threshold', '10%',
        '-morphology', 'Close', 'Disk:1.5',
        '-threshold', '50%', '-depth', '8',
        f'pgm:{closed_pgm}',
    ], check=True)

    raw = closed_pgm.read_bytes()
    idx = 0
    tokens = []
    n_raw = len(raw)
    while len(tokens) < 4 and idx < n_raw:
        while idx < n_raw and raw[idx] in b' \t\r\n':
            idx += 1
        if idx < n_raw and raw[idx] == ord('#'):
            while idx < n_raw and raw[idx] != ord('\n'):
                idx += 1
            continue
        start = idx
        while idx < n_raw and raw[idx] not in b' \t\r\n#':
            idx += 1
        if idx > start:
            tokens.append(raw[start:idx])
    if len(tokens) < 4 or tokens[0] != b'P5':
        raise RuntimeError('无法解析板框 PGM 掩模头')
    w, h = int(tokens[1]), int(tokens[2])
    # 跳过 maxval 后的单个空白分隔字节
    idx += 1
    pixels = memoryview(raw)[idx:idx + w * h]
    if len(pixels) != w * h:
        raise RuntimeError(f'PGM 像素长度不符：期望 {w * h}，实际 {len(pixels)}')

    # 1. 按行提取黑白交替游程（color 0 = 黑域，color 1 = 白轮廓线），四周包 1 圈虚拟黑边确保外背景连通为单一根
    parent = []
    rows_runs = []

    def new_run():
        rid = len(parent)
        parent.append(rid)
        return rid

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    ext_seed = new_run()
    touches_viewport_edge = False
    run_re = re.compile(b'\x00+|[^\x00]+')
    for y in range(h):
        row_bytes = bytes(pixels[y * w:(y + 1) * w])
        cur = []
        for m in run_re.finditer(row_bytes):
            s, e = m.start(), m.end()
            c = 0 if row_bytes[s] == 0 else 1
            rid = new_run()
            if y == 0 or y == h - 1 or s == 0 or e == w:
                if c == 0:
                    union(rid, ext_seed)
                else:
                    touches_viewport_edge = True
            cur.append((s, e, c, rid))
        rows_runs.append(cur)

    if touches_viewport_edge:
        make_black(magick_bin, w, h, m_body_png)
        return 0.0, '板框超出视口边界（可能含阶梯重复 %SR 或坐标变换 %LM/%LR/%LS），拒绝输出裁切失真预览'

    # 2. 相邻行合并：白轮廓采用 8-连通（含对角接触 s2 <= e1 且 e2 >= s1），黑背景与黑白邻接采用 4-连通
    raw_bw_edges = []
    for y in range(h):
        cur = rows_runs[y]
        for i in range(len(cur) - 1):
            _, _, c1, r1 = cur[i]
            _, _, c2, r2 = cur[i + 1]
            if c1 != c2:
                raw_bw_edges.append((r1, r2) if c1 == 0 else (r2, r1))
        if y == 0:
            continue
        prev = rows_runs[y - 1]
        j0 = 0
        n_cur = len(cur)
        for s1, e1, c1, r1 in prev:
            while j0 < n_cur and cur[j0][1] < s1:
                j0 += 1
            j = j0
            while j < n_cur and cur[j][0] <= e1:
                s2, e2, c2, r2 = cur[j]
                if c1 == 1 and c2 == 1:
                    union(r1, r2)
                elif max(s1, s2) < min(e1, e2):
                    if c1 == c2:
                        union(r1, r2)
                    else:
                        raw_bw_edges.append((r1, r2) if c1 == 0 else (r2, r1))
                j += 1

    # 3. 构造压缩后的黑色区域 ↔ 白色轮廓组件二部图，并逐条独立检验白轮廓闭环性
    b_to_w = {}
    w_to_b = {}
    for br, wr in raw_bw_edges:
        rb, rw = find(br), find(wr)
        b_to_w.setdefault(rb, set()).add(rw)
        w_to_b.setdefault(rw, set()).add(rb)

    w_comp_px = {}
    for cur in rows_runs:
        for s, e, c, rid in cur:
            if c == 1:
                rw = find(rid)
                w_comp_px[rw] = w_comp_px.get(rw, 0) + (e - s)

    if not w_comp_px:
        make_black(magick_bin, w, h, m_body_png)
        return 0.0, '板框层无有效轮廓像素，嘉立创平台无法生成仿真图与外形'

    open_comp_px = [px for rw, px in w_comp_px.items() if len(w_to_b.get(rw, ())) < 2]
    if open_comp_px:
        make_black(magick_bin, w, h, m_body_png)
        return 0.0, (
            f'板框存在 {len(open_comp_px)} 条未闭合轮廓（未分隔内外区域，最大开口轮廓 {max(open_comp_px)} px），'
            '嘉立创平台无法生成仿真图与外形'
        )

    # 4. 短轴跨线两侧黑域一致性检验：拦截开口边粘连在闭合铣槽上的 'P' 形/单端悬空开口边
    ext_b = find(ext_seed) + 1
    b_grid = [0] * (w * h)
    for y, cur in enumerate(rows_runs):
        off = y * w
        for s, e, c, rid in cur:
            if c == 0:
                b_grid[off + s:off + e] = [find(rid) + 1] * (e - s)

    col_b_up = [ext_b] * w
    col_y_start = [0] * w
    up_info = {}
    for y in range(h):
        off = y * w
        for s, e, c, _ in rows_runs[y]:
            if c == 0:
                for x in range(s, e):
                    col_b_up[x] = b_grid[off + x]
                    col_y_start[x] = y + 1
            else:
                up_info[(y, s)] = (col_b_up[s:e], col_y_start[s:e])

    col_b_dn = [ext_b] * w
    col_y_end = [h] * w
    dang_mask = bytearray(w * h)
    thin_samples = []
    for y in range(h - 1, -1, -1):
        off = y * w
        cur = rows_runs[y]
        for idx_r, (s, e, c, _) in enumerate(cur):
            if c == 0:
                for x in range(s, e):
                    col_b_dn[x] = b_grid[off + x]
                    col_y_end[x] = y
            else:
                wh = e - s
                b_left = find(cur[idx_r - 1][3]) + 1 if idx_r > 0 else ext_b
                b_right = find(cur[idx_r + 1][3]) + 1 if idx_r + 1 < len(cur) else ext_b
                lr_diff = (b_left != b_right)
                b_ups, y_starts = up_info[(y, s)]
                for k, x in enumerate(range(s, e)):
                    wv = col_y_end[x] - y_starts[k]
                    thin_samples.append(wh if wh < wv else wv)
                    ud_diff = (b_ups[k] != col_b_dn[x])
                    sep = lr_diff if wh < wv else (ud_diff if wv < wh else (lr_diff or ud_diff))
                    if not sep:
                        dang_mask[off + x] = 255

    thin_samples.sort()
    stroke_p90 = thin_samples[int(len(thin_samples) * 0.9)] if thin_samples else 4
    dang_limit_px = max(14, int(round(stroke_p90 * 2.5)), int(round(0.8 * dpi / 25.4)))
    visited_dang = bytearray(w * h)
    max_dang_span = 0
    for idx_p in range(w * h):
        if dang_mask[idx_p] and not visited_dang[idx_p]:
            visited_dang[idx_p] = 1
            q_d = [idx_p]
            dx0 = dx1 = idx_p % w
            dy0 = dy1 = idx_p // w
            head = 0
            while head < len(q_d):
                p_cur = q_d[head]
                head += 1
                px, py = p_cur % w, p_cur // w
                if px < dx0:
                    dx0 = px
                if px > dx1:
                    dx1 = px
                if py < dy0:
                    dy0 = py
                if py > dy1:
                    dy1 = py
                for ny in (py - 1, py, py + 1):
                    if 0 <= ny < h:
                        noff = ny * w
                        for nx in (px - 1, px, px + 1):
                            if 0 <= nx < w:
                                np_idx = noff + nx
                                if dang_mask[np_idx] and not visited_dang[np_idx]:
                                    visited_dang[np_idx] = 1
                                    q_d.append(np_idx)
            max_dang_span = max(max_dang_span, dx1 - dx0 + 1, dy1 - dy0 + 1)

    if max_dang_span > dang_limit_px:
        make_black(magick_bin, w, h, m_body_png)
        span_mm = max_dang_span * 25.4 / max(1.0, float(dpi))
        return 0.0, f'板框存在未闭合悬空边（单侧悬空跨度 {span_mm:.2f} mm），嘉立创平台无法生成仿真图与外形'

    # 5. 从外背景根做二部图 BFS 计算黑域奇偶嵌套深度
    ext_root = find(ext_seed)
    black_depth = {ext_root: 0}
    visited_white = set()
    q = deque([ext_root])
    while q:
        b_cur = q.popleft()
        d_cur = black_depth[b_cur]
        for w_comp in b_to_w.get(b_cur, ()):
            if w_comp in visited_white:
                continue
            visited_white.add(w_comp)
            for b_nxt in w_to_b.get(w_comp, ()):
                if b_nxt not in black_depth:
                    black_depth[b_nxt] = d_cur + 1
                    q.append(b_nxt)

    # 实心判定：奇深度黑域（depth % 2 == 1）为板体，偶深度黑域（0=板外，2=内部闭合铣槽挖空）为空；
    # 白色轮廓线只要毗邻任一奇深度板体即归入板体边缘。
    odd_black_roots = {rb for rb, d in black_depth.items() if d % 2 == 1}
    if not odd_black_roots:
        make_black(magick_bin, w, h, m_body_png)
        return 0.0, '板框未围出任何有效内部板体区域，嘉立创平台无法生成仿真图与外形'
    solid_roots = set(odd_black_roots)
    for rw, b_set in w_to_b.items():
        if any(rb in odd_black_roots for rb in b_set):
            solid_roots.add(rw)

    out_buf = bytearray(w * h)
    solid_px = 0
    white_span = b'\xff' * w
    for y, cur in enumerate(rows_runs):
        base_off = y * w
        for s, e, _, rid in cur:
            if find(rid) in solid_roots:
                span = e - s
                out_buf[base_off + s:base_off + e] = white_span[:span]
                solid_px += span

    body_pgm = tmp_dir / 'body_evenodd.pgm'
    header = f'P5\n{w} {h}\n255\n'.encode('ascii')
    body_pgm.write_bytes(header + bytes(out_buf))
    subprocess.run([magick_bin, str(body_pgm), str(m_body_png)], check=True)
    return solid_px / float(w * h), None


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
    vis = classify_visual_layers(files, copper_layers=f['copper_layers'])
    if vis['drill_problems']:
        return 1, {'problems': vis['drill_problems'], 'warnings': f['warnings'], 'zip_hygiene': f['zip_hygiene']}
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

        # 1. 板框光栅化 + 奇偶嵌套深度填充（同时校验外框闭合性与保留内部闭合铣槽挖空）
        m_outline = tmp / 'm_outline.png'
        raster_gerber(gerbv_bin, [staged[n] for n in vis['outline']], m_outline, (x0_in, y0_in), (win_w_in, win_h_in), dpi)
        im_w, im_h = img_size(magick_bin, m_outline)

        m_body = tmp / 'm_body.png'
        body_ratio, closure_err = build_even_odd_body_mask(magick_bin, m_outline, m_body, tmp, dpi=dpi)
        if closure_err:
            return 1, {
                'problems': [closure_err],
                'warnings': f['warnings'],
                'zip_hygiene': f['zip_hygiene'],
            }

        # 2. 钻孔层按跨层（通孔 vs 顶盲孔 vs 底盲孔 vs 内埋孔）分别打穿对应外表面，避免内层埋孔误穿外层铜皮/基材
        def build_side_solid(holes_for_side, tag_side):
            m_drl = tmp / f'm_drill_{tag_side}.png'
            s_gbr = tmp / f'synth_drill_{tag_side}.gbr'
            if write_synth_drill_gerber(holes_for_side, s_gbr):
                raster_gerber(gerbv_bin, [s_gbr], m_drl, (x0_in, y0_in), (win_w_in, win_h_in), dpi)
                dst_solid = tmp / f'm_solid_{tag_side}.png'
                bool_op(magick_bin, m_body, m_drl, 'MinusSrc', dst_solid)
                return dst_solid
            return m_body

        m_solid_top = build_side_solid(vis['drill_holes_top'], 'top')
        m_solid_bot = build_side_solid(vis['drill_holes_bot'], 'bot')

        def layer_mask(key, tag_name, target_polarity='positive'):
            dst = tmp / f'm_{tag_name}.png'
            names = vis[key]
            if not names:
                make_black(magick_bin, im_w, im_h, dst)
                return dst
            pols = vis.get('polarities', {})
            need_inv = [
                (pols.get(n) == 'positive') if target_polarity == 'negative' else (pols.get(n) == 'negative')
                for n in names
            ]
            if not any(need_inv):
                raster_gerber(gerbv_bin, [staged[n] for n in names], dst, (x0_in, y0_in), (win_w_in, win_h_in), dpi)
                return dst
            acc = None
            for idx_f, (n, inv) in enumerate(zip(names, need_inv)):
                part = tmp / f'm_{tag_name}_p{idx_f}.png'
                raster_gerber(gerbv_bin, [staged[n]], part, (x0_in, y0_in), (win_w_in, win_h_in), dpi)
                if inv:
                    subprocess.run([magick_bin, str(part), '-negate', str(part)], check=True)
                if acc is None:
                    acc = part
                else:
                    bool_op(magick_bin, acc, part, 'Lighten', acc)
            shutil.copyfile(acc, dst)
            return dst

        top_png = tmp / 'top_view.png'
        bot_png = tmp / 'bot_view.png'
        render_side(
            magick_bin, im_w, im_h, theme, pad_hex,
            masks={
                'solid': m_solid_top,
                'outline': m_outline,
                'cu': layer_mask('top_cu', 'top_cu', 'positive'),
                'mask': layer_mask('top_mask', 'top_mask', 'negative'),
                'silk': layer_mask('top_silk', 'top_silk', 'positive'),
                'stiff': layer_mask('stiff_top', 'stiff_top', 'positive') if vis['stiff_top'] else None,
            },
            flip_x=False, out_png=top_png, tmp_dir=tmp, tag='top',
        )
        render_side(
            magick_bin, im_w, im_h, theme, pad_hex,
            masks={
                'solid': m_solid_bot,
                'outline': m_outline,
                'cu': layer_mask('bot_cu', 'bot_cu', 'positive'),
                'mask': layer_mask('bot_mask', 'bot_mask', 'negative'),
                'silk': layer_mask('bot_silk', 'bot_silk', 'positive'),
                'stiff': layer_mask('stiff_bot', 'stiff_bot', 'positive') if vis['stiff_bot'] else None,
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
