#define _GNU_SOURCE
#include "client/whitelist.h"
#include "executor/whitelist.h"
#include "protocol/protocol.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static json_object *outcome(const char *status, const char *effect, const char *text)
{
    json_object *body = json_object_new_object();
    json_object_object_add(body, "status", json_object_new_string(status));
    json_object_object_add(body, "effect", json_object_new_string(effect));
    json_object_object_add(body, "scope", json_object_new_string("client_configuration"));
    json_object_object_add(body, "text", json_object_new_string(text));
    return body;
}

static void show_names(const ObserverWhitelist *state)
{
    const char *const *catalog = observer_catalog();
    fputs("宿主机观察白名单：", stdout);
    bool any = false;
    for (unsigned index = 0; index < OBSERVER_COUNT; ++index) {
        if (state->valid && (state->enabled & (1U << index)) != 0) {
            printf("%s%s", any ? "、" : "", catalog[index]);
            any = true;
        }
    }
    puts(any ? "" : "（空）");
    puts("名单外命令仍可按风险进入容器；白名单不放宽参数、路径及隔离限制。");
}

static void management_wait(void *context, bool waiting)
{
    client_ui_input_wait(context, waiting);
}

json_object *client_whitelist_manage(json_object *request, ClientUI *ui,
    LocalTaskReady ready, void *context, bool display)
{
    observer_whitelist_reload();
    ObserverWhitelist before = *observer_whitelist_current();
    unsigned enabled;
    bool reset;
    bool show;
    char error[256];
    if (observer_whitelist_prepare(request, &before, &enabled, &reset, &show,
            error, sizeof(error)) != 0) {
        return outcome("failed", "none", error);
    }
    if (*ui->interrupted || (ready != NULL && !ready(context))) {
        return outcome("cancelled", "none", "任务已失效，白名单未修改");
    }
    if (show) {
        if (display) {
            char path[4096];
            if (observer_whitelist_path(path, sizeof(path)) == 0) {
                printf("配置文件：%s\n", path);
            }
            const char *status = before.error;
            if (before.valid) {
                status = before.missing ? "使用内置默认值（文件尚不存在）" : "有效";
            }
            printf("配置状态：%s\n", status);
            show_names(&before);
        }
        json_object *description = observer_whitelist_describe(&before);
        json_object *result = outcome(before.valid ? "success" : "failed", "none",
            before.valid ? json_object_to_json_string_ext(description, JSON_C_TO_STRING_PLAIN)
                : before.error);
        json_object_put(description);
        return result;
    }
    if (before.valid && enabled == before.enabled) {
        if (display) {
            puts("白名单已经符合要求，无需修改。");
        }
        return outcome("success", "none", "白名单已经符合要求，无需修改");
    }
    client_ui_clear_wait(ui);
    const char *const *catalog = observer_catalog();
    puts("即将修改宿主机观察白名单：");
    if (!before.valid) {
        printf("当前配置错误：%s\n", before.error);
    }
    for (unsigned index = 0; index < OBSERVER_COUNT; ++index) {
        bool old = before.valid && (before.enabled & (1U << index)) != 0;
        bool next = (enabled & (1U << index)) != 0;
        if (old != next) {
            printf("%s：%s\n", next ? "加入" : "移除", catalog[index]);
        }
    }
    puts("加入仅允许符合只读规则的宿主机执行；移除后转入容器，不代表禁止该命令。");
    if (!local_confirm_change(management_wait, ui, ui->interrupted)) {
        json_object *result = outcome("cancelled", "none", "已取消，白名单未修改");
        if (!isatty(STDIN_FILENO) || !isatty(STDERR_FILENO)) {
            json_object_object_add(result, "code", json_object_new_string("CONFIRMATION_REQUIRED"));
        }
        return result;
    }
    if (*ui->interrupted || (ready != NULL && !ready(context))) {
        return outcome("cancelled", "none", "任务已失效，白名单未修改");
    }
    int status = observer_whitelist_save(&before, enabled, reset, error, sizeof(error));
    if (status != 0) {
        return outcome("failed", status > 0 ? "unknown" : "none", error);
    }
    json_object *description = observer_whitelist_describe(observer_whitelist_current());
    json_object *result = outcome("success", "committed",
        json_object_to_json_string_ext(description, JSON_C_TO_STRING_PLAIN));
    json_object_put(description);
    if (display) {
        puts("白名单已更新，后续命令立即使用新配置。");
        show_names(observer_whitelist_current());
    }
    return result;
}

json_object *client_whitelist_parse(const char *argument, size_t length, bool *recognized)
{
    *recognized = false;
    if (length > 8192 || memchr(argument, '\0', length) != NULL) {
        *recognized = true;
        return NULL;
    }
    char *copy = strndup(argument, length);
    if (copy == NULL) {
        *recognized = true;
        return NULL;
    }
    char *save = NULL;
    char *first = strtok_r(copy, " \t", &save);
    bool add = first != NULL && strcmp(first, "add") == 0;
    bool remove = first != NULL && strcmp(first, "remove") == 0;
    bool reset = first != NULL && strcmp(first, "reset") == 0;
    bool show = first == NULL || strcmp(first, "show") == 0 || strcmp(first, "check") == 0;
    *recognized = add || remove || reset || show;
    if (!*recognized) {
        free(copy);
        return NULL;
    }
    json_object *request = json_object_new_object();
    const char *action = "show";
    if (add || remove) {
        action = "update";
    } else if (reset) {
        action = "reset";
    }
    json_object_object_add(request, "action", json_object_new_string(action));
    json_object *names = json_object_new_array();
    char *word;
    while ((word = strtok_r(NULL, " \t", &save)) != NULL) {
        json_object_array_add(names, json_object_new_string(word));
    }
    if ((add || remove) && json_object_array_length(names) > 0) {
        json_object_object_add(request, add ? "add" : "remove", names);
    } else {
        bool invalid = json_object_array_length(names) > 0 || add || remove;
        json_object_put(names);
        if (invalid) {
            json_object_put(request);
            request = NULL;
        }
    }
    free(copy);
    return request;
}
