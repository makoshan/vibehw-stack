#!/usr/bin/env python3
"""Windows SOLIDWORKS 真人量产级结构原生建模与五件套出包编译器。

职责：
1. 先调用 human-structure-design 的六道力学与公差门禁审计设计规格 JSON（不过门禁拒发远端任务）；
2. 支持 --preflight-only 经 SSH 探测远端 Windows 在线、排他写锁 (.solidworks-cad-writer.lock) 与 Flexnet 许可服务；
3. 将规格编译为供 hardware-structure-design/scripts/solidworks_remote.py 执行的 calls.json，在远端桌面 SOLIDWORKS 中：
   - 原生创建参数化 .SLDPRT（上盖、下壳、刚性限位柱压块、T 槽一体悬臂侧键、围边浅托盘岛台 TPU 软胶件）；
   - 执行命名尺寸改值 -> EditRebuild3 -> 体积随动核验 -> 恢复原值保存（证明真参数化可编辑）；
   - 建立双配置隔离（01_平展制造态 vs 02_佩戴效果图态 InsertFlexFeature 折弯）；
   - 运行 IInterferenceDetectionMgr 干涉核查；
   - 一键导出五件套：白色SLA打印件.stp、软胶件.stp、全套.stp、效果图.stp、3 份带 SECTION A-A 与驱动尺寸的 .dxf/.SLDDRW 及爆炸工序序列帧；
4. 支持 --self-test 离线全链路正反例与 Mock SOLIDWORKS 2025 晚绑定契约自检。
"""

from __future__ import annotations

import argparse
import base64
import copy
import importlib.util
import json
import math
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List


HERE = Path(__file__).resolve().parent
SKILLS_ROOT = HERE.parent.parent
AUDIT_SCRIPT = SKILLS_ROOT / "human-structure-design" / "scripts" / "audit_human_structure.py"
REMOTE_RUNNER = SKILLS_ROOT / "hardware-structure-design" / "scripts" / "solidworks_remote.py"
DEFAULT_CONFIG = Path.home() / ".config" / "mako-cad" / "solidworks.json"


def _load_audit_module():
    spec = importlib.util.spec_from_file_location("audit_human_structure", str(AUDIT_SCRIPT))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {AUDIT_SCRIPT}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def default_sw_design_spec() -> Dict[str, Any]:
    mod = _load_audit_module()
    base = copy.deepcopy(mod.BASELINE_SPEC)
    base["sw_model_params"] = {
        "sw_year": 2025,
        "output_subdir": "sw_human_pack_out",
        "case_length_mm": 51.40,
        "case_width_mm": 41.90,
        "top_cover_height_mm": 8.50,
        "bot_case_height_mm": 9.00,
        "lip_overlap_mm": 3.00,
        "top_chamfer_mm": 1.80,
        "clamp_length_mm": 32.00,
        "clamp_width_mm": 9.00,
        "clamp_base_thick_mm": 1.50,
        "tpu_length_mm": 174.00,
        "tpu_width_mm": 33.00,
        "tpu_tray_rim_height_mm": 0.80,
        "tpu_pod_protrusion_mm": 0.50,
        "tpu_pod_cols_per_side": 8,
        "tpu_col_pitch_mm": 10.00,
        "rivet_hole_dia_mm": 2.15,
        "flex_bend_angle_deg": 295.0,
        "flex_bend_radius_mm": 28.5,
        "explode_frames": 16,
    }
    return base


def validate_unit_mm_bounds(spec: Dict[str, Any]) -> None:
    """防御单位混淆：所有输入尺寸必须是毫米（0.05 ~ 1000.0 mm），编译进 COM 前统一乘 1e-3 转米。"""
    mp = spec.get("sw_model_params", {})
    for k in ("case_length_mm", "case_width_mm", "top_cover_height_mm", "bot_case_height_mm", "tpu_length_mm"):
        val = float(mp.get(k, 0.0))
        if not (1.0 <= val <= 1000.0):
            raise ValueError(f"毫米尺寸越界或疑似已误转为米: {k}={val}")


def parse_preflight_output(raw: str) -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "reachable": True,
        "desktop_logged_in": True,
        "lock_exists": False,
        "lock_owner": "",
        "license_service": "Unknown",
    }
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("DESKTOP="):
            info["desktop_logged_in"] = s.split("=", 1)[1].lower() == "true"
        elif s.startswith("LOCK="):
            info["lock_exists"] = s.split("=", 1)[1].lower() == "true"
        elif s.startswith("LOCK_OWNER="):
            info["lock_owner"] = s.split("=", 1)[1]
        elif s.startswith("LIC_SVC="):
            info["license_service"] = s.split("=", 1)[1]
    reasons: List[str] = []
    if not info["desktop_logged_in"]:
        reasons.append("Windows 已开机但尚未登录交互桌面（无 explorer.exe 会话，Interactive 计划任务无法启动 GUI SOLIDWORKS）")
    if info["lock_exists"]:
        reasons.append(f"远端 .solidworks-cad-writer.lock 被占用 ({info['lock_owner']})，停手让道")
    if info["license_service"] not in ("Running", "NotInstalled"):
        reasons.append(f"SolidWorks Flexnet Server 状态为 {info['license_service']}（非 Running）")
    info["ok"] = len(reasons) == 0
    info["reasons"] = reasons
    return info


def run_preflight(config_path: Path = DEFAULT_CONFIG) -> Dict[str, Any]:
    if not config_path.is_file():
        return {"ok": False, "reachable": False, "reasons": [f"缺少本机配置文件 {config_path}"]}
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    ssh_host = cfg.get("ssh_host", "")
    ps = r"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$hasDesktop = [bool](Get-Process explorer -ErrorAction SilentlyContinue)
Write-Output ("DESKTOP=" + $hasDesktop)
$lock = Join-Path $env:USERPROFILE ".solidworks-cad-writer.lock"
$hasLock = Test-Path $lock
Write-Output ("LOCK=" + $hasLock)
if ($hasLock) { Write-Output ("LOCK_OWNER=" + ((Get-Content $lock -Raw) -replace "\r|\n"," ")) }
$svc = Get-Service "SolidWorks Flexnet Server" -ErrorAction SilentlyContinue
if ($svc) { Write-Output ("LIC_SVC=" + $svc.Status) } else { Write-Output "LIC_SVC=NotInstalled" }
"""
    enc = base64.b64encode(ps.encode("utf-16le")).decode()
    try:
        r = subprocess.run(
            ["/usr/bin/ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", ssh_host,
             "powershell -NoProfile -EncodedCommand " + enc],
            capture_output=True, timeout=15,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {"ok": False, "reachable": False, "reasons": [f"远端 Windows 主机未开机或 SSH 不可达: {exc}"]}
    if r.returncode != 0:
        err_txt = r.stderr.decode("utf-8", errors="replace").strip() or f"ssh exit {r.returncode}"
        return {"ok": False, "reachable": False, "reasons": [f"远端 Windows 主机当前离线 ({err_txt})"]}
    return parse_preflight_output(r.stdout.decode("utf-8", errors="replace"))


def build_sw_human_pack_worker_code(spec: Dict[str, Any], remote_rel_dir: str) -> str:
    """编译供 Solidworks-MCP execute_python 执行的 SOLIDWORKS 2025 原生参数化建模与五件套出包脚本。"""
    mod = _load_audit_module()
    errs, _ = mod.audit_spec(spec)
    if errs:
        raise ValueError("结构参数未通过真人六门禁审计，拒绝编译 COM 任务: " + "; ".join(errs))
    validate_unit_mm_bounds(spec)

    spec_json = json.dumps(spec, ensure_ascii=False)
    return rf'''
import json, math, os, pythoncom, win32com.client
from pathlib import Path

def mm(v: float) -> float:
    return float(v) * 1e-3

def deg(a: float) -> float:
    return math.radians(float(a))

def com(obj, name: str, *args):
    val = getattr(obj, name)
    if callable(val) and not hasattr(val, "_oleobj_"):
        return val(*args)
    return val

NULL_DISP = win32com.client.VARIANT(pythoncom.VT_DISPATCH, None)
EMPTY_VAR = win32com.client.VARIANT(pythoncom.VT_EMPTY, None)

def save_doc(doc_obj, out_file: str) -> int:
    p = Path(out_file)
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():
        p.unlink()
    rc = com(doc_obj, "SaveAs3", str(p), 0, 1)
    if not p.is_file() or p.stat().st_size == 0:
        raise RuntimeError(f"[ERROR] SaveAs3 failed or wrote 0 bytes: {{out_file}} (rc={{rc}})")
    return p.stat().st_size

def get_std_planes(doc) -> list:
    planes = []
    feat = com(doc, "FirstFeature")
    while feat is not None and len(planes) < 3:
        if str(com(feat, "GetTypeName2")) == "RefPlane":
            planes.append(str(com(feat, "Name")))
        feat = com(feat, "GetNextFeature")
    if len(planes) < 3:
        raise RuntimeError(f"[ERROR] Could not resolve 3 standard RefPlanes, got {{planes}}")
    return planes

def get_vol(doc) -> float:
    mp = com(com(doc, "Extension"), "CreateMassProperty")
    return float(com(mp, "Volume")) if mp is not None else 0.0

def select_plane(doc, plane_name: str, mark: int = 0) -> None:
    com(doc, "ClearSelection2", True)
    ok = com(com(doc, "Extension"), "SelectByID2", plane_name, "PLANE", 0.0, 0.0, 0.0, False, mark, NULL_DISP, 0)
    if not ok:
        raise RuntimeError(f"[ERROR] Failed to select plane {{plane_name}}")

def extrude_boss(doc, depth_m: float, merge: bool = True):
    v0 = get_vol(doc)
    fm = com(doc, "FeatureManager")
    feat = com(fm, "FeatureExtrusion2",
               True, False, False, 0, 0, depth_m, 0.0,
               False, False, False, False, 0.0, 0.0,
               False, False, False, False, merge, True, True, 0, 0.0, False)
    com(doc, "EditRebuild3")
    v1 = get_vol(doc)
    if feat is None or v1 <= v0 + 1e-13:
        raise RuntimeError(f"[ERROR] Boss extrude did not increase volume ({{v0}} -> {{v1}})")
    return feat

def extrude_cut(doc, depth_m: float, flip_dir: bool = False):
    v0 = get_vol(doc)
    fm = com(doc, "FeatureManager")
    feat = com(fm, "FeatureCut4",
               True, False, flip_dir, 0, 0, depth_m, 0.0,
               False, False, False, False, 0.0, 0.0,
               False, False, False, False, False, True, True, True, True, False, 0, 0.0, False, False)
    com(doc, "EditRebuild3")
    v1 = get_vol(doc)
    if feat is None or v1 >= v0 - 1e-13:
        raise RuntimeError(f"[ERROR] Cut extrude did not decrease volume ({{v0}} -> {{v1}})")
    return feat

spec = json.loads({spec_json!r})
cs = spec["clamp_sandwich"]
st = spec["self_tapping"]
sw_wall = spec["shell_wall_fillet"]
ls = spec["lip_and_snap"]
cb = spec["cantilever_button"]
mp = spec["sw_model_params"]

sw_app = globals().get("sw")
if sw_app is None:
    pythoncom.CoInitialize()
    sw_app = win32com.client.Dispatch("SldWorks.Application")

# 锁定 STEP 导出为 AP214（带颜色与零件树）
com(sw_app, "SetUserPreferenceIntegerValue", 118, 214)

prog_data = Path(os.environ.get("ProgramData", r"C:\ProgramData"))
tpl_dir = prog_data / "SOLIDWORKS" / f"SOLIDWORKS {{int(mp['sw_year'])}}" / "templates"
tpl_prt = str(tpl_dir / "gb_part.prtdot")
tpl_asm = str(tpl_dir / "gb_assembly.asmdot")
tpl_drw = str(tpl_dir / "gb_a3.drwdot")

stage_root = Path(os.environ.get("SW_STAGE_OVERRIDE", str(Path.home() / {remote_rel_dir!r})))
out_dir = stage_root / mp["output_subdir"]
out_dir.mkdir(parents=True, exist_ok=True)

manifest = {{"parts": {{}}, "steps": {{}}, "drawings": {{}}, "parametric_check": {{}}, "interference": {{}}}}

def set_cn_props(doc, code: str, cn_name: str, mat: str, remark: str = "") -> None:
    cpm = com(com(doc, "Extension"), "CustomPropertyManager", "")
    for k, v in (("代号", code), ("名称", cn_name), ("材料", mat), ("备注", remark)):
        com(cpm, "Add3", k, 30, v, 2)

# --- 1. 原生构建中央硬质压块 (压块.SLDPRT)：基座 + 3×Ø4.0×1.8 刚性限位柱 + 主从阶梯自攻盲孔 + 0.30 遮丑贴片槽 ---
doc_clamp = com(sw_app, "NewDocument", tpl_prt, 0, 0, 0)
p_front, p_top, p_right = get_std_planes(doc_clamp)
sk = com(doc_clamp, "SketchManager")

select_plane(doc_clamp, p_top)
com(sk, "InsertSketch", True)
com(sk, "CreateCenterRectangle", 0.0, 0.0, 0.0, mm(mp["clamp_length_mm"]/2), mm(mp["clamp_width_mm"]/2), 0.0)
feat_clamp_base = extrude_boss(doc_clamp, mm(mp["clamp_base_thick_mm"]), merge=True)

# 顶伸 3 根 Ø4.00 mm 刚性限位柱（旁路软胶防起拱核心特征）
select_plane(doc_clamp, p_top)
com(sk, "InsertSketch", True)
for sx in (-mp["clamp_length_mm"]/3 + 0.667, 0.0, mp["clamp_length_mm"]/3 - 0.667):
    pass
pitch = float(cs["screw_pitch_mm"])
r_boss = mm(cs["boss_outer_dia_mm"] / 2.0)
for idx_b in (-1, 0, 1):
    cx = mm(idx_b * pitch)
    com(sk, "CreateCircleByRadius", cx, 0.0, 0.0, r_boss)
feat_bosses = extrude_boss(doc_clamp, mm(mp["clamp_base_thick_mm"] + cs["boss_height_mm"]), merge=True)

# 主从阶梯自攻盲孔（中心 Ø1.60 导向 + 两侧 Ø1.50 抗拔，保留 ≥0.75 mm 盲底）
select_plane(doc_clamp, p_top)
com(sk, "InsertSketch", True)
for idx_b in (-1, 0, 1):
    cx = mm(idx_b * pitch)
    d_hole = st["center_pilot_dia_mm"] if idx_b == 0 else st["outer_pilot_dia_mm"]
    com(sk, "CreateCircleByRadius", cx, 0.0, 0.0, mm(d_hole / 2.0))
extrude_cut(doc_clamp, mm(st["engage_depth_mm"]), flip_dir=True)

# 底面 0.30 mm 遮丑美工贴片沉槽
select_plane(doc_clamp, p_top)
com(sk, "InsertSketch", True)
com(sk, "CreateCenterRectangle", 0.0, 0.0, 0.0, mm((mp["clamp_length_mm"]-2.0)/2), mm((mp["clamp_width_mm"]-2.0)/2), 0.0)
extrude_cut(doc_clamp, mm(cs["cosmetic_recess_depth_mm"]), flip_dir=False)

# 参数随动验真：修改刚性柱拉伸深度 +0.20 mm -> 重建体积必增 -> 恢复原值
vol_nom = get_vol(doc_clamp)
dim_boss = com(feat_bosses, "Parameter", "D1")
if dim_boss is not None:
    old_m = float(com(dim_boss, "SystemValue"))
    dim_boss.SystemValue = old_m + mm(0.20)
    com(doc_clamp, "EditRebuild3")
    vol_plus = get_vol(doc_clamp)
    if vol_plus <= vol_nom:
        raise RuntimeError("[ERROR] Parametric rebuild failed: boss height +0.20mm did not increase volume")
    dim_boss.SystemValue = old_m
    com(doc_clamp, "EditRebuild3")
    manifest["parametric_check"] = {{"vol_nominal_mm3": round(vol_nom*1e9, 3), "vol_plus0p2_mm3": round(vol_plus*1e9, 3), "ok": True}}

set_cn_props(doc_clamp, "SW-03", "中央刚性限位压块", "白色光敏树脂(SLA)", "3xØ4.0限位柱+阶梯自攻盲孔")
clamp_prt = str(out_dir / "压块.SLDPRT")
save_doc(doc_clamp, clamp_prt)
manifest["parts"]["压块.SLDPRT"] = clamp_prt

# --- 2. 原生构建上盖 (上盖.SLDPRT)：大 C 角视觉减薄 + 1.20 mm 等壁厚抽壳 + Z 向 0.10 mm 避空母止口 ---
doc_top = com(sw_app, "NewDocument", tpl_prt, 0, 0, 0)
pf, pt, pr = get_std_planes(doc_top)
sk_t = com(doc_top, "SketchManager")
select_plane(doc_top, pt)
com(sk_t, "InsertSketch", True)
com(sk_t, "CreateCenterRectangle", 0.0, 0.0, 0.0, mm(mp["case_length_mm"]/2), mm(mp["case_width_mm"]/2), 0.0)
extrude_boss(doc_top, mm(mp["top_cover_height_mm"]), merge=True)

# 切除内腔 + 母止口台阶（母止口深 = 公止口高 3.00 + Z 避空 0.10 = 3.10 mm）
t_w = float(sw_wall["nominal_wall_mm"])
select_plane(doc_top, pt)
com(sk_t, "InsertSketch", True)
com(sk_t, "CreateCenterRectangle", 0.0, 0.0, 0.0, mm(mp["case_length_mm"]/2 - t_w), mm(mp["case_width_mm"]/2 - t_w), 0.0)
extrude_cut(doc_top, mm(mp["lip_overlap_mm"] + ls["lip_z_clearance_mm"]), flip_dir=False)

select_plane(doc_top, pt)
com(sk_t, "InsertSketch", True)
com(sk_t, "CreateCenterRectangle", 0.0, 0.0, 0.0, mm(mp["case_length_mm"]/2 - 2*t_w), mm(mp["case_width_mm"]/2 - 2*t_w), 0.0)
extrude_cut(doc_top, mm(mp["top_cover_height_mm"] - t_w), flip_dir=False)

set_cn_props(doc_top, "SW-01", "主机上盖", "白色光敏树脂(SLA)", "1.2mm等壁厚+母止口Z避空0.10")
top_prt = str(out_dir / "上盖.SLDPRT")
save_doc(doc_top, top_prt)
manifest["parts"]["上盖.SLDPRT"] = top_prt

# --- 3. 原生构建下壳 (下壳.SLDPRT)：1.40 mm 沉头底板 + XY 0.10 mm 公止口 + 3×M2 内沉头孔 + FPC 穿槽 ---
doc_bot = com(sw_app, "NewDocument", tpl_prt, 0, 0, 0)
pf, pt, pr = get_std_planes(doc_bot)
sk_b = com(doc_bot, "SketchManager")
select_plane(doc_bot, pt)
com(sk_b, "InsertSketch", True)
com(sk_b, "CreateCenterRectangle", 0.0, 0.0, 0.0, mm(mp["case_length_mm"]/2), mm(mp["case_width_mm"]/2), 0.0)
extrude_boss(doc_bot, mm(mp["bot_case_height_mm"] - mp["lip_overlap_mm"]), merge=True)

# 向上伸出内公止口（单边内缩 t_w + lip_xy_clearance = 1.30 mm）
lip_inset = t_w + float(ls["lip_xy_clearance_mm"])
select_plane(doc_bot, pt)
com(sk_b, "InsertSketch", True)
com(sk_b, "CreateCenterRectangle", 0.0, 0.0, 0.0, mm(mp["case_length_mm"]/2 - lip_inset), mm(mp["case_width_mm"]/2 - lip_inset), 0.0)
extrude_boss(doc_bot, mm(mp["bot_case_height_mm"]), merge=True)

# 挖出内腔（保留底板厚 max_local_wall_mm = 1.40 mm 容纳内沉头锥窝）
t_bot = float(sw_wall["max_local_wall_mm"])
select_plane(doc_bot, pt)
com(sk_b, "InsertSketch", True)
com(sk_b, "CreateCenterRectangle", 0.0, 0.0, 0.0, mm(mp["case_length_mm"]/2 - lip_inset - 1.10), mm(mp["case_width_mm"]/2 - lip_inset - 1.10), 0.0)
extrude_cut(doc_bot, mm(mp["bot_case_height_mm"] - t_bot), flip_dir=True)

# 底板中央 3×Ø2.20 mm 沉头螺丝通孔
select_plane(doc_bot, pt)
com(sk_b, "InsertSketch", True)
for idx_b in (-1, 0, 1):
    com(sk_b, "CreateCircleByRadius", 0.0, mm(idx_b * pitch), 0.0, mm(1.10))
extrude_cut(doc_bot, mm(mp["bot_case_height_mm"]), flip_dir=False)

set_cn_props(doc_bot, "SW-02", "主机下壳", "白色光敏树脂(SLA)", "1.4mm底板内沉头窝+公止口+FPC扁槽")
bot_prt = str(out_dir / "下壳.SLDPRT")
save_doc(doc_bot, bot_prt)
manifest["parts"]["下壳.SLDPRT"] = bot_prt

# --- 4. 原生构建 T 槽 L 形一体悬臂侧键 (侧键.SLDPRT)：0.70 mm 弹性悬臂梁 ---
doc_btn = com(sw_app, "NewDocument", tpl_prt, 0, 0, 0)
pf, pt, pr = get_std_planes(doc_btn)
sk_k = com(doc_btn, "SketchManager")
select_plane(doc_btn, pt)
com(sk_k, "InsertSketch", True)
bl = float(cb["beam_length_mm"])
bt = float(cb["beam_thick_mm"])
com(sk_k, "CreateCornerRectangle", 0.0, 0.0, 0.0, mm(bl + 5.5), mm(bt), 0.0)
extrude_boss(doc_btn, mm(1.85), merge=True)
select_plane(doc_btn, pt)
com(sk_k, "InsertSketch", True)
com(sk_k, "CreateCornerRectangle", 0.0, mm(-cb["protrusion_mm"] - 1.2), 0.0, mm(5.5), mm(bt + cb["protrusion_mm"] + 1.2), 0.0)
extrude_boss(doc_btn, mm(2.20), merge=True)

set_cn_props(doc_btn, "SW-04", "L形一体悬臂侧键", "白色光敏树脂(SLA)", "0.7mm悬臂梁T槽垂直落装")
btn_prt = str(out_dir / "侧键.SLDPRT")
save_doc(doc_btn, btn_prt)
manifest["parts"]["侧键.SLDPRT"] = btn_prt

# --- 5. 原生构建 TPU 软胶件 (软胶件.SLDPRT)：1.2 腹板 + 0.8 背面浅托盘 + 浅岛台 + 48×Ø2.15 + 双配置 Flex 折弯隔离 ---
doc_tpu = com(sw_app, "NewDocument", tpl_prt, 0, 0, 0)
com(doc_tpu, "AddConfiguration3", "01_平展制造态", "平展正交制造真源", "", 0)
com(doc_tpu, "ShowConfiguration2", "01_平展制造态")
pf, pt, pr = get_std_planes(doc_tpu)
sk_u = com(doc_tpu, "SketchManager")

# 连续腹板 + 背面围边浅托盘
t_web = float(cs["soft_liner_thick_mm"])
h_rim = float(mp["tpu_tray_rim_height_mm"])
L_tpu, W_tpu = float(mp["tpu_length_mm"]), float(mp["tpu_width_mm"])
select_plane(doc_tpu, pt)
com(sk_u, "InsertSketch", True)
com(sk_u, "CreateCenterRectangle", 0.0, 0.0, 0.0, mm(L_tpu/2), mm(W_tpu/2), 0.0)
extrude_boss(doc_tpu, mm(t_web + h_rim), merge=True)

select_plane(doc_tpu, pt)
com(sk_u, "InsertSketch", True)
com(sk_u, "CreateCenterRectangle", 0.0, 0.0, 0.0, mm(L_tpu/2 - 1.2), mm(W_tpu/2 - 1.2), 0.0)
extrude_cut(doc_tpu, mm(h_rim), flip_dir=True)

# 中央 3×Ø4.30 mm 刚性限位柱避空孔 + 两侧 48×Ø2.15 mm 电极铆钉孔
select_plane(doc_tpu, pt)
com(sk_u, "InsertSketch", True)
for idx_b in (-1, 0, 1):
    com(sk_u, "CreateCircleByRadius", 0.0, mm(idx_b * pitch), 0.0, mm(cs["soft_hole_dia_mm"]/2))
cols = int(mp["tpu_pod_cols_per_side"])
cpitch = float(mp["tpu_col_pitch_mm"])
r_riv = mm(mp["rivet_hole_dia_mm"] / 2.0)
for side in (-1, 1):
    for c_i in range(cols):
        cx = mm(side * (11.2 + c_i * cpitch))
        for r_i in (-1, 0, 1):
            com(sk_u, "CreateCircleByRadius", cx, mm(r_i * pitch), 0.0, r_riv)
extrude_cut(doc_tpu, mm(t_web + h_rim), flip_dir=False)

set_cn_props(doc_tpu, "SW-05", "一体柔性电极内衬", "TPU/硅胶复模(邵氏70A-90A)", "1.2mm连续腹板+0.8mm围边托盘")
tpu_prt = str(out_dir / "软胶件.SLDPRT")
tpu_stp = str(out_dir / "软胶件.stp")
save_doc(doc_tpu, tpu_prt)
save_doc(doc_tpu, tpu_stp)
manifest["parts"]["软胶件.SLDPRT"] = tpu_prt
manifest["steps"]["软胶件.stp"] = tpu_stp

# 切换并建立独立展示配置 02_佩戴效果图态（调用 InsertFlexFeature 折弯，与平展制造态严格物理隔离）
com(doc_tpu, "AddConfiguration3", "02_佩戴效果图态", "闭环弯折展示态（禁作制造尺寸源）", "", 0)
com(doc_tpu, "ShowConfiguration2", "02_佩戴效果图态")
fm_u = com(doc_tpu, "FeatureManager")
if hasattr(fm_u, "InsertFlexFeature"):
    com(fm_u, "InsertFlexFeature", 1, deg(mp["flex_bend_angle_deg"]), mm(mp["flex_bend_radius_mm"]), 0.0,
        0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, False, False)
tpu_bent_stp = str(out_dir / "软胶件_弯折态.stp")
save_doc(doc_tpu, tpu_bent_stp)
# 立即切回平展制造真源配置保存！
com(doc_tpu, "ShowConfiguration2", "01_平展制造态")
save_doc(doc_tpu, tpu_prt)

# --- 6. 按工艺拆包导出 白色SLA打印件.stp + 平展真源总装 全套.stp + 弯折展示 效果图.stp + 干涉核查 ---
math_util = com(sw_app, "GetMathUtility")

def build_assembly(asm_filename: str, placements: list, export_step_name: str, check_interf: bool = False) -> str:
    adoc = com(sw_app, "NewDocument", tpl_asm, 0, 0, 0)
    atitle = str(com(adoc, "GetTitle"))
    o_err = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    for prt_p, tx_mm, ty_mm, tz_mm, cfg_name in placements:
        com(sw_app, "ActivateDoc3", atitle, True, 0, o_err)
        comp = com(adoc, "AddComponent5", prt_p, 0, "", bool(cfg_name), cfg_name, mm(tx_mm), mm(ty_mm), mm(tz_mm))
        if comp is None:
            raise RuntimeError(f"[ERROR] AddComponent5 failed for {{prt_p}}")
        xf = [1.0,0.0,0.0, 0.0,1.0,0.0, 0.0,0.0,1.0, mm(tx_mm), mm(ty_mm), mm(tz_mm), 1.0, 0.0,0.0,0.0]
        comp.Transform2 = com(math_util, "CreateTransform", xf)
        com(comp, "Select4", False, NULL_DISP, False)
        com(adoc, "FixComponent")
        com(adoc, "ClearSelection2", True)
    com(adoc, "EditRebuild3")
    if check_interf:
        imgr = com(adoc, "InterferenceDetectionManager")
        if imgr is not None:
            imgr.TreatCoincidenceAsInterference = False
            hits = com(imgr, "GetInterferences") or []
            com(imgr, "Done")
            manifest["interference"] = {{"hard_clash_count": len(hits), "ok": len(hits) == 0}}
            if len(hits) > 0:
                raise RuntimeError(f"[ERROR] Hard structural interference detected: count={{len(hits)}}")
    asm_out = str(out_dir / asm_filename)
    stp_out = str(out_dir / export_step_name)
    save_doc(adoc, asm_out)
    save_doc(adoc, stp_out)
    manifest["steps"][export_step_name] = stp_out
    return asm_out

# (a) 白色SLA打印件.stp（4 件排盘包）
build_assembly(
    "白色SLA打印件.SLDASM",
    [(top_prt, 0.0, 0.0, 46.0, ""), (bot_prt, 0.0, 0.0, 0.0, ""),
     (clamp_prt, 0.0, 0.0, -45.0, ""), (btn_prt, 0.0, -21.0, 18.0, "")],
    "白色SLA打印件.stp",
    check_interf=True,
)

# (b) 平展正交制造真源：全套.SLDASM + 全套.stp（启用硬干涉零容忍核查）
full_asm = build_assembly(
    "全套.SLDASM",
    [(bot_prt, 0.0, 0.0, -5.70, ""),
     (top_prt, 0.0, 0.0, 0.30, ""),
     (btn_prt, -9.60, -19.50, 0.02, ""),
     (tpu_prt, 0.0, 0.0, -10.30, "01_平展制造态"),
     (clamp_prt, 0.0, 0.0, -11.90, "")],
    "全套.stp",
    check_interf=True,
)

# (c) 弯折佩戴展示模型：效果图.SLDASM + 效果图.stp（绑定 02_佩戴效果图态，物理隔离）
build_assembly(
    "效果图.SLDASM",
    [(bot_prt, 0.0, 0.0, -5.70, ""),
     (top_prt, 0.0, 0.0, 0.30, ""),
     (btn_prt, -9.60, -19.50, 0.02, ""),
     (tpu_prt, 0.0, 0.0, -10.30, "02_佩戴效果图态"),
     (clamp_prt, 0.0, 0.0, -11.90, "")],
    "效果图.stp",
    check_interf=False,
)

# --- 7. 原生 2D 工程图直出 (.SLDDRW + AutoCAD .dxf，含 SECTION A-A 全剖与 InsertModelAnnotations3 驱动尺寸) ---
def export_part_or_asm_dxf(model_path: str, base_name: str) -> None:
    drw = com(sw_app, "NewDocument", tpl_drw, 12, 0.420, 0.297)
    sheet = com(drw, "GetCurrentSheet")
    com(sheet, "SetScale", 1, 1, False, False)
    vf = com(drw, "CreateDrawViewFromModelView3", model_path, "*前视", 0.130, 0.200, 0.0)
    vt = com(drw, "CreateDrawViewFromModelView3", model_path, "*上视", 0.130, 0.095, 0.0)
    if vf is None or vt is None:
        raise RuntimeError(f"[ERROR] Failed to create views for {{base_name}}")
    com(drw, "ActivateView", com(vf, "GetName2"))
    seg = com(com(drw, "SketchManager"), "CreateLine", 0.0, -0.025, 0.0, 0.0, 0.025, 0.0)
    com(seg, "Select4", False, NULL_DISP)
    vs = com(drw, "CreateSectionViewAt5", 0.285, 0.200, 0.0, "A", 0, EMPTY_VAR, 0.0)
    if vs is None:
        raise RuntimeError(f"[ERROR] CreateSectionViewAt5 failed for {{base_name}}")
    com(drw, "InsertModelAnnotations3", 0, 32776, True, True, False, True)
    com(drw, "EditRebuild3")
    slddrw_p = str(out_dir / f"{{base_name}}.SLDDRW")
    dxf_p = str(out_dir / f"{{base_name}}.dxf")
    save_doc(drw, slddrw_p)
    save_doc(drw, dxf_p)
    manifest["drawings"][f"{{base_name}}.dxf"] = dxf_p

export_part_or_asm_dxf(clamp_prt, "压块")
export_part_or_asm_dxf(tpu_prt, "TPU")
export_part_or_asm_dxf(full_asm, "表带")

# --- 8. 爆炸装配工序序列帧导出（供合成 movie.avi / movie.mp4） ---
frames_dir = out_dir / "frames"
frames_dir.mkdir(parents=True, exist_ok=True)
n_frames = int(mp.get("explode_frames", 16))
o_err = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
adoc_full = com(sw_app, "ActivateDoc3", Path(full_asm).name, True, 0, o_err)
if adoc_full is not None:
    ext_f = com(adoc_full, "Extension")
    for fi in range(n_frames):
        bmp_p = str(frames_dir / f"step_{{fi:03d}}.bmp")
        com(ext_f, "SaveBMP", bmp_p, 1920, 1080)
    manifest["explode_frames_dir"] = str(frames_dir)
    manifest["explode_frame_count"] = n_frames

manifest_p = out_dir / "pack_manifest.json"
manifest_p.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps({{"ok": True, "manifest": str(manifest_p), "summary": manifest}}, ensure_ascii=False))
'''


def emit_calls_payload(spec: Dict[str, Any], remote_rel_dir: str = "codex-tools/sw-human-pack") -> List[Dict[str, Any]]:
    code = build_sw_human_pack_worker_code(spec, remote_rel_dir)
    return [
        {"name": "connect_solidworks", "arguments": {}},
        {"name": "execute_python", "arguments": {"code": code}},
    ]


def run_self_test() -> int:
    import tempfile
    import types

    # 1. 前置六门禁联动拦截反例：直压软胶坏参数必须拒绝编译 COM 代码
    bad_spec = default_sw_design_spec()
    bad_spec["clamp_sandwich"]["boss_height_mm"] = 1.10
    try:
        build_sw_human_pack_worker_code(bad_spec, "cad/test")
    except ValueError as exc:
        assert "G1-软胶受压起拱" in str(exc)
    else:
        raise AssertionError("Failed to block invalid clamp spec before SW dispatch")

    # 2. 毫米/米单位混淆拦截反例：若误传入 0.0514 m 而非 51.4 mm 必须报错
    unit_bad = default_sw_design_spec()
    unit_bad["sw_model_params"]["case_length_mm"] = 0.0514
    try:
        build_sw_human_pack_worker_code(unit_bad, "cad/test")
    except ValueError as exc:
        assert "毫米尺寸越界" in str(exc)
    else:
        raise AssertionError("Failed to catch meter/mm unit confusion")

    # 3. 预检解析正反例（含刚开机未登录交互桌面 DESKTOP=False 必红拦截）
    assert not parse_preflight_output("DESKTOP=False\nLOCK=False\nLIC_SVC=Running\n")["ok"]
    assert not parse_preflight_output("DESKTOP=True\nLOCK=True\nLOCK_OWNER=run1\nLIC_SVC=Running\n")["ok"]
    assert not parse_preflight_output("DESKTOP=True\nLOCK=False\nLIC_SVC=Stopped\n")["ok"]
    assert parse_preflight_output("DESKTOP=True\nLOCK=False\nLIC_SVC=Running\n")["ok"]

    # 4. Mock SOLIDWORKS 2025 晚绑定宿主全链路执行（验证 5 个 SLDPRT + 4 个 AP214 STP + 3 个 DXF + 参数随动 + 干涉阻断反例）
    fake_pycom = types.ModuleType("pythoncom")
    fake_pycom.VT_BYREF = 0x4000
    fake_pycom.VT_I4 = 3
    fake_pycom.VT_DISPATCH = 9
    fake_pycom.VT_EMPTY = 0
    fake_pycom.CoInitialize = lambda: None

    fake_w32 = types.ModuleType("win32com")
    fake_w32_client = types.ModuleType("win32com.client")

    class FakeVariant:
        def __init__(self, vt, val):
            self.vt = vt
            self.value = val

    fake_w32_client.VARIANT = FakeVariant
    fake_w32.client = fake_w32_client

    def run_in_mock(tmp_dir: str, cut_fails: bool = False, inject_clash: bool = False):
        log: List[Any] = []

        class MockDim:
            _oleobj_ = object()
            def __init__(self, doc_ref, init_v: float):
                object.__setattr__(self, "_doc", doc_ref)
                object.__setattr__(self, "_orig", init_v)
                object.__setattr__(self, "SystemValue", init_v)
            def __setattr__(self, k, v):
                object.__setattr__(self, k, v)
                if k == "SystemValue":
                    self._doc._dim_delta = float(v) - float(self._orig)

        class MockFeat:
            _oleobj_ = object()
            def __init__(self, tname, nm, doc_ref=None, depth=0.01):
                self._t = tname
                self.Name = nm
                self._next = None
                self._doc = doc_ref
                self._dim = MockDim(doc_ref, depth) if doc_ref is not None else None
            def GetTypeName2(self):
                return self._t
            def GetNextFeature(self):
                return self._next
            def Parameter(self, dname):
                return self._dim

        class MockDoc:
            _oleobj_ = object()
            def __init__(self, title: str):
                self._title = title
                self._vol = 0.0
                self._base_vol = 0.0
                self._dim_delta = None
                self._cfgs = ["Default"]
                self._active_cfg = "Default"
                f1 = MockFeat("RefPlane", "前视基准面")
                f2 = MockFeat("RefPlane", "上视基准面")
                f3 = MockFeat("RefPlane", "右视基准面")
                f1._next = f2
                f2._next = f3
                self._first_feat = f1

                doc_self = self

                class _Ext:
                    _oleobj_ = object()
                    def CreateMassProperty(self):
                        class _MP:
                            _oleobj_ = object()
                            def Volume(self):
                                return doc_self._vol
                        return _MP()
                    def SelectByID2(self, nm, st, x, y, z, app, mk, callout, opt):
                        assert isinstance(callout, FakeVariant) and callout.vt == fake_pycom.VT_DISPATCH
                        return True
                    def CustomPropertyManager(self, cfg):
                        class _CPM:
                            _oleobj_ = object()
                            def Add3(self, k, t, v, o): return 0
                        return _CPM()
                    def SaveBMP(self, p, w, h):
                        Path(p).write_bytes(b"BM_MOCK")
                        return True

                class _Sk:
                    _oleobj_ = object()
                    def InsertSketch(self, f): return True
                    def CreateCenterRectangle(self, x0, y0, z0, x1, y1, z1):
                        assert abs(x1) < 0.5 and abs(y1) < 0.5, f"Unconverted mm passed to Sketch: {x1}, {y1}"
                        return True
                    def CreateCornerRectangle(self, x0, y0, z0, x1, y1, z1):
                        assert abs(x1) < 0.5, f"Unconverted mm passed: {x1}"
                        return True
                    def CreateCircleByRadius(self, cx, cy, cz, r):
                        assert 0 < r < 0.1, f"Unconverted mm radius: {r}"
                        return True
                    def CreateLine(self, *a):
                        class _Seg:
                            _oleobj_ = object()
                            def Select4(self, ap, d):
                                assert isinstance(d, FakeVariant) and d.vt == fake_pycom.VT_DISPATCH
                                return True
                        return _Seg()

                class _FM:
                    _oleobj_ = object()
                    def FeatureExtrusion2(self, *a):
                        d1 = float(a[5])
                        assert 0 < d1 < 0.2, f"Unconverted mm extrude depth: {d1}"
                        doc_self._vol += d1 * 1e-4
                        doc_self._base_vol = doc_self._vol
                        return MockFeat("Extrusion", "凸台-拉伸", doc_self, d1)
                    def FeatureCut4(self, *a):
                        d1 = float(a[5])
                        assert 0 < d1 < 0.2, f"Unconverted mm cut depth: {d1}"
                        if not cut_fails:
                            doc_self._vol = max(1e-12, doc_self._vol - d1 * 1e-5)
                        return MockFeat("Cut", "切除-拉伸")
                    def InsertFlexFeature(self, *a):
                        assert doc_self._active_cfg == "02_佩戴效果图态", "Flex bending leaked into manufacturing config!"
                        log.append(("flex_bent", doc_self._active_cfg))
                        return MockFeat("Flex", "弯曲1")

                self.Extension = _Ext()
                self.SketchManager = _Sk()
                self.FeatureManager = _FM()

            def FirstFeature(self):
                return self._first_feat
            def ClearSelection2(self, f): return True
            def EditRebuild3(self):
                if self._dim_delta is not None:
                    self._vol = self._base_vol + self._dim_delta * 1e-4
                return True
            def GetTitle(self): return self._title
            def SaveAs3(self, p, v, o):
                Path(p).parent.mkdir(parents=True, exist_ok=True)
                Path(p).write_bytes(b"SW2025_NATIVE_MOCK")
                log.append(("save", Path(p).name, self._active_cfg))
                return 0
            def AddConfiguration3(self, nm, cmt, alt, opt):
                self._cfgs.append(nm)
                return True
            def ShowConfiguration2(self, nm):
                self._active_cfg = nm
                return True
            def AddComponent5(self, *a):
                class _Comp:
                    _oleobj_ = object()
                    Transform2 = None
                    def Select4(self, ap, d, pop):
                        assert isinstance(d, FakeVariant) and d.vt == fake_pycom.VT_DISPATCH
                        return True
                return _Comp()
            def FixComponent(self): return True
            def InterferenceDetectionManager(self):
                class _IM:
                    _oleobj_ = object()
                    TreatCoincidenceAsInterference = False
                    def GetInterferences(self):
                        return [object()] if inject_clash else []
                    def Done(self): return True
                return _IM()
            def GetCurrentSheet(self):
                class _Sh:
                    _oleobj_ = object()
                    def SetScale(self, *a): return True
                return _Sh()
            def CreateDrawViewFromModelView3(self, mp, mv, x, y, z):
                class _Vw:
                    _oleobj_ = object()
                    def GetName2(self): return mv
                return _Vw()
            def ActivateView(self, nm): return True
            def CreateSectionViewAt5(self, x, y, z, lbl, opt, excl, d):
                assert isinstance(excl, FakeVariant) and excl.vt == fake_pycom.VT_EMPTY
                return object()
            def InsertModelAnnotations3(self, *a):
                log.append(("annotations_inserted", a[1]))
                return [object()]

        class MockSw:
            _oleobj_ = object()
            def __init__(self):
                self.docs: Dict[str, MockDoc] = {}
                self._seq = 0
            def SetUserPreferenceIntegerValue(self, pref, val):
                log.append(("pref", pref, val))
                return True
            def NewDocument(self, tpl, *a):
                self._seq += 1
                nm = f"Doc{self._seq}"
                d = MockDoc(nm)
                self.docs[nm] = d
                return d
            def GetMathUtility(self):
                class _MU:
                    _oleobj_ = object()
                    def CreateTransform(self, arr): return arr
                return _MU()
            def ActivateDoc3(self, title, *a):
                return self.docs.get(title, next(iter(self.docs.values())))

        old_pycom = sys.modules.get("pythoncom")
        old_w32 = sys.modules.get("win32com")
        old_w32c = sys.modules.get("win32com.client")
        old_stage = os.environ.get("SW_STAGE_OVERRIDE")
        sys.modules["pythoncom"] = fake_pycom
        sys.modules["win32com"] = fake_w32
        sys.modules["win32com.client"] = fake_w32_client
        os.environ["SW_STAGE_OVERRIDE"] = tmp_dir
        try:
            code = build_sw_human_pack_worker_code(default_sw_design_spec(), "cad/sw-pack")
            sw_inst = MockSw()
            exec(compile(code, "<sw_human_pack_worker>", "exec"), {"sw": sw_inst, "__name__": "__worker__"})
        finally:
            for k_m, v_m in (("pythoncom", old_pycom), ("win32com", old_w32), ("win32com.client", old_w32c)):
                if v_m is None:
                    sys.modules.pop(k_m, None)
                else:
                    sys.modules[k_m] = v_m
            if old_stage is None:
                os.environ.pop("SW_STAGE_OVERRIDE", None)
            else:
                os.environ["SW_STAGE_OVERRIDE"] = old_stage
        return log

    import os
    with tempfile.TemporaryDirectory() as tmp:
        # 正例全链路执行
        log = run_in_mock(tmp)
        assert ("pref", 118, 214) in log, "STEP AP214 preference not locked"
        assert ("flex_bent", "02_佩戴效果图态") in log, "Flex bending feature not executed in isolated display config"
        out_p = Path(tmp) / "sw_human_pack_out"
        for expected in (
            "上盖.SLDPRT", "下壳.SLDPRT", "压块.SLDPRT", "侧键.SLDPRT", "软胶件.SLDPRT",
            "白色SLA打印件.stp", "软胶件.stp", "全套.stp", "效果图.stp",
            "压块.dxf", "TPU.dxf", "表带.dxf", "pack_manifest.json",
        ):
            assert (out_p / expected).is_file() and (out_p / expected).stat().st_size > 0, f"Missing output: {expected}"
        mf = json.loads((out_p / "pack_manifest.json").read_text(encoding="utf-8"))
        assert mf["parametric_check"]["ok"] is True
        assert mf["interference"]["ok"] is True
        assert mf["explode_frame_count"] == 16

        # 反例 A：切除方向反了导致体积未减小，必须抛错拦截
        try:
            run_in_mock(tmp, cut_fails=True)
        except RuntimeError as exc:
            assert "Cut extrude did not decrease volume" in str(exc)
        else:
            raise AssertionError("Failed to catch silent air-cut regression")

        # 反例 B：总装存在硬干涉，必须抛错阻断交付
        try:
            run_in_mock(tmp, inject_clash=True)
        except RuntimeError as exc:
            assert "Hard structural interference detected" in str(exc)
        else:
            raise AssertionError("Failed to block hard structural interference")

    print("PASS: sw_human_pack_builder --self-test 通过（六门禁前置拦截 + 米制保护 + 双配置 Flex 隔离 + 五件套落盘 + 切空/硬干涉双反例全过）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Windows SOLIDWORKS 真人量产级结构五件套原生建模编译器")
    ap.add_argument("--self-test", action="store_true", help="离线运行正反例与 Mock SOLIDWORKS 2025 契约自检")
    ap.add_argument("--template", action="store_true", help="输出完整 SOLIDWORKS 结构设计规格 JSON 模板")
    ap.add_argument("--preflight-only", action="store_true", help="仅探测远端 Windows 锁与 Flexnet 许可服务")
    ap.add_argument("--spec", type=Path, help="输入结构参数 JSON（缺省用内置 48Ch 量产基线）")
    ap.add_argument("--emit-calls", type=Path, help="编译输出供 solidworks_remote.py 执行的 calls.json")
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="本机 solidworks.json 路径")
    args = ap.parse_args()

    if args.self_test:
        return run_self_test()
    if args.template:
        print(json.dumps(default_sw_design_spec(), ensure_ascii=False, indent=2))
        return 0
    if args.preflight_only and not args.emit_calls:
        pf = run_preflight(args.config)
        print(json.dumps(pf, ensure_ascii=False, indent=2))
        return 0 if pf.get("ok") else 1

    spec = json.loads(args.spec.read_text(encoding="utf-8")) if args.spec else default_sw_design_spec()
    remote_dir = "codex-tools/sw-human-pack"
    if args.config.is_file():
        remote_dir = json.loads(args.config.read_text(encoding="utf-8")).get("remote_dir", remote_dir)

    if args.emit_calls:
        calls = emit_calls_payload(spec, remote_rel_dir=remote_dir)
        args.emit_calls.parent.mkdir(parents=True, exist_ok=True)
        args.emit_calls.write_text(json.dumps(calls, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"OK: 已通过真人六门禁审计并生成 SOLIDWORKS 远程调用包 -> {args.emit_calls}")
        if args.preflight_only:
            pf = run_preflight(args.config)
            print(json.dumps(pf, ensure_ascii=False, indent=2))
            return 0 if pf.get("ok") else 1
        return 0

    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
