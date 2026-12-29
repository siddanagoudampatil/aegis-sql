"""Tests for the query request and for the parser and planner on either side of it."""

from pathlib import Path
import pytest
from pydantic import ValidationError
import sqlglot
from sqlglot import exp
from src.agent.nodes import GraphPathNode, SemanticResolverNode, SQLGeneratorNode
from src.agent.request import CustomerTierFilter, QueryRequest
from src.exceptions import DimensionNotFoundError, MetricNotFoundError
from src.graph.inspector import inspect_sql_ddl
from src.graph.schema_graph import SchemaGraph
from src.semantic.loader import load_semantic_catalog
from src.semantic.models import MetricDefinition, SemanticCatalog

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def catalog() -> SemanticCatalog:
    return load_semantic_catalog(ROOT / "configs" / "semantic_catalog.yaml")


@pytest.fixture
def graph() -> SchemaGraph:
    return SchemaGraph(inspect_sql_ddl((ROOT / "data" / "schema.sql").read_text(encoding="utf-8")))


def request(*metrics: str, by: tuple[str, ...] = (), tier: str | None = None) -> QueryRequest:
    filters = (CustomerTierFilter(tier=tier),) if tier else ()
    return QueryRequest(metrics=metrics, dimensions=by, filters=filters)


# --- Request validation


@pytest.mark.parametrize(
    "fields",
    [
        {"metrics": []},
        {"metrics": ["active_mrr", "active_mrr"]},
        {"metrics": ["active_mrr"], "dimensions": ["plan_name", "plan_name"]},
        {"metrics": ["active_mrr"], "filters": [{"tier": "platinum"}]},
        {"metrics": ["active_mrr"], "filters": [{"tier": "growth' OR 1=1 --"}]},
        {"metrics": ["active_mrr"], "filters": [{"tier": "growth"}, {"tier": "starter"}]},
        {"metrics": ["active_mrr"], "filters": [{"status": "active"}]},
        {"metrics": ["active_mrr"], "limit": 3},
    ],
)
def test_invalid_requests_are_rejected(fields: dict) -> None:
    with pytest.raises(ValidationError):
        QueryRequest(**fields)


def test_only_canonical_catalog_ids_resolve(catalog: SemanticCatalog) -> None:
    assert [m.name for m in request("total_revenue", "active_mrr").metric_definitions(catalog)] == [
        "total_revenue",
        "active_mrr",
    ]
    with pytest.raises(MetricNotFoundError, match="mrr"):
        request("mrr").metric_definitions(catalog)
    with pytest.raises(DimensionNotFoundError, match="region"):
        request("active_mrr", by=("region",)).dimension_definitions(catalog)


# --- Parser: question to request


@pytest.mark.parametrize(
    ("question", "parsed"),
    [
        ("What is our active MRR?", request("active_mrr")),
        ("Enterprise MRR", request("active_mrr", tier="enterprise")),
        ("Show revenue by plan name for growth customers", request("total_revenue", by=("plan_name",), tier="growth")),
        ("Show MRR and revenue by customer tier", request("active_mrr", "total_revenue", by=("customer_tier",))),
        ("Show MRR and revenue for starter customers", request("active_mrr", "total_revenue", tier="starter")),
        ("In our Enterprise tier, show MRR and revenue", request("active_mrr", "total_revenue", tier="enterprise")),
    ],
)
def test_questions_parse_to_requests(catalog: SemanticCatalog, question: str, parsed: QueryRequest) -> None:
    state = SemanticResolverNode(catalog)({"user_query": question})
    assert state["refusal_reason"] is None
    actual = state["request"]
    # Phrase length, not wording, sets metric order
    assert (set(actual.metrics), actual.dimensions, actual.filters) == (
        set(parsed.metrics), parsed.dimensions, parsed.filters,
    )
    # Fields callers already read describe the same request
    assert [m.name for m in state["resolved_metrics"]] == list(actual.metrics)
    assert [d.name for d in state["resolved_dimensions"]] == list(actual.dimensions)
    assert state["filter_predicates"] == actual.filter_predicates


def test_refused_question_has_no_request(catalog: SemanticCatalog) -> None:
    state = SemanticResolverNode(catalog)({"user_query": "Show MRR and revenue for platinum customers"})
    assert state["request"] is None
    assert "platinum" in state["refusal_reason"]


# --- Planner: request to join plans and SQL


@pytest.mark.parametrize("metrics", [("active_mrr", "total_revenue"), ("total_revenue", "active_mrr")])
@pytest.mark.parametrize("tier", ["enterprise", "growth", "starter"])
def test_each_metric_subquery_gets_the_tier_filter(
    catalog: SemanticCatalog, graph: SchemaGraph, metrics: tuple[str, str], tier: str
) -> None:
    state = {"request": request(*metrics, tier=tier)}
    state |= GraphPathNode(graph, catalog)(state)
    assert not state.get("refusal_reason")
    assert state["join_plan"] is None
    assert [p.path_description for p in state["metric_plans"]] == [
        {"active_mrr": "customers -> subscriptions -> plans", "total_revenue": "customers -> invoices"}[m]
        for m in metrics
    ]

    query = sqlglot.parse_one(SQLGeneratorNode(catalog)(state)["generated_sql"], read="duckdb")
    assert [e.alias for e in query.expressions] == list(metrics)
    assert query.args.get("where") is None
    subqueries = [s for s in query.find_all(exp.Select) if s is not query]
    conditions = {
        next(e.alias for e in s.expressions if not isinstance(e.this, exp.Null)): {
            c.sql() for c in s.args["where"].this.flatten()
        }
        for s in subqueries
    }
    assert len(subqueries) == 2
    assert conditions == {
        "active_mrr": {"subscriptions.status = 'active'", f"customers.tier = '{tier}'"},
        "total_revenue": {"invoices.status = 'paid'", f"customers.tier = '{tier}'"},
    }


def test_single_metric_keeps_one_join_plan(catalog: SemanticCatalog, graph: SchemaGraph) -> None:
    state = GraphPathNode(graph, catalog)({"request": request("active_mrr", tier="growth")})
    assert state["join_plan"].path_description == "customers -> subscriptions -> plans"
    assert not state.get("metric_plans")


def test_planner_refuses_filtered_and_grouped_metrics(catalog: SemanticCatalog, graph: SchemaGraph) -> None:
    both = request("active_mrr", "total_revenue", by=("customer_tier",), tier="growth")
    state = GraphPathNode(graph, catalog)({"request": both})
    assert "filtered and grouped" in state["refusal_reason"]
    assert state["metric_plans"] == []


def test_tier_filter_join_goes_through_the_safety_check(catalog: SemanticCatalog, graph: SchemaGraph) -> None:
    """A plan has many customers, so filtering a plan metric by tier would repeat its rows."""
    catalog.metrics["plan_fees"] = MetricDefinition(
        name="plan_fees", display_name="Plan Fees", formula="SUM(plans.monthly_fee)", target_table="plans"
    )
    node = GraphPathNode(graph, catalog)
    assert not node({"request": request("active_mrr", "plan_fees")}).get("refusal_reason")
    state = node({"request": request("active_mrr", "plan_fees", tier="growth")})
    assert "more than once" in state["refusal_reason"]
    assert state["metric_plans"] == []
