#!/usr/bin/env bash
# 项目自测入口：
#   1) Python 单元 + Flask API 集成测试（未装 Flask 时 API 用例自动跳过）
#   2) 前端 JS 语法检查
#   3) 若环境变量 BASE_URL 指向已运行的服务，则追加活体端到端核验
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PY="${PYTHON:-python3}"
echo "== [1/3] Python 测试（$PY） =="
"$PY" -m unittest discover -s tests -v

echo
echo "== [2/3] 前端 JS 语法检查 =="
if command -v node >/dev/null 2>&1; then
  node --check static/js/app.js && echo "static/js/app.js 语法 OK"
else
  echo "未找到 node，跳过 JS 语法检查"
fi

if [[ -n "${BASE_URL:-}" ]]; then
  echo
  echo "== [3/3] 活体端到端核验（$BASE_URL） =="
  "$PY" scripts/e2e_check.py "$BASE_URL"
else
  echo
  echo "提示：启动服务后可运行  BASE_URL=http://127.0.0.1:5000 scripts/selftest.sh  做活体核验"
fi
