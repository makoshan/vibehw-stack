#!/usr/bin/env python3
"""用 KiCad Python 列出指定电源网上每个 U 位号焊盘与最近旁路电容的中心距。"""
import argparse
from collections import defaultdict
import math
import re
import sys

import pcbnew


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("board")
    parser.add_argument("limit", nargs="?", type=float, help="中心距上限（mm），缺省仅列距离")
    parser.add_argument("--power", action="append", required=True, help="完整电源网名，可重复")
    parser.add_argument("--ground", action="append", help="允许的完整回流网名，可重复；默认 GND")
    parser.add_argument("--same-side", action="store_true", help="只在 IC 同面寻找候选电容")
    args = parser.parse_args(argv)
    if args.limit is not None and (not math.isfinite(args.limit) or args.limit <= 0):
        parser.error("距离上限必须是有限正数")
    powers = set(args.power)
    grounds = set(args.ground or ["GND"])
    if "" in powers | grounds or powers & grounds:
        parser.error("电源与回流网名必须非空且不同")
    try:
        board = pcbnew.LoadBoard(args.board)
    except (OSError, RuntimeError) as exc:
        parser.error(str(exc))
    if board is None:
        parser.error("KiCad 无法读取板文件")

    pins = []
    caps = defaultdict(list)
    seen_nets = set()
    for fp in board.GetFootprints():
        if fp.GetAttributes() & pcbnew.FP_DNP:
            continue
        ref = fp.GetReference()
        side = fp.GetLayer()
        pads = [(p.GetNumber(), p.GetNetname(), p.GetPosition()) for p in fp.Pads() if p.GetNumber()]
        nets = {net for _, net, _ in pads}
        seen_nets.update(nets)
        if re.fullmatch(r"U[0-9]+", ref):
            pins.extend((ref, num, net, side, pt) for num, net, pt in pads if net in powers)
        # 只接纳连接指定电源和回流网的电容，排除飞电容、串联电容和悬空端。
        if re.fullmatch(r"C[0-9]+", ref) and len(nets) == 2 and nets & grounds:
            for _, net, pt in pads:
                if net in powers:
                    caps[net].append((ref, side, pt))

    missing_power = powers - {pin[2] for pin in pins}
    missing_ground = grounds - seen_nets
    if missing_power:
        print("所选电源网没有 U 位号焊盘：", ", ".join(sorted(missing_power)), file=sys.stderr)
    if missing_ground:
        print("未找到所选回流网：", ", ".join(sorted(missing_ground)), file=sys.stderr)

    failed = False
    print("IC 脚 电源网 电容 同异面 中心距(mm)")
    for ref, num, net, side, pt in sorted(pins, key=lambda row: row[:3]):
        candidates = ((math.hypot(pt.x - q.x, pt.y - q.y) / 1e6, cap, cside)
                      for cap, cside, q in caps[net] if not args.same_side or cside == side)
        nearest = min(candidates, default=None)
        if nearest is None:
            print(ref, num, net, "缺候选电容")
            failed = True
            continue
        distance, cap, cside = nearest
        over = args.limit is not None and distance > args.limit
        print(ref, num, net, cap, "同面" if cside == side else "异面",
              f"{distance:.6f}", "超限" if over else "")
        failed |= over

    if missing_power or missing_ground:
        return 2
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
