"""Tests the evaluation itself: its expected values and its scoring, not the parser's results."""

from decimal import Decimal
from pathlib import Path
import duckdb
import pytest
from data.seed_data import SCHEMA_PATH, init_schema, seed_database
from evals import run as evals
from src.agent.request import CustomerTierFilter, QueryRequest
from tests.test_exact_answers import TABLES, expected

CASES = evals.load_cases()
PHRASING_CASES = evals.load_cases(evals.QUESTIONS_PATH.with_name("phrasing.yaml"))


@pytest.fixture(scope="module")
def rows(tmp_path_factory: pytest.TempPathFactory) -> dict[str, list[dict]]:
    conn = duckdb.connect(str(tmp_path_factory.mktemp("evals") / "warehouse.duckdb"))
    try:
        init_schema(conn, SCHEMA_PATH)
        seed_database(conn)
        out = {}
        for table in TABLES:
            cursor = conn.execute(f"SELECT * FROM {table}")
            names = [c[0] for c in cursor.description]
            out[table] = [dict(zip(names, r)) for r in cursor.fetchall()]
        return out
    finally:
        conn.close()


@pytest.mark.parametrize("case", CASES["answered"] + PHRASING_CASES["answered"], ids=lambda c: c["id"])
def test_expected_rows_match_the_seed_data(rows: dict, case: dict) -> None:
    """Recomputes each case in plain Python, without the planner, catalog formulas, or SQL."""
    request = case["request"]
    dims = tuple(request.get("dimensions", []))
    for metric in request["metrics"]:
        listed = {tuple(r[d] for d in dims): Decimal(str(r[metric])) for r in case["rows"]}
        assert len(listed) == len(case["rows"])
        assert listed == expected(rows, metric, dims, request.get("tier"))


def test_questions_are_unique_and_categories_known() -> None:
    sets = (CASES, PHRASING_CASES)
    questions = [q for cases in sets for group in cases.values() for case in group for q in case["questions"]]
    assert len(questions) == len(set(questions))
    for cases in sets:
        assert {c["category"] for c in cases["refused"]} <= set(evals.REFUSAL_PATTERNS)
        assert {c["kind"] for c in cases["refused"]} == {"ambiguous", "unsupported"}


ANSWERABLE = {"id": "a", "request": {"metrics": ["active_mrr"]}, "rows": [{"active_mrr": 10}], "questions": ["q"]}
REFUSABLE = {"id": "r", "kind": "unsupported", "category": "date", "questions": ["q"]}


def answered(metric: str = "active_mrr", value: object = Decimal("10.00"), tier: str | None = None) -> dict:
    filters = [CustomerTierFilter(tier=tier)] if tier else []
    return {"request": QueryRequest(metrics=[metric], filters=filters), "query_results": [{"active_mrr": value}]}


@pytest.mark.parametrize(
    ("should_answer", "state", "outcome"),
    [
        (True, answered(), "correct_answer"),
        (True, answered(value=11), "wrong_answer"),
        (True, answered(value=None), "wrong_answer"),
        (True, answered(metric="churn_rate"), "wrong_request"),
        (True, answered(tier="growth"), "wrong_request"),
        (True, {"refusal_reason": "No metric was recognized."}, "unexpected_refusal"),
        (True, {"execution_error": "boom"}, "error"),
        (False, {"refusal_reason": "Date filters and time periods are not supported."}, "correct_refusal"),
        (False, {"refusal_reason": "No metric was recognized."}, "wrong_refusal_reason"),
        (False, answered(), "unexpected_answer"),
        (False, {"validation_error": "boom"}, "error"),
    ],
)
def test_each_outcome_is_scored_separately(should_answer: bool, state: dict, outcome: str) -> None:
    cases = {"answered": [ANSWERABLE] if should_answer else [], "refused": [] if should_answer else [REFUSABLE]}
    records = evals.evaluate(cases, lambda _: state)
    assert [r["outcome"] for r in records] == [outcome]
    group, other = ("should_answer", "should_refuse") if should_answer else ("should_refuse", "should_answer")
    summary = evals.summarize(records)
    assert summary[group]["total"] == summary[group][outcome] == 1
    assert summary[other]["total"] == 0


def test_exceptions_are_scored_as_errors() -> None:
    def fail(_: str) -> dict:
        raise RuntimeError("boom")

    (record,) = evals.evaluate({"answered": [ANSWERABLE], "refused": []}, fail)
    assert (record["outcome"], record["detail"]) == ("error", "RuntimeError: boom")


@pytest.mark.parametrize(
    ("outcome", "status"),
    [("correct_answer", 0), ("unexpected_refusal", 0), ("wrong_answer", 1), ("unexpected_answer", 1), ("error", 1)],
)
def test_only_misleading_outcomes_fail_the_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, outcome: str, status: int
) -> None:
    record = {"case": "c", "kind": "answered", "question": "q", "outcome": outcome, "detail": ""}
    monkeypatch.setattr(evals, "run_on_fresh_seed", lambda _: [record])
    monkeypatch.setattr(evals.logging, "disable", lambda _: None)
    monkeypatch.setattr("sys.argv", ["evals.run"])
    assert evals.main() == status
    assert "should answer: 1 questions" in capsys.readouterr().out.lower()
