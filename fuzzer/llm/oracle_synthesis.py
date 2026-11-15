"""Infer target output checks from retrieved manuals before test planning."""

from __future__ import annotations

import json
import re
from pathlib import Path

from compiler.harness.abi import load_target_abi
from compiler.harness.oracle import OracleRejected, validate_document
from fuzzer.llm.client import LlmClient
from fuzzer.llm.config import load_config
from fuzzer.llm.retrieval import retrieve_manual


ORACLE_SYSTEM_MESSAGE = """You infer observable functional requirements for one
IEC 61131-3 Structured Text target. Return only a JSON object with
schema_version='semantist.generated-oracle/1' and properties (zero to three).
Use the cited manual excerpts, target comments, ABI, and source. Never assume
that integer wrap alone is a defect. An output requirement needs an independent
functional rationale. If evidence is insufficient, return properties=[].
When the manual specifies how a persistent output changes across scans, give
priority to a property for that transition using previous_input or
previous_output. A rule that tests only reset, startup or a degenerate input
must not displace an expressible, evidence-backed transition rule. Do not invent
a transition requirement for targets whose evidence does not support one.

Each property has exactly id, precision ('exact' or 'estimated'), evidence_refs,
when, and must. Cite only evidence IDs supplied in the request. Exact means
explicitly documented or a necessary consequence under the stated when guard;
estimated means a plausible but incompletely specified behavior. Use short,
stable ASCII ids. The when guard states every precondition; do not declare a
test invalid merely because the observed output differs from source code.
For a cyclic counter, "wraps/restarts at the lower bound" does not mean the
output equals that bound after every overshoot: a step larger than one retains
its residual progress. Likewise, an undershoot need not land exactly on the
upper bound. Require an exact one-step crossing in when before asserting an
equality to either endpoint; otherwise prefer an output-range invariant or a
fully specified modular relation. For example, X=4, D=3, M=5 wraps to 1,
not 0, in a counter spanning 0..5.
For stateful or timed outputs, do not label a same-scan response exact unless
the cited evidence covers startup and input transitions. If a required warmup
or elapsed-time condition cannot be expressed in when, mark the rule estimated.
Include a top-level planning_hints object with one entry for every property.
Each entry has short intent, valid_input_range and state_setup strings grounded
in the cited evidence. If properties is empty, use planning_hints={}. These
hints guide later test planning but are never compiled into the checker; when
and must remain the only executable rule.

Expressions are JSON trees: {"const": number-or-bool},
{"const": number, "unit": "seconds|milliseconds|nanoseconds"} for temporal values,
{"field": "ABI_NAME", "at": "input|output|previous_input|previous_output"},
or {"op": "and|or|not|eq|ne|lt|le|gt|ge|add|sub|mul|min|max|abs|between|finite",
"args": [...]}. and/or and arithmetic/comparisons take two args; not, abs,
finite take one; between takes value, lower, upper. Previous observations refer
to the preceding PLC scan in the same cold testcase. The monitor automatically
requires a previous scan when one is referenced. Current input means caller
input before the target executes; output means the value after its scan.
Use only scalar ABI fields shown in the request; function returns are named
__RESULT. Avoid exact equality for rounded floating-point calculations.
TIME, DATE, DATE_AND_TIME and their long or abbreviated variants use signed
nanoseconds in the native ABI. DATE and DATE_AND_TIME count from the Unix epoch.
Every non-boolean constant compared with a temporal field must state its unit;
the fixed checker converts it to nanoseconds. For example, a documented date
whose Unix timestamp is 1169424000 seconds uses
{"const":1169424000,"unit":"seconds"}, never {"const":1169424000}.
Numeric eq/ne treat two NaNs as the same observed value; use finite to require
a non-NaN output.

Example for a documented moving-average block with X, N, RST and Y: when is
the conjunction of previous RST=true, current RST=false, current N>0, and
current N=previous N; must is Y between min(previous X,current X) and
max(previous X,current X). This is only an example of the JSON expression
shape; do not copy it for unrelated targets."""


def _helper_evidence(target: dict, build: Path, source: str) -> list[dict]:
    model_path = build / "template" / "stg" / "stg-model.json"
    if not model_path.is_file() or not target.get("st_file"):
        return []
    model = json.loads(model_path.read_text(encoding="utf-8"))
    callees: set[str] = set()

    def visit(node: object) -> None:
        if isinstance(node, dict):
            if isinstance(node.get("callee"), str):
                callees.add(node["callee"])
            for child in node.values():
                visit(child)
        elif isinstance(node, list):
            for child in node:
                visit(child)

    visit(model)
    source_dir = (Path(__file__).resolve().parents[2] / target["st_file"]).parent.parent
    evidence = []
    for name in sorted(callees):
        if not re.search(rf"\b{re.escape(name)}\s*\(", source, re.IGNORECASE):
            continue
        helper = source_dir / f"{target['suite']}_{name.lower()}" / "target.st"
        if not helper.is_file():
            continue
        text = helper.read_text(encoding="utf-8", errors="replace")
        evidence.append({"id": f"helper:{name}", "source": str(helper),
                         "text": text[:2500], "truncated": len(text) > 2500})
        if len(evidence) == 3:
            break
    return evidence


def _planning_hints(document: dict, property_ids: set[str]) -> dict[str, dict[str, str]]:
    hints = document.get("planning_hints")
    if not isinstance(hints, dict):
        return {}
    result = {}
    for identifier, hint in hints.items():
        if identifier not in property_ids or not isinstance(hint, dict):
            continue
        fields = {key: hint[key].strip()[:320] for key in
                  ("intent", "valid_input_range", "state_setup")
                  if isinstance(hint.get(key), str) and hint[key].strip()}
        if fields:
            result[identifier] = fields
    return result


def synthesize_oracle(root: Path, target: dict, build: Path, staging: Path) -> dict:
    abi_path = build / "template" / "bundle" / "abi.json"
    abi_json = json.loads(abi_path.read_text(encoding="utf-8"))
    abi = load_target_abi(build / "template" / "stg" / "stg-model.json",
                          build / "build" / "target.ll", target["function"])
    source_path = build / "source" / "target.st"
    source = source_path.read_text(encoding="utf-8", errors="replace")
    retrieved = retrieve_manual(root, target["suite"], target["function"])
    evidence = [{"id": f"manual:{item['source']}:p{item['page']}", **item}
                for item in retrieved]
    evidence.append({"id": "source:target.st", "source": "target.st",
                     "text": source[:15000], "truncated": len(source) > 15000})
    evidence.extend(_helper_evidence(target, build, source))
    request = {
        "function": target["function"], "suite": target["suite"],
        "abi": {key: abi_json.get(key) for key in ("target", "frame_fields", "outputs", "return")},
        "evidence": evidence,
    }
    config = load_config()
    client = LlmClient(config, cache_dirs=[staging / "llm" / "oracle-cache"], max_calls=2)
    messages = [
        {"role": "system", "content": ORACLE_SYSTEM_MESSAGE},
        {"role": "user", "content": json.dumps(request, sort_keys=True)},
    ]
    attempts = []
    document = {"schema_version": "semantist.generated-oracle/1", "properties": []}
    properties = []
    status = "rejected"
    allowed_refs = {item["id"] for item in evidence}
    for attempt in range(2):
        response = client.complete(messages)
        record = {"content": response.content, "tokens": response.usage.get("total_tokens", 0),
                  "model": response.model}
        attempts.append(record)
        try:
            candidate = json.loads(response.content.strip())
            candidate_properties = validate_document(abi, candidate)
            if any(reference not in allowed_refs for spec in candidate_properties
                   for reference in spec["evidence_refs"]):
                raise OracleRejected("generated property cites evidence not supplied to the model")
        except (json.JSONDecodeError, OracleRejected) as error:
            record["rejection"] = str(error)
            messages += [{"role": "assistant", "content": response.content},
                         {"role": "user", "content":
                          f"The oracle was rejected: {error}. Return a corrected JSON object. "
                          "Use properties=[] if no supported requirement can be expressed."}]
            continue
        if properties and candidate_properties != properties:
            record["rejection"] = "hint correction changed accepted properties"
            continue
        document, properties = candidate, candidate_properties
        document["planning_hints"] = _planning_hints(
            candidate, {spec["id"] for spec in candidate_properties})
        status = "generated" if properties else "empty"
        missing_hints = [spec["id"] for spec in properties
                         if set(document["planning_hints"].get(spec["id"], {})) !=
                         {"intent", "valid_input_range", "state_setup"}]
        if missing_hints and attempt == 0:
            record["planning_hint_feedback"] = missing_hints
            messages += [{"role": "assistant", "content": response.content},
                         {"role": "user", "content":
                          "Keep properties exactly as accepted. Add complete planning_hints "
                          "with intent, valid_input_range and state_setup for: "
                          + ", ".join(missing_hints) + ". Return the full JSON object."}]
            continue
        break
    raw_path = staging / "llm" / "oracle-responses.json"
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    raw_path.write_text(json.dumps(attempts, indent=2) + "\n", encoding="utf-8")
    output = staging / "generated-oracle.json"
    output.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (staging / "llm" / "oracle-evidence.json").write_text(
        json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    return {"properties": len(properties), "calls": len(attempts), "status": status,
            "rejections": [item["rejection"] for item in attempts if "rejection" in item],
            "tokens": sum(item["tokens"] or 0 for item in attempts),
            "model": attempts[-1]["model"],
            "evidence_refs": sorted({reference for spec in properties
                                     for reference in spec["evidence_refs"]})}
