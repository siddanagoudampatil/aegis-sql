# Aegis-SQL: Autonomous Semantic Copilot & Relational Text-to-SQL Engine

> **Status:** Production Milestone 1  
> **Dialect Target:** DuckDB / ANSI-SQL

---

## Quick Demo

From a checkout, with Python 3.10 or newer. No LLM, API key, or database server is needed.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install .

demo="$(mktemp -d)/demo.duckdb"
python -m data.seed_data "$demo"

aegis-sql --db "$demo" -q "Show active MRR and total revenue for enterprise customers"
aegis-sql --db "$demo" -q "How much do customers owe us?"
aegis-sql --db "$demo" -q "MRR by customer tier and total revenue"
aegis-sql --db "$demo" -q "Show active MRR by invoice status"
```

The first two are answered. The command also prints its log, join paths, and SQL.

| Question | Answer |
| :-- | :-- |
| MRR and revenue for enterprise customers | `active_mrr` 5994.00, `total_revenue` 118815.00 |
| How much do customers owe us? | `outstanding_amount` 695.00: the outstanding balance on open invoices, excluding uncollectible invoices |

The last two are refused with exit status 1, because any number would be a guess or wrong:

```
✖ Cannot Answer Safely: It is unclear whether 'by customer tier' groups every
metric; to group all of them, ask 'Show mrr and revenue by customer tier'.
Otherwise, ask for each metric separately.

✖ Cannot Answer Safely: The planned join through invoices can count rows of
subscriptions more than once, so active_mrr would be wrong. Try fewer or
different groupings.
```

The suggested wording works: `Show mrr and revenue by customer tier` returns both metrics for each tier. The second
question fails because a subscription has many invoices, so its MRR would be added once per invoice (join fanout).

---

## 1. System Overview

Aegis-SQL is an enterprise-grade autonomous Semantic Copilot and Text-to-SQL engine engineered to eliminate LLM hallucinations in database querying. Production Text-to-SQL deployments fail primarily due to three failure modes:

1. **Hallucinated Relational Joins:** LLMs guess join conditions, invent non-existent foreign keys, or generate unintentional Cartesian products ($O(N \times M)$ blowups).
2. **Drift in Metric Definitions:** LLMs guess calculation logic for critical KPIs (e.g., conflating gross contracted revenue with active Monthly Recurring Revenue or miscalculating churn denominators).
3. **Execution Sandbox Escapes:** Unconstrained LLM-generated SQL risks destructive DML/DDL mutations (`DROP`, `UPDATE`, `DELETE`) or Server-Side Request Forgery (SSRF) through database file-reading functions (`read_csv`, `httpfs`).

Aegis-SQL addresses this by **strictly decoupling semantic understanding from relational mechanics**:

- Natural language intent is mapped to **declarative, governed metrics and dimensions** specified in a Pydantic v2 semantic catalog.
- Relational join paths are resolved deterministically using a **NetworkX foreign-key dependency graph** executing Steiner-tree minimal spanning algorithms.
- Queries are compiled into ASTs and passed through an **AST validation sandbox (`sqlglot`)** before reaching the database wire protocol.
- Executed on a high-performance **DuckDB** analytical engine.

---

## 2. Architecture & Pipeline Topology

The execution lifecycle is governed by an orchestrated **LangGraph StateGraph** state machine:

```
[ User Query ]
       │
       ▼
┌───────────────────────────────────────────────────────────┐
│ 1. Semantic Resolver Node                                 │
│    • Tokenizes query & resolves canonical metrics/dims    │
│    • Matches governed business logic & filter predicates  │
│    • Identifies required warehouse table set              │
└──────────────────────────────┬────────────────────────────┘
                               │
                               ▼
┌───────────────────────────────────────────────────────────┐
│ 2. Topological Graph Pathfinder (NetworkX)                │
│    • Ingests foreign key relational schema graph          │
│    • Computes minimal Steiner tree across terminal tables │
│    • Discovers intermediate bridge tables (BFS traversal) │
│    • Example: customers -> subscriptions -> plans         │
└──────────────────────────────┬────────────────────────────┘
                               │
                               ▼
┌───────────────────────────────────────────────────────────┐
│ 3. Deterministic SQL Generator                            │
│    • Compiles SELECT, FROM, JOIN, WHERE, GROUP BY         │
│    • Enforces explicit table qualification on columns     │
└──────────────────────────────┬────────────────────────────┘
                               │
                               ▼
┌───────────────────────────────────────────────────────────┐
│ 4. SQLGlot AST Validation & Sandbox                       │
│    • Rejects non-SELECT queries (no DDL/DML mutations)    │
│    • Enforces table access whitelist                      │
│    • Blocks unsafe functions (read_csv, httpfs, system)   │
│    • Transpiles & pretty-prints DuckDB dialect            │
└──────────────────────────────┬────────────────────────────┘
                               │
                     [ Is AST Green? ]
                      ├── No  ──► [ Abort & Emit Audit Error ]
                      └── Yes ──►
                               │
                               ▼
┌───────────────────────────────────────────────────────────┐
│ 5. Sandbox Database Executor (DuckDB)                     │
│    • In-memory / OLAP vectorized query execution          │
│    • Serializes rows to structured dictionaries / Rich UI │
└───────────────────────────────────────────────────────────┘
```

---

## 3. Design Decisions & Architectural Trade-offs

### 3.1 NetworkX Steiner Tree vs. LLM Freehand Joins & Recursive SQL CTEs

- **The Problem:** When an analytical question spans multiple tables (e.g., comparing `customers` and `plans`), there is often no direct foreign key between them; an intermediate bridge entity (e.g., `subscriptions`) is required. LLMs frequently fail to infer bridge tables, hallucinate non-existent foreign keys, or select non-optimal join routes with redundant table scans.
- **Why not Recursive SQL CTEs?** Recursive CTEs querying `information_schema.table_constraints` are dialect-dependent, cannot cleanly prune cyclic dependency graphs without vendor-specific workarounds, and introduce query overhead.
- **The Decision:** Aegis-SQL extracts the schema into an undirected graph $G = (V, E)$, where vertices $V$ are warehouse tables and edges $E$ are foreign-key relations. Finding the minimal join tree across a set of requested tables $T \subseteq V$ maps to the **Steiner Minimal Tree in Graphs**. Aegis-SQL solves this via Kou-Markowsky-Berman (KMB) metric closure approximation:
  $$\text{Time Complexity: } \mathcal{O}(|T| \cdot (|V| \log |V| + |E|))$$
  This guarantees a deterministic, cyclic-safe, minimal join sequence in sub-millisecond execution time.

### 3.2 SQLGlot Compiler AST Auditing vs. Regex-Based Sanitization

- **The Problem:** Regex filtering (e.g., searching for `DROP` or `DELETE`) is trivially bypassed in SQL through comments (`/* ... */`), string literals, or obfuscated subqueries.
- **The Decision:** Aegis-SQL parses queries directly into Abstract Syntax Trees using `sqlglot`. We enforce structural invariants at the compiler level:
    1. The AST root node must be an instance of `exp.Select` or `exp.Union`.
    2. All `exp.Table` identifiers must reside in an immutable table whitelist.
    3. All function invocations (`exp.Anonymous`, `exp.Func`) are checked against a blacklist of filesystem and network-capable intrinsics (`read_parquet`, `httpfs`, `shell`, `copy`).

### 3.3 Declarative Semantic Layer vs. Direct Prompt-to-SQL

- **The Problem:** Prompts containing raw DDLs require the LLM to invent formulas for business concepts on the fly. For instance, calculating "Active MRR" requires filtering `subscriptions.status = 'active'`, and "Churn Rate" requires careful division by non-null denominators.
- **The Decision:** Business metrics and analytical dimensions are defined declaratively in YAML and validated via Pydantic v2. The semantic layer governs the calculation formula, while the LLM or semantic parser only resolves user intent to catalog keys.

---

## 4. B2B SaaS Warehouse Schema

The DuckDB operational warehouse schema models a real-world multi-tenant B2B SaaS platform:

| Table           | Primary Key | Foreign Keys                                                           | Key Edge-Case Modeling                                                                                            |
| :-------------- | :---------- | :--------------------------------------------------------------------- | :---------------------------------------------------------------------------------------------------------------- |
| `customers`     | `id`        | -                                                                      | Active, churned, and suspended lifecycle states across Starter, Growth, and Enterprise tiers.                     |
| `plans`         | `id`        | -                                                                      | Monthly and annual cadences; JSON entitlement flags.                                                              |
| `subscriptions` | `id`        | `customer_id -> customers.id`<br>`plan_id -> plans.id`                 | Historical upgrades, active contracts, and churned records with both null and populated `canceled_at` timestamps. |
| `invoices`      | `id`        | `subscription_id -> subscriptions.id`<br>`customer_id -> customers.id` | Paid, open, void, and uncollectible states; partial payments and overdue statements.                              |
| `usage_events`  | `id`        | `customer_id -> customers.id`<br>`subscription_id -> subscriptions.id` | High-frequency telemetry events (`api_call`, `compute_hour`, `export_gb`).                                        |

---

## 5. Local Setup & Quickstart

### Prerequisites

- Python 3.10+
- Linux / macOS / WSL

### 1. Initialize Virtual Environment & Install Dependencies

```bash
# Create local virtual environment
python3 -m venv .venv
source .venv/bin/activate

# Install the package, the aegis-sql command, and the test dependencies
pip install --upgrade pip
pip install -e ".[dev]"
```

### 2. Seed the DuckDB Warehouse

Execute the reproducible database seeder to create `data/warehouse.duckdb`:

```bash
python -m data.seed_data
```

Output:

```
[INFO] Applying DDL schema from data/schema.sql
[INFO] Seeded 5 plan records.
[INFO] Seeded 16 customer records.
[INFO] Seeded 20 subscription records.
[INFO] Seeded 36 invoice records.
[INFO] Seeded 40 usage event records.
[INFO] Database seeding successfully completed. Total warehouse rows: 117
```

### 3. Run the Test Suite

```bash
python -m pytest
```

CI (`.github/workflows/ci.yml`) runs the suite, both evaluations, and `scripts/smoke_cli.sh` on Linux with Python 3.10
and 3.12, using the dependency versions pinned in `.github/constraints/`.

### 4. Execute the End-to-End CLI Engine

Run analytical queries against the warehouse:

```bash
aegis-sql --query "What is our active MRR broken down by customer tier?"
```

The command works from any directory (`python main.py` is equivalent from the repo root). Without `--db` it uses the
demo warehouse, seeding it on first use. A `--db` path that does not exist is an error; it is never seeded.

The default warehouse is `data/warehouse.duckdb` inside the installed package, so its first use needs write access there.
If the environment is read-only, create the demo database elsewhere, as in the Quick Demo, and pass `--db`:
`python -m data.seed_data NEW_PATH` writes only to that path and refuses to overwrite an existing file.

Sample CLI output:

```
✔ Identified Join Path: customers -> subscriptions -> plans

✔ AST-Validated DuckDB SQL Query:
SELECT
  customers.tier AS customer_tier,
  SUM(subscriptions.mrr_amount) AS active_mrr
FROM customers
INNER JOIN subscriptions
  ON customers.id = subscriptions.customer_id
INNER JOIN plans
  ON subscriptions.plan_id = plans.id
WHERE
  subscriptions.status = 'active'
GROUP BY
  customers.tier
ORDER BY
  active_mrr DESC

✔ Database Results:
┏━━━━━━━━━━━━━━━┳━━━━━━━━━━━━┓
┃ customer_tier ┃ active_mrr ┃
┡━━━━━━━━━━━━━━━╇━━━━━━━━━━━━┩
│ enterprise    │    5994.00 │
├───────────────┼────────────┤
│ growth        │     756.00 │
├───────────────┼────────────┤
│ starter       │     137.00 │
└───────────────┴────────────┘
```

(Log lines, SQL line numbers, and the table title are omitted.)

### 5. Supported Questions

Questions are matched against phrases in `configs/semantic_catalog.yaml`; this is not general language understanding.
Every word must be a catalog phrase, a tier filter, a qualifier, or known filler (`src/agent/guards.py`). Otherwise the engine refuses
with a reason, returns no result, and the CLI exits with status 1.

| Pattern | Example |
| :-- | :-- |
| One metric | `What is our total revenue?` |
| Metric by one or more dimensions | `Show active MRR by customer tier and plan name` |
| Metric for one customer tier | `Show active MRR for enterprise customers` |
| Several metrics, as totals | `Show active MRR and churn rate` |
| Several metrics, as totals for one customer tier | `Show active MRR and total revenue for enterprise customers` |
| Several metrics by customer tier | `Show active MRR and total revenue by customer tier` |
| Count, for count metrics only | `How many active customers do we have?` |

Write dimensions after `by`, `per`, `across`, or `each`, in the singular form used in the catalog. A tier word always means
the customer's tier, not the plan's; `growth` must be written `growth customers`, `growth accounts`, or `growth tier`.

Some natural wordings map to the same requests. Each means exactly what the catalog metric computes:

- `What percentage of subscriptions were canceled?` is the churn rate: canceled subscriptions out of all subscriptions.
- `How much do customers owe us?` is the outstanding balance: open invoices only, not void or uncollectible ones.
- `How much revenue have we collected?` is total revenue.
- `current` and `currently` are accepted for MRR, outstanding balance, and active customers, which describe the state now.
  `Current revenue` or `current churn` is refused because it implies a time period.
- `along with`, `together with`, and `as well as` mean `and`. `plus` is refused because it could ask for a sum.

A qualifier such as `current` or `collected` must fit every metric in the question; see `qualifiers` in the catalog.

With several metrics, each is aggregated in its own subquery, with its own joins and filters, before the results are
merged. A tier found by only one metric is kept. A tier filter applies to every metric, so introduce it with `for`, `in`,
or `of`, and put it after the last metric or before the first. `Show active MRR for enterprise customers and total revenue`
is refused because the filter could be meant for only one of them. Groupings follow the same placement rule:
`MRR by customer tier and total revenue` is refused, with `MRR and total revenue by customer tier` as the fix.

A sum or rate with no matching rows is `NULL`, not 0; a count with no matching rows is 0. When grouping, a group with no
rows for a metric is left out, or shows `NULL` (counts included) if another metric in the question has that group.

Refused for now:

- Dates and periods, ranking and limits, growth and trends, comparisons (including two tiers), and other conditions.
- Several metrics with any other grouping, or with a tier filter and a grouping together.
- Unknown customer tiers, such as `platinum customers`.
- Groupings whose join could count a metric's rows more than once, such as MRR by invoice status or active customers by
  plan. Revenue, outstanding balance, or usage by a customer dimension *and* subscription status is also refused,
  because the planner currently picks an unsafe join path for it.
- Ambiguous column names such as `status`, and questions with no metric.

### 6. Evaluate Question Interpretation

```bash
python -m evals.run                                    # fixed question set
python -m evals.run --questions evals/phrasing.yaml    # natural wordings and near misses
```

Each command runs a fixed question set through the real pipeline on a temporary seeded database, with no network access,
and counts correct, wrong, and refused outcomes. This is separate from the test suite; see `evals/README.md`.

Results for this version, reported separately because the sets measure different things:

| Question set | Answered correctly | Refused for the expected reason | Wrong or unexpected answers |
| :-- | :-- | :-- | :-- |
| `questions.yaml` (fixed, 88 questions) | 51 / 51 | 37 / 37 | 0 / 88 |
| `phrasing.yaml` (80 questions) | 27 / 32 | 47 / 48 | 0 / 80 |

The misses in `phrasing.yaml` are five clear questions that are refused, such as `What is our MRR right now?`, and one
correct refusal that gives the wrong reason. Both sets are small and hand-written, so these are not accuracy estimates
for real users.

---

## 6. Project Layout

```
aegis-sql/
├── pyproject.toml              # Dependencies & build metadata
├── README.md                   # Systems architecture & design RFC
├── main.py                     # CLI entrypoint with Rich terminal rendering
├── configs/
│   └── semantic_catalog.yaml   # Governed metrics, dimensions, and synonym indices
├── data/
│   ├── __init__.py
│   ├── schema.sql              # DuckDB DDL with relational constraints
│   ├── seed_data.py            # Reproducible B2B SaaS dataset seeder
│   └── warehouse.duckdb        # Created by the seeder; not committed
├── src/
│   ├── __init__.py
│   ├── exceptions.py           # Domain exception taxonomy
│   ├── semantic/               # Semantic Catalog Layer
│   │   ├── __init__.py
│   │   ├── models.py           # Pydantic v2 schemas
│   │   └── loader.py           # YAML ingestion and referential integrity check
│   ├── graph/                  # Relational Schema Graph Layer
│   │   ├── __init__.py
│   │   ├── inspector.py        # DuckDB catalog & DDL AST constraint extractor
│   │   └── schema_graph.py     # NetworkX Steiner-tree & shortest pathfinder
│   ├── agent/                  # LangGraph Workflow Layer
│   │   ├── __init__.py
│   │   ├── state.py            # AegisState TypedDict definition
│   │   ├── request.py          # Validated query request: metrics, groupings, tier filter
│   │   ├── guards.py           # Refuses questions that cannot be answered exactly
│   │   ├── nodes.py            # Resolver, Pathfinder, SQLGen, Validator, Sandbox
│   │   └── pipeline.py         # StateGraph assembly & conditional compilation
│   └── utils/                  # AST Sandboxing & Transpilation
│       ├── __init__.py
│       └── ast_parser.py       # SQLGlot AST validation & query sanitation
├── .github/
│   ├── workflows/ci.yml        # Tests, evaluations, and CLI smoke test on Linux
│   └── constraints/            # Pinned dependency versions for each CI Python
├── scripts/
│   └── smoke_cli.sh            # Checks the installed command outside the checkout
├── evals/                      # Offline evaluation of question interpretation
│   ├── README.md               # Result categories and how to add questions
│   ├── questions.yaml          # Questions with expected requests, rows, or refusal categories
│   ├── phrasing.yaml           # Natural wordings and near misses, reported separately
│   └── run.py                  # Evaluation command
└── tests/
    ├── test_semantic_loader.py # Semantic catalog unit tests
    ├── test_schema_graph.py    # Topological join resolution tests
    ├── test_ast_parser.py      # AST sandbox & security boundary tests
    ├── test_pipeline_e2e.py    # End-to-end integration tests
    ├── test_evaluation.py      # Evaluation scoring and expected-value tests
    ├── test_query_request.py   # Query request, parser, and planner tests
    ├── test_exact_answers.py   # Exact-answer and refusal regression tests
    └── test_cli.py             # CLI paths, exit codes, and missing databases
```
