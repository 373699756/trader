#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${VENV_DIR:-$ROOT_DIR/.venv}"
CONFIG_PATH="${TRADER_CONFIG:-$ROOT_DIR/config/runtime.json}"
MODE=""

show_usage() {
  printf '%s\n' \
    "本地 A 股研究看板" \
    "" \
    "日常使用（不做离线研究）:" \
    "  ./run.sh                         默认启动 V1、V2、V3" \
    "  ./run.sh v2                      只启动 V2" \
    "  ./run.sh v1,v2,v3,v5             同时启动四档，可在网页上切换" \
    "  ./run.sh -h                      查看本帮助" \
    "" \
    "下载与训练:" \
    "  ./run.sh sync                    依次更新参考、历史和公司资料" \
    "  ./run.sh sync history            更新历史，自动续传" \
    "  ./run.sh sync company            更新每股最新公司字段，自动续传" \
    "  ./run.sh sync company fill       手动补采年度公告" \
    "  ./run.sh train                   使用本地历史训练 V1、V2、V3" \
    "  ./run.sh train v1,v2             使用本地历史训练 V1、V2" \
    "  ./run.sh train v5                单独训练 V5" \
    "  ./run.sh train tomorrow          训练 V1、V2、V3 的 Tomorrow 策略" \
    "  ./run.sh train d25               训练 V1、V2、V3 的 D25 策略" \
    "  ./run.sh train v3 tomorrow       只训练 V3 的 Tomorrow 策略" \
    "  ./run.sh train v2 d25            只训练 V2 的 D25 策略" \
    "  ./run.sh train v9 tomorrow       单独训练 V9 的 Tomorrow 量价研究模型" \
    "  ./run.sh train v9 d25            单独训练 V9 的 D25 量价研究模型" \
    "" \
    "本脚本不启动 V8 计算，已有冻结记录仍可查看。V9 训练可追加 --root <目录>。" \
    "档位以逗号分隔。V5 需显式启动，训练请单独执行 train v5。" \
    "未完成可重跑原命令续传，仍需处理具体失败原因。"
}

case "${1:-}" in
  help|-h|--help)
    show_usage
    exit 0
    ;;
  ""|v[0-9]*)
    COMMAND_KIND="server"
    ;;
  sync|train)
    MODE="$1"
    shift
    COMMAND_KIND="cli"
    ;;
  *)
    printf '未知命令: %s\n' "$1" >&2
    printf '日常启动直接运行: ./run.sh\n' >&2
    printf '查看全部命令: ./run.sh help\n' >&2
    exit 2
    ;;
esac

CLI_COMMAND="$MODE"
FORWARD_ARGS=("$@")
if [[ "$MODE" == "sync" ]]; then
  if (($# > 2)) || { (($# == 2)) && [[ "$1" != "company" || "$2" != "fill" ]]; } ||
    { (($# == 1)) && [[ "$1" != "history" && "$1" != "company" ]]; }; then
    printf '%s\n' '用法：./run.sh sync [history|company|company fill]。' >&2
    exit 2
  fi
elif [[ "$MODE" == "train" && "${1:-}" == "v9" ]]; then
  if [[ "${2:-}" != "tomorrow" && "${2:-}" != "d25" ]] ||
    (($# != 2 && $# != 4)) ||
    { (($# == 4)) && [[ "$3" != "--root" || -z "$4" || "$4" == -* ]]; }; then
    printf '%s\n' '用法：./run.sh train v9 <tomorrow|d25> [--root <目录>]。' >&2
    exit 2
  fi
  CLI_COMMAND="train-v9"
  FORWARD_ARGS=("${@:2}")
else
  if [[ "$MODE" == "train" && $# -gt 0 && ( "${!#}" == "tomorrow" || "${!#}" == "d25" ) ]]; then
    set -- "${@:1:$#-1}"
  fi
  if (($# > 1)); then
    printf '%s\n' '用法：./run.sh [档位列表] 或 ./run.sh train [档位列表] [tomorrow|d25]。' >&2
    exit 2
  fi
  if (($#)); then
    PROFILE_LIST="$1"
    if [[ ! "$PROFILE_LIST" =~ ^v(1|2|3|5)(,v(1|2|3|5))*$ ]]; then
      printf '%s\n' '档位列表只能包含 v1、v2、v3、v5，以逗号分隔且不得重复。' >&2
      exit 2
    fi
    IFS=',' read -r -a SELECTED_PROFILES <<< "$PROFILE_LIST"
    SEEN_PROFILES=","
    for profile in "${SELECTED_PROFILES[@]}"; do
      if [[ "$SEEN_PROFILES" == *",$profile,"* ]]; then
        printf '档位不能重复: %s\n' "$profile" >&2
        exit 2
      fi
      SEEN_PROFILES+="$profile,"
    done
    if [[ "$MODE" == "train" && "$SEEN_PROFILES" == *",v5,"* && "$PROFILE_LIST" != "v5" ]]; then
      printf '%s\n' 'V5 仅允许单独显式执行 train v5。' >&2
      exit 2
    fi
  fi
fi

find_python() {
  local candidate
  for candidate in python3; do
    if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import sys; raise SystemExit(not ((3, 10) <= sys.version_info[:2] < (3, 15)))'; then
      command -v "$candidate"
      return 0
    fi
  done
  return 1
}

if [[ "$MODE" == "sync" || "$MODE" == "train" ]]; then
  if [[ -x "$VENV_DIR/bin/python3" ]]; then
    COMMAND_PYTHON="$VENV_DIR/bin/python3"
  else
    COMMAND_PYTHON="$(find_python || true)"
  fi
  if [[ -z "$COMMAND_PYTHON" ]]; then
    printf '需要 Python 3.10-3.14，%s 尚未启动。\n' "$MODE" >&2
    exit 1
  fi
  TRADER_COMMAND_STARTED_MONOTONIC="$("$COMMAND_PYTHON" -c 'import time; print(time.monotonic())')"
  export TRADER_COMMAND_STARTED_MONOTONIC
  command_log() {
    "$COMMAND_PYTHON" "$ROOT_DIR/src/trader/infra/progress_format.py" "$@"
  }
  command_log 开始 检查运行环境
  trap 'command_log 失败 运行环境准备失败' ERR
fi

if [[ ! -x "$VENV_DIR/bin/python3" ]]; then
  PYTHON_BIN="$(find_python || true)"
  if [[ -z "$PYTHON_BIN" ]]; then
    printf '需要 Python 3.10-3.14。\n' >&2
    exit 1
  fi
  if [[ "$MODE" == "sync" || "$MODE" == "train" ]]; then
    "$PYTHON_BIN" -m venv "$VENV_DIR" 2>&1 | command_log --pipe
  else
    "$PYTHON_BIN" -m venv "$VENV_DIR"
  fi
fi

if [[ "$COMMAND_KIND" == "server" ]]; then
  ENTRYPOINT="$VENV_DIR/bin/trader-server"
else
  ENTRYPOINT="$VENV_DIR/bin/trader-cli"
fi

entrypoint_ready() {
  local header interpreter
  [[ -x "$ENTRYPOINT" && ! "$ROOT_DIR/pyproject.toml" -nt "$ENTRYPOINT" && "${FORCE_INSTALL_DEPS:-0}" != "1" ]] || return 1
  IFS= read -r header < "$ENTRYPOINT" || return 1
  case "$header" in
    "#!"*/bin/python3)
      interpreter="${header:2}"
      [[ "${interpreter%/*}" -ef "$VENV_DIR/bin" ]] || return 1
      ;;
    *) "$ENTRYPOINT" --help >/dev/null 2>&1; return ;;
  esac
  # Check the editable install without importing the entire command twice.
  "$VENV_DIR/bin/python3" -c '
import importlib.util
import os
import sys
package = importlib.util.find_spec("trader")
if package is None or not package.origin or not os.path.samefile(package.origin, sys.argv[1]):
    raise SystemExit(1)
if not all(importlib.util.find_spec(name) for name in ("flask", "werkzeug")):
    raise SystemExit(1)
' "$ROOT_DIR/src/trader/__init__.py"
}

if ! entrypoint_ready; then
  # pip 25.1.1 can raise InvalidVersion: '' while resolving extras on Python 3.14.
  if "$VENV_DIR/bin/python3" -c 'import pip, sys; raise SystemExit(not (sys.version_info[:2] == (3, 14) and int(pip.__version__.split(".", 1)[0]) < 26))'; then
    if [[ "$MODE" == "sync" || "$MODE" == "train" ]]; then
      "$VENV_DIR/bin/python3" -m pip install --disable-pip-version-check --upgrade 'pip>=26,<27' 2>&1 | command_log --pipe
    else
      "$VENV_DIR/bin/python3" -m pip install --disable-pip-version-check --upgrade 'pip>=26,<27' >&2
    fi
  fi
  # Let pip provision the build requirements declared in pyproject.toml;
  # a fresh virtual environment may contain pip without setuptools.
  if [[ "$MODE" == "sync" || "$MODE" == "train" ]]; then
    "$VENV_DIR/bin/python3" -m pip install --disable-pip-version-check -e "$ROOT_DIR" 2>&1 | command_log --pipe
  else
    "$VENV_DIR/bin/python3" -m pip install --disable-pip-version-check -e "$ROOT_DIR" >&2
  fi
fi

export TRADER_HOST="${TRADER_HOST:-127.0.0.1}"
export TRADER_PORT="${TRADER_PORT:-5000}"

if [[ "$COMMAND_KIND" == "server" ]]; then
  exec "$ENTRYPOINT" --config "$CONFIG_PATH" --no-v8 "${FORWARD_ARGS[@]}"
fi
command_log 完成 运行环境检查完成
trap - ERR
if [[ "$MODE" == "sync" ]]; then
  exec "$ENTRYPOINT" --config "$CONFIG_PATH" sync "${FORWARD_ARGS[@]}"
fi
TRAINING_MEMORY_HIGH=4608M
TRAINING_MEMORY_MAX=5120M
if [[ "$(uname -s)" == "Linux" ]]; then
  if command -v systemd-run >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
    exec systemd-run --user --scope --quiet --collect \
      --unit="trader-${MODE}-training" \
      --slice=background.slice \
      --property="MemoryHigh=$TRAINING_MEMORY_HIGH" \
      --property="MemoryMax=$TRAINING_MEMORY_MAX" \
      --property=MemorySwapMax=2048M \
      --property=CPUWeight=20 \
      --property=IOWeight=20 \
      -- "$ENTRYPOINT" --config "$CONFIG_PATH" "$CLI_COMMAND" "${FORWARD_ARGS[@]}"
  fi
  command_log 处理中 '警告：当前用户 systemd scope 不可用；训练仍使用有界资源，但不能提供 cgroup 硬隔离。'
fi
exec "$ENTRYPOINT" --config "$CONFIG_PATH" "$CLI_COMMAND" "${FORWARD_ARGS[@]}"
