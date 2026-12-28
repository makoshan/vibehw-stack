#!/usr/bin/env python3
from __future__ import annotations

import argparse
import collections
import copy
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import re
import tempfile
from typing import Any


Point = tuple[float, float]
BBox = tuple[float, float, float, float]


@dataclass
class PadPrim:
    ref: str
    number: str
    pad_index: int
    pad_type: str
    shape: str
    center: Point
    size: tuple[float, float]
    rot_deg: float
    layers: set[str]
    copper_layers: set[str]
    has_paste: bool
    net: str
    bbox: BBox
    poly_pts: list[Point] = field(default_factory=list)
    has_unmodeled_copper: bool = False


@dataclass
class TrackSeg:
    net: str
    layer: str
    start: Point
    end: Point
    half_width: float


@dataclass
class ViaPrim:
    net: str
    center: Point
    radius: float
    drill_radius: float
    copper_layers: set[str]


@dataclass
class FootprintInfo:
    ref: str
    layer: str
    center: Point
    rot_deg: float
    is_dnp: bool
    is_locked: bool
    pads: dict[str, PadPrim] = field(default_factory=dict)
    pad_list: list[PadPrim] = field(default_factory=list)
    paste_graphics: list[str] = field(default_factory=list)


@dataclass
class ZoneFillPoly:
    layer: str
    pts: list[Point]


@dataclass
class ZoneInfo:
    nets: set[str]
    unknown_net: bool
    copper_layers: set[str]
    min_thickness: float
    filled_polys: list[ZoneFillPoly] = field(default_factory=list)
    is_unfilled_or_unparsed: bool = False


@dataclass
class ConvexCopperPoly:
    net: str
    layer: str
    pts: list[Point]
    bbox: BBox
    centroid: Point


@dataclass
class BoardPasteGraphic:
    label: str
    paste_layers: set[str]
    bbox: BBox
    stroke_segs: list[tuple[Point, Point]] = field(default_factory=list)
    stroke_half_width: float = 0.0
    filled_boxes: list[BBox] = field(default_factory=list)
    filled_polys: list[list[Point]] = field(default_factory=list)
    filled_circles: list[tuple[Point, float]] = field(default_factory=list)


@dataclass
class ParsedBoard:
    path: Path
    copper_stack: list[str]
    nets: dict[int, str]
    footprints: dict[str, FootprintInfo]
    segments: list[TrackSeg]
    vias: list[ViaPrim]
    zones: list[ZoneInfo] = field(default_factory=list)
    board_paste_graphics: list[BoardPasteGraphic] = field(default_factory=list)
    has_unparsed_board_paste: bool = False
    raw_copper_graphics_layers: set[str] = field(default_factory=set)


def parse_sexpr(text: str) -> list[Any]:
    token_re = re.compile(r'\(|\)|"(?:\\.|[^"\\])*"|[^\s()"]+')
    stack: list[list[Any]] = []
    cur: list[Any] = []
    for m in token_re.finditer(text):
        tok = m.group(0)
        if tok == "(":
            stack.append(cur)
            cur = []
        elif tok == ")":
            if not stack:
                raise ValueError("Unbalanced closing parenthesis in KiCad S-expression")
            done = cur
            cur = stack.pop()
            cur.append(done)
        elif tok.startswith('"'):
            inner = tok[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            cur.append(inner)
        else:
            cur.append(tok)
    if stack:
        raise ValueError("Unclosed parenthesis in KiCad S-expression")
    return cur


def _children(node: list[Any], head: str) -> list[list[Any]]:
    return [c for c in node[1:] if isinstance(c, list) and c and c[0] == head]


def _first(node: list[Any], head: str) -> list[Any] | None:
    hits = _children(node, head)
    return hits[0] if hits else None


def _expand_layers(raw_layers: list[str], copper_stack: list[str]) -> tuple[set[str], set[str], bool]:
    explicit = set(raw_layers)
    cu: set[str] = set()
    has_paste = False
    for pat in raw_layers:
        if pat in ("F.Paste", "B.Paste", "*.Paste"):
            has_paste = True
        if pat == "*.Cu":
            cu.update(copper_stack)
        elif pat == "F&B.Cu":
            for side in ("F.Cu", "B.Cu"):
                if side in copper_stack:
                    cu.add(side)
        elif pat in copper_stack:
            cu.add(pat)
    return explicit, cu, has_paste


def _pad_world_center_and_bbox(
    fx: float,
    fy: float,
    frot_deg: float,
    px: float,
    py: float,
    prot_deg: float | None,
    sx: float,
    sy: float,
    shape: str = "rect",
    roundrect_ratio: float = 0.25,
) -> tuple[Point, float, BBox, list[Point]]:
    rad = -math.radians(frot_deg)
    wx = fx + px * math.cos(rad) - py * math.sin(rad)
    wy = fy + px * math.sin(rad) + py * math.cos(rad)
    total_rot = frot_deg if prot_deg is None else prot_deg
    hx, hy = sx * 0.5, sy * 0.5
    if shape == "circle" and abs(sx - sy) <= 1e-4:
        ring = [
            (wx + hx * math.cos(2.0 * math.pi * k / 16.0), wy + hy * math.sin(2.0 * math.pi * k / 16.0))
            for k in range(16)
        ]
        return (wx, wy), total_rot, (wx - hx, wy - hy, wx + hx, wy + hy), ring
    ratio = 0.5 if shape == "oval" else roundrect_ratio if shape == "roundrect" else 0.0
    radius = min(sx, sy) * ratio
    if radius > 0.0:
        max_sagitta_mm = 0.001
        steps = max(4, math.ceil(math.pi / (4 * math.acos(max(0.0, 1.0 - max_sagitta_mm / radius)))))
        ix, iy = hx - radius, hy - radius
        arc_centers = ((ix, iy), (-ix, iy), (-ix, -iy), (ix, -iy))
        local_pts = []
        for quarter, (cx, cy) in enumerate(arc_centers):
            for step in range(steps + 1):
                angle = math.pi * (quarter + step / steps) / 2.0
                point = (cx + radius * math.cos(angle), cy + radius * math.sin(angle))
                if not local_pts or math.dist(local_pts[-1], point) > 1e-9:
                    local_pts.append(point)
        if math.dist(local_pts[-1], local_pts[0]) <= 1e-9:
            local_pts.pop()
    else:
        local_pts = [(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)]
    prad = -math.radians(total_rot)
    cos_rot, sin_rot = math.cos(prad), math.sin(prad)
    outline = [
        (wx + dx * cos_rot - dy * sin_rot, wy + dx * sin_rot + dy * cos_rot)
        for dx, dy in local_pts
    ]
    xs, ys = zip(*outline)
    return (wx, wy), total_rot, (min(xs), min(ys), max(xs), max(ys)), outline


def _three_point_arc_geom(p1: Point, pm: Point, p2: Point, steps: int = 64) -> tuple[list[tuple[Point, Point]], BBox, float]:
    ax, ay = p1
    bx, by = pm
    cx, cy = p2
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-9:
        xs_c = [ax, bx, cx]
        ys_c = [ay, by, cy]
        return [(p1, pm), (pm, p2)], (min(xs_c), min(ys_c), max(xs_c), max(ys_c)), 0.0
    a2 = ax * ax + ay * ay
    b2 = bx * bx + by * by
    c2 = cx * cx + cy * cy
    ux = (a2 * (by - cy) + b2 * (cy - ay) + c2 * (ay - by)) / d
    uy = (a2 * (cx - bx) + b2 * (ax - cx) + c2 * (bx - ax)) / d
    r = math.hypot(ax - ux, ay - uy)
    t1 = math.atan2(ay - uy, ax - ux)
    tm = math.atan2(by - uy, bx - ux)
    t2 = math.atan2(cy - uy, cx - ux)

    def norm_pos(a: float) -> float:
        while a < 0.0:
            a += 2.0 * math.pi
        while a >= 2.0 * math.pi:
            a -= 2.0 * math.pi
        return a

    ccw_span = norm_pos(t2 - t1)
    ccw_mid = norm_pos(tm - t1)
    delta = ccw_span if ccw_mid <= ccw_span + 1e-9 else ccw_span - 2.0 * math.pi
    pts = [
        (ux + r * math.cos(t1 + delta * k / steps), uy + r * math.sin(t1 + delta * k / steps))
        for k in range(steps + 1)
    ]
    ext_pts = [p1, pm, p2]
    for card in (0.0, 0.5 * math.pi, math.pi, 1.5 * math.pi):
        in_sweep = (norm_pos(card - t1) <= delta + 1e-9) if delta >= 0.0 else (norm_pos(t1 - card) <= -delta + 1e-9)
        if in_sweep:
            ext_pts.append((ux + r * math.cos(card), uy + r * math.sin(card)))
    xs = [p[0] for p in ext_pts]
    ys = [p[1] for p in ext_pts]
    half_step = abs(delta) / (2.0 * steps)
    sagitta = r * (1.0 - math.cos(min(half_step, math.pi * 0.5)))
    return [(pts[k], pts[k + 1]) for k in range(steps)], (min(xs), min(ys), max(xs), max(ys)), sagitta


def _linearize_three_point_arc(p1: Point, pm: Point, p2: Point, steps: int = 16) -> list[tuple[Point, Point]]:
    segs, _, _ = _three_point_arc_geom(p1, pm, p2, steps=steps)
    return segs


def load_kicad_pcb(path: Path) -> ParsedBoard:
    trees = parse_sexpr(path.read_text(encoding="utf-8"))
    if not trees or not isinstance(trees[0], list) or trees[0][0] != "kicad_pcb":
        raise ValueError(f"Not a valid kicad_pcb file: {path}")
    root = trees[0]

    layers_node = _first(root, "layers")
    copper_pairs: list[tuple[int, str]] = []
    if layers_node:
        for entry in layers_node[1:]:
            if isinstance(entry, list) and len(entry) >= 3 and str(entry[1]).endswith(".Cu"):
                copper_pairs.append((int(entry[0]), str(entry[1])))
    copper_pairs.sort(key=lambda item: item[0])
    copper_stack = [name for _, name in copper_pairs] or ["F.Cu", "B.Cu"]

    nets: dict[int, str] = {0: ""}
    for n in _children(root, "net"):
        if len(n) >= 3:
            nets[int(n[1])] = str(n[2])

    footprints: dict[str, FootprintInfo] = {}
    raw_cu_gfx_layers_tmp: set[str] = set()
    for fp_node in _children(root, "footprint"):
        lay_node = _first(fp_node, "layer")
        fp_layer = str(lay_node[1]) if lay_node and len(lay_node) >= 2 else "F.Cu"
        at_node = _first(fp_node, "at")
        fx = float(at_node[1]) if at_node and len(at_node) >= 3 else 0.0
        fy = float(at_node[2]) if at_node and len(at_node) >= 3 else 0.0
        frot = float(at_node[3]) if at_node and len(at_node) >= 4 else 0.0
        is_dnp = any(len(d) >= 2 and str(d[1]) == "yes" for d in _children(fp_node, "dnp")) or any(
            "dnp" in [str(tok) for tok in attr_node[1:]] for attr_node in _children(fp_node, "attr")
        )
        is_locked = "locked" in fp_node[1:] or any(len(lk) >= 2 and str(lk[1]) == "yes" for lk in _children(fp_node, "locked"))

        ref = ""
        for prop in _children(fp_node, "property"):
            if len(prop) >= 3 and str(prop[1]) == "Reference":
                ref = str(prop[2])
                break
        if not ref:
            for txt_node in _children(fp_node, "fp_text"):
                if len(txt_node) >= 3 and str(txt_node[1]) == "reference":
                    ref = str(txt_node[2])
                    break
        if not ref:
            continue

        fp_info = FootprintInfo(
            ref=ref,
            layer=fp_layer,
            center=(fx, fy),
            rot_deg=frot,
            is_dnp=is_dnp,
            is_locked=is_locked,
        )
        for pad_node in _children(fp_node, "pad"):
            if len(pad_node) < 4:
                continue
            pnum = str(pad_node[1])
            ptype = str(pad_node[2])
            pshape = str(pad_node[3])
            pat = _first(pad_node, "at")
            psize = _first(pad_node, "size")
            players = _first(pad_node, "layers")
            pnet = _first(pad_node, "net")
            px = float(pat[1]) if pat and len(pat) >= 3 else 0.0
            py = float(pat[2]) if pat and len(pat) >= 3 else 0.0
            prot = float(pat[3]) if pat and len(pat) >= 4 else None
            sx = float(psize[1]) if psize and len(psize) >= 3 else 0.0
            sy = float(psize[2]) if psize and len(psize) >= 3 else 0.0
            raw_l = [str(x) for x in players[1:]] if players else []
            explicit_l, cu_l, has_paste = _expand_layers(raw_l, copper_stack)
            net_name = ""
            if pnet and len(pnet) >= 3:
                net_name = str(pnet[2])
            elif pnet and len(pnet) == 2:
                net_name = nets.get(int(pnet[1]), "")
            radius_node = _first(pad_node, "roundrect_rratio")
            try:
                roundrect_ratio = float(radius_node[1]) if radius_node is not None else 0.25
            except (IndexError, TypeError, ValueError):
                roundrect_ratio = math.nan
            invalid_roundrect = pshape == "roundrect" and not 0.0 <= roundrect_ratio <= 0.5
            center, total_rot, bbox, poly_pts = _pad_world_center_and_bbox(
                fx, fy, frot, px, py, prot, sx, sy, pshape, 0.0 if invalid_roundrect else roundrect_ratio
            )
            pdrill = _first(pad_node, "drill")
            has_drill_offset = bool(pdrill is not None and _first(pdrill, "offset") is not None)
            has_unmodeled = bool(
                cu_l
                and (
                    pshape not in ("rect", "roundrect", "oval", "circle")
                    or invalid_roundrect
                    or _first(pad_node, "chamfer") is not None
                    or _first(pad_node, "primitives") is not None
                    or has_drill_offset
                )
            )
            pad_obj = PadPrim(
                ref=ref,
                number=pnum,
                pad_index=len(fp_info.pad_list),
                pad_type=ptype,
                shape=pshape,
                center=center,
                size=(sx, sy),
                rot_deg=total_rot,
                layers=explicit_l,
                copper_layers=cu_l,
                has_paste=has_paste,
                net=net_name,
                bbox=bbox,
                poly_pts=poly_pts,
                has_unmodeled_copper=has_unmodeled,
            )
            fp_info.pad_list.append(pad_obj)
            if pnum and pnum not in fp_info.pads:
                fp_info.pads[pnum] = pad_obj
        for g_idx, child in enumerate(fp_node[1:]):
            if not isinstance(child, list) or not child or child[0] in ("pad", "layer", "at", "attr", "property"):
                continue
            if child[0] == "zone" and _first(child, "keepout") is not None:
                continue
            child_layers: list[str] = []
            cl_node = _first(child, "layer")
            if cl_node and len(cl_node) >= 2:
                child_layers.append(str(cl_node[1]))
            cls_node = _first(child, "layers")
            if cls_node and len(cls_node) >= 2:
                child_layers.extend(str(x) for x in cls_node[1:])
            _, child_cu, child_paste = _expand_layers(child_layers, copper_stack)
            if child_paste:
                paste_lbl = ",".join(t for t in child_layers if "Paste" in t) or "Paste"
                fp_info.paste_graphics.append(f"{child[0]}@{paste_lbl}#{g_idx}")
            if child_cu and child[0] in ("fp_poly", "fp_rect", "fp_line", "fp_arc", "fp_circle", "fp_curve"):
                raw_cu_gfx_layers_tmp.update(child_cu)
        footprints[ref] = fp_info

    segments: list[TrackSeg] = []
    for seg_node in _children(root, "segment"):
        st = _first(seg_node, "start")
        en = _first(seg_node, "end")
        wd = _first(seg_node, "width")
        ly = _first(seg_node, "layer")
        nt = _first(seg_node, "net")
        if not (st and en and wd and ly and nt):
            continue
        net_id = int(nt[1])
        net_name = str(nt[2]) if len(nt) >= 3 else nets.get(net_id, "")
        segments.append(
            TrackSeg(
                net=net_name,
                layer=str(ly[1]),
                start=(float(st[1]), float(st[2])),
                end=(float(en[1]), float(en[2])),
                half_width=float(wd[1]) * 0.5,
            )
        )

    for arc_node in _children(root, "arc"):
        st = _first(arc_node, "start")
        md = _first(arc_node, "mid")
        en = _first(arc_node, "end")
        wd = _first(arc_node, "width")
        ly = _first(arc_node, "layer")
        nt = _first(arc_node, "net")
        if not (st and md and en and wd and ly and nt):
            continue
        net_id = int(nt[1])
        net_name = str(nt[2]) if len(nt) >= 3 else nets.get(net_id, "")
        hw = float(wd[1]) * 0.5
        layer_name = str(ly[1])
        for a, b in _linearize_three_point_arc(
            (float(st[1]), float(st[2])),
            (float(md[1]), float(md[2])),
            (float(en[1]), float(en[2])),
        ):
            segments.append(TrackSeg(net=net_name, layer=layer_name, start=a, end=b, half_width=hw))

    vias: list[ViaPrim] = []
    for via_node in _children(root, "via"):
        at = _first(via_node, "at")
        sz = _first(via_node, "size")
        dr = _first(via_node, "drill")
        lys = _first(via_node, "layers")
        nt = _first(via_node, "net")
        if not (at and sz and lys and nt):
            continue
        net_id = int(nt[1])
        net_name = str(nt[2]) if len(nt) >= 3 else nets.get(net_id, "")
        span_layers: set[str] = set()
        if len(lys) >= 3 and str(lys[1]) in copper_stack and str(lys[2]) in copper_stack:
            i0 = copper_stack.index(str(lys[1]))
            i1 = copper_stack.index(str(lys[2]))
            lo, hi = min(i0, i1), max(i0, i1)
            span_layers.update(copper_stack[lo : hi + 1])
        else:
            span_layers.update(str(x) for x in lys[1:] if str(x) in copper_stack)
        drill_d = float(dr[1]) if dr and len(dr) >= 2 else 0.0
        vias.append(
            ViaPrim(
                net=net_name,
                center=(float(at[1]), float(at[2])),
                radius=float(sz[1]) * 0.5,
                drill_radius=drill_d * 0.5,
                copper_layers=span_layers,
            )
        )

    def _xform_pt(px: float, py: float, ox: float, oy: float, rot_deg: float) -> Point:
        if ox == 0.0 and oy == 0.0 and rot_deg == 0.0:
            return (px, py)
        rad = -math.radians(rot_deg)
        return (ox + px * math.cos(rad) - py * math.sin(rad), oy + px * math.sin(rad) + py * math.cos(rad))

    def _parse_pts_list(pts_node: list[Any] | None, ox: float, oy: float, rot_deg: float) -> tuple[list[Point], bool]:
        if not pts_node:
            return [], False
        out_pts: list[Point] = []
        for item in pts_node[1:]:
            if not isinstance(item, list) or not item:
                return [], False
            if item[0] == "xy" and len(item) >= 3:
                pt = _xform_pt(float(item[1]), float(item[2]), ox, oy, rot_deg)
                if not out_pts or math.hypot(pt[0] - out_pts[-1][0], pt[1] - out_pts[-1][1]) > 1e-7:
                    out_pts.append(pt)
            elif item[0] == "arc":
                st_a = _first(item, "start")
                md_a = _first(item, "mid")
                en_a = _first(item, "end")
                if not (st_a and md_a and en_a and len(st_a) >= 3 and len(md_a) >= 3 and len(en_a) >= 3):
                    return [], False
                arc_segs = _linearize_three_point_arc(
                    _xform_pt(float(st_a[1]), float(st_a[2]), ox, oy, rot_deg),
                    _xform_pt(float(md_a[1]), float(md_a[2]), ox, oy, rot_deg),
                    _xform_pt(float(en_a[1]), float(en_a[2]), ox, oy, rot_deg),
                )
                for pa, pb in arc_segs:
                    if not out_pts or math.hypot(pa[0] - out_pts[-1][0], pa[1] - out_pts[-1][1]) > 1e-7:
                        out_pts.append(pa)
                    if math.hypot(pb[0] - out_pts[-1][0], pb[1] - out_pts[-1][1]) > 1e-7:
                        out_pts.append(pb)
            else:
                return [], False
        if len(out_pts) >= 2 and math.hypot(out_pts[0][0] - out_pts[-1][0], out_pts[0][1] - out_pts[-1][1]) <= 1e-7:
            out_pts.pop()
        return out_pts, len(out_pts) >= 3

    def _parse_zone(zone_node: list[Any], ox: float = 0.0, oy: float = 0.0, rot_deg: float = 0.0) -> ZoneInfo | None:
        if _first(zone_node, "keepout") is not None:
            return None
        raw_zlayers: list[str] = []
        zl = _first(zone_node, "layer")
        if zl and len(zl) >= 2:
            raw_zlayers.append(str(zl[1]))
        zls = _first(zone_node, "layers")
        if zls and len(zls) >= 2:
            raw_zlayers.extend(str(x) for x in zls[1:])
        _, z_cu, _ = _expand_layers(raw_zlayers, copper_stack)
        if not z_cu:
            return None

        z_nets: set[str] = set()
        unknown_net = False
        nn_node = _first(zone_node, "net_name")
        nt_node = _first(zone_node, "net")
        if nn_node and len(nn_node) >= 2 and str(nn_node[1]):
            z_nets.add(str(nn_node[1]))
        if nt_node and len(nt_node) >= 2:
            if len(nt_node) >= 3 and str(nt_node[2]):
                z_nets.add(str(nt_node[2]))
            try:
                nid = int(nt_node[1])
                if nid in nets:
                    if nets[nid]:
                        z_nets.add(nets[nid])
                elif nid != 0 and not z_nets:
                    unknown_net = True
            except ValueError:
                unknown_net = True

        mt_node = _first(zone_node, "min_thickness")
        min_th = float(mt_node[1]) if mt_node and len(mt_node) >= 2 else 0.15
        fill_node = _first(zone_node, "fill")
        explicitly_unfilled = bool(fill_node and len(fill_node) >= 2 and str(fill_node[1]) == "no")
        fp_nodes = _children(zone_node, "filled_polygon")
        fs_nodes = _children(zone_node, "fill_segments")
        unparsed = explicitly_unfilled or (not fp_nodes) or (bool(fs_nodes) and not fp_nodes)
        fpolys: list[ZoneFillPoly] = []
        for fpn in fp_nodes:
            fpl = _first(fpn, "layer")
            if fpl and len(fpl) >= 2:
                _, p_cu, _ = _expand_layers([str(fpl[1])], copper_stack)
            elif len(z_cu) == 1:
                p_cu = set(z_cu)
            else:
                unparsed = True
                continue
            pts, ok = _parse_pts_list(_first(fpn, "pts"), ox, oy, rot_deg)
            if not ok or not p_cu:
                unparsed = True
                continue
            for cl in sorted(p_cu):
                fpolys.append(ZoneFillPoly(layer=cl, pts=pts))
        if not fpolys:
            unparsed = True
        return ZoneInfo(
            nets=z_nets,
            unknown_net=unknown_net,
            copper_layers=z_cu,
            min_thickness=min_th,
            filled_polys=fpolys,
            is_unfilled_or_unparsed=unparsed,
        )

    zones: list[ZoneInfo] = []
    for zn in _children(root, "zone"):
        zi = _parse_zone(zn)
        if zi is not None:
            zones.append(zi)
    for fp_node in _children(root, "footprint"):
        at_node = _first(fp_node, "at")
        fx = float(at_node[1]) if at_node and len(at_node) >= 3 else 0.0
        fy = float(at_node[2]) if at_node and len(at_node) >= 3 else 0.0
        frot = float(at_node[3]) if at_node and len(at_node) >= 4 else 0.0
        for zn in _children(fp_node, "zone"):
            zi = _parse_zone(zn, fx, fy, frot)
            if zi is not None:
                zones.append(zi)

    def _parse_xy_pair(node: list[Any] | None) -> Point | None:
        if not node or len(node) < 3:
            return None
        try:
            return (float(node[1]), float(node[2]))
        except ValueError:
            return None

    board_paste_graphics: list[BoardPasteGraphic] = []
    has_unparsed_board_paste = False
    for b_idx, child in enumerate(root[1:]):
        if not isinstance(child, list) or not child:
            continue
        head = str(child[0])
        if head in ("layers", "footprint", "segment", "arc", "via", "net", "net_class", "setup", "general", "paper", "title_block", "group"):
            continue
        if head == "zone" and _first(child, "keepout") is not None:
            continue
        c_layers: list[str] = []
        cl_n = _first(child, "layer")
        if cl_n and len(cl_n) >= 2:
            c_layers.append(str(cl_n[1]))
        cls_n = _first(child, "layers")
        if cls_n and len(cls_n) >= 2:
            c_layers.extend(str(x) for x in cls_n[1:])
        _, c_cu, c_paste = _expand_layers(c_layers, copper_stack)
        if c_cu and head in ("gr_poly", "gr_rect", "gr_line", "gr_arc", "gr_circle", "gr_curve"):
            raw_cu_gfx_layers_tmp.update(c_cu)
        if c_paste:
            paste_set: set[str] = set()
            for pat in c_layers:
                if pat in ("F.Paste", "*.Paste"):
                    paste_set.add("F.Paste")
                if pat in ("B.Paste", "*.Paste"):
                    paste_set.add("B.Paste")
            if not paste_set:
                paste_set = {"F.Paste", "B.Paste"}
            pad_margin = 0.0
            st_n = _first(child, "stroke")
            wd_n = _first(st_n, "width") if st_n else _first(child, "width")
            if wd_n and len(wd_n) >= 2:
                try:
                    pad_margin = max(0.0, float(wd_n[1]) * 0.5)
                except ValueError:
                    has_unparsed_board_paste = True
                    continue
            fl_n = _first(child, "fill")
            fill_tok = str(fl_n[1]).lower() if (fl_n and len(fl_n) >= 2 and not isinstance(fl_n[1], list)) else ""
            is_filled = fill_tok in ("yes", "solid")
            paste_lbl = ",".join(t for t in c_layers if "Paste" in t) or "Paste"
            g_label = f"board_{head}@{paste_lbl}#{b_idx}"

            if head == "gr_line":
                p1 = _parse_xy_pair(_first(child, "start"))
                p2 = _parse_xy_pair(_first(child, "end"))
                if p1 is None or p2 is None:
                    has_unparsed_board_paste = True
                    continue
                bbox = (min(p1[0], p2[0]) - pad_margin, min(p1[1], p2[1]) - pad_margin, max(p1[0], p2[0]) + pad_margin, max(p1[1], p2[1]) + pad_margin)
                board_paste_graphics.append(
                    BoardPasteGraphic(label=g_label, paste_layers=set(paste_set), bbox=bbox, stroke_segs=[(p1, p2)], stroke_half_width=pad_margin)
                )
            elif head == "gr_rect":
                p1 = _parse_xy_pair(_first(child, "start"))
                p2 = _parse_xy_pair(_first(child, "end"))
                if p1 is None or p2 is None:
                    has_unparsed_board_paste = True
                    continue
                x0, x1 = min(p1[0], p2[0]), max(p1[0], p2[0])
                y0, y1 = min(p1[1], p2[1]), max(p1[1], p2[1])
                bbox = (x0 - pad_margin, y0 - pad_margin, x1 + pad_margin, y1 + pad_margin)
                rect_Filled = fill_tok not in ("no", "none")
                if rect_Filled:
                    board_paste_graphics.append(
                        BoardPasteGraphic(label=g_label, paste_layers=set(paste_set), bbox=bbox, filled_boxes=[bbox])
                    )
                else:
                    rsegs = [((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)), ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))]
                    board_paste_graphics.append(
                        BoardPasteGraphic(label=g_label, paste_layers=set(paste_set), bbox=bbox, stroke_segs=rsegs, stroke_half_width=pad_margin)
                    )
            elif head == "gr_circle":
                pc = _parse_xy_pair(_first(child, "center") or _first(child, "start"))
                pe = _parse_xy_pair(_first(child, "end"))
                if pc is None or pe is None:
                    has_unparsed_board_paste = True
                    continue
                r = math.hypot(pe[0] - pc[0], pe[1] - pc[1])
                bbox = (pc[0] - r - pad_margin, pc[1] - r - pad_margin, pc[0] + r + pad_margin, pc[1] + r + pad_margin)
                if is_filled:
                    board_paste_graphics.append(
                        BoardPasteGraphic(label=g_label, paste_layers=set(paste_set), bbox=bbox, filled_circles=[(pc, r + pad_margin)])
                    )
                else:
                    c_pts = [(pc[0] + r * math.cos(2.0 * math.pi * k / 64.0), pc[1] + r * math.sin(2.0 * math.pi * k / 64.0)) for k in range(65)]
                    csegs = [(c_pts[k], c_pts[k + 1]) for k in range(64)]
                    sag = r * (1.0 - math.cos(math.pi / 64.0))
                    board_paste_graphics.append(
                        BoardPasteGraphic(label=g_label, paste_layers=set(paste_set), bbox=bbox, stroke_segs=csegs, stroke_half_width=pad_margin + sag)
                    )
            elif head == "gr_arc":
                p1 = _parse_xy_pair(_first(child, "start"))
                pm = _parse_xy_pair(_first(child, "mid"))
                p2 = _parse_xy_pair(_first(child, "end"))
                ang_n = _first(child, "angle")
                if p1 is not None and pm is not None and p2 is not None:
                    asegs, raw_bb, sag = _three_point_arc_geom(p1, pm, p2, steps=64)
                    bbox = _expand_box(raw_bb, pad_margin)
                    board_paste_graphics.append(
                        BoardPasteGraphic(label=g_label, paste_layers=set(paste_set), bbox=bbox, stroke_segs=asegs, stroke_half_width=pad_margin + sag)
                    )
                elif p1 is not None and p2 is not None and ang_n and len(ang_n) >= 2:
                    try:
                        ang_rad = math.radians(float(ang_n[1]))
                    except ValueError:
                        has_unparsed_board_paste = True
                        continue
                    r = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
                    t0 = math.atan2(p2[1] - p1[1], p2[0] - p1[0])
                    pm_leg = (p1[0] + r * math.cos(t0 + 0.5 * ang_rad), p1[1] + r * math.sin(t0 + 0.5 * ang_rad))
                    pe_leg = (p1[0] + r * math.cos(t0 + ang_rad), p1[1] + r * math.sin(t0 + ang_rad))
                    asegs, raw_bb, sag = _three_point_arc_geom(p2, pm_leg, pe_leg, steps=64)
                    bbox = _expand_box(raw_bb, pad_margin)
                    board_paste_graphics.append(
                        BoardPasteGraphic(label=g_label, paste_layers=set(paste_set), bbox=bbox, stroke_segs=asegs, stroke_half_width=pad_margin + sag)
                    )
                else:
                    has_unparsed_board_paste = True
                    continue
            elif head == "gr_poly":
                pts_p, ok_p = _parse_pts_list(_first(child, "pts"), 0.0, 0.0, 0.0)
                if not ok_p:
                    has_unparsed_board_paste = True
                    continue
                xs_p = [pt[0] for pt in pts_p]
                ys_p = [pt[1] for pt in pts_p]
                bbox = (min(xs_p) - pad_margin, min(ys_p) - pad_margin, max(xs_p) + pad_margin, max(ys_p) + pad_margin)
                psegs = [(pts_p[k], pts_p[(k + 1) % len(pts_p)]) for k in range(len(pts_p))]
                poly_filled = fill_tok not in ("no", "none")
                board_paste_graphics.append(
                    BoardPasteGraphic(
                        label=g_label,
                        paste_layers=set(paste_set),
                        bbox=bbox,
                        stroke_segs=psegs,
                        stroke_half_width=pad_margin,
                        filled_polys=[pts_p] if poly_filled else [],
                    )
                )
            elif head == "zone":
                fp_ns = _children(child, "filled_polygon") or [_first(child, "polygon")]
                z_polys: list[list[Point]] = []
                z_segs: list[tuple[Point, Point]] = []
                z_ok = True
                for zn_p in fp_ns:
                    if zn_p is None:
                        z_ok = False
                        break
                    pts_z, ok_z = _parse_pts_list(_first(zn_p, "pts"), 0.0, 0.0, 0.0)
                    if not ok_z:
                        z_ok = False
                        break
                    z_polys.append(pts_z)
                    z_segs.extend((pts_z[k], pts_z[(k + 1) % len(pts_z)]) for k in range(len(pts_z)))
                if not z_ok or not z_polys:
                    has_unparsed_board_paste = True
                    continue
                xs_z = [pt[0] for poly in z_polys for pt in poly]
                ys_z = [pt[1] for poly in z_polys for pt in poly]
                bbox = (min(xs_z) - pad_margin, min(ys_z) - pad_margin, max(xs_z) + pad_margin, max(ys_z) + pad_margin)
                board_paste_graphics.append(
                    BoardPasteGraphic(
                        label=g_label,
                        paste_layers=set(paste_set),
                        bbox=bbox,
                        stroke_segs=z_segs,
                        stroke_half_width=pad_margin,
                        filled_polys=z_polys,
                    )
                )
            else:
                has_unparsed_board_paste = True

    return ParsedBoard(
        path=path,
        copper_stack=copper_stack,
        nets=nets,
        footprints=footprints,
        segments=segments,
        vias=vias,
        zones=zones,
        board_paste_graphics=board_paste_graphics,
        has_unparsed_board_paste=has_unparsed_board_paste,
        raw_copper_graphics_layers=raw_cu_gfx_layers_tmp,
    )


def _in_box(pt: Point, box: BBox) -> bool:
    return box[0] <= pt[0] <= box[2] and box[1] <= pt[1] <= box[3]


def _expand_box(box: BBox, margin: float) -> BBox:
    return (box[0] - margin, box[1] - margin, box[2] + margin, box[3] + margin)


def clip_segment_outside_box(a: Point, b: Point, box: BBox | None) -> list[tuple[Point, Point]]:
    if box is None:
        return [(a, b)]
    x0, y0, x1, y1 = box
    dx, dy = b[0] - a[0], b[1] - a[1]
    t_enter, t_exit = 0.0, 1.0
    for p, q in ((-dx, a[0] - x0), (dx, x1 - a[0]), (-dy, a[1] - y0), (dy, y1 - a[1])):
        if abs(p) < 1e-12:
            if q < 0.0:
                return [(a, b)]
        else:
            t = q / p
            if p < 0.0:
                t_enter = max(t_enter, t)
            else:
                t_exit = min(t_exit, t)
    if t_enter >= t_exit:
        return [(a, b)]
    out: list[tuple[Point, Point]] = []
    if t_enter > 1e-6:
        out.append((a, (a[0] + t_enter * dx, a[1] + t_enter * dy)))
    if t_exit < 1.0 - 1e-6:
        out.append(((a[0] + t_exit * dx, a[1] + t_exit * dy), b))
    return out


def _track_capsule_pts(a: Point, b: Point, hw: float) -> list[Point]:
    r = max(hw, 1e-4)
    dx, dy = b[0] - a[0], b[1] - a[1]
    ln = math.hypot(dx, dy)
    if ln <= 1e-7:
        return [
            (a[0] + r * math.cos(2.0 * math.pi * k / 24.0), a[1] + r * math.sin(2.0 * math.pi * k / 24.0))
            for k in range(24)
        ]
    ux, uy = dx / ln, dy / ln
    nx, ny = -uy, ux
    pts: list[Point] = []
    for k in range(13):
        ang = -0.5 * math.pi + math.pi * k / 12.0
        ca, sa = math.cos(ang), math.sin(ang)
        pts.append((b[0] + r * (ca * ux + sa * nx), b[1] + r * (ca * uy + sa * ny)))
    for k in range(13):
        ang = 0.5 * math.pi + math.pi * k / 12.0
        ca, sa = math.cos(ang), math.sin(ang)
        pts.append((a[0] + r * (ca * ux + sa * nx), a[1] + r * (ca * uy + sa * ny)))
    return pts


def _pt_seg_dist(pt: Point, a: Point, b: Point) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    l2 = dx * dx + dy * dy
    if l2 < 1e-12:
        return math.hypot(pt[0] - a[0], pt[1] - a[1])
    u = max(0.0, min(1.0, ((pt[0] - a[0]) * dx + (pt[1] - a[1]) * dy) / l2))
    return math.hypot(pt[0] - (a[0] + u * dx), pt[1] - (a[1] + u * dy))


def _segs_cross(a1: Point, a2: Point, b1: Point, b2: Point) -> bool:
    def ccw(p: Point, q: Point, r: Point) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    d1, d2 = ccw(a1, a2, b1), ccw(a1, a2, b2)
    d3, d4 = ccw(b1, b2, a1), ccw(b1, b2, a2)
    return ((d1 > 0.0 and d2 < 0.0) or (d1 < 0.0 and d2 > 0.0)) and ((d3 > 0.0 and d4 < 0.0) or (d3 < 0.0 and d4 > 0.0))


def _seg_seg_dist(a1: Point, a2: Point, b1: Point, b2: Point) -> float:
    if _segs_cross(a1, a2, b1, b2):
        return 0.0
    return min(
        _pt_seg_dist(a1, b1, b2),
        _pt_seg_dist(a2, b1, b2),
        _pt_seg_dist(b1, a1, a2),
        _pt_seg_dist(b2, a1, a2),
    )


def _pt_box_dist(pt: Point, box: BBox) -> float:
    dx = max(box[0] - pt[0], 0.0, pt[0] - box[2])
    dy = max(box[1] - pt[1], 0.0, pt[1] - box[3])
    return math.hypot(dx, dy)


def _seg_box_dist(a: Point, b: Point, box: BBox) -> float:
    if _in_box(a, box) or _in_box(b, box):
        return 0.0
    c00, c10, c11, c01 = (box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3])
    return min(
        _pt_box_dist(a, box),
        _pt_box_dist(b, box),
        _seg_seg_dist(a, b, c00, c10),
        _seg_seg_dist(a, b, c10, c11),
        _seg_seg_dist(a, b, c11, c01),
        _seg_seg_dist(a, b, c01, c00),
    )


def _boxes_dist(a: BBox, b: BBox) -> float:
    dx = max(a[0] - b[2], 0.0, b[0] - a[2])
    dy = max(a[1] - b[3], 0.0, b[1] - a[3])
    return math.hypot(dx, dy)


def _poly_signed_area(pts: list[Point]) -> float:
    n = len(pts)
    if n < 3:
        return 0.0
    acc = 0.0
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        acc += x1 * y2 - x2 * y1
    return 0.5 * acc


def _make_convex_copper_poly(net: str, layer: str, raw_pts: list[Point]) -> ConvexCopperPoly | None:
    pts: list[Point] = []
    for pt in raw_pts:
        if not pts or math.hypot(pt[0] - pts[-1][0], pt[1] - pts[-1][1]) > 1e-7:
            pts.append(pt)
    if len(pts) >= 2 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= 1e-7:
        pts.pop()
    if len(pts) < 3 or abs(_poly_signed_area(pts)) <= 1e-8:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return ConvexCopperPoly(
        net=net,
        layer=layer,
        pts=pts,
        bbox=(min(xs), min(ys), max(xs), max(ys)),
        centroid=(sum(xs) / len(pts), sum(ys) / len(pts)),
    )


def _clip_convex_y(pts: list[Point], y_bound: float, keep_le: bool) -> list[Point]:
    if not pts:
        return []

    def inside(p: Point) -> bool:
        return p[1] <= y_bound + 1e-9 if keep_le else p[1] >= y_bound - 1e-9

    out: list[Point] = []
    n = len(pts)
    for i in range(n):
        a = pts[i]
        b = pts[(i + 1) % n]
        in_a, in_b = inside(a), inside(b)
        if in_a and in_b:
            out.append(b)
        elif in_a and not in_b:
            dy = b[1] - a[1]
            t = max(0.0, min(1.0, (y_bound - a[1]) / dy)) if abs(dy) > 1e-12 else 0.0
            out.append((a[0] + t * (b[0] - a[0]), y_bound))
        elif not in_a and in_b:
            dy = b[1] - a[1]
            t = max(0.0, min(1.0, (y_bound - a[1]) / dy)) if abs(dy) > 1e-12 else 0.0
            out.append((a[0] + t * (b[0] - a[0]), y_bound))
            out.append(b)
    return out


def _intersect_convex_polys(poly_a: list[Point], poly_b: list[Point]) -> list[Point]:
    if len(poly_a) < 3 or len(poly_b) < 3:
        return []
    clip_ring = list(poly_b) if _poly_signed_area(poly_b) >= 0.0 else list(reversed(poly_b))
    cur = list(poly_a)
    m = len(clip_ring)
    for i in range(m):
        e0 = clip_ring[i]
        e1 = clip_ring[(i + 1) % m]
        ex, ey = e1[0] - e0[0], e1[1] - e0[1]

        def cross_val(p: Point) -> float:
            return ex * (p[1] - e0[1]) - ey * (p[0] - e0[0])

        nxt: list[Point] = []
        k = len(cur)
        if k == 0:
            return []
        for j in range(k):
            p_a = cur[j]
            p_b = cur[(j + 1) % k]
            ca, cb = cross_val(p_a), cross_val(p_b)
            in_a, in_b = ca >= -1e-9, cb >= -1e-9
            if in_a and in_b:
                nxt.append(p_b)
            elif in_a and not in_b:
                denom = ca - cb
                t = max(0.0, min(1.0, ca / denom)) if abs(denom) > 1e-12 else 0.0
                nxt.append((p_a[0] + t * (p_b[0] - p_a[0]), p_a[1] + t * (p_b[1] - p_a[1])))
            elif not in_a and in_b:
                denom = ca - cb
                t = max(0.0, min(1.0, ca / denom)) if abs(denom) > 1e-12 else 0.0
                nxt.append((p_a[0] + t * (p_b[0] - p_a[0]), p_a[1] + t * (p_b[1] - p_a[1])))
                nxt.append(p_b)
        cur = nxt
    dedup: list[Point] = []
    for pt in cur:
        if not dedup or math.hypot(pt[0] - dedup[-1][0], pt[1] - dedup[-1][1]) > 1e-7:
            dedup.append(pt)
    if len(dedup) >= 2 and math.hypot(dedup[0][0] - dedup[-1][0], dedup[0][1] - dedup[-1][1]) <= 1e-7:
        dedup.pop()
    return dedup if len(dedup) >= 3 and abs(_poly_signed_area(dedup)) > 1e-8 else []


def _decompose_poly_outside_box(net: str, layer: str, pts: list[Point], cut_box: BBox | None) -> list[ConvexCopperPoly]:
    n = len(pts)
    if n < 3:
        return []
    edges = [(pts[i], pts[(i + 1) % n]) for i in range(n)]
    xs_raw = [p[0] for p in pts]
    if cut_box is not None:
        xs_raw.extend([cut_box[0], cut_box[2]])
    for i in range(n):
        a1, a2 = edges[i]
        for j in range(i + 1, n):
            b1, b2 = edges[j]
            if _segs_cross(a1, a2, b1, b2):
                dax, day = a2[0] - a1[0], a2[1] - a1[1]
                dbx, dby = b2[0] - b1[0], b2[1] - b1[1]
                denom = dax * dby - day * dbx
                if abs(denom) > 1e-12:
                    t = ((b1[0] - a1[0]) * dby - (b1[1] - a1[1]) * dbx) / denom
                    xs_raw.append(a1[0] + max(0.0, min(1.0, t)) * dax)
    xs_sorted = sorted(xs_raw)
    xs: list[float] = []
    for x in xs_sorted:
        if not xs or x - xs[-1] > 1e-7:
            xs.append(x)

    pieces: list[ConvexCopperPoly] = []
    for k in range(len(xs) - 1):
        xa, xb = xs[k], xs[k + 1]
        if xb - xa <= 1e-6:
            continue
        xm = 0.5 * (xa + xb)
        crossings: list[tuple[float, float, float]] = []
        for p1, p2 in edges:
            if (p1[0] <= xm < p2[0]) or (p2[0] <= xm < p1[0]):
                dx = p2[0] - p1[0]
                tm = max(0.0, min(1.0, (xm - p1[0]) / dx))
                ta = max(0.0, min(1.0, (xa - p1[0]) / dx))
                tb = max(0.0, min(1.0, (xb - p1[0]) / dx))
                crossings.append((p1[1] + tm * (p2[1] - p1[1]), p1[1] + ta * (p2[1] - p1[1]), p1[1] + tb * (p2[1] - p1[1])))
        crossings.sort(key=lambda item: item[0])
        for r in range(0, len(crossings) - 1, 2):
            _, ya_lo, yb_lo = crossings[r]
            _, ya_hi, yb_hi = crossings[r + 1]
            ya_hi = max(ya_lo, ya_hi)
            yb_hi = max(yb_lo, yb_hi)
            if (ya_hi - ya_lo) + (yb_hi - yb_lo) <= 1e-6:
                continue
            trap = [(xa, ya_lo), (xb, yb_lo), (xb, yb_hi), (xa, ya_hi)]
            if cut_box is not None and cut_box[0] < xm < cut_box[2]:
                for sub in (_clip_convex_y(trap, cut_box[1], keep_le=True), _clip_convex_y(trap, cut_box[3], keep_le=False)):
                    cp = _make_convex_copper_poly(net, layer, sub)
                    if cp is not None:
                        pieces.append(cp)
            else:
                cp = _make_convex_copper_poly(net, layer, trap)
                if cp is not None:
                    pieces.append(cp)
    return pieces


def _pt_in_convex_poly(pt: Point, pts: list[Point]) -> bool:
    pos = False
    neg = False
    n = len(pts)
    for i in range(n):
        a = pts[i]
        b = pts[(i + 1) % n]
        cross = (b[0] - a[0]) * (pt[1] - a[1]) - (b[1] - a[1]) * (pt[0] - a[0])
        if cross > 1e-9:
            pos = True
        elif cross < -1e-9:
            neg = True
        if pos and neg:
            return False
    return True


def _pt_convex_poly_dist(pt: Point, poly: ConvexCopperPoly) -> float:
    if _in_box(pt, poly.bbox) and _pt_in_convex_poly(pt, poly.pts):
        return 0.0
    n = len(poly.pts)
    return min(_pt_seg_dist(pt, poly.pts[i], poly.pts[(i + 1) % n]) for i in range(n))


def _seg_convex_poly_dist(a: Point, b: Point, poly: ConvexCopperPoly) -> float:
    if (_in_box(a, poly.bbox) and _pt_in_convex_poly(a, poly.pts)) or (
        _in_box(b, poly.bbox) and _pt_in_convex_poly(b, poly.pts)
    ):
        return 0.0
    n = len(poly.pts)
    return min(_seg_seg_dist(a, b, poly.pts[i], poly.pts[(i + 1) % n]) for i in range(n))


def _box_convex_poly_dist(box: BBox, poly: ConvexCopperPoly) -> float:
    bd = _boxes_dist(box, poly.bbox)
    if bd > 0.5:
        return bd
    box_pts = [(box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3])]
    for bp in box_pts:
        if _in_box(bp, poly.bbox) and _pt_in_convex_poly(bp, poly.pts):
            return 0.0
    for pp in poly.pts:
        if _in_box(pp, box):
            return 0.0
    n = len(poly.pts)
    best = float("inf")
    for i in range(4):
        ba, bb = box_pts[i], box_pts[(i + 1) % 4]
        for j in range(n):
            d = _seg_seg_dist(ba, bb, poly.pts[j], poly.pts[(j + 1) % n])
            if d < best:
                best = d
                if best == 0.0:
                    return 0.0
    return best


def _convex_polys_dist(p1: ConvexCopperPoly, p2: ConvexCopperPoly) -> float:
    bd = _boxes_dist(p1.bbox, p2.bbox)
    if bd > 0.5:
        return bd
    for v in p1.pts:
        if _in_box(v, p2.bbox) and _pt_in_convex_poly(v, p2.pts):
            return 0.0
    for v in p2.pts:
        if _in_box(v, p1.bbox) and _pt_in_convex_poly(v, p1.pts):
            return 0.0
    n1, n2 = len(p1.pts), len(p2.pts)
    best = float("inf")
    for i in range(n1):
        a1, a2 = p1.pts[i], p1.pts[(i + 1) % n1]
        for j in range(n2):
            d = _seg_seg_dist(a1, a2, p2.pts[j], p2.pts[(j + 1) % n2])
            if d < best:
                best = d
                if best == 0.0:
                    return 0.0
    return best


def check_nopaste_hygiene(
    board: ParsedBoard,
    required_dnp_refs: list[str] | None = None,
    hand_solder_refs: list[str] | None = None,
) -> tuple[str, dict[str, Any]]:
    req_dnp = list(required_dnp_refs or [])
    hand_refs = list(hand_solder_refs or [])

    missing_dnp_refs = [r for r in req_dnp if r not in board.footprints]
    not_marked_dnp = [r for r in req_dnp if r in board.footprints and not board.footprints[r].is_dnp]
    missing_hand_refs = [r for r in hand_refs if r not in board.footprints]
    if missing_dnp_refs or missing_hand_refs:
        return "UNVERIFIED", {
            "missing_dnp_refs": missing_dnp_refs,
            "missing_hand_solder_refs": missing_hand_refs,
        }

    if board.has_unparsed_board_paste:
        return "UNVERIFIED", {"reason": "Board contains unparseable top-level paste-layer graphic"}

    all_dnp_refs = sorted(ref for ref, fp in board.footprints.items() if fp.is_dnp)
    checked_refs = sorted(set(all_dnp_refs) | set(req_dnp) | set(hand_refs))
    if not checked_refs:
        return "UNVERIFIED", {"reason": "No DNP or hand-solder footprints present to verify zero-paste hygiene"}

    def _pad_hits_board_paste(pad: PadPrim, bg: BoardPasteGraphic) -> bool:
        if pad.copper_layers == {"F.Cu"}:
            pad_sides = {"F.Paste"}
        elif pad.copper_layers == {"B.Cu"}:
            pad_sides = {"B.Paste"}
        else:
            pad_sides = {"F.Paste", "B.Paste"}
        if not (bg.paste_layers & pad_sides):
            return False
        pad_box = _expand_box(pad.bbox, 0.02)
        if _boxes_dist(pad_box, bg.bbox) > 0.0:
            return False
        for fb in bg.filled_boxes:
            if _boxes_dist(pad_box, fb) <= 0.0:
                return True
        for cc, cr in bg.filled_circles:
            if _pt_box_dist(cc, pad_box) <= cr:
                return True
        for sa, sb in bg.stroke_segs:
            if _seg_box_dist(sa, sb, pad_box) <= bg.stroke_half_width:
                return True
        for fpts in bg.filled_polys:
            for cp in _decompose_poly_outside_box("", "", fpts, cut_box=None):
                if _box_convex_poly_dist(pad_box, cp) <= bg.stroke_half_width:
                    return True
        return False

    def scan_paste_violations(b: ParsedBoard, refs: list[str]) -> list[str]:
        bad: list[str] = []
        for ref in refs:
            fp = b.footprints[ref]
            for pad in fp.pad_list:
                if pad.has_paste:
                    label = pad.number if pad.number else f"#{pad.pad_index}"
                    bad.append(f"{ref}.{label}@{pad.pad_index}")
            for g_desc in fp.paste_graphics:
                bad.append(f"{ref}.{g_desc}")
            if fp.pad_list and b.board_paste_graphics:
                for bg in b.board_paste_graphics:
                    if any(_pad_hits_board_paste(p, bg) for p in fp.pad_list):
                        bad.append(f"{ref}.{bg.label}")
        return bad

    empty_req = [ref for ref in sorted(set(req_dnp) | set(hand_refs)) if not board.footprints[ref].pad_list]
    if empty_req:
        return "UNVERIFIED", {"reason": f"Checked footprint(s) have 0 physical pads: {empty_req}"}
    probe_candidates = [ref for ref in checked_refs if board.footprints[ref].pad_list]
    if not probe_candidates:
        return "UNVERIFIED", {"reason": f"Checked footprint(s) have 0 physical pads: {checked_refs}"}

    mutated = copy.deepcopy(board)
    probe_ref = probe_candidates[0]
    probe_pad = mutated.footprints[probe_ref].pad_list[0]
    probe_label = f"{probe_ref}.{probe_pad.number if probe_pad.number else f'#{probe_pad.pad_index}'}@{probe_pad.pad_index}"
    probe_pad.has_paste = False
    probe_pad.layers.discard("F.Paste")
    probe_pad.layers.discard("B.Paste")
    if probe_label in scan_paste_violations(mutated, checked_refs):
        return "UNVERIFIED", {"reason": "Mutation self-test failed to clear probe pad baseline"}
    probe_pad.has_paste = True
    probe_pad.layers.add("F.Paste")
    if probe_label not in scan_paste_violations(mutated, checked_refs):
        return "UNVERIFIED", {"reason": "Mutation self-test failed to catch injected F.Paste pad"}
    probe_gfx_label = f"{probe_ref}.fp_rect@F.Paste#selftest"
    mutated.footprints[probe_ref].paste_graphics.append("fp_rect@F.Paste#selftest")
    if probe_gfx_label not in scan_paste_violations(mutated, checked_refs):
        return "UNVERIFIED", {"reason": "Mutation self-test failed to catch injected F.Paste footprint graphic"}
    probe_side = "B.Paste" if probe_pad.copper_layers == {"B.Cu"} else "F.Paste"
    pcx, pcy = probe_pad.center
    arc_s, arc_bb, arc_sag = _three_point_arc_geom(
        (pcx - 4.5, pcy - 2.5981), (pcx - 2.2235, pcy - 2.8978), (pcx - 4.5, pcy + 2.5981), steps=64
    )
    probe_arc_label = f"{probe_ref}.board_gr_arc@{probe_side}#selftest"
    mutated.board_paste_graphics.append(
        BoardPasteGraphic(
            label=f"board_gr_arc@{probe_side}#selftest",
            paste_layers={probe_side},
            bbox=_expand_box(arc_bb, 0.05),
            stroke_segs=arc_s,
            stroke_half_width=0.05 + arc_sag,
        )
    )
    if probe_arc_label not in scan_paste_violations(mutated, checked_refs):
        return "UNVERIFIED", {"reason": "Mutation self-test failed to catch injected board-level gr_arc paste graphic"}
    poly_pts_st = [(pcx - 3.0, pcy - 3.0), (pcx + 3.0, pcy - 3.0), (pcx + 3.0, pcy + 3.0), (pcx - 3.0, pcy + 3.0)]
    probe_poly_label = f"{probe_ref}.board_gr_poly@{probe_side}#selftest"
    mutated.board_paste_graphics.append(
        BoardPasteGraphic(
            label=f"board_gr_poly@{probe_side}#selftest",
            paste_layers={probe_side},
            bbox=(pcx - 3.0, pcy - 3.0, pcx + 3.0, pcy + 3.0),
            stroke_segs=[(poly_pts_st[k], poly_pts_st[(k + 1) % 4]) for k in range(4)],
            stroke_half_width=0.0,
            filled_polys=[poly_pts_st],
        )
    )
    if probe_poly_label not in scan_paste_violations(mutated, checked_refs):
        return "UNVERIFIED", {"reason": "Mutation self-test failed to catch injected board-level filled gr_poly paste graphic"}

    paste_violations = scan_paste_violations(board, checked_refs)
    if not_marked_dnp or paste_violations:
        return "BLOCKED", {
            "not_marked_dnp": not_marked_dnp,
            "unexpected_paste_pads": paste_violations,
            "checked_refs": checked_refs,
            "self_test_passed": True,
        }
    return "PASS", {
        "checked_dnp_refs": all_dnp_refs,
        "checked_hand_solder_refs": sorted(set(hand_refs)),
        "unexpected_paste_pads": [],
        "self_test_passed": True,
    }


def _copper_graph_reachability(
    pads: list[PadPrim],
    segs: list[TrackSeg],
    vias: list[ViaPrim],
    zone_polys: list[ZoneFillPoly],
    net_name: str,
    cut_box: BBox | None,
    cut_layers: set[str] | None = None,
) -> tuple[set[int], list[tuple[str, Any]]]:
    prims: list[tuple[str, Any]] = []
    for p_idx, p in enumerate(pads):
        if p_idx >= 2 and cut_box is not None:
            eff_p_cut = cut_layers if cut_layers is not None else set(p.copper_layers)
            rem_p_layers = set(p.copper_layers) - eff_p_cut
            cut_p_layers = set(p.copper_layers) & eff_p_cut
            if rem_p_layers:
                p_uncut = copy.copy(p)
                p_uncut.copper_layers = rem_p_layers
                prims.append(("pad", p_uncut))
            if cut_p_layers:
                if _boxes_dist(p.bbox, cut_box) > 0.0:
                    p_cut = copy.copy(p)
                    p_cut.copper_layers = cut_p_layers
                    prims.append(("pad", p_cut))
                else:
                    for cl in sorted(cut_p_layers):
                        for cp in _decompose_poly_outside_box(net_name, cl, p.poly_pts, cut_box):
                            prims.append(("zone_poly", cp))
        else:
            prims.append(("pad", p))
    for s in segs:
        if cut_box is not None and (cut_layers is None or s.layer in cut_layers):
            if _seg_box_dist(s.start, s.end, cut_box) > s.half_width:
                if math.hypot(s.end[0] - s.start[0], s.end[1] - s.start[1]) > 1e-6:
                    prims.append(("seg", s))
                elif s.half_width > 1e-5:
                    for cp in _decompose_poly_outside_box(net_name, s.layer, _track_capsule_pts(s.start, s.end, s.half_width), None):
                        prims.append(("zone_poly", cp))
            else:
                cap_pts = _track_capsule_pts(s.start, s.end, s.half_width)
                for cp in _decompose_poly_outside_box(net_name, s.layer, cap_pts, cut_box):
                    prims.append(("zone_poly", cp))
        else:
            if math.hypot(s.end[0] - s.start[0], s.end[1] - s.start[1]) > 1e-6:
                prims.append(("seg", s))
            elif s.half_width > 1e-5:
                for cp in _decompose_poly_outside_box(net_name, s.layer, _track_capsule_pts(s.start, s.end, s.half_width), None):
                    prims.append(("zone_poly", cp))
    for v in vias:
        if cut_box is not None and _pt_box_dist(v.center, cut_box) <= v.radius:
            eff_v_cut = cut_layers if cut_layers is not None else set(v.copper_layers)
            rem_layers = set(v.copper_layers) - eff_v_cut
            cut_v_layers = set(v.copper_layers) & eff_v_cut
            if rem_layers:
                prims.append(
                    (
                        "via",
                        ViaPrim(
                            net=v.net,
                            center=v.center,
                            radius=v.radius,
                            drill_radius=v.drill_radius,
                            copper_layers=rem_layers,
                        ),
                    )
                )
            if cut_v_layers:
                v_ring = [
                    (
                        v.center[0] + v.radius * math.cos(2.0 * math.pi * k / 24.0),
                        v.center[1] + v.radius * math.sin(2.0 * math.pi * k / 24.0),
                    )
                    for k in range(24)
                ]
                for cl in sorted(cut_v_layers):
                    for cp in _decompose_poly_outside_box(net_name, cl, v_ring, cut_box):
                        prims.append(("zone_poly", cp))
                if not _in_box(v.center, cut_box):
                    safe_r = max(1e-4, min(v.radius, _pt_box_dist(v.center, cut_box) - 1e-4))
                    prims.append(
                        (
                            "via",
                            ViaPrim(
                                net=v.net,
                                center=v.center,
                                radius=safe_r,
                                drill_radius=min(v.drill_radius, safe_r),
                                copper_layers=set(v.copper_layers),
                            ),
                        )
                    )
        else:
            prims.append(("via", v))
    for zp in zone_polys:
        eff_cut = cut_box if (cut_box is not None and (cut_layers is None or zp.layer in cut_layers)) else None
        for cp in _decompose_poly_outside_box(net_name, zp.layer, zp.pts, eff_cut):
            prims.append(("zone_poly", cp))

    eps = 0.005
    adj: dict[int, set[int]] = collections.defaultdict(set)
    n = len(prims)
    for i in range(n):
        ki, oi = prims[i]
        for j in range(i + 1, n):
            kj, oj = prims[j]
            touch = False
            if ki == "seg" and kj == "seg":
                if oi.layer == oj.layer and _seg_seg_dist(oi.start, oi.end, oj.start, oj.end) <= oi.half_width + oj.half_width + eps:
                    touch = True
            elif ki == "seg" and kj == "via":
                if oi.layer in oj.copper_layers and _pt_seg_dist(oj.center, oi.start, oi.end) <= oi.half_width + oj.radius + eps:
                    touch = True
            elif ki == "via" and kj == "seg":
                if oj.layer in oi.copper_layers and _pt_seg_dist(oi.center, oj.start, oj.end) <= oi.radius + oj.half_width + eps:
                    touch = True
            elif ki == "via" and kj == "via":
                if (oi.copper_layers & oj.copper_layers) and math.hypot(oi.center[0] - oj.center[0], oi.center[1] - oj.center[1]) <= oi.radius + oj.radius + eps:
                    touch = True
            elif ki == "pad" and kj == "seg":
                if oj.layer in oi.copper_layers:
                    p_poly = ConvexCopperPoly(net=oi.net, layer=oj.layer, pts=oi.poly_pts, bbox=oi.bbox, centroid=oi.center)
                    if _seg_convex_poly_dist(oj.start, oj.end, p_poly) <= oj.half_width + eps:
                        touch = True
            elif ki == "seg" and kj == "pad":
                if oi.layer in oj.copper_layers:
                    p_poly = ConvexCopperPoly(net=oj.net, layer=oi.layer, pts=oj.poly_pts, bbox=oj.bbox, centroid=oj.center)
                    if _seg_convex_poly_dist(oi.start, oi.end, p_poly) <= oi.half_width + eps:
                        touch = True
            elif ki == "pad" and kj == "via":
                if oi.copper_layers & oj.copper_layers:
                    p_poly = ConvexCopperPoly(net=oi.net, layer="", pts=oi.poly_pts, bbox=oi.bbox, centroid=oi.center)
                    if _pt_convex_poly_dist(oj.center, p_poly) <= oj.radius + eps:
                        touch = True
            elif ki == "via" and kj == "pad":
                if oi.copper_layers & oj.copper_layers:
                    p_poly = ConvexCopperPoly(net=oj.net, layer="", pts=oj.poly_pts, bbox=oj.bbox, centroid=oj.center)
                    if _pt_convex_poly_dist(oi.center, p_poly) <= oi.radius + eps:
                        touch = True
            elif ki == "pad" and kj == "pad":
                if oi.copper_layers & oj.copper_layers:
                    p1 = ConvexCopperPoly(net=oi.net, layer="", pts=oi.poly_pts, bbox=oi.bbox, centroid=oi.center)
                    p2 = ConvexCopperPoly(net=oj.net, layer="", pts=oj.poly_pts, bbox=oj.bbox, centroid=oj.center)
                    if _convex_polys_dist(p1, p2) <= eps:
                        touch = True
            elif ki == "zone_poly" and kj == "zone_poly":
                if oi.layer == oj.layer and _convex_polys_dist(oi, oj) <= eps:
                    touch = True
            elif ki == "seg" and kj == "zone_poly":
                if oi.layer == oj.layer and _seg_convex_poly_dist(oi.start, oi.end, oj) <= oi.half_width + eps:
                    touch = True
            elif ki == "zone_poly" and kj == "seg":
                if oi.layer == oj.layer and _seg_convex_poly_dist(oj.start, oj.end, oi) <= oj.half_width + eps:
                    touch = True
            elif ki == "via" and kj == "zone_poly":
                if oj.layer in oi.copper_layers and _pt_convex_poly_dist(oi.center, oj) <= oi.radius + eps:
                    touch = True
            elif ki == "zone_poly" and kj == "via":
                if oi.layer in oj.copper_layers and _pt_convex_poly_dist(oj.center, oi) <= oj.radius + eps:
                    touch = True
            elif ki == "pad" and kj == "zone_poly":
                if oj.layer in oi.copper_layers:
                    p_poly = ConvexCopperPoly(net=oi.net, layer=oj.layer, pts=oi.poly_pts, bbox=oi.bbox, centroid=oi.center)
                    if _convex_polys_dist(p_poly, oj) <= eps:
                        touch = True
            elif ki == "zone_poly" and kj == "pad":
                if oi.layer in oj.copper_layers:
                    p_poly = ConvexCopperPoly(net=oj.net, layer=oi.layer, pts=oj.poly_pts, bbox=oj.bbox, centroid=oj.center)
                    if _convex_polys_dist(oi, p_poly) <= eps:
                        touch = True
            if touch:
                adj[i].add(j)
                adj[j].add(i)

    seen = {0}
    q = collections.deque([0])
    while q:
        cur = q.popleft()
        for nxt in adj[cur]:
            if nxt not in seen:
                seen.add(nxt)
                q.append(nxt)
    return seen, prims


def check_kelvin_star_isolation(
    board: ParsedBoard,
    sense_pad_id: tuple[str, str],
    load_pad_id: tuple[str, str],
    star_pad_id: tuple[str, str],
    allowed_sense_layers: list[str] | None = None,
    forbid_sense_vias: bool = False,
) -> tuple[str, dict[str, Any]]:
    if len({sense_pad_id, load_pad_id, star_pad_id}) != 3:
        return "UNVERIFIED", {"reason": "sense_pad, load_pad, and star_pad must be three distinct pads"}

    resolved: list[PadPrim] = []
    for ref, pnum in (sense_pad_id, load_pad_id, star_pad_id):
        fp = board.footprints.get(ref)
        if fp is None:
            return "UNVERIFIED", {"reason": f"Missing footprint {ref}"}
        matches = [p for p in fp.pad_list if p.number == pnum]
        if len(matches) != 1:
            return "UNVERIFIED", {"reason": f"Pad {ref}.{pnum} must resolve to exactly 1 physical pad, got {len(matches)}"}
        resolved.append(matches[0])
    sense_pad, load_pad, star_pad = resolved
    if len({(sense_pad.ref, sense_pad.pad_index), (load_pad.ref, load_pad.pad_index), (star_pad.ref, star_pad.pad_index)}) != 3:
        return "UNVERIFIED", {"reason": "sense_pad, load_pad, and star_pad must be three distinct physical pads"}
    if not sense_pad.net or len({sense_pad.net, load_pad.net, star_pad.net}) != 1:
        return "UNVERIFIED", {
            "reason": f"Pads must share one non-empty net: got {(sense_pad.net, load_pad.net, star_pad.net)}"
        }
    if not sense_pad.copper_layers or not load_pad.copper_layers or not star_pad.copper_layers:
        return "UNVERIFIED", {"reason": "sense_pad, load_pad, and star_pad must each reside on at least one copper layer"}

    if board.raw_copper_graphics_layers:
        return "UNVERIFIED", {
            "reason": f"Board contains unmodeled raw copper graphics on {sorted(board.raw_copper_graphics_layers)}"
        }
    net_name = sense_pad.net
    unmodeled_pads = [
        f"{p.ref}.{p.number or p.pad_index}"
        for fp in board.footprints.values()
        for p in fp.pad_list
        if p.has_unmodeled_copper and (p.net == net_name or not p.net)
    ]
    if unmodeled_pads:
        return "UNVERIFIED", {
            "reason": f"Unmodeled pad copper geometry present on {unmodeled_pads}"
        }
    rot_mod = star_pad.rot_deg % 90.0
    if not (star_pad.shape == "circle" and abs(star_pad.size[0] - star_pad.size[1]) <= 1e-4) and min(rot_mod, 90.0 - rot_mod) > 1e-2:
        return "UNVERIFIED", {
            "reason": f"Non-axis-aligned star_pad rotation ({star_pad.rot_deg} deg) requires rotated cutout audit"
        }
    net_zones = [z for z in board.zones if net_name in z.nets or z.unknown_net or not z.nets]
    if any(z.is_unfilled_or_unparsed or z.unknown_net for z in net_zones):
        return "UNVERIFIED", {
            "reason": f"Copper zone on net {net_name} has missing/unfilled or unparseable filled_polygon geometry"
        }
    net_zone_polys = [fp for z in net_zones for fp in z.filled_polys]
    net_segs = [s for s in board.segments if s.net == net_name]
    net_vias = [v for v in board.vias if v.net == net_name]
    other_net_pads = [
        p
        for fp in board.footprints.values()
        for p in fp.pad_list
        if p.net == net_name and (p.ref, p.pad_index) not in {(sense_pad.ref, sense_pad.pad_index), (load_pad.ref, load_pad.pad_index), (star_pad.ref, star_pad.pad_index)}
    ]
    endpoint_pads = [sense_pad, load_pad] + other_net_pads
    intact_pads = [sense_pad, load_pad, star_pad] + other_net_pads

    seen_intact, _ = _copper_graph_reachability(intact_pads, net_segs, net_vias, net_zone_polys, net_name, cut_box=None)
    if 1 not in seen_intact:
        return "UNVERIFIED", {"reason": f"Intact copper path missing between {sense_pad_id} and {load_pad_id} on net {net_name}"}

    cut_box = _expand_box(star_pad.bbox, 0.01)
    cut_layers = set(star_pad.copper_layers)
    if ((sense_pad.copper_layers & cut_layers) and _boxes_dist(sense_pad.bbox, cut_box) <= 0.0) or (
        (load_pad.copper_layers & cut_layers) and _boxes_dist(load_pad.bbox, cut_box) <= 0.0
    ):
        return "UNVERIFIED", {"reason": "sense_pad or load_pad physically overlaps star_pad cutout box"}
    seen_cut, cut_prims = _copper_graph_reachability(
        endpoint_pads, net_segs, net_vias, net_zone_polys, net_name, cut_box=cut_box, cut_layers=cut_layers
    )
    shared_outside_star = 1 in seen_cut

    sense_branch_vias: list[Point] = []
    wrong_sense_layers: list[str] = []
    for idx in seen_cut:
        kind, obj = cut_prims[idx]
        if kind == "via":
            if not _in_box(obj.center, cut_box):
                sense_branch_vias.append(obj.center)
            if allowed_sense_layers is not None:
                for vl in obj.copper_layers:
                    if vl not in allowed_sense_layers:
                        wrong_sense_layers.append(vl)
        elif kind in ("seg", "zone_poly") and allowed_sense_layers is not None and obj.layer not in allowed_sense_layers:
            wrong_sense_layers.append(obj.layer)

    sense_anchor: Point = sense_pad.center
    sense_layer = next(iter(sorted(sense_pad.copper_layers)), board.copper_stack[0])
    for idx in seen_cut:
        kind, obj = cut_prims[idx]
        if kind == "seg":
            sense_anchor = ((obj.start[0] + obj.end[0]) * 0.5, (obj.start[1] + obj.end[1]) * 0.5)
            sense_layer = obj.layer
            break
        elif kind == "zone_poly":
            sense_anchor = obj.centroid
            sense_layer = obj.layer

    load_seen, load_prims = _copper_graph_reachability(
        [load_pad, sense_pad] + other_net_pads,
        net_segs,
        net_vias,
        net_zone_polys,
        net_name,
        cut_box=cut_box,
        cut_layers=cut_layers,
    )
    load_anchor: Point = load_pad.center
    load_layer = next(iter(sorted(load_pad.copper_layers)), board.copper_stack[0])
    for idx in load_seen:
        kind, obj = load_prims[idx]
        if kind == "seg":
            load_anchor = ((obj.start[0] + obj.end[0]) * 0.5, (obj.start[1] + obj.end[1]) * 0.5)
            load_layer = obj.layer
            break
        elif kind == "zone_poly":
            load_anchor = obj.centroid
            load_layer = obj.layer

    outer = _expand_box(cut_box, 0.80)
    ring_pts = [
        (outer[0], outer[1]),
        (outer[2], outer[1]),
        (outer[2], outer[3]),
        (outer[0], outer[3]),
    ]

    def spoke_to_ring(pt: Point, anchor_layer: str) -> Point | None:
        if anchor_layer not in cut_layers:
            return min(ring_pts, key=lambda c: math.hypot(c[0] - pt[0], c[1] - pt[1]))
        return min(
            (
                c
                for c in ring_pts
                if len(clip_segment_outside_box(pt, c, cut_box)) == 1
                and math.hypot(
                    clip_segment_outside_box(pt, c, cut_box)[0][0][0] - pt[0],
                    clip_segment_outside_box(pt, c, cut_box)[0][0][1] - pt[1],
                )
                < 1e-5
                and math.hypot(
                    clip_segment_outside_box(pt, c, cut_box)[0][1][0] - c[0],
                    clip_segment_outside_box(pt, c, cut_box)[0][1][1] - c[1],
                )
                < 1e-5
            ),
            key=lambda c: math.hypot(c[0] - pt[0], c[1] - pt[1]),
            default=None,
        )

    p_a = spoke_to_ring(sense_anchor, sense_layer)
    p_b = spoke_to_ring(load_anchor, load_layer)
    if p_a is None or p_b is None:
        return "UNVERIFIED", {"reason": "Sense or load anchor lies inside star_pad cutout box"}
    bridge_segs = list(net_segs) + [
        TrackSeg(net=net_name, layer=sense_layer, start=sense_anchor, end=p_a, half_width=0.05),
        TrackSeg(net=net_name, layer=load_layer, start=p_b, end=load_anchor, half_width=0.05),
    ]
    for idx_r in range(4):
        bridge_segs.append(
            TrackSeg(
                net=net_name,
                layer=sense_layer,
                start=ring_pts[idx_r],
                end=ring_pts[(idx_r + 1) % 4],
                half_width=0.05,
            )
        )
    bridge_vias = list(net_vias)
    if sense_layer != load_layer:
        bridge_vias.append(ViaPrim(net=net_name, center=p_b, radius=0.20, drill_radius=0.10, copper_layers={sense_layer, load_layer}))
    seen_mut, _ = _copper_graph_reachability(
        endpoint_pads, bridge_segs, bridge_vias, net_zone_polys, net_name, cut_box=cut_box, cut_layers=cut_layers
    )
    if 1 not in seen_mut:
        return "UNVERIFIED", {"reason": "Kelvin mutation self-test failed to detect injected mid-segment detour bridge"}

    violations: list[str] = []
    if shared_outside_star:
        violations.append(f"Shared copper detected between {sense_pad_id} and {load_pad_id} outside star pad {star_pad_id}")
    if forbid_sense_vias and sense_branch_vias:
        violations.append(f"Forbidden via(s) on sense branch: {sense_branch_vias}")
    if wrong_sense_layers:
        violations.append(f"Sense branch left allowed layers {allowed_sense_layers}: {sorted(set(wrong_sense_layers))}")

    return ("BLOCKED" if violations else "PASS"), {
        "net": net_name,
        "sense_pad": f"{sense_pad.ref}.{sense_pad.number}",
        "load_pad": f"{load_pad.ref}.{load_pad.number}",
        "star_pad": f"{star_pad.ref}.{star_pad.number}",
        "violations": violations,
        "sense_branch_vias": len(sense_branch_vias),
        "self_test_passed": True,
    }


def _merge_intervals(intervals: list[tuple[float, float]]) -> float:
    if not intervals:
        return 0.0
    ordered = sorted(intervals)
    cur_lo, cur_hi = ordered[0]
    total = 0.0
    for lo, hi in ordered[1:]:
        if lo <= cur_hi + 1e-6:
            cur_hi = max(cur_hi, hi)
        else:
            total += max(0.0, cur_hi - cur_lo)
            cur_lo, cur_hi = lo, hi
    total += max(0.0, cur_hi - cur_lo)
    return total


def _merge_collinear_net_segments(segs: list[TrackSeg]) -> list[TrackSeg]:
    by_key: dict[tuple[str, str], list[TrackSeg]] = collections.defaultdict(list)
    for s in segs:
        if math.hypot(s.end[0] - s.start[0], s.end[1] - s.start[1]) > 1e-5:
            by_key[(s.net, s.layer)].append(s)

    merged_all: list[TrackSeg] = []
    for (net, layer), group in by_key.items():
        used = [False] * len(group)
        for i, base in enumerate(group):
            if used[i]:
                continue
            dx, dy = base.end[0] - base.start[0], base.end[1] - base.start[1]
            ln = math.hypot(dx, dy)
            ux, uy = dx / ln, dy / ln
            if ux < -1e-6 or (abs(ux) <= 1e-6 and uy < 0.0):
                ux, uy = -ux, -uy
            origin = base.start
            t_a = 0.0
            t_b = (base.end[0] - origin[0]) * ux + (base.end[1] - origin[1]) * uy
            spans: list[tuple[float, float, float]] = [(min(t_a, t_b), max(t_a, t_b), base.half_width)]
            used[i] = True
            for j in range(i + 1, len(group)):
                if used[j]:
                    continue
                cand = group[j]
                cdx, cdy = cand.end[0] - cand.start[0], cand.end[1] - cand.start[1]
                cln = math.hypot(cdx, cdy)
                cos_t = abs(cdx * ux + cdy * uy) / cln
                if cos_t < 0.99995:
                    continue
                perp_start = abs((cand.start[0] - origin[0]) * (-uy) + (cand.start[1] - origin[1]) * ux)
                perp_end = abs((cand.end[0] - origin[0]) * (-uy) + (cand.end[1] - origin[1]) * ux)
                if max(perp_start, perp_end) > 0.002:
                    continue
                c1 = (cand.start[0] - origin[0]) * ux + (cand.start[1] - origin[1]) * uy
                c2 = (cand.end[0] - origin[0]) * ux + (cand.end[1] - origin[1]) * uy
                spans.append((min(c1, c2), max(c1, c2), cand.half_width))
                used[j] = True
            spans.sort()
            cur_lo, cur_hi, cur_hw = spans[0]
            for lo, hi, hw in spans[1:]:
                if lo <= cur_hi + 1e-4:
                    cur_hi = max(cur_hi, hi)
                    cur_hw = max(cur_hw, hw)
                else:
                    merged_all.append(
                        TrackSeg(
                            net=net,
                            layer=layer,
                            start=(origin[0] + cur_lo * ux, origin[1] + cur_lo * uy),
                            end=(origin[0] + cur_hi * ux, origin[1] + cur_hi * uy),
                            half_width=cur_hw,
                        )
                    )
                    cur_lo, cur_hi, cur_hw = lo, hi, hw
            merged_all.append(
                TrackSeg(
                    net=net,
                    layer=layer,
                    start=(origin[0] + cur_lo * ux, origin[1] + cur_lo * uy),
                    end=(origin[0] + cur_hi * ux, origin[1] + cur_hi * uy),
                    half_width=cur_hw,
                )
            )
    return merged_all


def _merge_intervals_with_perp(spans: list[tuple[float, float, float]]) -> list[tuple[float, float, float]]:
    if not spans:
        return []
    ordered = sorted(spans, key=lambda item: (item[0], item[1]))
    out: list[tuple[float, float, float]] = []
    cur_lo, cur_hi, cur_mp = ordered[0]
    for lo, hi, mp in ordered[1:]:
        if lo <= cur_hi + 1e-6:
            cur_hi = max(cur_hi, hi)
            cur_mp = min(cur_mp, mp)
        else:
            if cur_hi - cur_lo > 1e-4:
                out.append((cur_lo, cur_hi, cur_mp))
            cur_lo, cur_hi, cur_mp = lo, hi, mp
    if cur_hi - cur_lo > 1e-4:
        out.append((cur_lo, cur_hi, cur_mp))
    return out


def _component_coupled_length(comp_pieces: list[tuple[Point, Point, float, float, float]]) -> float:
    by_sector: dict[int, list[tuple[Point, Point, float]]] = collections.defaultdict(list)
    for pa, pb, ln, _, _ in comp_pieces:
        ang = math.atan2(pb[1] - pa[1], pb[0] - pa[0])
        if ang < 0.0:
            ang += math.pi
        if ang >= math.pi:
            ang -= math.pi
        sec = min(5, int(ang / (math.pi / 6.0)))
        by_sector[sec].append((pa, pb, ln))
    total_len = 0.0
    for sec, plist in by_sector.items():
        wx, wy = 0.0, 0.0
        for pa, pb, _ in plist:
            dx, dy = pb[0] - pa[0], pb[1] - pa[1]
            if dx < -1e-9 or (abs(dx) <= 1e-9 and dy < 0.0):
                dx, dy = -dx, -dy
            wx += dx
            wy += dy
        wlen = math.hypot(wx, wy)
        if wlen <= 1e-9:
            mid_ang = (sec + 0.5) * (math.pi / 6.0)
            dux, duy = math.cos(mid_ang), math.sin(mid_ang)
        else:
            dux, duy = wx / wlen, wy / wlen
        spans: list[tuple[float, float]] = []
        for pa, pb, _ in plist:
            t1 = pa[0] * dux + pa[1] * duy
            t2 = pb[0] * dux + pb[1] * duy
            spans.append((min(t1, t2), max(t1, t2)))
        total_len += _merge_intervals(spans)
    return total_len


def _scan_parallel_pairs(
    victim_segs: list[TrackSeg],
    aggressor_segs: list[TrackSeg],
    layer_pairs: set[tuple[str, str]],
    max_perp_mm: float,
    max_parallel_mm: float,
    victim_polys: list[ConvexCopperPoly] | None = None,
    aggressor_polys: list[ConvexCopperPoly] | None = None,
) -> list[dict[str, Any]]:
    best_by_pair: dict[tuple[str, str, str, str], tuple[float, float]] = {}

    def record_hit(v_net: str, v_layer: str, a_net: str, a_layer: str, ov: float, min_perp: float) -> None:
        if ov <= max_parallel_mm:
            return
        key = (v_net, v_layer, a_net, a_layer)
        prev = best_by_pair.get(key)
        if prev is None or ov > prev[0] or (abs(ov - prev[0]) <= 1e-6 and min_perp < prev[1]):
            best_by_pair[key] = (ov, min_perp)

    merged_victims = _merge_collinear_net_segments(victim_segs)
    merged_aggressors = _merge_collinear_net_segments(aggressor_segs)
    vic_polys = victim_polys or []
    agg_polys = aggressor_polys or []

    def scan_directed(
        pri_segs: list[TrackSeg],
        sec_segs: list[TrackSeg],
        sec_polys: list[ConvexCopperPoly],
        pri_is_victim: bool,
    ) -> None:
        pri_by_nl: dict[tuple[str, str], list[TrackSeg]] = collections.defaultdict(list)
        for s in pri_segs:
            pri_by_nl[(s.net, s.layer)].append(s)
        sec_segs_by_nl: dict[tuple[str, str], list[TrackSeg]] = collections.defaultdict(list)
        for s in sec_segs:
            sec_segs_by_nl[(s.net, s.layer)].append(s)
        sec_polys_by_nl: dict[tuple[str, str], list[ConvexCopperPoly]] = collections.defaultdict(list)
        for cp in sec_polys:
            sec_polys_by_nl[(cp.net, cp.layer)].append(cp)
        all_sec_keys = sorted(set(sec_segs_by_nl.keys()) | set(sec_polys_by_nl.keys()))

        for (p_net, p_layer), p_list in pri_by_nl.items():
            for s_net, s_layer in all_sec_keys:
                if s_net == p_net:
                    continue
                if (p_layer, s_layer) not in layer_pairs and (s_layer, p_layer) not in layer_pairs:
                    continue
                s_list = sec_segs_by_nl.get((s_net, s_layer), [])
                sp_list = sec_polys_by_nl.get((s_net, s_layer), [])
                coupled_pieces: list[tuple[Point, Point, float, float, float]] = []
                for v in p_list:
                    vdx, vdy = v.end[0] - v.start[0], v.end[1] - v.start[1]
                    lv = math.hypot(vdx, vdy)
                    if lv <= 1e-4:
                        continue
                    ux, uy = vdx / lv, vdy / lv
                    raw_spans: list[tuple[float, float, float]] = []
                    for a in s_list:
                        adx, ady = a.end[0] - a.start[0], a.end[1] - a.start[1]
                        la = math.hypot(adx, ady)
                        if la <= 1e-4:
                            continue
                        cos_t = abs(vdx * adx + vdy * ady) / (lv * la)
                        if cos_t < 0.95:
                            continue
                        t1 = (a.start[0] - v.start[0]) * ux + (a.start[1] - v.start[1]) * uy
                        t2 = (a.end[0] - v.start[0]) * ux + (a.end[1] - v.start[1]) * uy
                        p1 = (a.start[0] - v.start[0]) * (-uy) + (a.start[1] - v.start[1]) * ux
                        p2 = (a.end[0] - v.start[0]) * (-uy) + (a.end[1] - v.start[1]) * ux
                        u_lo, u_hi = 0.0, 1.0
                        dp = p2 - p1
                        if abs(dp) < 1e-12:
                            if abs(p1) > max_perp_mm:
                                continue
                        else:
                            r1 = (-max_perp_mm - p1) / dp
                            r2 = (max_perp_mm - p1) / dp
                            u_lo = max(u_lo, min(r1, r2))
                            u_hi = min(u_hi, max(r1, r2))
                            if u_lo >= u_hi:
                                continue
                        c_t1 = t1 + u_lo * (t2 - t1)
                        c_t2 = t1 + u_hi * (t2 - t1)
                        lo, hi = max(0.0, min(c_t1, c_t2)), min(lv, max(c_t1, c_t2))
                        if hi - lo > 1e-4:
                            c_p1 = p1 + u_lo * dp
                            c_p2 = p1 + u_hi * dp
                            min_perp = 0.0 if c_p1 * c_p2 <= 0.0 else min(abs(c_p1), abs(c_p2))
                            raw_spans.append((lo, hi, min_perp))
                    for cp in sp_list:
                        local_pts = [
                            ((pt[0] - v.start[0]) * ux + (pt[1] - v.start[1]) * uy, (pt[0] - v.start[0]) * (-uy) + (pt[1] - v.start[1]) * ux)
                            for pt in cp.pts
                        ]
                        clipped = _clip_convex_y(_clip_convex_y(local_pts, max_perp_mm, keep_le=True), -max_perp_mm, keep_le=False)
                        if len(clipped) >= 3:
                            ts = [pt[0] for pt in clipped]
                            ps = [pt[1] for pt in clipped]
                            lo, hi = max(0.0, min(ts)), min(lv, max(ts))
                            if hi - lo > 1e-4:
                                min_p, max_p = min(ps), max(ps)
                                min_perp = 0.0 if min_p <= 0.0 <= max_p else min(abs(min_p), abs(max_p))
                                raw_spans.append((lo, hi, min_perp))
                    for m_lo, m_hi, m_mp in _merge_intervals_with_perp(raw_spans):
                        pa = (v.start[0] + m_lo * ux, v.start[1] + m_lo * uy)
                        pb = (v.start[0] + m_hi * ux, v.start[1] + m_hi * uy)
                        coupled_pieces.append((pa, pb, m_hi - m_lo, v.half_width, m_mp))

                if not coupled_pieces:
                    continue
                m_cnt = len(coupled_pieces)
                visited = [False] * m_cnt
                for start_idx in range(m_cnt):
                    if visited[start_idx]:
                        continue
                    visited[start_idx] = True
                    q = collections.deque([start_idx])
                    comp_items: list[tuple[Point, Point, float, float, float]] = []
                    comp_mp = float("inf")
                    while q:
                        cur_i = q.popleft()
                        item_i = coupled_pieces[cur_i]
                        pa_i, pb_i, _, hw_i, mp_i = item_i
                        comp_items.append(item_i)
                        comp_mp = min(comp_mp, mp_i)
                        for nxt_j in range(m_cnt):
                            if visited[nxt_j]:
                                continue
                            pa_j, pb_j, _, hw_j, _ = coupled_pieces[nxt_j]
                            if _seg_seg_dist(pa_i, pb_i, pa_j, pb_j) <= hw_i + hw_j + 0.05:
                                visited[nxt_j] = True
                                q.append(nxt_j)
                    comp_len = _component_coupled_length(comp_items)
                    if pri_is_victim:
                        record_hit(p_net, p_layer, s_net, s_layer, comp_len, comp_mp)
                    else:
                        record_hit(s_net, s_layer, p_net, p_layer, comp_len, comp_mp)

    scan_directed(merged_victims, merged_aggressors, agg_polys, pri_is_victim=True)
    scan_directed(merged_aggressors, merged_victims, vic_polys, pri_is_victim=False)

    def _closest_pt_on_seg(pt: Point, a: Point, b: Point) -> Point:
        dx, dy = b[0] - a[0], b[1] - a[1]
        l2 = dx * dx + dy * dy
        if l2 <= 1e-18:
            return a
        u = max(0.0, min(1.0, ((pt[0] - a[0]) * dx + (pt[1] - a[1]) * dy) / l2))
        return (a[0] + u * dx, a[1] + u * dy)

    def _closest_pts_disjoint_polys(vp: ConvexCopperPoly, ap: ConvexCopperPoly) -> tuple[float, Point, Point]:
        best_d = float("inf")
        best_qv = vp.pts[0]
        best_qa = ap.pts[0]
        na = len(ap.pts)
        nv = len(vp.pts)
        for pv in vp.pts:
            for j in range(na):
                q = _closest_pt_on_seg(pv, ap.pts[j], ap.pts[(j + 1) % na])
                d = math.hypot(q[0] - pv[0], q[1] - pv[1])
                if d < best_d:
                    best_d, best_qv, best_qa = d, pv, q
        for pa in ap.pts:
            for i in range(nv):
                q = _closest_pt_on_seg(pa, vp.pts[i], vp.pts[(i + 1) % nv])
                d = math.hypot(pa[0] - q[0], pa[1] - q[1])
                if d < best_d:
                    best_d, best_qv, best_qa = d, q, pa
        return best_d, best_qv, best_qa

    def _separating_normal_for_touching(vp: ConvexCopperPoly, ap: ConvexCopperPoly) -> Point:
        best_gap = -float("inf")
        best_n: Point | None = None
        for poly, sign in ((vp, 1.0), (ap, -1.0)):
            m = len(poly.pts)
            for idx_e in range(m):
                p1, p2 = poly.pts[idx_e], poly.pts[(idx_e + 1) % m]
                edx, edy = p2[0] - p1[0], p2[1] - p1[1]
                eln = math.hypot(edx, edy)
                if eln <= 1e-12:
                    continue
                cnx, cny = sign * (edy / eln), sign * (-edx / eln)
                v_hi = max(pt[0] * cnx + pt[1] * cny for pt in vp.pts)
                a_lo = min(pt[0] * cnx + pt[1] * cny for pt in ap.pts)
                gap = a_lo - v_hi
                if gap > best_gap:
                    best_gap = gap
                    best_n = (cnx, cny)
        if best_n is not None and best_gap >= -1e-5:
            return best_n
        cdx = ap.centroid[0] - vp.centroid[0]
        cdy = ap.centroid[1] - vp.centroid[1]
        cln = math.hypot(cdx, cdy)
        return (cdx / cln, cdy / cln) if cln > 1e-9 else (0.0, 1.0)

    if vic_polys and agg_polys:
        inter_by_pair: dict[tuple[str, str, str, str], list[list[Point]]] = collections.defaultdict(list)
        near_pieces_by_pair: dict[tuple[str, str, str, str], list[tuple[Point, Point, float, float, float]]] = collections.defaultdict(list)
        for vp in vic_polys:
            for ap in agg_polys:
                if vp.net == ap.net:
                    continue
                if (vp.layer, ap.layer) not in layer_pairs and (ap.layer, vp.layer) not in layer_pairs:
                    continue
                b_dist = _boxes_dist(vp.bbox, ap.bbox)
                if b_dist > max_perp_mm:
                    continue
                ip = _intersect_convex_polys(vp.pts, ap.pts) if b_dist <= 0.0 else []
                if ip:
                    inter_by_pair[(vp.net, vp.layer, ap.net, ap.layer)].append(ip)
                    continue
                d_min, q_v, q_a = _closest_pts_disjoint_polys(vp, ap)
                if d_min > max_perp_mm:
                    continue
                if d_min > 1e-7:
                    nx_p, ny_p = (q_a[0] - q_v[0]) / d_min, (q_a[1] - q_v[1]) / d_min
                else:
                    nx_p, ny_p = _separating_normal_for_touching(vp, ap)
                ux_p, uy_p = -ny_p, nx_p
                v_ts = [pt[0] * ux_p + pt[1] * uy_p for pt in vp.pts]
                a_ts = [pt[0] * ux_p + pt[1] * uy_p for pt in ap.pts]
                ov_lo, ov_hi = max(min(v_ts), min(a_ts)), min(max(v_ts), max(a_ts))
                if ov_hi - ov_lo > 1e-4:
                    v_p_hi = max(pt[0] * nx_p + pt[1] * ny_p for pt in vp.pts)
                    a_p_lo = min(pt[0] * nx_p + pt[1] * ny_p for pt in ap.pts)
                    p_mid = 0.5 * (v_p_hi + a_p_lo)
                    pa_m = (ov_lo * ux_p + p_mid * nx_p, ov_lo * uy_p + p_mid * ny_p)
                    pb_m = (ov_hi * ux_p + p_mid * nx_p, ov_hi * uy_p + p_mid * ny_p)
                    near_pieces_by_pair[(vp.net, vp.layer, ap.net, ap.layer)].append(
                        (pa_m, pb_m, ov_hi - ov_lo, max(d_min * 0.5, 0.05), d_min)
                    )
        for (v_net, v_layer, a_net, a_layer), np_list in near_pieces_by_pair.items():
            np_cnt = len(np_list)
            np_vis = [False] * np_cnt
            for s_idx in range(np_cnt):
                if np_vis[s_idx]:
                    continue
                np_vis[s_idx] = True
                nq = collections.deque([s_idx])
                comp_np: list[tuple[Point, Point, float, float, float]] = []
                comp_mp_n = float("inf")
                while nq:
                    ci = nq.popleft()
                    item_c = np_list[ci]
                    pa_c, pb_c, _, hw_c, mp_c = item_c
                    comp_np.append(item_c)
                    comp_mp_n = min(comp_mp_n, mp_c)
                    for nj in range(np_cnt):
                        if not np_vis[nj]:
                            pa_n, pb_n, _, hw_n, _ = np_list[nj]
                            if _seg_seg_dist(pa_c, pb_c, pa_n, pb_n) <= hw_c + hw_n + 0.05:
                                np_vis[nj] = True
                                nq.append(nj)
                record_hit(v_net, v_layer, a_net, a_layer, _component_coupled_length(comp_np), comp_mp_n)
        for (v_net, v_layer, a_net, a_layer), ip_list in inter_by_pair.items():
            ip_boxes = [
                (min(p[0] for p in ip), min(p[1] for p in ip), max(p[0] for p in ip), max(p[1] for p in ip))
                for ip in ip_list
            ]
            ip_vis = [False] * len(ip_list)
            for s_i in range(len(ip_list)):
                if ip_vis[s_i]:
                    continue
                ip_vis[s_i] = True
                iq = collections.deque([s_i])
                comp_ips: list[list[Point]] = []
                while iq:
                    ci = iq.popleft()
                    comp_ips.append(ip_list[ci])
                    for nj in range(len(ip_list)):
                        if not ip_vis[nj] and _boxes_dist(ip_boxes[ci], ip_boxes[nj]) <= 0.05:
                            ip_vis[nj] = True
                            iq.append(nj)
                best_span = 0.0
                for deg in range(0, 180, 15):
                    rad = math.radians(deg)
                    dux, duy = math.cos(rad), math.sin(rad)
                    proj_spans = []
                    for ip in comp_ips:
                        vals = [pt[0] * dux + pt[1] * duy for pt in ip]
                        proj_spans.append((min(vals), max(vals)))
                    best_span = max(best_span, _merge_intervals(proj_spans))
                record_hit(v_net, v_layer, a_net, a_layer, best_span, 0.0)

    return [
        {
            "victim_net": v_net,
            "victim_layer": v_layer,
            "aggressor_net": a_net,
            "aggressor_layer": a_layer,
            "parallel_overlap_mm": round(ov, 4),
            "min_centerline_perp_mm": round(mp, 4),
        }
        for (v_net, v_layer, a_net, a_layer), (ov, mp) in sorted(best_by_pair.items())
    ]


def check_parallel_crosstalk(
    board: ParsedBoard,
    victim_pattern: str,
    aggressor_pattern: str,
    layer_pairs: list[tuple[str, str]],
    max_perp_mm: float,
    max_parallel_mm: float,
) -> tuple[str, dict[str, Any]]:
    if max_perp_mm <= 0.0 or max_parallel_mm < 0.0 or not layer_pairs:
        return "UNVERIFIED", {"reason": "Invalid parallel crosstalk parameters"}

    try:
        vic_re = re.compile(victim_pattern)
        agg_re = re.compile(aggressor_pattern)
    except re.error as exc:
        return "UNVERIFIED", {"reason": f"Invalid crosstalk regex pattern: {exc}"}
    active_layers = {l for pair in layer_pairs for l in pair}
    if board.raw_copper_graphics_layers & active_layers:
        return "UNVERIFIED", {
            "reason": f"Board contains unmodeled raw copper graphics on {sorted(board.raw_copper_graphics_layers & active_layers)}"
        }
    unmodeled_xtalk_pads = [
        f"{p.ref}.{p.number or p.pad_index}"
        for fp in board.footprints.values()
        for p in fp.pad_list
        if p.has_unmodeled_copper and (p.copper_layers & active_layers) and (vic_re.search(p.net) or agg_re.search(p.net))
    ]
    if unmodeled_xtalk_pads:
        return "UNVERIFIED", {
            "reason": f"Unmodeled pad copper geometry present on {unmodeled_xtalk_pads}"
        }
    victim_segs = [s for s in board.segments if s.layer in active_layers and vic_re.search(s.net)]
    aggressor_segs = [s for s in board.segments if s.layer in active_layers and agg_re.search(s.net)]
    victim_polys: list[ConvexCopperPoly] = []
    aggressor_polys: list[ConvexCopperPoly] = []
    for fp_obj in board.footprints.values():
        for p in fp_obj.pad_list:
            if not p.net or not (p.copper_layers & active_layers) or len(p.poly_pts) < 3:
                continue
            is_vic = bool(vic_re.search(p.net))
            is_agg = bool(agg_re.search(p.net))
            if not is_vic and not is_agg:
                continue
            pad_hw = max(min(p.size[0], p.size[1]) * 0.25, 0.05)
            m_p = len(p.poly_pts)
            for cl in sorted(p.copper_layers & active_layers):
                cp = _make_convex_copper_poly(p.net, cl, p.poly_pts)
                if cp is not None:
                    if is_vic:
                        victim_polys.append(cp)
                    if is_agg:
                        aggressor_polys.append(cp)
                if p.shape in ("oval", "roundrect"):
                    continue
                for k in range(m_p):
                    pa, pb = p.poly_pts[k], p.poly_pts[(k + 1) % m_p]
                    if is_vic:
                        victim_segs.append(TrackSeg(net=p.net, layer=cl, start=pa, end=pb, half_width=pad_hw))
                    if is_agg:
                        aggressor_segs.append(TrackSeg(net=p.net, layer=cl, start=pa, end=pb, half_width=pad_hw))
    for v in board.vias:
        if not v.net or not (v.copper_layers & active_layers) or v.radius <= 1e-4:
            continue
        is_vic = bool(vic_re.search(v.net))
        is_agg = bool(agg_re.search(v.net))
        if not is_vic and not is_agg:
            continue
        v_ring = [
            (v.center[0] + v.radius * math.cos(2.0 * math.pi * k / 24.0), v.center[1] + v.radius * math.sin(2.0 * math.pi * k / 24.0))
            for k in range(24)
        ]
        for cl in sorted(v.copper_layers & active_layers):
            cp = _make_convex_copper_poly(v.net, cl, v_ring)
            if cp is not None:
                if is_vic:
                    victim_polys.append(cp)
                if is_agg:
                    aggressor_polys.append(cp)
    for z in board.zones:
        if not (z.copper_layers & active_layers):
            continue
        if z.unknown_net:
            return "UNVERIFIED", {"reason": "Copper zone on target layer has unresolved net"}
        vic_nets = [n for n in sorted(z.nets) if vic_re.search(n)]
        agg_nets = [n for n in sorted(z.nets) if agg_re.search(n)]
        if not vic_nets and not agg_nets:
            continue
        if z.is_unfilled_or_unparsed:
            return "UNVERIFIED", {"reason": f"Matched copper zone on {sorted(z.nets)} has missing or unparseable filled_polygon"}
        hw = max(z.min_thickness * 0.5, 0.05)
        for fp in z.filled_polys:
            if fp.layer not in active_layers:
                continue
            m = len(fp.pts)
            for k in range(m):
                pa, pb = fp.pts[k], fp.pts[(k + 1) % m]
                for vn in vic_nets:
                    victim_segs.append(TrackSeg(net=vn, layer=fp.layer, start=pa, end=pb, half_width=hw))
                for an in agg_nets:
                    aggressor_segs.append(TrackSeg(net=an, layer=fp.layer, start=pa, end=pb, half_width=hw))
            for vn in vic_nets:
                victim_polys.extend(_decompose_poly_outside_box(vn, fp.layer, fp.pts, cut_box=None))
            for an in agg_nets:
                aggressor_polys.extend(_decompose_poly_outside_box(an, fp.layer, fp.pts, cut_box=None))
    usable_victim_segs = [
        s for s in _merge_collinear_net_segments(victim_segs)
        if math.hypot(s.end[0] - s.start[0], s.end[1] - s.start[1]) > 1e-4
    ]
    usable_aggressor_segs = [
        s for s in _merge_collinear_net_segments(aggressor_segs)
        if math.hypot(s.end[0] - s.start[0], s.end[1] - s.start[1]) > 1e-4
    ]
    if (not usable_victim_segs and not victim_polys) or (not usable_aggressor_segs and not aggressor_polys):
        return "UNVERIFIED", {
            "reason": "Victim or aggressor pattern matched 0 routed segments or copper polygons on target layers",
            "victim_segments": len(usable_victim_segs),
            "victim_polygons": len(victim_polys),
            "aggressor_segments": len(usable_aggressor_segs),
            "aggressor_polygons": len(aggressor_polys),
        }

    pair_set = set(layer_pairs)
    min_probe_len = max(max_parallel_mm + 0.20, 0.50)
    if usable_victim_segs:
        raw_v = max(usable_victim_segs, key=lambda s: math.hypot(s.end[0] - s.start[0], s.end[1] - s.start[1]))
        raw_dx, raw_dy = raw_v.end[0] - raw_v.start[0], raw_v.end[1] - raw_v.start[1]
        raw_lv = math.hypot(raw_dx, raw_dy)
        ux, uy = raw_dx / raw_lv, raw_dy / raw_lv
        lv = max(raw_lv, min_probe_len)
        probe_v = TrackSeg(
            net=raw_v.net,
            layer=raw_v.layer,
            start=raw_v.start,
            end=(raw_v.start[0] + ux * lv, raw_v.start[1] + uy * lv),
            half_width=raw_v.half_width,
        )
    else:
        best_vp = max(
            victim_polys,
            key=lambda cp: max(cp.bbox[2] - cp.bbox[0], cp.bbox[3] - cp.bbox[1]),
        )
        cx = 0.5 * (best_vp.bbox[0] + best_vp.bbox[2])
        cy = 0.5 * (best_vp.bbox[1] + best_vp.bbox[3])
        ux, uy = 1.0, 0.0
        lv = max(best_vp.bbox[2] - best_vp.bbox[0], min_probe_len)
        probe_v = TrackSeg(
            net=best_vp.net,
            layer=best_vp.layer,
            start=(cx - 0.5 * lv, cy),
            end=(cx + 0.5 * lv, cy),
            half_width=0.05,
        )
    nx, ny = -uy, ux
    agg_layer = next(
        b if a == probe_v.layer else a
        for a, b in layer_pairs
        if a == probe_v.layer or b == probe_v.layer
    )
    inj_len = max_parallel_mm + 0.12
    inj_perp = max_perp_mm * 0.5
    chopped_inj = [
        TrackSeg(
            net="__INJECTED_AGGRESSOR__",
            layer=agg_layer,
            start=(
                probe_v.start[0] + nx * inj_perp + ux * (inj_len * k / 3.0),
                probe_v.start[1] + ny * inj_perp + uy * (inj_len * k / 3.0),
            ),
            end=(
                probe_v.start[0] + nx * inj_perp + ux * (inj_len * (k + 1) / 3.0),
                probe_v.start[1] + ny * inj_perp + uy * (inj_len * (k + 1) / 3.0),
            ),
            half_width=0.05,
        )
        for k in range(3)
    ]
    mid_pt = (probe_v.start[0] + ux * (lv * 0.5), probe_v.start[1] + uy * (lv * 0.5))
    ortho_inj = [
        TrackSeg(
            net="__INJECTED_ORTHO__",
            layer=agg_layer,
            start=(mid_pt[0] - nx * 1.0, mid_pt[1] - ny * 1.0),
            end=(mid_pt[0] + nx * 1.0, mid_pt[1] + ny * 1.0),
            half_width=0.05,
        )
    ]
    if not _scan_parallel_pairs([probe_v], chopped_inj, pair_set, max_perp_mm, max_parallel_mm):
        return "UNVERIFIED", {"reason": "Crosstalk self-test failed to catch chopped parallel aggressor"}
    if _scan_parallel_pairs([probe_v], ortho_inj, pair_set, max_perp_mm, max_parallel_mm):
        return "UNVERIFIED", {"reason": "Crosstalk self-test false-triggered on 90-deg orthogonal crossing"}
    if victim_polys or aggressor_polys:
        p_hw = 0.10
        probe_vpoly = _make_convex_copper_poly(
            probe_v.net,
            probe_v.layer,
            [
                (probe_v.start[0] - nx * p_hw, probe_v.start[1] - ny * p_hw),
                (probe_v.end[0] - nx * p_hw, probe_v.end[1] - ny * p_hw),
                (probe_v.end[0] + nx * p_hw, probe_v.end[1] + ny * p_hw),
                (probe_v.start[0] + nx * p_hw, probe_v.start[1] + ny * p_hw),
            ],
        )
        probe_overlap_apoly = _make_convex_copper_poly(
            "__INJECTED_AGG_POLY__",
            agg_layer,
            [
                (probe_v.start[0] - nx * p_hw, probe_v.start[1] - ny * p_hw),
                (probe_v.start[0] + ux * inj_len - nx * p_hw, probe_v.start[1] + uy * inj_len - ny * p_hw),
                (probe_v.start[0] + ux * inj_len + nx * p_hw, probe_v.start[1] + uy * inj_len + ny * p_hw),
                (probe_v.start[0] + nx * p_hw, probe_v.start[1] + ny * p_hw),
            ],
        )
        probe_near_apoly = _make_convex_copper_poly(
            "__INJECTED_NEAR_POLY__",
            agg_layer,
            [
                (probe_v.start[0] + nx * (p_hw + inj_perp), probe_v.start[1] + ny * (p_hw + inj_perp)),
                (probe_v.start[0] + ux * inj_len + nx * (p_hw + inj_perp), probe_v.start[1] + uy * inj_len + ny * (p_hw + inj_perp)),
                (probe_v.start[0] + ux * inj_len + nx * (3.0 * p_hw + inj_perp), probe_v.start[1] + uy * inj_len + ny * (3.0 * p_hw + inj_perp)),
                (probe_v.start[0] + nx * (3.0 * p_hw + inj_perp), probe_v.start[1] + ny * (3.0 * p_hw + inj_perp)),
            ],
        )
        far_apoly = _make_convex_copper_poly(
            "__INJECTED_FAR_POLY__",
            agg_layer,
            [
                (probe_v.start[0] + nx * (p_hw + max_perp_mm + 0.50), probe_v.start[1] + ny * (p_hw + max_perp_mm + 0.50)),
                (probe_v.start[0] + ux * inj_len + nx * (p_hw + max_perp_mm + 0.50), probe_v.start[1] + uy * inj_len + ny * (p_hw + max_perp_mm + 0.50)),
                (probe_v.start[0] + ux * inj_len + nx * (p_hw + max_perp_mm + 0.70), probe_v.start[1] + uy * inj_len + ny * (p_hw + max_perp_mm + 0.70)),
                (probe_v.start[0] + nx * (p_hw + max_perp_mm + 0.70), probe_v.start[1] + ny * (p_hw + max_perp_mm + 0.70)),
            ],
        )
        if probe_vpoly is None or probe_overlap_apoly is None or probe_near_apoly is None or far_apoly is None:
            return "UNVERIFIED", {"reason": "Crosstalk self-test failed to construct polygon probe"}
        if not _scan_parallel_pairs([], chopped_inj, pair_set, max_perp_mm, max_parallel_mm, victim_polys=[probe_vpoly]):
            return "UNVERIFIED", {"reason": "Crosstalk self-test failed to catch polygon-vs-track aggressor"}
        if not _scan_parallel_pairs(
            [], [], pair_set, max_perp_mm, max_parallel_mm, victim_polys=[probe_vpoly], aggressor_polys=[probe_overlap_apoly]
        ):
            return "UNVERIFIED", {"reason": "Crosstalk self-test failed to catch overlapping polygon-vs-polygon aggressor"}
        if not _scan_parallel_pairs(
            [], [], pair_set, max_perp_mm, max_parallel_mm, victim_polys=[probe_vpoly], aggressor_polys=[probe_near_apoly]
        ):
            return "UNVERIFIED", {"reason": "Crosstalk self-test failed to catch nearby disjoint polygon-vs-polygon aggressor"}
        if _scan_parallel_pairs(
            [], [], pair_set, max_perp_mm, max_parallel_mm, victim_polys=[probe_vpoly], aggressor_polys=[far_apoly]
        ):
            return "UNVERIFIED", {"reason": "Crosstalk self-test false-triggered on separated polygons"}

    hits = _scan_parallel_pairs(
        victim_segs,
        aggressor_segs,
        pair_set,
        max_perp_mm,
        max_parallel_mm,
        victim_polys=victim_polys,
        aggressor_polys=aggressor_polys,
    )
    return ("BLOCKED" if hits else "PASS"), {
        "victim_nets": sorted({s.net for s in victim_segs} | {cp.net for cp in victim_polys}),
        "aggressor_nets": sorted({s.net for s in aggressor_segs} | {cp.net for cp in aggressor_polys}),
        "violations": hits,
        "self_test_passed": True,
    }


def evaluate_board_manifest(board_path: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    board = load_kicad_pcb(board_path)
    results: list[dict[str, Any]] = []
    for rule in manifest.get("rules", []):
        rtype = rule.get("type")
        rid = rule.get("id", rtype)
        if rtype == "nopaste_hygiene":
            status, details = check_nopaste_hygiene(
                board,
                required_dnp_refs=rule.get("required_dnp_refs"),
                hand_solder_refs=rule.get("hand_solder_refs"),
            )
        elif rtype == "kelvin_star_isolation":
            status, details = check_kelvin_star_isolation(
                board,
                sense_pad_id=tuple(rule["sense_pad"]),
                load_pad_id=tuple(rule["load_pad"]),
                star_pad_id=tuple(rule["star_pad"]),
                allowed_sense_layers=rule.get("allowed_sense_layers"),
                forbid_sense_vias=bool(rule.get("forbid_sense_vias", False)),
            )
        elif rtype == "parallel_crosstalk":
            status, details = check_parallel_crosstalk(
                board,
                victim_pattern=rule["victim_pattern"],
                aggressor_pattern=rule["aggressor_pattern"],
                layer_pairs=[tuple(p) for p in rule["layer_pairs"]],
                max_perp_mm=float(rule["max_perp_mm"]),
                max_parallel_mm=float(rule["max_parallel_mm"]),
            )
        else:
            status, details = "UNVERIFIED", {"reason": f"Unknown rule type: {rtype}"}
        results.append({"id": rid, "type": rtype, "status": status, "details": details})

    states = [r["status"] for r in results]
    overall = "UNVERIFIED" if not states else ("BLOCKED" if "BLOCKED" in states else ("UNVERIFIED" if "UNVERIFIED" in states else "PASS"))
    return {"board": str(board_path.name), "status": overall, "rules": results}



def _build_fixture_pcb(
    *,
    dnp_has_paste: bool = False,
    dnp_dup_pad_first_paste: bool = False,
    dnp_unnumbered_paste: bool = False,
    dnp_fp_rect_paste: bool = False,
    omit_dnp_flag: bool = False,
    hand_has_paste: bool = False,
    board_paste_arc_hits_hand_pad: bool = False,
    board_paste_arc_far_clean: bool = False,
    board_paste_poly_encloses_hand_pad: bool = False,
    board_paste_poly_far_clean: bool = False,
    kelvin_shared_trunk: bool = False,
    kelvin_mid_bridge: bool = False,
    kelvin_sense_via: bool = False,
    kelvin_open: bool = False,
    kelvin_dup_star_pad: bool = False,
    kelvin_custom_sense_pad: bool = False,
    kelvin_zone_bridge: bool = False,
    kelvin_unfilled_zone: bool = False,
    kelvin_bcu_under_fcu_star: bool = False,
    kelvin_blind_via_annulus_under_star: bool = False,
    kelvin_oversized_pad_over_star: bool = False,
    kelvin_wide_track_over_star: bool = False,
    kelvin_star_via_bcu_load_clean: bool = False,
    kelvin_load_star_zone_clean: bool = False,
    parallel_broadside: bool = False,
    parallel_chopped: bool = False,
    parallel_micro_fragments: bool = False,
    parallel_zigzag_victim: bool = False,
    parallel_bent_long_aggressor: bool = False,
    parallel_zone_aggressor: bool = False,
    parallel_wide_straddle_zone: bool = False,
    parallel_inside_victim_zone: bool = False,
    parallel_zone_inside_victim_zone: bool = False,
    parallel_pad_vs_track: bool = False,
    parallel_pad_vs_pad: bool = False,
    parallel_via_only_victim_vs_track: bool = False,
    parallel_via_only_vs_via_only: bool = False,
    parallel_nearby_disjoint_vias: bool = False,
    via_only_victim_clean: bool = False,
    far_disjoint_vias_clean: bool = False,
    victim_zone_separated_clean: bool = False,
    short_narrow_zone_clean: bool = False,
    separated_pads_clean: bool = False,
    orthogonal_crossing: bool = True,
    crosstalk_pad_shape: str = "rect",
) -> str:
    dnp_layers = '"F.Cu" "F.Paste" "F.Mask"' if dnp_has_paste else '"F.Cu" "F.Mask"'
    dnp_attr = "(attr smd)" if omit_dnp_flag else "(attr smd exclude_from_pos_files exclude_from_bom dnp)"
    hand_layers = '"B.Cu" "B.Paste" "B.Mask"' if hand_has_paste else '"B.Cu" "B.Mask"'
    extra_dnp_pads = ""
    if dnp_dup_pad_first_paste:
        extra_dnp_pads = '\n    (pad "1" smd rect (at -0.80 0) (size 0.3 0.3) (layers "F.Cu" "F.Paste" "F.Mask") (net 0 ""))'
    if dnp_unnumbered_paste:
        extra_dnp_pads += '\n    (pad "" smd rect (at 0.0 0) (size 0.3 0.3) (layers "F.Cu" "F.Paste" "F.Mask") (net 0 ""))'
    if dnp_fp_rect_paste:
        extra_dnp_pads += '\n    (fp_rect (start -0.6 -0.2) (end -0.3 0.2) (stroke (width 0.05) (type solid)) (fill yes) (layer "F.Paste"))'
    extra_star_pad = '\n    (pad "1" smd rect (at 0.9 0) (size 0.4 0.4) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "CHG_SENSE"))' if kelvin_dup_star_pad else ""
    sense_pad_def = (
        '(pad "9" smd custom (at 0 0) (size 0.5 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "CHG_SENSE") '
        '(options (clearance outline) (anchor rect)) '
        '(primitives (gr_poly (pts (xy -0.1 0) (xy 0.1 0) (xy 0.1 4.0) (xy -0.1 4.0)) (width 0) (fill yes))))'
        if kelvin_custom_sense_pad
        else '(pad "9" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "CHG_SENSE"))'
    )

    segs: list[str] = []
    vias: list[str] = []
    zones: list[str] = []
    extra_fps: list[str] = []
    board_gfx: list[str] = []
    if board_paste_arc_hits_hand_pad:
        board_gfx.append(
            '  (gr_arc (start 0.5000 5.4019) (mid 2.7765 5.1022) (end 0.5000 10.5981) (stroke (width 0.20) (type solid)) (layer "B.Paste"))'
        )
    if board_paste_arc_far_clean:
        board_gfx.append(
            '  (gr_arc (start 2.0 8.0) (mid 5.0 11.0) (end 8.0 8.0) (stroke (width 0.20) (type solid)) (layer "B.Paste"))'
        )
        board_gfx.append(
            '  (gr_arc (start 34.0 18.0) (mid 36.0 20.0) (end 34.0 22.0) (stroke (width 0.20) (type solid)) (layer "B.Paste"))'
        )
    if board_paste_poly_encloses_hand_pad:
        board_gfx.append(
            '  (gr_poly (pts (xy 2.0 5.0) (xy 8.0 5.0) (xy 8.0 11.0) (xy 2.0 11.0)) (stroke (width 0.05) (type solid)) (fill yes) (layer "B.Paste"))'
        )
    if board_paste_poly_far_clean:
        board_gfx.append(
            '  (gr_poly (pts (xy 32.0 18.0) (xy 35.0 18.0) (xy 35.0 21.0)) (stroke (width 0.05) (type solid)) (fill yes) (layer "B.Paste"))'
        )
        board_gfx.append(
            '  (gr_poly (pts (xy 2.0 5.0) (xy 8.0 5.0) (xy 8.0 11.0) (xy 2.0 11.0)) (stroke (width 0.05) (type solid)) (fill no) (layer "B.Paste"))'
        )

    if kelvin_open:
        segs.append('  (segment (start 10.0 10.0) (end 12.0 10.0) (width 0.15) (layer "F.Cu") (net 1))')
    elif kelvin_shared_trunk:
        segs.append('  (segment (start 10.0 10.0) (end 13.5 10.0) (width 0.15) (layer "F.Cu") (net 1))')
        segs.append('  (segment (start 10.0 14.0) (end 13.5 10.0) (width 0.25) (layer "F.Cu") (net 1))')
        segs.append('  (segment (start 13.5 10.0) (end 15.0 10.0) (width 0.25) (layer "F.Cu") (net 1))')
    elif kelvin_sense_via:
        segs.append('  (segment (start 10.0 10.0) (end 12.5 10.0) (width 0.15) (layer "F.Cu") (net 1))')
        vias.append('  (via (at 12.5 10.0) (size 0.45) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))')
        segs.append('  (segment (start 12.5 10.0) (end 14.2 10.0) (width 0.15) (layer "B.Cu") (net 1))')
        vias.append('  (via (at 14.2 10.0) (size 0.45) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))')
        segs.append('  (segment (start 14.2 10.0) (end 15.0 10.0) (width 0.15) (layer "F.Cu") (net 1))')
        segs.append('  (segment (start 10.0 14.0) (end 15.0 14.0) (width 0.25) (layer "F.Cu") (net 1))')
        segs.append('  (segment (start 15.0 14.0) (end 15.0 10.0) (width 0.25) (layer "F.Cu") (net 1))')
    elif kelvin_blind_via_annulus_under_star:
        segs.append('  (segment (start 10.0 10.0) (end 12.5 10.0) (width 0.15) (layer "F.Cu") (net 1))')
        vias.append('  (via (at 12.5 10.0) (size 0.45) (drill 0.25) (layers "F.Cu" "In1.Cu") (net 1))')
        segs.append('  (segment (start 12.5 10.0) (end 14.8 10.0) (width 0.15) (layer "In1.Cu") (net 1))')
        segs.append('  (segment (start 10.0 14.0) (end 15.0 14.0) (width 0.25) (layer "F.Cu") (net 1))')
        segs.append('  (segment (start 15.0 14.0) (end 15.0 12.0) (width 0.25) (layer "F.Cu") (net 1))')
        vias.append('  (via (at 15.0 12.0) (size 0.45) (drill 0.25) (layers "F.Cu" "In1.Cu") (net 1))')
        segs.append('  (segment (start 15.0 12.0) (end 15.0 10.2) (width 0.25) (layer "In1.Cu") (net 1))')
        vias.append('  (via (at 15.0 10.0) (size 0.60) (drill 0.25) (layers "F.Cu" "In1.Cu") (net 1))')
    elif kelvin_star_via_bcu_load_clean:
        segs.append('  (segment (start 10.0 10.0) (end 15.0 10.0) (width 0.15) (layer "F.Cu") (net 1))')
        vias.append('  (via (at 10.0 14.0) (size 0.45) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))')
        segs.append('  (segment (start 10.0 14.0) (end 15.0 14.0) (width 0.25) (layer "B.Cu") (net 1))')
        segs.append('  (segment (start 15.0 14.0) (end 15.0 10.0) (width 0.25) (layer "B.Cu") (net 1))')
        vias.append('  (via (at 15.0 10.0) (size 0.45) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))')
    else:
        segs.append('  (segment (start 10.0 10.0) (end 15.0 10.0) (width 0.15) (layer "F.Cu") (net 1))')
        segs.append('  (segment (start 10.0 14.0) (end 15.0 14.0) (width 0.25) (layer "F.Cu") (net 1))')
        segs.append('  (segment (start 15.0 14.0) (end 15.0 10.0) (width 0.25) (layer "F.Cu") (net 1))')
        if kelvin_mid_bridge:
            segs.append('  (segment (start 12.5 10.0) (end 12.5 14.0) (width 0.12) (layer "F.Cu") (net 1))')
        if kelvin_wide_track_over_star:
            segs.append('  (segment (start 14.9 10.0) (end 15.1 10.0) (width 1.40) (layer "F.Cu") (net 1))')
        if kelvin_bcu_under_fcu_star:
            vias.append('  (via (at 14.3 10.0) (size 0.45) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))')
            vias.append('  (via (at 15.0 10.7) (size 0.45) (drill 0.25) (layers "F.Cu" "B.Cu") (net 1))')
            segs.append('  (segment (start 14.3 10.0) (end 15.0 10.0) (width 0.15) (layer "B.Cu") (net 1))')
            segs.append('  (segment (start 15.0 10.0) (end 15.0 10.7) (width 0.15) (layer "B.Cu") (net 1))')

    if via_only_victim_clean:
        vias.append('  (via (at 20.0 10.0) (size 0.45) (drill 0.25) (layers "F.Cu" "B.Cu") (net 2))')
        segs.append('  (segment (start 20.0 15.0) (end 26.0 15.0) (width 0.12) (layer "In2.Cu") (net 3))')
    elif parallel_via_only_victim_vs_track:
        vias.append('  (via (at 21.3 10.0) (size 0.50) (drill 0.25) (layers "F.Cu" "B.Cu") (net 2))')
        segs.append('  (segment (start 20.5 10.05) (end 22.0 10.05) (width 0.12) (layer "In2.Cu") (net 3))')
    elif parallel_via_only_vs_via_only:
        vias.append('  (via (at 21.3 10.0) (size 0.50) (drill 0.25) (layers "F.Cu" "In1.Cu") (net 2))')
        vias.append('  (via (at 21.3 10.05) (size 0.50) (drill 0.25) (layers "In2.Cu" "B.Cu") (net 3))')
    elif parallel_nearby_disjoint_vias:
        vias.append('  (via (at 21.3 10.0) (size 0.50) (drill 0.25) (layers "F.Cu" "In1.Cu") (net 2))')
        vias.append('  (via (at 21.3 10.60) (size 0.50) (drill 0.25) (layers "In2.Cu" "B.Cu") (net 3))')
    elif far_disjoint_vias_clean:
        vias.append('  (via (at 21.3 10.0) (size 0.50) (drill 0.25) (layers "F.Cu" "In1.Cu") (net 2))')
        vias.append('  (via (at 21.3 10.80) (size 0.50) (drill 0.25) (layers "In2.Cu" "B.Cu") (net 3))')
    else:
        segs.append('  (segment (start 20.0 10.0) (end 26.0 10.0) (width 0.12) (layer "In1.Cu") (net 2))')
        segs.append('  (segment (start 20.0 15.0) (end 26.0 15.0) (width 0.12) (layer "In2.Cu") (net 3))')
    if orthogonal_crossing and not (parallel_via_only_vs_via_only or parallel_nearby_disjoint_vias or far_disjoint_vias_clean):
        segs.append('  (segment (start 23.0 8.0) (end 23.0 12.0) (width 0.12) (layer "In2.Cu") (net 3))')
    if parallel_broadside:
        segs.append('  (segment (start 21.0 10.10) (end 21.65 10.10) (width 0.12) (layer "In2.Cu") (net 3))')
    if parallel_chopped:
        for k in range(4):
            x0 = 21.0 + 0.12 * k
            x1 = x0 + 0.12
            segs.append(f'  (segment (start {x0:.3f} 10.10) (end {x1:.3f} 10.10) (width 0.12) (layer "In2.Cu") (net 3))')
    if parallel_micro_fragments:
        for k in range(25):
            x0 = 21.0 + 0.025 * k
            x1 = x0 + 0.018
            segs.append(f'  (segment (start {x0:.4f} 10.10) (end {x1:.4f} 10.10) (width 0.12) (layer "In2.Cu") (net 3))')
    if parallel_zigzag_victim:
        for k in range(10):
            x0 = 20.0 + 0.20 * k
            x1 = x0 + 0.20
            y0 = 20.00 if (k % 2 == 0) else 20.01
            y1 = 20.01 if (k % 2 == 0) else 20.00
            segs.append(f'  (segment (start {x0:.3f} {y0:.3f}) (end {x1:.3f} {y1:.3f}) (width 0.12) (layer "In1.Cu") (net 2))')
        segs.append('  (segment (start 20.0 20.10) (end 22.0 20.10) (width 0.12) (layer "In2.Cu") (net 3))')
    if parallel_bent_long_aggressor:
        segs.append('  (segment (start 45.0 10.0) (end 51.0 10.0) (width 0.12) (layer "In1.Cu") (net 2))')
        segs.append('  (segment (start 20.0 11.0) (end 21.0 11.0) (width 0.12) (layer "In2.Cu") (net 3))')
        segs.append('  (segment (start 21.0 11.0) (end 51.0 10.1) (width 0.12) (layer "In2.Cu") (net 3))')
    if kelvin_zone_bridge:
        zones.append(
            """  (zone
    (net 1)
    (net_name "CHG_SENSE")
    (layer "F.Cu")
    (fill yes)
    (polygon (pts (xy 12.3 9.8) (xy 12.7 9.8) (xy 12.7 14.2) (xy 12.3 14.2)))
    (filled_polygon
      (layer "F.Cu")
      (pts (xy 12.3 9.8) (xy 12.7 9.8) (xy 12.7 14.2) (xy 12.3 14.2))
    )
  )"""
        )
    if kelvin_unfilled_zone:
        zones.append(
            """  (zone
    (net 1)
    (net_name "CHG_SENSE")
    (layer "F.Cu")
    (polygon (pts (xy 12.3 9.8) (xy 12.7 9.8) (xy 12.7 14.2) (xy 12.3 14.2)))
  )"""
        )
    if kelvin_load_star_zone_clean:
        zones.append(
            """  (zone
    (net 1)
    (net_name "CHG_SENSE")
    (layer "F.Cu")
    (fill yes)
    (polygon (pts (xy 9.8 13.8) (xy 14.7 13.8) (xy 14.7 9.8) (xy 15.3 9.8) (xy 15.3 14.2) (xy 9.8 14.2)))
    (filled_polygon
      (layer "F.Cu")
      (pts (xy 9.8 13.8) (xy 14.7 13.8) (xy 14.7 9.8) (xy 15.3 9.8) (xy 15.3 14.2) (xy 9.8 14.2))
    )
  )"""
        )
    if parallel_zone_aggressor:
        zones.append(
            """  (zone
    (net 3)
    (net_name "SPI_CLK")
    (layer "In2.Cu")
    (min_thickness 0.12)
    (fill yes)
    (polygon (pts (xy 21.0 10.04) (xy 21.65 10.04) (xy 21.65 10.16) (xy 21.0 10.16)))
    (filled_polygon
      (layer "In2.Cu")
      (pts (xy 21.0 10.04) (xy 21.65 10.04) (xy 21.65 10.16) (xy 21.0 10.16))
    )
  )"""
        )
    if parallel_wide_straddle_zone:
        zones.append(
            """  (zone
    (net 3)
    (net_name "SPI_CLK")
    (layer "In2.Cu")
    (min_thickness 0.12)
    (fill yes)
    (polygon (pts (xy 21.0 9.50) (xy 21.70 9.50) (xy 21.70 10.50) (xy 21.0 10.50)))
    (filled_polygon
      (layer "In2.Cu")
      (pts (xy 21.0 9.50) (xy 21.70 9.50) (xy 21.70 10.50) (xy 21.0 10.50))
    )
  )"""
        )
    if parallel_inside_victim_zone:
        zones.append(
            """  (zone
    (net 2)
    (net_name "EL_CH1_P")
    (layer "In1.Cu")
    (min_thickness 0.12)
    (fill yes)
    (polygon (pts (xy 20.0 18.0) (xy 24.0 18.0) (xy 24.0 22.0) (xy 20.0 22.0)))
    (filled_polygon
      (layer "In1.Cu")
      (pts (xy 20.0 18.0) (xy 24.0 18.0) (xy 24.0 22.0) (xy 20.0 22.0))
    )
  )"""
        )
        segs.append('  (segment (start 21.5 20.0) (end 22.15 20.0) (width 0.12) (layer "In2.Cu") (net 3))')
    if parallel_zone_inside_victim_zone:
        zones.append(
            """  (zone
    (net 2)
    (net_name "EL_CH1_P")
    (layer "In1.Cu")
    (min_thickness 0.12)
    (fill yes)
    (polygon (pts (xy 20.0 18.0) (xy 24.0 18.0) (xy 24.0 22.0) (xy 20.0 22.0)))
    (filled_polygon
      (layer "In1.Cu")
      (pts (xy 20.0 18.0) (xy 24.0 18.0) (xy 24.0 22.0) (xy 20.0 22.0))
    )
  )"""
        )
        zones.append(
            """  (zone
    (net 3)
    (net_name "SPI_CLK")
    (layer "In2.Cu")
    (min_thickness 0.12)
    (fill yes)
    (polygon (pts (xy 21.5 19.75) (xy 22.15 19.75) (xy 22.15 20.25) (xy 21.5 20.25)))
    (filled_polygon
      (layer "In2.Cu")
      (pts (xy 21.5 19.75) (xy 22.15 19.75) (xy 22.15 20.25) (xy 21.5 20.25))
    )
  )"""
        )
    if victim_zone_separated_clean:
        zones.append(
            """  (zone
    (net 2)
    (net_name "EL_CH1_P")
    (layer "In1.Cu")
    (min_thickness 0.12)
    (fill yes)
    (polygon (pts (xy 20.0 17.0) (xy 24.0 17.0) (xy 24.0 19.5) (xy 20.0 19.5)))
    (filled_polygon
      (layer "In1.Cu")
      (pts (xy 20.0 17.0) (xy 24.0 17.0) (xy 24.0 19.5) (xy 20.0 19.5))
    )
  )"""
        )
    if short_narrow_zone_clean:
        zones.append(
            """  (zone
    (net 3)
    (net_name "SPI_CLK")
    (layer "In2.Cu")
    (min_thickness 0.12)
    (fill yes)
    (polygon (pts (xy 21.0 10.04) (xy 21.20 10.04) (xy 21.20 10.16) (xy 21.0 10.16)))
    (filled_polygon
      (layer "In2.Cu")
      (pts (xy 21.0 10.04) (xy 21.20 10.04) (xy 21.20 10.16) (xy 21.0 10.16))
    )
  )"""
        )
    if parallel_pad_vs_track:
        extra_fps.append(
            """  (footprint "Test:BIG_PAD"
    (layer "F.Cu")
    (at 30.0 10.0 0.0)
    (property "Reference" "J_EL1" (at 0 0 0) (layer "F.SilkS"))
    (pad "1" smd rect (at 0 0) (size 1.4 1.2) (layers "F.Cu" "F.Mask") (net 2 "EL_CH1_P"))
  )"""
        )
        segs.append('  (segment (start 29.4 10.0) (end 30.6 10.0) (width 0.12) (layer "In1.Cu") (net 3))')
    if parallel_pad_vs_pad:
        extra_fps.append(
            f"""  (footprint "Test:BIG_PAD_A"
    (layer "F.Cu")
    (at 34.0 10.0 0.0)
    (property "Reference" "J_EL2" (at 0 0 0) (layer "F.SilkS"))
    (pad "1" smd {crosstalk_pad_shape} (at 0 0) (size 1.2 1.0) (layers "F.Cu" "F.Mask") (net 2 "EL_CH1_P"))
  )
  (footprint "Test:BIG_PAD_B"
    (layer "B.Cu")
    (at 34.0 10.0 0.0)
    (property "Reference" "U_SPI_PAD" (at 0 0 0) (layer "B.SilkS"))
    (pad "1" smd {crosstalk_pad_shape} (at 0 0) (size 0.9 0.7) (layers "B.Cu" "B.Mask") (net 3 "SPI_CLK"))
  )"""
        )
    if kelvin_oversized_pad_over_star:
        extra_fps.append(
            """  (footprint "Test:BIG_BRIDGE_PAD"
    (layer "F.Cu")
    (at 15.0 10.0 0.0)
    (property "Reference" "TP_BRIDGE" (at 0 0 0) (layer "F.SilkS"))
    (pad "1" smd rect (at 0 0) (size 3.0 3.0) (layers "F.Cu" "F.Mask") (net 1 "CHG_SENSE"))
  )"""
        )
    if separated_pads_clean:
        extra_fps.append(
            f"""  (footprint "Test:SEP_PAD_A"
    (layer "F.Cu")
    (at 34.0 10.0 0.0)
    (property "Reference" "J_EL_SEP" (at 0 0 0) (layer "F.SilkS"))
    (pad "1" smd {crosstalk_pad_shape} (at 0 0) (size 1.2 0.8) (layers "F.Cu" "F.Mask") (net 2 "EL_CH1_P"))
  )
  (footprint "Test:SEP_PAD_B"
    (layer "B.Cu")
    (at 34.0 11.4 0.0)
    (property "Reference" "U_SPI_SEP" (at 0 0 0) (layer "B.SilkS"))
    (pad "1" smd {crosstalk_pad_shape} (at 0 0) (size 1.2 0.8) (layers "B.Cu" "B.Mask") (net 3 "SPI_CLK"))
  )"""
        )

    return f"""(kicad_pcb
  (version 20241229)
  (generator "test_fixture")
  (layers
    (0 "F.Cu" signal)
    (1 "In1.Cu" signal)
    (2 "In2.Cu" signal)
    (31 "B.Cu" signal)
    (34 "B.Paste" user)
    (35 "F.Paste" user)
    (38 "B.Mask" user)
    (39 "F.Mask" user)
  )
  (net 0 "")
  (net 1 "CHG_SENSE")
  (net 2 "EL_CH1_P")
  (net 3 "SPI_CLK")
  (footprint "Test:0402"
    (layer "F.Cu")
    (at 10.0 10.0 0.0)
    (property "Reference" "U_SENSE" (at 0 0 0) (layer "F.SilkS"))
    {sense_pad_def}
  )
  (footprint "Test:0402"
    (layer "F.Cu")
    (at 10.0 14.0 0.0)
    (property "Reference" "Q_LOAD" (at 0 0 0) (layer "F.SilkS"))
    (pad "5" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "CHG_SENSE"))
  )
  (footprint "Test:0603"
    (layer "F.Cu")
    (at 15.0 10.0 0.0)
    (property "Reference" "R_SHUNT" (at 0 0 0) (layer "F.SilkS"))
    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "CHG_SENSE")){extra_star_pad}
  )
  (footprint "Test:0402_DNP"
    (layer "F.Cu")
    (at 5.0 5.0 0.0)
    {dnp_attr}
    (property "Reference" "R_OPT_DNP" (at 0 0 0) (layer "F.SilkS")){extra_dnp_pads}
    (pad "1" smd rect (at -0.48 0) (size 0.5 0.5) (layers {dnp_layers}) (net 0 ""))
    (pad "2" smd rect (at 0.48 0) (size 0.5 0.5) (layers {dnp_layers}) (net 0 ""))
  )
  (footprint "Test:SPRING"
    (layer "B.Cu")
    (at 5.0 8.0 0.0)
    (property "Reference" "E_SPRING1" (at 0 0 0) (layer "B.SilkS"))
    (pad "1" smd rect (at 0 0) (size 1.5 1.5) (layers {hand_layers}) (net 0 ""))
  )
{chr(10).join(extra_fps)}
{chr(10).join(board_gfx)}
{chr(10).join(segs)}
{chr(10).join(vias)}
{chr(10).join(zones)}
)
"""


def _parse_str(pcb_txt: str) -> ParsedBoard:
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "fixture.kicad_pcb"
        p.write_text(pcb_txt, encoding="utf-8")
        return load_kicad_pcb(p)


def test_negative_cases_fail_first() -> None:
    b_dnp_paste = _parse_str(_build_fixture_pcb(dnp_has_paste=True))
    st, det = check_nopaste_hygiene(b_dnp_paste, ["R_OPT_DNP"], ["E_SPRING1"])
    assert st == "BLOCKED" and any(p.startswith("R_OPT_DNP.1@") for p in det["unexpected_paste_pads"]), det

    b_dup_pad_paste = _parse_str(_build_fixture_pcb(dnp_dup_pad_first_paste=True))
    st, det = check_nopaste_hygiene(b_dup_pad_paste, ["R_OPT_DNP"], ["E_SPRING1"])
    assert st == "BLOCKED" and "R_OPT_DNP.1@0" in det["unexpected_paste_pads"], det

    b_unnum_paste = _parse_str(_build_fixture_pcb(dnp_unnumbered_paste=True))
    st, det = check_nopaste_hygiene(b_unnum_paste, ["R_OPT_DNP"], ["E_SPRING1"])
    assert st == "BLOCKED" and "R_OPT_DNP.#0@0" in det["unexpected_paste_pads"], det

    b_fp_rect_paste = _parse_str(_build_fixture_pcb(dnp_fp_rect_paste=True))
    st, det = check_nopaste_hygiene(b_fp_rect_paste, ["R_OPT_DNP"], ["E_SPRING1"])
    assert st == "BLOCKED" and any("fp_rect@F.Paste" in p for p in det["unexpected_paste_pads"]), det

    b_no_dnp_flag = _parse_str(_build_fixture_pcb(omit_dnp_flag=True))
    st, det = check_nopaste_hygiene(b_no_dnp_flag, ["R_OPT_DNP"], ["E_SPRING1"])
    assert st == "BLOCKED" and "R_OPT_DNP" in det["not_marked_dnp"], det

    b_hand_paste = _parse_str(_build_fixture_pcb(hand_has_paste=True))
    st, det = check_nopaste_hygiene(b_hand_paste, ["R_OPT_DNP"], ["E_SPRING1"])
    assert st == "BLOCKED" and any(p.startswith("E_SPRING1.1@") for p in det["unexpected_paste_pads"]), det

    b_arc_hit = _parse_str(_build_fixture_pcb(board_paste_arc_hits_hand_pad=True))
    st, det = check_nopaste_hygiene(b_arc_hit, ["R_OPT_DNP"], ["E_SPRING1"])
    assert st == "BLOCKED" and any(p.startswith("E_SPRING1.board_gr_arc@B.Paste#") for p in det["unexpected_paste_pads"]), det

    b_poly_hit = _parse_str(_build_fixture_pcb(board_paste_poly_encloses_hand_pad=True))
    st, det = check_nopaste_hygiene(b_poly_hit, ["R_OPT_DNP"], ["E_SPRING1"])
    assert st == "BLOCKED" and any(p.startswith("E_SPRING1.board_gr_poly@B.Paste#") for p in det["unexpected_paste_pads"]), det

    b_clean_for_missing = _parse_str(_build_fixture_pcb())
    st, _ = check_nopaste_hygiene(b_clean_for_missing, ["R_MISSING_DNP"], ["E_SPRING1"])
    assert st == "UNVERIFIED"

    b_trunk = _parse_str(_build_fixture_pcb(kelvin_shared_trunk=True))
    st, det = check_kelvin_star_isolation(
        b_trunk, ("U_SENSE", "9"), ("Q_LOAD", "5"), ("R_SHUNT", "1"), ["F.Cu"], forbid_sense_vias=True
    )
    assert st == "BLOCKED" and det["violations"], det

    b_mid = _parse_str(_build_fixture_pcb(kelvin_mid_bridge=True))
    st, det = check_kelvin_star_isolation(
        b_mid, ("U_SENSE", "9"), ("Q_LOAD", "5"), ("R_SHUNT", "1"), ["F.Cu"], forbid_sense_vias=True
    )
    assert st == "BLOCKED" and det["violations"], det

    b_via = _parse_str(_build_fixture_pcb(kelvin_sense_via=True))
    st, det = check_kelvin_star_isolation(
        b_via, ("U_SENSE", "9"), ("Q_LOAD", "5"), ("R_SHUNT", "1"), ["F.Cu"], forbid_sense_vias=True
    )
    assert st == "BLOCKED" and det["sense_branch_vias"] > 0, det

    b_open = _parse_str(_build_fixture_pcb(kelvin_open=True))
    st, _ = check_kelvin_star_isolation(
        b_open, ("U_SENSE", "9"), ("Q_LOAD", "5"), ("R_SHUNT", "1"), ["F.Cu"], forbid_sense_vias=True
    )
    assert st == "UNVERIFIED"

    b_dup_star = _parse_str(_build_fixture_pcb(kelvin_dup_star_pad=True))
    st, _ = check_kelvin_star_isolation(
        b_dup_star, ("U_SENSE", "9"), ("Q_LOAD", "5"), ("R_SHUNT", "1"), ["F.Cu"], forbid_sense_vias=True
    )
    assert st == "UNVERIFIED"

    b_zone_bridge = _parse_str(_build_fixture_pcb(kelvin_zone_bridge=True))
    st, det = check_kelvin_star_isolation(
        b_zone_bridge, ("U_SENSE", "9"), ("Q_LOAD", "5"), ("R_SHUNT", "1"), ["F.Cu"], forbid_sense_vias=True
    )
    assert st == "BLOCKED" and det["violations"], det

    b_zone_unfilled = _parse_str(_build_fixture_pcb(kelvin_unfilled_zone=True))
    st, _ = check_kelvin_star_isolation(
        b_zone_unfilled, ("U_SENSE", "9"), ("Q_LOAD", "5"), ("R_SHUNT", "1"), ["F.Cu"], forbid_sense_vias=True
    )
    assert st == "UNVERIFIED"

    b_bcu_under_star = _parse_str(_build_fixture_pcb(kelvin_bcu_under_fcu_star=True))
    st, det = check_kelvin_star_isolation(
        b_bcu_under_star, ("U_SENSE", "9"), ("Q_LOAD", "5"), ("R_SHUNT", "1"), allowed_sense_layers=None, forbid_sense_vias=False
    )
    assert st == "BLOCKED" and det["violations"], det

    b_blind_annulus = _parse_str(_build_fixture_pcb(kelvin_blind_via_annulus_under_star=True))
    st, det = check_kelvin_star_isolation(
        b_blind_annulus, ("U_SENSE", "9"), ("Q_LOAD", "5"), ("R_SHUNT", "1"), ["F.Cu", "In1.Cu"], forbid_sense_vias=False
    )
    assert st == "BLOCKED" and det["violations"], det

    b_oversized_pad = _parse_str(_build_fixture_pcb(kelvin_oversized_pad_over_star=True))
    st, det = check_kelvin_star_isolation(
        b_oversized_pad, ("U_SENSE", "9"), ("Q_LOAD", "5"), ("R_SHUNT", "1"), ["F.Cu"], forbid_sense_vias=True
    )
    assert st == "BLOCKED" and det["violations"], det

    b_wide_trk = _parse_str(_build_fixture_pcb(kelvin_wide_track_over_star=True))
    st, det = check_kelvin_star_isolation(
        b_wide_trk, ("U_SENSE", "9"), ("Q_LOAD", "5"), ("R_SHUNT", "1"), ["F.Cu"], forbid_sense_vias=True
    )
    assert st == "BLOCKED" and det["violations"], det

    b_custom_pad = _parse_str(_build_fixture_pcb(kelvin_custom_sense_pad=True))
    st, _ = check_kelvin_star_isolation(
        b_custom_pad, ("U_SENSE", "9"), ("Q_LOAD", "5"), ("R_SHUNT", "1"), ["F.Cu"], forbid_sense_vias=True
    )
    assert st == "UNVERIFIED"

    b_par = _parse_str(_build_fixture_pcb(parallel_broadside=True))
    st, det = check_parallel_crosstalk(
        b_par, r"^EL_CH", r"^SPI_", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st == "BLOCKED" and det["violations"][0]["parallel_overlap_mm"] >= 0.64, det

    b_chopped = _parse_str(_build_fixture_pcb(parallel_chopped=True))
    st, det = check_parallel_crosstalk(
        b_chopped, r"^EL_CH", r"^SPI_", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st == "BLOCKED" and det["violations"][0]["parallel_overlap_mm"] >= 0.47, det

    b_micro = _parse_str(_build_fixture_pcb(parallel_micro_fragments=True))
    st, det = check_parallel_crosstalk(
        b_micro, r"^EL_CH", r"^SPI_", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st == "BLOCKED" and det["violations"][0]["parallel_overlap_mm"] >= 0.44, det

    b_zig = _parse_str(_build_fixture_pcb(parallel_zigzag_victim=True))
    st, det = check_parallel_crosstalk(
        b_zig, r"^EL_CH", r"^SPI_", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st == "BLOCKED" and det["violations"][0]["parallel_overlap_mm"] >= 1.99, det
    st_rev, det_rev = check_parallel_crosstalk(
        b_zig, r"^SPI_", r"^EL_CH", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st_rev == "BLOCKED" and det_rev["violations"][0]["parallel_overlap_mm"] >= 1.99, det_rev

    b_bent_long = _parse_str(_build_fixture_pcb(parallel_bent_long_aggressor=True))
    st, det = check_parallel_crosstalk(
        b_bent_long, r"^EL_CH", r"^SPI_", [("In1.Cu", "In2.Cu")], max_perp_mm=0.20, max_parallel_mm=0.30
    )
    assert st == "BLOCKED" and det["violations"][0]["parallel_overlap_mm"] >= 3.30, det

    b_zone_agg = _parse_str(_build_fixture_pcb(parallel_zone_aggressor=True))
    st, det = check_parallel_crosstalk(
        b_zone_agg, r"^EL_CH", r"^SPI_", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st == "BLOCKED" and det["violations"][0]["parallel_overlap_mm"] >= 0.64, det

    b_wide_zone_agg = _parse_str(_build_fixture_pcb(parallel_wide_straddle_zone=True))
    st, det = check_parallel_crosstalk(
        b_wide_zone_agg, r"^EL_CH", r"^SPI_", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st == "BLOCKED" and det["violations"][0]["parallel_overlap_mm"] >= 0.69, det

    b_inside_vic_zone = _parse_str(_build_fixture_pcb(parallel_inside_victim_zone=True))
    st, det = check_parallel_crosstalk(
        b_inside_vic_zone, r"^EL_CH", r"^SPI_", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st == "BLOCKED" and det["violations"][0]["parallel_overlap_mm"] >= 0.64, det

    b_zone_in_vic_zone = _parse_str(_build_fixture_pcb(parallel_zone_inside_victim_zone=True))
    st, det = check_parallel_crosstalk(
        b_zone_in_vic_zone, r"^EL_CH", r"^SPI_", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st == "BLOCKED" and det["violations"][0]["parallel_overlap_mm"] >= 0.64, det

    b_pad_vs_trk = _parse_str(_build_fixture_pcb(parallel_pad_vs_track=True))
    st, det = check_parallel_crosstalk(
        b_pad_vs_trk, r"^EL_CH", r"^SPI_", [("F.Cu", "In1.Cu"), ("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st == "BLOCKED" and det["violations"][0]["parallel_overlap_mm"] >= 1.19, det

    b_pad_vs_pad = _parse_str(_build_fixture_pcb(parallel_pad_vs_pad=True))
    st, det = check_parallel_crosstalk(
        b_pad_vs_pad, r"^EL_CH", r"^SPI_", [("F.Cu", "B.Cu"), ("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st == "BLOCKED" and det["violations"][0]["parallel_overlap_mm"] >= 0.89, det

    b_via_vs_trk = _parse_str(_build_fixture_pcb(parallel_via_only_victim_vs_track=True))
    st, det = check_parallel_crosstalk(
        b_via_vs_trk, r"^EL_CH", r"^SPI_", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st == "BLOCKED" and det["violations"][0]["parallel_overlap_mm"] >= 0.48, det

    b_via_vs_via = _parse_str(_build_fixture_pcb(parallel_via_only_vs_via_only=True))
    st, det = check_parallel_crosstalk(
        b_via_vs_via, r"^EL_CH", r"^SPI_", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st == "BLOCKED" and det["violations"][0]["parallel_overlap_mm"] >= 0.44, det

    b_near_vias = _parse_str(_build_fixture_pcb(parallel_nearby_disjoint_vias=True))
    st, det = check_parallel_crosstalk(
        b_near_vias, r"^EL_CH", r"^SPI_", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert (
        st == "BLOCKED"
        and det["violations"][0]["parallel_overlap_mm"] >= 0.49
        and det["violations"][0]["min_centerline_perp_mm"] <= 0.105
    ), det

    st_typo, _ = check_parallel_crosstalk(
        b_par, r"^NO_SUCH_NET$", r"^SPI_", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st_typo == "UNVERIFIED"


def test_positive_clean_fixture() -> None:
    b_clean = _parse_str(_build_fixture_pcb(orthogonal_crossing=True))
    st1, det1 = check_nopaste_hygiene(b_clean, ["R_OPT_DNP"], ["E_SPRING1"])
    assert st1 == "PASS" and det1["self_test_passed"], det1

    st2, det2 = check_kelvin_star_isolation(
        b_clean, ("U_SENSE", "9"), ("Q_LOAD", "5"), ("R_SHUNT", "1"), ["F.Cu"], forbid_sense_vias=True
    )
    assert st2 == "PASS" and det2["self_test_passed"], det2

    st3, det3 = check_parallel_crosstalk(
        b_clean, r"^EL_CH", r"^SPI_", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st3 == "PASS" and det3["self_test_passed"], det3

    b_load_zone = _parse_str(_build_fixture_pcb(kelvin_load_star_zone_clean=True))
    st4, det4 = check_kelvin_star_isolation(
        b_load_zone, ("U_SENSE", "9"), ("Q_LOAD", "5"), ("R_SHUNT", "1"), ["F.Cu"], forbid_sense_vias=True
    )
    assert st4 == "PASS" and det4["self_test_passed"], det4

    b_vic_zone_sep = _parse_str(_build_fixture_pcb(victim_zone_separated_clean=True))
    st5, det5 = check_parallel_crosstalk(
        b_vic_zone_sep, r"^EL_CH", r"^SPI_", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st5 == "PASS" and det5["self_test_passed"], det5

    b_star_via_clean = _parse_str(_build_fixture_pcb(kelvin_star_via_bcu_load_clean=True))
    st6, det6 = check_kelvin_star_isolation(
        b_star_via_clean, ("U_SENSE", "9"), ("Q_LOAD", "5"), ("R_SHUNT", "1"), ["F.Cu"], forbid_sense_vias=True
    )
    assert st6 == "PASS" and det6["self_test_passed"], det6

    b_short_zone_clean = _parse_str(_build_fixture_pcb(short_narrow_zone_clean=True))
    st7, det7 = check_parallel_crosstalk(
        b_short_zone_clean, r"^EL_CH", r"^SPI_", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st7 == "PASS" and det7["self_test_passed"], det7
    st7_rev, det7_rev = check_parallel_crosstalk(
        b_short_zone_clean, r"^SPI_", r"^EL_CH", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st7_rev == "PASS" and det7_rev["self_test_passed"], det7_rev

    b_sep_pads = _parse_str(_build_fixture_pcb(separated_pads_clean=True))
    st8, det8 = check_parallel_crosstalk(
        b_sep_pads, r"^EL_CH", r"^SPI_", [("F.Cu", "B.Cu"), ("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st8 == "PASS" and det8["self_test_passed"], det8

    b_via_clean = _parse_str(_build_fixture_pcb(via_only_victim_clean=True))
    st9, det9 = check_parallel_crosstalk(
        b_via_clean, r"^EL_CH", r"^SPI_", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st9 == "PASS" and det9["self_test_passed"], det9
    st9_rev, det9_rev = check_parallel_crosstalk(
        b_via_clean, r"^SPI_", r"^EL_CH", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st9_rev == "PASS" and det9_rev["self_test_passed"], det9_rev

    b_far_vias = _parse_str(_build_fixture_pcb(far_disjoint_vias_clean=True))
    st10, det10 = check_parallel_crosstalk(
        b_far_vias, r"^EL_CH", r"^SPI_", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st10 == "PASS" and det10["self_test_passed"], det10
    st10_rev, det10_rev = check_parallel_crosstalk(
        b_far_vias, r"^SPI_", r"^EL_CH", [("In1.Cu", "In2.Cu")], max_perp_mm=0.18, max_parallel_mm=0.30
    )
    assert st10_rev == "PASS" and det10_rev["self_test_passed"], det10_rev

    b_arc_far = _parse_str(_build_fixture_pcb(board_paste_arc_far_clean=True))
    st11, det11 = check_nopaste_hygiene(b_arc_far, ["R_OPT_DNP"], ["E_SPRING1"])
    assert st11 == "PASS" and det11["self_test_passed"], det11

    b_poly_far = _parse_str(_build_fixture_pcb(board_paste_poly_far_clean=True))
    st12, det12 = check_nopaste_hygiene(b_poly_far, ["R_OPT_DNP"], ["E_SPRING1"])
    assert st12 == "PASS" and det12["self_test_passed"], det12


def test_rounded_pad_copper() -> None:
    def kelvin_status(shape: str, x: int, ratio: str = "") -> tuple[str, dict[str, Any]]:
        fixture = _build_fixture_pcb().rstrip()
        pad = f"""
  (footprint "Test:CURVED_PAD"
    (layer "F.Cu")
    (at {x} 12)
    (property "Reference" "TP_CURVED")
    (pad "1" smd {shape} (at 0 0) (size 6 4) (layers "F.Cu") (net 1 "CHG_SENSE") {ratio})
  )
)
"""
        board = _parse_str(fixture[:-1] + pad)
        return check_kelvin_star_isolation(
            board, ("U_SENSE", "9"), ("Q_LOAD", "5"), ("R_SHUNT", "1"), ["F.Cu"], forbid_sense_vias=True
        )

    cases = [
        ("rect", 7, "", "BLOCKED"),
        ("oval", 8, "", "BLOCKED"),
        ("roundrect", 8, "(roundrect_rratio 0.25)", "BLOCKED"),
        ("roundrect", 7, "(roundrect_rratio 0.8)", "UNVERIFIED"),
        ("oval", 7, "", "PASS"),
        ("roundrect", 7, "(roundrect_rratio 0.25)", "PASS"),
    ]
    for shape, x, ratio, expected in cases:
        status, evidence = kelvin_status(shape, x, ratio)
        assert status == expected, (shape, x, status, evidence)

    for overlap in (True, False):
        for shape in ("oval", "roundrect"):
            board = _parse_str(_build_fixture_pcb(
                parallel_pad_vs_pad=overlap, separated_pads_clean=not overlap, crosstalk_pad_shape=shape
            ))
            status, evidence = check_parallel_crosstalk(
                board, r"^EL_CH", r"^SPI_", [("F.Cu", "B.Cu"), ("In1.Cu", "In2.Cu")],
                max_perp_mm=0.18, max_parallel_mm=0.30,
            )
            assert status == ("BLOCKED" if overlap else "PASS") and evidence["self_test_passed"], evidence


def run_self_test() -> int:
    test_negative_cases_fail_first()
    test_rounded_pad_copper()
    test_positive_clean_fixture()
    print("PASS: pcb_2d_copper_gate.py --self-test (42 negative + 16 positive + built-in mutation self-tests)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="2D physical copper geometry gate (nopaste, Kelvin/star isolation, parallel crosstalk)")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("board", nargs="?", type=Path)
    ap.add_argument("manifest", nargs="?", type=Path)
    args = ap.parse_args()
    if args.self_test:
        return run_self_test()
    if args.board is None or args.manifest is None:
        ap.error("board and manifest are required unless --self-test is given")
    res = evaluate_board_manifest(args.board.resolve(), json.loads(args.manifest.read_text(encoding="utf-8")))
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["status"] == "PASS" else (1 if res["status"] == "BLOCKED" else 2)


if __name__ == "__main__":
    raise SystemExit(main())
