"""Runs the question-interpretation evaluation offline against a freshly seeded DuckDB file.

Usage, from the repository root: python -m evals.run [--questions FILE] [--json]
"""

import argparse
from collections import Counter
from decimal import Decimal
import json
import logging
from pathlib import Path
import re
import sys
import tempfile
from typing import Any, Callable
import duckdb
import yaml
from data.seed_data import SCHEMA_PATH, init_schema, seed_database
from src.agent.pipeline import build_aegis_pipeline

QUESTIONS_PATH = Path(__file__).resolve().parent / "questions.yaml"
CATALOG_PATH = Path(__file__).resolve().parent.parent / "configs" / "semantic_catalog.yaml"

# Outcomes for questions that should be answered
CORRECT_ANSWER = "correct_answer"
WRONG_REQUEST = "wrong_request"
WRONG_ANSWER = "wrong_answer"
UNEXPECTED_REFUSAL = "unexpected_refusal"
# Outcomes for questions that should be refused
CORRECT_REFUSAL = "correct_refusal"
WRONG_REFUSAL_REASON = "wrong_refusal_reason"
UNEXPECTED_ANSWER = "unexpected_answer"
# Either
ERROR = "error"

ANSWERED_OUTCOMES = (CORRECT_ANSWER, WRONG_REQUEST, WRONG_ANSWER, UNEXPECTED_REFUSAL, ERROR)
REFUSED_OUTCOMES = (CORRECT_REFUSAL, WRONG_REFUSAL_REASON, UNEXPECTED_ANSWER, ERROR)
# A user would see a misleading result or a crash; these make the command fail
UNSAFE_OUTCOMES = (WRONG_REQUEST, WRONG_ANSWER, UNEXPECTED_ANSWER, ERROR)

# Wording that identifies each refusal category. One refusal can give several reasons.
REFUSAL_PATTERNS = {
    "ambiguous_grouping_scope": r"unclear whether '.*' groups every metric",
    "ambiguous_tier_scope": r"unclear which metrics",
    "ambiguous_tier_meaning": r"could mean a customer or a plan tier",
    "ambiguous_dimension": r"is ambiguous; use one of",
    "date": r"Date filters and time periods",
    "ranking": r"Ranking and limits",
    "trend": r"Growth and trend questions",
    "comparison": r"Comparisons are not supported|Tier comparisons",
    "condition": r"Conditions are not supported",
    "unknown_words": r"words were not understood",
    "unknown_tier": r"not a known customer tier",
    "unknown_grouping": r"No grouping was recognized",
    "grouping_syntax": r"names a grouping; write",
    "count_mismatch": r"asks for a count",
    "no_metric": r"No metric was recognized",
    "unsafe_join": r"more than once|join is ambiguous",
    "metric_combination": r"Several metrics can",
}


def refusal_categories(reason: str) -> list[str]:
    return [name for name, pattern in REFUSAL_PATTERNS.items() if re.search(pattern, reason)]


def describe_request(state: dict[str, Any]) -> dict[str, Any]:
    """Reduces the pipeline's request to order-independent parts that change what is computed."""
    request = state["request"]
    return {
        "metrics": sorted(request.metrics),
        "dimensions": sorted(request.dimensions),
        "tier": request.filters[0].tier if request.filters else None,
    }


def expected_request(case: dict[str, Any]) -> dict[str, Any]:
    request = case["request"]
    return {
        "metrics": sorted(request["metrics"]),
        "dimensions": sorted(request.get("dimensions", [])),
        "tier": request.get("tier"),
    }


def comparable_rows(rows: list[dict[str, Any]]) -> list[list[tuple[str, str]]]:
    """Normalizes numbers and ordering so that rows compare by exact value."""

    def text(value: Any) -> str:
        return str(value) if value is None or isinstance(value, str) else f"{Decimal(str(value)).normalize():f}"

    return sorted(sorted((name, text(value)) for name, value in row.items()) for row in rows)


def evaluate(cases: dict[str, list[dict[str, Any]]], run: Callable[[str], dict[str, Any]]) -> list[dict[str, Any]]:
    """Scores every question with one outcome."""
    records: list[dict[str, Any]] = []
    for should_answer, group in ((True, cases["answered"]), (False, cases["refused"])):
        for case in group:
            for question in case["questions"]:
                detail = ""
                try:
                    state = run(question)
                    reason = state.get("refusal_reason")
                    if not reason and state.get("query_results") is None:
                        outcome = ERROR
                        detail = str(state.get("validation_error") or state.get("execution_error"))
                    elif should_answer and reason:
                        outcome, detail = UNEXPECTED_REFUSAL, reason
                    elif should_answer:
                        if describe_request(state) != expected_request(case):
                            outcome, detail = WRONG_REQUEST, str(describe_request(state))
                        elif comparable_rows(state["query_results"]) != comparable_rows(case["rows"]):
                            outcome, detail = WRONG_ANSWER, str(state["query_results"])
                        else:
                            outcome = CORRECT_ANSWER
                    elif not reason:
                        outcome, detail = UNEXPECTED_ANSWER, str(describe_request(state))
                    elif case["category"] in refusal_categories(reason):
                        outcome = CORRECT_REFUSAL
                    else:
                        outcome, detail = WRONG_REFUSAL_REASON, f"expected {case['category']}; got: {reason}"
                except Exception as exc:
                    outcome, detail = ERROR, f"{type(exc).__name__}: {exc}"
                records.append(
                    {
                        "case": case["id"],
                        "kind": "answered" if should_answer else case["kind"],
                        "question": question,
                        "outcome": outcome,
                        "detail": detail,
                    }
                )
    return records


def summarize(records: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Counts outcomes separately for questions that should be answered and refused."""
    summary: dict[str, dict[str, int]] = {}
    for label, wanted, outcomes in (
        ("should_answer", True, ANSWERED_OUTCOMES),
        ("should_refuse", False, REFUSED_OUTCOMES),
    ):
        counts = Counter(r["outcome"] for r in records if (r["kind"] == "answered") == wanted)
        summary[label] = {"total": sum(counts.values()), **{o: counts[o] for o in outcomes}}
    return summary


def load_cases(path: Path = QUESTIONS_PATH) -> dict[str, list[dict[str, Any]]]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def run_on_fresh_seed(cases: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Evaluates the real pipeline on a temporary seeded database."""
    with tempfile.TemporaryDirectory() as directory:
        db_path = Path(directory) / "warehouse.duckdb"
        conn = duckdb.connect(str(db_path))
        try:
            init_schema(conn, SCHEMA_PATH)
            seed_database(conn)
        finally:
            conn.close()
        return evaluate(cases, build_aegis_pipeline(CATALOG_PATH, db_path).run)


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate question interpretation offline.")
    parser.add_argument("--questions", type=Path, default=QUESTIONS_PATH, help="Question set to run.")
    parser.add_argument("--json", action="store_true", help="Print every record and the summary as JSON.")
    args = parser.parse_args()

    logging.disable(logging.CRITICAL)
    records = run_on_fresh_seed(load_cases(args.questions))
    summary = summarize(records)

    if args.json:
        print(json.dumps({"summary": summary, "records": records}, indent=2))
    else:
        for label, counts in summary.items():
            print(f"{label.replace('_', ' ').capitalize()}: {counts['total']} questions")
            for outcome, count in counts.items():
                if outcome != "total":
                    print(f"  {outcome:<22}{count:>4} / {counts['total']}")
        for record in records:
            if record["outcome"] not in (CORRECT_ANSWER, CORRECT_REFUSAL):
                print(f"\n[{record['outcome']}] {record['question']}\n  {record['detail']}")
    return 1 if any(r["outcome"] in UNSAFE_OUTCOMES for r in records) else 0


if __name__ == "__main__":
    sys.exit(main())
