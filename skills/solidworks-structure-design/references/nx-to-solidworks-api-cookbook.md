# UG NX 真人结构手法 → SOLIDWORKS 2025 原生 COM API 代码手册

本手册记录在 Windows `SOLIDWORKS 2024/2025`（`pywin32` 晚绑定 `SldWorks.Application`）中，用原生参数化特征树 1:1 复现资深结构工程师全套交付包（外壳多厚度抽壳、公母止口 Z 避空、刚性限位柱压块、主从阶梯自攻盲孔、L 形一体悬臂侧键、浅托盘岛台 TPU、`InsertFlexFeature` 佩戴环折弯、2D 剖视工程图 `.dxf` 与爆炸装配工序帧）的标准代码范式。

---

## 1. 基础底座：米制封装、晚绑定 `com()` 与基准面语言无关获取

```python
import math, pythoncom, win32com.client
from pathlib import Path

def mm(val: float) -> float:
    return float(val) * 1e-3

def deg(val: float) -> float:
    return math.radians(float(val))

def com(obj, name: str, *args):
    val = getattr(obj, name)
    if callable(val) and not hasattr(val, "_oleobj_"):
        return val(*args)
    return val

NULL_DISP = win32com.client.VARIANT(pythoncom.VT_DISPATCH, None)
EMPTY_VAR = win32com.client.VARIANT(pythoncom.VT_EMPTY, None)

def get_std_planes(part_doc) -> list[str]:
    """按 RefPlane 类型提取前三个标准基准面名称（兼容中文 '前视/上视/右视基准面' 与英文 'Front/Top/Right Plane'）。"""
    planes = []
    feat = com(part_doc, "FirstFeature")
    while feat is not None and len(planes) < 3:
        if str(com(feat, "GetTypeName2")) == "RefPlane":
            planes.append(str(com(feat, "Name")))
        feat = com(feat, "GetNextFeature")
    if len(planes) < 3:
        raise RuntimeError(f"[ERROR] Expected 3 standard RefPlanes, got {planes}")
    return planes  # [Front(XY), Top(XZ), Right(YZ)]

def get_volume_m3(doc) -> float:
    ext = com(doc, "Extension")
    mp = com(ext, "CreateMassProperty")
    return float(com(mp, "Volume")) if mp is not None else 0.0
```

---

## 2. 壳体原生五步法：同心圆角基体 → 顶大 C 角 → 多厚度抽壳 → 公母止口（Z 避空）→ 跨层开口

1. **基体与四角外圆角 `R_out`**：
   - 在基准面画中心矩形 `CreateCenterRectangle(0, 0, 0, mm(L/2), mm(W/2), 0)`，拉伸总高 `FeatureExtrusion2(..., mm(H), ...)`；
   - 按边中点 `(|x| ≈ L/2, |y| ≈ W/2)` 且方向平行于 `Z` 精确选中 4 条竖直外棱，做 `R_out = 4.0 mm` 圆角。
2. **顶盖视觉减薄大 C 角**：
   - 选中顶面外环边线，调 `FeatureManager.InsertFeatureChamfer(4, 1, mm(1.8), deg(45), 0, 0, 0, 0)`。
3. **多厚度一次抽壳（侧壁 `1.20 mm` + 沉头底板 `1.40 mm`）**：
   - 以 `Mark=1` 选中分型开口面，以 `Mark=2` 选中需容纳沉头锥窝的底板外表面调 `doc.InsertFeatureShellAddThickness(mm(1.40))`，再调 `doc.InsertFeatureShell(mm(1.20), False)`：SOLIDWORKS 自动生成内圆角 `R_in = 4.0 - 1.2 = 2.8 mm` 与等壁厚斜顶内腔！
4. **公母止口双维公差（`XY = 0.10 mm` 横向定位 + `Z = 0.10 mm` 纵向避空）**：
   - **下壳内公止口**：从分型面向上拉伸内环薄壁高 `3.00 mm`（外壁较主外壁内缩 `1.20 + 0.10 = 1.30 mm`），并在内公止口四壁切出 4 个矩形母扣窗；
   - **上盖外母止口**：从上盖下沿向上切除深 **`3.10 mm`**（`= 公止口高 3.00 + Z 向避空 0.10 mm`）、内壁内缩 `1.20 mm` 的台阶腔 —— 从而用纯参数公式锁死 `XY 单边 0.10 mm` 与 `Z 顶面 0.10 mm 避空`！
5. **高低分流开口（全 `-Z` 垂直装入）**：
   - 下壳两侧下半部切 `1.00 mm` 高水平 FPC 穿墙扁槽；
   - 下壳前壁上沿切敞口 U 型 Type-C 槽与内壁立式 T 形滑槽，上盖前壁下沿保留双拱门压舌。

---

## 3. 中央硬质压块：刚性限位柱旁路 + 主从阶梯自攻盲孔 + 遮丑贴片槽

```python
# 1) 压块基座：32.0 × 9.0 × 1.50 mm，四角 R2.0
# 2) 顶面拉伸 3 根 Ø4.00 mm × 高 1.80 mm 刚性限位柱（间距 -10.0, 0.0, +10.0 mm）
#    柱高公式：h_boss = t_soft(1.20) + c_axial(0.20) + delta_strap(0.30~0.40) = 1.80 mm
# 3) 从刚性柱顶面向下切主从阶梯自攻盲孔（深度 2.55 mm，留盲底 3.30 - 2.55 = 0.75 mm ≥ 0.60 mm）：
#    - 中心孔 (0, 0)：Ø1.60 mm（导向对中防偏）
#    - 两侧孔 (0, ±10.0)：Ø1.50 mm（重咬合抗拔防转）
# 4) 压块贴肤底面向上切 30.0 × 7.0 × 深 0.30 mm 跑道圆沉槽（容纳 29.7 × 6.7 × 0.20 mm 遮丑贴片，单边 0.15 mm 余隙）
```

---

## 4. TPU 软胶件与 `InsertFlexFeature` 双配置隔离（平展真源 vs 弯折效果图）

1. **默认配置 `"01_平展制造态"`**：
   - `174.0 × 33.0 × 1.20 mm` 连续薄腹板（四角 `R4.0`）；
   - 背面外周向上拉伸 `0.80 mm` 高围边浅托盘 + `21` 颗 `Ø1.7/Ø1.1 × 0.60 mm` FPC 定位凸点；
   - 贴肤面向下拉伸 `0.50 mm` 高圆角矩形浅岛台，调 `FeatureLinearPattern4` 生成左右各 8 列（列距 `10.0 mm`，中央留 `20.0 mm` 压块区，根部 `R0.5` / 台缘 `R0.3`）；
   - 切穿 `48 × Ø2.15 mm` 铆钉孔与中央 `3 × Ø4.30 mm` 刚性限位柱避空过孔（单边径向余隙 `0.15 mm`）。
2. **展示配置 `"02_佩戴效果图态"`（物理隔离折弯）**：
   - 调 `doc.AddConfiguration3("02_佩戴效果图态", "佩戴环弯折展示态（禁作制造尺寸源）", "", 0)`；
   - 仅在该配置激活时选中实体（`Mark=1`）调 `FeatureManager.InsertFlexFeature(1, ...)`（`swFlexBending = 1`）将平直带弯成椭圆腕环；
   - 切回 `"01_平展制造态"` 时自动压缩（Suppress）该 Flex 特征，确保导出 `软胶件.stp`、`全套.stp` 与 `TPU.dxf` 永远是 100% 平展正交真源！

---

## 5. 五件套自动导出（AP214 分包 STEP + 带剖视标注 DXF + 爆炸帧序列）

1. **AP214 带色 STEP 分包**：
   - `com(sw_app, "SetUserPreferenceIntegerValue", 118, 214)`（`swStepAP = 118` 设为 `214`）；
   - 分别输出：`白色SLA打印件.stp`（含上盖、下壳、压块、悬臂侧键）、`软胶件.stp`、`全套.stp`（平展配置总装）、`效果图.stp`（折弯配置总装）。
2. **原生干涉核查（`IInterferenceDetectionMgr`）**：
   ```python
   imgr = com(asm_doc, "InterferenceDetectionManager")
   imgr.TreatCoincidenceAsInterference = False
   imgr.TreatSubAssembliesAsComponents = True
   interferences = com(imgr, "GetInterferences") or []
   com(imgr, "Done")
   ```
   过滤掉白名单内的「自攻螺丝↔压块底孔名义咬胶」与「压块刚性柱↔织带受控预压」后，其余刚性配合硬干涉体积必须为 `0.0`。
3. **带 `SECTION A-A` 与 3D 驱动尺寸的 2D 工程图直出 `.dxf`**：
   - 基于 `gb_a3.drwdot` 建图，生成主视图、俯视图及 `CreateSectionViewAt5` 全剖视图；
   - 调 `com(drw, "InsertModelAnnotations3", 0, 32776, True, True, False, True)`（`swImportModelItemsFromEntireModel = 0`, `swInsertDimensionsMarkedForDrawing = 32776`）自动引出三维草图/拉伸特征真实尺寸；
   - 同时 `SaveAs3` 为 `.SLDDRW`、`.pdf` 与 AutoCAD `.dxf`（`压块.dxf`、`TPU.dxf`、`表带.dxf`）。
4. **爆炸装配工序动画抽帧**：
   - 按真实装配逆序建立 6 个轴向爆炸位移步，从爆炸态 `t=0.0` 到合拢态 `t=1.0` 逐帧更新组件 `Transform2`、调 `GraphicsRedraw2` 与 `Extension.SaveBMP(frame_path, 1920, 1080)`，再由 `ffmpeg` 合成为演示动画 `movie.avi` / `movie.mp4`。
