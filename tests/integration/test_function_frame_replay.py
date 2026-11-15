import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from compiler.harness.abi import CallSlot, LLVMType, Param, TargetAbi, scalar_spec
from compiler.harness.v3gen import generate_function_harness


def test_function_native_driver_executes_each_frame(tmp_path: Path) -> None:
    clang = shutil.which("clang-21") or shutil.which("clang")
    if clang is None:
        pytest.skip("clang is required")
    value = Param("X", scalar_spec("INT"), "VAR_INPUT", index=0)
    abi = TargetAbi("FUNCTION", "FRAME_PROBE", [value],
                    call_slots=[CallSlot(value, LLVMType("int", bits=16))])
    source = tmp_path / "frame_probe.c"
    source.write_text(
        generate_function_harness(abi) + "\n"
        "static int calls;\n"
        "void FRAME_PROBE(int16_t X) { calls++; if (X == 7) exit(calls == 2 ? 17 : 31); }\n",
        encoding="ascii",
    )
    executable = tmp_path / "frame_probe"
    subprocess.run([clang, "-O1", str(source), "-o", str(executable)],
                   check=True, capture_output=True, text=True)
    testcase = tmp_path / "two_frames.txt"
    testcase.write_text("0.X,INT,1\n1.X,INT,7\n", encoding="ascii")

    result = subprocess.run([str(executable), str(testcase)], capture_output=True, text=True)

    assert result.returncode == 17


def test_function_state_dump_reports_rule_preconditions(tmp_path: Path) -> None:
    clang = shutil.which("clang-21") or shutil.which("clang")
    if clang is None:
        pytest.skip("clang is required")
    value = Param("X", scalar_spec("INT"), "VAR_INPUT", index=0)
    result = Param("__RESULT", scalar_spec("INT"), "RETURN")
    abi = TargetAbi("FUNCTION", "FRAME_PROBE", [value], ret=result,
                    ret_by_value=LLVMType("int", bits=16),
                    call_slots=[CallSlot(value, LLVMType("int", bits=16))])
    rule = {"schema_version": "semantist.generated-oracle/1", "properties": [{
        "id": "positive", "precision": "exact", "evidence_refs": ["source:target.st"],
        "when": {"op": "gt", "args": [{"at": "input", "field": "X"}, {"const": 0}]},
        "must": {"op": "gt", "args": [{"at": "output", "field": "__RESULT"}, {"const": 0}]},
    }]}
    source = tmp_path / "frame_probe.c"
    source.write_text(generate_function_harness(abi, rule) + "\n"
                      "int16_t FRAME_PROBE(int16_t X) { return X; }\n", encoding="ascii")
    executable = tmp_path / "frame_probe"
    subprocess.run([clang, "-O1", str(source), "-o", str(executable)],
                   check=True, capture_output=True, text=True)
    testcase = tmp_path / "two_frames.txt"
    testcase.write_text("0.X,INT,0\n1.X,INT,7\n", encoding="ascii")
    state_file = tmp_path / "states.jsonl"
    env = {**os.environ, "SEMANTIST_STATE_DUMP_FILE": str(state_file)}

    run = subprocess.run([str(executable), str(testcase)], env=env,
                         capture_output=True, text=True)

    assert run.returncode == 0, run.stderr
    records = [json.loads(line) for line in state_file.read_text().splitlines()]
    assert records == [
        {"frame": 0, "fields": {"__result": 0, "__ORACLE_PRECONDITION_BITS": 0}},
        {"frame": 1, "fields": {"__result": 7, "__ORACLE_PRECONDITION_BITS": 1}},
    ]
