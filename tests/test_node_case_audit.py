import pytest

from agent_rca_bench.node_case_audit import build_audit
from agent_rca_bench.transfer_release import canonical_sha256

NODE = "cn-hongkong.10.0.1.5"
QUERY = {"query": "SELECT * FROM node_cpu_usage_rate"}


def _output(rows):
    return {"columns": ["node", "value"], "rows": rows, "truncated": False}


def _public_call(output):
    return {
        "ordinal": 1,
        "tool_name": "execute_sql",
        "input": QUERY,
        "error": False,
        "result": {"sha256": canonical_sha256(output)},
    }


def _run(treatment, output, correct):
    return {
        "model": "m",
        "case_id": "case-1",
        "visibility": treatment,
        "repetition": 0,
        "run": {
            "tool_calls": [_public_call(output)],
            "diagnosis": {"causal_component": NODE},
            "evaluation": {"diagnosis_correct": correct, "failure_reasons": []},
        },
    }


def _private(treatment, output):
    run = {"model": "m", "case_id": "case-1", "visibility": treatment, "repetition": 0}
    return {**run, "run": {"tool_calls": [{"input": QUERY, "output": output}]}}


def _artifact(raw_output, graph_output):
    source = {
        "opaque_case_id": "case-1",
        "causal_scope": "infrastructure_node",
        "causal_component": NODE,
    }
    runs = [_run("raw", raw_output, True), _run("semantic_graph", graph_output, False)]
    return [("transfer.json", "0" * 64, {"sources": [source], "runs": runs})]


def test_published_attempt_is_selected_by_hash_and_node_matches_whole_token():
    """A recovery retry leaves two private attempts for one cell. Reading the wrong
    one would credit a run with rows it never saw; a substring match would credit
    `10.0.1.5` with rows about `10.0.1.55`."""
    raw_published = _output([[NODE, 99.0]])
    raw_stale = _output([["other", 1.0]])
    graph_published = _output([["cn-hongkong.10.0.1.55", 99.0]])
    private = {
        "runs": [
            _private("raw", raw_stale),
            _private("raw", raw_published),
            _private("semantic_graph", graph_published),
        ]
    }

    audit = build_audit(_artifact(raw_published, graph_published), [private])

    seen = {item["treatment"]: item["saw_faulty_node_metrics"] for item in audit["observations"]}
    assert seen == {"raw": True, "semantic_graph": False}
    assert audit["summary"]["pairs"]["raw_only_saw"]["raw_only_correct"] == 1


def test_run_without_a_hash_matching_private_record_is_rejected():
    """Without the hash check the audit could describe rows that were never published."""
    published = _output([[NODE, 99.0]])
    private = {
        "runs": [
            _private("raw", _output([[NODE, 1.0]])),
            _private("semantic_graph", published),
        ]
    }

    with pytest.raises(ValueError, match="no private record matches"):
        build_audit(_artifact(published, published), [private])
