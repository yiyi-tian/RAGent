#define _GNU_SOURCE
#include "executor/local.h"
#include "client/terminal.h"
#include "executor/command.h"
#include "executor/container.h"
#include "executor/policy.h"
#include "executor/whitelist.h"

#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/openat2.h>
#include <poll.h>
#include <pwd.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

static json_object *result(const char *status, const char *text, const char *effect)
{
    json_object *value = json_object_new_object();
    json_object_object_add(value, "status", json_object_new_string(status));
    json_object_object_add(value, "text", json_object_new_string(text));
    json_object_object_add(value, "effect", json_object_new_string(effect));
    json_object_object_add(value, "execution", json_object_new_string("not_started"));
    json_object_object_add(value, "output_truncated", json_object_new_boolean(false));
    return value;
}

static json_object *policy_denial(const char *command, const char *reason, json_object *policy)
{
    char detail[2048];
    snprintf(detail, sizeof(detail), "%s", reason);
    json_object *operand = policy == NULL ? NULL : json_object_object_get(policy, "denial_operand");
    if (operand != NULL) {
        size_t length = (size_t)json_object_get_string_len(operand);
        size_t shown = length > 256 ? 256 : length;
        char *text = terminal_text((const unsigned char *)json_object_get_string(operand), shown);
        if (text != NULL) {
            snprintf(detail, sizeof(detail), "%s\n命中操作数：%s%s", reason, text,
                shown < length ? "…" : "");
            free(text);
        }
    }
    fputs("本地策略拦截的命令：\n", stderr);
    terminal_command_write(stderr, (const unsigned char *)command, strlen(command));
    fprintf(stderr, "\n%s\n", detail);
    fflush(stderr);
    json_object *error = result("failed", detail, "none");
    json_object_object_add(error, "code", json_object_new_string("COMMAND_NOT_ALLOWED"));
    return error;
}

/* 固定对象身份后再询问。仅接受工具目录或普通用户文件，不跟随任何符号链接。 */
static int open_external_operand(const char *path, bool list)
{
    struct passwd *user = getpwuid(getuid());
    if (user == NULL || path[0] != '/' || path[strlen(path) - 1] == '/' ||
        strpbrk(path, "=\r\n\t") != NULL || strstr(path, "//") != NULL ||
        strstr(path, "/.") != NULL || policy_protected_path(path)) {
        return -1;
    }
    const char *roots[] = {
        user->pw_dir,
        "/tmp",
        "/usr",
        "/opt",
    };
    int fd = -1;
    for (size_t index = 0; index < sizeof(roots) / sizeof(roots[0]); ++index) {
        size_t length = strlen(roots[index]);
        if (strncmp(path, roots[index], length) != 0 || path[length] != '/') {
            continue;
        }
        int base = open(roots[index], O_PATH | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
        if (base < 0) {
            return -1;
        }
        struct open_how how = {
            .flags = O_PATH | O_CLOEXEC,
            .resolve = RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_XDEV,
        };
        fd = syscall(SYS_openat2, base, path + length + 1, &how, sizeof(how));
        close(base);
        break;
    }
    if (fd < 0) {
        return -1;
    }
    struct stat info;
    if (fstat(fd, &info) != 0 ||
        (list ? !S_ISDIR(info.st_mode) : !S_ISREG(info.st_mode) || info.st_nlink != 1)) {
        close(fd);
        return -1;
    }
    return fd;
}

typedef struct {
    const char *command;
    json_object *policy;
    bool management;
    bool *task_grant;
    LocalInputWait input_wait;
    void *context;
    int64_t deadline;
} CommandApproval;

static bool show_command(const CommandApproval *approval)
{
    fputs("即将执行：\n", stderr);
    if (terminal_command_write(stderr, (const unsigned char *)approval->command,
            strlen(approval->command)) < 0) {
        return false;
    }
    if (json_object_get_boolean(json_object_object_get(approval->policy, "external_read"))) {
        return fputc('\n', stderr) != EOF;
    }
    int level = json_object_get_int(json_object_object_get(approval->policy, "level"));
    const char *risk = "高";
    if (level == 1) {
        risk = "低";
    } else if (level == 2) {
        risk = "中";
    }
    fprintf(stderr, "\n[风险：%s]", risk);
    json_object *risks = json_object_object_get(approval->policy, "risks");
    if (json_object_array_length(risks) == 0) {
        fputs("只读观察", stderr);
    }
    for (size_t index = 0; index < json_object_array_length(risks); ++index) {
        if (index > 0) {
            fputs("；", stderr);
        }
        const char *reason = json_object_get_string(json_object_array_get_idx(risks, index));
        if (terminal_write(stderr, (const unsigned char *)reason, strlen(reason)) < 0) {
            return false;
        }
    }
    return fputc('\n', stderr) != EOF;
}

/* 原地归一化全角ASCII与中文空格，保留“是”“否”等中文输入。 */
static void normalize_confirmation(char *line)
{
    unsigned char *read = (unsigned char *)line;
    unsigned char *write = read;
    while (*read != '\0') {
        if (read[0] == 0xef && read[1] == 0xbc && read[2] >= 0x81 && read[2] <= 0xbf) {
            *write++ = (unsigned char)(read[2] - 0x81 + 0x21);
            read += 3;
        } else if (read[0] == 0xef && read[1] == 0xbd &&
            read[2] >= 0x80 && read[2] <= 0x9e) {
            *write++ = (unsigned char)(read[2] - 0x80 + 0x60);
            read += 3;
        } else if (read[0] == 0xe3 && read[1] == 0x80 && read[2] == 0x80) {
            *write++ = ' ';
            read += 3;
        } else {
            *write++ = *read++;
        }
    }
    *write = '\0';
}

/* 超长输入整行丢弃，避免剩余字节成为下一次批准；计时只排除此处的输入等待。 */
static int confirmation_input(const CommandApproval *approval, char *line, size_t capacity)
{
    struct pollfd input = {
        .fd = STDIN_FILENO,
        .events = POLLIN,
    };
    if (approval->input_wait != NULL) {
        approval->input_wait(approval->context, true);
    }
    int status = -1;
    if (poll(&input, 1, (int)command_time_left(approval->deadline, 900000)) == 1 &&
        fgets(line, (int)capacity, stdin) != NULL) {
        status = 0;
        if (strchr(line, '\n') == NULL) {
            int byte;
            do {
                byte = getchar();
            } while (byte != '\n' && byte != EOF);
            status = 1;
        }
    }
    if (approval->input_wait != NULL) {
        approval->input_wait(approval->context, false);
    }
    return status;
}

static bool confirm(const CommandApproval *approval, const volatile sig_atomic_t *cancelled)
{
    while (!*cancelled) {
        const char *prompt = "是否执行？[y/N]（输入后按回车） ";
        if (approval->management) {
            prompt = "是否修改白名单？[y/N]（输入后按回车） ";
        }
        if (approval->task_grant != NULL) {
            prompt = "是否执行？[y/N/task]（task 授权本任务后续断网容器编辑和运行） ";
        }
        fputs(prompt, stderr);
        if (fflush(stderr) != 0) {
            return false;
        }
        char line[64];
        int input_status = confirmation_input(approval, line, sizeof(line));
        if (input_status < 0) {
            return false;
        }
        if (input_status > 0) {
            fputs("输入过长，请重新确认。\n", stderr);
            continue;
        }
        normalize_confirmation(line);
        char *start = line;
        while (isspace((unsigned char)*start)) {
            ++start;
        }
        size_t length = strlen(start);
        while (length > 0 && isspace((unsigned char)start[length - 1])) {
            start[--length] = '\0';
        }
        for (size_t index = 0; index < length; ++index) {
            if ((unsigned char)start[index] < 128) {
                start[index] = (char)tolower((unsigned char)start[index]);
            }
        }
        if (approval->task_grant != NULL && strcmp(start, "task") == 0) {
            *approval->task_grant = true;
            return true;
        }
        if (strcmp(start, "y") == 0 || strcmp(start, "yes") == 0 || strcmp(start, "是") == 0) {
            return true;
        }
        if (*start == '\0' || strcmp(start, "n") == 0 || strcmp(start, "no") == 0
            || strcmp(start, "否") == 0) {
            return false;
        }
        if (approval->task_grant != NULL) {
            fputs("请输入y/yes/是执行一次，task 授权本任务，或 n/no/否取消。\n", stderr);
        } else {
            fputs("请输入y/yes/是或n/no/否。\n", stderr);
        }
    }
    return false;
}

bool local_confirm_change(LocalInputWait input_wait, void *context,
    const volatile sig_atomic_t *cancelled)
{
    if (!isatty(STDIN_FILENO) || !isatty(STDERR_FILENO)) {
        return false;
    }
    CommandApproval approval = {
        .management = true,
        .input_wait = input_wait,
        .context = context,
        .deadline = command_now_ms() + 900000,
    };
    return confirm(&approval, cancelled);
}

static int execution_slot(
    int64_t deadline, CommandMonitor monitor, void *context, const volatile sig_atomic_t *cancelled)
{
    char directory[128];
    snprintf(directory, sizeof(directory), "/run/user/%lu/ragent-policy", (unsigned long)getuid());
    if (mkdir(directory, 0700) != 0 && errno != EEXIST) {
        return -1;
    }
    struct stat info;
    if (lstat(directory, &info) != 0 || !S_ISDIR(info.st_mode) || info.st_uid != getuid()
        || (info.st_mode & 0077) != 0) {
        return -1;
    }
    struct timespec start;
    if (clock_gettime(CLOCK_MONOTONIC, &start) != 0) {
        return -1;
    }
    while (!*cancelled && command_time_left(deadline, 10000) > 0
        && (monitor == NULL || monitor(context))) {
        for (unsigned index = 0; index < 4; ++index) {
            char path[160];
            snprintf(path, sizeof(path), "%s/slot-%u", directory, index);
            int fd = open(path, O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW, 0600);
            if (fd < 0) {
                return -1;
            }
            if (flock(fd, LOCK_EX | LOCK_NB) == 0) {
                return fd;
            }
            int saved = errno;
            close(fd);
            if (saved != EWOULDBLOCK && saved != EINTR) {
                return -1;
            }
        }
        struct timespec now;
        if (clock_gettime(CLOCK_MONOTONIC, &now) != 0 || now.tv_sec - start.tv_sec >= 10) {
            return -1;
        }
        if (poll(NULL, 0, 20) < 0 && errno != EINTR) {
            return -1;
        }
    }
    return -1;
}

json_object *local_command(const char *command, int workspace, const char *cwd,
    bool require_confirmation, bool *task_grant, bool network_requested,
    const char *resource,
    const char *observer, LocalCommandOutput output, LocalTaskReady ready,
    LocalInputWait input_wait,
    CommandMonitor monitor, void *context,
    const volatile sig_atomic_t *cancelled)
{
    struct open_how how = {
        .flags = O_PATH | O_DIRECTORY | O_CLOEXEC,
        .resolve = RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS,
    };
    int directory = (int)syscall(SYS_openat2, workspace, cwd, &how, sizeof(how));
    if (directory < 0) {
        if (errno == EXDEV || errno == ELOOP) {
            return policy_denial(command, "工作目录超出授权工作区，未执行", NULL);
        }
        return result("failed", "工作目录不存在或超出授权工作区，未执行", "none");
    }
    close(directory);
    char path[64];
    char resolved[4096];
    snprintf(path, sizeof(path), "/proc/self/fd/%d", workspace);
    ssize_t length = readlink(path, resolved, sizeof(resolved) - 1);
    if (length < 0 || (size_t)length >= sizeof(resolved) - 1) {
        return result("failed", "无法固定本地工作目录，未执行", "none");
    }
    resolved[length] = '\0';
    observer_whitelist_reload();
    ObserverWhitelist whitelist = *observer_whitelist_current();
    json_object *policy = command_workspace_policy(command, workspace, resolved, cwd);
    json_object *denial = json_object_object_get(policy, "denial_reason");
    bool external = json_object_get_boolean(json_object_object_get(policy, "external_read"));
    bool list = false;
    bool mount_directory = resource != NULL && *resource != '\0';
    int operand_fd = -1;
    json_object *early_result;
    int level = json_object_get_int(json_object_object_get(policy, "level"));
    bool exact = json_object_object_get(policy, "direct_argv") != NULL;
    bool forced = json_object_get_boolean(json_object_object_get(policy, "force_confirmation"));
    if (external && !mount_directory) {
        json_object *argv = json_object_object_get(policy, "static_argv");
        list = strcmp(json_object_get_string(json_object_array_get_idx(argv, 0)), "ls") == 0;
        const char *operand = json_object_get_string(json_object_array_get_idx(argv, 1));
        operand_fd = open_external_operand(operand, list);
    }
    if (denial != NULL && operand_fd < 0) {
        early_result = policy_denial(command, json_object_get_string(denial), policy);
        goto stop;
    }
    if (*cancelled || (ready != NULL && !ready(context))) {
        early_result = result("cancelled", "任务已取消或连接失效，未执行", "none");
        goto stop;
    }
    if (mount_directory) {
        if (level != 1 && !exact && policy_tool_directory(resource)) {
            operand_fd = open_external_operand(resource, true);
        }
        if (operand_fd < 0) {
            early_result = policy_denial(command, "只读挂载需要独立的容器命令及实际安装目录", NULL);
            goto stop;
        }
    }
    if (network_requested && (external || level == 1 || exact)) {
        early_result = policy_denial(command, "观察和精确放行操作不能申请网络", NULL);
        goto stop;
    }
    bool network = network_requested;
    bool expanded = external || network || mount_directory;
    bool needs_confirmation = require_confirmation &&
        (expanded || forced || (!*task_grant && level != 1 && !exact));
    char image[72];
    if (needs_confirmation && (!isatty(STDIN_FILENO) || !isatty(STDERR_FILENO))) {
        early_result = result("cancelled", "需要交互确认，命令未执行", "none");
        json_object_object_add(early_result, "code", json_object_new_string("CONFIRMATION_REQUIRED"));
        goto stop;
    }
    if (!external && level != 1 && !container_resolve_image(image, monitor, context, cancelled)) {
        early_result = result("failed", "命令运行环境不可用，未执行", "none");
        goto stop;
    }
    CommandApproval approval = {
        .command = command,
        .task_grant = !expanded && !forced ? task_grant : NULL,
        .policy = policy,
        .input_wait = input_wait,
        .context = context,
        .deadline = command_now_ms() + 900000,
    };
    if (input_wait != NULL) {
        input_wait(context, true);
    }
    bool approved = show_command(&approval);
    if (network) {
        fputs("本次命令申请整个容器联网，可向外部发送可读数据。授权仅限本条命令。\n", stderr);
    }
    if (mount_directory) {
        fputs("申请本条命令只读挂载宿主机目录，容器可访问其内容：", stderr);
        approved = approved && terminal_write(stderr,
            (const unsigned char *)resource, strlen(resource)) == 0;
        fputc('\n', stderr);
    }
    if (external) {
        fputs(list ? "申请一次列出外部目录的直接条目，名称将返回给模型。\n" :
            "申请一次读取外部普通文件，正文将返回给模型。\n", stderr);
    }
    if (approved && needs_confirmation) {
        approved = confirm(&approval, cancelled);
    }
    if (input_wait != NULL) {
        input_wait(context, false);
    }
    if (!approved || *cancelled || (ready != NULL && !ready(context))) {
        early_result = result("cancelled", "已取消，本次命令未执行。", "none");
        goto stop;
    }
    observer_whitelist_reload();
    const ObserverWhitelist *latest = observer_whitelist_current();
    if (!latest->valid || latest->enabled != whitelist.enabled ||
        latest->revision != whitelist.revision) {
        early_result = result("failed", "确认期间白名单已变化，请重新提出命令；未执行", "none");
        goto stop;
    }
    unsigned timeout_ms = external || level == 1 ?
        COMMAND_OBSERVE_TIMEOUT_MS : COMMAND_CONTAINER_TIMEOUT_MS;
    int64_t deadline = command_now_ms() + timeout_ms;
    int slot = execution_slot(deadline, monitor, context, cancelled);
    if (slot < 0) {
        early_result = result("failed", "本机执行槽已满、等待超时或任务取消，未执行", "none");
        goto stop;
    }
    json_object_put(policy);
    CommandResult captured;
    bool invoked = false;
    bool cleanup_failed = false;
    int status;
    if (external) {
        char *list_argv[] = {"ls", "-1", "--", "/proc/self/fd/3/", NULL};
        char *read_argv[] = {"cat", "--", "/proc/self/fd/3", NULL};
        status = command_capture_monitored(list ? "/usr/bin/ls" : "/usr/bin/cat",
            list ? list_argv : read_argv, NULL, 0, COMMAND_OUTPUT_LIMIT,
            command_time_left(deadline, timeout_ms), operand_fd, monitor, context,
            cancelled, &captured);
        close(operand_fd);
    } else if (level == 1) {
        json_object *request = json_object_new_object();
        json_object_object_add(request, "command", json_object_new_string(command));
        json_object_object_add(request, "workspace", json_object_new_string(resolved));
        json_object_object_add(request, "cwd", json_object_new_string(cwd));
        const char *encoded = json_object_to_json_string_ext(request, JSON_C_TO_STRING_PLAIN);
        char *arguments[] = { (char *)observer, "--workspace-fd", NULL };
        status = command_capture_monitored(observer, arguments, encoded, strlen(encoded), 65536,
            command_time_left(deadline, timeout_ms), workspace, monitor, context, cancelled,
            &captured);
        json_object_put(request);
    } else {
        ContainerResult outcome;
        status = container_command(command, workspace, cwd, image, network, operand_fd, deadline, monitor,
            context, cancelled, &outcome);
        if (operand_fd >= 0) {
            close(operand_fd);
        }
        captured = outcome.command;
        invoked = outcome.invoked;
        cleanup_failed = outcome.cleanup_failed;
    }
    close(slot);
    const char *effect = "none";
    if (invoked) {
        effect = captured.exit_code == 0 && captured.code == NULL ? "committed" : "unknown";
    }
    json_object *value = result(status == 0 ? "success" : "failed", "", effect);
    bool truncated = captured.code != NULL &&
        strcmp(captured.code, "COMMAND_OUTPUT_LIMIT") == 0;
    char *text = terminal_text((const unsigned char *)captured.output, captured.output_length);
    if (text == NULL) {
        truncated = true;
        json_object_object_add(value, "text", json_object_new_string("执行输出转换失败"));
    } else {
        const char *model_text = text;
        if (strlen(text) > 65536) {
            truncated = true;
            model_text = "命令已结束；转义后的输出超过模型文本上限，"
                         "原始结果可通过/details在本地查看";
        }
        json_object_object_add(value, "text", json_object_new_string(model_text));
        free(text);
    }
    const char *execution = "interrupted";
    if (captured.completed) {
        execution = "completed";
    } else if (level != 1 && !invoked) {
        execution = "not_started";
    }
    json_object_object_add(value, "execution", json_object_new_string(execution));
    json_object_object_add(value, "output_truncated", json_object_new_boolean(truncated));
    json_object_object_add(value, "level", json_object_new_int(level));
    json_object_object_add(value, "exit_code", json_object_new_int(captured.exit_code));
    json_object_object_add(value, "signal", json_object_new_int(captured.signal_number));
    json_object_object_add(value, "cleanup_failed", json_object_new_boolean(cleanup_failed));
    if (captured.code != NULL) {
        json_object_object_add(value, "code", json_object_new_string(captured.code));
    }
    if (output != NULL) {
        output(context, &captured);
    }
    return value;

stop:
    if (operand_fd >= 0) {
        close(operand_fd);
    }
    json_object_put(policy);
    return early_result;
}
