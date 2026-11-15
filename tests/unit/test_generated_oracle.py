import pytest
import json
import shutil
import subprocess
from types import SimpleNamespace

from compiler.harness.abi import Param, TargetAbi, scalar_spec
from compiler.harness.oracle import OracleRejected, render_monitor, validate_document
from compiler.harness.v3gen import _state_dump_lines, generate_function_block_harness
from fuzzer.experiments.artifacts import _inject_generated_property_tasks
from fuzzer.llm.oracle_synthesis import _helper_evidence, _planning_hints
from fuzzer.llm import oracle_synthesis
from fuzzer.pipeline.campaign import Campaign
from fuzzer.pipeline.probe import Observation, classify


ABI = TargetAbi(
    "FUNCTION_BLOCK", "FILTER_MAV_DW",
    [Param("X", scalar_spec("DWORD"), "VAR_INPUT", index=1),
     Param("N", scalar_spec("UINT"), "VAR_INPUT", index=2),
     Param("RST", scalar_spec("BOOL"), "VAR_INPUT", index=3)],
    outputs=[Param("Y", scalar_spec("DWORD"), "VAR_OUTPUT", index=4)],
)


def _field(name, at):
    return {"field": name, "at": at}


def _op(operator, *args):
    return {"op": operator, "args": list(args)}


DOCUMENT = {
    "schema_version": "semantist.generated-oracle/1",
    "properties": [{
        "id": "reset-window-range", "precision": "exact",
        "evidence_refs": ["manual:basic:p272"],
        "when": _op("and", _field("RST", "previous_input"),
                    _op("not", _field("RST", "input"))),
        "must": _op("between", _field("Y", "output"),
                    _op("min", _field("X", "previous_input"),
                        _field("X", "input")),
                    _op("max", _field("X", "previous_input"),
                        _field("X", "input"))),
    }],
}


def test_generated_oracle_compiles_to_guarded_monitor():
    assert len(validate_document(ABI, DOCUMENT)) == 1
    definitions, hook = render_monitor(ABI, DOCUMENT)
    assert "oracle_previous_valid" in definitions
    assert "SEMANTIST_PROPERTY_VIOLATION" in definitions
    assert "__semantist_property_violation_continue" in definitions
    assert "oracle_prev_i1" in hook
    assert "semantist_oracle_check(frame);" in hook
    assert "oracle_precondition_bits |= (1u << 0)" in definitions


def test_temporal_property_requires_units_and_converts_seconds_to_nanoseconds():
    output = Param("Y", scalar_spec("DATE"), "VAR_OUTPUT", offset=8, index=1)
    abi = TargetAbi("FUNCTION_BLOCK", "DATE_OUT", [], outputs=[output],
                    state_fields=[output], instance_size=16, instance_align=8)
    property_spec = {
        "id": "jan22_2007", "precision": "exact", "evidence_refs": ["manual:basic:p136"],
        "when": {"const": True},
        "must": _op("eq", _field("Y", "output"), {"const": 1169424000}),
    }
    document = {"schema_version": "semantist.generated-oracle/1",
                "properties": [property_spec]}
    with pytest.raises(OracleRejected, match="explicit unit"):
        validate_document(abi, document)

    property_spec["must"]["args"][1] = {"const": 1169424000, "unit": "seconds"}
    definitions, _ = render_monitor(abi, document)
    assert "1169424000000000000L" in definitions

    property_spec["must"]["args"][1] = {"const": 100000000000, "unit": "seconds"}
    with pytest.raises(OracleRejected, match="signed nanosecond domain"):
        validate_document(abi, document)


@pytest.mark.skipif(shutil.which("cc") is None, reason="requires a C compiler")
def test_temporal_checker_accepts_native_date_representation(tmp_path):
    output = Param("Y", scalar_spec("DATE"), "VAR_OUTPUT", offset=8, index=1)
    abi = TargetAbi("FUNCTION_BLOCK", "DATE_OUT", [], outputs=[output],
                    state_fields=[output], instance_size=16, instance_align=8)
    document = {"schema_version": "semantist.generated-oracle/1", "properties": [{
        "id": "jan22_2007", "precision": "exact", "evidence_refs": ["manual:basic:p136"],
        "when": {"const": True},
        "must": _op("eq", _field("Y", "output"),
                    {"const": 1169424000, "unit": "seconds"}),
    }]}
    source = tmp_path / "date_checker.c"
    source.write_text(generate_function_block_harness(abi, document) + """
void DATE_OUT__ctor(semantist_fb_state_t *inst) { inst->f0 = 0; }
void DATE_OUT(semantist_fb_state_t *inst) { inst->f0 = 1169424000000000000LL; }
int main(void) {
    semantist_frame_t frame = {0};
    if (semantist_init("") != 0) return 2;
    if (semantist_step(&frame, 1000000ULL) != 0) return 3;
    return semantist_harness_state.oracle_precondition_bits == 1 ? 0 : 4;
}
""", encoding="utf-8")
    binary = tmp_path / "date_checker"
    built = subprocess.run(["cc", "-DSEMANTIST_IN_PROCESS", "-O1", str(source),
                            "-o", str(binary)], capture_output=True, text=True)
    assert built.returncode == 0, "\n".join(
        line for line in built.stderr.splitlines()
        if "error:" in line or "undefined reference" in line)
    run = subprocess.run([str(binary)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr[:1500]


def test_property_precondition_task_is_added_to_online_bundle(tmp_path):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (tmp_path / "generated-oracle.json").write_text(json.dumps(DOCUMENT), encoding="utf-8")
    (bundle / "state-layout.json").write_text(json.dumps({"regions": [{
        "name": "semantist_harness_state", "source": "harness", "fields": [
            {"name": "oracle_precondition_bits", "offset": 42}]}]}), encoding="utf-8")
    (bundle / "abi.json").write_text(json.dumps({"frame_fields": [
        {"name": "X"}, {"name": "N"}, {"name": "RST"}]}), encoding="utf-8")
    (bundle / "goal-tasks.json").write_text(json.dumps({"tasks": []}), encoding="utf-8")
    _inject_generated_property_tasks(tmp_path)
    task = json.loads((bundle / "goal-tasks.json").read_text())["tasks"][0]
    assert task["task_id"] == "property:reset-window-range"
    assert task["property_bit"] == 0
    assert task["state_slice"][0]["offset"] == 42
    assert task["state_slice"][0]["region"] == "semantist_harness_state"
    assert task["goal"]["property"] == DOCUMENT["properties"][0]
    campaign = Campaign.__new__(Campaign)
    campaign.bundle = bundle
    case = SimpleNamespace(frames=[])
    missed = Observation(0, False, "", states=[{"__ORACLE_PRECONDITION_BITS": 0}])
    reached = Observation(0, False, "", states=[{"__ORACLE_PRECONDITION_BITS": 1}])
    assert campaign._solver_task_distance(task["task_id"], case, missed) == 1.0
    assert campaign._solver_task_distance(task["task_id"], case, reached) == 0.0


def test_state_dump_includes_precondition_bits_without_leading_comma():
    empty = TargetAbi("FUNCTION", "F", [])
    line = next(line for line in _state_dump_lines(empty)
                if "__ORACLE_PRECONDITION_BITS" in line)
    assert '"\\"__ORACLE_PRECONDITION_BITS\\":%u}}\\n"' in line
    assert '",\\"__ORACLE_PRECONDITION_BITS' not in line


@pytest.mark.skipif(shutil.which("cc") is None, reason="requires a C compiler")
def test_generated_checker_sets_precondition_bit_in_native_harness(tmp_path):
    value = Param("VALUE", scalar_spec("DINT"), "VAR_INPUT", offset=8, index=1)
    output = Param("OUT", scalar_spec("DINT"), "VAR_OUTPUT", offset=12, index=2)
    abi = TargetAbi("FUNCTION_BLOCK", "CHECK", [value], outputs=[output],
                    state_fields=[value, output], instance_size=16, instance_align=8)
    document = {"schema_version": "semantist.generated-oracle/1", "properties": [{
        "id": "positive", "precision": "exact", "evidence_refs": ["source:target.st"],
        "when": _op("gt", _field("VALUE", "input"), {"const": 0}),
        "must": _op("ge", _field("OUT", "output"), {"const": 0}),
    }]}
    source = tmp_path / "checker.c"
    source.write_text(generate_function_block_harness(abi, document) + """
void CHECK__ctor(semantist_fb_state_t *inst) { inst->f0 = 0; inst->f1 = 0; }
void CHECK(semantist_fb_state_t *inst) { inst->f1 = inst->f0; }
int main(void) {
    semantist_frame_t frame = {0};
    if (semantist_init("") != 0) return 2;
    frame.f0 = 0;
    if (semantist_step(&frame, 1000000ULL) != 0) return 3;
    if (semantist_harness_state.oracle_precondition_bits != 0) return 4;
    frame.f0 = 1;
    if (semantist_step(&frame, 1000000ULL) != 0) return 5;
    return semantist_harness_state.oracle_precondition_bits == 1 ? 0 : 6;
}
""", encoding="utf-8")
    binary = tmp_path / "checker"
    built = subprocess.run(["cc", "-DSEMANTIST_IN_PROCESS", "-O1", str(source),
                            "-o", str(binary)], capture_output=True, text=True)
    assert built.returncode == 0, built.stderr[:1500]
    run = subprocess.run([str(binary)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr[:1500]


@pytest.mark.skipif(shutil.which("cc") is None, reason="requires a C compiler")
def test_generated_checker_can_report_violation_without_exiting_fuzzer(tmp_path):
    value = Param("VALUE", scalar_spec("DINT"), "VAR_INPUT", offset=8, index=1)
    output = Param("OUT", scalar_spec("DINT"), "VAR_OUTPUT", offset=12, index=2)
    abi = TargetAbi("FUNCTION_BLOCK", "CHECK", [value], outputs=[output],
                    state_fields=[value, output], instance_size=16, instance_align=8)
    document = {"schema_version": "semantist.generated-oracle/1", "properties": [{
        "id": "positive", "precision": "exact", "evidence_refs": ["source:target.st"],
        "when": _op("gt", _field("VALUE", "input"), {"const": 0}),
        "must": _op("ge", _field("OUT", "output"), {"const": 0}),
    }]}
    source = tmp_path / "checker.c"
    source.write_text(generate_function_block_harness(abi, document) + """
static int violation_seen = 0;
unsigned char __semantist_property_violation_continue(void) {
    violation_seen = 1;
    return 1;
}
void CHECK__ctor(semantist_fb_state_t *inst) { inst->f0 = 0; inst->f1 = 0; }
void CHECK(semantist_fb_state_t *inst) { inst->f1 = -1; }
int main(void) {
    semantist_frame_t frame = {0};
    if (semantist_init("") != 0) return 2;
    frame.f0 = 1;
    if (semantist_step(&frame, 1000000ULL) != 0) return 3;
    return violation_seen && semantist_harness_state.oracle_precondition_bits == 1 ? 0 : 4;
}
""", encoding="utf-8")
    binary = tmp_path / "checker"
    built = subprocess.run(["cc", "-DSEMANTIST_IN_PROCESS", "-O1", str(source),
                            "-o", str(binary)], capture_output=True, text=True)
    assert built.returncode == 0, built.stderr[:1500]
    run = subprocess.run([str(binary)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr[:1500]


@pytest.mark.skipif(shutil.which("cc") is None, reason="requires a C compiler")
def test_hold_property_accepts_unchanged_nan_output(tmp_path):
    value = Param("IN", scalar_spec("REAL"), "VAR_INPUT", offset=8, index=1)
    enable = Param("E", scalar_spec("BOOL"), "VAR_INPUT", offset=12, index=2)
    output = Param("OUT", scalar_spec("REAL"), "VAR_OUTPUT", offset=16, index=3)
    abi = TargetAbi("FUNCTION_BLOCK", "HOLD", [value, enable], outputs=[output],
                    state_fields=[value, enable, output], instance_size=24, instance_align=8)
    document = {"schema_version": "semantist.generated-oracle/1", "properties": [{
        "id": "hold", "precision": "exact", "evidence_refs": ["source:target.st"],
        "when": _op("not", _field("E", "input")),
        "must": _op("eq", _field("OUT", "output"), _field("OUT", "previous_output")),
    }]}
    source = tmp_path / "hold.c"
    source.write_text(generate_function_block_harness(abi, document) + """
void HOLD__ctor(semantist_fb_state_t *inst) { inst->f0 = 0; inst->f1 = 0; inst->f2 = 0; }
void HOLD(semantist_fb_state_t *inst) { if (inst->f1) inst->f2 = inst->f0; }
int main(void) {
    semantist_frame_t frame = {0};
    if (semantist_init("") != 0) return 2;
    frame.f0 = NAN;
    frame.f1 = 1;
    if (semantist_step(&frame, 1000000ULL) != 0) return 3;
    frame.f0 = 0;
    frame.f1 = 0;
    if (semantist_step(&frame, 1000000ULL) != 0) return 4;
    return semantist_harness_state.oracle_precondition_bits == 1 ? 0 : 5;
}
""", encoding="utf-8")
    binary = tmp_path / "hold"
    built = subprocess.run(["cc", "-DSEMANTIST_IN_PROCESS", "-O1", str(source),
                            "-lm", "-o", str(binary)], capture_output=True, text=True)
    assert built.returncode == 0, built.stderr[:1500]
    run = subprocess.run([str(binary)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr[:1500]


def test_stg_calls_supply_helper_source_for_oracle_planning(tmp_path):
    stg = tmp_path / "template" / "stg"
    stg.mkdir(parents=True)
    (stg / "stg-model.json").write_text(json.dumps({"calls": [
        {"callee": "INC2"}, {"callee": "DWORD_TO_TIME"}]}), encoding="utf-8")
    evidence = _helper_evidence(
        {"st_file": "benchmarks/oscat/targets/oscat_basic_sequence_64/target.st",
         "suite": "oscat_basic"}, tmp_path,
        "STATE := INC2(STATE, 1, -1, SMAX);")
    assert [item["id"] for item in evidence] == ["helper:INC2"]
    assert "tmp := U - L + 1" in evidence[0]["text"]


def test_planning_hints_are_bounded_and_do_not_change_executable_rules():
    hints = _planning_hints({"planning_hints": {
        "reset-window-range": {"intent": " Detect an out of range output ",
                               "valid_input_range": "N is 1..32", "state_setup": "reset then step"},
        "unknown": {"intent": "unrelated"},
    }}, {"reset-window-range"})
    assert hints == {"reset-window-range": {
        "intent": "Detect an out of range output", "valid_input_range": "N is 1..32",
        "state_setup": "reset then step"}}
    with_hints = {**DOCUMENT, "planning_hints": hints}
    assert render_monitor(ABI, with_hints) == render_monitor(ABI, DOCUMENT)


def test_oracle_retries_missing_planning_hints_without_losing_valid_rule(tmp_path, monkeypatch):
    build = tmp_path / "build"
    (build / "template" / "bundle").mkdir(parents=True)
    (build / "source").mkdir()
    (build / "template" / "bundle" / "abi.json").write_text("{}", encoding="utf-8")
    (build / "source" / "target.st").write_text("FUNCTION_BLOCK FILTER_MAV_DW\nEND_FUNCTION_BLOCK\n",
                                                  encoding="utf-8")
    completed = {**DOCUMENT, "planning_hints": {
        "reset-window-range": {"intent": "Keep the average within observed readings",
                               "valid_input_range": "N is 1..32",
                               "state_setup": "Reset then advance one scan"}}}
    replies = iter([DOCUMENT, completed])
    requests = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def complete(self, messages):
            requests.append(list(messages))
            return SimpleNamespace(content=json.dumps(next(replies)), usage={"total_tokens": 1},
                                   model="test")

    monkeypatch.setattr(oracle_synthesis, "load_target_abi", lambda *args: ABI)
    monkeypatch.setattr(oracle_synthesis, "retrieve_manual", lambda *args: [
        {"source": "basic", "page": 272, "text": "Moving average"}])
    monkeypatch.setattr(oracle_synthesis, "load_config", lambda: object())
    monkeypatch.setattr(oracle_synthesis, "LlmClient", FakeClient)
    summary = oracle_synthesis.synthesize_oracle(
        tmp_path, {"function": "FILTER_MAV_DW", "suite": "basic"}, build, tmp_path / "plan")

    assert summary["status"] == "generated"
    assert summary["calls"] == 2
    assert "reset-window-range" in requests[1][-1]["content"]
    result = json.loads((tmp_path / "plan" / "generated-oracle.json").read_text())
    assert result["properties"] == DOCUMENT["properties"]
    assert result["planning_hints"] == completed["planning_hints"]


def test_generated_oracle_rejects_unknown_field_and_c_expression():
    invalid = {**DOCUMENT, "properties": [{**DOCUMENT["properties"][0],
               "must": _op("gt", _field("MISSING", "output"), {"const": 0})}]}
    with pytest.raises(OracleRejected, match="unknown scalar"):
        validate_document(ABI, invalid)
    invalid = {**DOCUMENT, "properties": [{**DOCUMENT["properties"][0],
               "must": {"c_code": "abort()"}}]}
    with pytest.raises(OracleRejected, match="oracle node"):
        validate_document(ABI, invalid)


def test_generated_oracle_abort_has_separate_classification():
    observation = Observation(-6, False, "SEMANTIST_PROPERTY_VIOLATION:reset-window-range:1\n",
                              crashed=True)
    result = classify(observation, {})
    assert result["oracle"] == "generated_property"
    assert result["property_id"] == "reset-window-range"
    assert result["cycle"] == 1
    assert classify(Observation(-6, False, "unrelated abort\n", crashed=True), {}).get("oracle") != "generated_property"


def test_engine_candidate_and_cold_confirmation_use_same_property_key():
    campaign = Campaign.__new__(Campaign)
    campaign.model = SimpleNamespace(runtime_index={})
    campaign.generated_properties = {"reset-window-range": DOCUMENT["properties"][0]}
    observation = Observation(-6, False, "SEMANTIST_PROPERTY_VIOLATION:reset-window-range:1\n",
                              crashed=True)
    campaign._observe_again = lambda *args, **kwargs: observation
    _, initial = campaign._replay_engine_candidate(b"case")
    replayed = campaign._classify_testcase(observation, b"case",
                                          expected_property_id="reset-window-range")
    assert campaign._same_candidate(initial, replayed)
    assert initial["source"]["file"] == "manual:basic:p272"
