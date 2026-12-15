#!/usr/bin/env bash
# =============================================================================
# init.sh - macchiatoBot developer shell helper (source init.sh)
# =============================================================================

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
BLUE='\033[0;34m'
NC='\033[0m'

log_info() { echo -e "${BLUE}[INFO]${NC} $1"; }
log_success() { echo -e "${GREEN}[OK]${NC} $1"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }

export PYTHONUNBUFFERED=1
PYTHON_BIN=$(command -v python3 || command -v python || true)

if [ -z "$PYTHON_BIN" ]; then
    echo -e "${RED}[ERROR]${NC} Python 3.11+ not found on PATH." >&2
    return 1 2>/dev/null || exit 1
fi

ensure_uv() {
    if command -v uv >/dev/null 2>&1; then
        return 0
    fi
    log_info "uv not found; installing via pip..."
    if ! "$PYTHON_BIN" -m pip install -q uv; then
        echo -e "${RED}[ERROR]${NC} Failed to install uv. See https://docs.astral.sh/uv/getting-started/installation/" >&2
        return 1
    fi
}

if [ -f "pyproject.toml" ]; then
    ensure_uv || return 1 2>/dev/null || exit 1
    log_info "Syncing dependencies (uv sync --all-groups --all-extras)..."
    uv sync --all-groups --all-extras -q
    export PATH="$(pwd)/.venv/bin:$PATH"
    PYTHON_BIN="$(pwd)/.venv/bin/python"
    log_success "Dependencies synced"
fi

export PYTHONPATH="$(pwd)/src${PYTHONPATH:+:$PYTHONPATH}"
log_info "PYTHONPATH=$PYTHONPATH"

if [ -f ".env" ]; then
    set -a
    # shellcheck disable=SC1091
    source .env
    set +a
    log_success "Loaded .env"
fi

echo -e "${GREEN}Ready (${PYTHON_BIN})${NC}"
