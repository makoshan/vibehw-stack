#!/usr/bin/env python3
"""真人量产级结构设计六道硬核门禁审计器（支持 --self-test 正反例自证与 --template 模板导出）。

审计维度：
1. 软硬复合锁紧刚性限位柱旁路门禁（防软胶压溃与跨距起拱）
2. 内沉头自攻啮合深度、主从阶梯底孔与盲底防穿门禁
3. 壳体等壁厚比与同心内外圆角（R_out = R_in + t）门禁
4. 公母止口横向紧配与纵向 Z 避空防顶死门禁
5. T 槽一体悬臂侧键柔度长厚比与防卡键间隙门禁
6. 五件套交付隔离门禁（平展制造真源 vs 弯折效果图分离 + 按工艺拆包）
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys
from typing import Any, Dict, List, Tuple


BASELINE_SPEC: Dict[str, Any] = {
    "name": "UG-NX-Wearable-48Ch-Baseline",
    "clamp_sandwich": {
        "enabled": True,
        "strap_width_mm": 25.0,
        "screw_count": 3,
        "screw_pitch_mm": 10.0,
        "strap_free_thick_mm": 3.20,
        "strap_clamped_thick_mm": 2.90,
        "soft_liner_thick_mm": 1.20,
        "boss_height_mm": 1.80,
        "boss_outer_dia_mm": 4.00,
        "soft_hole_dia_mm": 4.30,
        "cosmetic_recess_depth_mm": 0.30,
        "cosmetic_patch_thick_mm": 0.20,
        "cosmetic_side_clearance_mm": 0.15,
    },
    "self_tapping": {
        "enabled": True,
        "screw_nominal_dia_mm": 2.00,
        "screw_length_mm": 7.00,
        "head_recessed_inside_case": True,
        "engage_depth_mm": 2.55,
        "blind_bottom_wall_mm": 0.75,
        "center_pilot_dia_mm": 1.60,
        "outer_pilot_dia_mm": 1.50,
    },
    "shell_wall_fillet": {
        "nominal_wall_mm": 1.20,
        "max_local_wall_mm": 1.40,
        "outer_corner_r_mm": 4.00,
        "inner_corner_r_mm": 2.80,
        "top_visual_chamfer": True,
    },
    "lip_and_snap": {
        "lip_xy_clearance_mm": 0.10,
        "lip_z_clearance_mm": 0.10,
        "snap_undercut_mm": 0.38,
        "exterior_screw_exposed": False,
    },
    "cantilever_button": {
        "enabled": True,
        "beam_length_mm": 6.50,
        "beam_thick_mm": 0.70,
        "window_clearance_mm": 0.20,
        "protrusion_mm": 0.65,
        "vertical_drop_in_locked_by_cover": True,
    },
    "deliverables": {
        "flat_manufacturing_step": "全套.stp",
        "bent_display_step": "效果图.stp",
        "flat_and_bent_isolated": True,
        "process_split_steps": ["白色SLA打印件.stp", "软胶件.stp"],
        "engineering_dxfs": ["压块.dxf", "TPU.dxf", "表带.dxf"],
        "assembly_media_or_fastener_specs": ["movie.avi", "KA2.0X7镀镍碳钢.png", "KB2.0X7镀镍碳钢.png"],
    },
}


def audit_spec(spec: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    errors: List[str] = []
    warnings: List[str] = []

    # 1. 软硬复合锁紧刚性限位柱旁路门禁
    cs = spec.get("clamp_sandwich", {})
    if cs.get("enabled", False):
        w = float(cs["strap_width_mm"])
        n_scr = int(cs["screw_count"])
        pitch = float(cs["screw_pitch_mm"])
        max_span = pitch if n_scr >= 2 else w
        if w >= 20.0 and (n_scr < 3 or max_span > 14.0):
            errors.append(
                f"[G1-跨距失压风险] 带宽 {w:.1f}mm 仅用 {n_scr} 钉（跨距 {max_span:.1f}mm > 14.0mm），易出现跨中失压与起拱；应改一字 ≥3 钉且节距 ≤12mm"
            )
        t_free = float(cs["strap_free_thick_mm"])
        t_clamp = float(cs["strap_clamped_thick_mm"])
        delta_strap = round(t_free - t_clamp, 4)
        comp_ratio = delta_strap / t_free if t_free > 0 else 0.0
        if not (0.04 <= comp_ratio <= 0.25):
            errors.append(
                f"[G1-织带压缩率异常] 织带自由厚 {t_free:.2f}mm → 夹紧厚 {t_clamp:.2f}mm（压缩率 {comp_ratio*100:.1f}% 不在 4%~25% 有效防滑窗口）"
            )
        h_boss = float(cs["boss_height_mm"])
        t_soft = float(cs["soft_liner_thick_mm"])
        cavity_h = round(h_boss - delta_strap, 4)
        soft_axial_gap = round(cavity_h - t_soft, 4)
        if soft_axial_gap < 0.08:
            errors.append(
                f"[G1-软胶受压起拱] 刚性柱扣除织带压入后的净腔高 {cavity_h:.2f}mm - 软胶厚 {t_soft:.2f}mm = {soft_axial_gap:.2f}mm < 0.08mm；软胶未被刚性限位柱旁路，锁紧必挤压起拱"
            )
        radial_gap = (float(cs["soft_hole_dia_mm"]) - float(cs["boss_outer_dia_mm"])) / 2.0
        if radial_gap < 0.10:
            errors.append(
                f"[G1-软胶孔径干涉] 软胶过孔与刚性限位柱单边间隙 {radial_gap:.3f}mm < 0.10mm，受热或微弯易顶翘"
            )
        if cs.get("cosmetic_recess_depth_mm", 0.0) < cs.get("cosmetic_patch_thick_mm", 0.0):
            warnings.append("[G1-贴片凸出] 遮丑贴片厚度大于压块底沉槽深度，贴肤面可能刮擦起边")

    # 2. 内沉头自攻与盲底防穿门禁
    st = spec.get("self_tapping", {})
    if st.get("enabled", False):
        d = float(st["screw_nominal_dia_mm"])
        eng = float(st["engage_depth_mm"])
        blind = float(st["blind_bottom_wall_mm"])
        if not st.get("head_recessed_inside_case", False):
            warnings.append("[G2-螺丝外露] 螺丝头未藏于壳体内腔沉头窝，贴肤或外露存在藏汗与脱落风险")
        if eng < 1.15 * d:
            errors.append(
                f"[G2-自攻啮合不足] 自攻有效啮合深度 {eng:.2f}mm < {1.15*d:.2f}mm (1.15×M{d:g})，易滑牙拉脱"
            )
        if blind < 0.60:
            errors.append(
                f"[G2-盲孔穿底风险] 螺丝尖端至外底面残余盲底壁厚 {blind:.2f}mm < 0.60mm，拧紧易顶破刺伤"
            )
        c_dia = float(st["center_pilot_dia_mm"])
        o_dia = float(st["outer_pilot_dia_mm"])
        for label, pd in (("中心底孔", c_dia), ("两侧底孔", o_dia)):
            bite = (d - pd) / 2.0
            if not (0.12 <= bite <= 0.32):
                errors.append(f"[G2-咬胶量越界] {label} Ø{pd:.2f}mm 对 M{d:g} 单边咬胶 {bite:.2f}mm 不在 [0.12, 0.32]mm")
        if c_dia < o_dia:
            warnings.append("[G2-主从底孔反转] 建议中心导向孔不小于两侧锁紧孔（如中心 Ø1.60 + 两侧 Ø1.50），便于首钉对中防裂")

    # 3. 壳体等壁厚与同心圆角门禁
    sw = spec.get("shell_wall_fillet", {})
    t_nom = float(sw["nominal_wall_mm"])
    t_max = float(sw["max_local_wall_mm"])
    if t_nom < 0.80 or (t_max / t_nom) >= 2.0:
        errors.append(
            f"[G3-壁厚比失控] 主壁厚 {t_nom:.2f}mm、最大局部壁厚 {t_max:.2f}mm（比值 {t_max/t_nom:.2f} ≥ 2.0 或过薄），易缩水翘曲"
        )
    r_out = float(sw["outer_corner_r_mm"])
    r_in = float(sw["inner_corner_r_mm"])
    corner_wall_err = abs((r_out - r_in) - t_nom)
    if corner_wall_err > 0.25:
        errors.append(
            f"[G3-拐角不等壁厚] 外圆角 R{r_out:.2f} - 内圆角 R{r_in:.2f} = {r_out-r_in:.2f}mm，偏离主壁厚 {t_nom:.2f}mm 达 {corner_wall_err:.2f}mm (>0.25mm)"
        )

    # 4. 公母止口双维公差门禁
    ls = spec.get("lip_and_snap", {})
    xy_clr = float(ls["lip_xy_clearance_mm"])
    z_clr = float(ls["lip_z_clearance_mm"])
    if not (0.05 <= xy_clr <= 0.20):
        errors.append(f"[G4-止口横向间隙失配] 止口 XY 单边间隙 {xy_clr:.2f}mm 不在 [0.05, 0.20]mm（过小装不进，过大晃动异响）")
    if z_clr < 0.06:
        errors.append(
            f"[G4-止口Z向顶死] 止口顶面 Z 向避空 {z_clr:.2f}mm < 0.06mm，公差波动会先顶死内止口导致外分模线合不拢留缝"
        )
    undercut = float(ls["snap_undercut_mm"])
    if not (0.25 <= undercut <= 0.60):
        warnings.append(f"[G4-卡扣量偏离常规] 卡扣扣合量 {undercut:.2f}mm 建议落在 0.30~0.50mm")

    # 5. L 形一体悬臂侧键门禁
    cb = spec.get("cantilever_button", {})
    if cb.get("enabled", False):
        bl = float(cb["beam_length_mm"])
        bt = float(cb["beam_thick_mm"])
        ratio = bl / bt if bt > 0 else 0.0
        w_clr = float(cb["window_clearance_mm"])
        if not (5.5 <= ratio <= 16.0) or bt < 0.50:
            errors.append(
                f"[G5-悬臂梁刚度失配] 悬臂长 {bl:.2f}mm / 厚 {bt:.2f}mm（长厚比 {ratio:.1f} 不在 [5.5, 16.0] 或薄于 0.50mm），按不动或易折断"
            )
        if not (0.12 <= w_clr <= 0.35):
            errors.append(f"[G5-侧键卡窗/漏缝] 键帽窗口单边间隙 {w_clr:.2f}mm 不在 [0.12, 0.35]mm")
        if not cb.get("vertical_drop_in_locked_by_cover", False):
            errors.append("[G5-装配死锁/脱出风险] 侧键未采用垂直滑入 T 槽并由上盖压舌锁死架构")

    # 6. 五件套交付与制造/展示隔离门禁
    dl = spec.get("deliverables", {})
    flat_stp = str(dl.get("flat_manufacturing_step", "")).strip()
    bent_stp = str(dl.get("bent_display_step", "")).strip()
    if not flat_stp or not dl.get("flat_and_bent_isolated", False) or (bent_stp and flat_stp == bent_stp):
        errors.append("[G6-制造真源混染] 未物理隔离『平展正交制造真源 .stp』与『弯折佩戴效果图 .stp』")
    if len(dl.get("process_split_steps", [])) < 2:
        errors.append("[G6-缺按工艺拆包] 缺少按加工工艺拆分的独立 STEP 包（如硬胶 SLA 包 + 软胶复模包）")
    if len(dl.get("engineering_dxfs", [])) < 1:
        errors.append("[G6-缺2D控制工程图] 缺少关键公差件或成品改制开孔的 2D DXF 工程图")

    return errors, warnings


def run_self_test() -> int:
    # 正例：真人工程师基线必须 0 error
    errs, _ = audit_spec(BASELINE_SPEC)
    if errs:
        print(f"FAIL: 真人基线正例误报错误: {errs}", file=sys.stderr)
        return 1

    # 6 组必败变异反例（对应 AI 最常见的 6 类结构错误）
    mutations = [
        ("反例1-无刚性限位柱直压软胶", ("clamp_sandwich", "boss_height_mm"), 1.30),
        ("反例2-自攻螺丝过长穿破盲底", ("self_tapping", "blind_bottom_wall_mm"), 0.35),
        ("反例3-拐角内外圆角不等壁厚", ("shell_wall_fillet", "inner_corner_r_mm"), 1.50),
        ("反例4-止口Z向零间隙顶死外缝", ("lip_and_snap", "lip_z_clearance_mm"), 0.00),
        ("反例5-悬臂侧键过粗按不动", ("cantilever_button", "beam_thick_mm"), 1.80),
        ("反例6-制造真源与效果图未隔离", ("deliverables", "flat_and_bent_isolated"), False),
    ]
    for title, (sec, key), bad_val in mutations:
        bad = copy.deepcopy(BASELINE_SPEC)
        bad[sec][key] = bad_val
        m_errs, _ = audit_spec(bad)
        if not m_errs:
            print(f"FAIL: 必败变异未被拦截 -> {title} ({sec}.{key}={bad_val})", file=sys.stderr)
            return 1

    print("PASS: audit_human_structure --self-test 通过（1 组真人量产基线正例全绿 + 6 组 AI 常见结构缺陷反例 100% 拦截）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="真人量产级结构设计六门禁参数审计工具")
    ap.add_argument("spec_json", nargs="?", help="待审计的结构设计参数 JSON 路径")
    ap.add_argument("--self-test", action="store_true", help="运行内置正反例自检")
    ap.add_argument("--template", action="store_true", help="输出标准参数 JSON 模板")
    args = ap.parse_args()

    if args.self_test:
        return run_self_test()
    if args.template:
        print(json.dumps(BASELINE_SPEC, ensure_ascii=False, indent=2))
        return 0
    if not args.spec_json:
        ap.print_help()
        return 2
    if not os.path.isfile(args.spec_json):
        print(f"ERROR: 找不到参数文件 {args.spec_json}", file=sys.stderr)
        return 2

    with open(args.spec_json, "r", encoding="utf-8") as fp:
        spec = json.load(fp)
    errs, warns = audit_spec(spec)
    print(f"=== 真人结构设计六门禁审计: {spec.get('name', args.spec_json)} ===")
    for w in warns:
        print(f"  WARN: {w}")
    if errs:
        for e in errs:
            print(f"  FAIL: {e}")
        print(f"结论: BLOCKED（{len(errs)} 项硬门禁未过，{len(warns)} 项提醒）")
        return 1
    print(f"结论: VERIFIED（6 道硬门禁全过，{len(warns)} 项提醒；物理手感与公差仍须首样实装验收）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
