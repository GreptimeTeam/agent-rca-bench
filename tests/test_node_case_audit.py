import pytest

from agent_rca_bench.node_case_audit import build_audit
from agent_rca_bench.transfer_release import canonical_sha256

NODE = "cn-hongkong.10.0.1.5"
SCAN = {"query": "SELECT entity_name, greptime_value FROM node_cpu_usage_rate"}


def _output(columns, rows):
    return {"columns": columns, "rows": rows, "truncated": False}


def _values(rows):
    return _output(["entity_name", "greptime_value"], rows)


def _run(treatment, query, output, correct, repetition=0):
    call = {
        "ordinal": 1,
        "tool_name": "execute_sql",
        "input": query,
        "error": False,
        "result": {"sha256": canonical_sha256(output)},
    }
    return {
        "model": "m",
        "case_id": "case-1",
        "visibility": treatment,
        "repetition": repetition,
        "run": {
            "tool_calls": [call],
            "diagnosis": {"causal_component": NODE},
            "evaluation": {"diagnosis_correct": correct, "failure_reasons": []},
        },
    }


def _private(treatment, query, output, repetition=0):
    run = {"model": "m", "case_id": "case-1", "visibility": treatment, "repetition": repetition}
    return {**run, "run": {"tool_calls": [{"input": query, "output": output}]}}


def _audit(public_runs, private_runs):
    source = {
        "opaque_case_id": "case-1",
        "causal_scope": "infrastructure_node",
        "causal_component": NODE,
    }
    artifact = {"sources": [source], "runs": public_runs}
    return build_audit([("transfer.json", "0" * 64, artifact)], [{"runs": private_runs}])


def _retrieved(audit):
    return {
        (item["treatment"], item["repetition"]): item["retrieved_faulty_node_metrics"]
        for item in audit["observations"]
    }


def test_published_attempt_is_selected_by_hash_and_node_matches_whole_token():
    """A recovery retry leaves two private attempts for one cell. Reading the wrong
    one would credit a run with rows it never saw; a substring match would credit
    `10.0.1.5` with rows about `10.0.1.55`."""
    raw_published = _values([[NODE, 99.0]])
    graph_published = _values([["cn-hongkong.10.0.1.55", 99.0]])
    public = [
        _run("raw", SCAN, raw_published, True),
        _run("semantic_graph", SCAN, graph_published, False),
    ]
    private = [
        _private("raw", SCAN, _values([["other", 1.0]])),
        _private("raw", SCAN, raw_published),
        _private("semantic_graph", SCAN, graph_published),
    ]

    audit = _audit(public, private)

    assert _retrieved(audit) == {("raw", 0): True, ("semantic_graph", 0): False}
    assert audit["summary"]["pairs"]["raw_only_retrieved"]["raw_only_correct"] == 1


def test_identifier_lookups_do_not_count_and_node_filtered_values_do():
    """`SELECT DISTINCT entity_name` names the node without returning any of its
    metrics, while a query filtered to the node returns its values without naming it.
    Matching on the node name alone gets both wrong."""
    lookup = {"query": "SELECT DISTINCT entity_name FROM node_cpu_usage_rate"}
    lookup_output = _output(["entity_name"], [[NODE], ["cn-hongkong.10.0.1.6"]])
    filtered = {
        "query": f"SELECT greptime_timestamp, greptime_value FROM node_cpu_usage_rate "
        f"WHERE entity_name='{NODE}'"
    }
    filtered_output = _output(["greptime_timestamp", "greptime_value"], [[1, 99.0]])
    public = [
        _run("raw", lookup, lookup_output, False, 0),
        _run("semantic_graph", filtered, filtered_output, False, 0),
    ]
    private = [
        _private("raw", lookup, lookup_output, 0),
        _private("semantic_graph", filtered, filtered_output, 0),
    ]

    assert _retrieved(_audit(public, private)) == {
        ("raw", 0): False,
        ("semantic_graph", 0): True,
    }


def test_run_without_a_hash_matching_private_record_is_rejected():
    """Without the hash check the audit could describe rows that were never published."""
    published = _values([[NODE, 99.0]])
    public = [_run("raw", SCAN, published, True), _run("semantic_graph", SCAN, published, True)]
    private = [
        _private("raw", SCAN, _values([[NODE, 1.0]])),
        _private("semantic_graph", SCAN, published),
    ]

    with pytest.raises(ValueError, match="no private record matches"):
        _audit(public, private)


def test_graph_run_without_a_raw_pair_is_rejected():
    """An unpaired Graph run would count in the per-arm totals but vanish from the
    pair table, so the two would describe different populations."""
    published = _values([[NODE, 99.0]])
    public = [_run("semantic_graph", SCAN, published, True)]
    private = [_private("semantic_graph", SCAN, published)]

    with pytest.raises(ValueError, match="without a Raw/Graph pair"):
        _audit(public, private)


def test_multi_node_filter_does_not_count_rows_of_another_node():
    """`entity_name IN (faulty, other)` names the faulty node in the query, but when the
    rows it returns all belong to the other node the run never saw the faulty one."""
    query = {
        "query": f"SELECT entity_name, greptime_value FROM node_pod_running_count "
        f"WHERE entity_name IN ('{NODE}', 'cn-hongkong.10.0.1.6')"
    }
    output = _values([["cn-hongkong.10.0.1.6", 3.0]])
    public = [_run("raw", query, output, False), _run("semantic_graph", query, output, False)]
    private = [_private("raw", query, output), _private("semantic_graph", query, output)]

    assert _retrieved(_audit(public, private)) == {
        ("raw", 0): False,
        ("semantic_graph", 0): False,
    }
