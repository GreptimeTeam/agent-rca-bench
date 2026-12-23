"""Post-hoc audit of the infrastructure-node cases: did a run retrieve the faulty node's metrics?

The published transfer artifacts carry every tool input and a hash of every result,
but not the result rows, because RCA100 telemetry is not redistributed. Whether a
query returned metric values for the faulty node is therefore decided here from the
private run records, and each private result is accepted only when its canonical hash
equals the `result.sha256` already published for that call. The output carries derived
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

NODE_METRIC = re.compile(
    r"node_(?:cpu|memory|disk)_usage_rate|node_(?:not_)?ready_status|node_pod_running"
    r"|cluster_failed_node"
)


# RCA100 node metrics identify the node in `entity_name`; PromQL results carry it in
# the `labels` map.
NODE_IDENTIFIER_COLUMNS = frozenset({"entity_name", "labels"})


def _node_pattern(node: str) -> re.Pattern[str]:
    # `10.0.1.5` must not match inside `10.0.1.55`.
    return re.compile(rf"(?<![\w.]){re.escape(node)}(?![\w.])")


def _carries_value(column: str, cell: object) -> bool:
    # Metric values reach the agent as floats from SQL and as numeric strings in the
    # PromQL `value` column. Integers are left out: here they are timestamps, time
    # buckets, and row counts, none of which is a measurement of the node.
    if isinstance(cell, float):
        return True
    if column == "value" and isinstance(cell, str):
        try:
            float(cell)
        except ValueError:
            return False
        return True
    return False


def _returns_node_values(
    query_input: object, columns: list, rows: list, node: re.Pattern[str]
) -> bool:
    """Whether a result carries a measured value that belongs to the faulty node.

    A value belongs to the node when its row names the node. Only a result that
    projects no node identifier falls back to the query: there a filter on the node
    is what ties the values to it. Rows that name the node without a value -
    `SELECT DISTINCT entity_name` - are identifier lookups.
    """
    valued = [row for row in rows if any(map(_carries_value, columns, row))]
    if any(node.search(json.dumps(row, default=str)) for row in valued):
        return True
    # With the identifier projected, `entity_name IN (faulty, other)` returning only
    # the other node's rows must not count for the faulty one.
    return (
        bool(valued)
        and NODE_IDENTIFIER_COLUMNS.isdisjoint(columns)
        and bool(node.search(json.dumps(query_input, sort_keys=True)))
    )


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
        query_input = public.get("input")
        if not NODE_METRIC.search(json.dumps(query_input, sort_keys=True)):
            continue
        output = private["output"]
        if _returns_node_values(query_input, output["columns"], output["rows"], pattern):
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
                "retrieved_faulty_node_metrics": bool(seen),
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
            "retrieved_faulty_node_metrics": (
                "at least one successful call whose input names a metric matching "
                f"`{NODE_METRIC.pattern}` and whose result carries a measured value (a float, "
                "or a numeric PromQL value) for the faulty node: in a row that names the node "
                "as a whole token, or, when the result projects no node identifier, in a "
                "result whose query names the node; results that return only identifiers, "
                "timestamps, or row counts do not count"
            ),
            "pair": "the Raw and Graph runs with the same model, case, and repetition",
            "verification": (
                "each call listed in faulty_node_metric_calls has the same ordinal and "
                "result_sha256 as the bound transfer artifact, and the private result it was "
                "classified from hashes to that value"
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
        retrieved = [item for item in rows if item["retrieved_faulty_node_metrics"]]
        by_treatment[treatment] = {
            "runs": len(rows),
            "correct": sum(item["diagnosis_correct"] for item in rows),
            "retrieved_faulty_node_metrics": len(retrieved),
            "correct_among_retrieved": sum(item["diagnosis_correct"] for item in retrieved),
            "faulty_node_diagnosed_among_retrieved": sum(
                item["diagnosis"]["causal_component"] == item["faulty_node"] for item in retrieved
            ),
        }

    index = {
        (item["model"], item["case_id"], item["repetition"], item["treatment"]): item
        for item in observations
    }
    pair_keys = {
        treatment: {key[:3] for key in index if key[3] == treatment} for treatment in TREATMENTS
    }
    if pair_keys["raw"] != pair_keys["semantic_graph"]:
        unpaired = sorted(pair_keys["raw"] ^ pair_keys["semantic_graph"])
        raise ValueError(f"runs without a Raw/Graph pair: {unpaired}")
    groups: dict[str, Counter[str]] = {
        name: Counter()
        for name in ("both_retrieved", "raw_only_retrieved", "graph_only_retrieved", "neither")
    }
    for model, case_id, repetition in sorted(pair_keys["raw"]):
        raw = index[(model, case_id, repetition, "raw")]
        graph = index[(model, case_id, repetition, "semantic_graph")]
        name = {
            (True, True): "both_retrieved",
            (True, False): "raw_only_retrieved",
            (False, True): "graph_only_retrieved",
            (False, False): "neither",
        }[(raw["retrieved_faulty_node_metrics"], graph["retrieved_faulty_node_metrics"])]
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
