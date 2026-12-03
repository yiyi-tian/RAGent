#!/usr/bin/env bash
# 本机部署：保留数据库，由当前终端监督 Python Agent 和 C 服务。
set -euo pipefail
umask 077
startup_started=$SECONDS

project_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$project_dir"

deploy=false
for argument in "$@"; do
    case "$argument" in
        --help|-h)
            echo '日常启动：bash scripts/start.sh'
            echo '首次部署或更新构建：bash scripts/start.sh --deploy'
            echo '首次部署下载并恢复预构建知识库；日常启动不安装、不构建、不调用云端检索。'
            exit 0
            ;;
        --deploy)
            deploy=true
            ;;
        *)
            echo '未知参数，使用 --help 查看帮助。' >&2
            exit 1
            ;;
    esac
done
if [[ ! -f .env ]]; then
    cp .env.example .env
    echo '已生成 .env，请填写 DeepSeek 和 Embedding 配置后再次运行。' >&2
    exit 1
fi
# .env 是由开发者维护的可信 shell 配置，不输出其中的值。
set -a
source .env
set +a
for name in RAGENT_API_KEY RAGENT_MODEL RAGENT_BASE_URL \
    RAGENT_EMBEDDING_API_KEY RAGENT_EMBEDDING_BASE_URL; do
    if [[ -z ${!name:-} ]]; then
        echo "缺少环境配置：$name" >&2
        exit 1
    fi
done
if [[ ${RAGENT_QDRANT_URL:-http://127.0.0.1:6333} != http://127.0.0.1:6333 ]]; then
    echo '本机部署脚本要求 RAGENT_QDRANT_URL=http://127.0.0.1:6333。' >&2
    exit 1
fi
if ! command -v docker >/dev/null; then
    echo '请先安装并启动 Docker。' >&2
    exit 1
fi
if ! command -v apt-get >/dev/null || ! command -v python3 >/dev/null; then
    echo '该脚本适用于已安装 Python 3 的 Ubuntu 24.04。' >&2
    exit 1
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || {
    echo '需要 Python 3.11 以上。' >&2
    exit 1
}

if [[ $deploy == true ]]; then
    missing_packages=()
    for package in build-essential cmake pkg-config libjson-c-dev libyaml-dev libcurl4-openssl-dev \
        libreadline-dev python3-venv curl coreutils passwd grep procps systemd; do
        package_status=$(dpkg-query -W -f='${Status}' "$package" 2>/dev/null || true)
        if [[ $package_status != 'install ok installed' ]]; then
            missing_packages+=("$package")
        fi
    done
    if (( ${#missing_packages[@]} )); then
        echo '安装构建依赖（需要 sudo 权限）。'
        sudo apt-get update
        sudo apt-get install -y "${missing_packages[@]}"
    fi
else
    for executable in .venv/bin/python .venv/bin/ragent-server \
        ./build/agent-server ./build/agent ./build/ragent-observe; do
        if [[ ! -x $executable ]]; then
            echo "缺少 $executable，请先运行 bash scripts/start.sh --deploy。" >&2
            exit 1
        fi
    done
fi

docker_command=(docker)
if ! docker info >/dev/null 2>&1; then
    docker_command=(sudo docker)
    "${docker_command[@]}" info >/dev/null
fi

# 在部署知识库前检查业务端口，避免连到他人运行的服务。
connection_settings=$(python3 - <<'PY'
import json
from urllib.parse import urlsplit
with open('config/agent.json') as file:
    config = json.load(file)
url = urlsplit(config['agent_url'])
if url.scheme != 'http' or url.hostname != '127.0.0.1' or url.path != '/tasks':
    raise SystemExit('配置中的 Agent 必须为本机 http://127.0.0.1:端口/tasks')
if config['host'] not in ('127.0.0.1', '0.0.0.0'):
    raise SystemExit('本机脚本要求 C 服务监听 127.0.0.1 或 0.0.0.0')
print(config['host'], config['port'], url.port or 80)
PY
)
read -r server_host server_port agent_port <<< "$connection_settings"
python3 - "$server_host" "$server_port" "$agent_port" <<'PY'
import errno
import socket
import sys

server_host, server_port, agent_port = sys.argv[1:]
if server_port == agent_port:
    raise SystemExit('C 与 Python 服务不能使用相同端口')
for host, value in ((server_host, server_port), ('127.0.0.1', agent_port)):
    port = int(value)
    if not 1 <= port <= 65535:
        raise SystemExit('配置端口必须在 1 至 65535 之间')
    with socket.socket() as listener:
        # 与实际服务保持一致，允许在上次连接处于 TIME_WAIT 时重新监听。
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((host, port))
            listener.listen(1)
        except OSError as error:
            if error.errno == errno.EADDRINUSE:
                raise SystemExit(f'端口 {port} 已占用，请先停止现有服务') from error
            raise SystemExit(f'无法监听 {host}:{port}：{error}') from error
PY

if curl --noproxy '*' -fsS --max-time 2 http://127.0.0.1:6333/healthz >/dev/null 2>&1; then
    echo '复用已就绪的本机 Qdrant。'
elif "${docker_command[@]}" container inspect ragent-qdrant >/dev/null 2>&1; then
    # 不重建已有容器，不删除或替换其挂载数据。
    "${docker_command[@]}" start ragent-qdrant >/dev/null
elif [[ $deploy == false ]]; then
    echo '未找到可复用的 Qdrant，请先运行 bash scripts/start.sh --deploy。' >&2
    exit 1
else
    "${docker_command[@]}" volume create ragent-linux-manual-qdrant >/dev/null
    "${docker_command[@]}" run -d --name ragent-qdrant --restart unless-stopped \
        -p 127.0.0.1:6333:6333 -p 127.0.0.1:6334:6334 \
        -v ragent-linux-manual-qdrant:/qdrant/storage \
        -e QDRANT__TELEMETRY_DISABLED=true \
        qdrant/qdrant@sha256:9bfc89f9914fc14876a88c05270685921a55b8877b254a98bcc1cc2f0a424cd2
fi
curl --noproxy '*' --fail --silent --show-error --retry 20 --retry-connrefused \
    --retry-delay 1 --max-time 3 http://127.0.0.1:6333/healthz >/dev/null

if [[ $deploy == true ]]; then
    python3 -m venv .venv
    .venv/bin/pip install -e '.[dev]'
    # 清除依赖探测缓存，防止 build 仍引用已失效的本机临时目录。
    cmake -S . -B build -U '*JSONC*' -U '*CURL*' -DCMAKE_BUILD_TYPE=Release \
        -DPython3_EXECUTABLE="$project_dir/.venv/bin/python"
    cmake --build build -j 2

    echo '检查预构建知识库；缺失时下载并恢复快照，不进行全量向量化。'
    .venv/bin/python -m rag.snapshot restore
fi

# 部署和日常启动均只校验本地集合，不发起付费Embedding请求。
.venv/bin/python - <<'PYTHON'
from rag.services import ServiceError, configured_services

try:
    embedding, store = configured_services()
    info = store._call("GET")
    metadata = info["result"]["config"].get("metadata", {})
    if metadata.get("ragent_manual_scope") and metadata.get("ragent_manual_complete") is not True:
        raise ValueError("英文手册入库尚未完成，请检查快照恢复状态；不会自动覆盖，请使用新集合重新恢复")
    dimension = info["result"]["config"]["params"]["vectors"]["size"]
    if embedding.model == "text-embedding-v4" and dimension != 1024:
        raise ValueError("Embedding 向量维度不匹配")
    store.ensure_collection(dimension)
    count = store._call("POST", "/points/count", {"exact": True})
    if count["result"]["count"] <= 0:
        raise ValueError("知识库为空，请使用 --deploy 恢复快照")
except (ServiceError, ValueError, KeyError, TypeError) as error:
    raise SystemExit(f"本地知识库检查失败：{error}")
PYTHON

mkdir -p artifacts
run_dir=$(mktemp -d "$project_dir/artifacts/deploy-XXXXXX")
agent_pid=''
server_pid=''
cleanup() {
    local pid
    for pid in "$server_pid" "$agent_pid"; do
        if [[ -n $pid ]]; then
            kill "$pid" 2>/dev/null || true
        fi
    done
    # 给服务有限的清理时间；仍在等待上游的进程最终强制终止。
    local attempt alive
    for ((attempt = 0; attempt < 20; attempt++)); do
        alive=false
        for pid in "$server_pid" "$agent_pid"; do
            if [[ -n $pid ]] && kill -0 "$pid" 2>/dev/null; then
                alive=true
            fi
        done
        if [[ $alive == false ]]; then
            break
        fi
        sleep .5
    done
    for pid in "$server_pid" "$agent_pid"; do
        if [[ -n $pid ]]; then
            kill -KILL "$pid" 2>/dev/null || true
            wait "$pid" 2>/dev/null || true
        fi
    done
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

wait_for_service() {
    local pid=$1 port=$2 log=$3
    local attempt
    for ((attempt = 0; attempt < 240; attempt++)); do
        if ! kill -0 "$pid" 2>/dev/null; then
            echo "服务启动失败，日志：$log" >&2
            return 1
        fi
        if .venv/bin/python - "$port" <<'PY' >/dev/null 2>&1
import http.client
import sys
connection = http.client.HTTPConnection('127.0.0.1', int(sys.argv[1]), timeout=.5)
try:
    connection.request('GET', '/health')
    response = connection.getresponse()
    if response.status != 200:
        raise SystemExit(1)
    response.read()
finally:
    connection.close()
PY
        then
            return 0
        fi
        sleep .5
    done
    echo "服务启动超时，日志：$log" >&2
    return 1
}

.venv/bin/ragent-server --model deepseek --retrieval qdrant --port "$agent_port" \
    >"$run_dir/agent.log" 2>&1 &
agent_pid=$!
wait_for_service "$agent_pid" "$agent_port" "$run_dir/agent.log"
if ! curl --noproxy '*' --fail --silent --show-error --max-time 3 \
    "http://127.0.0.1:$agent_port/ready" >/dev/null; then
    echo "Agent尚未就绪，请检查配置与检索依赖，日志：$run_dir/agent.log" >&2
    exit 1
fi
./build/agent-server --config config/agent.json >"$run_dir/server.log" 2>&1 &
server_pid=$!
wait_for_service "$server_pid" "$server_port" "$run_dir/server.log"

startup_elapsed=$((SECONDS - startup_started))
startup_hours=$((startup_elapsed / 3600))
startup_minutes=$((startup_elapsed / 60 % 60))
startup_seconds=$((startup_elapsed % 60))
if (( startup_hours > 0 )); then
    startup_duration="${startup_hours}h${startup_minutes}m${startup_seconds}s"
elif (( startup_minutes > 0 )); then
    startup_duration="${startup_minutes}m${startup_seconds}s"
else
    startup_duration="${startup_seconds}s"
fi
printf '启动耗时：%s\n' "$startup_duration" | tee "$run_dir/startup-time.txt"
echo '服务已就绪，请保持当前终端运行（Ctrl+C 终止服务）'
echo '另开 Bash 终端，在任务目录运行：'
if [[ "$server_port" == 9000 ]]; then
    echo 'ragent'
else
    printf 'ragent --host 127.0.0.1 --port %s\n' "$server_port"
fi
printf '服务日志：%s\n' "$run_dir"
# 任意服务退出时清理另一个服务；Qdrant 及其数据卷保持原状。
status=0
wait -n "$agent_pid" "$server_pid" || status=$?
echo "服务进程已退出，日志：$run_dir" >&2
if (( status == 0 )); then
    status=1
fi
exit "$status"
