#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
JAVA_BIN="${JAVA_BIN:-/usr/lib/jvm/java-11-openjdk/bin/java}"
TLA_JAR="${TLA_JAR:-$HOME/.cache/specular-lite/tla2tools-1.8.0.jar}"
TMP_META="$(mktemp -d)"
trap 'rm -rf "$TMP_META" "$SCRIPT_DIR"/*_TTrace_*' EXIT

if [[ ! -x "$JAVA_BIN" ]]; then
  JAVA_BIN="$(command -v java)"
fi
if [[ ! -f "$TLA_JAR" ]]; then
  echo "tla2tools JAR not found at $TLA_JAR" >&2
  exit 2
fi

run_one() {
  local spec="$1"
  local mode="$2"
  local expect="$3"
  local out
  set +e
  out="$("$JAVA_BIN" -XX:+UseParallelGC -cp "$TLA_JAR" tlc2.TLC \
    -workers 2 -deadlock -metadir "$TMP_META/${spec}_${mode}" \
    -config "$SCRIPT_DIR/${spec}_${mode}.cfg" "$SCRIPT_DIR/${spec}.tla" 2>&1)"
  local rc=$?
  set -e
  if [[ "$expect" == "pass" && "$rc" -ne 0 ]]; then
    echo "FAIL: ${spec} (${mode}) expected pass, got rc=$rc" >&2
    echo "$out" | tail -25 >&2
    exit 1
  fi
  if [[ "$expect" == "fail" && "$rc" -eq 0 ]]; then
    echo "FAIL: ${spec} (${mode}) expected counterexample, but passed!" >&2
    exit 1
  fi
  local states
  states="$(echo "$out" | grep -E "distinct states found" | tail -1 || true)"
  echo "OK: ${spec} (${mode}, expect=${expect}, rc=${rc}) ${states}"
}

for spec in BoxGenerationFence BoxManagedHold BoxSessionCapacity BoxE2BRecovery; do
  run_one "$spec" buggy fail
  run_one "$spec" unsafe_mutant fail
  run_one "$spec" fixed pass
done
