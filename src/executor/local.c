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

typedef struct {
    const char *command;
    json_object *policy;
    bool checking;
    bool management;
    LocalQuestion question;
    LocalInputWait input_wait;
    void *context;
    int64_t deadline;
} CommandApproval;

static bool show_command(const CommandApproval *approval)
{
    fputs(approval->checking ? "查证操作（原命令仍待确认）：\n" : "即将执行：\n", stderr);
    if (terminal_command_write(stderr, (const unsigned char *)approval->command,
            strlen(approval->command)) < 0) {
        return false;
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
        } else if (approval->question != NULL) {
            prompt = "是否执行？[y/N/? 追问]（输入后按回车） ";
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
        if (strcmp(start, "?") == 0 && approval->question != NULL) {
            if (!approval->question(approval->context, approval->policy)) {
                return false;
            }
            if (!show_command(approval)) {
                return false;
            }
            continue;
        }
        if (strcmp(start, "y") == 0 || strcmp(start, "yes") == 0 || strcmp(start, "是") == 0) {
            return true;
        }
        if (*start == '\0' || strcmp(start, "n") == 0 || strcmp(start, "no") == 0
            || strcmp(start, "否") == 0) {
            return false;
        }
        fputs(approval->question == NULL ? "请输入y/yes/是或n/no/否。\n" :
            "请输入y/yes/是、n/no/否或?追问。\n", stderr);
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

json_object *local_command(const char *command, int workspace, const char *cwd, bool checking,
    bool require_confirmation,
    const char *observer, const char *socket, LocalCommandOutput output, LocalTaskReady ready,
    LocalQuestion question, LocalInputWait input_wait,
    CommandMonitor monitor, void *context,
    const volatile sig_atomic_t *cancelled)
{
    struct open_how how = {
        .flags = O_PATH | O_DIRECTORY | O_CLOEXEC,
        .resolve = RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS,
    };
    int directory = (int)syscall(SYS_openat2, workspace, cwd, &how, sizeof(how));
    if (directory < 0) {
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
    json_object *policy = command_policy(command);
    json_object *denial = json_object_object_get(policy, "denial_reason");
    if (denial != NULL || *cancelled) {
        json_object *error = result("failed",
            denial == NULL ? "任务已取消，未执行" : json_object_get_string(denial), "none");
        json_object_put(policy);
        return error;
    }
    if (ready != NULL && !ready(context)) {
        json_object_put(policy);
        return result("cancelled", "任务已过期或连接失效，未执行", "none");
    }
    int level = json_object_get_int(json_object_object_get(policy, "level"));
    bool needs_confirmation = json_object_get_boolean(
        json_object_object_get(policy, "force_confirmation")) ||
        (require_confirmation && level != 1 &&
         json_object_object_get(policy, "direct_argv") == NULL);
    char image[72];
    if (needs_confirmation && (!isatty(STDIN_FILENO) || !isatty(STDERR_FILENO))) {
        json_object_put(policy);
        json_object *value = result("cancelled", "需要交互确认，命令未执行", "none");
        json_object_object_add(value, "code", json_object_new_string("CONFIRMATION_REQUIRED"));
        return value;
    }
    if (level != 1 && !container_resolve_image(socket, image, monitor, context, cancelled)) {
        json_object_put(policy);
        return result("failed", "命令运行环境不可用，未执行", "none");
    }
    CommandApproval approval = {
        .command = command,
        .policy = policy,
        .checking = checking,
        .question = question,
        .input_wait = input_wait,
        .context = context,
        .deadline = command_now_ms() + 900000,
    };
    if (input_wait != NULL) {
        input_wait(context, true);
    }
    bool approved = show_command(&approval);
    if (approved && needs_confirmation) {
        approved = confirm(&approval, cancelled);
    }
    if (input_wait != NULL) {
        input_wait(context, false);
    }
    if (!approved || *cancelled || (ready != NULL && !ready(context))) {
        json_object_put(policy);
        return result("cancelled", "已取消，本次命令未执行。", "none");
    }
    observer_whitelist_reload();
    const ObserverWhitelist *latest = observer_whitelist_current();
    if (!latest->valid || latest->enabled != whitelist.enabled ||
        latest->revision != whitelist.revision) {
        json_object_put(policy);
        return result("failed", "确认期间白名单已变化，请重新提出命令；未执行", "none");
    }
    json_object_put(policy);
    unsigned timeout_ms = level == 1 ? COMMAND_OBSERVE_TIMEOUT_MS : COMMAND_CONTAINER_TIMEOUT_MS;
    int64_t deadline = command_now_ms() + timeout_ms;
    int slot = execution_slot(deadline, monitor, context, cancelled);
    if (slot < 0) {
        return result("failed", "本机执行槽已满、等待超时或任务取消，未执行", "none");
    }
    CommandResult captured;
    bool invoked = false;
    bool cleanup_failed = false;
    int status;
    if (level == 1) {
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
        status = container_command(command, workspace, cwd, socket, image, deadline, monitor,
            context, cancelled, &outcome);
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
}
