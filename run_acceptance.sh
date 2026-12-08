#!/usr/bin/env bash
# 21:40 夜班混排事故交付验收（固定种子，可重复运行）。
# 生成事故夹具与 5000 格/60 测次压力夹具，执行单位对齐、分流、连续段、
# 失败重试、幂等签发、补测复核闭环，并把交付物与验收报告写到 /workspace/deliverables。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${SCRIPT_DIR}/backend"

export PYTHONPATH="${SCRIPT_DIR}/backend${PYTHONPATH:+:${PYTHONPATH}}"
exec python3 -m scripts.acceptance_delivery "$@"
