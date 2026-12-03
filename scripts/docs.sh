#!/usr/bin/env bash
# 管理操作只使用当前服务项目的部署配置，工作目录仍为客户端工作区。
set -eo pipefail
project_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
if [[ -f $project_dir/.env ]]; then
    set -a
    source "$project_dir/.env"
    set +a
fi
exec "$project_dir/.venv/bin/python" -m rag.document_manage "$project_dir/config/agent.json" "$@"
