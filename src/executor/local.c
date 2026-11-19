#define _GNU_SOURCE
#include "executor/local.h"
#include "client/terminal.h"
#include "executor/command.h"
#include "executor/container.h"
#include "executor/policy.h"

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
    return value;
}

static void show_command(
    const char *command, const char *workspace, const char *cwd, json_object *policy)
{
    fputs("即将执行：\n----- 命令原文开始 -----\n", stderr);
    terminal_write(stderr, (const unsigned char *)command, strlen(command));
    fputs("\n----- 命令原文结束 -----\n工作目录：", stderr);
    terminal_write(stderr, (const unsigned char *)workspace, strlen(workspace));
    fputc('/', stderr);
    terminal_write(stderr, (const unsigned char *)cwd, strlen(cwd));
    fprintf(stderr, "\n风险等级：%s\n可能风险：",
        json_object_get_int(json_object_object_get(policy, "level")) == 2 ? "中" : "高");
    json_object *risks = json_object_object_get(policy, "risks");
    for (size_t index = 0; index < json_object_array_length(risks); ++index) {
        if (index > 0) {
            fputs("；", stderr);
        }
        fputs(json_object_get_string(json_object_array_get_idx(risks, index)), stderr);
    }
    fputc('\n', stderr);
}

static bool confirm(int64_t approval_deadline, const volatile sig_atomic_t *cancelled)
{
    while (!*cancelled) {
        fputs("是否执行？[y/N] ", stderr);
        if (fflush(stderr) != 0) {
            return false;
        }
        struct pollfd input = {
            .fd = STDIN_FILENO,
            .events = POLLIN,
        };
        if (poll(&input, 1, (int)command_time_left(approval_deadline, 900000)) != 1) {
            return false;
        }
        char line[64];
        if (fgets(line, sizeof(line), stdin) == NULL) {
            return false;
        }
        if (strchr(line, '\n') == NULL) {
            int byte;
            do {
                byte = getchar();
            } while (byte != '\n' && byte != EOF);
            fputs("输入过长，请重新确认。\n", stderr);
            continue;
        }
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
        if (strcmp(start, "y") == 0 || strcmp(start, "yes") == 0 || strcmp(start, "是") == 0) {
            return true;
        }
        if (*start == '\0' || strcmp(start, "n") == 0 || strcmp(start, "no") == 0
            || strcmp(start, "否") == 0) {
            return false;
        }
        fputs("请输入y/yes/是或n/no/否。\n", stderr);
    }
    return false;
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
    const char *observer, const char *socket, LocalCommandOutput output, LocalTaskReady ready,
    CommandMonitor monitor, void *context, const volatile sig_atomic_t *cancelled)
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
    char image[72];
    if (level != 1) {
        if (!isatty(STDIN_FILENO) || !isatty(STDERR_FILENO)) {
            json_object_put(policy);
            json_object *value = result("cancelled", "需要交互确认，命令未执行", "none");
            json_object_object_add(value, "code", json_object_new_string("CONFIRMATION_REQUIRED"));
            return value;
        }
        if (!container_resolve_image(socket, image, cancelled)) {
            json_object_put(policy);
            return result("failed", "命令运行环境不可用，未执行", "none");
        }
        show_command(command, resolved, cwd, policy);
        bool approved = confirm(command_now_ms() + 900000, cancelled);
        if (!approved || *cancelled || (ready != NULL && !ready(context))) {
            json_object_put(policy);
            return result("cancelled", "已取消，本次命令未执行。", "none");
        }
    }
    json_object_put(policy);
    int64_t deadline = command_now_ms() + (level == 1 ? 10000 : 120000);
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
            command_time_left(deadline, 10000), workspace, monitor, context, cancelled, &captured);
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
    char *text = terminal_text((const unsigned char *)captured.output, captured.output_length);
    if (text == NULL) {
        json_object_object_add(value, "text", json_object_new_string("执行输出转换失败"));
    } else {
        const char *model_text = text;
        if (strlen(text) > 65536) {
            model_text = "命令已结束；转义后的输出超过模型文本上限，"
                         "原始结果可通过/details在本地查看";
        }
        json_object_object_add(value, "text", json_object_new_string(model_text));
        free(text);
    }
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
