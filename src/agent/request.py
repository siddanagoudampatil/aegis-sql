"""Validated query request passed from question resolution to SQL planning.

A `QueryRequest` holds only catalog IDs and known filter values, never question text or SQL,
so planning does not depend on how a question was worded.
"""

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator
from src.exceptions import DimensionNotFoundError, MetricNotFoundError
from src.semantic.models import DimensionDefinition, MetricDefinition, SemanticCatalog

CustomerTier = Literal["starter", "growth", "enterprise"]


class CustomerTierFilter(BaseModel):
    """Restricts every metric in a request to customers of one tier."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tier: CustomerTier

    @property
    def predicate(self) -> str:
        """SQL condition. `tier` is one of a fixed set of values, so it is safe to embed."""
        return f"customers.tier = '{self.tier}'"


class QueryRequest(BaseModel):
    """What to compute: metric IDs, grouping dimension IDs, and at most one customer-tier filter."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    metrics: tuple[str, ...] = Field(min_length=1)
    dimensions: tuple[str, ...] = ()
    filters: tuple[CustomerTierFilter, ...] = Field(default=(), max_length=1)

    @field_validator("metrics", "dimensions")
    @classmethod
    def reject_duplicates(cls, ids: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(ids)) != len(ids):
            raise ValueError(f"duplicate IDs: {ids}")
        return ids

    @property
    def filter_predicates(self) -> list[str]:
        return [f.predicate for f in self.filters]

    def metric_definitions(self, catalog: SemanticCatalog) -> list[MetricDefinition]:
        """Looks up metrics by canonical name. Raises MetricNotFoundError for any other name."""
        by_name = {m.name: m for m in catalog.metrics.values()}
        unknown = [name for name in self.metrics if name not in by_name]
        if unknown:
            raise MetricNotFoundError(f"Unknown metrics: {unknown}. Available metrics: {sorted(by_name)}")
        return [by_name[name] for name in self.metrics]

    def dimension_definitions(self, catalog: SemanticCatalog) -> list[DimensionDefinition]:
        """Looks up dimensions by canonical name. Raises DimensionNotFoundError for any other name."""
        by_name = {d.name: d for d in catalog.dimensions.values()}
        unknown = [name for name in self.dimensions if name not in by_name]
        if unknown:
            raise DimensionNotFoundError(f"Unknown dimensions: {unknown}. Available dimensions: {sorted(by_name)}")
        return [by_name[name] for name in self.dimensions]
