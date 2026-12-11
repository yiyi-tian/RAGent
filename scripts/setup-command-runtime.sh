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
base_image=localhost/ragent-ubuntu-base:24.04.5
installed_checksum=$(/usr/bin/podman --remote=false image inspect \
    --format '{{index .Config.Labels "org.ragent.base.sha256"}}' "$base_image" \
    2>/dev/null || true)
if [[ $installed_checksum != "$checksum" ]]; then
    /usr/bin/podman --remote=false import \
        --change "LABEL org.ragent.base.sha256=$checksum" "$archive" "$base_image" >/dev/null
fi
context=$(mktemp -d "$project_dir/artifacts/command-runtime/context-XXXXXX")
trap 'rm -rf -- "$context"' EXIT
cp build/ragent-launcher "$context/"
sandbox_image=localhost/ragent-command-sandbox:v4
/usr/bin/podman --remote=false build --pull=never \
    --build-arg HTTP_PROXY --build-arg HTTPS_PROXY --build-arg NO_PROXY \
    -f sandbox/commands.Dockerfile -t "$sandbox_image" "$context"

# 原生 overlay 首次使用 keep-id 时需重映射镜像层，在部署阶段完成。
user_id=$(id -u)
group_id=$(id -g)
echo '正在验证命令镜像的用户映射，首次部署可能需要几分钟。'
actual_uid=$(/usr/bin/podman --remote=false run --rm --pull=never --network none \
    --userns=keep-id --user "$user_id:$group_id" --read-only \
    --entrypoint /usr/bin/id "$sandbox_image" -u)
if [[ $actual_uid != "$user_id" ]]; then
    echo '命令镜像的运行用户与启动用户不一致。' >&2
    exit 1
fi

bash scripts/install-client.sh
