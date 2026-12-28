#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
JAVA_BIN="${JAVA_BIN:-/usr/lib/jvm/java-11-openjdk/bin/java}"
TLA_JAR="${TLA_JAR:-$HOME/.cache/specular-lite/tla2tools-1.8.0.jar}"
TMP_META="$(mktemp -d)"
trap 'rm -rf "$TMP_META"' EXIT

if [[ ! -x "$JAVA_BIN" ]]; then
  JAVA_BIN="$(command -v java)"
fi
if [[ ! -f "$TLA_JAR" ]]; then
  echo "tla2tools JAR not found at $TLA_JAR" >&2
  exit 2
fi

# Keep TLC's generated traces out of the checkout, including concurrent runs.
cp "$SCRIPT_DIR"/*.tla "$SCRIPT_DIR"/*.cfg "$TMP_META"/

run_one() {
  local spec="$1"
  local mode="$2"
  local expect="$3"
  local out violation
  set +e
  out="$("$JAVA_BIN" -XX:+UseParallelGC -cp "$TLA_JAR" tlc2.TLC \
    -workers 2 -deadlock -metadir "$TMP_META/${spec}_${mode}" \
    -config "$TMP_META/${spec}_${mode}.cfg" "$TMP_META/${spec}.tla" 2>&1)"
  local rc=$?
  set -e
  if [[ "$expect" == "pass" && "$rc" -ne 0 ]]; then
    echo "FAIL: ${spec} (${mode}) expected pass, got rc=$rc" >&2
    echo "$out" | tail -25 >&2
    exit 1
  fi
  if [[ "$expect" == "fail" ]]; then
    # TLC 1.8 exits 12 on a safety violation. A bad config, parse error or
    # failed JVM must not count as a successful negative test.
    violation="$(sed -nE 's/^Error: Invariant ([[:alnum:]_]+) is violated\.$/\1/p' <<<"$out" | head -1)"
    if [[ "$rc" -ne 12 || -z "$violation" ]]; then
      echo "FAIL: ${spec} (${mode}) expected invariant violation, got rc=$rc" >&2
      tail -25 <<<"$out" >&2
      exit 1
    fi
    if [[ "$spec" == "BoxSessionReceipt" ]]; then
      case "$mode/$violation" in
        buggy/ReceiptBound|unsafe_mutant/ReplacementIntact|unsafe_mutant/RetirementIntact) ;;
        *) echo "FAIL: unexpected ${mode} counterexample: $violation" >&2; exit 1 ;;
      esac
    fi
    expect="$violation"
  fi
  local states
  states="$(grep -E "distinct states found" <<<"$out" | tail -1 || true)"
  if [[ -z "$states" ]]; then
    echo "FAIL: ${spec} (${mode}) did not report an explored state space" >&2
    exit 1
  fi
  echo "OK: ${spec} (${mode}, expect=${expect}, rc=${rc}) ${states}"
}

for spec in BoxGenerationFence BoxManagedHold BoxSessionCapacity BoxE2BRecovery BoxSessionReceipt; do
  run_one "$spec" buggy fail
  run_one "$spec" unsafe_mutant fail
  run_one "$spec" fixed pass
done
