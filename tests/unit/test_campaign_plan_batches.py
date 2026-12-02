import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from compiler.harness.abi import Param, TargetAbi, scalar_spec
from fuzzer.corpus.frames import build_testcase, parse_testcase
from fuzzer.llm.plan import PlanRejected, validate_plan_batch
from fuzzer.pipeline.metrics import Metrics
from fuzzer.pipeline.plan_batches import _native_plan_observation, run_plan_batches
from fuzzer.pipeline.campaign import Campaign
from fuzzer.pipeline.probe import Observation


ABI = {"target": {"name": "RENAMED_CALCULATOR", "kind": "FUNCTION"},
       "frame_fields": [{"name": "VALUE", "block_kind": "VAR_INPUT",
                         "spec": {"kind": "scalar", "name": "DINT", "size": 4,
                                  "c_type": "int32_t"}}],
       "shared_fields": []}
TASK = {"task_id": "risk-1", "goal_class": "defect",
        "goal": {"stable_id": "stg-goal", "runtime_id": 1},
        "candidate_paths": [], "abstraction": [], "state_slice": [],
        "symbolic_suitable": True}


def _plan(value, plan_id="plan"):
    return {"plan_id": plan_id, "task_id": "risk-1", "contract_id": "contract",
            "evidence_refs": ["stg:stg-goal"], "suggested_symbolic_fields": [],
            "actions": [{"op": "set", "inputs": {"VALUE": value}}]}


def test_batch_rejects_invalid_peer_and_duplicate_actions():
    tasks = {"risk-1": {"evidence_refs": ["stg:stg-goal"],
                        "abstraction_fields": [], "reachable_prefix_ids": []}}
    seen = set()
    valid, rejected = validate_plan_batch(
        {"contract_id": "contract", "plans": [_plan(7), _plan(2**40, "overflow")]},
        abi=ABI, contract_id="contract", tasks=tasks, seen_actions=seen, max_plans=2)
    assert [plan["plan_id"] for plan in valid] == ["plan"]
    assert "type domain" in rejected[0]["reason"]
    valid, rejected = validate_plan_batch(
        {"contract_id": "contract", "plans": [_plan(7, "renamed")]},
        abi=ABI, contract_id="contract", tasks=tasks, seen_actions=seen, max_plans=2)
    assert valid == []
    assert "duplicate" in rejected[0]["reason"]
    with pytest.raises(PlanRejected, match="exactly"):
        validate_plan_batch({"plans": []}, abi=ABI, contract_id="contract",
                            tasks=tasks, seen_actions=seen, max_plans=2)


def test_batch_accepts_plan_without_solver_fields():
    plan = _plan(7)
    plan.pop("suggested_symbolic_fields")
    accepted, rejected = validate_plan_batch(
        {"contract_id": "contract", "plans": [plan]}, abi=ABI,
        contract_id="contract", tasks={"risk-1": {"evidence_refs": ["stg:stg-goal"]}},
        seen_actions=set(), max_plans=1)
    assert [item["plan_id"] for item in accepted] == ["plan"]
    assert rejected == []


def test_native_plan_feedback_includes_semantic_hits_without_losing_plain_validity():
    calls = []
    plain = Observation(returncode=0, timed_out=False, stderr="")
    traced = Observation(returncode=0, timed_out=False, stderr="", hits={7: [0]})
    campaign = SimpleNamespace(model=SimpleNamespace(runtime_index={}),
                               _probe_with_deadline=lambda _case, **kwargs:
                               calls.append(kwargs["trace"]) or
                               (traced if kwargs["trace"] else plain))
    assert _native_plan_observation(campaign, b"case", time.monotonic() + 5) is traced
    assert calls == [False, True]
    campaign._probe_with_deadline = lambda _case, **kwargs: (
        Observation(returncode=None, timed_out=True, stderr="") if kwargs["trace"] else plain)
    assert _native_plan_observation(campaign, b"case", time.monotonic() + 5) is plain


def test_array_frontier_plan_executes_one_more_frame_and_keeps_goal_id(tmp_path, monkeypatch):
    campaign = _campaign(tmp_path)
    task = {**TASK, "goal": {"stable_id": "stg-goal", "runtime_id": 2,
                              "hazard": "array_access"},
            "array_boundary": {"field": "STATE", "lower": 0, "upper": 63,
                               "lower_guarded": True},
            "state_slice": [{"name": "STATE"}]}
    (campaign.bundle / "goal-tasks.json").write_text(json.dumps({
        "cycle_effects": {"mode": "multi_cycle"}, "tasks": [task]}), encoding="utf-8")
    campaign.config.update(llm_max_calls=1, llm_plan_batch_size=1)
    campaign.model = SimpleNamespace(runtime_index={2: {
        "kind": "hazard_violation", "hazard": "array_access", "modeling": "exact"}},
        build=lambda frames: build_testcase(campaign._abi_like(), frames))
    campaign._probe_with_deadline = lambda testcase, **kwargs: (
        Observation(0, False, "", hits={2: [65]} if kwargs["trace"] and
                    len(parse_testcase(testcase, campaign._abi_like()).frames) == 66 else {},
                    states=[{"STATE": len(parse_testcase(testcase, campaign._abi_like()).frames) - 1}])
    )
    captured = []
    campaign._register_candidate = lambda testcase, *args, **kwargs: captured.append(testcase)

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def complete(self, messages, **kwargs):
            plan = {**_plan(0), "actions": [{"op": "set", "inputs": {"VALUE": 0}},
                                           {"op": "wait", "frames": 64}]}
            return SimpleNamespace(content=json.dumps({"contract_id": "contract", "plans": [plan]}),
                                   usage={"total_tokens": 1}, cached=False)

    monkeypatch.setattr("fuzzer.pipeline.plan_batches.load_config",
                        lambda: SimpleNamespace(available=True))
    monkeypatch.setattr("fuzzer.pipeline.plan_batches.LlmClient", FakeClient)
    monkeypatch.setattr("fuzzer.pipeline.plan_batches.audit_probe_completeness",
                        lambda _: {"status": "COMPLETE", "risk_count": 0,
                                   "incomplete_count": 0, "platform_assumptions": [], "risks": []})
    run_plan_batches(campaign)
    assert len(captured) == 1
    assert len(parse_testcase(captured[0], campaign._abi_like()).frames) == 66
    events = [json.loads(line) for line in (tmp_path / "metrics/events.jsonl").read_text().splitlines()]
    replay = next(event for event in events if event["kind"] == "llm_plan_round")["feedback"][0]["native_replay"]
    assert replay["extended_frontier_frame"] is True
    assert replay["goal_hit"] is True


def _campaign(tmp_path: Path):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "abi.json").write_text(json.dumps(ABI), encoding="utf-8")
    (bundle / "goal-tasks.json").write_text(json.dumps({
        "cycle_effects": {"mode": "single_cycle"}, "tasks": [TASK]}), encoding="utf-8")
    campaign = SimpleNamespace(
        run_dir=tmp_path, bundle=bundle, metrics=Metrics(tmp_path),
        config={"ablations": {"llm": True}, "contract_id": "contract",
                "llm_max_calls": 4, "llm_plan_rounds": 3,
                "llm_plan_batch_size": 2, "llm_plan_token_budget": 100},
        deadline=time.monotonic() + 5, startup_deadline=time.monotonic() + 5,
        model=SimpleNamespace(runtime_index={}, build=lambda frames:
                              f"0.VALUE,DINT,{frames[-1]['VALUE']}\n".encode()),
        _source_excerpt=lambda task: {"text": "VALUE := VALUE + 1;"},
        _llm_controllable_fields=lambda abi, allowed: ABI["frame_fields"],
        _default_action_frame=lambda abi, seeds=None: {"VALUE": "0"},
        _structural_seeds={},
        _abi_like=lambda: TargetAbi("FUNCTION", "RENAMED_CALCULATOR",
                                   [Param("VALUE", scalar_spec("DINT"), "VAR_INPUT")]),
        _probe_with_deadline=lambda testcase, **kwargs:
            Observation(0, False, "", hits={int(testcase.decode().split(",")[-1]): [0]}),
        _solver_state_key=lambda task_id, observation: None,
        _solver_task_distance=lambda task_id, case, observation: None,
        _register_candidate=lambda *args, **kwargs: None,
    )
    return campaign


def test_source_excerpt_falls_back_to_executable_body(tmp_path):
    source = tmp_path / "target.st"
    source.write_text("FUNCTION_BLOCK FB\nVAR\nX : INT;\nEND_VAR\n"
                      "(* @END_DECLARATION := '0' *)\n"
                      "X := X + 1;\nEND_FUNCTION_BLOCK\n", encoding="utf-8")
    campaign = SimpleNamespace(st_file=source)
    excerpt = Campaign._source_excerpt(campaign, {"goal": {"source": None}})
    assert "X := X + 1" in excerpt["text"]
    assert "VAR" not in excerpt["text"]
    located = Campaign._source_excerpt(campaign, {"goal": {
        "source": {"file": str(source), "start_line": 6}}})
    assert "X := X + 1" in located["text"]


def test_plan_rounds_rotate_tasks_and_use_probe_source(tmp_path, monkeypatch):
    campaign = _campaign(tmp_path)
    tasks = [{**TASK, "task_id": f"risk-{index}",
              "goal": {"stable_id": f"goal-{index}", "runtime_id": index}}
             for index in range(8)]
    (campaign.bundle / "goal-tasks.json").write_text(json.dumps({
        "cycle_effects": {"mode": "single_cycle"}, "tasks": tasks}), encoding="utf-8")
    campaign.config.update(llm_plan_batch_size=1, llm_plan_rounds=3)
    prompts = []
    excerpts = []
    campaign._source_excerpt = lambda task: excerpts.append(task["goal"].get("source")) or {"text": "body"}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def complete(self, messages, **kwargs):
            prompts.append(json.loads(messages[1]["content"]))
            return SimpleNamespace(content=json.dumps({"contract_id": "contract", "plans": []}),
                                   usage={"total_tokens": 1}, cached=False)

    monkeypatch.setattr("fuzzer.pipeline.plan_batches.load_config",
                        lambda: SimpleNamespace(available=True))
    monkeypatch.setattr("fuzzer.pipeline.plan_batches.LlmClient", FakeClient)
    monkeypatch.setattr("fuzzer.pipeline.plan_batches.audit_probe_completeness",
                        lambda _: {"status": "COMPLETE", "risk_count": 1,
                                   "incomplete_count": 0, "platform_assumptions": [],
                                   "risks": [{"runtime_ids": [0], "status": "INSTRUMENTED",
                                              "source": {"file": "target.st", "start_line": 6}}]})
    run_plan_batches(campaign)
    assert excerpts[0] == {"file": "target.st", "start_line": 6}
    assert [[task["task_id"] for task in prompt["tasks"]] for prompt in prompts] == [
        ["risk-0", "risk-1", "risk-2"],
        ["risk-3", "risk-4", "risk-5"],
        ["risk-6", "risk-7", "risk-0"],
    ]
    assert "symbolic" not in json.dumps(prompts[0]).lower()
    assert "solver" not in json.dumps(prompts[0]).lower()


def test_generated_property_plan_receives_cited_text_and_helper_semantics(tmp_path, monkeypatch):
    campaign = _campaign(tmp_path)
    campaign.config["llm_max_calls"] = 1
    campaign.generated_properties = {"range": {
        "id": "range", "precision": "exact",
        "evidence_refs": ["manual:basic:p1", "source:target.st"],
        "when": {"op": "eq", "args": [{"field": "VALUE", "at": "input"}, {"const": 1}]},
        "must": {"op": "eq", "args": [{"field": "__RESULT", "at": "output"}, {"const": 1}]},
    }}
    campaign.oracle_planning_hints = {"range": {
        "intent": "Keep the output within range", "valid_input_range": "VALUE is 0..1",
        "state_setup": "Set VALUE to 1"}}
    evidence_dir = tmp_path / "llm"
    evidence_dir.mkdir()
    (evidence_dir / "oracle-evidence.json").write_text(json.dumps([
        {"id": "manual:basic:p1", "text": "The output stays within the input range."},
        {"id": "source:target.st", "text": "target source"},
        {"id": "helper:INC2", "text": "INC2 wraps at U."},
    ]), encoding="utf-8")
    prompts = []
    sources = []
    campaign._source_excerpt = lambda task: sources.append(task["goal"].get("source")) or {
        "text": "target body"}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def complete(self, messages, **kwargs):
            prompts.append(json.loads(messages[1]["content"]))
            return SimpleNamespace(content=json.dumps({"contract_id": "contract", "plans": []}),
                                   usage={"total_tokens": 1}, cached=False)

    monkeypatch.setattr("fuzzer.pipeline.plan_batches.load_config",
                        lambda: SimpleNamespace(available=True))
    monkeypatch.setattr("fuzzer.pipeline.plan_batches.LlmClient", FakeClient)
    monkeypatch.setattr("fuzzer.pipeline.plan_batches.audit_probe_completeness",
                        lambda _: {"status": "COMPLETE", "risk_count": 0,
                                   "incomplete_count": 0, "platform_assumptions": [], "risks": []})
    run_plan_batches(campaign)
    property_task = next(task for task in prompts[0]["tasks"]
                         if task["task_id"] == "property:range")
    assert sources[0] == {"file": "target.st"}
    assert property_task["cited_evidence"][0]["text"].startswith("The output stays")
    assert property_task["rule_preconditions"] == campaign.generated_properties["range"]["when"]
    assert property_task["planning_hint"] == campaign.oracle_planning_hints["range"]
    assert prompts[0]["helper_semantics"] == [{"ref": "helper:INC2", "text": "INC2 wraps at U."}]


@pytest.mark.parametrize("batch_size", [1, 2])
def test_planner_keeps_stg_risks_after_property_plans_reach_batch_quota(
    tmp_path, monkeypatch, batch_size,
):
    campaign = _campaign(tmp_path)
    campaign.config.update(llm_plan_batch_size=batch_size, llm_plan_rounds=3)
    campaign.generated_properties = {"range": {
        "id": "range", "precision": "exact", "evidence_refs": ["source:target.st"],
        "when": {"const": True}, "must": {"const": True},
    }}
    campaign._classify_testcase = lambda observation, testcase, **kwargs: (
        {"oracle": "generated_property", "property_id": "range"}
        if kwargs.get("expected_property_id") else
        {"oracle": "array_access", "runtime_id": 1})
    prompts = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def complete(self, messages, **kwargs):
            prompt = json.loads(messages[1]["content"])
            prompts.append(prompt)
            task_id = "property:range" if len(prompts) == 1 else "risk-1"
            evidence_refs = next(task["evidence_refs"] for task in prompt["tasks"]
                                 if task["task_id"] == task_id)
            values = list(range(1, batch_size + 1)) if len(prompts) == 1 else [3]
            plans = [{**_plan(value, f"round-{len(prompts)}-{value}"),
                      "task_id": task_id, "evidence_refs": evidence_refs}
                     for value in values]
            return SimpleNamespace(content=json.dumps({"contract_id": "contract", "plans": plans}),
                                   usage={"total_tokens": 1}, cached=False)

    monkeypatch.setattr("fuzzer.pipeline.plan_batches.load_config",
                        lambda: SimpleNamespace(available=True))
    monkeypatch.setattr("fuzzer.pipeline.plan_batches.LlmClient", FakeClient)
    monkeypatch.setattr("fuzzer.pipeline.plan_batches.audit_probe_completeness",
                        lambda _: {"status": "COMPLETE", "risk_count": 0,
                                   "incomplete_count": 0, "platform_assumptions": [], "risks": []})
    run_plan_batches(campaign)

    assert len(prompts) == 2
    assert [task["task_id"] for task in prompts[0]["tasks"]][:2] == [
        "property:range", "risk-1"]
    assert prompts[0]["required_plan_classes"] == (
        ["property"] if batch_size == 1 else ["property", "stg"])
    assert prompts[1]["progressed_plan_classes"] == ["property"]
    assert prompts[1]["required_plan_classes"] == ["stg"]
    assert campaign.llm_planning_summary["target_progress_classes"] == ["property", "stg"]


def test_unrelated_candidate_preserves_property_distance_feedback(tmp_path, monkeypatch):
    campaign = _campaign(tmp_path)
    campaign.config.update(llm_max_calls=1, llm_plan_batch_size=1)
    campaign.generated_properties = {"range": {
        "id": "range", "precision": "exact", "evidence_refs": ["source:target.st"],
        "when": {"const": True}, "must": {"const": True},
    }}
    campaign._solver_task_distance = lambda task_id, case, observation: (
        0.0 if int(case.frames[-1].values["VALUE"]) == 1 else 1.0)
    campaign._classify_testcase = lambda observation, testcase, **kwargs: (
        None if kwargs.get("expected_property_id") else
        {"oracle": "conversion_out_of_range", "runtime_id": 99})
    candidates = []
    campaign._register_candidate = lambda testcase, observation, info, **kwargs: (
        candidates.append(info))

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def complete(self, messages, **kwargs):
            plan = {**_plan(1), "task_id": "property:range",
                    "evidence_refs": ["source:target.st"]}
            return SimpleNamespace(content=json.dumps({
                "contract_id": "contract", "plans": [plan]}),
                usage={"total_tokens": 1}, cached=False)

    monkeypatch.setattr("fuzzer.pipeline.plan_batches.load_config",
                        lambda: SimpleNamespace(available=True))
    monkeypatch.setattr("fuzzer.pipeline.plan_batches.LlmClient", FakeClient)
    run_plan_batches(campaign)

    events = [json.loads(line) for line in
              (tmp_path / "metrics" / "events.jsonl").read_text().splitlines()]
    rounds = [event for event in events if event["kind"] == "llm_plan_round"]
    replay = rounds[0]["feedback"][0]["native_replay"]
    assert candidates == [{"oracle": "conversion_out_of_range", "runtime_id": 99}]
    assert replay["goal_hit"] is False
    assert replay["distance"] == 0.0
    assert replay["best_distance_before"] == 1.0
    assert replay["target_progress"] is True
    assert campaign.llm_planning_summary["target_progress_classes"] == ["property"]


def test_revisions_receive_original_rejection_and_useful_seed_enters_corpus(tmp_path, monkeypatch):
    campaign = _campaign(tmp_path)
    prompts = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def complete(self, messages, **kwargs):
            prompts.append(json.loads(messages[1]["content"]))
            plan = _plan(2**40 if len(prompts) == 1 else 7,
                         f"round-{len(prompts)}")
            return SimpleNamespace(content=json.dumps({"contract_id": "contract",
                                                        "plans": [plan]}),
                                   usage={"total_tokens": 4}, cached=False)

    monkeypatch.setattr("fuzzer.pipeline.plan_batches.load_config",
                        lambda: SimpleNamespace(available=True))
    monkeypatch.setattr("fuzzer.pipeline.plan_batches.LlmClient", FakeClient)
    monkeypatch.setattr("fuzzer.pipeline.plan_batches.audit_probe_completeness",
                        lambda _: {"status": "INCOMPLETE", "risk_count": 2,
                                   "incomplete_count": 1, "platform_assumptions": [],
                                   "risks": [{"runtime_ids": [1],
                                              "status": "MISSING_IR_PROBE"}]})
    run_plan_batches(campaign)
    assert len(prompts) >= 2
    assert prompts[0]["tasks"][0]["probe_status"] == ["MISSING_IR_PROBE"]
    assert prompts[0]["probe_audit"]["incomplete_count"] == 1
    assert {form["op"] for form in prompts[0]["action_forms"]} == {
        "set", "pulse", "hold", "wait", "repeat"}
    feedback = prompts[1]["previous_feedback"][0]
    assert feedback["plan"]["actions"][0]["inputs"]["VALUE"] == 2**40
    assert "type domain" in feedback["reason"]
    seeds = list((tmp_path / "unified-corpus" / "seeds").glob("llm-plan-*.seed"))
    assert [seed.read_bytes() for seed in seeds] == [b"0.VALUE,DINT,0x07000000\n"]
    events = [json.loads(line) for line in
              (tmp_path / "metrics" / "events.jsonl").read_text().splitlines()]
    assert any(event["kind"] == "llm_plan_seed" for event in events)


def test_all_revisions_fail_explicitly_and_strict_mode_raises(tmp_path, monkeypatch):
    campaign = _campaign(tmp_path)
    campaign.config["llm_max_calls"] = 3

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def complete(self, messages, **kwargs):
            return SimpleNamespace(content=json.dumps({"contract_id": "contract",
                "plans": [_plan(2**40)]}), usage={"total_tokens": 1}, cached=False)

    monkeypatch.setattr("fuzzer.pipeline.plan_batches.load_config",
                        lambda: SimpleNamespace(available=True))
    monkeypatch.setattr("fuzzer.pipeline.plan_batches.LlmClient", FakeClient)
    run_plan_batches(campaign)
    events = [json.loads(line) for line in
              (tmp_path / "metrics" / "events.jsonl").read_text().splitlines()]
    assert any(event["kind"] == "llm_planning_failed" for event in events)
    campaign.config["llm_strict_planning"] = True
    with pytest.raises(RuntimeError, match="no native-valid"):
        run_plan_batches(campaign)


def test_valid_plan_without_native_gain_still_seeds_search(tmp_path, monkeypatch):
    campaign = _campaign(tmp_path)
    campaign.config["llm_max_calls"] = 1
    campaign._solver_task_distance = lambda task_id, case, observation: 5.0

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def complete(self, messages, **kwargs):
            return SimpleNamespace(content=json.dumps({"contract_id": "contract",
                "plans": [_plan(0)]}), usage={"total_tokens": 1}, cached=False)

    monkeypatch.setattr("fuzzer.pipeline.plan_batches.load_config",
                        lambda: SimpleNamespace(available=True))
    monkeypatch.setattr("fuzzer.pipeline.plan_batches.LlmClient", FakeClient)
    run_plan_batches(campaign)
    assert (tmp_path / "unified-corpus" / "seeds" / "llm-plan-0001.seed").exists()
    assert campaign.llm_planning_summary["native_valid_plans"] == 1
    assert campaign.llm_planning_summary["useful_plans"] == 0
    assert campaign._solver_seed_best_distance == {"risk-1": 5.0}
    events = [json.loads(line) for line in
              (tmp_path / "metrics" / "events.jsonl").read_text().splitlines()]
    rounds = [event for event in events if event["kind"] == "llm_plan_round"]
    assert rounds[0]["accepted"] == 1
    assert rounds[0]["feedback"][0]["reason"] == "native_valid_seed"


def test_coverage_only_task_uses_real_plan_and_native_replay(tmp_path, monkeypatch):
    campaign = _campaign(tmp_path)
    (campaign.bundle / "goal-tasks.json").write_text(json.dumps({
        "cycle_effects": {"mode": "single_cycle"},
        "tasks": [{"task_id": "cycle-1", "goal_class": "cycle", "goal": {}}],
    }), encoding="utf-8")
    campaign.config["llm_max_calls"] = 1
    calls = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def complete(self, messages, **kwargs):
            prompt = json.loads(messages[1]["content"])
            calls.append(prompt)
            plan = {**_plan(0), "task_id": "cycle-1", "evidence_refs":
                    prompt["tasks"][0]["evidence_refs"]}
            return SimpleNamespace(content=json.dumps({"contract_id": "contract",
                "plans": [plan]}), usage={"total_tokens": 1}, cached=False)

    monkeypatch.setattr("fuzzer.pipeline.plan_batches.load_config",
                        lambda: SimpleNamespace(available=True))
    monkeypatch.setattr("fuzzer.pipeline.plan_batches.LlmClient", FakeClient)
    run_plan_batches(campaign)
    assert len(calls) == 1
    assert campaign.llm_planning_summary["native_valid_plans"] == 1
    assert (tmp_path / "unified-corpus" / "seeds" / "llm-plan-0001.seed").exists()


def test_next_round_receives_native_replay_coverage_details(tmp_path, monkeypatch):
    campaign = _campaign(tmp_path)
    prompts = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def complete(self, messages, **kwargs):
            prompts.append(json.loads(messages[1]["content"]))
            return SimpleNamespace(content=json.dumps({"contract_id": "contract",
                "plans": [_plan(0 if len(prompts) == 1 else 7,
                                f"round-{len(prompts)}")]}),
                usage={"total_tokens": 1}, cached=False)

    monkeypatch.setattr("fuzzer.pipeline.plan_batches.load_config",
                        lambda: SimpleNamespace(available=True))
    monkeypatch.setattr("fuzzer.pipeline.plan_batches.LlmClient", FakeClient)
    run_plan_batches(campaign)
    assert prompts[1]["native_baseline"]["runtime_hits"] == [0]
    replay = prompts[1]["previous_feedback"][0]["native_replay"]
    assert replay["runtime_hits"] == [0]
    assert replay["new_runtime_hits"] == []
    assert replay["returncode"] == 0


@pytest.mark.parametrize("rounds,tokens,expected", [(5, 100, 5), (5, 2, 2)])
def test_revision_rounds_and_token_budget(tmp_path, monkeypatch, rounds, tokens, expected):
    campaign = _campaign(tmp_path)
    campaign.config.update(llm_max_calls=5, llm_plan_rounds=rounds,
                           llm_plan_token_budget=tokens)
    calls = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def complete(self, messages, **kwargs):
            calls.append(messages)
            return SimpleNamespace(content=json.dumps({"contract_id": "contract",
                "plans": [_plan(2**40, f"invalid-{len(calls)}")]}),
                usage={"total_tokens": 1}, cached=False)

    monkeypatch.setattr("fuzzer.pipeline.plan_batches.load_config",
                        lambda: SimpleNamespace(available=True))
    monkeypatch.setattr("fuzzer.pipeline.plan_batches.LlmClient", FakeClient)
    run_plan_batches(campaign)
    assert len(calls) == expected
    assert campaign.llm_planning_summary["rounds"] == expected
    assert campaign.llm_planning_summary["status"] == "failed"


def test_generic_novelty_does_not_stop_before_target_progress(tmp_path, monkeypatch):
    campaign = _campaign(tmp_path)
    campaign.config.update(llm_plan_batch_size=1, llm_plan_rounds=5)
    campaign._solver_task_distance = lambda _task, _case, observation: (
        0.0 if 1 in observation.hits else 1.0)
    calls = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def complete(self, messages, **kwargs):
            calls.append(messages)
            return SimpleNamespace(content=json.dumps({"contract_id": "contract",
                "plans": [_plan(7 if len(calls) == 1 else 1, f"plan-{len(calls)}")]}),
                usage={"total_tokens": 1}, cached=False)

    monkeypatch.setattr("fuzzer.pipeline.plan_batches.load_config",
                        lambda: SimpleNamespace(available=True))
    monkeypatch.setattr("fuzzer.pipeline.plan_batches.LlmClient", FakeClient)
    run_plan_batches(campaign)
    assert len(calls) == 2
    assert campaign.llm_planning_summary["useful_plans"] == 2
    assert campaign.llm_planning_summary["target_progress_plans"] == 1


def test_unconfigured_llm_has_failed_summary(tmp_path, monkeypatch):
    campaign = _campaign(tmp_path)
    monkeypatch.setattr("fuzzer.pipeline.plan_batches.load_config",
                        lambda: SimpleNamespace(available=False))
    run_plan_batches(campaign)
    assert campaign.llm_planning_summary["status"] == "failed"
    assert campaign.llm_planning_summary["reason"] == "not_configured"
