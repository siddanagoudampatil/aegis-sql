# Question-interpretation evaluation

From the repository root, with the project installed:

```bash
python -m evals.run          # counts, then every question that missed its expectation
python -m evals.run --json   # every record, for comparing two versions
python -m evals.run --questions evals/phrasing.yaml
```

There are two question sets with the same format and scoring. Report them separately:

- `questions.yaml` is the fixed baseline set. Leave it unchanged so that counts stay comparable between versions.
- `phrasing.yaml` has natural wordings of supported questions, and near misses that look similar but mean something else.

Each run seeds a temporary DuckDB file and sends every question in the set through the real pipeline. It needs
no network access and leaves `data/warehouse.duckdb` alone.

This measures how well a fixed set of questions is understood. It is not a test suite: some questions are natural
wordings the parser does not support yet, and they are kept so that the gap stays visible. The set is small and
hand-written, so its percentages do not estimate accuracy on real users' questions.

## Result categories

Each question gets one outcome. The two groups have separate denominators.

| Should be answered | Meaning |
| :-- | :-- |
| `correct_answer` | Expected request, and exactly the expected rows |
| `wrong_request` | Answered, but with the wrong metrics, groupings, or tier filter |
| `wrong_answer` | Right request, wrong rows |
| `unexpected_refusal` | Refused a question it should answer |

| Should be refused | Meaning |
| :-- | :-- |
| `correct_refusal` | Refused, and the expected category is among the reasons given |
| `wrong_refusal_reason` | Refused, but not for the expected reason |
| `unexpected_answer` | Answered a question it should refuse |

`error` in either group means the pipeline raised an exception or produced neither rows nor a refusal.

The command exits with 1 if there is any `wrong_request`, `wrong_answer`, `unexpected_answer`, or `error`, because those
could mislead a user. An `unexpected_refusal` or `wrong_refusal_reason` is reported but does not fail the command.

## Adding questions

Add the wording to a case in `phrasing.yaml`, and decide the expected outcome before running it. Do not remove a
question because it fails. Refusal categories are recognized from message wording by `REFUSAL_PATTERNS` in `run.py`, so
update that table when a message changes. `tests/test_evaluation.py` recomputes the expected rows from the seed data.
