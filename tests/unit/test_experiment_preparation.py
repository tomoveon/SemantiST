"""Checks for the shared preparation used by SemantiST experiment groups."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fuzzer.experiments import artifacts


def test_shared_build_explicitly_disables_symbolic_compile(tmp_path, monkeypatch):
    target = {"id": "sample", "function": "SAMPLE", "st_file": "sample.st"}
    monkeypatch.setattr(artifacts, "build_input_stats", lambda _target: {})

    def fake_run(command, **kwargs):
        assert "--no-symbolic" in command
        assert kwargs["env"]["SEMANTIST_SYMBOLIC"] == "0"
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(artifacts.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="build failed"):
        artifacts.prepare_build(tmp_path, target)


def test_plan_preparation_uses_llm_seeds_without_symbolic_execution(tmp_path, monkeypatch):
    target = {"id": "sample", "function": "SAMPLE", "st_file": "sample.st"}
    build = artifacts.build_path(tmp_path, target["id"])
    (build / "template" / "bundle").mkdir(parents=True)
    (build / "build.json").write_text("{}\n", encoding="utf-8")
    (build / "build").mkdir()
    (build / "build" / "fuzz_target").write_text("binary", encoding="utf-8")
    artifacts.write_json(build / "template" / "bundle" / "execution-contract.json",
                         {"contract_id": "sample-contract"})
    monkeypatch.setattr(artifacts, "validate_build_inputs", lambda *_args: None)
    monkeypatch.setattr(artifacts, "load_config",
                        lambda: SimpleNamespace(available=True, model="test-model"))
    monkeypatch.setattr(artifacts, "synthesize_oracle",
                        lambda *_args: {"properties": []})
    monkeypatch.setattr(artifacts, "_seal_tree", lambda *_args: None)

    class FakeCampaign:
        def __init__(self, run_dir: Path, _bundle: Path, _binary: Path, **kwargs):
            self.run_dir = run_dir
            self.config = kwargs["config"]
            assert self.config["ablations"] == {"llm": True, "no_symbolic": True}
            self.metrics = SimpleNamespace(summary=lambda: {"llm_calls": 1, "llm_tokens": 42},
                                           write_summary=lambda: None)
            self.llm_planning_summary = {"status": "useful", "native_valid_plans": 1}
            self.confirmed = []

        def run_symbolic_startup(self):
            raise AssertionError("preparation must not launch KLEE")

        def _run_confirmation(self):
            pass

        def _write_report(self):
            pass

    def fake_plan(campaign):
        seeds = campaign.run_dir / "unified-corpus" / "seeds"
        seeds.mkdir(parents=True, exist_ok=True)
        (seeds / "llm-plan-0001.seed").write_text("0.X,INT,1\n", encoding="utf-8")

    monkeypatch.setattr(artifacts, "Campaign", FakeCampaign)
    monkeypatch.setattr(artifacts, "run_plan_batches", fake_plan)

    plan = artifacts.prepare_plan(tmp_path, target)
    document = json.loads((plan / "plan.json").read_text(encoding="utf-8"))
    assert document["seed_files"] == ["llm-plan-0001.seed"]
    assert "offline_solver_seconds" not in document
    assert "offline_solver_results" not in document
    assert not (plan / "solver").exists()
