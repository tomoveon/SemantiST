"""Compare the core intake with the run that adds environment stubs.

    python3 -m compiler.intake.stubs.compare --core artifacts/intake/libraries \\
        --stubbed artifacts/intake/libraries-stubbed --output artifacts/intake/stubs/comparison.json

Per family: all units accepted by the core run, by the stubbed run, the units
accepted only with stubs (second tier: their behaviour depends on an
approximation) and the units the core run accepts but the stubbed run does not
(a stub that breaks a unit; expected to be zero).

The ``pous`` section separately pairs FUNCTION, FUNCTION_BLOCK, PROGRAM and
CLASS by file, original line (via the existing source map) and kind. It records
missing or incompatible libraries and unmatched units instead of dropping them.
"""

from __future__ import annotations

import argparse
import collections
import json
from pathlib import Path

POU_KINDS = {"FUNCTION", "FUNCTION_BLOCK", "PROGRAM", "CLASS"}


def _accepted(directory: Path) -> tuple[str, int, set[tuple[str, int]]] | None:
    report = directory / "compatibility-report.json"
    if not report.is_file():
        return None
    meta = json.loads((directory / "compatibility.json").read_text(encoding="utf-8"))
    units = json.loads(report.read_text(encoding="utf-8"))["units"]
    return meta["dialect"], len(units), {(u["file"], u["line"]) for u in units if u["accepted"]}


def _pous(directory: Path) -> tuple[dict, dict[tuple[str, int, str, int], bool], list[dict]]:
    report = json.loads((directory / "compatibility-report.json").read_text(encoding="utf-8"))
    maps: dict[str, list[int] | None] = {}
    paired = {}
    fallbacks = []
    duplicates = collections.Counter()
    for unit in report["units"]:
        if unit.get("kind") not in POU_KINDS:
            continue
        file = unit["file"]
        if file not in maps:
            path = directory / "normalized" / (file + ".sourcemap.json")
            maps[file] = json.loads(path.read_text(encoding="utf-8"))["line_map"] if path.is_file() else None
        line = unit["line"]
        line_map = maps[file]
        original_line = line_map[line - 1] if line_map and 0 < line <= len(line_map) else None
        if not isinstance(original_line, int) or original_line < 1:
            original_line = line
            fallbacks.append({"file": file, "line": line, "kind": unit["kind"],
                              "reason": "source_map_unavailable"})
        base = (file, original_line, unit["kind"])
        duplicates[base] += 1
        if duplicates[base] > 1:
            fallbacks.append({"file": file, "line": original_line, "kind": unit["kind"],
                              "reason": "duplicate_original_line"})
        paired[(*base, duplicates[base])] = unit["accepted"]
    return report.get("target_identity", {}), paired, fallbacks


def compare(core: Path, stubbed: Path) -> dict:
    families = collections.defaultdict(collections.Counter)
    lost, missing = [], []
    pou_families = collections.defaultdict(collections.Counter)
    unmatched_core, unmatched_stubbed, incompatible, fallbacks = [], [], [], []
    changed_libraries = []
    for report in sorted(core.rglob("compatibility-report.json")):
        library = report.parent.relative_to(core)
        first, second = _accepted(report.parent), _accepted(stubbed / library)
        if second is None:
            missing.append(str(library))
            continue
        family, total, accepted = first
        row = families[family]
        row["libraries"] += 1
        row["units"] += total
        row["core_accepted"] += len(accepted)
        row["stubbed_accepted"] += len(second[2])
        row["only_with_stubs"] += len(second[2] - accepted)
        row["lost_with_stubs"] += len(accepted - second[2])
        if second[2] - accepted:
            row["libraries_gaining"] += 1
        lost += [{"library": str(library), "file": f, "line": n} for f, n in sorted(accepted - second[2])]
        first_identity, first_pous, first_fallbacks = _pous(report.parent)
        second_identity, second_pous, second_fallbacks = _pous(stubbed / library)
        for side, items in (("core", first_fallbacks), ("stubbed", second_fallbacks)):
            fallbacks.extend({"library": str(library), "run": side, **item} for item in items)
        issues = [field for field in ("source", "toolchain")
                  if not first_identity.get(field) or not second_identity.get(field)
                  or first_identity[field] != second_identity[field]]
        if first[0] != second[0]:
            issues.append("dialect")
        if issues:
            incompatible.extend({"library": str(library), "field": field} for field in issues)
            continue
        a, b = set(first_pous), set(second_pous)
        unmatched_core.extend({"library": str(library), "file": k[0], "line": k[1], "kind": k[2]}
                              for k in sorted(a - b))
        unmatched_stubbed.extend({"library": str(library), "file": k[0], "line": k[1], "kind": k[2]}
                                 for k in sorted(b - a))
        common = a & b
        pou = pou_families[family]
        pou["libraries"] += 1
        pou["paired"] += len(common)
        pou["core_accepted"] += sum(first_pous[k] for k in common)
        pou["stubbed_accepted"] += sum(second_pous[k] for k in common)
        gained = sum(second_pous[k] and not first_pous[k] for k in common)
        lost_count = sum(first_pous[k] and not second_pous[k] for k in common)
        pou["gained"] += gained
        pou["lost"] += lost_count
        if gained:
            pou["libraries_gaining"] += 1
        if lost_count:
            pou["libraries_losing"] += 1
        if gained or lost_count:
            changed_libraries.append({"library": str(library), "family": family,
                                      "gained": gained, "lost": lost_count})
    totals = sum(families.values(), collections.Counter())
    pou_totals = sum(pou_families.values(), collections.Counter())
    core_libraries = {p.parent.relative_to(core) for p in core.rglob("compatibility-report.json")}
    stubbed_libraries = {p.parent.relative_to(stubbed) for p in stubbed.rglob("compatibility-report.json")}
    return {"schema_version": "semantist.intake-stub-comparison/1.0.0",
            "families": {f: dict(sorted(c.items())) for f, c in sorted(families.items())},
            "total": dict(sorted(totals.items())), "lost": lost, "missing_in_stubbed_run": missing,
            "pous": {"families": {f: dict(sorted(c.items())) for f, c in sorted(pou_families.items())},
                     "total": dict(sorted(pou_totals.items())),
                     "missing_in_core_run": sorted(map(str, stubbed_libraries - core_libraries)),
                     "missing_in_stubbed_run": missing,
                     "incompatible_libraries": incompatible,
                     "unmatched_core": unmatched_core, "unmatched_stubbed": unmatched_stubbed,
                     "fallbacks": fallbacks, "changed_libraries": changed_libraries}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--stubbed", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    result = compare(args.core, args.stubbed)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    for family, row in result["families"].items():
        print(f"{family} (all units): {row['core_accepted']} -> {row['stubbed_accepted']} / {row['units']} "
              f"(+{row['only_with_stubs']}, lost {row['lost_with_stubs']})")
    print("total", result["total"], "missing", len(result["missing_in_stubbed_run"]))
    print("paired POUs", result["pous"]["total"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
