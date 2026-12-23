#!/usr/bin/env python3
"""从最终制造包（Gerber 光绘 + Excellon 钻孔）在整数纳米晶格上校验铜皮与镀铜孔连通性是否与网表严格同构。

为什么需要本工具：
  - `kicad-cli pcb drc --schematic-parity` 只检查 `.kicad_pcb` 源文件，查不到导出后或跨 EDA 的制板包缺陷
    （旧铺铜未重灌、离线删改钢网/拼板框误伤铜层、过孔误入 NPTH 非镀孔文件、改完原理图忘重导 `mfg/` 旧 zip）。
  - 固定网格（如 25 um）像素对比既不建模镀铜孔跨层导通，也会漏掉窄于网格步长的铜丝桥接（sliver short）或
    `%LPC*%` 负片细缝断路（hairline cut）。
  - 本脚本移植自 `BackplaneWorks/Backplane` `69730fe2aa`（MIT）的 `formal/gerber_iso/` 与
    `native/host/src/kicad/gerber/iso_verify.rs` 纳米晶格精确几何同构核（全部坐标为整数 nm，接触见证点与
    Farkas 半平面分离证书均用纯整数不等式判真假，零浮点裁决），并扩展支持 KiCad 10 孔径宏（`RoundRect` /
    `RotRect` / `FreePoly`）以及无 X2 属性光绘包的 `--d356`（IPC-D-356A 测试点网表）坐标锚定校核。

用法：
  # 1) KiCad Gerber X2 包自检（按包内 TO.P / TO.N 核实际铜皮+镀孔连通性，或配 --netlist 对原理图网表）：
  python3 gerber_netlist_check.py <gerber.zip 或目录> [--netlist sch.net] [--json-out iso.json]

  # 2) 无 X2 属性包（如嘉立创EDA / Protel 导出）或跨工具终包，配 IPC-D-356A 网表坐标校核：
  python3 gerber_netlist_check.py <gerber.zip 或目录> --d356 board.d356 [--netlist sch.net] [--json-out iso.json]

退出码（失败闭合）：
  0 = CERTIFIED（全部网络焊盘与铜皮+镀孔连通分量 1:1 双射同构，0 短路、0 断路、0 缺焊盘、0 未决接触）
  1 = FAILED 或 INCONCLUSIVE（检出异网短路、同网断路、缺焊盘、0 焊盘空包，或亚纳米边界接触未决）
  2 = 参数错误、文件不可读或不支持的输入格式
"""
import argparse
import ast
from collections import deque
import json
import math
import operator
import os
import re
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fab_facts as F

# 图元类型常量（保持元组紧凑，加速数千图元板级扫描）
CAP = 0   # (CAP, ax, ay, bx, by, d)
POLY = 1  # (POLY, hs_tuple, verts_tuple)  其中 hp = (a, b, c) 表示 a*x + b*y <= c
CLIP = 2  # (CLIP, ax, ay, bx, by, d, hs_tuple)

BOTH = 0
MUST_ONLY = 1
MAY_ONLY = 2

LIMIT_NM = 1 << 29  # 536.87 mm，对齐上游 Lean/Rust 核坐标界
SEAM_STEPS = 1
AUDIT_MAX = 1200


# ================================================================ 1. 整数纳米几何核（精确算术，零浮点裁决）

def gcd_int(a, b):
    g = math.gcd(abs(int(a)), abs(int(b)))
    return g if g > 0 else 1


def hp_test(h, px, py):
    return h[0] * px + h[1] * py <= h[2]


def hp_neg(h):
    return (-h[0], -h[1], -h[2] - 1)


def hp_seam(h, k=SEAM_STEPS):
    return (h[0], h[1], h[2] + k * (abs(h[0]) + abs(h[1])))


def edge_hp(a, b, c):
    g = gcd_int(a, b)
    return (a // g, b // g, c // g)


def box_hps(bb):
    return (
        (1, 0, bb[2]),
        (-1, 0, -bb[0]),
        (0, 1, bb[3]),
        (0, -1, -bb[1]),
    )


def cap_box(ax, ay, bx, by, d):
    r = (d + 1) // 2
    return (min(ax, bx) - r, min(ay, by) - r, max(ax, bx) + r, max(ay, by) + r)


def boxes_meet(a, b):
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def cap_cov(ax, ay, bx, by, d, px, py):
    """点 (px, py) 是否落在圆端线段 [a, b]（直径 d）内：4 * dist^2 <= d^2 纯整数交叉相乘（Lean: capCov）。"""
    ux, uy = bx - ax, by - ay
    vx, vy = px - ax, py - ay
    t = ux * vx + uy * vy
    l2 = ux * ux + uy * uy
    dd = d * d
    if t <= 0:
        return 4 * (vx * vx + vy * vy) <= dd
    if l2 <= t:
        wx, wy = px - bx, py - by
        return 4 * (wx * wx + wy * wy) <= dd
    cr = ux * vy - uy * vx
    return 4 * (cr * cr) <= dd * l2


def poly_cov(hs, px, py):
    for a, b, c in hs:
        if a * px + b * py > c:
            return False
    return True


def prim_covers(prim, px, py):
    kind = prim[0]
    if kind == CAP:
        return cap_cov(prim[1], prim[2], prim[3], prim[4], prim[5], px, py)
    if kind == POLY:
        return poly_cov(prim[1], px, py)
    return cap_cov(prim[1], prim[2], prim[3], prim[4], prim[5], px, py) and poly_cov(prim[6], px, py)


def cap_in_half(ax, ay, bx, by, d, h):
    """圆端笔画完全落在半平面 h 内：g = c - max(n.a, n.b) >= 0 且 d^2 |n|^2 <= 4 g^2（Lean: capInHalf）。"""
    ha, hb, hc = h
    na = ha * ax + hb * ay
    nb = ha * bx + hb * by
    g = hc - (na if na >= nb else nb)
    if g < 0:
        return False
    return (d * d) * (ha * ha + hb * hb) <= 4 * g * g


def prim_encl(prim, h):
    kind = prim[0]
    if kind == CAP:
        return cap_in_half(prim[1], prim[2], prim[3], prim[4], prim[5], h)
    if kind == POLY:
        return h in prim[1]
    return cap_in_half(prim[1], prim[2], prim[3], prim[4], prim[5], h) or (h in prim[6])


def check_wit(pa, pb, px, py):
    """接触见证点校核：晶格点同时属于两个图元（Lean: checkWit）。"""
    return abs(px) <= LIMIT_NM and abs(py) <= LIMIT_NM and prim_covers(pa, px, py) and prim_covers(pb, px, py)


def farkas(lhs):
    """Farkas 引理校核：非负乘子组合使法向归零且右端严格为负（Lean: farkas）。"""
    sa = sb = sc = 0
    for mult, h in lhs:
        if mult < 0:
            return False
        sa += mult * h[0]
        sb += mult * h[1]
        sc += mult * h[2]
    return sa == 0 and sb == 0 and sc < 0


def check_sep(pa, pb, ha_list, hb_list):
    """分离证书校核：各自半平面包住各自图元，且联合满足 Farkas 矛盾（Lean: checkSep）。"""
    for _, h in ha_list:
        if not prim_encl(pa, h):
            return False
    for _, h in hb_list:
        if not prim_encl(pb, h):
            return False
    return farkas(list(ha_list) + list(hb_list))


def check_empty(prim, lhs):
    for _, h in lhs:
        if not prim_encl(prim, h):
            return False
    return farkas(lhs)


def cut_poly(q_hs, c_hs, k=SEAM_STEPS):
    """从半平面交 q_hs 中精确挖去凸多边形 c_hs（Lean: cutPoly, cut_exact）。"""
    out = []
    done = []
    for h in c_hs:
        piece = (hp_neg(h),) + tuple(done) + tuple(q_hs)
        out.append(piece)
        done.insert(0, hp_seam(h, k))
    return out


# ================================================================ 2. 启发式搜索（结果必须经第 1 节整数核验真）

def isqrt_ceil(n):
    if n <= 0:
        return 0
    r = math.isqrt(n)
    return r if r * r == n else r + 1


def cap_support(ax, ay, bx, by, d, nx, ny):
    if nx == 0 and ny == 0:
        return None
    m = max(nx * ax + ny * ay, nx * bx + ny * by)
    s = isqrt_ceil((d * d) * (nx * nx + ny * ny))
    h = (nx, ny, m + (s + 1) // 2)
    return h if cap_in_half(ax, ay, bx, by, d, h) else None


def outer_of_cap(ax, ay, bx, by, d):
    dirs = [(1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)]
    if ax != bx or ay != by:
        ux, uy = bx - ax, by - ay
        for dx, dy in ((-uy, ux), (uy, -ux), (ux, uy), (-ux, -uy)):
            t = tame_dir(dx, dy)
            if t:
                dirs.append(t)
    hs = []
    for nx, ny in dirs:
        h = cap_support(ax, ay, bx, by, d, nx, ny)
        if h and h not in hs:
            hs.append(h)
    return tuple(hs) if len(hs) >= 8 else None


def outer_rect_of_cap(ax, ay, bx, by, d):
    """返回仅含 4 条正交整数半平面、且经 cap_in_half 核验严格包住圆端线段的外接旋转矩形（加速曲线铺铜边界收缩）。"""
    dirs = []
    if ax != bx or ay != by:
        ux, uy = bx - ax, by - ay
        for dx, dy in ((ux, uy), (-ux, -uy), (-uy, ux), (uy, -ux)):
            t = tame_dir(dx, dy)
            if t:
                dirs.append(t)
    if len(dirs) < 4:
        dirs = [(1, 0), (-1, 0), (0, 1), (0, -1)]
    hs = []
    for nx, ny in dirs:
        h = cap_support(ax, ay, bx, by, d, nx, ny)
        if h and h not in hs:
            hs.append(h)
    return tuple(hs) if len(hs) == 4 else outer_of_cap(ax, ay, bx, by, d)


def inner_of_cap(ax, ay, bx, by, d):
    if ax == bx and ay == by:
        s = math.isqrt((d * d) // 8)
        if s <= 0 or 8 * s * s > d * d:
            return None
        return (
            (1, 0, ax + s),
            (-1, 0, -(ax - s)),
            (0, 1, ay + s),
            (0, -1, -(ay - s)),
        )
    ux, uy = bx - ax, by - ay
    l2 = ux * ux + uy * uy
    g = math.isqrt((d * d) * l2) // 2
    if g <= 0 or 4 * g * g > d * d * l2:
        return None
    ua = ux * ax + uy * ay
    wa = -uy * ax + ux * ay
    return (
        (ux, uy, ua + l2),
        (-ux, -uy, -ua),
        (-uy, ux, wa + g),
        (uy, -ux, -wa + g),
    )


def inner_polys_of_cap(ax, ay, bx, by, d):
    """返回严格内接于圆/胶囊的一组整数半平面矩形（用于负片圆笔画与 NPTH 非镀孔在 MAY 图中的保守挖除）。"""
    if ax == bx and ay == by:
        out = []
        for nw, nh in ((3535, 3535), (1400, 4790), (4790, 1400)):
            w = (d * nw) // 10000
            h = (d * nh) // 10000
            if w > 0 and h > 0 and 4 * (w * w + h * h) <= d * d:
                out.append((
                    (1, 0, ax + w),
                    (-1, 0, -(ax - w)),
                    (0, 1, ay + h),
                    (0, -1, -(ay - h)),
                ))
        if not out:
            one = inner_of_cap(ax, ay, bx, by, d)
            if one:
                out.append(one)
        return out
    one = inner_of_cap(ax, ay, bx, by, d)
    return [one] if one else []


def tame_dir(nx, ny):
    if nx == 0 and ny == 0:
        return None
    g = gcd_int(nx, ny)
    nx //= g
    ny //= g
    lim = 1 << 22
    m = max(abs(nx), abs(ny))
    if m > lim:
        nx = int(round(nx / m * lim))
        ny = int(round(ny / m * lim))
        if nx == 0 and ny == 0:
            return None
    return (nx, ny)


def scaled_dir(vx, vy, scale=float(1 << 20)):
    m = max(abs(vx), abs(vy))
    if not (m > 0.0) or not math.isfinite(m):
        return None
    nx = int(round(vx / m * scale))
    ny = int(round(vy / m * scale))
    return (nx, ny) if (nx != 0 or ny != 0) else None


def compute_poly_verts(hs, ox=0, oy=0):
    """在局部原点 (ox, oy) 求半平面交的近似顶点（仅作启发式导向）。"""
    loc = [(float(a), float(b), float(c - a * ox - b * oy)) for a, b, c in hs]
    out = []
    n = len(loc)
    for i in range(n):
        ai, bi, ci = loc[i]
        ni = abs(ai) + abs(bi)
        for j in range(i + 1, n):
            aj, bj, cj = loc[j]
            det = ai * bj - aj * bi
            if abs(det) < 1e-9 * ni * (abs(aj) + abs(bj)):
                continue
            x = (ci * bj - cj * bi) / det
            y = (ai * cj - aj * ci) / det
            ok = True
            for ak, bk, ck in loc:
                if ak * x + bk * y > ck + 1e-5 * max(1.0, abs(ak) + abs(bk)):
                    ok = False
                    break
            if ok:
                out.append((ox + x, oy + y))
    if len(out) > 2:
        cx = sum(p[0] for p in out) / len(out)
        cy = sum(p[1] for p in out) / len(out)
        out.sort(key=lambda p: math.atan2(p[1] - cy, p[0] - cx))
    return tuple(out)


def make_poly(hs, verts=None, ox=0, oy=0):
    hs_t = tuple(dict.fromkeys(hs))
    if verts is None:
        verts_t = compute_poly_verts(hs_t, ox, oy)
    else:
        verts_t = tuple(verts)
    return (POLY, hs_t, verts_t)


def seg_seg_closest(p1, q1, p2, q2):
    d1x, d1y = q1[0] - p1[0], q1[1] - p1[1]
    d2x, d2y = q2[0] - p2[0], q2[1] - p2[1]
    rx, ry = p1[0] - p2[0], p1[1] - p2[1]
    a = d1x * d1x + d1y * d1y
    e = d2x * d2x + d2y * d2y
    f = d2x * rx + d2y * ry
    clamp = lambda v: 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)
    if a <= 0.0 and e <= 0.0:
        s = t = 0.0
    elif a <= 0.0:
        s, t = 0.0, clamp(f / e)
    else:
        c = d1x * rx + d1y * ry
        if e <= 0.0:
            t, s = 0.0, clamp(-c / a)
        else:
            b = d1x * d2x + d1y * d2y
            den = a * e - b * b
            s0 = clamp((b * f - c * e) / den) if den > 0.0 else 0.0
            t0 = (b * s0 + f) / e
            if t0 < 0.0:
                t, s = 0.0, clamp(-c / a)
            elif t0 > 1.0:
                t, s = 1.0, clamp((b - c) / a)
            else:
                s, t = s0, t0
    return (p1[0] + d1x * s, p1[1] + d1y * s), (p2[0] + d2x * t, p2[1] + d2y * t)


def add_round4(vx, vy, out):
    if not (math.isfinite(vx) and math.isfinite(vy)) or abs(vx) > 4e9 or abs(vy) > 4e9:
        return
    rx, ry = int(round(vx)), int(round(vy))
    out.append((rx, ry))
    fx, cx = math.floor(vx), math.ceil(vx)
    fy, cy = math.floor(vy), math.ceil(vy)
    out.extend(((fx, fy), (cx, fy), (fx, cy), (cx, cy)))


def toward_pt(p, c, step=1.0):
    dx, dy = c[0] - p[0], c[1] - p[1]
    ln = math.hypot(dx, dy)
    return c if ln <= step else (p[0] + dx / ln * step, p[1] + dy / ln * step)


def views_of(prim, ox, oy):
    if prim[0] == CLIP:
        _, ax, ay, bx, by, d, hs = prim
        outer = outer_of_cap(ax, ay, bx, by, d) or box_hps(cap_box(ax, ay, bx, by, d))
        all_hs = tuple(dict.fromkeys(hs + tuple(outer)))
        return [make_poly(all_hs, None, ox, oy), (CAP, ax, ay, bx, by, d)]
    return [prim]


def wit_cands(pa, pb, ox, oy):
    if pa[0] == CLIP or pb[0] == CLIP:
        c = []
        for va in views_of(pa, ox, oy):
            for vb in views_of(pb, ox, oy):
                c.extend(wit_cands(va, vb, ox, oy))
        return c
    c = []
    ka, kb = pa[0], pb[0]
    if ka == CAP and kb == CAP:
        _, a1x, a1y, b1x, b1y, d1 = pa
        _, a2x, a2y, b2x, b2y, d2 = pb
        p, q = seg_seg_closest((float(a1x), float(a1y)), (float(b1x), float(b1y)),
                               (float(a2x), float(a2y)), (float(b2x), float(b2y)))
        k = (d1 / (d1 + d2)) if (d1 + d2) > 0 else 0.5
        add_round4(p[0] + (q[0] - p[0]) * k, p[1] + (q[1] - p[1]) * k, c)
        add_round4(p[0], p[1], c)
        add_round4(q[0], q[1], c)
        c.extend(((a1x, a1y), (b1x, b1y), (a2x, a2y), (b2x, b2y)))
        return c
    if (ka == CAP and kb == POLY) or (ka == POLY and kb == CAP):
        cap_p, poly_p = (pa, pb) if ka == CAP else (pb, pa)
        _, ax, ay, bx, by, d = cap_p
        hs, verts = poly_p[1], poly_p[2]
        c.extend(((ax, ay), (bx, by)))
        dx, dy = float(bx - ax), float(by - ay)
        t0, t1, ok = 0.0, 1.0, True
        for ha, hb, hc in hs:
            va = float(ha * ax + hb * ay - hc)
            vb = float(ha * bx + hb * by - hc)
            if va <= 0.0 and vb <= 0.0:
                continue
            if va > 0.0 and vb > 0.0:
                ok = False
                break
            t = va / (va - vb)
            if va > 0.0:
                t0 = max(t0, t)
            else:
                t1 = min(t1, t)
        if ok and t0 <= t1:
            for t in ((t0 + t1) * 0.5, t0, t1):
                add_round4(ax + dx * t, ay + dy * t, c)
        if not verts:
            verts = compute_poly_verts(hs, ax, ay)
        if verts:
            cx = sum(v[0] for v in verts) / len(verts)
            cy = sum(v[1] for v in verts) / len(verts)
            r = d * 0.5 + 2.0
            fa, fb = (float(ax), float(ay)), (float(bx), float(by))
            for k in range(len(verts)):
                vp, vq = verts[k], verts[(k + 1) % len(verts)]
                s, e = seg_seg_closest(fa, fb, vp, vq)
                if math.hypot(s[0] - e[0], s[1] - e[1]) <= r:
                    add_round4(e[0], e[1], c)
                    t_c = toward_pt(e, (cx, cy), 1.0)
                    t_s = toward_pt(e, s, 1.0)
                    add_round4(t_c[0], t_c[1], c)
                    add_round4(t_s[0], t_s[1], c)
        return c
    if ka == POLY and kb == POLY:
        verts = compute_poly_verts(pa[1] + pb[1], ox, oy)
        if verts:
            cx = sum(v[0] for v in verts) / len(verts)
            cy = sum(v[1] for v in verts) / len(verts)
            add_round4(cx, cy, c)
            for vp in verts:
                add_round4(vp[0], vp[1], c)
                tp = toward_pt(vp, (cx, cy), 1.0)
                add_round4(tp[0], tp[1], c)
    return c


def prim_bound(prim, nx, ny):
    """求 n . p 在图元上的上界证书：(ls, det)，满足 sum(l_i * h_i) = det * n。"""
    kind = prim[0]
    if kind == CAP:
        h = cap_support(prim[1], prim[2], prim[3], prim[4], prim[5], nx, ny)
        return ([(1, h)], 1, float(h[2])) if h else None
    if kind == CLIP:
        b1 = prim_bound((CAP, prim[1], prim[2], prim[3], prim[4], prim[5]), nx, ny)
        b2 = prim_bound((POLY, prim[6], ()), nx, ny)
        if b1 and b2:
            return b2 if b2[2] < b1[2] else b1
        return b1 or b2
    hs = prim[1]
    best = None
    for h in hs:
        a, b, c = h
        if a * ny - b * nx == 0 and a * nx + b * ny > 0:
            mult = abs(nx) + abs(ny)
            det = abs(a) + abs(b)
            val = (mult * c) / det
            if best is None or val < best[2]:
                best = ([(mult, h)], det, val)
    m = len(hs)
    for i in range(m):
        ai, bi, ci = hs[i]
        for j in range(i + 1, m):
            aj, bj, cj = hs[j]
            det = ai * bj - aj * bi
            if det == 0:
                continue
            li = nx * bj - ny * aj
            lj = ai * ny - bi * nx
            if det < 0:
                det, li, lj = -det, -li, -lj
            if li < 0 or lj < 0:
                continue
            val = (li * ci + lj * cj) / det
            if best is None or val < best[2]:
                best = ([(li, hs[i]), (lj, hs[j])], det, val)
    return best


def sep_dirs(pa, pb, ox, oy):
    if pa[0] == CLIP or pb[0] == CLIP:
        ns = []
        for va in views_of(pa, ox, oy):
            for vb in views_of(pb, ox, oy):
                ns.extend(sep_dirs(va, vb, ox, oy))
        return ns
    ns = []
    ka, kb = pa[0], pb[0]
    if ka == CAP and kb == CAP:
        _, a1x, a1y, b1x, b1y, _ = pa
        _, a2x, a2y, b2x, b2y, _ = pb
        p, q = seg_seg_closest((float(a1x), float(a1y)), (float(b1x), float(b1y)),
                               (float(a2x), float(a2y)), (float(b2x), float(b2y)))
        sd = scaled_dir(q[0] - p[0], q[1] - p[1])
        if sd:
            ns.append(sd)
        for sx, sy, ex, ey in ((a1x, a1y, a2x, a2y), (a1x, a1y, b2x, b2y), (b1x, b1y, a2x, a2y), (b1x, b1y, b2x, b2y)):
            t = tame_dir(ex - sx, ey - sy)
            if t:
                ns.append(t)
        for px, py, qx, qy in ((a1x, a1y, b1x, b1y), (a2x, a2y, b2x, b2y)):
            t = tame_dir(-(qy - py), qx - px)
            if t:
                ns.extend((t, (-t[0], -t[1])))
        ns.extend(((1, 0), (-1, 0), (0, 1), (0, -1)))
        return ns
    if ka == POLY and kb == POLY:
        ns.extend((h[0], h[1]) for h in pa[1])
        ns.extend((-h[0], -h[1]) for h in pb[1])
        return ns
    cap_first = (ka == CAP)
    cap_p, poly_p = (pa, pb) if cap_first else (pb, pa)
    sg = 1 if cap_first else -1
    _, ax, ay, bx, by, _ = cap_p
    hs, verts = poly_p[1], poly_p[2]
    ns.extend((-sg * h[0], -sg * h[1]) for h in hs)
    if not verts:
        verts = compute_poly_verts(hs, ax, ay)
    fa, fb = (float(ax), float(ay)), (float(bx), float(by))
    for vx, vy in verts:
        s, _ = seg_seg_closest(fa, fb, (vx, vy), (vx, vy))
        sd = scaled_dir(sg * (vx - s[0]), sg * (vy - s[1]))
        if sd:
            ns.append(sd)
    t = tame_dir(-(by - ay), bx - ax)
    if t:
        ns.extend((t, (-t[0], -t[1])))
    return ns


def find_sep(pa, pb, ox, oy):
    seen = set()
    for nx, ny in sep_dirs(pa, pb, ox, oy):
        if (nx == 0 and ny == 0) or (nx, ny) in seen:
            continue
        seen.add((nx, ny))
        ba = prim_bound(pa, nx, ny)
        if not ba:
            continue
        bb = prim_bound(pb, -nx, -ny)
        if not bb or not (ba[2] + bb[2] < 0.0):
            continue
        ha = [(l * bb[1], h) for l, h in ba[0]]
        hb = [(l * ba[1], h) for l, h in bb[0]]
        if check_sep(pa, pb, ha, hb):
            return (ha, hb)
    return None


def find_empty(prim):
    if prim[0] == CAP:
        return None
    if prim[0] == POLY:
        es = list(prim[1])
    else:
        _, ax, ay, bx, by, d, hs = prim
        es = list(hs)
        for h in hs:
            t = tame_dir(-h[0], -h[1])
            if t:
                sh = cap_support(ax, ay, bx, by, d, t[0], t[1])
                if sh:
                    es.append(sh)
    m = len(es)
    for i in range(m):
        hi = es[i]
        for j in range(i + 1, m):
            hj = es[j]
            if hi[0] * hj[1] - hi[1] * hj[0] == 0 and (hi[0] * hj[0] + hi[1] * hj[1]) < 0:
                c = [((abs(hj[0]) + abs(hj[1])), hi), ((abs(hi[0]) + abs(hi[1])), hj)]
                if check_empty(prim, c):
                    return c
    for i in range(m):
        hi = es[i]
        for j in range(i + 1, m):
            hj = es[j]
            cr_ij = hi[0] * hj[1] - hi[1] * hj[0]
            if cr_ij == 0:
                continue
            for k in range(j + 1, m):
                hk = es[k]
                li = hj[0] * hk[1] - hj[1] * hk[0]
                lj = hk[0] * hi[1] - hk[1] * hi[0]
                lk = cr_ij
                if li < 0 and lj < 0 and lk < 0:
                    li, lj, lk = -li, -lj, -lk
                if li <= 0 or lj <= 0 or lk <= 0:
                    continue
                c = [(li, hi), (lj, hj), (lk, hk)]
                if check_empty(prim, c):
                    return c
    return None


def relate_prims(pa, pb, bba, bbb):
    """返回 ('touch', (px, py)) | ('apart', cert) | ('marginal', None)。"""
    for p_idx, q_idx in ((0, 1), (2, 3), (1, 0), (3, 2)):
        ha = box_hps(bba)[p_idx]
        hb = box_hps(bbb)[q_idx]
        if ha[2] + hb[2] < 0 and check_sep(pa, pb, [(1, ha)], [(1, hb)]):
            return ('apart', ([(1, ha)], [(1, hb)]))
    ox = (max(bba[0], bbb[0]) + min(bba[2], bbb[2])) // 2
    oy = (max(bba[1], bbb[1]) + min(bba[3], bbb[3])) // 2
    cands = wit_cands(pa, pb, ox, oy)
    for px, py in cands:
        if check_wit(pa, pb, px, py):
            return ('touch', (px, py))
    cert = find_sep(pa, pb, ox, oy)
    if cert is not None:
        return ('apart', cert)
    for qx, qy in cands[:9]:
        for dy in range(-3, 4):
            for dx in range(-3, 4):
                if check_wit(pa, pb, qx + dx, qy + dy):
                    return ('touch', (qx + dx, qy + dy))
    return ('marginal', None)


# ================================================================ 3. 多边形剖分、RS-274X/X2 与 Excellon 前端

def mm_to_nm(val_mm, off_counter):
    s = val_mm * 1_000_000.0
    r = int(round(s))
    if abs(s - r) > 1e-3:
        off_counter[0] += 1
    return r


def region_pieces(pts):
    """将任意闭合多边形（含凹多边形、切入孔）剖分为整数半平面凸多边形/扫描线梯形列表 [(prim, bb), ...]。"""
    v = []
    for p in pts:
        if not v or v[-1] != p:
            v.append(p)
    while len(v) > 1 and v[0] == v[-1]:
        v.pop()
    if len(v) < 3:
        return []
    n = len(v)
    area2 = 0
    for i in range(n):
        p, q = v[i], v[(i + 1) % n]
        area2 += p[0] * q[1] - q[0] * p[1]
    if area2 == 0 and n <= 3:
        return []
    bb = (min(p[0] for p in v), min(p[1] for p in v), max(p[0] for p in v), max(p[1] for p in v))
    if n <= 12 and area2 != 0:
        s = 1 if area2 > 0 else -1
        hs = []
        for i in range(n):
            p, q = v[i], v[(i + 1) % n]
            dx, dy = s * (q[0] - p[0]), s * (q[1] - p[1])
            if dx == 0 and dy == 0:
                continue
            hs.append(edge_hp(dy, -dx, dy * p[0] - dx * p[1]))
        if hs and all(poly_cov(hs, p[0], p[1]) for p in v):
            all_hs = list(box_hps(bb))
            for h in hs:
                if h not in all_hs:
                    all_hs.append(h)
            verts = v if area2 > 0 else list(reversed(v))
            return [(make_poly(all_hs, [(float(p[0]), float(p[1])) for p in verts]), bb)]

    edges = []
    for i in range(n):
        p, q = v[i], v[(i + 1) % n]
        if p[1] == q[1]:
            continue
        if p[1] < q[1]:
            edges.append((p[0], p[1], q[0], q[1]))
        else:
            edges.append((q[0], q[1], p[0], p[1]))
    edges.sort(key=lambda e: e[1])
    ys = sorted({p[1] for p in v})

    def x_at(e, y2):
        dy = e[3] - e[1]
        return (2 * e[0] * dy + (e[2] - e[0]) * (y2 - 2 * e[1]), 2 * dy)

    from functools import cmp_to_key

    def make_cmp(lo2, mid2, hi2):
        def _cmp(ia, ib):
            ea, eb = edges[ia], edges[ib]
            for y2 in (mid2, lo2, hi2):
                na, da = x_at(ea, y2)
                nb, db = x_at(eb, y2)
                diff = na * db - nb * da
                if diff != 0:
                    return -1 if diff < 0 else 1
            return -1 if ia < ib else (1 if ia > ib else 0)
        return cmp_to_key(_cmp)

    out_hs = []
    out_bb = []
    open_runs = {}
    nxt = 0
    active = []
    for idx_y in range(len(ys) - 1):
        ya, yb = ys[idx_y], ys[idx_y + 1]
        active = [k for k in active if edges[k][3] > ya]
        while nxt < len(edges) and edges[nxt][1] <= ya:
            if edges[nxt][3] > ya:
                active.append(nxt)
            nxt += 1
        lo2, mid2, hi2 = 2 * ya, ya + yb, 2 * yb
        active.sort(key=make_cmp(lo2, mid2, hi2))
        if len(active) % 2 != 0:
            return None
        now = {}
        for k in range(0, len(active), 2):
            il, ir = active[k], active[k + 1]
            el, er = edges[il], edges[ir]
            nl0, dl0 = x_at(el, lo2)
            nr0, dr0 = x_at(er, lo2)
            nl1, dl1 = x_at(el, hi2)
            nr1, dr1 = x_at(er, hi2)
            if nl0 * dr0 == nr0 * dl0 and nl1 * dr1 == nr1 * dl1:
                continue
            if (il, ir) in open_runs:
                run_idx = open_runs[(il, ir)]
                old_bb = out_bb[run_idx]
                xmin = min(old_bb[0], nl1 // dl1)
                xmax = max(old_bb[2], -((-nr1) // dr1))
                new_bb = (xmin, old_bb[1], xmax, yb)
                out_bb[run_idx] = new_bb
                out_hs[run_idx][:4] = list(box_hps(new_bb))
                now[(il, ir)] = run_idx
                continue
            xmin = min(nl0 // dl0, nl1 // dl1)
            xmax = max(-((-nr0) // dr0), -((-nr1) // dr1))
            tbb = (xmin, ya, xmax, yb)
            hs = list(box_hps(tbb))
            dxl, dyl = el[2] - el[0], el[3] - el[1]
            hl = edge_hp(-dyl, dxl, dxl * el[1] - dyl * el[0])
            dxr, dyr = er[2] - er[0], er[3] - er[1]
            hr = edge_hp(dyr, -dxr, dyr * er[0] - dxr * er[1])
            for h in (hl, hr):
                if h[1] != 0 and h not in hs:
                    hs.append(h)
            now[(il, ir)] = len(out_hs)
            out_hs.append(hs)
            out_bb.append(tbb)
        open_runs = now

    res = []
    for hs, tbb in zip(out_hs, out_bb):
        cx, cy = (tbb[0] + tbb[2]) // 2, (tbb[1] + tbb[3]) // 2
        res.append((make_poly(hs, None, cx, cy), tbb))
    return res


_SAFE_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}


def eval_macro_expr(expr_str, params):
    """安全求值 Gerber 孔径宏算术表达式（$1+$1、$1x2 等）。"""
    s = expr_str.strip()
    if not s:
        return 0.0
    s = re.sub(r'\$(\d+)', lambda m: f'({float(params.get(int(m.group(1)), 0.0))!r})', s)
    s = re.sub(r'(?<=[\d.)])[xX](?=[\d.(+-])', '*', s)

    def _ev(node):
        if isinstance(node, ast.Expression):
            return _ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_OPS:
            return _SAFE_OPS[type(node.op)](_ev(node.operand))
        if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_OPS:
            return _SAFE_OPS[type(node.op)](_ev(node.left), _ev(node.right))
        raise ValueError(f'不支持的宏表达式: {expr_str}')

    return float(_ev(ast.parse(s, mode='eval')))


def rot_pt_deg(x, y, deg):
    if not deg:
        return x, y
    rad = math.radians(deg)
    cs, sn = math.cos(rad), math.sin(rad)
    return x * cs - y * sn, x * sn + y * cs


def rect_pts_mm(cx, cy, w, h, rot_deg=0.0, rot_about_origin=False):
    hw, hh = w * 0.5, h * 0.5
    if rot_about_origin:
        pts = [(cx - hw, cy - hh), (cx + hw, cy - hh), (cx + hw, cy + hh), (cx - hw, cy + hh)]
        return [rot_pt_deg(px, py, rot_deg) for px, py in pts]
    corners = [(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]
    return [(cx + rot_pt_deg(dx, dy, rot_deg)[0], cy + rot_pt_deg(dx, dy, rot_deg)[1]) for dx, dy in corners]


def instantiate_macro(blocks, args, unit_mm):
    """展开 Gerber AM 孔径宏，返回相对焊盘中心 (0, 0) 的 [(exp_dark, kind, data_mm), ...]。"""
    params = {i + 1: float(v) for i, v in enumerate(args)}
    shapes = []
    for raw_blk in blocks:
        blk = ' '.join(raw_blk.split()).strip()
        if not blk or blk.startswith('0 ') or blk == '0':
            continue
        m_assign = re.match(r'^\$(\d+)\s*=\s*(.+)$', blk)
        if m_assign:
            params[int(m_assign.group(1))] = eval_macro_expr(m_assign.group(2), params)
            continue
        parts = [p.strip() for p in blk.split(',') if p.strip() != '']
        if not parts:
            continue
        code = int(round(eval_macro_expr(parts[0], params)))
        vals = [eval_macro_expr(p, params) for p in parts[1:]]
        if code == 1 and len(vals) >= 4:
            exp = vals[0] >= 0.5
            dia = vals[1] * unit_mm
            cx, cy = vals[2] * unit_mm, vals[3] * unit_mm
            if len(vals) >= 5 and vals[4]:
                cx, cy = rot_pt_deg(cx, cy, vals[4])
            shapes.append((exp, 'disc', (cx, cy, dia)))
        elif code in (2, 20) and len(vals) >= 7:
            exp = vals[0] >= 0.5
            w = vals[1] * unit_mm
            x1, y1 = vals[2] * unit_mm, vals[3] * unit_mm
            x2, y2 = vals[4] * unit_mm, vals[5] * unit_mm
            rot = vals[6]
            dx, dy = x2 - x1, y2 - y1
            ln = math.hypot(dx, dy)
            if ln < 1e-12:
                continue
            nx, ny = -dy / ln * (w * 0.5), dx / ln * (w * 0.5)
            pts = [(x1 - nx, y1 - ny), (x2 - nx, y2 - ny), (x2 + nx, y2 + ny), (x1 + nx, y1 + ny)]
            pts = [rot_pt_deg(px, py, rot) for px, py in pts]
            shapes.append((exp, 'poly', pts))
        elif code == 21 and len(vals) >= 6:
            exp = vals[0] >= 0.5
            w, h = vals[1] * unit_mm, vals[2] * unit_mm
            cx, cy = vals[3] * unit_mm, vals[4] * unit_mm
            rot = vals[5] if len(vals) >= 6 else 0.0
            shapes.append((exp, 'poly', rect_pts_mm(cx, cy, w, h, rot, rot_about_origin=True)))
        elif code == 4 and len(vals) >= 8:
            exp = vals[0] >= 0.5
            n_seg = int(round(vals[1]))
            coord_end = 2 + 2 * (n_seg + 1)
            coords = vals[2:coord_end]
            rot = vals[coord_end] if len(vals) > coord_end else 0.0
            pts = []
            for k in range(0, len(coords) - 1, 2):
                px, py = coords[k] * unit_mm, coords[k + 1] * unit_mm
                pts.append(rot_pt_deg(px, py, rot))
            shapes.append((exp, 'poly', pts))
        elif code == 5 and len(vals) >= 6:
            exp = vals[0] >= 0.5
            nv = max(3, int(round(vals[1])))
            cx, cy = vals[2] * unit_mm, vals[3] * unit_mm
            dia = vals[4] * unit_mm
            rot = vals[5]
            r = dia * 0.5
            pts = []
            for k in range(nv):
                ang = math.radians(360.0 * k / nv)
                pts.append(rot_pt_deg(cx + r * math.cos(ang), cy + r * math.sin(ang), rot))
            shapes.append((exp, 'poly', pts))
        elif code == 7 and len(vals) >= 6:
            cx, cy = vals[0] * unit_mm, vals[1] * unit_mm
            od, idia, gap, rot = vals[2] * unit_mm, vals[3] * unit_mm, vals[4] * unit_mm, vals[5]
            shapes.append((True, 'disc', (cx, cy, od)))
            if idia > 0:
                shapes.append((False, 'disc', (cx, cy, idia)))
            if gap > 0:
                shapes.append((False, 'poly', rect_pts_mm(cx, cy, od + gap, gap, rot, rot_about_origin=False)))
                shapes.append((False, 'poly', rect_pts_mm(cx, cy, gap, od + gap, rot, rot_about_origin=False)))
        else:
            shapes.append((True, 'unsupported', code))
    return shapes


def arc_points_and_eps_mm(sx, sy, ex, ey, cx, cy, cw, full):
    """自适应加密圆弧折线并返回真实圆弧相对折线弦的严格双向 Hausdorff 误差上界 eps_nm（整数 nm）。"""
    r0 = math.hypot(sx - cx, sy - cy)
    r1 = math.hypot(ex - cx, ey - cy)
    r = 0.5 * (r0 + r1)
    radial_mismatch_nm = int(math.ceil(abs(r0 - r1) * 1_000_000.0))
    if r < 1e-9:
        return [(ex, ey)], radial_mismatch_nm + 5
    a0 = math.atan2(sy - cy, sx - cx)
    a1 = math.atan2(ey - cy, ex - cx)
    if math.hypot(sx - ex, sy - ey) < 1e-9:
        sweep = 2.0 * math.pi if full else 0.0
    elif cw:
        sweep = (a0 - a1) % (2.0 * math.pi)
    else:
        sweep = (a1 - a0) % (2.0 * math.pi)
    if sweep <= 1e-9:
        return [(ex, ey)], radial_mismatch_nm + 5
    # 目标弓高 <= 1 um（0.001 mm），单步转角不超过 30 度，上限 720 段，剩余弓高用精确余弦上界兜底
    target_dtheta = min(math.pi / 6.0, math.sqrt(8.0 * 0.001 / max(r, 1e-6)))
    steps = max(8, min(720, int(math.ceil(sweep / max(target_dtheta, 1e-4)))))
    dtheta = sweep / steps
    cos_half = max(0.5, math.cos(0.5 * dtheta))
    sag_outer_nm = int(math.ceil(r * 1_000_000.0 * (1.0 / cos_half - 1.0)))
    eps_nm = sag_outer_nm + radial_mismatch_nm + 5
    pts = []
    for k in range(1, steps):
        ang = (a0 - sweep * k / steps) if cw else (a0 + sweep * k / steps)
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    pts.append((ex, ey))
    return pts, eps_nm


def cut_by_clear_prim(cur_list, cp, mode, mk_prim, cut_list_fn, cx, cy):
    """按 mode ('must' 外扩过切 / 'may' 内缩欠切) 从半平面交列表 cur_list 中挖去负片图元 cp（支持 POLY / CAP / CLIP）。"""
    if not cur_list:
        return cur_list
    if cp[0] == POLY:
        return cut_list_fn(cur_list, cp, cp[1])
    ax, ay, bx, by, d = cp[1], cp[2], cp[3], cp[4], cp[5]
    extra_hs = cp[6] if cp[0] == CLIP else ()
    if all(find_sep(mk_prim(r), cp, cx, cy) is not None for r in cur_list):
        return cur_list
    if mode == 'must':
        ohs = outer_of_cap(ax, ay, bx, by, d)
        if not ohs:
            return []
        comb_hs = tuple(dict.fromkeys(ohs + extra_hs))
        c_poly = make_poly(comb_hs, None, cx, cy)
        if find_empty(c_poly) is not None:
            return cur_list
        return cut_list_fn(cur_list, c_poly, comb_hs)
    for in_hs in inner_polys_of_cap(ax, ay, bx, by, d):
        comb_hs = tuple(dict.fromkeys(in_hs + extra_hs))
        c_poly = make_poly(comb_hs, None, cx, cy)
        if find_empty(c_poly) is not None:
            continue
        cur_list = cut_list_fn(cur_list, c_poly, comb_hs)
        if not cur_list:
            break
    return cur_list


def subtract_local_clears(dark_pcs, clear_prims):
    """仅在单个孔径闪光内部从正片分片 dark_pcs 中挖去局部负片 clear_prims（严禁污染层上此前已绘制的铜皮）。

    输入 dark_pcs: [(prim, bb) 或 (prim, bb, pkind), ...]
         clear_prims: [c_prim, ...]（POLY / CAP / CLIP）
    返回: [(prim, bb, pkind), ...]（其中 pkind 取 BOTH / MUST_ONLY / MAY_ONLY，满足 MUST ⊆ TrueAperture ⊆ MAY）
    """
    norm = [(it[0], it[1], BOTH if len(it) == 2 else it[2]) for it in dark_pcs]
    if not clear_prims or not norm:
        return norm
    has_non_poly_clear = any(cp[0] != POLY for cp in clear_prims)
    out = []
    for prim, bb, pkind in norm:
        cx, cy = (bb[0] + bb[2]) // 2, (bb[1] + bb[3]) // 2
        if prim[0] == CAP:
            base_cap = (prim[1], prim[2], prim[3], prim[4], prim[5])
            q_init = ()
        elif prim[0] == CLIP:
            base_cap = (prim[1], prim[2], prim[3], prim[4], prim[5])
            q_init = prim[6]
        else:
            base_cap = None
            q_init = prim[1]

        def mk_prim(hs_seq):
            hs_t = tuple(dict.fromkeys(hs_seq))
            if base_cap is not None:
                if not hs_t:
                    return (CAP, base_cap[0], base_cap[1], base_cap[2], base_cap[3], base_cap[4])
                return (CLIP, base_cap[0], base_cap[1], base_cap[2], base_cap[3], base_cap[4], hs_t)
            return make_poly(hs_t, None, cx, cy)

        def cut_list(lst, c_prim, by_hs):
            nxt = []
            for r_hs in lst:
                rp = mk_prim(r_hs)
                if find_sep(rp, c_prim, cx, cy) is not None:
                    nxt.append(r_hs)
                    continue
                for piece_hs in cut_poly(r_hs, by_hs, SEAM_STEPS):
                    pp = mk_prim(piece_hs)
                    if find_empty(pp) is None:
                        nxt.append(piece_hs)
            return nxt

        if pkind == BOTH and not has_non_poly_clear:
            cur_l = [q_init]
            for cp in clear_prims:
                cur_l = cut_list(cur_l, cp, cp[1])
                if not cur_l:
                    break
            for r in cur_l:
                out.append((mk_prim(r), bb, BOTH))
            continue

        if pkind != MAY_ONLY:
            m_list = [q_init]
            for cp in clear_prims:
                m_list = cut_by_clear_prim(m_list, cp, 'must', mk_prim, cut_list, cx, cy)
                if not m_list:
                    break
            for r in m_list:
                out.append((mk_prim(r), bb, MUST_ONLY))

        if pkind != MUST_ONLY:
            y_list = [q_init]
            for cp in clear_prims:
                y_list = cut_by_clear_prim(y_list, cp, 'may', mk_prim, cut_list, cx, cy)
                if not y_list:
                    break
            for r in y_list:
                out.append((mk_prim(r), bb, MAY_ONLY))
    return out


def shrink_region_by_arc_guards(pcs, arc_guards):
    """从弦多边形分片 pcs 中挖去圆弧边界不确定带（outer_of_cap），得到严格落在真曲线区域内部的收缩片。"""
    if not arc_guards or not pcs:
        return pcs
    BUCKET = 500_000
    by_y = {}
    guard_polys = []
    for ax, ay, bx, by, gd in arc_guards:
        ohs = outer_rect_of_cap(ax, ay, bx, by, gd)
        gbb = cap_box(ax, ay, bx, by, gd)
        if not ohs:
            return []
        g_idx = len(guard_polys)
        cx, cy = (gbb[0] + gbb[2]) // 2, (gbb[1] + gbb[3]) // 2
        guard_polys.append((make_poly(ohs, None, cx, cy), ohs, gbb))
        for gy in range(gbb[1] // BUCKET, gbb[3] // BUCKET + 1):
            by_y.setdefault(gy, []).append(g_idx)

    out = []
    for prim, tbb in pcs:
        cand_ids = set()
        for gy in range(tbb[1] // BUCKET, tbb[3] // BUCKET + 1):
            for gid in by_y.get(gy, ()):
                if boxes_meet(tbb, guard_polys[gid][2]):
                    cand_ids.add(gid)
        if not cand_ids:
            out.append((prim, tbb))
            continue
        cx, cy = (tbb[0] + tbb[2]) // 2, (tbb[1] + tbb[3]) // 2
        cur_hs_list = [prim[1]]
        for gid in sorted(cand_ids):
            g_prim, g_hs, _ = guard_polys[gid]
            nxt = []
            for r_hs in cur_hs_list:
                rp = make_poly(r_hs, None, cx, cy)
                if find_sep(rp, g_prim, cx, cy) is not None:
                    nxt.append(r_hs)
                    continue
                for piece_hs in cut_poly(r_hs, g_hs, SEAM_STEPS):
                    pp = make_poly(piece_hs, None, cx, cy)
                    if find_empty(pp) is None:
                        nxt.append(piece_hs)
            cur_hs_list = nxt
            if not cur_hs_list:
                break
        for r_hs in cur_hs_list:
            out.append((make_poly(r_hs, None, cx, cy), tbb))
    return out


def parse_copper_gerber(name, text, index, off_grid, notes, incomplete):
    """将单层铜皮 RS-274X/X2 解析为 LayerIn：objs = [dict(dark, pieces=[(prim, bb, pkind)], net, part, pin)]。"""
    unit = 1.0
    int_dec = (4, 6)
    omit = 'L'
    dark = True
    negative = False
    ap_mirror = 'N'
    ap_rot = 0.0
    ap_scale = 1.0
    macros = {}
    apertures = {}
    cur_ap = None
    cur_net = ''
    attr_c = ''
    attr_p_part = ''
    attr_p_pin = ''
    objs = []
    stroke_segs = []
    outline_nonstroke = False

    def num_mm(s):
        neg = s.startswith('-')
        s = s.lstrip('+-')
        if '.' in s:
            v = float(s)
        else:
            i_d, d_d = int_dec
            if omit == 'T':
                s = s.ljust(i_d + d_d, '0')
            v = int(s) / (10 ** d_d) if s else 0.0
        return (-v if neg else v) * unit

    def pt_nm(x_mm, y_mm):
        return (mm_to_nm(x_mm, off_grid), mm_to_nm(y_mm, off_grid))

    def xform_local_mm(lx, ly):
        if 'X' in ap_mirror:
            lx = -lx
        if 'Y' in ap_mirror:
            ly = -ly
        if ap_rot:
            lx, ly = rot_pt_deg(lx, ly, ap_rot)
        if ap_scale != 1.0:
            lx *= ap_scale
            ly *= ap_scale
        return lx, ly

    def emit_obj(is_dark, pieces):
        nonlocal outline_nonstroke
        valid = []
        for item in pieces:
            if len(item) == 2:
                prim, bb = item
                pkind = BOTH
            else:
                prim, bb, pkind = item
            if any(abs(v) > LIMIT_NM - 4 for v in bb):
                incomplete.append(f'{name}: 图元坐标超出纳米核上限 536 mm')
                continue
            valid.append((prim, bb, pkind))
        if valid:
            if not is_dark:
                outline_nonstroke = True
            objs.append({
                'dark': is_dark,
                'pieces': valid,
                'net': cur_net,
                'part': attr_p_part if attr_p_pin else attr_c,
                'pin': attr_p_pin if attr_p_part else '',
            })

    def emit_aperture_flash(pcs_with_kind):
        """将单个孔径闪光已局部消解好的分片发往图层；若当前处于 %LPC*% 负片态则翻转 MUST_ONLY <-> MAY_ONLY。"""
        if dark:
            emit_obj(True, pcs_with_kind)
        else:
            sw = {BOTH: BOTH, MUST_ONLY: MAY_ONLY, MAY_ONLY: MUST_ONLY}
            emit_obj(False, [(p, b, sw[pk]) for p, b, pk in pcs_with_kind])

    def std_hole_dia_mm(at, mods):
        """提取标准孔径 C/R/O/P 的可选中心圆孔直径（mm）；若含超规参数（旧版方孔扩展）返回 -1 触发失败闭合。"""
        if at == 'C':
            return 0.0 if len(mods) == 1 else (mods[1] if len(mods) == 2 else -1.0)
        if at in ('R', 'O'):
            return 0.0 if len(mods) <= 2 else (mods[2] if len(mods) == 3 else -1.0)
        if at == 'P':
            return 0.0 if len(mods) <= 3 else (mods[3] if len(mods) == 4 else -1.0)
        return -1.0

    def apply_attr(stmt):
        nonlocal negative, cur_net, attr_c, attr_p_part, attr_p_pin
        if stmt.startswith('TF.FilePolarity,'):
            if 'negative' in stmt.lower():
                negative = True
        elif stmt == 'IPNEG':
            negative = True
        elif stmt == 'IPPOS':
            pass
        elif stmt.startswith('TO.N,'):
            cur_net = stmt[5:].strip()
        elif stmt.startswith('TO.C,'):
            attr_c = stmt[5:].split(',')[0].strip()
        elif stmt.startswith('TO.P,'):
            sp = stmt[5:].split(',')
            attr_p_part = sp[0].strip() if sp else ''
            attr_p_pin = sp[1].strip() if len(sp) > 1 else ''
        elif stmt == 'TD' or stmt.startswith(('TD.', 'TD,')) or re.fullmatch(r'TD[A-Za-z_.$][\w.$]*', stmt):
            target = stmt[2:].lstrip(',').strip()
            if not target:
                cur_net = attr_c = attr_p_part = attr_p_pin = ''
            elif target in ('.N', 'TO.N'):
                cur_net = ''
            elif target in ('.P', 'TO.P'):
                attr_p_part = attr_p_pin = ''
            elif target in ('.C', 'TO.C'):
                attr_c = ''

    # 将 G04 #@! X2 属性注释转为标准扩展块处理，移除普通 G04 注释防内部 % 干扰切块
    def _clean_comment(m):
        body = m.group(1).strip()
        if body.startswith('#@!'):
            return f'%{body[3:].strip()}*%'
        return ''

    cleaned = re.sub(r'G0?4\s*([^*]*)\*', _clean_comment, text)

    x = y = 0.0
    interp = 1
    quadrant = 'multi'
    last_op = 2
    in_region = False
    region_contours = []
    region_arc_guards = []
    cur_contour = []

    def flush_region():
        nonlocal cur_contour, region_contours, region_arc_guards, outline_nonstroke
        if len(cur_contour) >= 3:
            region_contours.append(cur_contour)
        cur_contour = []
        guards = list(region_arc_guards)
        region_arc_guards = []
        if not region_contours:
            return
        outline_nonstroke = True
        if len(region_contours) == 1:
            pts_nm = [pt_nm(px, py) for px, py in region_contours[0]]
        else:
            # 多子轮廓用零宽切入缝拼接为偶奇环（同 Backplane region_pieces 偶奇梯形剖分）
            base = list(region_contours[0])
            if base[0] != base[-1]:
                base.append(base[0])
            for sub in region_contours[1:]:
                s = list(sub)
                if s[0] != s[-1]:
                    s.append(s[0])
                anchor = base[-1]
                base.extend(s)
                base.append(anchor)
            pts_nm = [pt_nm(px, py) for px, py in base]
        region_contours = []
        pcs = region_pieces(pts_nm)
        if pcs is None:
            incomplete.append(f'{name}: G36 区域非闭合或奇异，无法无损剖分')
        elif pcs:
            if not guards:
                emit_obj(dark, pcs)
            else:
                shrunk = shrink_region_by_arc_guards(pcs, guards)
                guard_caps = [((CAP, ax, ay, bx, by, gd), cap_box(ax, ay, bx, by, gd))
                              for ax, ay, bx, by, gd in guards]
                if dark:
                    tagged = [(p, b, MUST_ONLY) for p, b in shrunk]
                    tagged += [(p, b, MAY_ONLY) for p, b in pcs]
                    tagged += [(p, b, MAY_ONLY) for p, b in guard_caps]
                    emit_obj(True, tagged)
                else:
                    tagged = [(p, b, MUST_ONLY) for p, b in pcs]
                    tagged += [(p, b, MUST_ONLY) for p, b in guard_caps]
                    tagged += [(p, b, MAY_ONLY) for p, b in shrunk]
                    emit_obj(False, tagged)

    for m in re.finditer(r'%([^%]*)%|([^%*]*)\*', cleaned):
        ext, word = m.group(1), m.group(2)
        if ext is not None:
            ext_s = ext.strip()
            if ext_s.startswith('AM'):
                blks = [b.strip() for b in ext_s.split('*') if b.strip()]
                am_name = blks[0][2:].strip()
                macros[am_name] = blks[1:]
                continue
            for e in ext_s.split('*'):
                e = ' '.join(e.split()).strip()
                if not e:
                    continue
                if e.startswith('FS'):
                    f = re.fullmatch(r'FS([LTD]?)(A|I)?X(\d)(\d)Y(\d)(\d)', e)
                    if f and f.group(2) != 'I':
                        omit = f.group(1) or 'L'
                        int_dec = (int(f.group(3)), int(f.group(4)))
                    else:
                        incomplete.append(f'{name}: 未支持的坐标格式指令 %{e}%')
                elif e == 'MOIN':
                    unit = 25.4
                elif e == 'MOMM':
                    unit = 1.0
                elif e == 'LPD':
                    dark = True
                elif e == 'LPC':
                    dark = False
                elif re.fullmatch(r'LM(N|X|Y|XY)', e):
                    ap_mirror = e[2:]
                elif re.fullmatch(r'LR[+-]?[\d.]+', e):
                    ap_rot = float(e[2:])
                elif re.fullmatch(r'LS[+-]?[\d.]+', e):
                    sc = float(e[2:])
                    if sc <= 0.0:
                        incomplete.append(f'{name}: 非法孔径缩放因子 %{e}%')
                    else:
                        ap_scale = sc
                elif (e in ('IPNEG', 'IPPOS') or e.startswith(('TF.', 'TA.', 'TO.'))
                      or e == 'TD' or e.startswith(('TD.', 'TD,')) or re.fullmatch(r'TD[A-Za-z_.$][\w.$]*', e)):
                    apply_attr(e)
                elif e.startswith('LN'):
                    pass
                elif e.startswith('ADD'):
                    ad = re.match(r'^ADD0*(\d+)([A-Za-z_.$][\w.$]*)(?:,(.*))?$', e)
                    if not ad:
                        incomplete.append(f'{name}: 无法解析孔径定义 %{e}%')
                        continue
                    code_id = int(ad.group(1))
                    ap_type = ad.group(2)
                    try:
                        mods = [float(v) for v in re.split(r'[Xx]', ad.group(3))] if ad.group(3) else []
                    except ValueError:
                        incomplete.append(f'{name}: 无法解析孔径参数 %{e}%')
                        continue
                    if ap_type in ('C', 'R', 'O', 'P'):
                        apertures[code_id] = ('std', ap_type, [v * unit for v in mods])
                    elif ap_type in macros:
                        apertures[code_id] = ('macro', ap_type, instantiate_macro(macros[ap_type], mods, unit))
                    else:
                        apertures[code_id] = ('unknown', ap_type, mods)
                else:
                    # 严格正向白名单：任何未处理的几何变换/拼板扩展指令（如 SR/AB/SF/OF/MI/IR/AS）一律失败闭合
                    incomplete.append(f'{name}: 未支持的扩展指令 %{e}%')
            continue

        w = ' '.join((word or '').split()).strip()
        if not w or w.startswith(('M02', 'M00')):
            continue
        if w.startswith('M'):
            incomplete.append(f'{name}: 未支持 M 指令 {w}')
            continue
        bad_g = False
        while True:
            g = re.match(r'^G0*(\d+)', w)
            if not g:
                break
            gn = int(g.group(1))
            w = w[g.end():].strip()
            if gn in (1, 2, 3):
                interp = gn
            elif gn == 74:
                quadrant = 'single'
            elif gn == 75:
                quadrant = 'multi'
            elif gn == 36:
                in_region = True
                region_contours = []
                region_arc_guards = []
                cur_contour = []
            elif gn == 37:
                if in_region:
                    flush_region()
                in_region = False
            elif gn == 70:
                unit = 25.4
            elif gn == 71:
                unit = 1.0
            elif gn in (54, 55, 90):
                pass
            elif gn == 91:
                incomplete.append(f'{name}: 未支持增量坐标 G91')
                bad_g = True
            else:
                incomplete.append(f'{name}: 未支持 G 指令 G{gn}')
                bad_g = True

        if bad_g or not w:
            continue
        m_sel = re.fullmatch(r'D0*(\d+)', w)
        if m_sel and int(m_sel.group(1)) >= 10:
            cur_ap = int(m_sel.group(1))
            continue

        c = dict(re.findall(r'([XYIJ])([+-]?[\d.]+)', w))
        d_m = re.search(r'D0*([123])$', w)
        if d_m:
            last_op = int(d_m.group(1))
        elif not c:
            continue
        nx = num_mm(c['X']) if 'X' in c else x
        ny = num_mm(c['Y']) if 'Y' in c else y

        if in_region:
            if last_op == 2:
                if len(cur_contour) >= 3:
                    region_contours.append(cur_contour)
                cur_contour = [(nx, ny)]
            elif last_op == 1:
                if not cur_contour:
                    cur_contour = [(x, y)]
                if interp in (2, 3):
                    iv = num_mm(c['I']) if 'I' in c else 0.0
                    jv = num_mm(c['J']) if 'J' in c else 0.0
                    cx, cy = F.Gerber._center(x, y, nx, ny, iv, jv, interp == 2, quadrant)
                    arc_pts, eps_nm = arc_points_and_eps_mm(x, y, nx, ny, cx, cy, interp == 2, quadrant == 'multi')
                    prev_nm = pt_nm(cur_contour[-1][0], cur_contour[-1][1])
                    gd_nm = max(2, 2 * eps_nm)
                    for apx, apy in arc_pts:
                        cur_nm = pt_nm(apx, apy)
                        region_arc_guards.append((prev_nm[0], prev_nm[1], cur_nm[0], cur_nm[1], gd_nm))
                        prev_nm = cur_nm
                    cur_contour.extend(arc_pts)
                else:
                    cur_contour.append((nx, ny))
            x, y = nx, ny
            continue

        ap = apertures.get(cur_ap)
        if last_op == 1:
            if not ap:
                incomplete.append(f'{name}: D01 绘图时未选择已定义孔径 D{cur_ap}')
            elif ap[0] == 'std' and std_hole_dia_mm(ap[1], ap[2]) != 0.0:
                incomplete.append(f'{name}: 带中心孔孔径 D{cur_ap} 不支持 D01 拉线')
            elif interp in (2, 3):
                if not (ap[0] == 'std' and ap[1] == 'C'):
                    incomplete.append(f'{name}: 非圆形孔径 D{cur_ap} 用于 G02/G03 圆弧拉线')
                else:
                    iv = num_mm(c['I']) if 'I' in c else 0.0
                    jv = num_mm(c['J']) if 'J' in c else 0.0
                    cx, cy = F.Gerber._center(x, y, nx, ny, iv, jv, interp == 2, quadrant)
                    arc_pts, eps_nm = arc_points_and_eps_mm(x, y, nx, ny, cx, cy, interp == 2, quadrant == 'multi')
                    way = [(x, y)] + arc_pts
                    d_nm = max(1, mm_to_nm(ap[2][0] * ap_scale, off_grid))
                    d_hi = d_nm + 2 * eps_nm
                    d_lo = d_nm - 2 * eps_nm
                    pts_nm = [pt_nm(px, py) for px, py in way]
                    hi_kind = MAY_ONLY if dark else MUST_ONLY
                    lo_kind = MUST_ONLY if dark else MAY_ONLY
                    pcs = []
                    for k in range(len(pts_nm) - 1):
                        a, b = pts_nm[k], pts_nm[k + 1]
                        if dark and a != b:
                            stroke_segs.append((a, b, eps_nm))
                        pcs.append(((CAP, a[0], a[1], b[0], b[1], d_hi), cap_box(a[0], a[1], b[0], b[1], d_hi), hi_kind))
                        if d_lo > 0:
                            pcs.append(((CAP, a[0], a[1], b[0], b[1], d_lo), cap_box(a[0], a[1], b[0], b[1], d_lo), lo_kind))
                    for ep in (pts_nm[0], pts_nm[-1]):
                        pcs.append(((CAP, ep[0], ep[1], ep[0], ep[1], d_nm), cap_box(ep[0], ep[1], ep[0], ep[1], d_nm), lo_kind))
                    emit_obj(dark, pcs)
            else:
                way = [(x, y), (nx, ny)]
                pcs = []
                stroke_hole = std_hole_dia_mm(ap[1], ap[2]) if ap[0] == 'std' else 0.0
                if stroke_hole != 0.0:
                    incomplete.append(f'{name}: 带中心孔的标准孔径 D{cur_ap} 被用于 D01 拉线')
                elif ap[0] == 'std' and ap[1] == 'C':
                    d_nm = max(1, mm_to_nm(ap[2][0] * ap_scale, off_grid))
                    pts_nm = [pt_nm(px, py) for px, py in way]
                    for k in range(len(pts_nm) - 1):
                        a, b = pts_nm[k], pts_nm[k + 1]
                        if dark and a != b:
                            stroke_segs.append((a, b, 0))
                        pcs.append(((CAP, a[0], a[1], b[0], b[1], d_nm), cap_box(a[0], a[1], b[0], b[1], d_nm)))
                elif ap[0] == 'std' and ap[1] == 'O' and abs(ap[2][0] - (ap[2][1] if len(ap[2]) > 1 else ap[2][0])) < 1e-9:
                    # 等宽高椭圆等价于圆孔径；不等长椭圆用于 D01 拉线禁止用外包围盒代替圆角端点
                    d_nm = max(1, mm_to_nm(ap[2][0] * ap_scale, off_grid))
                    pts_nm = [pt_nm(px, py) for px, py in way]
                    for k in range(len(pts_nm) - 1):
                        a, b = pts_nm[k], pts_nm[k + 1]
                        if dark and a != b:
                            stroke_segs.append((a, b, 0))
                        pcs.append(((CAP, a[0], a[1], b[0], b[1], d_nm), cap_box(a[0], a[1], b[0], b[1], d_nm)))
                elif ap[0] == 'std' and ap[1] == 'R' and ap_mirror == 'N' and ap_rot == 0.0:
                    w_mm = ap[2][0] * ap_scale
                    h_mm = (ap[2][1] if len(ap[2]) > 1 else ap[2][0]) * ap_scale
                    for k in range(len(way) - 1):
                        sx_m, sy_m = way[k]
                        ex_m, ey_m = way[k + 1]
                        if sx_m == ex_m or sy_m == ey_m:
                            pa_nm, pb_nm = pt_nm(sx_m, sy_m), pt_nm(ex_m, ey_m)
                            if dark and pa_nm != pb_nm:
                                stroke_segs.append((pa_nm, pb_nm, 0))
                            xmin = mm_to_nm(min(sx_m, ex_m) - w_mm * 0.5, off_grid)
                            xmax = mm_to_nm(max(sx_m, ex_m) + w_mm * 0.5, off_grid)
                            ymin = mm_to_nm(min(sy_m, ey_m) - h_mm * 0.5, off_grid)
                            ymax = mm_to_nm(max(sy_m, ey_m) + h_mm * 0.5, off_grid)
                            tbb = (xmin, ymin, xmax, ymax)
                            pcs.append((make_poly(box_hps(tbb), [(xmin, ymin), (xmax, ymin), (xmax, ymax), (xmin, ymax)]), tbb))
                        else:
                            incomplete.append(f'{name}: 矩形孔径 D{cur_ap} 斜向 D01 拉线未做闵可夫斯基六边形展开')
                else:
                    incomplete.append(f'{name}: 非圆形或带旋转/不等长椭圆孔径 D{cur_ap} 被用于 D01 拉线')
                if pcs:
                    emit_obj(dark, pcs)
        elif last_op == 3:
            if not ap:
                incomplete.append(f'{name}: D03 闪光时未选择已定义孔径 D{cur_ap}')
            elif ap[0] == 'std':
                at, mods = ap[1], ap[2]
                hole_m = std_hole_dia_mm(at, mods)
                if hole_m < 0.0 or not mods:
                    incomplete.append(f'{name}: 标准孔径 D{cur_ap} 含未支持的中心孔参数')
                else:
                    base_pcs = []
                    if at == 'C':
                        c_nm = pt_nm(nx, ny)
                        d_nm = max(1, mm_to_nm(mods[0] * ap_scale, off_grid))
                        base_pcs = [((CAP, c_nm[0], c_nm[1], c_nm[0], c_nm[1], d_nm),
                                     cap_box(c_nm[0], c_nm[1], c_nm[0], c_nm[1], d_nm))]
                    elif at == 'R':
                        w_m = mods[0]
                        h_m = mods[1] if len(mods) > 1 else w_m
                        hw, hh = w_m * 0.5, h_m * 0.5
                        local_corners = [(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]
                        pts_nm = [pt_nm(nx + xform_local_mm(lx, ly)[0], ny + xform_local_mm(lx, ly)[1])
                                  for lx, ly in local_corners]
                        base_pcs = region_pieces(pts_nm) or []
                    elif at == 'O':
                        w_m = mods[0]
                        h_m = mods[1] if len(mods) > 1 else w_m
                        if w_m >= h_m:
                            dx_m = (w_m - h_m) * 0.5
                            la0, la1 = xform_local_mm(-dx_m, 0.0), xform_local_mm(dx_m, 0.0)
                            a, b = pt_nm(nx + la0[0], ny + la0[1]), pt_nm(nx + la1[0], ny + la1[1])
                            d_nm = max(1, mm_to_nm(h_m * ap_scale, off_grid))
                        else:
                            dy_m = (h_m - w_m) * 0.5
                            la0, la1 = xform_local_mm(0.0, -dy_m), xform_local_mm(0.0, dy_m)
                            a, b = pt_nm(nx + la0[0], ny + la0[1]), pt_nm(nx + la1[0], ny + la1[1])
                            d_nm = max(1, mm_to_nm(w_m * ap_scale, off_grid))
                        base_pcs = [((CAP, a[0], a[1], b[0], b[1], d_nm), cap_box(a[0], a[1], b[0], b[1], d_nm))]
                    elif at == 'P':
                        od = mods[0]
                        nv = max(3, int(round(mods[1] / unit))) if len(mods) > 1 else 6
                        rot = (mods[2] / unit) if len(mods) > 2 else 0.0
                        r = od * 0.5
                        pts_nm = []
                        for k in range(nv):
                            lx = r * math.cos(math.radians(rot + 360.0 * k / nv))
                            ly = r * math.sin(math.radians(rot + 360.0 * k / nv))
                            tx, ty = xform_local_mm(lx, ly)
                            pts_nm.append(pt_nm(nx + tx, ny + ty))
                        base_pcs = region_pieces(pts_nm) or []
                    if hole_m > 0.0 and base_pcs:
                        hc_nm = pt_nm(nx, ny)
                        hd_nm = max(1, mm_to_nm(hole_m * ap_scale, off_grid))
                        resolved = subtract_local_clears(base_pcs, [(CAP, hc_nm[0], hc_nm[1], hc_nm[0], hc_nm[1], hd_nm)])
                    else:
                        resolved = [(p, b, BOTH) for p, b in base_pcs]
                    if resolved:
                        emit_aperture_flash(resolved)
            elif ap[0] == 'macro':
                pcs_cur = []
                for exp, skind, sdata in ap[2]:
                    if skind == 'unsupported':
                        incomplete.append(f'{name}: 孔径宏 {ap[1]} 含未支持图元码 {sdata}')
                        continue
                    if skind == 'disc':
                        tx, ty = xform_local_mm(sdata[0], sdata[1])
                        c_nm = pt_nm(nx + tx, ny + ty)
                        d_nm = max(1, mm_to_nm(sdata[2] * ap_scale, off_grid))
                        prim_item = (CAP, c_nm[0], c_nm[1], c_nm[0], c_nm[1], d_nm)
                        bb_item = cap_box(c_nm[0], c_nm[1], c_nm[0], c_nm[1], d_nm)
                        if exp:
                            pcs_cur.append((prim_item, bb_item, BOTH))
                        elif pcs_cur:
                            pcs_cur = subtract_local_clears(pcs_cur, [prim_item])
                    elif skind == 'poly':
                        pts_nm = [pt_nm(nx + xform_local_mm(px, py)[0], ny + xform_local_mm(px, py)[1])
                                  for px, py in sdata]
                        sub_pcs = region_pieces(pts_nm) or []
                        if exp:
                            pcs_cur.extend((p, b, BOTH) for p, b in sub_pcs)
                        elif pcs_cur and sub_pcs:
                            pcs_cur = subtract_local_clears(pcs_cur, [p for p, _ in sub_pcs])
                if pcs_cur:
                    emit_aperture_flash(pcs_cur)
            else:
                incomplete.append(f'{name}: 未知孔径类型 {ap[1]}')
        x, y = nx, ny

    if in_region:
        incomplete.append(f'{name}: G36 区域在文件结束前未遇到 G37 闭合')

    return {
        'index': index, 'name': name, 'objs': objs, 'negative': negative,
        'stroke_segs': stroke_segs, 'outline_nonstroke': outline_nonstroke or negative,
    }


def parse_excellon_geometry(text, name):
    """几何级 Excellon 解析：逐段展开 M15..G01..M16 多折线铣槽路径，拒绝把多段槽压成首尾对角线。"""
    unit, int_dec, zeros = 1.0, None, None
    tools, cur, holes, probs, incomp, notes = {}, None, [], [], [], []
    low = name.rsplit('/', 1)[-1].lower()
    file_plated = None
    has_np = bool(re.search(r'(^|[^a-z])npth|non[-_ ]?plated|unplated', low))
    has_p = bool(re.search(r'(^|[^a-z])pth([^a-z]|$)|(^|[^n-])plated', low))
    if has_np != has_p:
        file_plated = has_p
    tool_plated, pending_attr = {}, None
    x = y = 0.0
    zero_x = zero_y = 0.0
    tool_down = False
    moved_while_down = False
    rout_linear = False
    rout_rapid = False
    incremental = False
    header = True

    int_places_hint = None
    dec_places_hint = None

    def num(s):
        neg = s.startswith('-')
        s = s.lstrip('+-')
        if '.' in s:
            v = float(s)
        else:
            i, d = int_dec or ((2, 4) if unit != 1.0 else (3, 3))
            if not s:
                v = 0.0
            elif zeros == 'LZ':
                s_p = s.ljust(i + d, '0')
                v = int(s_p) / (10 ** (len(s_p) - i))
            else:
                v = int(s) / (10 ** d)
        return (-v if neg else v) * unit

    for raw in text.splitlines():
        s = raw.strip()
        if not s:
            continue
        if s.startswith(';'):
            u_nosp = s.upper().replace(' ', '')
            m = re.search(r'TF\.FILEFUNCTION,(NONPLATED|PLATED)', u_nosp)
            if m:
                file_plated = m.group(1) == 'PLATED'
            if u_nosp.startswith(';TYPE=NON_PLATED') or u_nosp.startswith(';TYPE=NPTH'):
                file_plated = False
            elif u_nosp.startswith(';TYPE=PLATED') or u_nosp.startswith(';TYPE=PTH'):
                file_plated = True
            m = re.search(r'TA\.APERFUNCTION,(NONPLATED|PLATED)', u_nosp)
            if m:
                pending_attr = m.group(1) == 'PLATED'
            # 解析 Altium/Protel ";FILE_FORMAT=3:4"、KiCad ";FORMAT={3:4/ absolute / metric / suppress leading}" 与 Allegro 位数注释
            m_ff = re.match(r'^;\s*FILE_FORMAT\s*=\s*(\d+)\s*[:.]\s*(\d+)\s*$', s, re.I)
            if m_ff:
                int_dec = (int(m_ff.group(1)), int(m_ff.group(2)))
                continue
            m_kf = re.match(r'^;\s*FORMAT\s*=\s*\{\s*([-\d]+)\s*:\s*([-\d]+)\s*/([^}]*)\}\s*$', s, re.I)
            if m_kf:
                if m_kf.group(1).isdigit() and m_kf.group(2).isdigit():
                    int_dec = (int(m_kf.group(1)), int(m_kf.group(2)))
                kf_flags = m_kf.group(3).lower()
                if 'inch' in kf_flags:
                    unit = 25.4
                elif 'metric' in kf_flags:
                    unit = 1.0
                if 'suppress trailing' in kf_flags:
                    zeros = zeros or 'LZ'
                elif 'suppress leading' in kf_flags or 'keep' in kf_flags:
                    zeros = zeros or 'TZ'
                if 'incremental' in kf_flags:
                    incremental = True
                elif 'absolute' in kf_flags:
                    incremental = False
                continue
            m_af = re.match(r'^;\s*FORMAT\s*[:=]\s*(\d+)\s*[:.]\s*(\d+)\s*$', s, re.I)
            if m_af:
                int_dec = (int(m_af.group(1)), int(m_af.group(2)))
                continue
            m_ip = re.match(r'^;\s*INTEGER[-_ ]PLACES\s*[:=]?\s*(\d+)\s*$', s, re.I)
            if m_ip:
                int_places_hint = int(m_ip.group(1))
                if dec_places_hint is not None:
                    int_dec = (int_places_hint, dec_places_hint)
                continue
            m_dp = re.match(r'^;\s*DECIMAL[-_ ]PLACES\s*[:=]?\s*(\d+)\s*$', s, re.I)
            if m_dp:
                dec_places_hint = int(m_dp.group(1))
                if int_places_hint is not None:
                    int_dec = (int_places_hint, dec_places_hint)
                continue
            if re.match(r'^;\s*(?:FILE_FORMAT|FORMAT)\b', s, re.I):
                incomp.append(f'{name}: Excellon 含未识别的坐标格式声明注释 {s}')
            continue
        u = s.upper()
        if u.startswith(('METRIC', 'INCH')) and (u in ('METRIC', 'INCH') or u[4:5] == ',' or u[6:7] == ','):
            parts = [p.strip() for p in u.split(',') if p.strip()]
            if parts[0] in ('METRIC', 'INCH'):
                unit = 25.4 if parts[0] == 'INCH' else 1.0
                for tok in parts[1:]:
                    if tok in ('LZ', 'TZ'):
                        zeros = tok
                    else:
                        mf = re.fullmatch(r'(0+)\.(0+)', tok)
                        if mf:
                            int_dec = (len(mf.group(1)), len(mf.group(2)))
                        else:
                            incomp.append(f'{name}: Excellon 单位行含未识别格式参数 {s}')
                continue
        if u.startswith('ICI'):
            if 'ON' in u:
                incremental = True
            elif 'OFF' in u:
                incremental = False
            continue
        if u in ('M71',):
            unit = 1.0
            continue
        if u in ('M72',):
            unit = 25.4
            continue
        if u in ('G90',):
            incremental = False
            continue
        if u in ('G91',):
            incremental = True
            continue
        if u in ('%', 'M95'):
            header = False
            continue
        if u in ('M48', 'G40') or u.startswith(('FMAT,', 'VER,', 'ATC,', 'DETECT,', 'M47')):
            continue
        if u in ('M30', 'M00'):
            if tool_down and not moved_while_down and cur:
                holes.append(dict(dia=tools.get(cur), x=x, y=y, slot=False,
                                  plated=tool_plated.get(cur, file_plated)))
            break
        if u in ('M25', 'M01', 'M02', 'M08') or re.match(r'M0*2\b', u):
            incomp.append(f'{name}: Excellon 含未展开阵列重复指令 {u}')
            continue
        m = re.match(r'T0*(\d+)((?:[FSBHZ][\d.]+)*)C([\d.]+)$', u)
        if m:
            tools[m.group(1)] = float(m.group(3)) * unit
            if pending_attr is not None:
                tool_plated[m.group(1)] = pending_attr
                pending_attr = None
            if not header:
                cur = m.group(1)
            continue
        m = re.fullmatch(r'T0*(\d+)', u)
        if m:
            cur = m.group(1) if m.group(1) != '0' else None
            continue
        if u == 'M15':
            tool_down = True
            moved_while_down = False
            continue
        if u in ('M16', 'M17'):
            if tool_down and not moved_while_down and cur:
                holes.append(dict(dia=tools.get(cur), x=x, y=y, slot=False,
                                  plated=tool_plated.get(cur, file_plated)))
            tool_down = False
            moved_while_down = False
            rout_linear = False
            rout_rapid = True
            continue
        if u.startswith('R') and re.match(r'R\d+', u):
            incomp.append(f'{name}: Excellon 含重复码 {u}，未展开')
            continue
        if re.match(r'G0*4[12]\b', u):
            incomp.append(f'{name}: Excellon 含刀具半径补偿 {u[:3]}，未展开')
            continue
        g85 = re.match(r'(.*?)G85(.*)', u)
        if g85:
            rem1 = re.sub(r'[XY][+-]?[\d.]+', '', g85.group(1)).strip()
            rem2 = re.sub(r'[XY][+-]?[\d.]+', '', g85.group(2)).strip()
            if rem1 not in ('', 'G05', 'G81') or rem2 != '':
                incomp.append(f'{name}: Excellon G85 含未支持修饰指令 {u}')
                continue
            c1 = dict(re.findall(r'([XY])([+-]?[\d.]+)', g85.group(1)))
            c2 = dict(re.findall(r'([XY])([+-]?[\d.]+)', g85.group(2)))
            x1 = ((x + num(c1['X'])) if incremental else (zero_x + num(c1['X']))) if 'X' in c1 else x
            y1 = ((y + num(c1['Y'])) if incremental else (zero_y + num(c1['Y']))) if 'Y' in c1 else y
            x2 = ((x1 + num(c2['X'])) if incremental else (zero_x + num(c2['X']))) if 'X' in c2 else x1
            y2 = ((y1 + num(c2['Y'])) if incremental else (zero_y + num(c2['Y']))) if 'Y' in c2 else y1
            if cur:
                holes.append(dict(dia=tools.get(cur), x=x1, y=y1, x2=x2, y2=y2, slot=True,
                                  plated=tool_plated.get(cur, file_plated)))
            x, y = x2, y2
            continue

        gcode = None
        gm = re.match(r'G0*(\d+)(.*)', u)
        body = u
        if gm:
            gcode = int(gm.group(1))
            body = gm.group(2)
            if gcode == 93:
                c93 = dict(re.findall(r'([XY])([+-]?[\d.]+)', body))
                rem93 = re.sub(r'[XY][+-]?[\d.]+', '', body).strip()
                if rem93:
                    incomp.append(f'{name}: Excellon G93 含未支持尾随参数 {u}')
                else:
                    zero_x = num(c93['X']) if 'X' in c93 else 0.0
                    zero_y = num(c93['Y']) if 'Y' in c93 else 0.0
                continue
            elif gcode in (5, 81):
                if tool_down and not moved_while_down and cur:
                    holes.append(dict(dia=tools.get(cur), x=x, y=y, slot=False,
                                      plated=tool_plated.get(cur, file_plated)))
                tool_down = False
                moved_while_down = False
                rout_linear = False
                rout_rapid = False
            elif gcode == 0:
                rout_linear = False
                rout_rapid = True
            elif gcode == 1:
                rout_linear = True
                rout_rapid = False
            elif gcode == 40:
                pass
            elif gcode == 90:
                incremental = False
            elif gcode == 91:
                incremental = True
            else:
                incomp.append(f'{name}: Excellon 含未支持 G 指令 G{gcode:02d} ({u})')
                continue

        rem_body = re.sub(r'(?:[XY][+-]?[\d.]+|[FS][\d.]+)', '', body).strip()
        if rem_body:
            if not header:
                incomp.append(f'{name}: Excellon 含未支持指令 {u}')
            continue

        c = dict(re.findall(r'([XY])([+-]?[\d.]+)', body))
        if not c:
            continue
        nx = ((x + num(c['X'])) if incremental else (zero_x + num(c['X']))) if 'X' in c else x
        ny = ((y + num(c['Y'])) if incremental else (zero_y + num(c['Y']))) if 'Y' in c else y
        if gcode == 0 or (not tool_down and (rout_rapid or rout_linear or gcode == 1)):
            pass
        elif tool_down:
            if cur:
                holes.append(dict(dia=tools.get(cur), x=x, y=y, x2=nx, y2=ny, slot=True,
                                  plated=tool_plated.get(cur, file_plated)))
            moved_while_down = True
        elif cur:
            holes.append(dict(dia=tools.get(cur), x=nx, y=ny, slot=False,
                              plated=tool_plated.get(cur, file_plated)))
        x, y = nx, ny

    if any(h['dia'] is None for h in holes):
        probs.append(f'{name}: {sum(h["dia"] is None for h in holes)} 个孔使用了未定义直径的刀具')
    return [h for h in holes if h['dia'] is not None], probs, incomp, notes


def load_board(src):
    """读取目录或 zip 中的全部铜层与钻孔，返回 dict(layers, holes, notes, incomplete, off_grid, problems)。"""
    files = F.load_files(src)
    notes, incomplete, problems = [], [], []
    off_grid = [0]
    job_funcs = {}
    for name, data in files.items():
        if name.lower().endswith('.gbrjob'):
            try:
                j = json.loads(F.text_of(data))
                for entry in j.get('FilesAttributes', []):
                    p = entry.get('Path', '')
                    ff = entry.get('FileFunction', '')
                    if p and ff:
                        job_funcs[p.rsplit('/', 1)[-1]] = ff
            except Exception:
                pass

    raw_layers = []
    raw_outlines = []
    raw_drills = []
    for name in sorted(files):
        if name.lower().endswith('.gbrjob'):
            continue
        text = F.text_of(files[name])
        if F.is_excellon(name, text):
            hs, d_probs, d_incomp, d_notes = parse_excellon_geometry(text, name)
            problems.extend(d_probs)
            incomplete.extend(d_incomp)
            notes.extend(d_notes)
            span = None
            for ln in text.splitlines()[:40]:
                m_sp = re.search(r'TF\.FileFunction\s*,\s*(?:Plated|NonPlated)\s*,\s*(\d+)\s*,\s*(\d+)', ln, re.I)
                if m_sp:
                    span = (int(m_sp.group(1)), int(m_sp.group(2)))
                    break
            raw_drills.append((name, hs, span))
            continue
        base = name.rsplit('/', 1)[-1]
        if not (F.GERBER_EXT.search(base) and re.search(r'%FS|%MO|D0?[123]\*', text)):
            continue
        fn = F.x2_function(text) or job_funcs.get(base, '')
        if re.match(r'(non)?plated', fn, re.I):
            problems.append(f'{name}: Gerber 格式钻孔不受支持，请导出 Excellon 钻孔文件')
            continue
        role = F.layer_role(name, fn)
        if not role:
            continue
        if role[0] == 'outline':
            raw_outlines.append(parse_copper_gerber(base, text, -1, off_grid, notes, incomplete))
            continue
        if role[0] != 'copper':
            continue
        idx = role[1] if role[1] is not None else (0 if role[2] == 'bot' else None)
        if idx is None:
            problems.append(f'{name}: 无法确定铜层层序')
            continue
        raw_layers.append(parse_copper_gerber(base, text, idx, off_grid, notes, incomplete))

    if not raw_layers:
        problems.append('未找到任何铜层光绘文件')
        return {'layers': [], 'holes': [], 'notes': notes, 'incomplete': incomplete, 'off_grid': off_grid[0], 'problems': problems}

    max_idx = max(l['index'] for l in raw_layers)
    for l in raw_layers:
        if l['index'] == 0:
            l['index'] = max(1, max_idx) + 1
    raw_layers.sort(key=lambda l: l['index'])
    indices = [l['index'] for l in raw_layers]
    if len(set(indices)) != len(indices):
        problems.append(f'存在重复铜层编号: {[l["name"] + ":L" + str(l["index"]) for l in raw_layers]}')

    lo_layer, hi_layer = raw_layers[0]['index'], raw_layers[-1]['index']

    seen_holes = set()
    holes = []
    for name, hs, span in raw_drills:
        l0, l1 = (min(span), max(span)) if span else (lo_layer, hi_layer)
        for h in hs:
            plated = True if h['plated'] is None else bool(h['plated'])
            ax, ay = mm_to_nm(h['x'], off_grid), mm_to_nm(h['y'], off_grid)
            if h.get('slot'):
                bx, by = mm_to_nm(h['x2'], off_grid), mm_to_nm(h['y2'], off_grid)
            else:
                bx, by = ax, ay
            d_nm = max(1, mm_to_nm(h['dia'], off_grid))
            key = (plated, l0, l1, d_nm, ax, ay, bx, by)
            if key in seen_holes:
                continue
            seen_holes.add(key)
            bb = cap_box(ax, ay, bx, by, d_nm)
            if any(abs(v) > LIMIT_NM - 4 for v in bb):
                incomplete.append(f'{name}: 钻孔坐标超出纳米核上限 536 mm')
                continue
            holes.append({
                'prim': (CAP, ax, ay, bx, by, d_nm),
                'bb': bb,
                'plated': plated,
                'lo': l0,
                'hi': l1,
                'file': name,
            })

    # 先提取所有已绘制图元、钻孔与板框轮廓外包络，确立真实板框后再构建 %IPNEG*% 负片背景铜皮与轮廓裁切集
    pre_neg_bbs = ([bb for l in raw_layers for o in l['objs'] for _, bb, _ in o['pieces']]
                   + [h['bb'] for h in holes])
    outline_seg_bbs = [
        (min(a[0], b[0]) - eps, min(a[1], b[1]) - eps, max(a[0], b[0]) + eps, max(a[1], b[1]) + eps)
        for ol in raw_outlines for a, b, eps in ol.get('stroke_segs', ())
    ]
    world_bbs = pre_neg_bbs + outline_seg_bbs
    world_ext = (
        (min(b[0] for b in world_bbs), min(b[1] for b in world_bbs),
         max(b[2] for b in world_bbs), max(b[3] for b in world_bbs))
        if world_bbs else None
    )

    outline_pcs, profile_bar_clears, profile_outer_ext = build_profile_clears(
        raw_outlines, pre_neg_bbs, world_ext, lo_layer, hi_layer, incomplete
    )
    holes.extend(profile_bar_clears)

    if any(l['negative'] for l in raw_layers):
        neg_names = ', '.join(l['name'] for l in raw_layers if l['negative'])
        if profile_outer_ext is None:
            incomplete.append(f'{neg_names}: 含 %IPNEG*% 负片铜层但缺少唯一闭合外板框 (Profile/Edge.Cuts)，无法确立负片铜皮外延边界')
        src_bbs = ([profile_outer_ext] if profile_outer_ext is not None else []) + world_bbs
        if src_bbs:
            swap_kind = {BOTH: BOTH, MUST_ONLY: MAY_ONLY, MAY_ONLY: MUST_ONLY}
            base_ext = (
                max(-(LIMIT_NM - 16), min(b[0] for b in src_bbs)),
                max(-(LIMIT_NM - 16), min(b[1] for b in src_bbs)),
                min(LIMIT_NM - 16, max(b[2] for b in src_bbs)),
                min(LIMIT_NM - 16, max(b[3] for b in src_bbs)),
            )
            pad_ext = (
                max(-(LIMIT_NM - 16), base_ext[0] - 100_000),
                max(-(LIMIT_NM - 16), base_ext[1] - 100_000),
                min(LIMIT_NM - 16, base_ext[2] + 100_000),
                min(LIMIT_NM - 16, base_ext[3] + 100_000),
            )
            for l in raw_layers:
                if l['negative']:
                    for o in l['objs']:
                        o['dark'] = not o['dark']
                        o['pieces'] = [(p, bb, swap_kind[pk]) for p, bb, pk in o['pieces']]
                    if profile_outer_ext is not None:
                        bg_pcs = [(make_poly(box_hps(pad_ext), [
                            (pad_ext[0], pad_ext[1]), (pad_ext[2], pad_ext[1]),
                            (pad_ext[2], pad_ext[3]), (pad_ext[0], pad_ext[3]),
                        ]), pad_ext, BOTH)]
                    else:
                        bg_pcs = [
                            (make_poly(box_hps(base_ext), [
                                (base_ext[0], base_ext[1]), (base_ext[2], base_ext[1]),
                                (base_ext[2], base_ext[3]), (base_ext[0], base_ext[3]),
                            ]), base_ext, MUST_ONLY),
                            (make_poly(box_hps(pad_ext), [
                                (pad_ext[0], pad_ext[1]), (pad_ext[2], pad_ext[1]),
                                (pad_ext[2], pad_ext[3]), (pad_ext[0], pad_ext[3]),
                            ]), pad_ext, MAY_ONLY),
                        ]
                    l['objs'].insert(0, {'dark': True, 'pieces': bg_pcs, 'net': '', 'part': '', 'pin': ''})

    # 机械非镀铜孔/铣槽（NPTH）与板框裁切区在加工工序中会物理移除对应区域铜皮，作为最终负片图元从各铜层挖除
    npth_holes = [h for h in holes if not h['plated'] and not h.get('is_outline')]
    if npth_holes or outline_pcs:
        for l in raw_layers:
            lid = l['index']
            dark_bbs = [bb for o in l['objs'] if o['dark'] for _, bb, _ in o['pieces']]
            if not dark_bbs:
                continue
            l_ext = (min(b[0] for b in dark_bbs), min(b[1] for b in dark_bbs),
                     max(b[2] for b in dark_bbs), max(b[3] for b in dark_bbs))
            cut_pcs = []
            for h in npth_holes:
                if h['lo'] <= lid <= h['hi'] and boxes_meet(h['bb'], l_ext):
                    cut_pcs.append((h['prim'], h['bb'], BOTH))
            for op, obb, okind in outline_pcs:
                if boxes_meet(obb, l_ext):
                    cut_pcs.append((op, obb, okind))
            if cut_pcs:
                l['objs'].append({
                    'dark': False,
                    'pieces': cut_pcs,
                    'net': '', 'part': '', 'pin': '',
                })

    return {
        'layers': raw_layers, 'holes': holes,
        'notes': notes, 'incomplete': incomplete, 'off_grid': off_grid[0], 'problems': problems,
    }


# ================================================================ 4. 极性消解（LPD/LPC -> 凸正原子）与连通分量提取

def layer_atoms(li, layer, out_atoms):
    objs = layer['objs']
    has_clear = any(not o['dark'] for o in objs)
    l_idx = layer['index']
    for oi, o in enumerate(objs):
        if not o['dark']:
            continue
        for prim, bb, pkind in o['pieces']:
            if not has_clear:
                out_atoms.append({'barrel': False, 'lo': l_idx, 'hi': l_idx, 'prim': prim,
                                  'bb': bb, 'kind': pkind, 'src': (li, oi)})
                continue
            clears_must = [cp for co in objs[oi + 1:] if not co['dark']
                           for cp, cbb, ck in co['pieces'] if ck != MAY_ONLY and boxes_meet(bb, cbb)]
            clears_may = [cp for co in objs[oi + 1:] if not co['dark']
                          for cp, cbb, ck in co['pieces'] if ck != MUST_ONLY and boxes_meet(bb, cbb)]
            if not clears_must and not clears_may:
                out_atoms.append({'barrel': False, 'lo': l_idx, 'hi': l_idx, 'prim': prim,
                                  'bb': bb, 'kind': pkind, 'src': (li, oi)})
                continue
            cx, cy = (bb[0] + bb[2]) // 2, (bb[1] + bb[3]) // 2
            if prim[0] == CAP:
                base_cap = (prim[1], prim[2], prim[3], prim[4], prim[5])
                q_init = ()
            elif prim[0] == CLIP:
                base_cap = (prim[1], prim[2], prim[3], prim[4], prim[5])
                q_init = prim[6]
            else:
                base_cap = None
                q_init = prim[1]

            def mk_prim(hs_seq):
                hs_t = tuple(dict.fromkeys(hs_seq))
                if base_cap is not None:
                    if not hs_t:
                        return (CAP, base_cap[0], base_cap[1], base_cap[2], base_cap[3], base_cap[4])
                    return (CLIP, base_cap[0], base_cap[1], base_cap[2], base_cap[3], base_cap[4], hs_t)
                return make_poly(hs_t, None, cx, cy)

            def cut_list(lst, c_prim, by_hs):
                nxt = []
                for r_hs in lst:
                    rp = mk_prim(r_hs)
                    if find_sep(rp, c_prim, cx, cy) is not None:
                        nxt.append(r_hs)
                        continue
                    for piece_hs in cut_poly(r_hs, by_hs, SEAM_STEPS):
                        pp = mk_prim(piece_hs)
                        if find_empty(pp) is None:
                            nxt.append(piece_hs)
                return nxt

            if pkind == BOTH and clears_must == clears_may and all(cp[0] == POLY for cp in clears_must):
                cur_list = [q_init]
                for cp in clears_must:
                    cur_list = cut_list(cur_list, cp, cp[1])
                for r in cur_list:
                    out_atoms.append({'barrel': False, 'lo': l_idx, 'hi': l_idx, 'prim': mk_prim(r),
                                      'bb': bb, 'kind': BOTH, 'src': (li, oi)})
                continue

            if pkind != MAY_ONLY:
                must_list = [q_init]
                for cp in clears_must:
                    must_list = cut_by_clear_prim(must_list, cp, 'must', mk_prim, cut_list, cx, cy)
                    if not must_list:
                        break
                for r in must_list:
                    out_atoms.append({'barrel': False, 'lo': l_idx, 'hi': l_idx, 'prim': mk_prim(r),
                                      'bb': bb, 'kind': MUST_ONLY, 'src': (li, oi)})

            if pkind != MUST_ONLY:
                may_list = [q_init]
                for cp in clears_may:
                    may_list = cut_by_clear_prim(may_list, cp, 'may', mk_prim, cut_list, cx, cy)
                    if not may_list:
                        break
                for r in may_list:
                    out_atoms.append({'barrel': False, 'lo': l_idx, 'hi': l_idx, 'prim': mk_prim(r),
                                      'bb': bb, 'kind': MAY_ONLY, 'src': (li, oi)})


class UnionFind:
    def __init__(self, n):
        self.p = list(range(n))

    def find(self, i):
        p = self.p
        while p[i] != i:
            p[i] = p[p[i]]
            i = p[i]
        return i

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        if ra < rb:
            self.p[rb] = ra
        else:
            self.p[ra] = rb
        return True


def compat_atoms(a, b):
    ab, bb = a['barrel'], b['barrel']
    if not ab and not bb:
        return a['lo'] == b['lo']
    if not ab and bb:
        return b['lo'] <= a['lo'] <= b['hi']
    if ab and not bb:
        return a['lo'] <= b['lo'] <= a['hi']
    return a['lo'] <= b['hi'] and b['lo'] <= a['hi']


def sweep_boxes(indices, atoms, cb):
    if len(indices) < 2:
        return
    sx = sum(atoms[i]['bb'][2] - atoms[i]['bb'][0] for i in indices)
    sy = sum(atoms[i]['bb'][3] - atoms[i]['bb'][1] for i in indices)
    ax = 0 if sx <= sy else 1
    hi_ax = ax + 2
    ordered = sorted(indices, key=lambda i: atoms[i]['bb'][ax])
    m = len(ordered)
    for k in range(m):
        i = ordered[k]
        bbi = atoms[i]['bb']
        hi = bbi[hi_ax]
        for t in range(k + 1, m):
            j = ordered[t]
            bbj = atoms[j]['bb']
            if bbj[ax] > hi:
                break
            if boxes_meet(bbi, bbj):
                cb(i, j)


def is_nc_net_name(nm):
    s = (nm or '').strip()
    return (not s) or s.upper() in ('N/C', 'NC', 'UNCONNECTED') or s.lower().startswith('unconnected-')


def prim_inside_cap(prim, bb, h_prim, margin_nm=20):
    """判定凸铜原子 prim 是否完全落在胶囊 h_prim 内（margin_nm>0 用于钻孔孔内彻底钻除判定，margin_nm=0 用于同层光绘焊盘合并包含判定）。"""
    _, hax, hay, hbx, hby, hd = h_prim
    d_in = hd - margin_nm
    if d_in <= 0:
        return False
    if prim[0] == CAP:
        _, pax, pay, pbx, pby, pd = prim
        if pd > d_in:
            return False
        rem = d_in - pd
        return cap_cov(hax, hay, hbx, hby, rem, pax, pay) and cap_cov(hax, hay, hbx, hby, rem, pbx, pby)
    if all(cap_cov(hax, hay, hbx, hby, d_in, cx, cy)
           for cx, cy in ((bb[0], bb[1]), (bb[2], bb[1]), (bb[2], bb[3]), (bb[0], bb[3]))):
        return True
    verts = prim[2] if prim[0] == POLY else compute_poly_verts(prim[6], (bb[0] + bb[2]) // 2, (bb[1] + bb[3]) // 2)
    if len(verts) >= 3:
        pad_v = 2 if margin_nm > 0 else 0
        return all(
            cap_cov(hax, hay, hbx, hby, d_in, int(math.floor(vx)) - pad_v, int(math.floor(vy)) - pad_v)
            and cap_cov(hax, hay, hbx, hby, d_in, int(math.ceil(vx)) + pad_v, int(math.ceil(vy)) + pad_v)
            for vx, vy in verts
        )
    return False


def prim_strictly_inside_cap(prim, bb, h_prim):
    return prim_inside_cap(prim, bb, h_prim, margin_nm=20)


def filter_pth_drilled_copper(board, atoms, pth_holes):
    """剔除被镀铜钻孔完全吞没钻除的铜原子；若被钻穿的小焊盘闪光在同层光绘上完全包含于同位更大存活孔环（如盘中孔 ViaPad 环），则将焊盘锚点继承至该存活铜环。"""
    if not pth_holes or not atoms:
        return atoms
    CELL = 1_000_000
    pth_grid = {}
    for hi, h in enumerate(pth_holes):
        hbb = h['bb']
        for lid in range(h['lo'], h['hi'] + 1):
            for gx in range(hbb[0] // CELL, hbb[2] // CELL + 1):
                for gy in range(hbb[1] // CELL, hbb[3] // CELL + 1):
                    pth_grid.setdefault((lid, gx, gy), []).append(hi)

    filtered = []
    swallowed_pad_atoms = []
    for a in atoms:
        if a['barrel']:
            filtered.append(a)
            continue
        bb = a['bb']
        lid = a['lo']
        cand_h = set()
        for gx in range(bb[0] // CELL, bb[2] // CELL + 1):
            for gy in range(bb[1] // CELL, bb[3] // CELL + 1):
                for hi in pth_grid.get((lid, gx, gy), ()):
                    if boxes_meet(bb, pth_holes[hi]['bb']):
                        cand_h.add(hi)
        if not cand_h:
            filtered.append(a)
            continue
        # 1) 被任一单孔内部完全吞没：钻孔后该独立铜块消失；若其携带元件焊盘属性则留待第 2 遍核查是否被同层更大存活孔环包覆
        if any(prim_strictly_inside_cap(a['prim'], bb, pth_holes[hi]['prim']) for hi in cand_h):
            if a['src'] is not None:
                li, oi = a['src']
                o = board['layers'][li]['objs'][oi]
                if o['part'] and o['pin'] and a['kind'] != MAY_ONLY:
                    swallowed_pad_atoms.append(a)
            continue
        # 2) 对 MUST 原子核验挖去所有重叠镀铜孔外包络后仍在孔外留有实铜（拦截多孔联合吞没或零孔环焊盘）
        if a['kind'] != MAY_ONLY:
            rem_pcs = subtract_local_clears([(a['prim'], bb, MUST_ONLY)],
                                            [pth_holes[hi]['prim'] for hi in sorted(cand_h)])
            if not any(pk != MAY_ONLY for _, _, pk in rem_pcs):
                if a['kind'] == MUST_ONLY:
                    continue
                a = dict(a, kind=MAY_ONLY)
        filtered.append(a)

    if swallowed_pad_atoms:
        surviving_must_objs = {a['src'] for a in filtered
                               if not a['barrel'] and a['src'] is not None and a['kind'] != MAY_ONLY}
        ring_grid = {}
        ring_atoms = [a for a in filtered if not a['barrel'] and a['kind'] != MAY_ONLY and a['prim'][0] == CAP]
        for ri, ra in enumerate(ring_atoms):
            rbb = ra['bb']
            for gx in range(rbb[0] // CELL, rbb[2] // CELL + 1):
                for gy in range(rbb[1] // CELL, rbb[3] // CELL + 1):
                    ring_grid.setdefault((ra['lo'], gx, gy), []).append(ri)
        for a_pad in swallowed_pad_atoms:
            src = a_pad['src']
            if src in surviving_must_objs:
                continue
            pbb = a_pad['bb']
            cx, cy = (pbb[0] + pbb[2]) // 2, (pbb[1] + pbb[3]) // 2
            for ri in ring_grid.get((a_pad['lo'], cx // CELL, cy // CELL), ()):
                ra = ring_atoms[ri]
                rbb = ra['bb']
                if rbb[0] <= pbb[0] and pbb[2] <= rbb[2] and rbb[1] <= pbb[1] and pbb[3] <= rbb[3]:
                    if prim_inside_cap(a_pad['prim'], pbb, ra['prim'], margin_nm=0):
                        filtered.append(dict(ra, src=src))
                        surviving_must_objs.add(src)
                        break
    return filtered


def point_in_simple_poly(px, py, poly):
    inside = False
    m = len(poly)
    j = m - 1
    for i in range(m):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if (yi > py) != (yj > py):
            x_int = xi + (py - yi) * (xj - xi) / (yj - yi)
            if px < x_int:
                inside = not inside
        j = i
    return inside


def _rect_clear_piece(x0, y0, x1, y1, kind=BOTH):
    if x1 - x0 < 4 or y1 - y0 < 4:
        return None
    bb = (x0, y0, x1, y1)
    return (make_poly(box_hps(bb), [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]), bb, kind)


def _make_keyhole_complement_pieces(pi, bbi, pad_nm=50_000, allow_rect_shortcut=True):
    """将扩张包围盒 bbi_pad 减去任意简单多边形 pi（含 U 形凹槽、L 形缺角、圆弧折线外框）精确剖分为凸多边形列表。
    若多边形退化或自交无法剖分则返回 None（触发失败闭合）。
    """
    n = len(pi)
    if n < 3:
        return None
    area2 = sum(pi[k][0] * pi[(k + 1) % n][1] - pi[(k + 1) % n][0] * pi[k][1] for k in range(n))
    if abs(area2) < 16:
        return None
    if allow_rect_shortcut and abs(abs(area2) - 2 * (bbi[2] - bbi[0]) * (bbi[3] - bbi[1])) <= 100:
        return []

    # 调整为顺时针 CW（有向面积 < 0），以便与逆时针外框拼成无自交单连通环
    cw = list(reversed(pi)) if area2 > 0 else list(pi)
    m = len(cw)
    max_x = max(p[0] for p in cw)
    px0 = max(-(LIMIT_NM - 16), bbi[0] - pad_nm)
    py0 = max(-(LIMIT_NM - 16), bbi[1] - pad_nm)
    px1 = min(LIMIT_NM - 16, bbi[2] + pad_nm)
    py1 = min(LIMIT_NM - 16, bbi[3] + pad_nm)

    # 优先找 x == max_x 的最右竖直边中点做正交水平切缝（零共享顶点、零自交）
    best_edge = None
    for idx in range(m):
        ax, ay = cw[idx]
        bx, by = cw[(idx + 1) % m]
        if ax == max_x and bx == max_x and abs(ay - by) >= 16:
            best_edge = idx
            break

    if best_edge is not None:
        ax, ay = cw[best_edge]
        bx, by = cw[(best_edge + 1) % m]
        ym = (ay + by) // 2
        y_hi, y_lo = (ym + 4, ym - 4) if ay > by else (ym - 4, ym + 4)
        ring = [
            (px1, max(y_hi, y_lo)), (px1, py1), (px0, py1), (px0, py0), (px1, py0), (px1, min(y_hi, y_lo)),
            (max_x, y_lo),
        ]
        for step in range(1, m + 1):
            vx, vy = cw[(best_edge + step) % m]
            ring.append((vx, vy))
        ring.append((max_x, y_hi))
        return region_pieces(ring)

    # 否则在唯一最右顶点处沿前后两条邻边各退一小步打开非退化切缝
    k_rm = max(range(m), key=lambda idx: (cw[idx][0], cw[idx][1]))
    rx, ry = cw[k_rm]
    prev_x, prev_y = cw[(k_rm - 1) % m]
    next_x, next_y = cw[(k_rm + 1) % m]

    def step_toward(tx, ty):
        dx, dy = tx - rx, ty - ry
        ln = math.hypot(dx, dy)
        step_d = min(0.25 * ln, 96.0)
        if ln <= 4.0 or step_d < 2.0:
            return (tx, ty)
        return (int(round(rx + dx * step_d / ln)), int(round(ry + dy * step_d / ln)))

    p_enter = step_toward(next_x, next_y)
    p_leave = step_toward(prev_x, prev_y)
    if p_enter == p_leave:
        p_leave = (p_leave[0], p_leave[1] + 2)
    y_lo = min(p_enter[1], p_leave[1]) - 4
    y_hi = max(p_enter[1], p_leave[1]) + 4
    if p_enter[1] <= p_leave[1]:
        ring = [
            (px1, y_hi), (px1, py1), (px0, py1), (px0, py0), (px1, py0), (px1, y_lo),
            p_enter,
        ]
        for step in range(1, m):
            ring.append(cw[(k_rm + step) % m])
        ring.append(p_leave)
    else:
        ring = [
            (px1, y_hi), (px1, py1), (px0, py1), (px0, py0), (px1, py0), (px1, y_lo),
            p_leave,
        ]
        for step in range(m - 1, 0, -1):
            ring.append(cw[(k_rm + step) % m])
        ring.append(p_enter)
    return region_pieces(ring)


def build_profile_clears(raw_outlines, pre_neg_bbs, world_ext, lo_layer, hi_layer, incomplete):
    """按 Profile/Edge.Cuts 中心线构造裁切负片（绝不按轮廓描绘孔径宽度吞噬板内贴边铜皮）：
    - 直接读取解析期记录的中心线段与精确圆弧弓高 eps_nm（兼容 %ADD10C,0*% 零宽轮廓与方笔直边）；
    - 带 G02/G03 圆弧的外框与内铣孔：MUST 扣除弦补集/孔集与圆弧不确定度带，MAY 仅扣除 shrink_region_by_arc_guards 收缩集，
      100% 保留真圆弧与弦之间的月牙带于 MAY（防吞噬贴圆弧月牙内的微米级短路）；
    - 返回 (clear_pcs, barrel_clears, unique_outer_ext) 供 %IPNEG*% 负片背景铜皮定界。
    """
    if not raw_outlines or world_ext is None:
        return [], [], None

    for ol in raw_outlines:
        if ol.get('outline_nonstroke'):
            incomplete.append(f"{ol['name']}: Profile/Edge.Cuts 含 G36 区域填充或负片极性指令，需人工复核轮廓语义")
            return [], [], None

    raw_seg_eps = {}
    for ol in raw_outlines:
        for a, b, eps_nm in ol.get('stroke_segs', ()):
            if a == b:
                continue
            p0, p1 = (a, b) if a <= b else (b, a)
            raw_seg_eps[(p0, p1)] = max(raw_seg_eps.get((p0, p1), 0), int(eps_nm))
    if not raw_seg_eps:
        return [], [], None

    nodes = []

    def intern_pt(pt, tol_nm=200):
        for idx, (nx, ny) in enumerate(nodes):
            if abs(pt[0] - nx) <= tol_nm and abs(pt[1] - ny) <= tol_nm:
                return idx
        nodes.append(pt)
        return len(nodes) - 1

    raw_edges = []
    deg_cnt = {}
    for (p0, p1), eps_nm in raw_seg_eps.items():
        u, v = intern_pt(p0, 200), intern_pt(p1, 200)
        if u == v:
            continue
        raw_edges.append((u, v, eps_nm))
        deg_cnt[u] = deg_cnt.get(u, 0) + 1
        deg_cnt[v] = deg_cnt.get(v, 0) + 1

    # 对度为 1 的悬空端点允许在 5 um 内成对缝合闭合缺口，同时绝不塌缩微圆角内部度为 2 的短弦顶点
    remap = {i: i for i in range(len(nodes))}
    open_vs = [u for u, d in deg_cnt.items() if d == 1]
    paired = set()
    cand_pairs = []
    for i_idx in range(len(open_vs)):
        u = open_vs[i_idx]
        for j_idx in range(i_idx + 1, len(open_vs)):
            v = open_vs[j_idx]
            dx = abs(nodes[u][0] - nodes[v][0])
            dy = abs(nodes[u][1] - nodes[v][1])
            if dx <= 5_000 and dy <= 5_000:
                cand_pairs.append((dx * dx + dy * dy, u, v))
    for _, u, v in sorted(cand_pairs):
        if u not in paired and v not in paired:
            remap[v] = u
            paired.add(u)
            paired.add(v)

    segs = []  # (u, v, p0, p1, sag_eps_nm)
    adj = {}
    seen_uv = {}
    for u0, v0, sag_nm in raw_edges:
        u, v = remap[u0], remap[v0]
        if u == v:
            continue
        uv = (min(u, v), max(u, v))
        if uv in seen_uv:
            si_old = seen_uv[uv]
            old_u, old_v, op0, op1, osag = segs[si_old]
            segs[si_old] = (old_u, old_v, op0, op1, max(osag, sag_nm))
            continue
        si = len(segs)
        seen_uv[uv] = si
        segs.append((u, v, nodes[u], nodes[v], sag_nm))
        adj.setdefault(u, []).append((v, si))
        adj.setdefault(v, []).append((u, si))

    visited_v = set()
    used_segs = set()
    loops = []
    for start in adj:
        if start in visited_v or len(adj[start]) != 2:
            continue
        comp = []
        comp_segs = []
        cur = start
        prev = None
        ok = True
        while True:
            visited_v.add(cur)
            comp.append(nodes[cur])
            nbrs = adj.get(cur, ())
            if len(nbrs) != 2:
                ok = False
                break
            if nbrs[0][0] != prev:
                nxt, esi = nbrs[0]
            else:
                nxt, esi = nbrs[1]
            comp_segs.append(esi)
            if nxt == start:
                break
            if nxt in visited_v:
                ok = False
                break
            prev, cur = cur, nxt
        if ok and len(comp) >= 3:
            bb = (min(p[0] for p in comp), min(p[1] for p in comp),
                  max(p[0] for p in comp), max(p[1] for p in comp))
            max_sag = max((segs[esi][4] for esi in comp_segs), default=0)
            loops.append((comp, bb, comp_segs, max_sag))
            used_segs.update(comp_segs)

    clear_pcs = []
    barrel_clears = []

    def emit_profile_region(base_pcs, loop_guards):
        if not loop_guards:
            for p, b in base_pcs:
                clear_pcs.append((p, b, BOTH))
                barrel_clears.append({
                    'prim': p, 'bb': b, 'kind': BOTH, 'plated': False,
                    'lo': lo_layer, 'hi': hi_layer, 'file': 'Profile', 'is_outline': True,
                })
            return
        shrunk_pcs = shrink_region_by_arc_guards(base_pcs, loop_guards)
        for p, b in base_pcs:
            clear_pcs.append((p, b, MUST_ONLY))
            barrel_clears.append({
                'prim': p, 'bb': b, 'kind': MUST_ONLY, 'plated': False,
                'lo': lo_layer, 'hi': hi_layer, 'file': 'Profile', 'is_outline': True,
            })
        for ax, ay, bx, by, gd in loop_guards:
            cp = (CAP, ax, ay, bx, by, gd)
            cbb = cap_box(ax, ay, bx, by, gd)
            clear_pcs.append((cp, cbb, MUST_ONLY))
            barrel_clears.append({
                'prim': cp, 'bb': cbb, 'kind': MUST_ONLY, 'plated': False,
                'lo': lo_layer, 'hi': hi_layer, 'file': 'Profile', 'is_outline': True,
            })
        for p, b in shrunk_pcs:
            clear_pcs.append((p, b, MAY_ONLY))
            barrel_clears.append({
                'prim': p, 'bb': b, 'kind': MAY_ONLY, 'plated': False,
                'lo': lo_layer, 'hi': hi_layer, 'file': 'Profile', 'is_outline': True,
            })

    def emit_perimeter_must_only(l_segs):
        for esi in l_segs:
            _, _, pa, pb, sag_nm = segs[esi]
            gd = 2 * sag_nm + 40
            cp = (CAP, pa[0], pa[1], pb[0], pb[1], gd)
            cbb = cap_box(pa[0], pa[1], pb[0], pb[1], gd)
            clear_pcs.append((cp, cbb, MUST_ONLY))
            barrel_clears.append({
                'prim': cp, 'bb': cbb, 'kind': MUST_ONLY, 'plated': False,
                'lo': lo_layer, 'hi': hi_layer, 'file': 'Profile', 'is_outline': True,
            })

    loop_roles = []
    has_crossing_loops = False
    for i, (pi, bbi, l_segs, max_sag_i) in enumerate(loops):
        depth = 0
        for j, (pj, bbj, _, max_sag_j) in enumerate(loops):
            if i == j:
                continue
            pad_j = max_sag_j + 10_000
            if not boxes_meet(bbi, (bbj[0] - pad_j, bbj[1] - pad_j, bbj[2] + pad_j, bbj[3] + pad_j)):
                continue
            ins = [point_in_simple_poly(pt[0], pt[1], pj) for pt in pi]
            if any(ins) and not all(ins):
                has_crossing_loops = True
            elif all(ins):
                depth += 1
        if depth >= 2:
            loop_roles.append('nested_island')
        elif depth == 1:
            loop_roles.append('cutout')
        else:
            loop_roles.append('outer')

    outer_indices = [idx for idx, r in enumerate(loop_roles) if r == 'outer']
    unique_outer_ext = None

    if has_crossing_loops:
        incomplete.append('Profile/Edge.Cuts 闭合轮廓环之间存在交叉重叠，无法无损裁切，需人工复核')
        for _, _, l_segs, _ in loops:
            emit_perimeter_must_only(l_segs)
        return clear_pcs, barrel_clears, None

    if len(used_segs) < len(segs):
        incomplete.append('Profile/Edge.Cuts 含未闭合轮廓段或分支交点，无法确立完整裁切边界')

    if any(r == 'nested_island' for r in loop_roles):
        incomplete.append('Profile/Edge.Cuts 含三层及以上嵌套闭合环，无法单连通裁切，需人工复核')
    if len(outer_indices) > 1:
        incomplete.append('Profile/Edge.Cuts 含多个并列外板框闭合环（拼板多孤岛），不执行单板补集裁切，需人工复核')

    for i, (pi, bbi, l_segs, max_sag_i) in enumerate(loops):
        role = loop_roles[i]
        loop_guards = [(pa[0], pa[1], pb[0], pb[1], 2 * sag_nm + 40)
                       for esi in l_segs for _, _, pa, pb, sag_nm in (segs[esi],) if sag_nm > 0]
        if role == 'cutout':
            pcs = region_pieces(pi)
            if pcs is None:
                incomplete.append('Profile/Edge.Cuts 内铣孔多边形自交或退化，无法无损剖分')
                emit_perimeter_must_only(l_segs)
            else:
                emit_profile_region(pcs, loop_guards)
        elif role == 'outer' and len(outer_indices) == 1:
            max_gd = max((gd for _, _, _, _, gd in loop_guards), default=0)
            pad_nm = max(50_000, max_gd + 10_000)
            kh_pcs = _make_keyhole_complement_pieces(pi, bbi, pad_nm=pad_nm, allow_rect_shortcut=(not loop_guards))
            if kh_pcs is None:
                incomplete.append('Profile/Edge.Cuts 外板框多边形自交或退化，无法无损剖分补集')
                emit_perimeter_must_only(l_segs)
            else:
                unique_outer_ext = (
                    bbi[0] - max_gd - 10_000, bbi[1] - max_gd - 10_000,
                    bbi[2] + max_gd + 10_000, bbi[3] + max_gd + 10_000,
                )
                wx0 = max(-(LIMIT_NM - 16), min(world_ext[0], unique_outer_ext[0]) - 1_000_000)
                wy0 = max(-(LIMIT_NM - 16), min(world_ext[1], unique_outer_ext[1]) - 1_000_000)
                wx1 = min(LIMIT_NM - 16, max(world_ext[2], unique_outer_ext[2]) + 1_000_000)
                wy1 = min(LIMIT_NM - 16, max(world_ext[3], unique_outer_ext[3]) + 1_000_000)
                if kh_pcs:
                    bx0, by0 = max(wx0, bbi[0] - pad_nm + 1_000), max(wy0, bbi[1] - pad_nm + 1_000)
                    bx1, by1 = min(wx1, bbi[2] + pad_nm - 1_000), min(wy1, bbi[3] + pad_nm - 1_000)
                else:
                    bx0, by0, bx1, by1 = bbi[0] - 2, bbi[1] - 2, bbi[2] + 2, bbi[3] + 2
                outer_rects = [
                    (rp[0], rp[1]) for rp in (
                        _rect_clear_piece(wx0, wy0, wx1, by0),
                        _rect_clear_piece(wx0, by1, wx1, wy1),
                        _rect_clear_piece(wx0, by0, bx0, by1),
                        _rect_clear_piece(bx1, by0, wx1, by1),
                    ) if rp is not None
                ]
                emit_profile_region(outer_rects + kh_pcs, loop_guards)
        else:
            emit_perimeter_must_only(l_segs)

    for si, (_, _, pa, pb, sag_nm) in enumerate(segs):
        if si in used_segs:
            continue
        d_line = 2 * sag_nm + 40
        cp = (CAP, pa[0], pa[1], pb[0], pb[1], d_line)
        cbb = cap_box(pa[0], pa[1], pb[0], pb[1], d_line)
        clear_pcs.append((cp, cbb, MUST_ONLY))

    return clear_pcs, barrel_clears, unique_outer_ext


def extract_connectivity(board):
    raw_atoms = []
    for li, l in enumerate(board['layers']):
        layer_atoms(li, l, raw_atoms)
    pth_holes = [h for h in board['holes'] if h['plated']]
    npth_holes = [h for h in board['holes'] if not h['plated']]
    atoms = filter_pth_drilled_copper(board, raw_atoms, pth_holes)
    first_barrel = len(atoms)
    for h in pth_holes:
        ov_npth = [nh for nh in npth_holes
                   if nh['lo'] <= h['hi'] and h['lo'] <= nh['hi']
                   and boxes_meet(h['bb'], nh['bb'])
                   and relate_prims(h['prim'], nh['prim'], h['bb'], nh['bb'])[0] != 'apart']
        if not ov_npth:
            atoms.append({'barrel': True, 'lo': h['lo'], 'hi': h['hi'], 'prim': h['prim'],
                          'bb': h['bb'], 'kind': BOTH, 'src': None})
            continue
        # 按层分段展开被 NPTH 铣槽/钻孔切入的空心镀铜孔壁（孔壁厚 25 um；被铣断成左右两半壁时互不导通）
        _, hax, hay, hbx, hby, hd = h['prim']
        d_air = hd - 2 * min(25_000, max(10, hd // 6))
        core_clear = [(CAP, hax, hay, hbx, hby, d_air)] if d_air > 0 else []
        seg_start = h['lo']
        while seg_start <= h['hi']:
            active_must = [nh['prim'] for nh in ov_npth
                           if nh['lo'] <= seg_start <= nh['hi'] and nh.get('kind', BOTH) != MAY_ONLY]
            active_may = [nh['prim'] for nh in ov_npth
                          if nh['lo'] <= seg_start <= nh['hi'] and nh.get('kind', BOTH) != MUST_ONLY]
            seg_end = seg_start
            while seg_end + 1 <= h['hi']:
                nm_nxt = [nh['prim'] for nh in ov_npth
                          if nh['lo'] <= seg_end + 1 <= nh['hi'] and nh.get('kind', BOTH) != MAY_ONLY]
                ny_nxt = [nh['prim'] for nh in ov_npth
                          if nh['lo'] <= seg_end + 1 <= nh['hi'] and nh.get('kind', BOTH) != MUST_ONLY]
                if nm_nxt != active_must or ny_nxt != active_may:
                    break
                seg_end += 1
            if not active_must and not active_may:
                atoms.append({'barrel': True, 'lo': seg_start, 'hi': seg_end, 'prim': h['prim'],
                              'bb': h['bb'], 'kind': BOTH, 'src': None})
            elif active_must == active_may:
                wall_pcs = subtract_local_clears([(h['prim'], h['bb'], BOTH)], core_clear + active_must)
                for wp_prim, wp_bb, wp_kind in wall_pcs:
                    atoms.append({'barrel': True, 'lo': seg_start, 'hi': seg_end, 'prim': wp_prim,
                                  'bb': wp_bb, 'kind': wp_kind, 'src': None})
            else:
                for wp_prim, wp_bb, _ in subtract_local_clears([(h['prim'], h['bb'], MUST_ONLY)], core_clear + active_must):
                    atoms.append({'barrel': True, 'lo': seg_start, 'hi': seg_end, 'prim': wp_prim,
                                  'bb': wp_bb, 'kind': MUST_ONLY, 'src': None})
                for wp_prim, wp_bb, _ in subtract_local_clears([(h['prim'], h['bb'], MAY_ONLY)], core_clear + active_may):
                    atoms.append({'barrel': True, 'lo': seg_start, 'hi': seg_end, 'prim': wp_prim,
                                  'bb': wp_bb, 'kind': MAY_ONLY, 'src': None})
            seg_start = seg_end + 1
    n = len(atoms)
    cands = []
    for l in board['layers']:
        lid = l['index']
        idx = [i for i in range(n) if (atoms[i]['lo'] <= lid <= atoms[i]['hi'] if atoms[i]['barrel'] else atoms[i]['lo'] == lid)]
        sweep_boxes(idx, atoms, lambda i, j: cands.append((i, j) if i < j else (j, i))
                    if not (atoms[i]['barrel'] and atoms[j]['barrel']) else None)
    bar_idx = list(range(first_barrel, n))
    sweep_boxes(bar_idx, atoms, lambda i, j: cands.append((i, j) if i < j else (j, i))
                if compat_atoms(atoms[i], atoms[j]) else None)

    # 先按同源对象优先排序，让复合孔径宏（如 RoundRect 9 子块）一步并入同一连通类，跳过冗余同网求交
    cands.sort(key=lambda ij: (0 if atoms[ij[0]]['src'] is not None and atoms[ij[0]]['src'] == atoms[ij[1]]['src'] else 1, ij[0], ij[1]))

    uf_must = UnionFind(n)
    uf_may = UnionFind(n)
    adj_must = [[] for _ in range(n)]
    touch = []
    marginal = []
    apart = 0
    seen_pairs = set()

    for i, j in cands:
        if (i, j) in seen_pairs:
            continue
        seen_pairs.add((i, j))
        ai, aj = atoms[i], atoms[j]
        ki, kj = ai['kind'], aj['kind']
        if (ki == MUST_ONLY and kj == MAY_ONLY) or (ki == MAY_ONLY and kj == MUST_ONLY):
            continue
        # 若两精确原子在 MUST 与 MAY 中均已通过已验真的路径连通，无论直接相交与否均不改变连通类或 closed_ok（Lean: tree_sound + closed_sound）
        if ki == BOTH and kj == BOTH and uf_must.find(i) == uf_must.find(j) and uf_may.find(i) == uf_may.find(j):
            continue
        rel, payload = relate_prims(ai['prim'], aj['prim'], ai['bb'], aj['bb'])
        if rel == 'touch':
            touch.append((i, j, payload))
            if ki != MAY_ONLY and kj != MAY_ONLY and uf_must.union(i, j):
                adj_must[i].append((j, payload))
                adj_must[j].append((i, payload))
            if ki != MUST_ONLY and kj != MUST_ONLY:
                uf_may.union(i, j)
        elif rel == 'apart':
            apart += 1
        else:
            marginal.append((i, j))
            if ki != MUST_ONLY and kj != MUST_ONLY:
                uf_may.union(i, j)

    lab_must = [uf_must.find(i) for i in range(n)]
    par = list(range(n))
    dep = [0] * n
    wit = [(0, 0)] * n
    roots = [i for i in range(n) if lab_must[i] == i]
    visited = [lab_must[i] == i for i in range(n)]
    q = deque(roots)
    while q:
        u = q.popleft()
        for v, wp in adj_must[u]:
            if not visited[v]:
                visited[v] = True
                par[v] = u
                dep[v] = dep[u] + 1
                wit[v] = wp
                q.append(v)

    lab_may = [uf_may.find(i) for i in range(n)]
    marginal = [(i, j) for i, j in marginal
                if not (atoms[i]['kind'] != MAY_ONLY and atoms[j]['kind'] != MAY_ONLY and lab_must[i] == lab_must[j])]
    exact = (not marginal) and all(a['kind'] == BOTH for a in atoms)
    return {
        'atoms': atoms,
        'touch': touch,
        'marginal': marginal,
        'apart': apart,
        'pairs': len(seen_pairs),
        'must': {'lab': lab_must, 'par': par, 'dep': dep, 'wit': wit},
        'may': lab_may,
        'exact': exact,
    }


def edge_wit_ok(atoms, i, j, wp):
    if not (0 <= i < len(atoms) and 0 <= j < len(atoms)):
        return False
    return compat_atoms(atoms[i], atoms[j]) and check_wit(atoms[i]['prim'], atoms[j]['prim'], wp[0], wp[1])


def tree_ok(atoms, forest):
    n = len(atoms)
    lab, par, dep, wit = forest['lab'], forest['par'], forest['dep'], forest['wit']
    if not (len(lab) == len(par) == len(dep) == len(wit) == n):
        return False
    for i in range(n):
        p = par[i]
        if p == i:
            if lab[i] != i:
                return False
        else:
            if not (0 <= p < n and dep[p] < dep[i] and lab[p] == lab[i] and edge_wit_ok(atoms, i, p, wit[i])):
                return False
    return True


def check_short_chain(atoms, start_node, end_node, net_a, net_b, hops):
    if net_a == net_b:
        return False
    at = start_node
    for nxt, wp in hops:
        if not edge_wit_ok(atoms, at, nxt, wp):
            return False
        at = nxt
    return at == end_node


# ================================================================ 5. 网表解析（X2 / KiCad .net / 行格式 / IPC-D-356A）与同构裁决

def parse_netlist_text(text):
    """解析 KiCad `(nets ...)` 网表或 `NET: R1.1 C2.2` 文本网表。"""
    nets = []
    by_name = {}
    pin_net = {}

    def intern(n_str):
        if n_str not in by_name:
            by_name[n_str] = len(nets)
            nets.append(n_str)
        return by_name[n_str]

    def quoted(s, key):
        pos = s.find(key)
        if pos < 0:
            return None
        r = s[pos + len(key):].lstrip()
        if r.startswith('"'):
            end = 1
            out_ch = []
            esc = False
            while end < len(r):
                ch = r[end]
                if esc:
                    out_ch.append(ch)
                    esc = False
                elif ch == '\\':
                    esc = True
                elif ch == '"':
                    return ''.join(out_ch)
                else:
                    out_ch.append(ch)
                end += 1
            return None
        m = re.match(r'([^\s)]+)', r)
        return m.group(1) if m else None

    start = text.find('(nets')
    if start >= 0:
        flat = []
        quote = esc = gap = False
        for ch in text[start:]:
            if quote:
                flat.append(ch)
                if esc:
                    esc = False
                elif ch == '\\':
                    esc = True
                elif ch == '"':
                    quote = False
                continue
            if ch.isspace():
                gap = True
                continue
            if gap and ch != ')':
                flat.append(' ')
            gap = False
            if ch == '"':
                quote = True
            flat.append(ch)
        flat_s = ''.join(flat)
        for chunk in flat_s.split('(net ')[1:]:
            nm = quoted(chunk, '(name ')
            if not nm or nm.upper() in ('N/C', 'UNCONNECTED') or nm.lower().startswith('unconnected-'):
                continue
            nid = intern(nm)
            for node_s in chunk.split('(node ')[1:]:
                ref = quoted(node_s, '(ref ')
                pin = quoted(node_s, '(pin ')
                if ref and pin:
                    pin_net[(ref, pin)] = nid
        return {'nets': nets, 'pin_net': pin_net}

    for raw in text.splitlines():
        ln = raw.split('#', 1)[0].strip()
        if ':' not in ln:
            continue
        nm, pins = ln.split(':', 1)
        nm = nm.strip()
        if not nm:
            continue
        nid = intern(nm)
        for tok in pins.split():
            if '.' in tok:
                ref, pin = tok.rsplit('.', 1)
                pin_net[(ref, pin)] = nid
    return {'nets': nets, 'pin_net': pin_net}


def netlist_from_x2(board):
    nets = []
    by_name = {}
    pin_net = {}
    for l in board['layers']:
        for o in l['objs']:
            part, pin, net = o['part'], o['pin'], o['net']
            if not part or not pin or not net or net.upper() == 'N/C' or net.lower().startswith('unconnected-'):
                continue
            if net not in by_name:
                by_name[net] = len(nets)
                nets.append(net)
            pin_net[(part, pin)] = by_name[net]
    return {'nets': nets, 'pin_net': pin_net}


def parse_d356(text, problems=None):
    """解析 IPC-D-356A 测试点文件，每条有效元件焊盘独立作为坐标锚点（免疫 6 字符位号截断，支持 P NNAME 长网名别名）。
    IPC-D-356A 单位规范：
    - CUST / CUST 0 / CUST 2 => 英制 0.0001 in = 0.1 mil = 2540 nm
    - CUST 1 / SI / MM       => 公制 0.001 mm = 1 um = 1000 nm
    """
    scale_nm = 2540  # 默认 CUST 0 = 0.1 mil = 2540 nm
    aliases = {}
    records = []
    for raw in text.splitlines():
        if not raw.strip():
            continue
        if raw.startswith('999'):
            break
        if raw.startswith('P'):
            m_u = re.match(r'^P\s+UNITS\s+(\S+)(?:\s+(\S+))?\s*$', raw.strip(), re.I)
            if m_u:
                u_kind = m_u.group(1).upper()
                u_sub = (m_u.group(2) or '').upper()
                if u_kind in ('SI', 'MM') and u_sub in ('', '0', '1'):
                    scale_nm = 1000
                elif u_kind == 'CUST' and u_sub == '1':
                    scale_nm = 1000
                elif u_kind in ('CUST', 'INCH', 'IN') and u_sub in ('', '0', '2'):
                    scale_nm = 2540
                elif problems is not None:
                    problems.append(f'IPC-D-356 含未识别的 UNITS 单位声明: {raw.strip()}')
            elif re.search(r'\bUNITS\b', raw, re.I) and problems is not None:
                problems.append(f'IPC-D-356 含非法格式的 UNITS 声明: {raw.strip()}')
            m_nn = re.match(r'^P\s+(NNAME\d+)\s+(\S.*)$', raw)
            if m_nn:
                aliases[m_nn.group(1).strip()] = m_nn.group(2).strip()
            continue
        if len(raw) < 42 or raw[:3] not in ('317', '327'):
            continue
        op = raw[:3]
        raw_net = raw[3:17].strip()
        net = aliases.get(raw_net, raw_net)
        is_nc = is_nc_net_name(net)
        ref = raw[20:26].strip()
        if not ref or ref.upper() == 'VIA':
            continue
        pin = raw[26:31].strip().lstrip('-')
        tail = raw[31:]
        m_xy = re.search(r'([PU\s])A(\d\d)X([+-]?\d+)Y([+-]?\d+)', tail)
        if not m_xy:
            continue
        if m_xy.group(1) == 'U':
            continue
        access = int(m_xy.group(2))  # 0 = 通孔全层，1..N = 指定铜层编号
        x_nm = int(m_xy.group(3)) * scale_nm
        y_nm = int(m_xy.group(4)) * scale_nm
        records.append({
            'op': op,
            'net': net,
            'is_nc': is_nc,
            'ref': ref,
            'pin': pin or '?',
            'access': access,
            'x_nm': x_nm,
            'y_nm': y_nm,
            'tol_nm': scale_nm,
        })
    return records


def anchor_d356_pads(board, ext, d356_records, override_sch=None):
    """用 IPC-D-356A 物理焊盘坐标锚定无 X2 光绘中的原子（分别匹配 MUST 与 MAY 图，支持多同位号截断焊盘与通孔镀桶校验）。"""
    atoms = ext['atoms']
    layers_idx = [l['index'] for l in board['layers']]
    top_l, bot_l = layers_idx[0], layers_idx[-1]

    nets = list(override_sch['nets']) if override_sch else []
    by_name = {nm: i for i, nm in enumerate(nets)}
    nc_net_ids = set()

    def intern(nm, is_nc=False):
        if nm not in by_name:
            by_name[nm] = len(nets)
            nets.append(nm)
        nid_out = by_name[nm]
        if is_nc:
            nc_net_ids.add(nid_out)
        return nid_out

    CELL = 1_000_000
    barrels_with_direct_must_cu = set()
    for ui, vj, _ in ext['touch']:
        if atoms[ui]['kind'] != MAY_ONLY and atoms[vj]['kind'] != MAY_ONLY:
            if atoms[ui]['barrel'] and not atoms[vj]['barrel']:
                barrels_with_direct_must_cu.add(ui)
            elif atoms[vj]['barrel'] and not atoms[ui]['barrel']:
                barrels_with_direct_must_cu.add(vj)
    grid_must = {}
    grid_may = {}
    for idx, a in enumerate(atoms):
        bb = a['bb']
        ls = ['barrel'] if a['barrel'] else [a['lo']]
        for lk in ls:
            for gx in range(bb[0] // CELL, bb[2] // CELL + 1):
                for gy in range(bb[1] // CELL, bb[3] // CELL + 1):
                    if a['kind'] != MAY_ONLY:
                        grid_must.setdefault((lk, gx, gy), []).append(idx)
                    if a['kind'] != MUST_ONLY:
                        grid_may.setdefault((lk, gx, gy), []).append(idx)

    def find_covering(grid, layer_key, px, py, tol):
        probe_pts = [(px, py), (px - tol, py), (px + tol, py), (px, py - tol), (px, py + tol)]
        for qx, qy in probe_pts:
            cand = grid.get((layer_key, qx // CELL, qy // CELL), ())
            hits = [i for i in cand if prim_covers(atoms[i]['prim'], qx, qy)]
            if hits:
                return hits[0]
        return None

    def find_centered_barrel(px, py, tol):
        spine_d = 2 * max(tol, 25_400)
        for gx in ((px - spine_d) // CELL, px // CELL, (px + spine_d) // CELL):
            for gy in ((py - spine_d) // CELL, py // CELL, (py + spine_d) // CELL):
                for i in grid_must.get(('barrel', gx, gy), ()):
                    ai = atoms[i]
                    if not (ai['lo'] <= top_l and ai['hi'] >= bot_l):
                        continue
                    bp = ai['prim']
                    if bp[0] == CAP and cap_cov(bp[1], bp[2], bp[3], bp[4], spine_d, px, py):
                        return i
        return None

    pads = []
    nc_pads = []
    missing = []
    unlisted = []
    eroded = []
    used_labels = set()
    covered_sch_pins = set()
    trunc_map = {}
    if override_sch is not None:
        if not override_sch['pin_net']:
            missing.append('--netlist:空的原理图网表')
        for (sr, sp), snid in override_sch['pin_net'].items():
            trunc_map.setdefault((sr[:6], sp[:4]), []).append((sr, sp, snid))

    for k, rec in enumerate(d356_records):
        ref, pin, net_name = rec['ref'], rec['pin'], rec['net']
        rec_is_nc = rec.get('is_nc', False)
        pad_is_nc = False
        if override_sch is not None:
            exact = override_sch['pin_net'].get((ref, pin))
            if exact is not None:
                nid = exact
                covered_sch_pins.add((ref, pin))
            else:
                cands_sch = trunc_map.get((ref[:6], pin[:4]), [])
                if not cands_sch:
                    if rec_is_nc:
                        nid = intern(f'NC({ref}.{pin})', is_nc=True)
                        pad_is_nc = True
                    else:
                        unlisted.append(f'{ref}.{pin}')
                        continue
                elif len(cands_sch) == 1:
                    sr, sp, nid = cands_sch[0]
                    covered_sch_pins.add((sr, sp))
                else:
                    by_net_match = [(sr, sp, snid) for sr, sp, snid in cands_sch
                                    if override_sch['nets'][snid] == net_name and (sr, sp) not in covered_sch_pins]
                    if len(by_net_match) == 1:
                        sr, sp, nid = by_net_match[0]
                        covered_sch_pins.add((sr, sp))
                    elif len({snid for _, _, snid in cands_sch}) == 1:
                        nid = cands_sch[0][2]
                        for sr, sp, _ in cands_sch:
                            if (sr, sp) not in covered_sch_pins:
                                covered_sch_pins.add((sr, sp))
                                break
                    elif rec_is_nc:
                        nid = intern(f'NC({ref}.{pin})', is_nc=True)
                        pad_is_nc = True
                    else:
                        eroded.append(f'{ref}.{pin}（IPC-D-356 6 字符位号截断，无法唯一对齐 --netlist 长位号）')
                        continue
        else:
            if rec_is_nc:
                nid = intern(f'NC({ref}.{pin})', is_nc=True)
                pad_is_nc = True
            else:
                nid = intern(net_name)
        target_list = nc_pads if pad_is_nc else pads
        px, py, tol = rec['x_nm'], rec['y_nm'], rec['tol_nm']
        label = f"{ref}.{pin}@({px / 1e6:.3f},{py / 1e6:.3f})"
        if label in used_labels:
            label = f"{label}#{k}"
        used_labels.add(label)
        if rec['access'] == 0:
            b_hit = find_centered_barrel(px, py, tol)
            if b_hit is not None:
                if b_hit in barrels_with_direct_must_cu:
                    target_list.append({'node': b_hit, 'name': label, 'net': nid})
                else:
                    if not pad_is_nc:
                        eroded.append(f'{label}（镀铜孔周围无直接存活焊盘铜环）')
                    target_list.append({'node': b_hit, 'name': label, 'net': nid})
            else:
                tm = find_covering(grid_must, top_l, px, py, tol)
                bm = find_covering(grid_must, bot_l, px, py, tol)
                ty = find_covering(grid_may, top_l, px, py, tol)
                by = find_covering(grid_may, bot_l, px, py, tol)
                if ty is not None and by is not None:
                    if tm is not None:
                        target_list.append({'node': tm, 'name': label + '[Top]', 'net': nid})
                    elif not pad_is_nc:
                        eroded.append(label + '[Top]')
                    if ty != tm:
                        target_list.append({'node': ty, 'name': label + '[Top]', 'net': nid})
                    if bm is not None:
                        target_list.append({'node': bm, 'name': label + '[Bot]', 'net': nid})
                    elif not pad_is_nc:
                        eroded.append(label + '[Bot]')
                    if by != bm:
                        target_list.append({'node': by, 'name': label + '[Bot]', 'net': nid})
                elif not pad_is_nc:
                    missing.append(label)
        else:
            if rec['access'] in layers_idx:
                target_l = rec['access']
            elif 1 <= rec['access'] <= len(layers_idx):
                target_l = layers_idx[rec['access'] - 1]
            else:
                if not pad_is_nc:
                    missing.append(f"{label}[铜层A{rec['access']:02d}缺失]")
                continue
            hm = find_covering(grid_must, target_l, px, py, tol)
            hy = find_covering(grid_may, target_l, px, py, tol)
            if hm is None and hy is None:
                if not pad_is_nc:
                    missing.append(label)
            else:
                if hm is not None:
                    target_list.append({'node': hm, 'name': label, 'net': nid})
                elif not pad_is_nc:
                    eroded.append(label)
                if hy is not None and hy != hm:
                    target_list.append({'node': hy, 'name': label, 'net': nid})

    if override_sch is not None:
        for sr, sp in sorted(override_sch['pin_net']):
            if (sr, sp) not in covered_sch_pins:
                missing.append(f'{sr}.{sp}')

    return {'nets': nets, 'nc_net_ids': nc_net_ids}, pads, nc_pads, sorted(set(missing)), sorted(set(unlisted)), eroded


def detect_net_ties(board, ext, sch):
    """局部跳线/Net-Tie 合并：仅当同一器件自身的无引脚蚀刻铜（TO.C 且无 TO.P）在器件内部连起该器件焊盘时合并（Lean: a_tie_joins_only_its_own_pads）。"""
    atoms = ext['atoms']

    def own_obj(i):
        a = atoms[i]
        if a['src'] is None or a['kind'] == MAY_ONLY:
            return None
        li, oi = a['src']
        o = board['layers'][li]['objs'][oi]
        return o if o['part'] else None

    uf_body = UnionFind(len(atoms))
    for i, j, _ in ext['touch']:
        oi, oj = own_obj(i), own_obj(j)
        if oi and oj and oi['part'] == oj['part'] and not oi['pin'] and not oj['pin']:
            uf_body.union(i, j)

    by_root = {}
    for i, j, _ in ext['touch']:
        oi, oj = own_obj(i), own_obj(j)
        if not (oi and oj and oi['part'] == oj['part']):
            continue
        if not oi['pin'] and oj['pin']:
            by_root.setdefault(uf_body.find(i), []).append(oj)
        elif oi['pin'] and not oj['pin']:
            by_root.setdefault(uf_body.find(j), []).append(oi)

    if not by_root:
        return sch, []

    nets = list(sch['nets'])
    pin_net = dict(sch['pin_net'])
    remap = list(range(len(nets)))
    ties = []
    for group in by_root.values():
        part = group[0]['part']
        g_nets = sorted({remap[pin_net[(o['part'], o['pin'])]]
                         for o in group if (o['part'], o['pin']) in pin_net})
        for extra in g_nets[1:]:
            ka, kb = remap[g_nets[0]], remap[extra]
            if ka == kb:
                continue
            ties.append(f'{nets[ka]} = {nets[kb]} ({part})')
            keep, gone = min(ka, kb), max(ka, kb)
            for idx in range(len(remap)):
                if remap[idx] == gone:
                    remap[idx] = keep
            for k_pin in list(pin_net):
                if pin_net[k_pin] == gone:
                    pin_net[k_pin] = keep
            nets[keep] = f'{nets[keep]} = {nets[gone]}'
    return {'nets': nets, 'pin_net': pin_net}, ties


def approx_gap_nm(a, b):
    bba, bbb = a['bb'], b['bb']
    dx = max(0, bba[0] - bbb[2], bbb[0] - bba[2])
    dy = max(0, bba[1] - bbb[3], bbb[1] - bba[3])
    mx = (max(bba[0], bbb[0]) + min(bba[2], bbb[2])) // 2
    my = (max(bba[1], bbb[1]) + min(bba[3], bbb[3])) // 2
    return math.hypot(dx, dy), (mx, my)


def verify_isomorphism(board, ext, sch=None, d356_records=None, run_audit=None):
    atoms = ext['atoms']
    n = len(atoms)
    ties = []
    eroded_pads = []
    if d356_records is not None:
        sch_eff, pads, nc_pads, missing, unlisted, eroded_pads = anchor_d356_pads(board, ext, d356_records, override_sch=sch)
    else:
        base_sch = sch if sch is not None else netlist_from_x2(board)
        sch_eff, ties = detect_net_ties(board, ext, base_sch)
        nets_list = list(sch_eff['nets'])
        nc_by_pin = {}
        pads, nc_pads, seen_any, seen_must, unlisted_set = [], [], set(), set(), set()
        for i, a in enumerate(atoms):
            if a['src'] is None:
                continue
            li, oi = a['src']
            o = board['layers'][li]['objs'][oi]
            if not o['part'] or not o['pin']:
                continue
            key = (o['part'], o['pin'])
            if key in sch_eff['pin_net']:
                seen_any.add(key)
                if a['kind'] != MAY_ONLY:
                    seen_must.add(key)
                pads.append({'node': i, 'name': f'{o["part"]}.{o["pin"]}', 'net': sch_eff['pin_net'][key]})
            elif not is_nc_net_name(o['net']):
                unlisted_set.add(f'{o["part"]}.{o["pin"]}')
            else:
                nc_nid = nc_by_pin.get(key)
                if nc_nid is None:
                    nc_nid = len(nets_list)
                    nets_list.append(f'NC({o["part"]}.{o["pin"]})')
                    nc_by_pin[key] = nc_nid
                nc_pads.append({'node': i, 'name': f'{o["part"]}.{o["pin"]}', 'net': nc_nid})
        sch_eff = {'nets': nets_list, 'pin_net': sch_eff['pin_net'], 'nc_net_ids': set(nc_by_pin.values())}
        missing = sorted(f'{r}.{p}' for (r, p) in sch_eff['pin_net'] if (r, p) not in seen_any)
        if sch is not None and not sch['pin_net']:
            missing.append('--netlist:空的原理图网表')
        eroded_pads = sorted(f'{r}.{p}' for (r, p) in seen_any if (r, p) not in seen_must)
        unlisted = sorted(unlisted_set)

    all_pads = pads + nc_pads
    forest_ok = tree_ok(atoms, ext['must'])
    notes = list(board['notes'])

    if not pads:
        return {
            'verdict': 'FAILED',
            'reason': '未匹配到任何焊盘（无 X2 TO.P 焊盘属性且未传有效 --d356 测试点文件，拒绝空包假通过）',
            'shorts': [], 'opens': [], 'undecided': [], 'missing': missing, 'unlisted': unlisted,
            'ties': ties, 'atoms': sum(1 for a in atoms if not a['barrel']),
            'barrels': sum(1 for h in board['holes'] if h['plated']),
            'pads': 0, 'nets_expected': len({nid for nid in range(len(sch_eff['nets'])) if nid not in sch_eff.get('nc_net_ids', ())}), 'nets_copper': 0,
            'forest_ok': forest_ok, 'audited': None, 'exact': ext['exact'], 'notes': notes,
        }

    def layer_name(idx):
        a = atoms[idx]
        if a['src'] is not None:
            return board['layers'][a['src'][0]]['name']
        return f'barrel L{a["lo"]}-L{a["hi"]}'

    must_lab = ext['must']['lab']
    may_lab = ext['may']
    shorts, opens = [], []
    undecided = list(board.get('incomplete', []))
    for ep in eroded_pads:
        undecided.append(f'焊盘 {ep}: 铜皮被非镀铜钻孔或负片挖空，无法确认保留有效焊盘')

    # 1) SHORT：同一 MUST 连通类中出现两个不同期望网络的焊盘（含孤立 NC/空网引脚），回溯并核验精确见证路径
    by_must = {}
    for p in all_pads:
        if atoms[p['node']]['kind'] != MAY_ONLY:
            by_must.setdefault(must_lab[p['node']], []).append(p)

    adj_full = None
    shorted_net_pairs = set()
    for cls_id in sorted(by_must):
        ps = by_must[cls_id]
        first = ps[0]
        seen_nets = {first['net']}
        for q in ps[1:]:
            if q['net'] in seen_nets:
                continue
            seen_nets.add(q['net'])
            shorted_net_pairs.add((min(first['net'], q['net']), max(first['net'], q['net'])))
            if adj_full is None:
                adj_full = [[] for _ in range(n)]
                for ui, vj, wp in ext['touch']:
                    if atoms[ui]['kind'] != MAY_ONLY and atoms[vj]['kind'] != MAY_ONLY:
                        adj_full[ui].append((vj, wp))
                        adj_full[vj].append((ui, wp))
            prev = {}
            bfs = deque([first['node']])
            while bfs:
                u = bfs.popleft()
                if u == q['node']:
                    break
                for v, wp in adj_full[u]:
                    if v != first['node'] and v not in prev:
                        prev[v] = (u, wp)
                        bfs.append(v)
            hops = []
            cur = q['node']
            while cur != first['node'] and cur in prev:
                pu, wp = prev[cur]
                hops.append((cur, wp))
                cur = pu
            hops.reverse()
            checked = check_short_chain(atoms, first['node'], q['node'], first['net'], q['net'], hops)
            shorts.append({
                'a': first['name'],
                'b': q['name'],
                'net_a': sch_eff['nets'][first['net']],
                'net_b': sch_eff['nets'][q['net']],
                'checked': checked,
                'witness_mm': [round(hops[0][1][0] / 1e6, 6), round(hops[0][1][1] / 1e6, 6)] if hops else None,
                'hops': [
                    {
                        'node': h_idx,
                        'layer': layer_name(h_idx),
                        'at_nm': [wp[0], wp[1]],
                        'at_mm': [round(wp[0] / 1e6, 6), round(wp[1] / 1e6, 6)],
                    }
                    for h_idx, wp in hops
                ],
            })

    # 2) 按物理引脚聚合 MUST / MAY 连通类，判定确定断路（MAY 无公共分量）与边界疑似断路（MAY 连通但 MUST 无公共分量）
    pins_by_net = {}
    pin_must_labs = {}
    pin_may_labs = {}
    pin_rep_may_node = {}
    for p in pads:
        nm_pin = p['name']
        pins_by_net.setdefault(p['net'], set()).add(nm_pin)
        if atoms[p['node']]['kind'] != MAY_ONLY:
            pin_must_labs.setdefault(nm_pin, set()).add(must_lab[p['node']])
        if atoms[p['node']]['kind'] != MUST_ONLY:
            pin_may_labs.setdefault(nm_pin, set()).add(may_lab[p['node']])
            pin_rep_may_node.setdefault(nm_pin, p['node'])

    for nid in sorted(pins_by_net):
        pin_names = sorted(pins_by_net[nid])
        if len(pin_names) < 2:
            continue
        may_sets = [pin_may_labs.get(pn, set()) for pn in pin_names]
        common_may = set.intersection(*may_sets) if all(may_sets) else set()
        if not common_may:
            # 找出两个不相交 MAY 分量的代表焊盘报 OPEN
            p0 = pin_names[0]
            s0 = pin_may_labs.get(p0, set())
            p1 = next((pn for pn in pin_names[1:] if s0.isdisjoint(pin_may_labs.get(pn, set()))), pin_names[1])
            all_isl = {lb for s in may_sets for lb in s}
            l0 = next(iter(s0)) if s0 else None
            l1 = next(iter(pin_may_labs.get(p1, set()))) if pin_may_labs.get(p1) else None
            best = None
            if l0 is not None and l1 is not None:
                ia = [i for i in range(n) if atoms[i]['kind'] != MUST_ONLY and may_lab[i] == l0]
                ib = [i for i in range(n) if atoms[i]['kind'] != MUST_ONLY and may_lab[i] == l1]
                if len(ia) * len(ib) <= 500_000:
                    for ui in ia:
                        for vj in ib:
                            if not compat_atoms(atoms[ui], atoms[vj]):
                                continue
                            g_nm, gpt = approx_gap_nm(atoms[ui], atoms[vj])
                            if best is None or g_nm < best[0]:
                                best = (g_nm, gpt)
            opens.append({
                'net': sch_eff['nets'][nid],
                'a': p0,
                'b': p1,
                'islands': max(2, len(all_isl)),
                'gap_mm': round(best[0] / 1e6, 6) if best else None,
                'near_mm': [round(best[1][0] / 1e6, 6), round(best[1][1] / 1e6, 6)] if best else None,
            })
        else:
            must_sets = [pin_must_labs.get(pn, set()) for pn in pin_names]
            common_must = set.intersection(*must_sets) if all(must_sets) else set()
            if not common_must:
                undecided.append(f'网络 {sch_eff["nets"][nid]}: 圆弧弓高/非镀孔/负片圆笔画边界内疑似断路，无法证明可靠导通')

    # 3) 异网 MAY 接触检查（含圆弧外扩带、负片缩减带、亚纳米 marginal 对及孤立 NC 引脚）：任何异网在 MAY 中同组而未确认 MUST 短路即判 UNDECIDED
    by_may = {}
    for p in all_pads:
        if atoms[p['node']]['kind'] != MUST_ONLY:
            by_may.setdefault(may_lab[p['node']], []).append(p)
    seen_uncertain_pairs = set()
    for cls_id in sorted(by_may):
        ps = by_may[cls_id]
        f0 = ps[0]
        for q in ps[1:]:
            if q['net'] == f0['net']:
                continue
            pair = (min(f0['net'], q['net']), max(f0['net'], q['net']))
            if pair in shorted_net_pairs or pair in seen_uncertain_pairs:
                continue
            seen_uncertain_pairs.add(pair)
            undecided.append(
                f'网络 {sch_eff["nets"][f0["net"]]} ({f0["name"]}) 与 '
                f'{sch_eff["nets"][q["net"]]} ({q["name"]}) 在圆弧误差带或亚纳米边界内疑似短接'
            )

    # 4) 二次全对闭包审计（精确图审计 MUST，带上下界包络图审计 MAY，对齐 iso_verify.rs Extraction::audit）
    do_audit = (ext['exact'] and n <= AUDIT_MAX) if run_audit is None else bool(run_audit)
    audited = None
    if do_audit:
        ok_cl = forest_ok
        if ok_cl:
            if ext['exact']:
                audit_idx = list(range(n))
                audit_lab = must_lab
            else:
                audit_idx = [i for i in range(n) if atoms[i]['kind'] != MUST_ONLY]
                audit_lab = may_lab
            m_a = len(audit_idx)
            for ii in range(m_a):
                i = audit_idx[ii]
                for jj in range(ii + 1, m_a):
                    j = audit_idx[jj]
                    if audit_lab[i] == audit_lab[j] or not compat_atoms(atoms[i], atoms[j]):
                        continue
                    rel, _ = relate_prims(atoms[i]['prim'], atoms[j]['prim'], atoms[i]['bb'], atoms[j]['bb'])
                    if rel != 'apart':
                        ok_cl = False
                        break
                if not ok_cl:
                    break
        audited = ok_cl

    # 夹逼双射同构判定：MUST ⊆ TrueCopper ⊆ MAY 下，同网在 MUST 存在公共连通分量、异网在 MAY 完全分离且无未登记焊盘 => TrueCopper 与网表严格同构
    iso_ok = not shorts and not opens and not missing and not unlisted and not undecided and not board['problems']

    failed = bool(shorts or opens or missing or unlisted or board['problems'])
    if failed:
        verdict = 'FAILED'
    elif iso_ok and forest_ok and audited is not False and all(s['checked'] for s in shorts):
        verdict = 'CERTIFIED'
    else:
        verdict = 'INCONCLUSIVE'

    copper_net_classes = set()
    for p in pads:
        if atoms[p['node']]['kind'] != MAY_ONLY:
            copper_net_classes.add(must_lab[p['node']])

    return {
        'verdict': verdict,
        'problems': board['problems'],
        'shorts': shorts,
        'opens': opens,
        'undecided': undecided,
        'missing': missing,
        'unlisted': unlisted,
        'ties': ties,
        'atoms': sum(1 for a in atoms if not a['barrel']),
        'barrels': sum(1 for h in board['holes'] if h['plated']),
        'pairs': ext['pairs'],
        'touch': len(ext['touch']),
        'apart': ext['apart'],
        'marginal': len(ext['marginal']),
        'pads': len({p['name'] for p in pads}),
        'nets_expected': len({p['net'] for p in pads}),
        'nets_copper': len(copper_net_classes),
        'exact': ext['exact'],
        'forest_ok': forest_ok,
        'audited': audited,
        'off_grid_coords': board['off_grid'],
        'notes': notes,
    }


def format_report(rep):
    lines = [
        f"{rep['verdict']}: {len(rep['shorts'])} 短路, {len(rep['opens'])} 断路, "
        f"{len(rep['missing'])} 缺焊盘, {len(rep.get('unlisted', ()))} 未列焊盘, {len(rep['undecided'])} 未决 · "
        f"{rep['atoms']} 铜原子 + {rep['barrels']} 镀铜孔桶, {rep['pads']} 焊盘 / "
        f"{rep['nets_expected']} 期望网 ({rep['nets_copper']} 铜连通类)"
        + (' · 已全对闭包审计' if rep.get('audited') else '')
    ]
    if rep.get('reason'):
        lines.append(f"  原因: {rep['reason']}")
    for pr in rep.get('problems', []):
        lines.append(f"  错误: {pr}")
    for s in rep['shorts'][:12]:
        w = f" @ ({s['witness_mm'][0]:.4f}, {s['witness_mm'][1]:.4f}) mm" if s['witness_mm'] else ''
        chk = '核验通过' if s['checked'] else '路径核验失败'
        lines.append(f"  SHORT {s['a']} [{s['net_a']}] -- {s['b']} [{s['net_b']}]{w} ({chk})")
    for o in rep['opens'][:12]:
        near = f", 最近缺口 {o['gap_mm']:.4f} mm @ ({o['near_mm'][0]:.4f}, {o['near_mm'][1]:.4f}) mm" if o['near_mm'] else ''
        lines.append(f"  OPEN  网络 {o['net']}: {o['a']} | {o['b']} ({o['islands']} 个孤岛{near})")
    for u in rep['undecided'][:8]:
        lines.append(f"  UNDECIDED {u}")
    for t in rep['ties']:
        lines.append(f"  TIE   {t}")
    if rep['missing']:
        lines.append(f"  MISSING ({len(rep['missing'])}): {' '.join(rep['missing'][:10])}")
    if rep.get('unlisted'):
        lines.append(f"  UNLISTED ({len(rep['unlisted'])}): {' '.join(rep['unlisted'][:10])}")
    for nt in rep.get('notes', [])[:6]:
        lines.append(f"  提示: {nt}")
    return '\n'.join(lines)


def check_gerber_iso(src, netlist_path=None, d356_path=None, audit=None):
    board = load_board(src)
    if board['problems']:
        return {
            'verdict': 'FAILED', 'problems': board['problems'],
            'shorts': [], 'opens': [], 'undecided': [], 'missing': [], 'unlisted': [],
            'ties': [], 'atoms': 0, 'barrels': 0, 'pads': 0, 'nets_expected': 0,
            'nets_copper': 0, 'forest_ok': True, 'audited': None, 'exact': True, 'notes': board['notes'],
        }
    ext = extract_connectivity(board)
    sch = parse_netlist_text(F.text_of(Path(netlist_path).read_bytes())) if netlist_path else None
    d356_probs = []
    d356 = parse_d356(F.text_of(Path(d356_path).read_bytes()), problems=d356_probs) if d356_path else None
    if d356_probs:
        board['problems'].extend(d356_probs)
        return {
            'verdict': 'FAILED', 'problems': board['problems'],
            'shorts': [], 'opens': [], 'undecided': [], 'missing': [], 'unlisted': [],
            'ties': [], 'atoms': 0, 'barrels': 0, 'pads': 0, 'nets_expected': 0,
            'nets_copper': 0, 'forest_ok': True, 'audited': None, 'exact': True, 'notes': board['notes'],
        }
    return verify_isomorphism(board, ext, sch=sch, d356_records=d356, run_audit=audit)


def main():
    ap = argparse.ArgumentParser(description='校验 Gerber + Excellon 钻孔与网表的精确几何连通同构性')
    ap.add_argument('src', help='Gerber 目录或 .zip 压缩包')
    ap.add_argument('--netlist', help='KiCad .net 网表或 "NET: R1.1 C2.2" 文本网表')
    ap.add_argument('--d356', help='IPC-D-356A 测试点网表（用于无 X2 属性光绘包的物理焊盘坐标锚定）')
    ap.add_argument('--audit', action='store_true', help='无论板规模大小强制执行 O(N^2) 全对分离证书审计')
    ap.add_argument('--no-audit', action='store_true', help='跳过二次全对分离证书审计')
    ap.add_argument('--json-out', help='输出完整 JSON 报告路径')
    args = ap.parse_args()

    try:
        audit_opt = True if args.audit else (False if args.no_audit else None)
        rep = check_gerber_iso(args.src, netlist_path=args.netlist, d356_path=args.d356, audit=audit_opt)
    except Exception as exc:
        print(f'读取或解析失败: {exc}', file=sys.stderr)
        sys.exit(2)

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(rep, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    print(format_report(rep))
    sys.exit(0 if rep['verdict'] == 'CERTIFIED' else 1)


if __name__ == '__main__':
    main()
