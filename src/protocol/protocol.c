#include "protocol/protocol.h"

#include <ctype.h>
#include <stdlib.h>
#include <string.h>

void frame_destroy(Frame *frame)
{
    free(frame->body);
    memset(frame, 0, sizeof(*frame));
}

json_object *json_parse_object(const unsigned char *body, size_t body_length)
{
    if (body_length >= 3 && memcmp(body, "\xef\xbb\xbf", 3) == 0) {
        return NULL;
    }
    if (body_length > INT32_MAX) {
        return NULL;
    }
    struct json_tokener *tokener = json_tokener_new();
    if (tokener == NULL) {
        return NULL;
    }
    json_tokener_set_flags(tokener, JSON_TOKENER_STRICT | JSON_TOKENER_VALIDATE_UTF8);
    json_object *value = json_tokener_parse_ex(tokener, (const char *)body, (int)body_length);
    const enum json_tokener_error error = json_tokener_get_error(tokener);
    const size_t parsed_length = json_tokener_get_parse_end(tokener);
    json_tokener_free(tokener);
    if (error != json_tokener_success || value == NULL ||
        !json_object_is_type(value, json_type_object)) {
        if (value != NULL) {
            json_object_put(value);
        }
        return NULL;
    }
    for (size_t index = parsed_length; index < body_length; ++index) {
        if (!isspace(body[index])) {
            json_object_put(value);
            return NULL;
        }
    }
    return value;
}

bool text_is_blank(const char *text, size_t length)
{
    for (size_t index = 0; index < length; ++index) {
        if (text[index] != ' ' && text[index] != '\t' && text[index] != '\r' &&
            text[index] != '\n' && text[index] != '\v' && text[index] != '\f') {
            return false;
        }
    }
    return true;
}

static int frame_set_body(Frame *frame, MessageType type, uint64_t request_id, const char *body,
                          size_t body_length)
{
    frame->body = malloc(body_length == 0 ? 1 : body_length);
    if (frame->body == NULL) {
        return -1;
    }
    if (body_length > 0) {
        memcpy(frame->body, body, body_length);
    }
    frame->type = type;
    frame->request_id = request_id;
    frame->body_length = body_length;
    return 0;
}

int frame_make_error(uint64_t request_id, const char *code, const char *message, Frame *frame)
{
    json_object *body = json_object_new_object();
    if (body == NULL) {
        return -1;
    }
    json_object_object_add(body, "code", json_object_new_string(code));
    json_object_object_add(body, "message", json_object_new_string(message));
    const char *encoded = json_object_to_json_string_ext(body, JSON_C_TO_STRING_PLAIN);
    const int result = frame_set_body(frame, MESSAGE_ERROR, request_id, encoded, strlen(encoded));
    json_object_put(body);
    return result;
}

static bool valid_history_text(json_object *value, size_t limit)
{
    return json_object_is_type(value, json_type_string)
        && (size_t)json_object_get_string_len(value) <= limit
        && strlen(json_object_get_string(value)) == (size_t)json_object_get_string_len(value);
}

static bool valid_execution_history(json_object *records)
{
    if (!json_object_is_type(records, json_type_array) || json_object_array_length(records) > 4) {
        return false;
    }
    for (size_t index = 0; index < json_object_array_length(records); ++index) {
        json_object *record = json_object_array_get_idx(records, index);
        if (!json_object_is_type(record, json_type_object)) {
            return false;
        }
        json_object *command = json_object_object_get(record, "command");
        json_object *status = json_object_object_get(record, "status");
        json_object *effect = json_object_object_get(record, "effect");
        json_object *stage = json_object_object_get(record, "execution");
        json_object *code = json_object_object_get(record, "exit_code");
        if (!valid_history_text(command, 256) || !valid_history_text(status, 16)
            || !valid_history_text(effect, 16) || !valid_history_text(stage, 16)) {
            return false;
        }
        const char *state = json_object_get_string(status);
        const char *impact = json_object_get_string(effect);
        const char *execution = json_object_get_string(stage);
        if ((strcmp(state, "success") != 0 && strcmp(state, "failed") != 0
                && strcmp(state, "cancelled") != 0)
            || (strcmp(impact, "none") != 0 && strcmp(impact, "committed") != 0
                && strcmp(impact, "unknown") != 0)
            || (strcmp(execution, "completed") != 0 && strcmp(execution, "interrupted") != 0
                && strcmp(execution, "not_started") != 0)
            || (code != NULL && (!json_object_is_type(code, json_type_int)
                || json_object_get_int64(code) < -1 || json_object_get_int64(code) > 255))) {
            return false;
        }
    }
    return true;
}

static bool valid_history(json_object *history)
{
    if (history == NULL) {
        return true;
    }
    if (!json_object_is_type(history, json_type_array)) {
        return false;
    }
    size_t count = json_object_array_length(history);
    if (count > 16 || count % 2 != 0) {
        return false;
    }
    for (size_t index = 0; index < count; ++index) {
        json_object *entry = json_object_array_get_idx(history, index);
        if (!json_object_is_type(entry, json_type_object)) {
            return false;
        }
        json_object *role = json_object_object_get(entry, "role");
        json_object *content = json_object_object_get(entry, "content");
        if (!json_object_is_type(role, json_type_string) ||
            strlen(json_object_get_string(role)) != (size_t)json_object_get_string_len(role) ||
            strcmp(json_object_get_string(role), index % 2 == 0 ? "user" : "assistant") != 0 ||
            !valid_history_text(content, 2048)) {
            return false;
        }
        json_object *execution = NULL;
        if (json_object_object_get_ex(entry, "execution", &execution)
            && (index % 2 != 1 || !valid_execution_history(execution))) {
            return false;
        }
        json_object *web = NULL;
        if (json_object_object_get_ex(entry, "web_context", &web)) {
            if (index % 2 != 1 || !json_object_is_type(web, json_type_object)
                || strlen(json_object_to_json_string_ext(web, JSON_C_TO_STRING_PLAIN)) > 32768
                || !valid_history_text(json_object_object_get(web, "content"), 32768)) {
                return false;
            }
            json_object *calls = json_object_object_get(web, "server_tool_calls");
            if (!json_object_is_type(calls, json_type_array)
                || json_object_array_length(calls) == 0) {
                return false;
            }
            for (size_t item = 0; item < json_object_array_length(calls); ++item) {
                if (!json_object_is_type(
                        json_object_array_get_idx(calls, item), json_type_object)) {
                    return false;
                }
            }
            json_object *reasoning = NULL;
            if (json_object_object_get_ex(web, "reasoning_content", &reasoning)
                && !valid_history_text(reasoning, 32768)) {
                return false;
            }
            json_object *annotations = NULL;
            if (json_object_object_get_ex(web, "annotations", &annotations)
                && !json_object_is_type(annotations, json_type_array)) {
                return false;
            }
        }
        json_object *followups = NULL;
        if (json_object_object_get_ex(entry, "followups", &followups)) {
            if (index % 2 != 0 || !json_object_is_type(followups, json_type_array)
                || json_object_array_length(followups) > 4) {
                return false;
            }
            for (size_t item = 0; item < json_object_array_length(followups); ++item) {
                if (!valid_history_text(json_object_array_get_idx(followups, item), 512)) {
                    return false;
                }
            }
        }
    }
    return true;
}

static const char echo_prefix[] = "server received: ";

int validate_request_body(json_object *body, uint64_t request_id, Frame *response)
{
    json_object *query = json_object_object_get(body, "query");
    const char *code = "INVALID_REQUEST";
    const char *error;
    if (!json_object_is_type(query, json_type_string) ||
        text_is_blank(json_object_get_string(query), (size_t)json_object_get_string_len(query))) {
        error = "query必须是非空白字符串";
    } else if (!valid_history(json_object_object_get(body, "history"))) {
        error = "会话历史格式或长度非法";
    } else {
        /* 保留原有响应大小边界。JSON 转义每个输入字节最多占六字节。 */
        const size_t overhead = sizeof("{\"text\":,\"sources\":[]}") - 1 + sizeof(echo_prefix) - 1;
        size_t limit = RAGENT_MAX_BODY_SIZE - overhead;
        if ((size_t)json_object_get_string_len(query) <= (limit - 2) / 6) {
            return 0;
        }
        size_t encoded_length;
        if (json_object_to_json_string_length(query, JSON_C_TO_STRING_PLAIN, &encoded_length)
            == NULL) {
            return -1;
        }
        if (encoded_length <= limit) {
            return 0;
        }
        code = "INTERNAL_ERROR";
        error = "编码后的响应超过消息体上限";
    }
    return frame_make_error(request_id, code, error, response) == 0 ? 1 : -1;
}

int handle_fixed_request(const Frame *request, Frame *response)
{
    if (request->type != MESSAGE_CHAT_REQUEST && request->type != MESSAGE_RAG_REQUEST &&
        request->type != MESSAGE_CMD_REQUEST && request->type != MESSAGE_AGENT_REQUEST &&
        request->type != MESSAGE_PING) {
        return frame_make_error(
            request->request_id, "UNSUPPORTED_MESSAGE_TYPE", "消息类型未知或方向不合法", response);
    }

    json_object *body = json_parse_object(request->body, request->body_length);
    if (body == NULL) {
        return frame_make_error(
            request->request_id, "INVALID_REQUEST", "消息体必须是合法UTF-8 JSON对象", response);
    }
    if (request->type == MESSAGE_PING) {
        json_object_put(body);
        return frame_set_body(response, MESSAGE_PONG, request->request_id, "{}", 2);
    }

    int checked = validate_request_body(body, request->request_id, response);
    if (checked != 0) {
        json_object_put(body);
        return checked < 0 ? -1 : 0;
    }

    json_object *query = json_object_object_get(body, "query");
    size_t query_length = (size_t)json_object_get_string_len(query);
    size_t text_length = sizeof(echo_prefix) - 1 + query_length;
    char *buffer = malloc(text_length);
    if (buffer == NULL) {
        json_object_put(body);
        return -1;
    }
    memcpy(buffer, echo_prefix, sizeof(echo_prefix) - 1);
    memcpy(buffer + sizeof(echo_prefix) - 1, json_object_get_string(query), query_length);
    json_object *text = json_object_new_string_len(buffer, (int)text_length);
    free(buffer);
    json_object *result = json_object_new_object();
    json_object *sources = json_object_new_array();
    if (text == NULL || result == NULL || sources == NULL) {
        json_object_put(text);
        json_object_put(result);
        json_object_put(sources);
        json_object_put(body);
        return -1;
    }
    json_object_object_add(result, "text", text);
    json_object_object_add(result, "sources", sources);
    const char *encoded = json_object_to_json_string_ext(result, JSON_C_TO_STRING_PLAIN);
    const size_t encoded_length = strlen(encoded);
    int status = frame_set_body(response, MESSAGE_RESPONSE, request->request_id,
                                encoded, encoded_length);
    json_object_put(result);
    json_object_put(body);
    return status;
}
