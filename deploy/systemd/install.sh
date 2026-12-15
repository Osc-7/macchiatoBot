#!/usr/bin/env bash
# Render and install macchiatoBot systemd units into /etc/systemd/system/.
#
# Usage:
#   sudo ./deploy/systemd/install.sh [OPTIONS] [MACCHIATO_ROOT] [USER]
#
# Defaults:
#   MACCHIATO_ROOT  repository root (auto-detected from this script's location)
#   USER            ${SUDO_USER:-$USER}
#
# Service selection:
#   (default)       macchiato-automation.service + macchiato.target
#   --with-feishu   also install macchiato-feishu-gateway.service
#   --with-shuiyuan also install macchiato-shuiyuan-connector.service (optional community plugin)
#   --all-services  install automation + feishu + shuiyuan
#
# Runtime drop-ins & options:
#   --dry-run               print rendered unit files without writing to /etc
#   --with-proxy            install 50-macchiato-proxy.conf HTTP(S) proxy drop-in
#   --with-resource-limits  install 50-macchiato-resource-limits.conf cgroup cap on automation
#   --with-needrestart-guard prevent Ubuntu apt/needrestart from auto-restarting macchiato-*
#   --automation-root       run macchiato-automation as root (for bash_os_user_enabled: true)
#
# Prerequisites: run `uv sync --all-extras` (or `uv sync` if automation-only) in the repo root first.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

DRY_RUN=0
WITH_FEISHU=0
WITH_SHUIYUAN=0
WITH_PROXY=0
WITH_RESOURCE_LIMITS=0
WITH_NEEDRESTART_GUARD=0
AUTOMATION_ROOT=0
RAW_ARGS=()

usage() {
  sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'
}

for a in "$@"; do
  case "$a" in
    -h|--help) usage; exit 0 ;;
    --dry-run) DRY_RUN=1 ;;
    --with-feishu) WITH_FEISHU=1 ;;
    --with-shuiyuan) WITH_SHUIYUAN=1 ;;
    --all-services) WITH_FEISHU=1; WITH_SHUIYUAN=1 ;;
    --with-proxy) WITH_PROXY=1 ;;
    --with-resource-limits) WITH_RESOURCE_LIMITS=1 ;;
    --with-needrestart-guard) WITH_NEEDRESTART_GUARD=1 ;;
    --automation-root) AUTOMATION_ROOT=1 ;;
    *) RAW_ARGS+=("$a") ;;
  esac
done
set -- ${RAW_ARGS[@]+"${RAW_ARGS[@]}"}

ROOT="${1:-$DEFAULT_ROOT}"
ROOT="$(cd "$ROOT" && pwd)"
RUN_USER="${2:-${SUDO_USER:-$USER}}"

if [[ "$AUTOMATION_ROOT" -eq 1 ]]; then
  AUTOMATION_USER=root
  AUTOMATION_GROUP=root
else
  AUTOMATION_USER="$RUN_USER"
  AUTOMATION_GROUP="$RUN_USER"
fi

SERVICES=(macchiato-automation)
if [[ "$WITH_FEISHU" -eq 1 ]]; then
  SERVICES+=(macchiato-feishu-gateway)
fi
if [[ "$WITH_SHUIYUAN" -eq 1 ]]; then
  SERVICES+=(macchiato-shuiyuan-connector)
fi

need() {
  command -v "$1" >/dev/null 2>&1 || {
    echo "Missing required command: $1" >&2
    exit 1
  }
}

need sed
if [[ "$DRY_RUN" -eq 0 ]]; then
  need sudo
fi

if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
  echo "Not found: $ROOT/.venv/bin/python — run 'uv sync' (or 'uv sync --all-extras') in $ROOT first." >&2
  exit 1
fi

render() {
  local name="$1"
  sed -e "s|__MACCHIATO_ROOT__|${ROOT}|g" \
    -e "s|__MACCHIATO_USER__|${RUN_USER}|g" \
    -e "s|__MACCHIATO_AUTOMATION_USER__|${AUTOMATION_USER}|g" \
    -e "s|__MACCHIATO_AUTOMATION_GROUP__|${AUTOMATION_GROUP}|g" \
    "$SCRIPT_DIR/${name}.service.in"
}

render_target() {
  local wants=""
  for s in "${SERVICES[@]}"; do
    wants="${wants:+${wants} }${s}.service"
  done
  cat <<EOF
[Unit]
Description=macchiatoBot services (${SERVICES[*]})
Wants=${wants}
After=network.target
EOF
}

install_service() {
  local name="$1"
  local out="/etc/systemd/system/${name}.service"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "===== $out ====="
    render "$name"
    echo
  else
    render "$name" | sudo tee "$out" >/dev/null
    echo "Wrote $out"
  fi
}

for s in "${SERVICES[@]}"; do
  install_service "$s"
done

install_proxy_dropins() {
  local src="$SCRIPT_DIR/50-macchiato-proxy.conf"
  if [[ ! -f "$src" ]]; then
    echo "Missing $src" >&2
    exit 1
  fi
  for s in "${SERVICES[@]}"; do
    local dir="/etc/systemd/system/${s}.service.d"
    local dst="${dir}/50-macchiato-proxy.conf"
    if [[ "$DRY_RUN" -eq 1 ]]; then
      echo "===== $dst (copy from 50-macchiato-proxy.conf) ====="
      cat "$src"
      echo
    else
      sudo mkdir -p "$dir"
      sudo cp "$src" "$dst"
      echo "Wrote $dst"
    fi
  done
}

if [[ "$WITH_PROXY" -eq 1 ]]; then
  install_proxy_dropins
fi

install_automation_resource_limits() {
  local src="$SCRIPT_DIR/50-macchiato-resource-limits.conf"
  if [[ ! -f "$src" ]]; then
    echo "Missing $src" >&2
    exit 1
  fi
  local dir="/etc/systemd/system/macchiato-automation.service.d"
  local dst="${dir}/50-macchiato-resource-limits.conf"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "===== $dst (copy from 50-macchiato-resource-limits.conf) ====="
    cat "$src"
    echo
  else
    sudo mkdir -p "$dir"
    sudo cp "$src" "$dst"
    echo "Wrote $dst"
  fi
}

if [[ "$WITH_RESOURCE_LIMITS" -eq 1 ]]; then
  install_automation_resource_limits
fi

install_needrestart_guard() {
  local src="$SCRIPT_DIR/60-macchiato-needrestart.conf"
  if [[ ! -f "$src" ]]; then
    echo "Missing $src" >&2
    exit 1
  fi
  local dir="/etc/needrestart/conf.d"
  local dst="${dir}/60-macchiato.conf"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "===== $dst (copy from 60-macchiato-needrestart.conf) ====="
    cat "$src"
    echo
  elif [[ -d /etc/needrestart ]]; then
    sudo mkdir -p "$dir"
    sudo cp "$src" "$dst"
    echo "Wrote $dst"
  else
    echo "No /etc/needrestart found; skipping needrestart guard."
  fi
}

if [[ "$WITH_NEEDRESTART_GUARD" -eq 1 ]]; then
  install_needrestart_guard
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "===== /etc/systemd/system/macchiato.target ====="
  render_target
  echo
else
  if [[ "$WITH_FEISHU" -eq 0 && -f /etc/systemd/system/macchiato-feishu-gateway.service ]]; then
    echo "WARNING: existing /etc/systemd/system/macchiato-feishu-gateway.service detected, but --with-feishu was not passed." >&2
    echo "         macchiato.target will NOT include feishu-gateway (re-run with --with-feishu or --all-services to keep it)." >&2
  fi
  if [[ "$WITH_SHUIYUAN" -eq 0 && -f /etc/systemd/system/macchiato-shuiyuan-connector.service ]]; then
    echo "WARNING: existing /etc/systemd/system/macchiato-shuiyuan-connector.service detected, but --with-shuiyuan was not passed." >&2
    echo "         macchiato.target will NOT include shuiyuan-connector (re-run with --with-shuiyuan or --all-services to keep it)." >&2
  fi
  render_target | sudo tee /etc/systemd/system/macchiato.target >/dev/null
  echo "Wrote /etc/systemd/system/macchiato.target"
  sudo systemctl daemon-reload
fi

echo "Done. Enable and start installed units:"
for s in "${SERVICES[@]}"; do
  echo "  sudo systemctl enable --now ${s}.service"
done
echo "Or start once via target:"
echo "  sudo systemctl start macchiato.target"
echo "Follow logs:"
echo "  journalctl -u macchiato-automation.service -f"
