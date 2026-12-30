---
name: pcb-silkscreen
version: 0.1.0
description: 在 KiCad 板上设计接口反白块、阵列丝印和高密板标签，核对正反面 Gerber、装配图和铜层。
---

# PCB 丝印

调试板保留探针要找的测试点、接口和位号；密板优先保留接口名、极性、1 脚和板号版本，把细小阻容移到装配图。用实心反白块突出外部接口和功能区，普通位号用正显。阵列位号沿器件轴线对齐，优先水平或同一竖排方向；底面从底面阅读。每个标签须就近且归属明确。密板找位、逐字符笔画、字体授权、装配层和铜哈希的操作见[密板丝印](../pcb-design/references/silkscreen-dense-board.md)。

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
2. 对当前项目配置运行 `kicad-cli pcb drc --exit-code-violations board.kicad_pcb`。用副本把丝印压到开窗上，确认相应规则能报出违规。
3. 导出最终丝印 Gerber，叠上同面的阻焊层检查压盘或工厂裁切风险。分别执行 `kicad-cli pcb render --side top -o top.png board.kicad_pcb` 和 `kicad-cli pcb render --side bottom -o bottom.png board.kicad_pcb`，从各面检查阅读方向、1 脚标记和接口归属。成品印刷清晰度以打样为准。
