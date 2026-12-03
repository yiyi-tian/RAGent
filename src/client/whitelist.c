#define _GNU_SOURCE
#include "client/whitelist.h"
#include "client/terminal.h"
#include "executor/rules.h"
#include "executor/policy.h"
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

static const char *const rule_titles[RULE_GROUPS] = {
    "直接放行",
    "条件放行",
    "始终确认",
    "禁止执行",
};

static void show_rule_entry(json_object *entry)
{
    if (!json_object_is_type(entry, json_type_array)) {
        fputs(json_object_get_string(entry), stdout);
        return;
    }
    for (size_t i = 0; i < json_object_array_length(entry); ++i) {
        json_object *argument = json_object_array_get_idx(entry, i);
        const char *word = json_object_get_string(argument);
        if (i != 0) {
            putchar(' ');
        }
        if (*word == '\0' || strpbrk(word, " \t\r\n\"'") != NULL ||
            strstr(word, "、") != NULL) {
            fputs(json_object_to_json_string_ext(argument,
                JSON_C_TO_STRING_PLAIN | JSON_C_TO_STRING_NOSLASHESCAPE), stdout);
        } else {
            terminal_write(stdout, (const unsigned char *)word, strlen(word));
        }
    }
}

static bool takes_no_arguments(enum RuleGroup group, json_object *entry)
{
    if (group > RULE_CONDITIONAL) {
        return false;
    }
    if (json_object_is_type(entry, json_type_array)) {
        return json_object_array_length(entry) == 1;
    }
    return group == RULE_SAFE && observer_name_index(json_object_get_string(entry)) < 0;
}

static void show_rule_group(enum RuleGroup group, json_object *list)
{
    size_t count = list == NULL ? 0 : json_object_array_length(list);
    printf("%s：", rule_titles[group]);
    for (size_t i = 0; i < count; ++i) {
        if (i != 0) {
            fputs("、", stdout);
        }
        json_object *entry = json_object_array_get_idx(list, i);
        show_rule_entry(entry);
        if (takes_no_arguments(group, entry)) {
            fputs("（仅无参数）", stdout);
        }
    }
    puts(count == 0 ? "（空）" : "");
}

static void show_rules(void)
{
    const json_object *rules = rules_current();
    if (rules != NULL) {
        for (unsigned group = 0; group < RULE_GROUPS; ++group) {
            show_rule_group(group, json_object_object_get(rules, rule_groups[group]));
        }
    }
}

static void management_wait(void *context, bool waiting)
{
    client_ui_input_wait(context, waiting);
}

static int group_index(const char *name)
{
    for (int group = 0; name && group < RULE_GROUPS; ++group) {
        if (strcmp(name, rule_groups[group]) == 0) {
            return group;
        }
    }
    return -1;
}

static json_object *manage_rule(json_object *request, ObserverWhitelist *before, ClientUI *ui,
    LocalTaskReady ready, void *context, bool display)
{
    json_object *category = json_object_object_get(request, "group");
    int group = json_object_is_type(category, json_type_string)
        ? group_index(json_object_get_string(category)) : -1;
    const char *action = json_object_get_string(json_object_object_get(request, "action"));
    if (group < 0 || !before->valid || !action) {
        return outcome("failed", "none", "规则分类或配置非法");
    }
    const json_object *rules = rules_current();
    if (strcmp(action, "show") == 0) {
        json_object *list = json_object_object_get(rules, rule_groups[group]);
        const char *text = list ? json_object_to_json_string(list) : "[]";
        if (display) {
            show_rule_group(group, list);
        }
        return outcome("success", "none", text);
    }
    bool add = strcmp(action, "rule_add") == 0;
    if ((!add && strcmp(action, "rule_remove") != 0) ||
        json_object_object_length(request) != 3) {
        return outcome("failed", "none", "规则操作非法");
    }
    json_object *entry = json_object_object_get(request, "entry");
    if (!json_object_is_type(entry, json_type_array) &&
        !json_object_is_type(entry, json_type_string)) {
        return outcome("failed", "none", "规则参数非法");
    }
    json_object *updated = NULL;
    if (json_object_deep_copy((json_object *)rules, &updated, NULL) != 0) {
        return outcome("failed", "none", "无法复制规则配置");
    }
    json_object *list = json_object_object_get(updated, rule_groups[group]);
    if (!list) {
        list = json_object_new_array();
        json_object_object_add(updated, rule_groups[group], list);
    }
    size_t index = 0;
    size_t count = json_object_array_length(list);
    while (index < count && !json_object_equal(entry, json_object_array_get_idx(list, index))) {
        ++index;
    }
    if (add == (index < count)) {
        json_object_put(updated);
        return outcome("success", "none", "无须修改规则");
    }
    if (add) {
        json_object_array_add(list, json_object_get(entry));
    } else {
        json_object_array_del_idx(list, index, 1);
    }
    unsigned enabled;
    if (!rules_validate(updated, &enabled)) {
        json_object_put(updated);
        return outcome("failed", "none", "规则非法或与其他风险规则冲突");
    }
    client_ui_clear_wait(ui);
    printf("%s%s：", add ? "加入" : "移除", rule_titles[group]);
    show_rule_entry(entry);
    putchar('\n');
    if (add && takes_no_arguments(group, entry)) {
        puts("这条规则仅匹配不带参数的调用。要放行带参数的调用，"
             "请在 /rules add 中写出完整参数。");
    }
    if (add && group <= RULE_CONDITIONAL) {
        puts("未验证的程序行为可能改写工作区，精确匹配后可在无网络容器内免确认执行。");
    }
    if (*ui->interrupted || (ready && !ready(context)) ||
        !local_confirm_change(management_wait, ui, ui->interrupted) ||
        *ui->interrupted || (ready && !ready(context))) {
        json_object_put(updated);
        return outcome("cancelled", "none", "已取消，规则未修改");
    }
    char error[256];
    int status = rules_save(before, updated, false, error, sizeof(error));
    json_object_put(updated);
    if (status != 0) {
        return outcome("failed", status > 0 ? "unknown" : "none", error);
    }
    if (display) {
        puts("规则已更新。");
    }
    return outcome("success", "committed", "规则已更新");
}

json_object *client_whitelist_manage(json_object *request, ClientUI *ui,
    LocalTaskReady ready, void *context, bool display)
{
    observer_whitelist_reload();
    ObserverWhitelist before = *observer_whitelist_current();
    if (json_object_object_get(request, "group") != NULL) {
        return manage_rule(request, &before, ui, ready, context, display);
    }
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
            show_rules();
        }
        json_object *description = observer_whitelist_describe(&before);
        json_object *result = outcome(before.valid ? "success" : "failed", "none",
            before.valid ? json_object_to_json_string_ext(description, JSON_C_TO_STRING_PLAIN)
                : before.error);
        json_object_put(description);
        return result;
    }
    json_object *defaults = reset ? rules_defaults(enabled) : NULL;
    bool unchanged = reset ? json_object_equal(defaults, (json_object *)rules_current())
                           : enabled == before.enabled;
    json_object_put(defaults);
    if (before.valid && unchanged) {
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
        show_rules();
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
    bool show = first == NULL || strcmp(first, "show") == 0 || strcmp(first, "check") == 0 ||
        strcmp(first, "list") == 0;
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
    char *remaining = save ? save + strspn(save, " \t") : copy + strlen(copy);
    size_t group_length = strcspn(remaining, " \t");
    for (unsigned group = 0; group < RULE_GROUPS; ++group) {
        if (group_length != strlen(rule_groups[group]) ||
            memcmp(remaining, rule_groups[group], group_length) != 0) {
            continue;
        }
        char *command = remaining + group_length;
        command += strspn(command, " \t");
        json_object_object_add(request, "group", json_object_new_string(rule_groups[group]));
        if (show && !*command) {
            free(copy);
            return request;
        }
        json_object *policy = command_policy(command);
        json_object *entry = json_object_object_get(policy, "static_argv");
        size_t words = entry ? json_object_array_length(entry) : 0;
        if ((!add && !remove) || words == 0 || (group >= RULE_DANGEROUS && words != 1)) {
            json_object_put(request);
            request = NULL;
        } else {
            if (words == 1 && (group >= RULE_DANGEROUS ||
                (group == RULE_SAFE && observer_name_index(
                    json_object_get_string(json_object_array_get_idx(entry, 0))) >= 0))) {
                entry = json_object_array_get_idx(entry, 0);
            }
            json_object_object_add(request, "action", json_object_new_string(
                add ? "rule_add" : "rule_remove"));
            json_object_object_add(request, "entry", json_object_get(entry));
        }
        json_object_put(policy);
        free(copy);
        return request;
    }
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
