#!/usr/bin/env bash
# 客户端和资源回收程序安装到用户目录，从任务目录启动时保留调用者cwd。
set -euo pipefail
umask 077
project_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
prefix=${RAGENT_INSTALL_PREFIX:-$HOME/.local}
if [[ $prefix != /* || $prefix == *$'\n'* || $prefix == *'"'* || $prefix == *'%'* || $prefix == *'\'* ]]; then
    echo '安装路径必须是绝对路径，且不能含systemd控制字符。' >&2
    exit 1
fi
mkdir -p "$prefix/bin" "$prefix/libexec/ragent" "$prefix/share/licenses/ragent" \
    "$HOME/.config/systemd/user"
staging=$(mktemp -d "$prefix/libexec/.ragent-install-XXXXXX")
trap 'rm -rf -- "$staging"' EXIT
cmake --install "$project_dir/build" --prefix "$staging"
# 同一文件系统原子替换，正在运行的进程继续持有原inode，不覆盖已打开的ELF。
for binary in agent ragent-observe ragent-policy ragent-reaper; do
    mv -f -- "$staging/libexec/ragent/$binary" "$prefix/libexec/ragent/$binary"
done
for license in "$staging"/share/licenses/ragent/*.txt; do
    mv -f -- "$license" "$prefix/share/licenses/ragent/"
done
wrapper=$(mktemp "$prefix/bin/.ragent-XXXXXX")
printf '#!/usr/bin/env bash\nset -euo pipefail\nenv_file=%q\nclient=%q\nexport RAGENT_DOCS_HELPER=%q\n' \
    "$project_dir/.env" "$prefix/libexec/ragent/agent" "$project_dir/scripts/docs.sh" > "$wrapper"
cat >> "$wrapper" <<'WRAPPER'
# 在子Shell读取受信任的部署配置，仅将两项命令代理传给客户端。
if [[ -f $env_file ]]; then
    proxy_settings=$(
        source "$env_file" >/dev/null || exit
        printf '%s\n%s\n' "${RAGENT_COMMAND_HTTP_PROXY:-}" "${RAGENT_COMMAND_HTTPS_PROXY:-}"
    )
    mapfile -t proxy_values <<< "$proxy_settings"
    export RAGENT_COMMAND_HTTP_PROXY="${RAGENT_COMMAND_HTTP_PROXY-${proxy_values[0]:-}}"
    export RAGENT_COMMAND_HTTPS_PROXY="${RAGENT_COMMAND_HTTPS_PROXY-${proxy_values[1]:-}}"
fi
exec "$client" "$@"
WRAPPER
chmod 0755 "$wrapper"
mv -f -- "$wrapper" "$prefix/bin/ragent"
unit="$HOME/.config/systemd/user/ragent-command-reaper.service"
cat > "$unit" <<UNIT
[Unit]
Description=RAGent command resource reaper
After=ragent-sandbox-docker.service
Requires=ragent-sandbox-docker.service
[Service]
ExecStart="$prefix/libexec/ragent/ragent-reaper"
Restart=on-failure
RestartSec=2
[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload
systemctl --user enable ragent-command-reaper.service
systemctl --user restart ragent-command-reaper.service

# Bash 的登录终端和普通交互终端读取不同文件，配置可重复加载。
login_profile="$HOME/.profile"
if [[ -f $HOME/.bash_profile ]]; then
    login_profile="$HOME/.bash_profile"
elif [[ -f $HOME/.bash_login ]]; then
    login_profile="$HOME/.bash_login"
fi
bin_dir=$(printf '%s' "$prefix/bin" | sed "s/'/'\"'\"'/g")
path_rule="    *:'$bin_dir':*) ;;"
for startup_file in "$login_profile" "$HOME/.bashrc"; do
    if [[ -f $startup_file ]] && grep -Fxq -- "$path_rule" "$startup_file"; then
        continue
    fi
    cat >> "$startup_file" <<PATH_SETUP

# RAGent 客户端
case ":\${PATH-}:" in
$path_rule
    *) export PATH='$bin_dir'\${PATH:+":\$PATH"} ;;
esac
PATH_SETUP
done
printf '客户端已安装：%s/bin/ragent\n新开 Bash 终端后，在任务目录运行 ragent。\n' "$prefix"
