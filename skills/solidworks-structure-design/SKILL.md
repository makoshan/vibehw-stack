---
name: solidworks-structure-design
version: 0.1.0
description: >-
  通过 SSH + Interactive 任务远程驱动 Windows 桌面 SOLIDWORKS（2024/2025），按真人资深结构工程师的工业级参数化方法
  原生构建完整消费电子/穿戴结构并一键产出五件套工厂交付包：原生特征树零件（.SLDPRT 多厚度抽壳、顶盖大 C 角、公母止口 Z 避空、
  刚性限位柱压块、主从阶梯自攻盲孔、T 槽一体悬臂侧键、浅托盘岛台 TPU）、双配置隔离（平展制造真源 全套.stp vs InsertFlexFeature
  折弯佩戴 效果图.stp）、按工艺拆包（白色SLA打印件.stp / 软胶件.stp）、带 SECTION A-A 与 3D 驱动尺寸的 2D 工程图（.dxf/.SLDDRW）、
  原生干涉核查与爆炸装配动画帧。当用户说「用我的 Windows SolidWorks 做结构」「SolidWorks 原生建模出全套包」「把 NX/真人结构搬到 SolidWorks」时使用。
---

# Windows SOLIDWORKS 真人量产级结构建模与五件套出包

把 `human-structure-design` 的真人结构法则与 `hardware-structure-design` 的远程 COM 执行桥合二为一：不再只是把外部静态 STEP 导进 SOLIDWORKS 转格式，而是直接驱动远端 Windows `SOLIDWORKS` 用**原生参数化草图与特征树**建出可随动修改的 `.SLDPRT / .SLDASM / .SLDDRW`，并一键吐出与资深 UG NX / SW 结构工程师完全同构的**五件套工厂包**。完整 API 代码模板见 [NX 到 SOLIDWORKS 原生特征 API 手册](references/nx-to-solidworks-api-cookbook.md)。

## 0. 真人 UG NX 手法 → SOLIDWORKS 原生特征 1:1 映射

| 真人工程师手法（如 UG NX 12.0） | SOLIDWORKS 原生特征与 COM 接口 | 关键工程收益 |
|---|---|---|
| **等壁厚壳 + 沉头底板局部加厚** | `InsertFeatureShell(t)` + `InsertFeatureShellAddThickness(t_bot)` | 一次抽壳同时做出 `1.20 mm` 侧壁与 `1.40 mm` 沉头底板，拐角 `R4.0/R2.8` 天然同心等厚 |
| **顶盖视觉减薄大 C 角** | `InsertFeatureChamfer`（外大斜角 + 抽壳自动内随动） | 双板 `14.5 mm` 盒侧面直壁视觉高度压至 `< 9 mm`，抗摔且零壁厚突变 |
| **公母止口（`XY 0.10` / `Z 0.10` 避空）** | 分型面偏移草图 + `FeatureExtrusion2` / `FeatureCut4`（或 `Lip/Groove`） | 外分模线必先贴死零外缝，内止口立壁直接切 4 处内藏盲扣窗（外表面零螺丝） |
| **刚性限位柱压块 + 阶梯自攻盲孔** | 基座凸台 + `3×Ø4.0×1.8` 限位柱拉伸 + 中 `Ø1.60`/侧 `Ø1.50` 盲孔 + 底 `0.30` 贴片槽 | 压块刚性柱穿 TPU `Ø4.3` 孔直顶织带，**TPU 零挤压不起拱**，底贴 `0.20` 片光滑封底 |
| **T 槽 L 形一体弹性悬臂侧键** | 单草图轮廓（键帽 + `0.70 mm` 梁 + 水滴涨头）一次 `FeatureExtrusion2` | 免螺丝免胶水，沿 `-Z` 垂直滑入下壳内壁 T 槽，上盖双拱门压舌扣合锁死 |
| **TPU 围边浅托盘 + 圆角浅岛台** | `1.2` 腹板 + `0.8` 背面围墙 + `21` 定位凸点 + 贴肤 `0.5` 岛台 `FeatureLinearPattern4` | 兜死双翼 FPC 不露边，连续薄腹板柔顺弯曲，彻底告别易撕裂藏汗的深窄横槽 |
| **平展 `全套.stp` vs 弯折 `效果图.stp`** | 多配置隔离：`01_平展制造态` vs `02_佩戴效果图态`（`InsertFlexFeature` 折弯） | 同一真源派生闭环佩戴效果图，**绝不污染平展正交制造坐标与孔距** |
| **工艺分包 `.stp` + 2D `.dxf` + `movie.avi`** | `swStepAP=214` 分组合包 + `CreateSectionViewAt5`/`InsertModelAnnotations3` 导 `.dxf` + 爆炸步抽帧 | 直接对接 SLA 打印厂、硅胶复模厂、成品表带激光打孔厂与装配防呆演示 |

## 1. 标准六步远程执行流水线

复用本机 `~/.config/mako-cad/solidworks.json`（键名：`ssh_host`、`remote_dir`、`python`、`server`、`timeout_seconds`，绝不把机器隐私写进仓库）与 `hardware-structure-design/scripts/solidworks_remote.py`：

1. **前置力学与公差六门禁审计（本地必过）**：
   先对结构参数 JSON 跑 `human-structure-design/scripts/audit_human_structure.py`，拦截无刚性限位柱直压软胶、盲孔穿底、止口 Z 顶死、拐角不等厚等设计缺陷；未过门禁严禁派发远端建模。
2. **远端桌面会话、排他锁与 Flexnet 许可三联预检（在线必跑）**：
   运行 `python3 scripts/sw_human_pack_builder.py --preflight-only`。同时确认：① 远端 Windows 已登录交互桌面（存在 `explorer.exe` 会话；若刚开机停在锁屏登录页，`Interactive` 计划任务会停在 `Ready` 静默不跑）；② `.solidworks-cad-writer.lock` 空闲；③ `SolidWorks Flexnet Server` 为 `Running`。任一未满足立即报阻塞原因，不盲发任务干等超时。
3. **编译原生 SOLIDWORKS 建模与五件套出包任务**：
   ```bash
   python3 scripts/sw_human_pack_builder.py --self-test
   python3 scripts/sw_human_pack_builder.py --spec design_spec.json --emit-calls calls.json
   ```
4. **派发至 Windows 桌面 SOLIDWORKS 执行（Interactive 任务）**：
   ```bash
   python3 ../hardware-structure-design/scripts/solidworks_remote.py calls.json
   ```
5. **原生可编辑随动验真 + 干涉分流审计**：
   远端脚本自动对关键命名尺寸（如压块限位柱高或壳壁厚）做 `+0.20 mm → EditRebuild3 → 断言体积单调变化 → 恢复原值保存`，并调 `IInterferenceDetectionMgr` 核验（除登记在册的自攻螺纹咬胶与织带受控预压外，刚性结构件硬干涉必须为 `0.000 mm³`）。
6. **回传五件套与本机 3D 预览交付**：
   将远端产出的 `.SLDPRT/.SLDASM/.SLDDRW`、`白色SLA打印件.stp`、`软胶件.stp`、`全套.stp`、`效果图.stp`、`压块.dxf`/`TPU.dxf`/`表带.dxf` 与爆炸序列帧拉回本机；用 `ffmpeg` 合成装配视频，并对 `.stp` 跑 `cad viewer --json` 附上可点击 3D 交互预览表。

## 2. SOLIDWORKS COM 自动化八条硬护栏

1. **强制米制与弧度封装**：所有尺寸必须经 `mm(v) = v * 1e-3`、`deg(a) = math.radians(a)` 转换后入参，严禁裸传毫米字面量。
2. **基准面按类型枚举**：遍历 `Feature.GetTypeName2() == "RefPlane"` 取前三个默认基准面，严禁写死英文 `"Front Plane"` 或中文 `"前视基准面"`。
3. **拉伸与切除必验体积单调性**：每次 `FeatureExtrusion2` 后断言 `Volume > prev_vol`，每次 `FeatureCut4` 后断言 `Volume < prev_vol`（拦截 `Dir/Flip` 反向切空静默成功）。
4. **`pywin32` 晚绑定安全调用**：统一用 `callable(v) and not hasattr(v, "_oleobj_")` 区分方法与 `CDispatch` 子对象；空对象指针传 `VARIANT(VT_DISPATCH, None)`，保存一律调 `SaveAs3` 并断言文件字节数 `> 0`。
5. **AP214 带色导出**：导 `.stp` 前显式设 `SetUserPreferenceIntegerValue(swStepAP, 214)`，确保 SLA 厂与复模厂拿到的多实体分包保留颜色与零件树。
6. **折弯效果配置隔离**：`InsertFlexFeature`（`swFlexBending = 1`）只允许在独立的 `"02_佩戴效果图态"` 配置或派生展示副本上启用，严禁在默认制造配置上直接扭曲基准几何。
7. **2D `.dxf` 尺寸源自 3D 特征**：工程图 `.dxf` 通过 `CreateSectionViewAt5` 出 `SECTION A-A` 全剖，并用 `InsertModelAnnotations3` 引出真实模型尺寸，禁止手写假尺寸覆盖文本。
8. **状态诚实报告**：区分「本地编译与 Mock 契约通过」「远端 SW 原生生成通过」「首样打印试装通过」，远端主机未开机或锁占用时立即报阻塞，绝不伪造远端执行结论。
