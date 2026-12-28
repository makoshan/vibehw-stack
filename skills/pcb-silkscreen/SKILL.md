---
name: pcb-silkscreen
metadata:
  version: "0.2.0"
description: 设计、精简或审查 KiCad PCB 丝印、位号、接口方向和字体，核对装配后可读性、正反面 Gerber 与铜层。
---

# PCB 丝印

**如无必要，勿增丝印。** 每加一处，先说清装配、接线、探测或安全检查时谁会用到它。用户要求补标签时，先查实装后看不见的标记，优先移位和消除歧义。标签数量只用于对比。

## 按使用场景取舍

- 操作面优先保留接口、插入方向、极性、1 脚或 A1、探针落点和关键禁贴提示。用网表和配合件方向核对，箭头要能指清对应座子。功能标记尽量直接写在操作面。
- 板名版本放一次，保留必要的安全警告和默认锁状态。重复分区线、芯片全名、通道表和普通阻容位号可移至完整装配图或接线表。若装机后背面不可见，关键操作信息不能只放背面。
- 在器件外找空位，装配后仍须可见且归属唯一。普通位号放不下就转装配图。必要提示放不下时标为待解决，不能静默删除、印在器件下面或缩到工艺下限以下。
- 优先正显、留白和一致的阅读方向。仅在接口易混且四周留白足够时考虑反白。换字体先用真实字符串试排，沿用用户指定字体和字重。逐字检查最细笔画、字腔和间距，核对嵌入许可与实际字体文件。关闭临时字体路径后重开工程，确认没有字体替换。
- 阵列位号沿器件轴线对齐，优先水平或同一竖排方向；底面从底面阅读。每个标签须就近且归属明确。密板找位、逐字符笔画、字体授权、装配层和铜哈希的操作见[密板丝印](../pcb-design/references/silkscreen-dense-board.md)。

## KiCad 10 反白块

紧凑标签可用 `PCB_TEXT.SetIsKnockout(True)`。需要规定底块尺寸时，用 `PCB_TEXTBOX` 指定矩形，关闭边框，再打开反白。下例假设已有 `board`，坐标单位为 mm。

```python
import pcbnew as k

def xy(x, y):
    return k.VECTOR2I(k.FromMM(x), k.FromMM(y))

label = k.PCB_TEXTBOX(board)
label.SetLayer(k.F_SilkS)
label.SetText("PWR")
label.SetStart(xy(102, 102))
label.SetEnd(xy(115, 107))
label.SetTextSize(xy(1, 1))
label.SetTextThickness(k.FromMM(0.18))
label.SetHorizJustify(k.GR_TEXT_H_ALIGN_CENTER)
label.SetVertJustify(k.GR_TEXT_V_ALIGN_CENTER)
label.SetBorderEnabled(False)
label.SetIsKnockout(True)
board.Add(label)
```

同样的逻辑生成底面标签时，改用 `k.B_SilkS` 并设置 `label.SetMirrored(True)`。KiCad 10.0.6 的 13 × 5 mm 测试框在正反面 Gerber 均得到相同外廓，从两侧渲染均可正读 PWR。

## 出图核对

1. 以实际板厂工艺检查整个反白块与阻焊开窗、板边的间距，以及漏出阻焊色的细字能否印清。只改丝印时，使用 `pcb-design/scripts/handoff/copper_hash.py` 对比改动前后两块板，再导出装配图。
2. 先在独立副本把文字移到裸露测试焊盘上，确认报告对应的丝印压盘违规。再用原项目规则运行 `kicad-cli pcb drc --exit-code-violations board.kicad_pcb`，不得放宽检查。
3. 导出最终丝印 Gerber，叠上同面的阻焊层检查压盘或工厂裁切风险。分别执行 `kicad-cli pcb render --side top -o top.png board.kicad_pcb` 和 `kicad-cli pcb render --side bottom -o bottom.png board.kicad_pcb`，从各面检查阅读方向、1 脚标记和接口归属。改版时同视角、同尺度并排展示旧版和新版，分别统计两面板级文字，单列封装自带标记。模型缺失时注明遮挡未验证。成品印刷清晰度以打样为准。
