#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

AREA_REF_RE = re.compile(
    r"""(?:insideArea|intersectsArea)\s*\(\s*['"]([^'"]+)['"]\s*\)"""
)
FORBIDDEN_CONSTRAINTS = {
    "via_drill": "KiCad 10 .kicad_dru rejects via_drill and silently aborts parsing subsequent rules; use hole_size instead",
}


def strip_line_comments(text: str) -> str:
    out_lines: list[str] = []
    for line in text.splitlines():
        in_single = False
        in_double = False
        escaped = False
        cut = len(line)
        for idx, ch in enumerate(line):
            if escaped:
                escaped = False
                continue
            if ch == "\\" and (in_single or in_double):
                escaped = True
                continue
            if ch == "'" and not in_double:
                in_single = not in_single
            elif ch == '"' and not in_single:
                in_double = not in_double
            elif ch == "#" and not in_single and not in_double:
                cut = idx
                break
        out_lines.append(line[:cut])
    return "\n".join(out_lines)


def check_balanced_parens(text: str) -> bool:
    depth = 0
    in_single = False
    in_double = False
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
            continue
        if ch == "\\" and (in_single or in_double):
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    return False
    return depth == 0 and not in_single and not in_double


def extract_top_blocks(text: str, keyword: str) -> list[str]:
    blocks: list[str] = []
    pattern = re.compile(rf"\(\s*{re.escape(keyword)}\b")
    pos = 0
    n = len(text)
    while pos < n:
        match = pattern.search(text, pos)
        if not match:
            break
        start = match.start()
        depth = 0
        in_single = False
        in_double = False
        escaped = False
        end = start
        for idx in range(start, n):
            ch = text[idx]
            if escaped:
                escaped = False
                continue
            if ch == "\\" and (in_single or in_double):
                escaped = True
                continue
            if ch == "'" and not in_double:
                in_single = not in_single
            elif ch == '"' and not in_single:
                in_double = not in_double
            elif not in_single and not in_double:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        end = idx + 1
                        break
        if end > start:
            blocks.append(text[start:end])
            pos = end
        else:
            break
    return blocks


def extract_pcb_zone_names(pcb_text: str) -> set[str]:
    names: set[str] = set()
    for block in extract_top_blocks(pcb_text, "zone"):
        match = re.search(r'\(\s*name\s+"([^"]+)"\s*\)', block)
        if match:
            names.add(match.group(1))
    return names


def extract_sch_dnp_refs(sch_text: str) -> set[str]:
    refs: set[str] = set()
    for block in extract_top_blocks(sch_text, "symbol"):
        if not re.search(r"\(\s*dnp\s+yes\s*\)", block):
            continue
        match = re.search(r'\(\s*property\s+"Reference"\s+"([^"]+)"', block)
        if match:
            ref = match.group(1)
            if not ref.startswith("#"):
                refs.add(ref)
    return refs


def extract_pcb_footprint_dnp(pcb_text: str) -> dict[str, bool]:
    result: dict[str, bool] = {}
    for block in extract_top_blocks(pcb_text, "footprint"):
        ref_match = re.search(r'\(\s*property\s+"Reference"\s+"([^"]+)"', block)
        if not ref_match:
            ref_match = re.search(r'\(\s*fp_text\s+reference\s+"([^"]+)"', block)
        if not ref_match:
            continue
        ref = ref_match.group(1)
        attr_match = re.search(r"\(\s*attr\b([^)]*)\)", block)
        has_dnp = bool(attr_match and re.search(r"\bdnp\b", attr_match.group(1)))
        result[ref] = has_dnp
    return result


def lint_dru(
    dru_path: Path,
    pcb_path: Path | None = None,
    sch_path: Path | None = None,
) -> dict:
    errors: list[dict] = []
    raw_dru = dru_path.read_text(encoding="utf-8")
    cleaned = strip_line_comments(raw_dru)

    if not check_balanced_parens(cleaned):
        errors.append({"code": "UNBALANCED_PARENS", "message": "Unbalanced parentheses or quotes in .kicad_dru"})

    if not re.search(r"\(\s*version\s+1\s*\)", cleaned):
        errors.append({"code": "MISSING_VERSION_HEADER", "message": "Missing (version 1) header in .kicad_dru"})

    rules = extract_top_blocks(cleaned, "rule")
    referenced_areas: set[str] = set()

    for rule_block in rules:
        name_match = re.search(r'\(\s*rule\s+"([^"]+)"', rule_block)
        rule_name = name_match.group(1) if name_match else "<unnamed>"

        for kw, reason in FORBIDDEN_CONSTRAINTS.items():
            if re.search(rf"\(\s*constraint\s+{re.escape(kw)}\b", rule_block):
                errors.append({"code": "INVALID_DRU_KEYWORD", "rule": rule_name, "keyword": kw, "message": reason})

        prio = re.search(r"\(\s*priority\s+\d+\s*\)", rule_block)
        sev = re.search(r"\(\s*severity\s+\w+\s*\)", rule_block)
        if prio and sev and prio.start() < sev.start():
            errors.append({
                "code": "PRIORITY_BEFORE_SEVERITY",
                "rule": rule_name,
                "message": "In KiCad 10 .kicad_dru, (priority N) placed before (severity ...) disables the rule",
            })

        for area_name in AREA_REF_RE.findall(rule_block):
            referenced_areas.add(area_name)

    pcb_text = pcb_path.read_text(encoding="utf-8") if pcb_path else None
    if pcb_text is not None and referenced_areas:
        pcb_zones = extract_pcb_zone_names(pcb_text)
        for area in sorted(referenced_areas):
            if area not in pcb_zones:
                errors.append({
                    "code": "MISSING_KEEPOUT_ZONE",
                    "area": area,
                    "message": f".kicad_dru references area '{area}' not found in .kicad_pcb zones",
                })

    if pcb_text is not None and sch_path is not None:
        sch_text = sch_path.read_text(encoding="utf-8")
        sch_dnp = extract_sch_dnp_refs(sch_text)
        pcb_dnp = extract_pcb_footprint_dnp(pcb_text)
        for ref in sorted(sch_dnp):
            if ref in pcb_dnp and not pcb_dnp[ref]:
                errors.append({
                    "code": "DNP_ATTR_MISMATCH",
                    "reference": ref,
                    "message": f"Schematic marks {ref} (dnp yes) but PCB footprint lacks dnp in (attr ...)",
                })

    return {
        "ok": len(errors) == 0,
        "dru": str(dru_path),
        "rule_count": len(rules),
        "referenced_areas": sorted(referenced_areas),
        "errors": errors,
    }


def run_self_test() -> int:
    valid_dru = """(version 1)
(rule "Min_Via_Hole"
  (severity error)
  (constraint hole_size (min 0.3mm))
  (condition "A.Type == 'Via'")
)
(rule "BLE_Ant_Keepout"
  (severity error)
  (priority 10)
  (constraint disallow all)
  (condition "A.intersectsArea('BLE_ANT_KEEPOUT')")
)
"""
    valid_pcb = """(kicad_pcb
  (footprint "Resistor_SMD:R_0603"
    (property "Reference" "R_COMREF")
    (attr smd dnp)
  )
  (zone (net 0) (net_name "") (layers "F.Cu" "B.Cu") (name "BLE_ANT_KEEPOUT")
    (keepout (tracks not_allowed) (vias not_allowed) (copperpour not_allowed))
  )
)
"""
    valid_sch = """(kicad_sch
  (symbol (lib_id "Device:R") (dnp yes)
    (property "Reference" "R_COMREF")
  )
)
"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        p_dru = root / "ok.kicad_dru"
        p_pcb = root / "ok.kicad_pcb"
        p_sch = root / "ok.kicad_sch"
        p_dru.write_text(valid_dru, encoding="utf-8")
        p_pcb.write_text(valid_pcb, encoding="utf-8")
        p_sch.write_text(valid_sch, encoding="utf-8")

        res_ok = lint_dru(p_dru, p_pcb, p_sch)
        if not res_ok["ok"]:
            print(f"FAIL positive baseline: {res_ok}", file=sys.stderr)
            return 1

        cases = [
            ("via_drill_negative", valid_dru.replace("hole_size", "via_drill"), valid_pcb, valid_sch, "INVALID_DRU_KEYWORD"),
            (
                "priority_before_severity_negative",
                valid_dru.replace("(severity error)\n  (priority 10)", "(priority 10)\n  (severity error)"),
                valid_pcb,
                valid_sch,
                "PRIORITY_BEFORE_SEVERITY",
            ),
            ("unbalanced_parens_negative", valid_dru + "\n(rule \"Broken\"\n", valid_pcb, valid_sch, "UNBALANCED_PARENS"),
            ("missing_keepout_zone_negative", valid_dru, valid_pcb.replace("BLE_ANT_KEEPOUT", "OTHER_ZONE"), valid_sch, "MISSING_KEEPOUT_ZONE"),
            ("dnp_attr_mismatch_negative", valid_dru, valid_pcb.replace("(attr smd dnp)", "(attr smd)"), valid_sch, "DNP_ATTR_MISMATCH"),
        ]
        for label, d_txt, p_txt, s_txt, expected_code in cases:
            fd = root / f"{label}.kicad_dru"
            fp = root / f"{label}.kicad_pcb"
            fs = root / f"{label}.kicad_sch"
            fd.write_text(d_txt, encoding="utf-8")
            fp.write_text(p_txt, encoding="utf-8")
            fs.write_text(s_txt, encoding="utf-8")
            res = lint_dru(fd, fp, fs)
            codes = {e["code"] for e in res["errors"]}
            if res["ok"] or expected_code not in codes:
                print(f"FAIL negative case {label}: expected {expected_code}, got {res}", file=sys.stderr)
                return 1

    print("PASS: kicad_dru_lint.py --self-test (1 positive + 5 negative controls)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Lint KiCad 10 .kicad_dru and cross-check keepout zones & DNP attributes.")
    parser.add_argument("dru", nargs="?", type=Path, help="Path to .kicad_dru file")
    parser.add_argument("--pcb", type=Path, default=None, help="Optional .kicad_pcb for keepout zone and DNP cross-check")
    parser.add_argument("--sch", type=Path, default=None, help="Optional .kicad_sch for (dnp yes) parity cross-check")
    parser.add_argument("--json", action="store_true", help="Output JSON")
    parser.add_argument("--self-test", action="store_true", help="Run built-in positive and negative controls")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()
    if args.dru is None:
        parser.error("dru path is required unless --self-test is set")

    res = lint_dru(args.dru, args.pcb, args.sch)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        if res["ok"]:
            print(f"OK: {res['dru']} ({res['rule_count']} rules, areas={res['referenced_areas']})")
        else:
            for err in res["errors"]:
                print(f"FAIL [{err['code']}] {err['message']}", file=sys.stderr)
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
