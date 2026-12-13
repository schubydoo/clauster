#!/usr/bin/env bash
# Prove that `--e2e-shard K/N` for K = 1..N selects every E2E test exactly once.
#
# Collects the whole suite, then each of the N shards, through scripts/e2e.sh (so the
# selection arguments are the ones the real run uses), and compares the sorted test ids.
# A test that is in no shard, or in two, makes the two lists differ and the script exits 1.
# CI runs this in every shard job before the browser run (.github/workflows/e2e.yml).
# Usage: scripts/e2e-shard-check.sh N
set -euo pipefail
cd "$(dirname "$0")/.."

total="${1:?usage: scripts/e2e-shard-check.sh N}"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# Print the sorted test ids that `--collect-only -q` selects for the given arguments. The
# id count must equal the count pytest reports ("239 tests collected", or "80/239 tests
# collected" when some are deselected), so an id line the filter does not recognize fails
# here instead of dropping out of both lists unseen.
ids() {
  local out="$work/collect" n
  scripts/e2e.sh --collect-only -q "$@" >"$out"
  grep -E '^tests/e2e/[^ ]+\.py::' "$out" | sort >"$out.ids"
  n=$(sed -nE 's/^([0-9]+)(\/[0-9]+)? tests? collected.*/\1/p' "$out")
  if [ -z "$n" ] || [ "$n" -ne "$(wc -l <"$out.ids")" ]; then
    echo "::error::collect-only $* reported '${n:-nothing}' tests but listed $(wc -l <"$out.ids") ids" >&2
    exit 1
  fi
  cat "$out.ids"
}

ids >"$work/all"
for k in $(seq 1 "$total"); do
  ids --e2e-shard "$k/$total"
done | sort >"$work/sharded"

count=$(wc -l <"$work/all")
if [ "$count" -eq 0 ]; then
  echo "::error::no E2E tests collected, so the shard plan proves nothing" >&2
  exit 1
fi
if ! diff -u "$work/all" "$work/sharded"; then
  echo "::error::the $total E2E shards do not run every test exactly once (diff above)" >&2
  exit 1
fi
echo "shard plan ok: $count tests, each in exactly one of $total shards"
