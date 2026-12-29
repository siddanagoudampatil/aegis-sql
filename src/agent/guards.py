"""Safety checks that turn questions the planner cannot answer exactly into refusals.

`check_request` runs after phrase matching: every word must be matched by the catalog, be a
tier filter, be a qualifier that fits every metric, or be known filler. Anything else may change the meaning, so it is not ignored.
`check_metric_combination` limits which requests may use several metrics.
`check_metric_safety` runs after join planning: it rejects plans that would change a metric.
All return a user-facing reason, or None when the request is safe.
"""

import re
from typing import NamedTuple, get_args
from src.agent.request import CustomerTier
from src.graph.schema_graph import JoinPlan
from src.semantic.models import DimensionDefinition, MetricDefinition, SemanticCatalog


class Span(NamedTuple):
    """A phrase of the normalized question claimed by the resolver."""

    start: int
    end: int
    kind: str  # "metric", "dimension" or "tier"
    text: str


TIER_NOUNS = {"tier", "customers", "accounts"}
FILTER_WORDS = {"for", "in", "of"}
GROUPING_WORDS = {"by", "per", "across", "each", "every"}

# Words that never change what is being asked. Extend with care: an entry here is ignored.
FILLER_WORDS = GROUPING_WORDS | set(
    "a an and are break breakdown broken can could display do does down for get give grouped have how i "
    "in is many me much my number of on our overall please report s segmented show split tell the "
    "to total us we what whats with you".split()
)

DATE_WORDS = set(
    "date day days week weeks month months quarter quarters year years daily weekly monthly quarterly "
    "yearly annual annually today yesterday now current currently last previous past recent since before "
    "after during until ago ytd mtd qtd january february march april may june july august september "
    "october november december jan feb mar apr jun jul aug sep sept oct nov dec q1 q2 q3 q4 this was were".split()
)
RANKING_WORDS = set(
    "top bottom highest lowest best worst most least largest smallest biggest first limit rank ranked ranking".split()
)
TREND_WORDS = set("growth growing grew grow trend trends trending change changed increase decrease decline".split())
COMPARISON_WORDS = set("compare compared comparing comparison versus vs against than difference between".split())


def _quote(words: list[str]) -> str:
    return ", ".join(f"'{w}'" for w in words)


def check_request(
    query: str,
    text: str,
    spans: list[Span],
    metrics: list[MetricDefinition],
    dimensions: list[DimensionDefinition],
    tiers: list[str],
    catalog: SemanticCatalog,
) -> str | None:
    """Explains why a question is not fully understood, or returns None if it is."""
    tokens: list[tuple[str, Span | None]] = []
    for match in re.finditer(r"\S+", text):
        span = next((s for s in spans if s.start <= match.start() < s.end), None)
        if span is None:
            tokens.append((match.group(), None))
        elif not tokens or tokens[-1][1] is not span:
            tokens.append((span.text, span))

    reasons: list[str] = []
    unknown: list[str] = []
    for i, (word, span) in enumerate(tokens):
        # A qualifier must fit every metric, and must not describe some other word after it
        if metrics and all(word in m.qualifiers for m in metrics):
            next_word, next_span = tokens[i + 1] if i + 1 < len(tokens) else ("", None)
            before_metric = next_span is not None and next_span.kind == "metric"
            before_filler = next_span is None and (not next_word or next_word in FILLER_WORDS)
            if before_metric or before_filler:
                continue
        if span is None and word not in FILLER_WORDS:
            unknown.append(word)

    if len(tiers) > 1:
        reasons.append("Tier comparisons are not supported; ask for the metric 'by customer tier' instead.")
    for label, vocabulary in (
        ("Date filters and time periods", DATE_WORDS),
        ("Ranking and limits", RANKING_WORDS),
        ("Growth and trend questions", TREND_WORDS),
        ("Comparisons", COMPARISON_WORDS),
    ):
        found = [w for w in unknown if w in vocabulary or (vocabulary is DATE_WORDS and re.fullmatch(r"(19|20)\d\d", w))]
        if found:
            reasons.append(f"{label} are not supported (found {_quote(found)}).")
            unknown = [w for w in unknown if w not in found]
            if "growth" in found:
                reasons.append("To filter by the Growth tier, write 'growth customers'.")
    unknown_tier_nouns: set[int] = set()
    for i, ((word, span), (noun, _)) in enumerate(zip(tokens, tokens[1:])):
        if span is None and word in unknown and word.isalpha() and noun in TIER_NOUNS:
            known = ", ".join(get_args(CustomerTier))
            reasons.append(f"'{word}' is not a known customer tier. Known tiers: {known}.")
            unknown = [w for w in unknown if w not in (word, noun)]
            unknown_tier_nouns.add(i + 1)
    if unknown:
        reasons.append(f"These words were not understood: {_quote(unknown)}.")
    operators = re.findall(r"[<>=≠≤≥]+|!=", query)
    if operators:
        reasons.append(f"Conditions are not supported (found {_quote(operators)}).")

    if not metrics:
        reasons.append(f"No metric was recognized. Available metrics: {', '.join(sorted(catalog.metrics))}.")
    if re.search(r"\b(how many|number of)\b", text) and any(
        not m.aggregation_type.startswith("count") for m in metrics
    ):
        reasons.append("The question asks for a count, but the matched metric is not a count.")

    # A dimension must be asked for as a grouping, and a grouping word must lead to a dimension.
    grouped: set[int] = set()
    for i, (word, span) in enumerate(tokens):
        before = i - 1
        while before >= 0 and tokens[before][0] in {"and", "the", "our"}:
            before -= 1
        after = i + 1
        while after < len(tokens) and tokens[after][0] in GROUPING_WORDS | {"the", "our"}:
            after += 1
        if span and span.kind == "dimension":
            breakdown = word.endswith("breakdown") or tokens[i + 1 : i + 2] == [("breakdown", None)]
            if breakdown or (before >= 0 and (tokens[before][0] in GROUPING_WORDS or before in grouped)):
                grouped.add(i)
            elif i not in unknown_tier_nouns:
                reasons.append(f"'{word}' names a grouping; write 'by {word}' to group by it.")
        elif span is None and word in GROUPING_WORDS:
            target = tokens[after][1] if after < len(tokens) else None
            if target is None or target.kind != "dimension":
                available = ", ".join(sorted(catalog.dimensions))
                reasons.append(f"No grouping was recognized after '{word}'. Available groupings: {available}.")

    # With several metrics, a tier beside one of them may be meant for that metric alone.
    metric_positions = [i for i, (_, span) in enumerate(tokens) if span and span.kind == "metric"]
    if len(metrics) > 1:
        for i, (word, span) in enumerate(tokens):
            if span and span.kind == "tier":
                before = i - 1
                while before >= 0 and tokens[before][0] in {"the", "our"}:
                    before -= 1
                introduced = before >= 0 and tokens[before][0] in FILTER_WORDS
                if not introduced or metric_positions[0] < i < metric_positions[-1]:
                    reasons.append(
                        f"It is unclear which metrics '{word}' applies to; "
                        f"to filter all of them, end the question with 'for {word.split()[0]} customers'."
                    )

    # Likewise, a tier grouping between metrics may be meant only for those before it. It is clear
    # if the grouping also comes after the last metric or before the first.
    if len(metrics) > 1 and not tiers and [(d.table, d.column) for d in dimensions] == [("customers", "tier")]:
        groupings = [i for i, (_, span) in enumerate(tokens) if span and span.kind == "dimension"]
        if all(metric_positions[0] < i < metric_positions[-1] for i in groupings):
            phrases = " and ".join(dict.fromkeys(tokens[i][0] for i in metric_positions))
            reasons.append(
                "It is unclear whether 'by customer tier' groups every metric; to group all of them, "
                f"ask 'Show {phrases} by customer tier'. Otherwise, ask for each metric separately."
            )

    # A bare column name such as 'status' belongs to several dimensions.
    for span in spans:
        owners = [d.name for d in catalog.dimensions.values() if d.column == span.text]
        aliased = any(span.text in (a.lower() for a in d.aliases) for d in catalog.dimensions.values())
        if span.kind == "dimension" and len(owners) > 1 and not aliased:
            reasons.append(f"'{span.text}' is ambiguous; use one of: {', '.join(owners)}.")

    # Tier words filter customers.tier, but plans have tiers too.
    if any(d.table == "plans" for d in dimensions):
        for span in spans:
            if span.kind == "tier" and not span.text.endswith(("customers", "accounts")):
                tier = span.text.split()[0]
                reasons.append(f"'{span.text}' could mean a customer or a plan tier; write '{tier} customers'.")

    return " ".join(dict.fromkeys(reasons)) or None


def check_metric_combination(dimensions: list[DimensionDefinition], filter_predicates: list[str]) -> str | None:
    """Explains why several metrics cannot be combined for this request, or returns None if they can."""
    if filter_predicates and dimensions:
        return (
            "Several metrics cannot be filtered and grouped in one question. "
            "Use either 'by customer tier' or a single tier such as 'for enterprise customers'."
        )
    if any((d.table, d.column) != ("customers", "tier") for d in dimensions):
        return (
            "Several metrics can only be totaled or grouped by customer tier. "
            "Ask for each metric in a separate question to use other groupings."
        )
    return None


def check_metric_safety(metrics: list[MetricDefinition], plan: JoinPlan) -> str | None:
    """Explains why a join plan would change a metric's value, or returns None if it is safe."""
    if plan.ambiguous_joins:
        return f"More than one foreign key links {', '.join(plan.ambiguous_joins)}, so the join is ambiguous."

    for metric in metrics:
        multiplying = plan.multiplying_tables(metric.target_table)
        if multiplying:
            return (
                f"The planned join through {', '.join(multiplying)} can count rows of {metric.target_table} "
                f"more than once, so {metric.name} would be wrong. Try fewer or different groupings."
            )
    return None
