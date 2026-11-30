#define _GNU_SOURCE
#include "server/task_bridge.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/random.h>

static int64_t monotonic_ms(void)
{
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) {
        return -1;
    }
    return (int64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

static unsigned active_tasks;

static void end_task(TaskBridge *bridge)
{
    if (bridge->state != NULL) {
        json_object_put(bridge->state);
        bridge->state = NULL;
    }
    for (unsigned index = 0; index < bridge->question_depth; ++index) {
        json_object_put(bridge->parents[index].state);
        memset(&bridge->parents[index], 0, sizeof(bridge->parents[index]));
    }
    bridge->question_depth = 0;
    if (bridge->retained) {
        --active_tasks;
        bridge->retained = false;
    }
    bridge->cancelled = false;
    bridge->request_id = 0;
    bridge->waiting = false;
    bridge->continuation[0] = '\0';
}

void task_bridge_destroy(TaskBridge *bridge)
{
    end_task(bridge);
    if (bridge->workspace != NULL) {
        json_object_put(bridge->workspace);
        bridge->workspace = NULL;
    }
}

static int set_body(Frame *frame, json_object *value)
{
    const char *encoded = json_object_to_json_string_ext(value, JSON_C_TO_STRING_PLAIN);
    size_t length = strlen(encoded);
    if (length > RAGENT_MAX_BODY_SIZE) {
        return -1;
    }
    unsigned char *copy = malloc(length + 1);
    if (copy == NULL) {
        return -1;
    }
    memcpy(copy, encoded, length + 1);
    free(frame->body);
    frame->body = copy;
    frame->body_length = length;
    return 0;
}

static const char *text_field(json_object *value, const char *key)
{
    if (!json_object_is_type(value, json_type_object)) {
        return NULL;
    }
    json_object *field = json_object_object_get(value, key);
    if (!json_object_is_type(field, json_type_string)) {
        return NULL;
    }
    const char *text = json_object_get_string(field);
    return strlen(text) == (size_t)json_object_get_string_len(field) ? text : NULL;
}

static int reject(uint64_t id, unsigned status, const char *message, Frame *reply)
{
    int result = frame_make_error(id, "INVALID_REQUEST", message, reply);
    reply->http_status = status;
    return result == 0 ? 1 : -1;
}

int task_bridge_input(TaskBridge *bridge, Frame *request, Frame *reply)
{
    bool initial = request->type == MESSAGE_AGENT_REQUEST;
    bool continuing = request->type == MESSAGE_COMMAND_RESULT
        || request->type == MESSAGE_TASK_CANCEL || request->type == MESSAGE_TASK_HEARTBEAT
        || request->type == MESSAGE_COMMAND_QUESTION;
    if (!initial && !continuing && request->type != MESSAGE_SESSION_OPEN) {
        return 0;
    }
    json_object *body = json_parse_object(request->body, request->body_length);
    if (body == NULL) {
        return reject(request->request_id, 400, "任务消息必须为JSON对象", reply);
    }
    if (request->type == MESSAGE_SESSION_OPEN) {
        const char *name = text_field(body, "name");
        json_object *revisions = json_object_object_get(body, "revisions");
        if (revisions != NULL && !json_object_is_type(revisions, json_type_boolean)) {
            json_object_put(body);
            return reject(request->request_id, 400, "任务修改能力格式非法", reply);
        }
        json_object *whitelist = json_object_object_get(body, "whitelist_management");
        if (whitelist != NULL && !json_object_is_type(whitelist, json_type_boolean)) {
            json_object_put(body);
            return reject(request->request_id, 400, "白名单管理能力格式非法", reply);
        }
        if (bridge->request_id != 0 || name == NULL || strlen(name) > 512) {
            json_object_put(body);
            return reject(request->request_id, 400, "工作区登记非法或有活动任务", reply);
        }
        if (bridge->workspace != NULL) {
            json_object_put(bridge->workspace);
        }
        bridge->revisions = json_object_get_boolean(revisions);
        bridge->whitelist_management = json_object_get_boolean(whitelist);
        bridge->workspace = json_object_new_object();
        json_object_object_add(bridge->workspace, "name", json_object_new_string(name));
        json_object_object_add(bridge->workspace, "cwd", json_object_new_string("."));
        if (bridge->whitelist_management) {
            json_object_object_add(bridge->workspace, "whitelist_management",
                json_object_new_boolean(true));
        }
        reply->type = MESSAGE_SESSION_READY;
        reply->request_id = request->request_id;
        json_object *capabilities = json_object_new_object();
        json_object_object_add(capabilities, "name", json_object_get(
            json_object_object_get(bridge->workspace, "name")));
        json_object_object_add(capabilities, "cwd", json_object_new_string("."));
        json_object_object_add(capabilities, "questions", json_object_new_boolean(true));
        json_object_object_add(capabilities, "revisions",
            json_object_new_boolean(bridge->revisions));
        json_object_object_add(capabilities, "whitelist_management",
            json_object_new_boolean(bridge->whitelist_management));
        int status = set_body(reply, capabilities);
        json_object_put(capabilities);
        json_object_put(body);
        return status == 0 ? 1 : -1;
    }
    json_object *next = json_object_new_object();
    int status;
    if (initial) {
        if (bridge->request_id != 0) {
            json_object_put(body);
            json_object_put(next);
            return reject(
                request->request_id, 409, "同连接只能有一个命令任务", reply);
        }
        Frame checked = { 0 };
        status = handle_fixed_request(request, &checked);
        if (status != 0 || checked.type == MESSAGE_ERROR) {
            json_object_put(body);
            json_object_put(next);
            if (status == 0) {
                *reply = checked;
                return 1;
            }
            return -1;
        }
        frame_destroy(&checked);
        json_object *intent = json_object_object_get(body, "intent");
        if (intent != NULL) {
            const char *value = text_field(body, "intent");
            if (!bridge->whitelist_management || value == NULL
                || strcmp(value, "whitelist_management") != 0) {
                json_object_put(body);
                json_object_put(next);
                return reject(request->request_id, 400, "不支持该管理请求", reply);
            }
            json_object_object_add(next, "intent", json_object_get(intent));
        }
        json_object_object_add(
            next, "query", json_object_get(json_object_object_get(body, "query")));
        json_object *history = json_object_object_get(body, "history");
        if (history != NULL) {
            json_object_object_add(next, "history", json_object_get(history));
        }
        if (bridge->workspace == NULL) {
            /* 未登记工作区的请求只传递已校验字段，不建立命令任务。 */
            status = set_body(request, next);
            json_object_put(body);
            json_object_put(next);
            return status == 0 ? 2 : -1;
        }
        bridge->request_id = request->request_id;
        bridge->remaining_ms = 120000;
        json_object_object_add(next, "workspace", json_object_get(bridge->workspace));
    } else {
        const char *token = text_field(body, "continuation");
        if (!bridge->waiting || request->request_id != bridge->request_id || token == NULL
            || strcmp(token, bridge->continuation) != 0 || bridge->state == NULL) {
            json_object_put(body);
            json_object_put(next);
            return reject(request->request_id, 409, "续行已过期、已消费或不属于当前任务", reply);
        }
        if (bridge->cancelled && request->type != MESSAGE_TASK_CANCEL &&
            request->type != MESSAGE_TASK_HEARTBEAT) {
            json_object_put(body);
            json_object_put(next);
            return reject(request->request_id, 409, "任务已取消，不能继续追问或提交执行结果", reply);
        }
        if (request->type == MESSAGE_TASK_CANCEL) {
            bridge->cancelled = true;
        }
        if (request->type == MESSAGE_TASK_HEARTBEAT) {
            bridge->touched = time(NULL);
            reply->type = MESSAGE_TASK_STATUS;
            reply->request_id = request->request_id;
            json_object_object_add(next, "active", json_object_new_boolean(!bridge->cancelled));
            int status = set_body(reply, next);
            json_object_put(body);
            json_object_put(next);
            return status == 0 ? 1 : -1;
        }
        if (request->type == MESSAGE_COMMAND_QUESTION) {
            const char *question = text_field(body, "question");
            const char *command_id = text_field(body, "command_id");
            json_object *pending = json_object_object_get(bridge->state, "pending");
            bool found = false;
            size_t target_index = 0;
            for (size_t index = 0; index < json_object_array_length(pending); ++index) {
                const char *id = text_field(json_object_array_get_idx(pending, index), "id");
                if (command_id != NULL && id != NULL && strcmp(command_id, id) == 0) {
                    found = true;
                    target_index = index;
                    break;
                }
            }
            if (question == NULL || strlen(question) > 8192 ||
                text_is_blank(question, strlen(question)) || !found ||
                bridge->question_depth >= 4) {
                json_object_put(body);
                json_object_put(next);
                return reject(request->request_id, 400, "追问内容、目标或嵌套层数非法", reply);
            }
            json_object *completed = json_object_object_get(body, "completed");
            if (completed != NULL) {
                bool valid = json_object_is_type(completed, json_type_array) &&
                    json_object_array_length(completed) == target_index;
                for (size_t index = 0; valid && index < target_index; ++index) {
                    const char *id = text_field(json_object_array_get_idx(completed, index), "id");
                    const char *expected = text_field(
                        json_object_array_get_idx(pending, index), "id");
                    valid = id != NULL && expected != NULL && strcmp(id, expected) == 0;
                }
                if (!valid) {
                    json_object_put(body);
                    json_object_put(next);
                    return reject(request->request_id, 400, "已完成结果不是当前提案前缀", reply);
                }
                json_object_object_add(next, "completed", json_object_get(completed));
            }
            json_object *policy = json_object_object_get(body, "policy");
            if (policy != NULL) {
                bool object = json_object_is_type(policy, json_type_object);
                json_object *level = object ? json_object_object_get(policy, "level") : NULL;
                json_object *risks = object ? json_object_object_get(policy, "risks") : NULL;
                if (!json_object_is_type(policy, json_type_object) ||
                    !json_object_is_type(level, json_type_int) ||
                    json_object_get_int(level) < 1 || json_object_get_int(level) > 3 ||
                    !json_object_is_type(risks, json_type_array)) {
                    json_object_put(body);
                    json_object_put(next);
                    return reject(request->request_id, 400, "追问风险说明格式非法", reply);
                }
                json_object_object_add(next, "policy", json_object_get(policy));
            }
            json_object_object_add(next, "allow_revision",
                json_object_new_boolean(bridge->revisions));
            json_object_object_add(next, "question", json_object_new_string(question));
            json_object_object_add(next, "command_id", json_object_new_string(command_id));
        }
        json_object_object_add(
            next, "query", json_object_get(json_object_object_get(bridge->state, "query")));
        json_object_object_add(next, "task_state", json_object_get(bridge->state));
        if (request->type == MESSAGE_TASK_CANCEL) {
            json_object_object_add(next, "cancelled", json_object_new_boolean(true));
            json_object *completed = json_object_object_get(body, "results");
            if (completed != NULL) {
                json_object_object_add(next, "results", json_object_get(completed));
            }
        } else if (request->type != MESSAGE_COMMAND_QUESTION) {
            json_object *results = json_object_object_get(body, "results");
            if (!json_object_is_type(results, json_type_array)
                || json_object_array_length(results) > 4) {
                json_object_put(body);
                json_object_put(next);
                return reject(request->request_id, 400, "命令结果列表非法", reply);
            }
            json_object_object_add(next, "results", json_object_get(results));
        }
        if (request->type == MESSAGE_COMMAND_QUESTION) {
            QuestionParent *parent = &bridge->parents[bridge->question_depth++];
            parent->state = bridge->state;
            strcpy(parent->continuation, bridge->continuation);
            bridge->state = NULL;
        }
        request->type = MESSAGE_AGENT_REQUEST;
    }
    bridge->waiting = false;
    bridge->continuation[0] = '\0';
    bridge->touched = time(NULL);
    bridge->phase_ms = monotonic_ms();
    if (bridge->phase_ms < 0) {
        json_object_put(body);
        json_object_put(next);
        end_task(bridge);
        return -1;
    }
    json_object_object_add(next,
        "private_deadline_ms",
        json_object_new_int64(bridge->phase_ms + bridge->remaining_ms));
    status = set_body(request, next);
    json_object_put(body);
    json_object_put(next);
    if (status != 0) {
        end_task(bridge);
        return -1;
    }
    return 2;
}

/* 追问结束只恢复原提案，不产生原命令的授权或工具结果。 */
static int restore_question(TaskBridge *bridge, Frame *response)
{
    json_object *body = json_parse_object(response->body, response->body_length);
    if (body == NULL) {
        end_task(bridge);
        return -1;
    }
    if (response->type == MESSAGE_ERROR) {
        const char *message = text_field(body, "message");
        json_object *failure = json_object_new_object();
        json_object_object_add(failure, "text", json_object_new_string(
            message == NULL ? "追问失败，命令尚未执行。" : message));
        json_object_object_add(failure, "status", json_object_new_string("failed"));
        json_object_object_add(failure, "sources", json_object_new_array());
        json_object_object_add(failure, "actions", json_object_new_array());
        json_object *telemetry = json_object_object_get(body, "telemetry");
        if (telemetry != NULL) {
            json_object_object_add(failure, "telemetry", json_object_get(telemetry));
        }
        json_object_put(body);
        body = failure;
    }
    const char *state_status = text_field(body, "status");
    if (state_status != NULL && strcmp(state_status, "completed") != 0 &&
        strcmp(state_status, "failed") != 0) {
        bridge->cancelled = true;
    }
    if (bridge->state != NULL) {
        json_object_put(bridge->state);
    }
    QuestionParent *parent = &bridge->parents[--bridge->question_depth];
    bridge->state = parent->state;
    strcpy(bridge->continuation, parent->continuation);
    memset(parent, 0, sizeof(*parent));
    json_object *history = json_object_object_get(body, "question_history");
    if (json_object_is_type(history, json_type_array)) {
        json_object_object_add(bridge->state, "question_history", json_object_get(history));
    }
    const char *flags[] = {"writes_completed", "possible_changes"};
    for (size_t index = 0; index < 2; ++index) {
        json_object *value = json_object_object_get(body, flags[index]);
        if (json_object_get_boolean(value)) {
            json_object_object_add(bridge->state, flags[index], json_object_new_boolean(true));
        }
        json_object_object_del(body, flags[index]);
    }
    const char *collections[] = {"actions", "sources", "observations"};
    for (size_t index = 0; index < 3; ++index) {
        json_object *values = json_object_object_get(body, collections[index]);
        json_object *target = json_object_object_get(bridge->state, collections[index]);
        if (json_object_is_type(values, json_type_array)) {
            for (size_t item = 0; item < json_object_array_length(values); ++item) {
                json_object_array_add(target,
                    json_object_get(json_object_array_get_idx(values, item)));
            }
        }
    }
    json_object_object_del(body, "question_history");
    json_object_object_del(body, "observations");
    size_t retained_bytes = strlen(json_object_to_json_string_ext(
        bridge->state, JSON_C_TO_STRING_PLAIN));
    for (unsigned index = 0; index < bridge->question_depth; ++index) {
        retained_bytes += strlen(json_object_to_json_string_ext(
            bridge->parents[index].state, JSON_C_TO_STRING_PLAIN));
    }
    if (retained_bytes > 512 * 1024) {
        json_object_put(body);
        end_task(bridge);
        uint64_t id = response->request_id;
        frame_destroy(response);
        return frame_make_error(id, "INTERNAL_ERROR", "追问上下文超过任务容量，未执行", response);
    }
    json_object_object_add(body, "continuation", json_object_new_string(bridge->continuation));
    response->type = MESSAGE_QUESTION_RESPONSE;
    bridge->waiting = true;
    bridge->touched = time(NULL);
    int status = set_body(response, body);
    json_object_put(body);
    if (status != 0) {
        end_task(bridge);
    }
    return status;
}

int task_bridge_output(TaskBridge *bridge, Frame *response)
{
    if (bridge->request_id == 0 || response->request_id != bridge->request_id) {
        return 0;
    }
    int64_t elapsed = monotonic_ms() - bridge->phase_ms;
    if (elapsed < 0 || (uint64_t)elapsed >= bridge->remaining_ms) {
        uint64_t id = response->request_id;
        end_task(bridge);
        frame_destroy(response);
        return frame_make_error(id, "UPSTREAM_TIMEOUT", "任务累计计算时限已到", response);
    }
    bridge->remaining_ms -= (unsigned)elapsed;
    json_object *replacement = json_parse_object(response->body, response->body_length);
    bool replacing = replacement != NULL && json_object_get_boolean(
        json_object_object_get(replacement, "replaces_pending"));
    if (replacement != NULL) {
        json_object_put(replacement);
    }
    if (replacing) {
        if (bridge->question_depth == 0 || bridge->cancelled || !bridge->revisions) {
            end_task(bridge);
            return -1;
        }
        /* 撤销全部父提案；新命令只能使用随后生成的新令牌。 */
        for (unsigned index = 0; index < bridge->question_depth; ++index) {
            json_object_put(bridge->parents[index].state);
            memset(&bridge->parents[index], 0, sizeof(bridge->parents[index]));
        }
        bridge->question_depth = 0;
        if (bridge->state != NULL) {
            json_object_put(bridge->state);
            bridge->state = NULL;
        }
        bridge->continuation[0] = '\0';
    }
    bool management = response->type == MESSAGE_WHITELIST_PROPOSAL;
    if (response->type != MESSAGE_COMMAND_PROPOSAL && !management) {
        if (bridge->question_depth > 0) {
            return restore_question(bridge, response);
        }
        end_task(bridge);
        return 0;
    }
    json_object *body = json_parse_object(response->body, response->body_length);
    json_object *state = body == NULL ? NULL : json_object_object_get(body, "state");
    json_object *commands = body == NULL ? NULL : json_object_object_get(body, "commands");
    bool valid = json_object_is_type(state, json_type_object)
        && strlen(json_object_to_json_string_ext(state, JSON_C_TO_STRING_PLAIN)) <= 512 * 1024
        && json_object_is_type(commands, json_type_array) && json_object_array_length(commands) > 0
        && json_object_array_length(commands) <= 4;
    for (size_t index = 0; valid && index < json_object_array_length(commands); ++index) {
        json_object *entry = json_object_array_get_idx(commands, index);
        const char *id = text_field(entry, "id");
        const char *command = text_field(entry, "command");
        const char *cwd = text_field(entry, "cwd");
        valid = id != NULL && *id != '\0' && strlen(id) <= 128 && command != NULL
            && *command != '\0' && strlen(command) <= 16384 && cwd != NULL && strlen(cwd) <= 512;
    }
    if (management) {
        json_object *proposal = body == NULL ? NULL : json_object_object_get(body, "management");
        const char *id = text_field(proposal, "id");
        json_object *request = json_object_is_type(proposal, json_type_object)
            ? json_object_object_get(proposal, "request") : NULL;
        json_object *pending = json_object_is_type(state, json_type_object)
            ? json_object_object_get(state, "pending") : NULL;
        json_object *call = NULL;
        if (json_object_is_type(pending, json_type_array)
            && json_object_array_length(pending) == 1) {
            call = json_object_array_get_idx(pending, 0);
        }
        const char *pending_id = text_field(call, "id");
        const char *tool = text_field(call, "tool");
        valid = bridge->whitelist_management && bridge->question_depth == 0
            && commands == NULL && tool != NULL && strcmp(tool, "manage_whitelist") == 0
            && json_object_is_type(state, json_type_object)
            && json_object_is_type(proposal, json_type_object)
            && json_object_is_type(request, json_type_object)
            && json_object_is_type(pending, json_type_array)
            && json_object_array_length(pending) == 1
            && id != NULL && *id != '\0' && strlen(id) <= 128
            && pending_id != NULL && strcmp(id, pending_id) == 0;
    }
    size_t retained_bytes = valid ? strlen(
        json_object_to_json_string_ext(state, JSON_C_TO_STRING_PLAIN)) : 0;
    for (unsigned index = 0; index < bridge->question_depth; ++index) {
        retained_bytes += strlen(json_object_to_json_string_ext(
            bridge->parents[index].state, JSON_C_TO_STRING_PLAIN));
    }
    valid = valid && retained_bytes <= 512 * 1024;
    unsigned char random[16];
    if (!valid || getrandom(random, sizeof(random), 0) != sizeof(random)) {
        if (body != NULL) {
            json_object_put(body);
        }
        end_task(bridge);
        uint64_t id = response->request_id;
        frame_destroy(response);
        return frame_make_error(id, "INTERNAL_ERROR", "任务提案非法，未执行", response);
    }
    for (size_t index = 0; index < sizeof(random); ++index) {
        snprintf(bridge->continuation + index * 2, 3, "%02x", random[index]);
    }
    if (!bridge->retained && active_tasks >= 64) {
        json_object_put(body);
        uint64_t id = response->request_id;
        end_task(bridge);
        frame_destroy(response);
        return frame_make_error(id, "SERVER_BUSY", "待续行任务已满，命令未执行", response);
    }
    if (bridge->state != NULL) {
        json_object_put(bridge->state);
    }
    if (!bridge->retained) {
        ++active_tasks;
        bridge->retained = true;
    }
    bridge->state = json_object_get(state);
    json_object_object_del(body, "state");
    json_object_object_add(body, "continuation", json_object_new_string(bridge->continuation));
    int status = set_body(response, body);
    json_object_put(body);
    if (status != 0) {
        end_task(bridge);
        return -1;
    }
    bridge->waiting = true;
    bridge->touched = time(NULL);
    return 0;
}

int task_bridge_expire(TaskBridge *bridge, Frame *response, time_t now)
{
    time_t wait_seconds = 900;
#ifdef RAGENT_TESTING
    /* 仅测试二进制缩短授权等待，验证HTTP不会主动推送过期通知。 */
    const char *setting = getenv("RAGENT_TEST_APPROVAL_SECONDS");
    if (setting != NULL && strcmp(setting, "1") == 0) {
        wait_seconds = 1;
    }
#endif
    if (!bridge->waiting || now - bridge->touched < wait_seconds) {
        return 0;
    }
    uint64_t id = bridge->request_id;
    end_task(bridge);
    return frame_make_error(id, "UPSTREAM_TIMEOUT", "授权等待超时，任务已结束", response) == 0 ? 1
                                                                                               : -1;
}
