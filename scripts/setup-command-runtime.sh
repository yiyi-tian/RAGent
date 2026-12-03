#!/usr/bin/env bash
# 使用官方Ubuntu基础文件系统，避免依赖Docker Hub；命令容器与原有服务分开。
set -euo pipefail
umask 077
project_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$project_dir"
missing_packages=()
for package in build-essential cmake pkg-config libjson-c-dev libyaml-dev libcurl4-openssl-dev \
    libreadline-dev curl; do
    package_status=$(dpkg-query -W -f='${Status}' "$package" 2>/dev/null || true)
    if [[ $package_status != 'install ok installed' ]]; then
        missing_packages+=("$package")
    fi
done
if (( ${#missing_packages[@]} )); then
    sudo apt-get update
    sudo apt-get install -y "${missing_packages[@]}"
fi
python_executable="$project_dir/.venv/bin/python"
if [[ ! -x $python_executable ]]; then
    python_executable=$(command -v python3)
fi
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release \
    -DPython3_EXECUTABLE="$python_executable"
cmake --build build -j 2
bash scripts/setup-sandbox.sh
socket_path="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/ragent-sandbox-docker.sock"
control_group=$(systemctl --user show ragent-sandbox-docker.service -p ControlGroup --value)
if ! python3 - "$control_group" <<'PYTHON'
from pathlib import Path
import sys
controllers = Path("/sys/fs/cgroup" + sys.argv[1]) / "cgroup.controllers"
raise SystemExit(0 if {"cpu", "memory", "pids"} <= set(controllers.read_text().split()) else 1)
PYTHON
then
    sudo systemctl set-property "user@$(id -u).service" 'Delegate=cpu memory pids'
    systemctl --user restart ragent-sandbox-docker.service
fi
# 委派变更可能刚刚重启daemon，等待API可用后再导入镜像。
for attempt in {1..60}; do
    if docker --host "unix://$socket_path" info >/dev/null 2>&1; then
        break
    fi
    sleep 1
done
docker --host "unix://$socket_path" info >/dev/null
if [[ $(uname -m) != x86_64 ]]; then
    echo '当前固定基础镜像仅验证Ubuntu 24.04 amd64。' >&2
    exit 1
fi
mkdir -p artifacts/command-runtime
archive=artifacts/command-runtime/ubuntu-base-24.04.5-base-amd64.tar.gz
checksum=e77b6f10c2590cef872b33ee9f635a0e3fd1f57fb074c0e52b5c7f56147a0c86
if [[ ! -f $archive ]]; then
    curl --fail --location --max-time 180 \
        https://cdimage.ubuntu.com/ubuntu-base/releases/24.04/release/ubuntu-base-24.04.5-base-amd64.tar.gz \
        --output "$archive"
fi
printf '%s  %s\n' "$checksum" "$archive" | sha256sum --check --status
docker --host "unix://$socket_path" import \
    --change "LABEL org.ragent.base.sha256=$checksum" \
    "$archive" ragent-ubuntu-base:24.04.5 >/dev/null
context=$(mktemp -d "$project_dir/artifacts/command-runtime/context-XXXXXX")
trap 'rm -rf -- "$context"' EXIT
cp build/ragent-launcher "$context/"
docker --host "unix://$socket_path" build \
    --build-arg HTTP_PROXY --build-arg HTTPS_PROXY --build-arg NO_PROXY \
    -f sandbox/commands.Dockerfile -t ragent-command-sandbox:v3 "$context"

bash scripts/install-client.sh
