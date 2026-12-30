#!/bin/bash
# Shared by the install and upgrade callbacks after fnOS has deployed app/.
set -eo pipefail
fail() { echo "$1" > "${TRIM_TEMP_LOGFILE:?}"; exit 1; }
APP_DIR="${TRIM_APPDEST:?}/langbot"
DATA_DIR="${TRIM_DATA_SHARE_PATHS%%:*}"
DATA_DIR="${DATA_DIR:-${TRIM_PKGVAR:?}/data}"
PORT="${wizard_port:-${TRIM_SERVICE_PORT:-}}"
[[ $PORT =~ ^[1-9][0-9]{0,4}$ ]] && (( PORT <= 65535 )) || fail '请输入 1 到 65535 之间的访问端口。'
cd "$APP_DIR" || fail 'LangBot application directory missing'
[[ -s web/dist/index.html ]] || fail 'LangBot WebUI missing'
PYTHON=/var/apps/python312/target/bin/python3
NODE=/var/apps/nodejs_v22/target/bin
UV="${TRIM_APPDEST}/bin/uv-$(uname -m)"
[[ -x $PYTHON && -x $NODE/node ]] || fail '请安装 Python 3.12 和 Node.js v22。'
[[ -x $UV ]] || fail '请安装与设备架构匹配的 LangBot 安装包。'
export PATH="${NODE}:${PYTHON%/*}:$PATH"
export HOME="$DATA_DIR/.home" UV_CACHE_DIR="$DATA_DIR/.cache/uv"
export UV_PROJECT_ENVIRONMENT="$DATA_DIR/.venv" UV_PYTHON_DOWNLOADS=never
mkdir -p "$HOME" "$UV_CACHE_DIR" "$DATA_DIR"/{plugins,box,logs} || fail 'Data share not writable'
LOG="$DATA_DIR/logs/${1:?}-debug.log"
VENV_PY="$UV_PROJECT_ENVIRONMENT/bin/python"
WHEELS="$TRIM_APPDEST/wheelhouse"
install_dependencies() (
    # Export registry requirements with lock hashes so mirror selection also
    # applies to downloads whose original lock entries contain absolute URLs.
    local requirements
    requirements=$(mktemp "$HOME/requirements.XXXXXXXX") || return 1
    trap 'rm -f -- "$requirements"' EXIT
    "$UV" export --frozen --offline --no-dev --extra seekdb --extra milvus --extra valkey \
        --no-emit-project --no-emit-package langbot-plugin --python "$PYTHON" \
        --quiet > "$requirements" || return 1
    [[ -s $requirements ]] || return 1
    if [[ ! -x $VENV_PY ]]; then
        "$UV" venv --offline --python "$PYTHON" "$UV_PROJECT_ENVIRONMENT" || return 1
    fi
    if [[ -d $WHEELS ]]; then
        echo 'Installing bundled dependencies offline'
        export UV_OFFLINE=1 UV_NO_INDEX=1 UV_FIND_LINKS="$WHEELS"
        install_from_source "$requirements" --offline --no-index --find-links "$WHEELS"
    else
        local index
        for index in https://pypi.tuna.tsinghua.edu.cn/simple https://mirrors.aliyun.com/pypi/simple https://pypi.org/simple; do
            echo "Installing dependencies from $index"
            if install_from_source "$requirements" --default-index "$index"; then return 0; fi
        done
        return 1
    fi
)
install_from_source() {
    local requirements=$1
    shift
    "$UV" pip sync --python "$VENV_PY" --require-hashes "$@" "$requirements" || return 1
    "$UV" pip install --python "$VENV_PY" --no-deps "$@" -e ./sdk -e . || return 1
    "$UV" pip check --offline --python "$VENV_PY"
}
install_dependencies >> "$LOG" 2>&1 || fail "Dependency installation failed. See $LOG"
"$UV_PROJECT_ENVIRONMENT/bin/python" "$TRIM_APPDEST/configure.py" "$DATA_DIR" "$PORT" >> "$LOG" 2>&1 || fail "Port configuration failed. See $LOG"
