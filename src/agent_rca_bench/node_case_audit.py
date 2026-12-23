"""Post-hoc audit of the infrastructure-node cases: did a run see the faulty node's metrics?

The published transfer artifacts carry every tool input and a hash of every result,
but not the result rows, because RCA100 telemetry is not redistributed. Whether a
query returned the faulty node's metrics is therefore decided here from the private
run records, and each private result is accepted only when its canonical hash equals
the `result.sha256` already published for that call. The output carries derived
booleans, call ordinals, and those hashes; it carries no telemetry rows.
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from agent_rca_bench.greptimedb.server import write_json
from agent_rca_bench.transfer_protocol import sha256_file
from agent_rca_bench.transfer_release import canonical_sha256

ARTIFACT_TYPE = "agent-rca-v34-node-case-audit"
TREATMENTS = ("raw", "semantic_graph")

# Node-level metric names in the RCA100 replay. A call counts as seeing the faulty
# node's metrics only when its input names one of these and its rows carry the node.
NODE_METRIC = re.compile(
    r"node_(?:cpu|memory|disk)_usage_rate|node_(?:not_)?ready_status|node_pod_running"
    r"|cluster_failed_node"
)


def _node_pattern(node: str) -> re.Pattern[str]:
    # `10.0.1.5` must not match inside `10.0.1.55`.
    return re.compile(rf"(?<![\w.]){re.escape(node)}(?![\w.])")


def _run_key(item: Mapping[str, object]) -> tuple[str, str, str, int]:
    return (
        str(item["model"]),
        str(item["case_id"]),
        str(item["visibility"]),
        int(item["repetition"]),
    )


def _private_result_sha256(call: Mapping[str, object]) -> str | None:
    output = call.get("output")
    if not isinstance(output, Mapping):
        return None
    return canonical_sha256({key: output.get(key) for key in ("columns", "rows", "truncated")})


def _matches_public(public_calls: list, private_calls: list) -> bool:
    if len(public_calls) != len(private_calls):
        return False
    for public, private in zip(public_calls, private_calls, strict=True):
        result = public.get("result")
        if result is not None and result["sha256"] != _private_result_sha256(private):
            return False
    return True


def _faulty_node_metric_calls(
    public_calls: list, private_calls: list, node: str
) -> list[dict[str, object]]:
    pattern = _node_pattern(node)
    seen = []
    for public, private in zip(public_calls, private_calls, strict=True):
        if public.get("error") is True or public.get("result") is None:
            continue
        if not NODE_METRIC.search(json.dumps(public.get("input"), sort_keys=True)):
            continue
        rows = private["output"].get("rows")
        if pattern.search(json.dumps(rows, default=str)):
            seen.append(
                {
                    "ordinal": public["ordinal"],
                    "tool_name": public["tool_name"],
                    "result_sha256": public["result"]["sha256"],
                }
            )
    return seen


def build_audit(
    transfer_artifacts: list[tuple[str, str, Mapping[str, object]]],
    private_reports: list[Mapping[str, object]],
) -> dict[str, object]:
    """`transfer_artifacts` holds (repository path, file sha256, parsed artifact)."""
    sources = {}
    runs = {}
    for _, _, artifact in transfer_artifacts:
        for source in artifact["sources"]:
            if source.get("causal_scope") == "infrastructure_node":
                sources[source["opaque_case_id"]] = source
        for item in artifact["runs"]:
            if item["visibility"] in TREATMENTS and item["case_id"] in sources:
                key = _run_key(item)
                if key in runs:
                    raise ValueError(f"duplicate public run: {key}")
                runs[key] = item
    if not runs:
        raise ValueError("no infrastructure-node Raw or Graph runs in the transfer artifacts")

    candidates: dict[tuple[str, str, str, int], list[list]] = {key: [] for key in runs}
    for report in private_reports:
        for item in report.get("runs", []):
            try:
                key = _run_key(item)
            except (KeyError, TypeError, ValueError):
                continue
            if key in candidates:
                candidates[key].append(item["run"]["tool_calls"])

    observations = []
    for key in sorted(runs):
        model, case_id, treatment, repetition = key
        public_run = runs[key]["run"]
        public_calls = public_run["tool_calls"]
        # A cell retried during recovery appears in more than one private report;
        # the hashes pick the attempt that was published.
        matched = [calls for calls in candidates[key] if _matches_public(public_calls, calls)]
        if not matched:
            raise ValueError(f"no private record matches the published result hashes: {key}")
        node = sources[case_id]["causal_component"]
        seen = _faulty_node_metric_calls(public_calls, matched[0], node)
        diagnosis = public_run["diagnosis"]
        evaluation = public_run["evaluation"]
        observations.append(
            {
                "model": model,
                "case_id": case_id,
                "treatment": treatment,
                "repetition": repetition,
                "faulty_node": node,
                "saw_faulty_node_metrics": bool(seen),
                "faulty_node_metric_calls": seen,
                "diagnosis": {
                    field: diagnosis.get(field)
                    for field in (
                        "causal_component",
                        "causal_scope",
                        "fault_category",
                        "mechanism_code",
                    )
                },
                "diagnosis_correct": evaluation["diagnosis_correct"] is True,
                "failure_reasons": list(evaluation.get("failure_reasons") or []),
            }
        )

    return {
        "artifact_type": ARTIFACT_TYPE,
        "role": (
            "post-hoc descriptive analysis made after the measurement; not an endpoint, "
            "not part of eligibility, and not an input to scoring or case selection"
        ),
        "definitions": {
            "population": "Raw and Graph runs on cases whose causal_scope is infrastructure_node",
            "faulty_node": "sources[].causal_component in the bound transfer artifact",
            "saw_faulty_node_metrics": (
                "at least one successful call whose input names a metric matching "
                f"`{NODE_METRIC.pattern}` and whose returned rows contain the faulty node "
                "identifier as a whole token"
            ),
            "pair": "the Raw and Graph runs with the same model, case, and repetition",
            "verification": (
                "each call listed in faulty_node_metric_calls has the same ordinal and "
                "result_sha256 as the bound transfer artifact; replaying the source case and "
                "rerunning the published tool input reproduces that hash"
            ),
        },
        "bindings": {
            "transfer_artifacts": [
                {"path": path, "sha256": sha256} for path, sha256, _ in transfer_artifacts
            ]
        },
        "data_boundary": {
            "included": [
                "call ordinals, tool names, and published result hashes",
                "structured diagnosis fields and scorer outcomes already in the transfer artifacts",
                "derived booleans and counts",
            ],
            "excluded": [
                "telemetry rows and result values",
                "provider responses, reasoning text, and diagnosis explanations",
                "local paths and private record locations",
            ],
        },
        "license": {
            "artifact_schema_and_derived_aggregates": "Apache-2.0",
            "source_datasets": {
                "rca100": (
                    "RCA100 v1.1: CC BY-NC-SA 4.0; telemetry rows are not redistributed and "
                    "the dataset paper arXiv:2606.29193 must be attributed with derived facts"
                )
            },
        },
        "summary": _summary(observations),
        "observations": observations,
    }


def _summary(observations: list[dict[str, object]]) -> dict[str, object]:
    by_treatment = {}
    for treatment in TREATMENTS:
        rows = [item for item in observations if item["treatment"] == treatment]
        saw = [item for item in rows if item["saw_faulty_node_metrics"]]
        by_treatment[treatment] = {
            "runs": len(rows),
            "correct": sum(item["diagnosis_correct"] for item in rows),
            "saw_faulty_node_metrics": len(saw),
            "correct_among_saw": sum(item["diagnosis_correct"] for item in saw),
            "faulty_node_diagnosed_among_saw": sum(
                item["diagnosis"]["causal_component"] == item["faulty_node"] for item in saw
            ),
        }

    index = {
        (item["model"], item["case_id"], item["repetition"], item["treatment"]): item
        for item in observations
    }
    groups: dict[str, Counter[str]] = {
        name: Counter() for name in ("both_saw", "raw_only_saw", "graph_only_saw", "neither_saw")
    }
    for (model, case_id, repetition, treatment), raw in sorted(index.items()):
        if treatment != "raw":
            continue
        graph = index.get((model, case_id, repetition, "semantic_graph"))
        if graph is None:
            raise ValueError(f"Raw run has no Graph pair: {(model, case_id, repetition)}")
        name = {
            (True, True): "both_saw",
            (True, False): "raw_only_saw",
            (False, True): "graph_only_saw",
            (False, False): "neither_saw",
        }[(raw["saw_faulty_node_metrics"], graph["saw_faulty_node_metrics"])]
        r, g = raw["diagnosis_correct"], graph["diagnosis_correct"]
        group = groups[name]
        group["pairs"] += 1
        group["raw_correct"] += r
        group["graph_correct"] += g
        group["both_correct"] += r and g
        group["neither_correct"] += not r and not g
        group["raw_only_correct"] += r and not g
        group["graph_only_correct"] += g and not r
    keys = (
        "pairs",
        "raw_correct",
        "graph_correct",
        "both_correct",
        "neither_correct",
        "raw_only_correct",
        "graph_only_correct",
    )
    return {
        "by_treatment": by_treatment,
        "pairs": {name: {key: group[key] for key in keys} for name, group in groups.items()},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transfer-artifact", type=Path, action="append", required=True)
    parser.add_argument("--private-report", type=Path, action="append", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    root = Path.cwd()
    artifacts = [
        (
            path.resolve().relative_to(root).as_posix(),
            sha256_file(path),
            json.loads(path.read_text()),
        )
        for path in args.transfer_artifact
    ]
    private = [json.loads(path.read_text()) for path in args.private_report]
    write_json(args.output, build_audit(artifacts, private))


if __name__ == "__main__":
    main()
