"""按工况配对两版有符号几何间隙。仅比较点位，不能推断压力或电接触。"""
import argparse
import csv
import math
import statistics


def read_cases(path, keys, count, filters):
    cases = {}
    with open(path, encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        names = reader.fieldnames or []
        if not names or len(names) != len(set(names)) or any(not n.strip() for n in names):
            raise ValueError(f"{path} 表头缺失、为空或重复")
        # 点位用末尾连续的列，避免把总间隙、接触数等汇总列误作点位。
        points = names[-count:]
        if len(points) != count or not set(keys).issubset(names[:-count]):
            raise ValueError(f"{path} 工况列缺失或与点位重叠")
        for row in reader:
            if None in row or None in row.values() or any(not row[k].strip() for k in keys):
                raise ValueError(f"{path} 第 {reader.line_num} 行列数异常或缺少工况")
            if any(row[k] != v for k, v in filters.items()):
                continue
            key = tuple(row[k] for k in keys)
            if key in cases:
                raise ValueError(f"{path} 工况重复 {key}")
            gaps = [float(row[p]) for p in points]
            if not all(map(math.isfinite, gaps)):
                raise ValueError(f"{path} 存在无效间隙 {key}")
            cases[key] = gaps
    if not cases:
        raise ValueError(f"{path} 没有匹配工况")
    return points, cases


def compare(before, after, keys, count, filters, margin):
    if count < 1 or not keys or len(set(keys)) != len(keys) or not set(filters) <= set(keys):
        raise ValueError("点数须为正，工况列不能为空或重复，筛选列须属于工况")
    if not math.isfinite(margin) or margin < 0:
        raise ValueError("余量须为有限非负值")
    labels, old = read_cases(before, keys, count, filters)
    other, new = read_cases(after, keys, count, filters)
    if labels != other or old.keys() != new.keys():
        raise ValueError("两版点位名称、顺序或工况集合不一致，停止比较")
    lines = [f"配对 {len(old)} 组，每组 {count} 点。正值为离面，单位 mm。"]
    full = []
    for version, cases in (("改前", old), ("改后", new)):
        hits = {k for k, gaps in cases.items() if max(gaps) <= 0}
        full.append(hits)
        mean = statistics.mean(sum(g <= 0 for g in gaps) for gaps in cases.values())
        worst = max(cases, key=lambda k: max(cases[k]))
        gap = max(cases[worst])
        point = labels[cases[worst].index(gap)]
        # 额外余量只用于敏感性分析，不将接近零的浮点数当作可靠压紧。
        reserve = sum(max(gaps) < -margin for gaps in cases.values())
        if hits:
            critical = max((k for k in cases if k in hits), key=lambda k: max(cases[k]))
            limit = max(cases[critical])
            name = labels[cases[critical].index(limit)]
            minimum = f"全接触组最浅压入 {abs(limit):.6g} mm，{name}，工况 {critical}"
        else:
            minimum = "无全接触组"
        lines.append(f"{version} 全点接触 {len(hits)} 组，平均 {mean:.2f} 点，"
                     f"全点压入超过 {margin:g} mm 有 {reserve} 组，"
                     f"最大有符号间隙 {gap:.6g} mm，{point}，工况 {worst}。{minimum}")
    lines.append(f"全点接触新增 {len(full[1]-full[0])} 组，丢失 {len(full[0]-full[1])} 组")
    return lines


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", help="改前 CSV")
    parser.add_argument("after", help="改后 CSV")
    parser.add_argument("--keys", required=True, help="用英文逗号分隔的全部工况列名")
    parser.add_argument("--points", type=int, required=True, help="末尾逐点间隙列数")
    parser.add_argument("--where", action="append", default=[], help="工况列名=原文值，可重复")
    parser.add_argument("--margin", type=float, default=0, help="压入余量假设，单位 mm")
    args = parser.parse_args()
    try:
        filters = dict(item.split("=", 1) for item in args.where)
        if len(filters) != len(args.where):
            raise ValueError("筛选列重复")
        print(*compare(args.before, args.after, args.keys.split(","), args.points,
                       filters, args.margin), sep="\n")
    except (ValueError, OSError, csv.Error) as error:
        parser.error(str(error))
