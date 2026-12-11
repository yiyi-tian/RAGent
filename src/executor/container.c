#define _GNU_SOURCE
#include "executor/container.h"
#include "executor/policy.h"
#include "executor/owner.h"
#include "protocol/protocol.h"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/openat2.h>
#include <sys/syscall.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/random.h>
#include <sys/stat.h>
#include <unistd.h>

#define ARGUMENT_LIMIT 1024U

typedef struct {
    char *values[ARGUMENT_LIMIT];
    size_t count;
} Arguments;

static int append(Arguments *arguments, const char *text)
{
    if (arguments->count >= ARGUMENT_LIMIT - 1) {
        errno = E2BIG;
        return -1;
    }
    char *value = strdup(text);
    if (value == NULL) {
        return -1;
    }
    arguments->values[arguments->count++] = value;
    return 0;
}

/* 仅传入显式配置的命令代理，不继承宿主机的其他环境变量。 */
static int append_proxy_environment(Arguments *arguments)
{
    const char *settings[] = {
        "RAGENT_COMMAND_HTTP_PROXY",
        "RAGENT_COMMAND_HTTPS_PROXY",
    };
    const char *names[][2] = {
        {"HTTP_PROXY", "http_proxy"},
        {"HTTPS_PROXY", "https_proxy"},
    };
    for (size_t index = 0; index < 2; ++index) {
        const char *value = getenv(settings[index]);
        if (value == NULL || value[0] == '\0') {
            continue;
        }
        for (size_t variant = 0; variant < 2; ++variant) {
            char *entry = NULL;
            if (asprintf(&entry, "%s=%s", names[index][variant], value) < 0) {
                return -1;
            }
            int status = append(arguments, "--env");
            if (status == 0) {
                status = append(arguments, entry);
            }
            free(entry);
            if (status != 0) {
                return -1;
            }
        }
    }
    return 0;
}

static void destroy_arguments(Arguments *arguments)
{
    for (size_t index = 0; index < arguments->count; ++index) {
        free(arguments->values[index]);
    }
}

static int podman(char *const command[],
    unsigned timeout,
    int64_t deadline,
    CommandMonitor monitor,
    void *context,
    const volatile sig_atomic_t *cancelled,
    CommandResult *result)
{
    char *argv[ARGUMENT_LIMIT] = { "podman", "--remote=false" };
    size_t used = 2;
    for (size_t index = 0; command[index] != NULL; ++index) {
        if (used >= ARGUMENT_LIMIT - 1) {
            return -1;
        }
        argv[used++] = command[index];
    }
    return command_capture_monitored("/usr/bin/podman",
        argv,
        NULL,
        0,
        65536,
        command_time_left(deadline, timeout),
        -1,
        monitor,
        context,
        cancelled,
        result);
}

typedef struct {
    CommandMonitor monitor;
    void *context;
} CleanupProgress;

/* 清理仍刷新界面，但连接断开或用户取消不得提前打断容器回收。 */
static bool cleanup_progress(void *context)
{
    CleanupProgress *progress = context;
    if (progress->monitor != NULL) {
        progress->monitor(progress->context);
    }
    return true;
}

static char *mount_spec(const char *source, const char *target, bool readonly)
{
    size_t capacity = 2 * (strlen(source) + strlen(target)) + 80;
    char *spec = malloc(capacity);
    if (spec == NULL) {
        return NULL;
    }
    strcpy(spec, "type=bind,\"source=");
    char *output = spec + strlen(spec);
    for (const char *input = source; *input != '\0'; ++input) {
        if (*input == '"') {
            *output++ = '"';
        }
        *output++ = *input;
    }
    strcpy(output, "\",\"target=");
    output += strlen(output);
    for (const char *input = target; *input != '\0'; ++input) {
        if (*input == '"') {
            *output++ = '"';
        }
        *output++ = *input;
    }
    strcpy(output, readonly ? "\",readonly,bind-nonrecursive" : "\"");
    return spec;
}

/* 命令不能通过未遮蔽的硬链接改写工作区外的同一inode。 */
static int masks(Arguments *arguments,
    int directory,
    const char *mount_path,
    const char *relative,
    const char *empty,
    const char *blocked,
    const struct stat *trusted,
    unsigned depth,
    unsigned *resource_budget)
{
    if (depth > 256) {
        errno = E2BIG;
        return -1;
    }
    if (resource_budget != NULL) {
        struct stat info;
        if (fstat(directory, &info) != 0 || info.st_uid != 0 || (info.st_mode & 0022) != 0) {
            return -1;
        }
    }
    int copy = openat(directory, ".", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (copy < 0) {
        return -1;
    }
    DIR *stream = fdopendir(copy);
    if (stream == NULL) {
        close(copy);
        return -1;
    }
    int status = 0;
    for (;;) {
        errno = 0;
        struct dirent *entry = readdir(stream);
        if (entry == NULL) {
            if (errno != 0) {
                status = -1;
            }
            break;
        }
        if (strcmp(entry->d_name, ".") == 0 || strcmp(entry->d_name, "..") == 0) {
            continue;
        }
        if (resource_budget != NULL) {
            if (*resource_budget == 0) {
                status = -1;
                break;
            }
            --*resource_budget;
        }
        char path[4096];
        int length = snprintf(path, sizeof(path), "%s/%s", relative, entry->d_name);
        struct stat info;
        if (length < 0 || (size_t)length >= sizeof(path)
            || fstatat(directory, entry->d_name, &info, AT_SYMLINK_NOFOLLOW) != 0) {
            status = -1;
            break;
        }
        bool protected = policy_protected_path(entry->d_name)
            || (S_ISREG(info.st_mode) && info.st_nlink > 1)
            || (!S_ISREG(info.st_mode) && !S_ISDIR(info.st_mode) && !S_ISLNK(info.st_mode))
            || (info.st_dev == trusted->st_dev && info.st_ino == trusted->st_ino);
        if (resource_budget != NULL && (strchr(entry->d_name, '=') != NULL ||
            (protected && S_ISLNK(info.st_mode)))) {
            status = -1;
            break;
        }
        if (protected && !S_ISLNK(info.st_mode)) {
            char target[8192];
            if (snprintf(target, sizeof(target), "%s%s", mount_path, path) >= (int)sizeof(target)) {
                status = -1;
                break;
            }
            char *spec = mount_spec(S_ISDIR(info.st_mode) ? empty : blocked, target, true);
            if (spec == NULL) {
                status = -1;
                break;
            }
            status = append(arguments, "--mount");
            if (status == 0) {
                status = append(arguments, spec);
            }
            free(spec);
            if (status != 0) {
                break;
            }
        } else if (S_ISDIR(info.st_mode)) {
            struct open_how how = {
                .flags = O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC,
                .resolve = resource_budget != NULL ? RESOLVE_NO_XDEV : 0,
            };
            int child = syscall(SYS_openat2, directory, entry->d_name, &how, sizeof(how));
            if (child < 0) {
                status = -1;
                break;
            }
            status = masks(arguments, child, mount_path, path, empty, blocked, trusted, depth + 1,
                resource_budget);
            close(child);
            if (status != 0) {
                break;
            }
        }
    }
    closedir(stream);
    return status;
}

static const char *image_id(const char *value)
{
    const char *hash = strncmp(value, "sha256:", 7) == 0 ? value + 7 : value;
    if (strlen(hash) != 64 || strspn(hash, "0123456789abcdef") != 64) {
        return NULL;
    }
    return hash;
}

bool container_resolve_image(
    char image[72], CommandMonitor monitor, void *context,
    const volatile sig_atomic_t *cancelled)
{
    if (getuid() == 0 || geteuid() == 0) {
        return false;
    }
    CommandResult result;
    char *inspect[] = {
        "image",
        "inspect",
        "localhost/ragent-command-sandbox:v4",
        "--format",
        "{{.Id}}",
        NULL,
    };
    if (podman(inspect, 15000, 0, monitor, context, cancelled, &result) != 0) {
        return false;
    }
    result.output[strcspn(result.output, "\r\n")] = '\0';
    const char *hash = image_id(result.output);
    if (hash == NULL) {
        return false;
    }
    memcpy(image, hash, 65);
    return true;
}

static int failed(CommandResult *result, const char *text)
{
    memset(result, 0, sizeof(*result));
    result->code = "COMMAND_NOT_ALLOWED";
    result->exit_code = -1;
    result->output_length = strlen(text);
    memcpy(result->output, text, result->output_length + 1);
    return -1;
}

int container_command(const char *command,
    int workspace,
    const char *cwd,
    const char *expected_image, bool allow_network, int resource_fd,
    int64_t deadline,
    CommandMonitor monitor,
    void *context,
    const volatile sig_atomic_t *cancelled,
    ContainerResult *outcome)
{
    memset(outcome, 0, sizeof(*outcome));
    CommandResult *result = &outcome->command;
    if (deadline <= 0) {
        deadline = command_now_ms() + COMMAND_CONTAINER_TIMEOUT_MS;
    }
    struct stat root;
    if (fstat(workspace, &root) != 0 || !S_ISDIR(root.st_mode)) {
        return failed(result, "授权工作区不可用，未执行");
    }
    struct open_how directory_how = {
        .flags = O_PATH | O_DIRECTORY | O_CLOEXEC,
        .resolve = RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS,
    };
    int selected = (int)syscall(SYS_openat2, workspace, cwd, &directory_how, sizeof(directory_how));
    if (selected < 0) {
        return failed(result, "命令工作目录超出授权范围或不可访问，未执行");
    }
    close(selected);
    char executable[4096];
    ssize_t executable_length = readlink("/proc/self/exe", executable, sizeof(executable) - 1);
    struct stat trusted;
    if (executable_length < 0 || (size_t)executable_length >= sizeof(executable) - 1) {
        return failed(result, "无法固定执行器身份，未执行");
    }
    executable[executable_length] = '\0';
    char *parent = strrchr(executable, '/');
    if (parent == NULL) {
        return failed(result, "执行器安装路径非法，未执行");
    }
    *parent = '\0';
    if (stat(executable, &trusted) != 0
        || (trusted.st_dev == root.st_dev && trusted.st_ino == root.st_ino)) {
        return failed(result, "不能将执行器安装目录本身作为工作区，未执行");
    }
    char reference[128];
    char actual[4096];
    char directory[4096];
    snprintf(reference, sizeof(reference), "/proc/self/fd/%d", workspace);
    ssize_t actual_length = readlink(reference, actual, sizeof(actual) - 1);
    if (actual_length < 0 || (size_t)actual_length >= sizeof(actual) - 1) {
        return failed(result, "无法解析授权工作区，未执行");
    }
    actual[actual_length] = '\0';
    if (policy_workspace_reserved(actual)) {
        return failed(result, "不能将系统控制目录作为命令工作区，未执行");
    }
    json_object *policy = command_workspace_policy(command, workspace, actual, cwd);
    json_object *denial = json_object_object_get(policy, "denial_reason");
    bool valid = json_object_get_int(json_object_object_get(policy, "level")) >= 2
        && denial == NULL;
    bool exact = json_object_object_get(policy, "direct_argv") != NULL;
    if (!valid || (resource_fd >= 0 && exact)) {
        int status = failed(result, denial == NULL ?
            "该入口仅接受通过策略分析且已获本地批准的容器命令" : json_object_get_string(denial));
        json_object_put(policy);
        return status;
    }
    json_object_put(policy);
    if (getuid() == 0 || geteuid() == 0) {
        return failed(result, "命令沙箱须以普通用户启动，未执行");
    }
    CommandResult captured;
    char *inspect[] = {
        "image",
        "inspect",
        "localhost/ragent-command-sandbox:v4",
        "--format",
        "{{.Id}}",
        NULL,
    };
    if (podman(inspect, 15000, deadline, monitor, context, cancelled, &captured) != 0) {
        return failed(result, "命令运行镜像不可用，请先部署，未执行");
    }
    captured.output[strcspn(captured.output, "\r\n")] = '\0';
    const char *image = image_id(captured.output);
    if (image == NULL) {
        return failed(result, "命令运行镜像身份非法，未执行");
    }
    if (expected_image != NULL && strcmp(image, expected_image) != 0) {
        return failed(result, "命令运行镜像在确认后发生变化，批准失效，未执行");
    }
    char temporary[128];
    snprintf(
        temporary, sizeof(temporary), "/run/user/%lu/ragent-mask-XXXXXX", (unsigned long)getuid());
    if (mkdtemp(temporary) == NULL) {
        return failed(result, "无法创建受保护目录，未执行");
    }
    char blocked[4096];
    char empty[4096];
    if (snprintf(blocked, sizeof(blocked), "%s/blocked", temporary) >= (int)sizeof(blocked)
        || snprintf(empty, sizeof(empty), "%s/empty", temporary) >= (int)sizeof(empty)) {
        rmdir(temporary);
        return failed(result, "保护目录过长，未执行");
    }
    int hidden = open(blocked, O_CREAT | O_EXCL | O_WRONLY | O_CLOEXEC, 0000);
    if (hidden < 0 || mkdir(empty, 0000) != 0) {
        if (hidden >= 0) {
            close(hidden);
            unlink(blocked);
        }
        rmdir(temporary);
        return failed(result, "无法建立敏感文件遮蔽，未执行");
    }
    close(hidden);
    unsigned char random[16];
    if (getrandom(random, sizeof(random), 0) != sizeof(random)) {
        unlink(blocked);
        rmdir(empty);
        rmdir(temporary);
        return failed(result, "无法生成容器标识，未执行");
    }
    char name[80];
    strcpy(name, "ragent-command-");
    for (size_t index = 0; index < sizeof(random); ++index) {
        snprintf(name + 15 + index * 2, 3, "%02x", random[index]);
    }
    char *source = mount_spec(actual, actual, false);
    if (source == NULL) {
        unlink(blocked);
        rmdir(empty);
        rmdir(temporary);
        return failed(result, "无法构造工作区挂载，未执行");
    }
    if (snprintf(directory, sizeof(directory), "%s/%s", actual, cwd) >= (int)sizeof(directory)) {
        unlink(blocked);
        rmdir(empty);
        rmdir(temporary);
        free(source);
        return failed(result, "工作目录过长，未执行");
    }
    char package_directory[8192];
    snprintf(package_directory, sizeof(package_directory),
        "PYTHONUSERBASE=%s/.ragent-packages/python", actual);
    Arguments create = { 0 };
    char identity[64];
    snprintf(identity, sizeof(identity), "%lu:%lu", (unsigned long)getuid(),
        (unsigned long)getgid());
    const char *fixed[] = {
        "create",
        "--name",
        name,
        "--label",
        "org.ragent.command=true",
        "--network",
        allow_network && !exact ? "slirp4netns" : "none",
        "--read-only",
        "--read-only-tmpfs=false",
        "--pull=never",
        "--userns=keep-id",
        "--user",
        identity,
        "--http-proxy=false",
        "--env",
        "HOME=/tmp",
        "--workdir",
        actual,
        "--env",
        package_directory,
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges=true",
        "--memory",
        "512m",
        "--memory-swap",
        "512m",
        "--cpus",
        "1",
        "--pids-limit",
        "128",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,size=128m,mode=1777",
        "--mount",
        source,
        NULL,
    };
    int status = 0;
    for (size_t index = 0; fixed[index] != NULL; ++index) {
        if (append(&create, fixed[index]) != 0) {
            status = -1;
            break;
        }
    }
    free(source);
    if (status == 0 && allow_network && !exact) {
        status = append_proxy_environment(&create);
    }
    struct stat resource_info = {0};
    if (status == 0 && resource_fd >= 0) {
        /* 按审批时固定的目录挂载，启动后再从容器内核实设备、inode 和只读标志。 */
        char link[64];
        char resource_source[4096];
        snprintf(link, sizeof(link), "/proc/self/fd/%d", resource_fd);
        ssize_t length = readlink(link, resource_source, sizeof(resource_source) - 1);
        char *spec = NULL;
        if (length > 0 && (size_t)length < sizeof(resource_source) - 1) {
            resource_source[length] = '\0';
            if (policy_tool_directory(resource_source)) {
                spec = mount_spec(resource_source, "/mnt/ragent-input", true);
            }
        }
        if (spec == NULL || fstat(resource_fd, &resource_info) != 0 ||
            append(&create, "--mount") != 0 || append(&create, spec) != 0) {
            status = -1;
        }
        free(spec);
        if (status == 0) {
            unsigned budget = 32768;
            status = masks(&create, resource_fd, "/mnt/ragent-input", "", empty, blocked,
                &trusted, 0, &budget);
        }
    }
    if (status == 0) {
        status = masks(&create, workspace, actual, "", empty, blocked, &trusted, 0, NULL);
    }
    if (status != 0) {
        destroy_arguments(&create);
        unlink(blocked);
        rmdir(empty);
        rmdir(temporary);
        return failed(result, "无法建立完整工作区保护，未执行");
    }
    json_object *owner = owner_current();
    char owner_label[1024];
    if (owner == NULL || owner_save(temporary, owner) != 0) {
        if (owner != NULL) {
            json_object_put(owner);
        }
        destroy_arguments(&create);
        unlink(blocked);
        rmdir(empty);
        rmdir(temporary);
        return failed(result, "无法记录沙箱资源所有者，未执行");
    }
    snprintf(owner_label,
        sizeof(owner_label),
        "org.ragent.owner=%s",
        json_object_to_json_string_ext(owner, JSON_C_TO_STRING_PLAIN));
    json_object_put(owner);
    status = append(&create, "--label");
    if (status == 0) {
        status = append(&create, owner_label);
    }
    const char *tail[] = {
        image,
        "/usr/bin/sleep",
        "infinity",
        NULL,
    };
    for (size_t index = 0; status == 0 && tail[index] != NULL; ++index) {
        status = append(&create, tail[index]);
    }
    if (status != 0) {
        destroy_arguments(&create);
        failed(result, "无法完成本次授权与隔离配置，未执行");
        goto cleanup;
    }
    status = podman(create.values, COMMAND_CONTAINER_TIMEOUT_MS, deadline,
        monitor, context, cancelled, &captured);
    destroy_arguments(&create);
    if (status != 0) {
        failed(result, "容器创建失败，未执行");
        goto cleanup;
    }
    // 准备阶段共用请求剩余时限，避免冷启动被额外的10秒上限提前中断。
    char *start[] = { "start", name, NULL };
    if (podman(start, COMMAND_CONTAINER_TIMEOUT_MS, deadline,
            monitor, context, cancelled, &captured) != 0) {
        failed(result, "容器启动失败，未执行");
        status = -1;
        goto cleanup;
    }
    const char *probe = "import os,json,pathlib\n"
                        "s=os.stat('.');v=os.statvfs('/')\n"
                        "p=pathlib.Path('/sys/fs/cgroup')\n"
                        "state=pathlib.Path('/proc/self/status').read_text()\n"
                        "ok=os.getuid()>0 and bool(v.f_flag & os.ST_RDONLY)\n"
                        "ok=ok and 'CapEff:\\t0000000000000000' in state\n"
                        "ok=ok and 'NoNewPrivs:\\t1' in state and 'Seccomp:\\t2' in state\n"
                        "ok=ok and (p/'memory.max').read_text().strip()=='536870912'\n"
                        "ok=ok and (p/'pids.max').read_text().strip()=='128'\n"
                        "ok=ok and (p/'cpu.max').read_text().strip()=='100000 100000'\n"
                        "r=pathlib.Path('/mnt/ragent-input')\n"
                        "resource=r.stat() if r.is_dir() else None\n"
                        "ro=bool(os.statvfs(r).f_flag & os.ST_RDONLY) if resource else False\n"
                        "print(json.dumps(dict(ok=bool(ok),device=s.st_dev,inode=s.st_ino,"
                        "resource_dev=resource.st_dev if resource else 0,"
                        "resource_ino=resource.st_ino if resource else 0,resource_ro=ro,"
                        "uid=os.getuid(),gid=os.getgid())))\n";
    char *check[] = { "exec", name, "/usr/bin/python3", "-I", "-S", "-c", (char *)probe, NULL };
    if (podman(check, COMMAND_CONTAINER_TIMEOUT_MS, deadline,
            monitor, context, cancelled, &captured) != 0) {
        failed(result, "隔离探针不可用，未执行");
        status = -1;
        goto cleanup;
    }
    json_object *verified
        = json_parse_object((const unsigned char *)captured.output, captured.output_length);
    bool matched = verified != NULL
        && json_object_get_boolean(json_object_object_get(verified, "ok"))
        && json_object_get_int64(json_object_object_get(verified, "uid")) == getuid()
        && json_object_get_int64(json_object_object_get(verified, "gid")) == getgid()
        && (uint64_t)json_object_get_int64(json_object_object_get(verified, "device"))
            == root.st_dev
        && (uint64_t)json_object_get_int64(json_object_object_get(verified, "inode"))
            == root.st_ino;
    if (matched && resource_fd >= 0) {
        matched = json_object_get_boolean(json_object_object_get(verified, "resource_ro")) &&
            json_object_get_uint64(json_object_object_get(verified, "resource_dev")) ==
                (uint64_t)resource_info.st_dev &&
            json_object_get_uint64(json_object_object_get(verified, "resource_ino")) ==
                (uint64_t)resource_info.st_ino;
    }
    if (verified != NULL) {
        json_object_put(verified);
    }
    if (!matched) {
        failed(result, "隔离探针或工作区身份不匹配，未执行");
        status = -1;
        goto cleanup;
    }
    char *execute[] = {
        "exec",
        "--workdir",
        directory,
        name,
        "/usr/local/libexec/ragent-launcher",
        (char *)command,
        NULL,
    };
    if (*cancelled || command_time_left(deadline, 1) == 0
        || (monitor != NULL && !monitor(context))) {
        failed(result, "任务已超时、取消或连接失效，用户命令未执行");
        status = -1;
        goto cleanup;
    }
    char *argv[48] = { "podman", "--remote=false" };
    size_t argument_count = 2;
    policy = exact ? command_workspace_policy(command, workspace, actual, cwd) : NULL;
    json_object *direct = json_object_object_get(policy, "direct_argv");
    if (exact && direct == NULL) {
        json_object_put(policy);
        outcome->invoked = false;
        failed(result, "免确认规则已失效，未执行");
        status = -1;
        goto cleanup;
    }
    for (size_t index = 0; execute[index] != NULL && (!exact || index < 4); ++index) {
        argv[argument_count++] = execute[index];
    }
    if (exact) {
        for (size_t index = 0; index < json_object_array_length(direct); ++index) {
            argv[argument_count++] = (char *)json_object_get_string(
                json_object_array_get_idx(direct, index));
        }
    }
    char *with_resource = NULL;
    if (resource_fd >= 0) {
        if (asprintf(&with_resource, "export RAGENT_INPUT=/mnt/ragent-input "
                "PATH=/mnt/ragent-input/bin:$PATH\n%s", command) < 0) {
            failed(result, "无法建立只读目录环境，未执行");
            status = -1;
            goto cleanup;
        }
        argv[argument_count - 1] = with_resource;
    }
    outcome->invoked = true;
    status = command_capture_monitored("/usr/bin/podman",
        argv,
        NULL,
        0,
        65536,
        command_time_left(deadline, COMMAND_CONTAINER_TIMEOUT_MS),
        -1,
        monitor,
        context,
        cancelled,
        result);
    free(with_resource);
    json_object_put(policy);
cleanup: {
    volatile sig_atomic_t cleanup_cancelled = 0;
    CleanupProgress progress = {
        .monitor = monitor,
        .context = context,
    };
    char *remove[] = { "rm", "--force", "--time=0", "--ignore", name, NULL };
    outcome->cleanup_failed = podman(remove, 15000, 0,
        cleanup_progress, &progress, &cleanup_cancelled, &captured) != 0;
}
    // 资源清理未完成时保留所有者记录，客户端退出后由独立回收服务继续清理。
    if (outcome->cleanup_failed) {
        return -1;
    }
    bool files_removed = true;
    if (unlink(blocked) != 0) {
        files_removed = false;
    }
    if (rmdir(empty) != 0) {
        files_removed = false;
    }
    char metadata[4096];
    snprintf(metadata, sizeof(metadata), "%s/owner.json", temporary);
    if (!files_removed || unlink(metadata) != 0 || rmdir(temporary) != 0) {
        outcome->cleanup_failed = true;
        return -1;
    }
    return status;
}
