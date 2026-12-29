#!/usr/bin/env bash
# Checks the installed aegis-sql command from an empty directory, using a demo database there.
# Needs a regular install (pip install .) in the active environment.
set -euo pipefail

checkout=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"

package_dir=$(python -c 'import data, os; print(os.path.realpath(os.path.dirname(data.__file__)))')
case "$package_dir" in
  "$checkout"/data) echo "FAIL: aegis-sql is not a regular install; it runs from $package_dir" >&2; exit 1 ;;
esac
package_files=$(ls "$package_dir")

python -m data.seed_data demo.duckdb > seed.log 2>&1 || { cat seed.log >&2; exit 1; }

# check STATUS QUESTION TEXT...: the exit status must match and every TEXT must be in the output
check() {
  local expected=$1 question=$2 status=0 output text
  shift 2
  aegis-sql --db demo.duckdb --query "$question" > output.log 2>&1 || status=$?
  output=$(tr -s '[:space:]' ' ' < output.log) # undo line wrapping
  if [ "$status" -ne "$expected" ]; then
    echo "FAIL: '$question' exited $status, expected $expected" >&2; cat output.log >&2; exit 1
  fi
  for text in "$@"; do
    case "$output" in
      *"$text"*) ;;
      *) echo "FAIL: '$question' did not print: $text" >&2; cat output.log >&2; exit 1 ;;
    esac
  done
  echo "ok (exit $status): $question"
}

check 0 "Show active MRR and total revenue by customer tier" \
  "enterprise │ 5994.00 │ 118815.00 │" "growth │ 756.00 │ 3699.00 │" \
  "starter │ 137.00 │ 664.00 │" "Total records returned: 3"
check 0 "Show active MRR and total revenue for enterprise customers" \
  "│ 5994.00 │ 118815.00 │" "Total records returned: 1"
check 0 "How much do customers owe us?" "│ 695.00 │"
check 1 "MRR by customer tier and total revenue" \
  "Cannot Answer Safely" "ask 'Show mrr and revenue by customer tier'"
check 1 "Show active MRR by invoice status" \
  "Cannot Answer Safely" "can count rows of subscriptions more than once"

if [ "$(ls "$package_dir")" != "$package_files" ]; then
  echo "FAIL: the demo wrote into $package_dir" >&2; exit 1
fi
echo "ok: nothing was written to the installed package"
