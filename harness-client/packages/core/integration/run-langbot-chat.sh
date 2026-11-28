#!/bin/sh
# Run against an existing LangBot checkout and its frozen test environment.
set -eu
backend=$(cd "${1:?Usage: sh run-langbot-chat.sh /path/to/LangBot}" && pwd)
here=$(cd "$(dirname "$0")" && pwd)
export HARNESS_TS_TRANSPORT="$here/../dist/transport.js"
export HARNESS_PRODUCT_SMOKE="$here/langbot-chat.mjs"
export HARNESS_NODE_REAL=$(command -v node)
test -f "$HARNESS_TS_TRANSPORT"

# Reuse LangBot's socket/DB fixture without modifying its checkout. Only
# substitute the Node entry point for this one integration test.
shim=$(mktemp -d "${TMPDIR:-/tmp}/harness-chat.XXXXXXXX")
trap 'rm -rf "$shim"' EXIT
cat > "$shim/node" <<'EOF'
#!/bin/sh
case "${1-}" in
  */tests/integration/harness/client-smoke.mjs) shift; exec "$HARNESS_NODE_REAL" "$HARNESS_PRODUCT_SMOKE" "$@" ;;
  *) exec "$HARNESS_NODE_REAL" "$@" ;;
esac
EOF
chmod +x "$shim/node"
cd "$backend"
PATH="$shim:$PATH" uv run --frozen pytest tests/integration/harness/test_harness_client.py -q
