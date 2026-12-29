"""Exact-answer and refusal regression tests, run through the full pipeline on a fresh seed.

Expected values are computed in plain Python from the seeded rows, without the catalog
formulas, the join planner, or SQL aggregation, so a planner bug cannot hide in its own oracle.
"""

from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal
from itertools import combinations
from pathlib import Path
import duckdb
import pytest
from data.seed_data import SCHEMA_PATH, init_schema, seed_database
from src.agent.pipeline import AegisPipeline, build_aegis_pipeline

CATALOG_PATH = Path(__file__).resolve().parent.parent / "configs" / "semantic_catalog.yaml"
TABLES = ("customers", "plans", "subscriptions", "invoices", "usage_events")

# dimension -> (table, column)
DIMENSIONS = {
    "customer_tier": ("customers", "tier"),
    "customer_status": ("customers", "status"),
    "customer_name": ("customers", "name"),
    "plan_name": ("plans", "name"),
    "plan_tier": ("plans", "tier"),
    "billing_interval": ("plans", "billing_interval"),
    "subscription_status": ("subscriptions", "status"),
    "invoice_status": ("invoices", "status"),
    "event_type": ("usage_events", "event_type"),
}


def _churn(rows: list[dict]) -> Decimal:
    canceled = sum(r["status"] == "canceled" for r in rows)
    return (Decimal(canceled) * 100 / len(rows)).quantize(Decimal("0.01"), ROUND_HALF_UP)


# metric -> (table, row predicate, aggregate)
METRICS = {
    "active_mrr": ("subscriptions", lambda r: r["status"] == "active", lambda rs: sum(r["mrr_amount"] for r in rs)),
    "churn_rate": ("subscriptions", lambda r: True, _churn),
    "total_revenue": ("invoices", lambda r: r["status"] == "paid", lambda rs: sum(r["amount_paid"] for r in rs)),
    "outstanding_amount": (
        "invoices",
        lambda r: r["status"] == "open",
        lambda rs: sum(r["amount_due"] - r["amount_paid"] for r in rs),
    ),
    "total_usage": ("usage_events", lambda r: True, lambda rs: sum(r["quantity"] for r in rs)),
    "active_customer_count": ("customers", lambda r: r["status"] == "active", len),
}

# Tables holding exactly one row for each row of the metric's own table.
SINGLE_VALUED = {
    "customers": {"customers"},
    "subscriptions": {"subscriptions", "customers", "plans"},
    "invoices": {"invoices", "subscriptions", "customers", "plans"},
    "usage_events": {"usage_events", "subscriptions", "customers", "plans"},
}

# Answerable in principle, but the planner picks a row-multiplying tree among equally short ones,
# so these are refused until it plans joins from the metric's own table.
PLANNER_LIMITATION = {("invoices", "customers", "subscriptions"), ("usage_events", "customers", "subscriptions")}


@pytest.fixture(scope="module")
def db_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("exact") / "warehouse.duckdb"
    conn = duckdb.connect(str(path))
    try:
        init_schema(conn, SCHEMA_PATH)
        seed_database(conn)
    finally:
        conn.close()
    return path


@pytest.fixture(scope="module")
def pipeline(db_path: Path) -> AegisPipeline:
    return build_aegis_pipeline(CATALOG_PATH, db_path)


@pytest.fixture(scope="module")
def rows(db_path: Path) -> dict[str, list[dict]]:
    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        out = {}
        for table in TABLES:
            cursor = conn.execute(f"SELECT * FROM {table}")
            names = [c[0] for c in cursor.description]
            out[table] = [dict(zip(names, r)) for r in cursor.fetchall()]
        return out
    finally:
        conn.close()


def expected(
    rows: dict[str, list[dict]], metric: str, dims: tuple[str, ...] = (), tier: str | None = None
) -> dict[tuple, Decimal]:
    """Aggregates one metric by following foreign keys from each of its own rows."""
    by_id = {t: {r["id"]: r for r in rs} for t, rs in rows.items()}
    table, keep, aggregate = METRICS[metric]
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for row in rows[table]:
        if not keep(row):
            continue
        related = {table: row}
        if "subscription_id" in row:
            related["subscriptions"] = by_id["subscriptions"][row["subscription_id"]]
        if "customer_id" in row:
            related["customers"] = by_id["customers"][row["customer_id"]]
        if tier and related["customers"]["tier"] != tier:
            continue
        if "subscriptions" in related:
            related["plans"] = by_id["plans"][related["subscriptions"]["plan_id"]]
        groups[tuple(related[DIMENSIONS[d][0]][DIMENSIONS[d][1]] for d in dims)].append(row)
    return {key: Decimal(str(aggregate(rs))) for key, rs in groups.items()}


def answer(state: dict, metric: str, dims: tuple[str, ...] = ()) -> dict[tuple, Decimal]:
    assert not state.get("refusal_reason"), state.get("refusal_reason")
    assert not state.get("execution_error")
    results = state["query_results"]
    out = {tuple(r[d] for d in dims): Decimal(str(r[metric])) for r in results}
    assert len(out) == len(results), "duplicate groups returned"
    return out


def assert_refused(state: dict, *fragments: str) -> None:
    assert state.get("query_results") is None, f"returned {state['query_results']} instead of refusing"
    assert state.get("formatted_sql") is None
    reason = state.get("refusal_reason")
    assert reason
    for fragment in fragments:
        assert fragment.lower() in reason.lower()


def test_published_answers_match_the_fixture(rows: dict) -> None:
    """Pins the oracle itself to the published figures."""
    assert expected(rows, "active_mrr", ("customer_tier",)) == {
        ("enterprise",): 5994, ("growth",): 756, ("starter",): 137,
    }
    assert expected(rows, "active_mrr") == {(): 6887}
    assert expected(rows, "total_revenue") == {(): 123178}
    assert expected(rows, "churn_rate") == {(): 30}


@pytest.mark.parametrize(
    ("question", "metric", "dims", "values"),
    [
        ("What is our active MRR broken down by customer tier?", "active_mrr", ("customer_tier",),
         {("enterprise",): 5994, ("growth",): 756, ("starter",): 137}),
        ("What is our active MRR?", "active_mrr", (), {(): 6887}),
        ("What is our total revenue?", "total_revenue", (), {(): 123178}),
        ("What is our subscription churn rate?", "churn_rate", (), {(): 30}),
        ("How many active customers do we have?", "active_customer_count", (), {(): 13}),
        ("Show active MRR for enterprise customers", "active_mrr", (), {(): 5994}),
        ("Show active MRR for the growth tier", "active_mrr", (), {(): 756}),
        ("Show MRR tier breakdown", "active_mrr", ("customer_tier",),
         {("enterprise",): 5994, ("growth",): 756, ("starter",): 137}),
    ],
)
def test_supported_questions_are_exact(
    pipeline: AegisPipeline, question: str, metric: str, dims: tuple, values: dict
) -> None:
    assert answer(pipeline.run(question), metric, dims) == values


@pytest.mark.parametrize("metric", METRICS)
def test_every_metric_and_grouping_is_exact_or_refused(pipeline: AegisPipeline, rows: dict, metric: str) -> None:
    """Sweeps each metric over 0, 1 and 2 dimensions, stating exactly which must be answered."""
    grain = METRICS[metric][0]
    for size in range(3):
        for dims in combinations(DIMENSIONS, size):
            question = f"Show {metric}" + (f" by {' and '.join(dims)}" if dims else "")
            state = pipeline.run(question)
            tables = {DIMENSIONS[d][0] for d in dims}
            if tables <= SINGLE_VALUED[grain] and (grain, *sorted(tables)) not in PLANNER_LIMITATION:
                assert answer(state, metric, dims) == expected(rows, metric, dims), question
            else:
                assert_refused(state, "more than once")


@pytest.mark.parametrize(
    ("question", "metrics", "dims", "values"),
    [
        ("Show active MRR and total revenue", ("active_mrr", "total_revenue"), (), {(): (6887, 123178)}),
        ("Show active MRR and churn rate", ("active_mrr", "churn_rate"), (), {(): (6887, 30)}),
        ("Show total revenue and outstanding balance", ("total_revenue", "outstanding_amount"), (),
         {(): (123178, 695)}),
        ("Show active MRR and total revenue by customer tier", ("active_mrr", "total_revenue"), ("customer_tier",),
         {("enterprise",): (5994, 118815), ("growth",): (756, 3699), ("starter",): (137, 664)}),
    ],
)
def test_supported_metric_combinations_are_exact(
    pipeline: AegisPipeline, rows: dict, question: str, metrics: tuple, dims: tuple, values: dict
) -> None:
    state = pipeline.run(question)
    for i, metric in enumerate(metrics):
        figures = {key: value[i] for key, value in values.items()}
        assert expected(rows, metric, dims) == figures
        assert answer(state, metric, dims) == figures


@pytest.mark.parametrize("dims", [(), ("customer_tier",)])
def test_every_metric_combination_matches_the_fixture(pipeline: AegisPipeline, rows: dict, dims: tuple) -> None:
    """Sweeps all 57 combinations of two or more metrics."""
    for size in range(2, len(METRICS) + 1):
        for metrics in combinations(METRICS, size):
            state = pipeline.run(f"Show {' and '.join(metrics)}" + (" by customer tier" if dims else ""))
            assert not state.get("refusal_reason"), state.get("refusal_reason")
            results = {tuple(r[d] for d in dims): r for r in state["query_results"]}
            assert len(results) == len(state["query_results"])
            oracle = {m: expected(rows, m, dims) for m in metrics}
            assert set(results) == set().union(*oracle.values()), metrics
            for key, row in results.items():
                for m in metrics:
                    actual = None if row[m] is None else Decimal(str(row[m]))
                    assert actual == oracle[m].get(key), (metrics, key, m)


@pytest.mark.parametrize(
    ("tier", "mrr", "revenue"), [("enterprise", 5994, 118815), ("growth", 756, 3699), ("starter", 137, 664)]
)
@pytest.mark.parametrize(
    "template",
    [
        "Show active MRR and total revenue for {} customers",
        "Show total revenue and active MRR for {} customers",
        "What is our MRR and revenue for the {} tier?",
        "For {} accounts, show active MRR and total revenue",
    ],
)
def test_metric_totals_for_one_tier_are_exact(
    pipeline: AegisPipeline, rows: dict, template: str, tier: str, mrr: int, revenue: int
) -> None:
    assert expected(rows, "active_mrr", tier=tier) == {(): mrr}
    assert expected(rows, "total_revenue", tier=tier) == {(): revenue}
    results = pipeline.run(template.format(tier))["query_results"]
    assert results == [{"active_mrr": mrr, "total_revenue": revenue}]


@pytest.mark.parametrize("tier", ["enterprise", "growth", "starter"])
def test_every_metric_combination_for_one_tier_matches_the_fixture(
    pipeline: AegisPipeline, rows: dict, tier: str
) -> None:
    for size in range(1, len(METRICS) + 1):
        for metrics in combinations(METRICS, size):
            state = pipeline.run(f"Show {' and '.join(metrics)} for {tier} customers")
            assert not state.get("refusal_reason"), state.get("refusal_reason")
            (row,) = state["query_results"]
            for m in metrics:
                actual = None if row[m] is None else Decimal(str(row[m]))
                assert actual == expected(rows, m, tier=tier).get(()), (metrics, m)


@pytest.fixture
def sparse_pipeline(tmp_path: Path) -> AegisPipeline:
    """Growth has only MRR, starter only revenue, enterprise neither."""
    path = tmp_path / "sparse.duckdb"
    conn = duckdb.connect(str(path))
    try:
        init_schema(conn, SCHEMA_PATH)
        conn.execute("""
            INSERT INTO plans VALUES ('p', 'Plan', 'growth', 10, 'monthly', NULL);
            INSERT INTO customers (id, name, email, tier, status) VALUES
                ('g', 'G', 'g@example.com', 'growth', 'churned'),
                ('s', 'S', 's@example.com', 'starter', 'churned'),
                ('e', 'E', 'e@example.com', 'enterprise', 'churned');
            INSERT INTO subscriptions VALUES
                ('sg', 'g', 'p', 'active', 10, '2024-01-01', NULL, '2024-01-01', '2024-02-01'),
                ('ss', 's', 'p', 'canceled', 20, '2024-01-01', NULL, '2024-01-01', '2024-02-01');
            INSERT INTO invoices (id, subscription_id, customer_id, amount_due, amount_paid, status, due_date) VALUES
                ('is', 'ss', 's', 20, 20, 'paid', '2024-01-15');
        """)
    finally:
        conn.close()
    return build_aegis_pipeline(CATALOG_PATH, path)


@pytest.mark.parametrize("question", ["Show MRR and revenue by customer tier", "Show revenue and MRR by customer tier"])
def test_tier_present_in_one_metric_is_kept(sparse_pipeline: AegisPipeline, question: str) -> None:
    results = sparse_pipeline.run(question)["query_results"]
    assert len(results) == 2
    assert {r["customer_tier"]: (r["active_mrr"], r["total_revenue"]) for r in results} == {
        "growth": (10, None),
        "starter": (None, 20),
    }


def test_empty_metrics_keep_single_metric_null_behavior(sparse_pipeline: AegisPipeline) -> None:
    """Sums over no rows are NULL and counts are 0, whether asked alone or together."""
    metrics = ("active_mrr", "outstanding_amount", "active_customer_count")
    alone = {m: sparse_pipeline.run(f"Show {m}")["query_results"][0][m] for m in metrics}
    assert alone == {"active_mrr": 10, "outstanding_amount": None, "active_customer_count": 0}
    assert sparse_pipeline.run(f"Show {' and '.join(metrics)}")["query_results"] == [alone]


def test_tier_filter_keeps_null_behavior(sparse_pipeline: AegisPipeline) -> None:
    question = "Show active MRR and total revenue and active customer count for {} customers"
    results = {t: sparse_pipeline.run(question.format(t))["query_results"] for t in ("growth", "starter", "enterprise")}
    empty = {"active_mrr": None, "total_revenue": None, "active_customer_count": 0}
    assert results == {
        "growth": [empty | {"active_mrr": 10}],
        "starter": [empty | {"total_revenue": 20}],
        "enterprise": [empty],
    }


@pytest.mark.parametrize(
    ("question", "fragment"),
    [
        ("Show active MRR and total revenue by invoice status", "customer tier"),
        ("Show active MRR and total revenue by plan name", "customer tier"),
        ("Show active MRR and churn rate by subscription status", "customer tier"),
        ("Show active MRR and total revenue by customer tier and plan name", "customer tier"),
        ("Show active MRR and total revenue by customer tier and subscription status", "customer tier"),
        # Filtered and grouped at once
        ("Show active MRR and total revenue by customer tier for enterprise customers", "filtered and grouped"),
        ("Show active MRR and total revenue by plan name for enterprise customers", "filtered and grouped"),
        # More than one tier
        ("Show active MRR and total revenue for enterprise and starter customers", "comparisons"),
        # Unknown or ambiguous tiers
        ("Show active MRR and total revenue for platinum customers", "'platinum' is not a known customer tier"),
        ("Show active MRR and total revenue for the gold tier", "'gold' is not a known customer tier"),
        ("Show active MRR and total revenue for growth", "growth customers"),
        ("Show active MRR and total revenue for non-enterprise customers", "non"),
        ("Show active MRR and total revenue for enterprise plan", "plan"),
        # A tier that may belong to only one metric
        ("Show active MRR for enterprise customers and total revenue", "unclear which metrics"),
        ("Show active MRR and enterprise revenue", "unclear which metrics"),
        ("Show enterprise MRR and total revenue", "unclear which metrics"),
        ("Show active MRR, total revenue and enterprise customers", "unclear which metrics"),
        # Shapes that stay unsupported with a tier filter
        ("Show active MRR and total revenue for enterprise customers this year", "date"),
        ("Show active MRR and total revenue growth for enterprise customers", "trend"),
        ("Top active MRR and total revenue for enterprise customers", "rank"),
        ("Compare active MRR and total revenue for enterprise customers", "comparisons"),
        ("Show active MRR and total revenue in 2024", "date"),
    ],
)
def test_unsupported_metric_combinations_are_refused(pipeline: AegisPipeline, question: str, fragment: str) -> None:
    assert_refused(pipeline.run(question), fragment)


@pytest.mark.parametrize(
    ("question", "suggestion"),
    [
        ("MRR by customer tier and total revenue", "Show mrr and revenue by customer tier"),
        ("Total revenue by customer tier and MRR", "Show revenue and mrr by customer tier"),
        ("Show MRR per tier, total revenue", "Show mrr and revenue by customer tier"),
        ("Show MRR tier breakdown and total revenue", "Show mrr and revenue by customer tier"),
        ("Show MRR and, by customer tier, total revenue", "Show mrr and revenue by customer tier"),
        ("MRR and revenue by customer tier and churn rate", "Show mrr and revenue and churn rate by customer tier"),
    ],
)
def test_grouping_between_metrics_is_refused_with_a_working_suggestion(
    pipeline: AegisPipeline, rows: dict, question: str, suggestion: str
) -> None:
    state = pipeline.run(question)
    assert_refused(state, "unclear whether 'by customer tier' groups every metric", f"'{suggestion}'")
    suggested = pipeline.run(suggestion)
    for metric in state["resolved_metrics"]:
        assert answer(suggested, metric.name, ("customer_tier",)) == expected(rows, metric.name, ("customer_tier",))


@pytest.mark.parametrize(
    "question",
    [
        "MRR and total revenue by customer tier",
        "Total revenue and MRR by customer tier",
        "By customer tier, show MRR and total revenue",
        "MRR by customer tier and total revenue by customer tier",
    ],
)
def test_clear_grouping_scope_is_still_answered(pipeline: AegisPipeline, question: str) -> None:
    state = pipeline.run(question)
    tiers = ("customer_tier",)
    assert answer(state, "active_mrr", tiers) == {("enterprise",): 5994, ("growth",): 756, ("starter",): 137}
    assert answer(state, "total_revenue", tiers) == {("enterprise",): 118815, ("growth",): 3699, ("starter",): 664}


@pytest.mark.parametrize(
    ("question", "fragment"),
    [
        # Rewording would not help these, so they keep their own reason
        ("Show MRR by plan name and total revenue", "only be totaled or grouped by customer tier"),
        ("Show MRR by customer tier and revenue for enterprise customers", "filtered and grouped"),
    ],
)
def test_grouping_scope_does_not_mask_other_refusals(pipeline: AegisPipeline, question: str, fragment: str) -> None:
    assert_refused(pipeline.run(question), fragment)
    assert "unclear whether" not in pipeline.run(question)["refusal_reason"]


@pytest.mark.parametrize(
    ("question", "metrics", "dims", "tier"),
    [
        ("What's our current MRR?", ("active_mrr",), (), None),
        ("How many active customers do we currently have?", ("active_customer_count",), (), None),
        ("What is our current MRR and current outstanding balance?", ("active_mrr", "outstanding_amount"), (), None),
        ("How much revenue have we collected?", ("total_revenue",), (), None),
        ("How much revenue have we collected for growth customers?", ("total_revenue",), (), "growth"),
        ("What percentage of subscriptions were canceled?", ("churn_rate",), (), None),
        ("What percentage of our subscriptions are canceled by plan name?", ("churn_rate",), ("plan_name",), None),
        ("How much do customers owe us?", ("outstanding_amount",), (), None),
        ("Show MRR across customer tiers", ("active_mrr",), ("customer_tier",), None),
        ("Show MRR along with revenue", ("active_mrr", "total_revenue"), (), None),
        ("Show MRR as well as revenue by customer tier", ("active_mrr", "total_revenue"), ("customer_tier",), None),
    ],
)
def test_natural_wording_maps_to_existing_requests(
    pipeline: AegisPipeline, rows: dict, question: str, metrics: tuple, dims: tuple, tier: str | None
) -> None:
    state = pipeline.run(question)
    request = state["request"]
    assert (set(request.metrics), request.dimensions) == (set(metrics), dims), state["refusal_reason"]
    assert [f.tier for f in request.filters] == ([tier] if tier else [])
    for metric in metrics:
        oracle = expected(rows, metric, dims, tier)
        assert answer(state, metric, dims) == oracle


@pytest.mark.parametrize(
    ("question", "fragment"),
    [
        # "current" would mean a period, or describes something other than the metric
        ("What is our current revenue?", "'current'"),
        ("What is our current churn rate?", "'current'"),
        ("Show current MRR and revenue", "'current'"),
        ("Show MRR for current customers", "'current'"),
        ("Show MRR for current enterprise customers", "'current'"),
        ("Show outstanding balance by current plan", "'current'"),
        ("What was our MRR last quarter?", "date"),
        ("Show current MRR growth", "trend"),
        # Only revenue is collected
        ("How much MRR have we collected?", "'collected'"),
        ("How much recurring revenue have we collected?", "'collected'"),
        ("How much MRR and revenue have we collected?", "'collected'"),
        # Other numerators, denominators, or periods than churn
        ("What percentage of customers canceled?", "'percentage'"),
        ("What percentage of active subscriptions were canceled?", "'active'"),
        ("What percentage of subscriptions were not canceled?", "'not'"),
        ("What percentage of canceled subscriptions are enterprise customers?", "'percentage'"),
        ("What percentage of subscriptions were canceled this year?", "date"),
        # Other debts than all open invoices
        ("How much do we owe customers?", "metric"),
        ("How many customers owe us?", "count"),
        ("How much do active customers owe us?", "'active'"),
        ("How much do active users owe us?", "'owe'"),
        # Total or per tier, and sum or two figures
        ("Show MRR across all customer tiers", "'all'"),
        ("Show MRR plus revenue", "'plus'"),
        ("Compare MRR across customer tiers", "comparisons"),
        ("Show MRR across customer tiers along with revenue", "unclear whether"),
        ("Show MRR for enterprise customers along with revenue", "unclear which metrics"),
    ],
)
def test_near_misses_of_natural_wording_are_refused(pipeline: AegisPipeline, question: str, fragment: str) -> None:
    assert_refused(pipeline.run(question), fragment)


def test_revenue_by_tier_and_subscription_status_is_refused(pipeline: AegisPipeline) -> None:
    assert_refused(pipeline.run("Show total revenue by customer tier and subscription status"), "more than once")


def test_row_multiplying_dimension_is_refused(pipeline: AegisPipeline) -> None:
    assert_refused(pipeline.run("Show active MRR by invoice status"), "invoices", "more than once")


@pytest.mark.parametrize(
    ("question", "fragment"),
    [
        # Dates
        ("What was our active MRR in March 2024?", "date"),
        ("What is our total revenue this year?", "date"),
        ("Show total revenue by month", "date"),
        # Ranking
        ("Top 3 customers by total revenue", "rank"),
        ("Which customer tier has the highest active MRR?", "rank"),
        # Growth is a trend here, not the Growth tier
        ("What is our MRR growth this year?", "growth"),
        ("Show MRR growth", "trend"),
        ("Show MRR growth tier breakdown", "trend"),
        # Tier comparisons
        ("Compare active MRR for enterprise and starter customers", "by customer tier"),
        ("Show active MRR for enterprise and starter customers", "by customer tier"),
        ("Enterprise vs starter active MRR", "by customer tier"),
        # Conditions that used to be dropped
        ("Show active MRR for non-enterprise customers", "non"),
        ("Show active MRR for customer Acme", "acme"),
        ("Show active MRR by customer tier where MRR > 500", ">"),
        ("Show average active MRR", "average"),
        ("Show active MRR by region", "region"),
        ("Show active MRR by customers", "customers"),
        # Ambiguous wording
        ("Show total revenue by status", "invoice_status"),
        ("Show total revenue for enterprise by plan name", "enterprise customers"),
        ("Show total revenue for growth plan", "growth"),
        ("Show enterprise customer active MRR", "customer"),
        ("Show active MRR by enterprise customers", "group"),
        # Counts of things that have only a money metric
        ("How many unpaid invoices do we have?", "count"),
        # No metric
        ("How many subscriptions were canceled?", "metric"),
        ("Show customer tier", "metric"),
        ("", "metric"),
    ],
)
def test_unsupported_requests_are_refused(pipeline: AegisPipeline, question: str, fragment: str) -> None:
    assert_refused(pipeline.run(question), fragment)
