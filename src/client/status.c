#define _GNU_SOURCE
#include "client/status.h"
#include "client/terminal.h"
#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
#include <string.h>
#include <sys/random.h>
#include <time.h>

int client_status_init(ClientStatus *status)
{
    memset(status, 0, sizeof(*status));
    status->usage_complete = true;
    uint32_t suffix;
    ssize_t received;
    do {
        received = getrandom(&suffix, sizeof(suffix), 0);
    } while (received < 0 && errno == EINTR);
    time_t now = time(NULL);
    struct tm local;
    char date[32];
    if (received != sizeof(suffix) || now == (time_t)-1 || localtime_r(&now, &local) == NULL
        || strftime(date, sizeof(date), "%Y%m%d-%H%M", &local) == 0) {
        return -1;
    }
    snprintf(status->session_id, sizeof(status->session_id), "ragent-%s-%08" PRIx32,
        date, suffix);
    return 0;
}

static bool token_count(json_object *object, const char *key, uint64_t *value)
{
    json_object *field = json_object_object_get(object, key);
    if (!json_object_is_type(field, json_type_int) || json_object_get_int64(field) < 0) {
        return false;
    }
    *value = json_object_get_uint64(field);
    return true;
}

void client_status_configure(ClientStatus *status, const Frame *response)
{
    json_object *body = json_parse_object(response->body, response->body_length);
    json_object *info = body == NULL ? NULL : json_object_object_get(body, "model_info");
    json_object *model = info == NULL ? NULL : json_object_object_get(info, "model");
    uint64_t window = 0;
    if (status->model[0] == '\0' && json_object_is_type(model, json_type_string)
        && json_object_get_string_len(model) > 0
        && (size_t)json_object_get_string_len(model) < sizeof(status->model)
        && strlen(json_object_get_string(model)) == (size_t)json_object_get_string_len(model)
        && token_count(info, "context_window_tokens", &window)) {
        strcpy(status->model, json_object_get_string(model));
        status->context_window = window;
        status->last_input_known = status->usage_complete;
    }
    json_object_put(body);
}

void client_status_record(ClientStatus *status, const Frame *response)
{
    json_object *body = json_parse_object(response->body, response->body_length);
    json_object *data = body == NULL ? NULL : json_object_object_get(body, "telemetry");
    if (!json_object_is_type(data, json_type_object)) {
        status->usage_complete = false;
        status->last_input_known = false;
        if (body != NULL) {
            json_object_put(body);
        }
        return;
    }
    uint64_t incoming = 0;
    uint64_t outgoing = 0;
    uint64_t window = 0;
    uint64_t calls = 0;
    json_object *model = json_object_object_get(data, "model");
    json_object *complete = json_object_object_get(data, "complete");
    bool valid = json_object_is_type(data, json_type_object)
        && json_object_is_type(model, json_type_string)
        && json_object_get_string_len(model) > 0
        && (size_t)json_object_get_string_len(model) < sizeof(status->model)
        && strlen(json_object_get_string(model)) == (size_t)json_object_get_string_len(model)
        && json_object_is_type(complete, json_type_boolean)
        && token_count(data, "input_tokens", &incoming)
        && token_count(data, "output_tokens", &outgoing)
        && token_count(data, "context_window_tokens", &window)
        && token_count(data, "calls", &calls)
        && incoming <= UINT64_MAX - status->input_tokens
        && outgoing <= UINT64_MAX - status->output_tokens;
    if (!valid) {
        status->usage_complete = false;
        status->last_input_known = false;
    } else {
        if (strcmp(status->model, json_object_get_string(model)) != 0
            || status->context_window != window) {
            status->last_input_known = false;
        }
        strcpy(status->model, json_object_get_string(model));
        status->context_window = window;
        status->input_tokens += incoming;
        status->output_tokens += outgoing;
        status->usage_complete = status->usage_complete && json_object_get_boolean(complete);
        if (calls > 0) {
            status->last_input_known = token_count(data, "last_input_tokens",
                &status->last_input_tokens);
        }
    }
    if (body != NULL) {
        json_object_put(body);
    }
}

static void grouped_tokens(uint64_t value, char output[32])
{
    char digits[32];
    snprintf(digits, sizeof(digits), "%" PRIu64, value);
    size_t length = strlen(digits);
    size_t offset = 0;
    for (size_t index = 0; index < length; ++index) {
        if (index > 0 && (length - index) % 3 == 0) {
            output[offset++] = ',';
        }
        output[offset++] = digits[index];
    }
    output[offset] = '\0';
}

void client_status_display(const ClientStatus *status, const char *workspace,
    bool require_confirmation, bool connected)
{
    printf("Session ID : %s\n", status->session_id);
    fputs("工作目录   : ", stdout);
    terminal_write(stdout, (const unsigned char *)workspace, strlen(workspace));
    fputs("\n底层模型   : ", stdout);
    const char *model = status->model[0] == '\0' ? "未知（尚未收到模型信息）" : status->model;
    terminal_write(stdout, (const unsigned char *)model, strlen(model));
    printf("\n执行权限   : %s\n", require_confirmation ? "逐项确认" : "自动执行");
    printf("服务连接   : %s\n", connected ? "正常" : "不可用");
    char incoming[32];
    char outgoing[32];
    grouped_tokens(status->input_tokens, incoming);
    grouped_tokens(status->output_tokens, outgoing);
    if (!status->usage_complete && status->input_tokens == 0 && status->output_tokens == 0) {
        puts("Token 消耗 : 未知");
    } else {
        printf("Token 消耗 : %s 输入 / %s 输出%s\n", incoming, outgoing,
            status->usage_complete ? "" : "；部分用量未知");
    }
    if (status->model[0] != '\0' && status->context_window == 0) {
        puts("上下文窗口 : 未配置");
    } else if (!status->last_input_known) {
        puts("上下文窗口 : 未知");
    } else {
        double used = 100.0 * (double)status->last_input_tokens / (double)status->context_window;
        printf("上下文窗口 : 约 %.1f%%\n", used);
    }
}
