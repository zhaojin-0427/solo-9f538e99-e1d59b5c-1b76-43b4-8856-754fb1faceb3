#!/usr/bin/env bash
# 环拍排图台自测入口。
#   ./tests/run_selftest.sh                      # 进程内 Flask test_client 全套（无需启动服务器）
#   ./tests/run_selftest.sh --live http://127.0.0.1:8000   # 对已启动的服务（含 Docker）跑 HTTP 用例
set -euo pipefail
cd "$(dirname "$0")/.."
python3 tests/selftest.py "$@"
