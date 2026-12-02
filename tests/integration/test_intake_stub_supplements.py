"""Compile and run the supplemental environment definitions."""

import json
from pathlib import Path

import pytest

from compiler.intake import rusty
from compiler.intake.normalize.probes import PRINTF, run_program


pytestmark = pytest.mark.skipif(
    not rusty.plc_path().exists() or not rusty.stdlib_sources(),
    reason="pinned RuSTy compiler and standard library are required",
)


def test_supplemental_stubs_compile_link_and_run() -> None:
    frozen = Path(__file__).resolve().parents[2] / "compiler" / "intake" / "stubs" / "library"
    declarations = []
    for filename in ("pcworx-supplemental.json",):
        entries = json.loads((frozen / filename).read_text(encoding="utf-8"))["stubs"]
        declarations.extend(entry["declaration"] for entry in entries)
    source = "\n".join(declarations) + """
FUNCTION main : DINT
printf('%u %u$N', BIT_LOAD_W(WORD#0, TRUE, INT#15), SHL_BYTE(BYTE#1, INT#7));
main := 0;
END_FUNCTION
"""
    code, output = run_program(source, [PRINTF], [])
    assert (code, output) == (0, "32768 128\n")
