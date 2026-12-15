"""逐点检查平行于 Z 的圆孔和圆柱。输入为两件实测/回读值，单位毫米。

公共坐标系的座面 z=0，凸柱朝 +Z。每行含 x,y,d,z0,z1,role,solid：
role 取 bore 或 pin，solid 是沿轴剖切得到的区间内部材料占用布尔值。
z0、z1 为直段范围（导入斜面不计入有效高度）。仅用于间隙定位配合。
"""
from math import hypot, isfinite


def verify(holes, pins, *, count, min_overlap, radial_reserve, max_base_gap=0.0):
    """每个孔必须唯一对应一根实柱。预留单边公差，返回最小径向余量与接合长度。"""
    limits = (min_overlap, radial_reserve, max_base_gap)
    if not all(isfinite(v) for v in limits) or min_overlap <= 0 or min(limits) < 0:
        raise ValueError("检查阈值无效")
    if not isinstance(count, int) or count < 1 or len(pins) != count or len(holes) != count:
        raise ValueError("特征数量与独立基准不符")
    for rows, role in ((pins, 'pin'), (holes, 'bore')):
        for i, (x, y, d, low, high, kind, solid) in enumerate(rows):
            if kind != role or solid is not (role == 'pin'):
                raise ValueError(f"{role}[{i}] 材料占用或孔柱角色错误")
            if not all(isfinite(t) for t in (x, y, d, low, high)) or d <= 0 or low >= high:
                raise ValueError(f"{role}[{i}] 无效截面")
            if role == 'pin' and (abs(low) > max_base_gap or high <= 0):
                raise ValueError(f"柱[{i}] 柱根悬空或方向错误")
            for X, Y, D, *_ in rows[:i]:
                if hypot(x-X, y-Y) < (d+D)/2:
                    raise ValueError(f"{role}[{i}] 重复或相交")
    used, play, engagement = set(), [], []
    for i, (x, y, d, low, high, *_) in enumerate(holes):
        valid = []
        for j, (X, Y, D, start, end, *_) in enumerate(pins):
            gap = (d-D)/2 - hypot(x-X, y-Y)
            overlap = min(end, high) - max(start, low)
            if gap >= radial_reserve and overlap >= min_overlap:
                valid.append((j, gap, overlap))
        if len(valid) != 1 or valid[0][0] in used:
            raise ValueError(f"孔[{i}] ({x},{y}) 无唯一合格配柱，查偏心、径向余量与高度")
        j, gap, overlap = valid[0]
        used.add(j)
        play.append(gap)
        engagement.append(overlap)
    return min(play), min(engagement)


if __name__ == '__main__':
    holes = [(0, 0, 2, 0, .2, 'bore', False)]
    good = (0, 0, 1.5, 0, .4, 'pin', True)
    def run(row):
        return verify(holes, [row], count=1, min_overlap=.15, radial_reserve=.1)
    for bad in (holes[0], (*good[:-1], False), (.3, *good[1:]),
                (*good[:4], .1, *good[5:]), (*good[:3], .1, *good[4:]),
                (*good[:3], -.4, 0, *good[5:]), (float('nan'), *good[1:])):
        try:
            run(bad)
        except ValueError:
            continue
        raise RuntimeError("漏报反例")
    if run(good) != (.25, .2):
        raise RuntimeError("正例余量计算错误")
    print("通过：7 个反例，1 个正例")
