"""LangGraph execution nodes for Aegis-SQL.

Encapsulates individual stages of query processing:
1. SemanticResolverNode: Extracts governed metrics and dimensions from natural language.
2. GraphPathNode: Resolves minimal relational join paths via SchemaGraph.
3. SQLGeneratorNode: Compiles AST-compliant SQL from semantic formulas and join plans.
4. ASTValidatorNode: Validates syntax, read-only guarantees, and table whitelisting.
5. SandboxExecutorNode: Safely executes queries on the DuckDB warehouse instance.
"""

import logging
import re
from typing import Any
import duckdb
from src.agent.guards import Span, check_metric_combination, check_metric_safety, check_request
from src.agent.request import CustomerTierFilter, QueryRequest
from src.agent.state import AegisState
from src.exceptions import (
    ASTValidationError,
    DimensionNotFoundError,
    MetricNotFoundError,
    QueryExecutionError,
    SchemaLinkError,
)
from src.graph.schema_graph import JoinPlan, SchemaGraph
from src.semantic.models import DimensionDefinition, MetricDefinition, SemanticCatalog
from src.utils.ast_parser import SQLGlotValidator

logger = logging.getLogger("aegis_sql.agent.nodes")

# 'growth' alone usually means a trend, so it must be followed by tier, customers or accounts
TIER_FILTER = re.compile(
    r"\b(?:(?:starter|enterprise)(?: tier)?(?: customers| accounts)?"
    r"|growth(?: tier)?(?: customers| accounts)|growth tier)\b"
)

# Phrases that only join two items. 'plus' is excluded because it can ask for a sum.
CONJUNCTION = re.compile(r"\b(?:along with|together with|as well as)\b")


def _normalize(text: str) -> str:
    """Lowercases text and reduces punctuation and whitespace to single spaces."""
    return " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split())


def _required_tables(
    metrics: list[MetricDefinition],
    dimensions: list[DimensionDefinition],
    filter_predicates: list[str],
) -> list[str]:
    """Lists the tables needed by metrics, their join hints, dimensions, and filters, in that order."""
    tables: list[str] = []
    for metric in metrics:
        tables += [metric.target_table, *metric.join_hints]
    tables += [d.table for d in dimensions]
    tables += [f.split(".")[0] for f in filter_predicates]
    return list(dict.fromkeys(t.lower() for t in tables))


class SemanticResolverNode:
    """Resolves natural language queries into governed catalog metrics and dimensions."""

    def __init__(self, catalog: SemanticCatalog) -> None:
        self.catalog = catalog

    def __call__(self, state: AegisState) -> dict[str, Any]:
        query = state.get("user_query", "").strip()
        logger.info("Resolving semantics for query: '%s'", query)
        logs = list(state.get("logs", []))
        logs.append(f"[SemanticResolver] Ingested user query: '{query}'")

        # Lowercase, drop punctuation, and collapse whitespace so phrases match reliably
        clean_text = CONJUNCTION.sub("and", _normalize(query))
        tokens = set(clean_text.split())

        resolved_metrics: list[MetricDefinition] = []
        resolved_dimensions: list[DimensionDefinition] = []
        filter_predicates: list[str] = []
        spans: list[Span] = []

        # Match Metrics and Dimensions by prioritizing longest multi-word phrase matches
        candidates = []
        for m in self.catalog.metrics.values():
            for term in {_normalize(t) for t in [m.name, m.display_name, *m.aliases]}:
                candidates.append((len(term), term, "metric", m))

        for d in self.catalog.dimensions.values():
            for term in {_normalize(t) for t in [d.name, d.display_name, d.column, *d.aliases]}:
                candidates.append((len(term), term, "dimension", d))

        candidates.sort(key=lambda x: x[0], reverse=True)

        def claim(start: int, end: int, kind: str) -> bool:
            """Records a phrase unless it overlaps one that is already matched."""
            if any(start < s.end and end > s.start for s in spans):
                return False
            spans.append(Span(start, end, kind, clean_text[start:end]))
            return True

        # Tier filters go first so that 'enterprise tier' is not also read as a grouping
        tiers: list[str] = []
        for match in TIER_FILTER.finditer(clean_text):
            claim(match.start(), match.end(), "tier")
            tier = match.group().split()[0]
            if tier not in tiers:
                tiers.append(tier)

        for _, term, kind, entity in candidates:
            for match in re.finditer(rf"\b{re.escape(term)}\b", clean_text):
                if not claim(match.start(), match.end(), kind):
                    continue
                resolved = resolved_metrics if kind == "metric" else resolved_dimensions
                if entity not in resolved:
                    resolved.append(entity)
                    logs.append(f"[SemanticResolver] Identified {kind}: {entity.name} ('{term}')")

        # 'MRR growth tier ...' asks for a trend, not for the Growth tier
        for span in [s for s in spans if s.kind == "tier" and s.text.startswith("growth")]:
            if any(s.kind == "metric" and s.end + 1 == span.start for s in spans):
                spans.remove(span)
                if not any(s.kind == "tier" and s.text.startswith("growth") for s in spans):
                    tiers.remove("growth")

        # Fallback heuristic: If no metrics matched, default to active_mrr if 'mrr' appears anywhere
        if not resolved_metrics and "mrr" in tokens:
            mrr_metric = self.catalog.get_metric("active_mrr")
            if mrr_metric:
                resolved_metrics.append(mrr_metric)
                logs.append("[SemanticResolver] Fallback matched 'mrr' -> active_mrr")

        for tier in tiers:
            filter_predicates.append(f"customers.tier = '{tier}'")
            logs.append(f"[SemanticResolver] Extracted filter: customers.tier = '{tier}'")

        if not resolved_metrics:
            logger.warning("No metrics resolved from query: '%s'", query)
            logs.append("[SemanticResolver] Warning: No metric identified in user query.")

        # 3. Determine all required tables across metrics, dimensions, and join hints
        required_tables = _required_tables(resolved_metrics, resolved_dimensions, filter_predicates)

        logs.append(f"[SemanticResolver] Required warehouse tables: {required_tables}")

        refusal = check_request(
            query, clean_text, spans, resolved_metrics, resolved_dimensions, tiers, self.catalog
        )
        if refusal:
            logger.warning("Refusing query: %s", refusal)
            logs.append(f"[SemanticResolver] Refused: {refusal}")
            request = None
        else:
            request = QueryRequest(
                metrics=[m.name for m in resolved_metrics],
                dimensions=[d.name for d in resolved_dimensions],
                filters=[CustomerTierFilter(tier=t) for t in tiers],
            )

        return {
            "request": request,
            "refusal_reason": refusal,
            "resolved_metrics": resolved_metrics,
            "resolved_dimensions": resolved_dimensions,
            "required_tables": required_tables,
            "filter_predicates": filter_predicates,
            "logs": logs,
        }


class GraphPathNode:
    """Computes a minimal, safe join tree for each metric in the request."""

    def __init__(self, schema_graph: SchemaGraph, catalog: SemanticCatalog) -> None:
        self.schema_graph = schema_graph
        self.catalog = catalog

    def __call__(self, state: AegisState) -> dict[str, Any]:
        request = state.get("request")
        logs = list(state.get("logs", []))

        if request is None:
            logger.error("GraphPathNode received no query request.")
            logs.append("[GraphPathNode] Error: No query request to plan.")
            return {"join_plan": None, "logs": logs}

        metrics = request.metric_definitions(self.catalog)
        dimensions = request.dimension_definitions(self.catalog)

        def refuse(reason: str) -> dict[str, Any]:
            logger.warning("Refusing query: %s", reason)
            logs.append(f"[GraphPathNode] Refused: {reason}")
            return {"join_plan": None, "metric_plans": [], "refusal_reason": reason, "logs": logs}

        if len(metrics) > 1:
            refusal = check_metric_combination(dimensions, request.filter_predicates)
            if refusal:
                return refuse(refusal)

        try:
            # Metrics are planned one by one so that no metric's joins affect another
            plans: list[JoinPlan] = []
            for metric in metrics:
                tables = _required_tables([metric], dimensions, request.filter_predicates)
                # We prefer anchoring on customers table if present, else first required table
                preferred_root = "customers" if "customers" in tables else tables[0]
                plan = self.schema_graph.resolve_join_path(tables, root_table=preferred_root)
                logs.append(f"[GraphPathNode] Discovered minimal join tree: {plan.path_description}")
                logger.info("Join path successfully resolved: %s", plan.path_description)

                refusal = check_metric_safety([metric], plan)
                if refusal:
                    return refuse(refusal)
                plans.append(plan)

            if len(metrics) > 1:
                return {"join_plan": None, "metric_plans": plans, "logs": logs}
            return {"join_plan": plans[0], "logs": logs}
        except (SchemaLinkError, Exception) as exc:
            logger.error("Relational join path resolution failed: %s", exc)
            logs.append(f"[GraphPathNode] Resolution error: {exc}")
            raise


class SQLGeneratorNode:
    """Assembles governed DuckDB SQL from the request, catalog definitions, and join plans."""

    def __init__(self, catalog: SemanticCatalog) -> None:
        self.catalog = catalog

    def __call__(self, state: AegisState) -> dict[str, Any]:
        request = state.get("request")
        metrics = request.metric_definitions(self.catalog) if request else []
        dimensions = request.dimension_definitions(self.catalog) if request else []
        filter_predicates = request.filter_predicates if request else []
        join_plan: JoinPlan | None = state.get("join_plan")
        logs = list(state.get("logs", []))

        if len(metrics) > 1 and state.get("metric_plans"):
            generated_sql = self._combine_metrics(metrics, dimensions, state["metric_plans"], filter_predicates)
            logs.append(f"[SQLGenerator] Generated SQL combining {len(metrics)} separately aggregated metrics.")
            logger.debug("Generated SQL:\n%s", generated_sql)
            return {"generated_sql": generated_sql, "logs": logs}

        if not join_plan:
            logs.append("[SQLGenerator] Cannot generate SQL: missing join plan.")
            return {"generated_sql": None, "logs": logs}

        select_clauses: list[str] = []
        group_by_clauses: list[str] = []

        # 1. SELECT dimensions (fully qualified)
        for dim in dimensions:
            # Note: Explicit qualification prevents column ambiguity in DuckDB multi-joins
            select_clauses.append(f"{dim.table}.{dim.column} AS {dim.name}")
            group_by_clauses.append(f"{dim.table}.{dim.column}")

        # 2. SELECT metrics formulas
        for metric in metrics:
            select_clauses.append(f"{metric.formula} AS {metric.name}")

        if not select_clauses:
            # Fallback to count if neither dimension nor metric was specified
            select_clauses.append("COUNT(*) AS total_count")

        # 3. FROM and JOIN clauses
        from_joins_sql = join_plan.render_from_clause()

        # 4. WHERE filters (combining metric constraints and dimensional filters)
        where_conditions: list[str] = []
        for metric in metrics:
            if metric.filter and metric.filter not in where_conditions:
                where_conditions.append(metric.filter)

        for pred in filter_predicates:
            if pred not in where_conditions:
                where_conditions.append(pred)

        where_sql = f"\nWHERE {' AND '.join(where_conditions)}" if where_conditions else ""

        # 5. GROUP BY
        group_sql = f"\nGROUP BY {', '.join(group_by_clauses)}" if group_by_clauses and metrics else ""

        # 6. ORDER BY (metric descending by default for ranking)
        order_sql = ""
        if metrics:
            order_sql = f"\nORDER BY {metrics[0].name} DESC"
        elif group_by_clauses:
            order_sql = f"\nORDER BY {group_by_clauses[0]} ASC"

        select_body = ",\n  ".join(select_clauses)
        generated_sql = f"SELECT\n  {select_body}\n{from_joins_sql}{where_sql}{group_sql}{order_sql};"
        logs.append("[SQLGenerator] Generated raw relational SQL query.")
        logger.debug("Generated SQL:\n%s", generated_sql)

        return {"generated_sql": generated_sql, "logs": logs}

    @staticmethod
    def _combine_metrics(
        metrics: list[MetricDefinition],
        dimensions: list[DimensionDefinition],
        plans: list[JoinPlan],
        filter_predicates: list[str],
    ) -> str:
        """Aggregates each metric in its own subquery, then merges the results by group.

        Each subquery fills one metric column and leaves the others NULL. Stacking them and
        taking MAX per group picks out that single value, so a group found by only one metric
        is kept, with NULL for the metrics that have no rows there.
        """
        subqueries: list[str] = []
        for metric, plan in zip(metrics, plans):
            columns = [f"{d.table}.{d.column} AS {d.name}" for d in dimensions]
            columns += [f"{m.formula if m is metric else 'NULL'} AS {m.name}" for m in metrics]
            sql = f"SELECT {', '.join(columns)}\n{plan.render_from_clause()}"
            conditions = ([metric.filter] if metric.filter else []) + filter_predicates
            if conditions:
                sql += f"\nWHERE {' AND '.join(conditions)}"
            if dimensions:
                sql += f"\nGROUP BY {', '.join(f'{d.table}.{d.column}' for d in dimensions)}"
            subqueries.append(sql)

        groups = [f"per_metric.{d.name}" for d in dimensions]
        columns = groups + [f"MAX(per_metric.{m.name}) AS {m.name}" for m in metrics]
        stacked = "\nUNION ALL\n".join(subqueries)
        sql = f"SELECT {', '.join(columns)}\nFROM (\n{stacked}\n) AS per_metric"
        if groups:
            sql += f"\nGROUP BY {', '.join(groups)}\nORDER BY {metrics[0].name} DESC NULLS LAST, {', '.join(groups)}"
        return sql + ";"


class ASTValidatorNode:
    """Validates the generated SQL statement using SQLGlot AST inspection."""

    def __init__(self, validator: SQLGlotValidator | None = None) -> None:
        self.validator = validator or SQLGlotValidator()

    def __call__(self, state: AegisState) -> dict[str, Any]:
        sql = state.get("generated_sql")
        logs = list(state.get("logs", []))

        if not sql:
            logs.append("[ASTValidator] No SQL found in state to validate.")
            return {"ast_validated": False, "validation_error": "No SQL generated", "logs": logs}

        try:
            formatted_sql = self.validator.format(sql)
            logs.append("[ASTValidator] AST verification succeeded; query passed security sandbox.")
            logger.info("SQL statement validated and formatted successfully.")
            return {
                "ast_validated": True,
                "formatted_sql": formatted_sql,
                "validation_error": None,
                "logs": logs,
            }
        except ASTValidationError as exc:
            logger.error("AST validation rejected query: %s", exc)
            logs.append(f"[ASTValidator] Rejection: {exc}")
            return {
                "ast_validated": False,
                "formatted_sql": None,
                "validation_error": str(exc),
                "logs": logs,
            }


class SandboxExecutorNode:
    """Executes the validated SQL against DuckDB and captures structured tabular results."""

    def __init__(self, db_path_or_conn: str | duckdb.DuckDBPyConnection) -> None:
        self.db_target = db_path_or_conn

    def __call__(self, state: AegisState) -> dict[str, Any]:
        logs = list(state.get("logs", []))
        if not state.get("ast_validated", False):
            logs.append("[SandboxExecutor] Execution skipped: AST validation was not green.")
            return {"execution_error": "Skipped due to AST validation failure", "logs": logs}

        sql = state.get("formatted_sql")
        if not sql:
            return {"execution_error": "Missing formatted SQL", "logs": logs}

        should_close = False
        if isinstance(self.db_target, str):
            conn = duckdb.connect(self.db_target, read_only=True)
            should_close = True
        else:
            conn = self.db_target

        try:
            logger.info("Executing query on DuckDB sandbox...")
            cursor = conn.execute(sql)
            col_names = [col[0] for col in cursor.description] if cursor.description else []
            rows = cursor.fetchall()

            # Convert row tuples to list of dictionaries
            results = [dict(zip(col_names, row)) for row in rows]
            logs.append(f"[SandboxExecutor] Execution succeeded: retrieved {len(results)} rows.")
            logger.info("Query returned %d rows.", len(results))

            return {
                "query_results": results,
                "result_columns": col_names,
                "execution_error": None,
                "logs": logs,
            }
        except Exception as exc:
            logger.error("Query execution error: %s", exc)
            logs.append(f"[SandboxExecutor] Execution failed: {exc}")
            return {
                "query_results": None,
                "result_columns": None,
                "execution_error": str(exc),
                "logs": logs,
            }
        finally:
            if should_close:
                conn.close()
