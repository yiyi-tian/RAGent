#!/usr/bin/env bash
# 以调用用户的身份准备本地 Podman，无需容器 API 套接字。
set -euo pipefail
if [[ $(id -u) == 0 ]]; then
    echo '请使用普通用户运行此脚本。' >&2
    exit 1
fi

if [[ ! -x /usr/bin/podman ]] || ! command -v slirp4netns >/dev/null; then
    sudo apt-get update
    sudo apt-get install -y podman uidmap slirp4netns fuse-overlayfs dbus-user-session
fi

user_unit="user@$(id -u).service"
control_group=$(systemctl show "$user_unit" -p ControlGroup --value)
controllers="/sys/fs/cgroup$control_group/cgroup.controllers"
if [[ -z $control_group || ! -r $controllers ]]; then
    echo '当前用户没有可用的 systemd cgroup v2 会话。' >&2
    exit 1
fi
if ! grep -qw cpu "$controllers" || ! grep -qw memory "$controllers" ||
    ! grep -qw pids "$controllers"; then
    sudo systemctl set-property "$user_unit" 'Delegate=cpu memory pids'
fi

if ! /usr/bin/podman --remote=false info --format json | python3 -c '
import json
import sys

host = json.load(sys.stdin)["host"]
ready = (
    host["security"]["rootless"]
    and host["security"]["seccompEnabled"]
    and host["cgroupVersion"] == "v2"
    and host["cgroupManager"] == "systemd"
)
sys.exit(0 if ready else 1)
'; then
    echo '命令沙箱需要 rootless Podman、seccomp 和 systemd cgroup v2。' >&2
    exit 1
fi
