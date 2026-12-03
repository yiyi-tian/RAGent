#include "protocol/protocol.h"
#include "picohttpparser.h"

#include <ctype.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

static const struct {
    MessageType type;
    const char *path;
} request_routes[] = {
    {MESSAGE_CHAT_REQUEST, "/v1/chat"},
    {MESSAGE_RAG_REQUEST, "/v1/rag"},
    {MESSAGE_CMD_REQUEST, "/v1/cmd"},
    {MESSAGE_AGENT_REQUEST, "/v1/agent"},
    {MESSAGE_SESSION_OPEN, "/v1/session"},
    {MESSAGE_COMMAND_RESULT, "results"},
    {MESSAGE_TASK_CANCEL, "cancel"},
    {MESSAGE_TASK_HEARTBEAT, "heartbeat"},
    {MESSAGE_COMMAND_QUESTION, "question"},
    {MESSAGE_PING, "/health"},
};

static const struct {
    MessageType type;
    const char *kind;
} response_kinds[] = {
    {MESSAGE_RESPONSE, "response"},
    {MESSAGE_TEXT_DELTA, "text_delta"},
    {MESSAGE_ERROR, "error"},
    {MESSAGE_COMMAND_PROPOSAL, "command_proposal"},
    {MESSAGE_SESSION_READY, "session_ready"},
    {MESSAGE_TASK_STATUS, "task_status"},
    {MESSAGE_QUESTION_RESPONSE, "question_response"},
    {MESSAGE_WHITELIST_PROPOSAL, "whitelist_proposal"},
    {MESSAGE_PONG, "health"},
};

void frame_decoder_init(FrameDecoder *decoder)
{
    memset(decoder, 0, sizeof(*decoder));
}

void frame_decoder_destroy(FrameDecoder *decoder)
{
    free(decoder->data);
    memset(decoder, 0, sizeof(*decoder));
}

bool frame_decoder_empty(const FrameDecoder *decoder)
{
    return decoder->length == 0;
}

int frame_decoder_append(FrameDecoder *decoder, const void *data, size_t length)
{
    const size_t maximum = RAGENT_MAX_BODY_SIZE + RAGENT_MAX_HEADER_SIZE + 16384U;
    if (length > 16384U || decoder->length > maximum - length) {
        return -1;
    }
    size_t required = decoder->length + length;
    if (required > decoder->capacity) {
        size_t capacity = decoder->capacity == 0 ? 16384U : decoder->capacity;
        while (capacity < required) {
            capacity = capacity > maximum / 2 ? maximum : capacity * 2;
        }
        unsigned char *resized = realloc(decoder->data, capacity);
        if (resized == NULL) {
            return -1;
        }
        decoder->data = resized;
        decoder->capacity = capacity;
    }
    memcpy(decoder->data + decoder->length, data, length);
    decoder->length = required;
    return 0;
}

static bool equal(const char *value, size_t length, const char *expected)
{
    return strlen(expected) == length && strncasecmp(value, expected, length) == 0;
}

static bool exact(const char *value, size_t length, const char *expected)
{
    return strlen(expected) == length && memcmp(value, expected, length) == 0;
}

static bool decimal(const char *value, size_t length, uint64_t *result)
{
    if (length == 0) {
        return false;
    }
    uint64_t number = 0;
    for (size_t index = 0; index < length; ++index) {
        if (value[index] < '0' || value[index] > '9') {
            return false;
        }
        unsigned digit = (unsigned)(value[index] - '0');
        if (number > (UINT64_MAX - digit) / 10) {
            return false;
        }
        number = number * 10 + digit;
    }
    *result = number;
    return true;
}

static bool token(const char *value, size_t length, const char *expected)
{
    size_t start = 0;
    while (start < length) {
        size_t end = start;
        while (end < length && value[end] != ',') {
            ++end;
        }
        size_t left = start;
        size_t right = end;
        while (left < right && (value[left] == ' ' || value[left] == '\t')) {
            ++left;
        }
        while (right > left && (value[right - 1] == ' ' || value[right - 1] == '\t')) {
            --right;
        }
        if (equal(value + left, right - left, expected)) {
            return true;
        }
        start = end + 1;
    }
    return false;
}

static int fail(FrameDecoder *decoder, unsigned status, const char **error, const char *text)
{
    decoder->http_status = status;
    *error = text;
    return -1;
}

static int route_request(FrameDecoder *decoder, Frame *frame, const char *method,
    size_t method_length, const char *path, size_t path_length, const char **error)
{
    bool health = exact(path, path_length, "/health");
    bool known = false;
    if (health) {
        frame->type = MESSAGE_PING;
        known = true;
    } else if (path_length > 10 && memcmp(path, "/v1/tasks/", 10) == 0) {
        size_t slash = 10;
        while (slash < path_length && path[slash] != '/') {
            ++slash;
        }
        uint64_t id;
        if (slash == path_length || !decimal(path + 10, slash - 10, &id) || id == 0
            || (frame->request_id != 0 && frame->request_id != id)) {
            return fail(decoder, 400, error, "任务ID非法或与请求头不一致");
        }
        frame->request_id = id;
        for (size_t index = 0; index < sizeof(request_routes) / sizeof(request_routes[0]);
             ++index) {
            if (request_routes[index].path[0] != '/'
                && exact(path + slash + 1, path_length - slash - 1, request_routes[index].path)) {
                frame->type = request_routes[index].type;
                known = true;
                break;
            }
        }
    } else {
        for (size_t index = 0; index < sizeof(request_routes) / sizeof(request_routes[0]);
             ++index) {
            if (request_routes[index].path[0] == '/'
                && exact(path, path_length, request_routes[index].path)) {
                frame->type = request_routes[index].type;
                known = true;
                break;
            }
        }
    }
    if (!known) {
        return fail(decoder, 404, error, "接口不存在");
    }
    if (!exact(method, method_length, health ? "GET" : "POST")) {
        return fail(decoder, 405, error, health ? "该接口仅支持GET" : "该接口仅支持POST");
    }
    return 0;
}

/* 每个响应分块承载一条 JSON 记录，终态记录之后必须有 HTTP 结束分块。 */
static int decode_stream(FrameDecoder *decoder, Frame *frame, const char **error)
{
    size_t digits = 0;
    size_t length = 0;
    while (digits < decoder->length && isxdigit(decoder->data[digits])) {
        unsigned char byte = decoder->data[digits++];
        unsigned value = isdigit(byte) ? byte - '0' : tolower(byte) - 'a' + 10;
        length = length * 16 + value;
        if (digits > 8 || length > RAGENT_MAX_BODY_SIZE) {
            return fail(decoder, 400, error, "HTTP流式分块过长");
        }
    }
    if (decoder->length < digits + 2) {
        return 0;
    }
    if (digits == 0 || memcmp(decoder->data + digits, "\r\n", 2) != 0 || length == 0) {
        return fail(decoder, 400, error, "HTTP流式分块非法或缺少终态");
    }
    const unsigned char *data = decoder->data + digits + 2;
    size_t total = digits + 2 + length + 2;
    if (decoder->length < total) {
        return 0;
    }
    if (data[length - 1] != '\n' || memcmp(data + length, "\r\n", 2) != 0) {
        return fail(decoder, 400, error, "HTTP流式记录非法");
    }
    json_object *body = json_parse_object(data, length - 1);
    json_object *kind = json_object_object_get(body, "kind");
    json_object *id = json_object_object_get(body, "request_id");
    if (!json_object_is_type(kind, json_type_string) || !json_object_is_type(id, json_type_string)
        || !decimal(json_object_get_string(id), json_object_get_string_len(id), &frame->request_id)
        || frame->request_id == 0) {
        json_object_put(body);
        return fail(decoder, 400, error, "HTTP流式记录标识非法");
    }
    for (size_t i = 0; i < sizeof(response_kinds) / sizeof(response_kinds[0]); ++i) {
        if (exact(json_object_get_string(kind), json_object_get_string_len(kind),
                response_kinds[i].kind)) {
            frame->type = response_kinds[i].type;
            break;
        }
    }
    if (frame->type == MESSAGE_TEXT_DELTA) {
        if (length > RAGENT_MAX_BODY_SIZE - decoder->streamed_bytes) {
            json_object_put(body);
            return fail(decoder, 400, error, "流式正文超出上限");
        }
        decoder->streamed_bytes += length;
    } else {
        if (frame->type != MESSAGE_RESPONSE && frame->type != MESSAGE_ERROR) {
            json_object_put(body);
            return fail(decoder, 400, error, "HTTP流式终态非法");
        }
        if (decoder->length < total + 5) {
            json_object_put(body);
            return 0;
        }
        if (memcmp(decoder->data + total, "0\r\n\r\n", 5) != 0) {
            json_object_put(body);
            return fail(decoder, 400, error, "HTTP流式结束分块非法");
        }
        total += 5;
        decoder->stream = false;
    }
    json_object_object_del(body, "kind");
    json_object_object_del(body, "request_id");
    const char *text = json_object_to_json_string_ext(body, JSON_C_TO_STRING_PLAIN);
    frame->body_length = strlen(text);
    frame->body = malloc(frame->body_length);
    if (frame->body != NULL) {
        memcpy(frame->body, text, frame->body_length);
    }
    frame->http_close = decoder->stream_close;
    json_object_put(body);
    if (frame->body == NULL) {
        return fail(decoder, 500, error, "无法分配流式响应");
    }
    decoder->length -= total;
    memmove(decoder->data, decoder->data + total, decoder->length);
    decoder->header_length = 0;
    return 1;
}

int frame_decoder_next(FrameDecoder *decoder, Frame *frame, const char **error)
{
    memset(frame, 0, sizeof(*frame));
    if (decoder->stream) {
        return decode_stream(decoder, frame, error);
    }
    if (decoder->length == 0) {
        return 0;
    }
    const char *data = (const char *)decoder->data;
    struct phr_header headers[64];
    size_t header_count = 64;
    const char *method = NULL;
    const char *path = NULL;
    const char *message = NULL;
    size_t method_length = 0;
    size_t path_length = 0;
    size_t message_length = 0;
    int minor = 0;
    int status = 0;
    bool response = decoder->length >= 5 && memcmp(data, "HTTP/", 5) == 0;
    int parsed;
    if (response) {
        parsed = phr_parse_response(data, decoder->length, &minor, &status,
            &message, &message_length, headers, &header_count, 0);
    } else {
        parsed = phr_parse_request(data, decoder->length, &method, &method_length,
            &path, &path_length, &minor, headers, &header_count, 0);
    }
    if (parsed == -2) {
        if (decoder->length >= RAGENT_MAX_HEADER_SIZE) {
            return fail(decoder, 431, error, "HTTP头部过长");
        }
        return 0;
    }
    if (parsed < 0 || minor > 1 || (size_t)parsed > RAGENT_MAX_HEADER_SIZE) {
        return fail(decoder, header_count >= 64 ? 431 : 400, error, "HTTP头部非法");
    }
    decoder->header_length = (size_t)parsed;
    uint64_t body_length = 0;
    bool length_seen = false;
    bool id_seen = false;
    bool host_seen = false;
    bool content_type = false;
    bool close_connection = minor == 0;
    bool explicit_close = false;
    bool content_type_seen = false;
    bool transfer = false;
    bool chunked = false;
    bool ndjson = false;
    for (size_t index = 0; index < header_count; ++index) {
        struct phr_header *header = &headers[index];
        if (header->name == NULL) {
            return fail(decoder, 400, error, "不支持折叠HTTP头部");
        }
        if (equal(header->name, header->name_len, "Content-Length")) {
            if (length_seen || !decimal(header->value, header->value_len, &body_length)) {
                return fail(decoder, 400, error, "Content-Length非法或重复");
            }
            length_seen = true;
        } else if (equal(header->name, header->name_len, "Transfer-Encoding")) {
            chunked = !transfer && equal(header->value, header->value_len, "chunked");
            transfer = true;
        } else if (!response && equal(header->name, header->name_len, "Accept")) {
            frame->stream = equal(header->value, header->value_len, "application/x-ndjson");
        } else if (equal(header->name, header->name_len, "Content-Encoding")) {
            return fail(decoder, 415, error, "不支持压缩消息体");
        } else if (equal(header->name, header->name_len, "Expect")) {
            return fail(decoder, 417, error, "不支持Expect请求头");
        } else if (equal(header->name, header->name_len, "Ragent-Request-Id")) {
            if (id_seen || !decimal(header->value, header->value_len, &frame->request_id)
                || frame->request_id == 0) {
                return fail(decoder, 400, error, "Ragent-Request-Id非法");
            }
            id_seen = true;
        } else if (equal(header->name, header->name_len, "Host")) {
            if (host_seen || header->value_len == 0) {
                return fail(decoder, 400, error, "Host非法或重复");
            }
            host_seen = true;
        } else if (equal(header->name, header->name_len, "Content-Type")) {
            if (content_type_seen) {
                return fail(decoder, 400, error, "Content-Type必须唯一");
            }
            content_type_seen = true;
            size_t end = 0;
            while (end < header->value_len && header->value[end] != ';') {
                ++end;
            }
            ndjson = equal(header->value, end, "application/x-ndjson");
            content_type = equal(header->value, end, "application/json");
            if (end < header->value_len) {
                const char *parameter = header->value + end + 1;
                size_t count = header->value_len - end - 1;
                while (count > 0 && (*parameter == ' ' || *parameter == '\t')) {
                    ++parameter;
                    --count;
                }
                content_type = content_type && (equal(parameter, count, "charset=utf-8")
                    || equal(parameter, count, "charset=\"utf-8\""));
            }
        } else if (equal(header->name, header->name_len, "Connection")) {
            explicit_close = explicit_close || token(header->value, header->value_len, "close");
            if (token(header->value, header->value_len, "keep-alive")) {
                close_connection = false;
            }
        }
    }
    if (decoder->allow_stream && response && status == 200 && ndjson && chunked && !length_seen) {
        decoder->stream = true;
        decoder->stream_close = close_connection || explicit_close;
        decoder->streamed_bytes = 0;
        decoder->length -= (size_t)parsed;
        memmove(decoder->data, decoder->data + parsed, decoder->length);
        return frame_decoder_next(decoder, frame, error);
    }
    if (transfer) {
        return fail(decoder, length_seen ? 400 : 501, error, "不支持Transfer-Encoding");
    }
    if (body_length > RAGENT_MAX_BODY_SIZE) {
        return fail(decoder, 413, error, "消息体长度超限");
    }
    if (!response) {
        if (minor == 1 && !host_seen) {
            return fail(decoder, 400, error, "HTTP/1.1必须提供Host");
        }
        if (route_request(decoder, frame, method, method_length, path, path_length, error) < 0) {
            return -1;
        }
        if (frame->type == MESSAGE_PING) {
            if (body_length != 0) {
                return fail(decoder, 400, error, "健康检查不接受消息体");
            }
        } else if (!length_seen || !content_type) {
            return fail(decoder, length_seen ? 415 : 411, error,
                "POST必须提供Content-Length和application/json");
        }
    } else if (!length_seen || !content_type) {
        return fail(decoder, 400, error, "HTTP响应必须提供JSON和Content-Length");
    }
    decoder->header_length = (size_t)parsed;
    size_t total = (size_t)parsed + (size_t)body_length;
    if (decoder->length < total) {
        return 0;
    }
    frame->http_close = close_connection || explicit_close;
    frame->http_status = response ? (unsigned)status : 0;
    if (!response && frame->type == MESSAGE_PING) {
        frame->body = malloc(2);
        if (frame->body != NULL) {
            memcpy(frame->body, "{}", 2);
        }
        frame->body_length = 2;
    } else {
        frame->body = malloc(body_length == 0 ? 1 : (size_t)body_length);
        if (frame->body != NULL) {
            memcpy(frame->body, data + parsed, (size_t)body_length);
        }
        frame->body_length = (size_t)body_length;
    }
    if (frame->body == NULL) {
        return fail(decoder, 500, error, "无法分配消息体");
    }
    if (response) {
        json_object *body = json_parse_object(frame->body, frame->body_length);
        json_object *kind = json_object_object_get(body, "kind");
        json_object *id = json_object_object_get(body, "request_id");
        bool valid = json_object_is_type(kind, json_type_string)
            && json_object_is_type(id, json_type_string);
        uint64_t identity = 0;
        if (valid) {
            const char *value = json_object_get_string(id);
            valid = decimal(value, (size_t)json_object_get_string_len(id), &identity)
                && identity != 0 && (!id_seen || identity == frame->request_id);
        }
        frame->type = 0;
        for (size_t index = 0; valid
            && index < sizeof(response_kinds) / sizeof(response_kinds[0]); ++index) {
            if (exact(json_object_get_string(kind),
                    (size_t)json_object_get_string_len(kind), response_kinds[index].kind)) {
                frame->type = response_kinds[index].type;
                break;
            }
        }
        if (!valid || frame->type == 0 || frame->type == MESSAGE_TEXT_DELTA
            || ((status >= 400) != (frame->type == MESSAGE_ERROR))
            || (frame->type != MESSAGE_ERROR && status != 200)) {
            json_object_put(body);
            frame_destroy(frame);
            return fail(decoder, 400, error, "响应类型、状态或请求ID非法");
        }
        frame->request_id = identity;
        json_object_object_del(body, "kind");
        json_object_object_del(body, "request_id");
        const char *text = json_object_to_json_string_ext(body, JSON_C_TO_STRING_PLAIN);
        size_t length = strlen(text);
        unsigned char *copy = malloc(length);
        if (copy == NULL) {
            json_object_put(body);
            frame_destroy(frame);
            return fail(decoder, 500, error, "无法分配响应体");
        }
        memcpy(copy, text, length);
        free(frame->body);
        frame->body = copy;
        frame->body_length = length;
        json_object_put(body);
    }
    decoder->length -= total;
    memmove(decoder->data, decoder->data + total, decoder->length);
    decoder->header_length = 0;
    decoder->http_status = 0;
    return 1;
}

static unsigned response_status(const Frame *frame, json_object *body)
{
    if (frame->http_status != 0) {
        return frame->http_status;
    }
    if (frame->type != MESSAGE_ERROR) {
        return 200;
    }
    const char *code = json_object_get_string(json_object_object_get(body, "code"));
    if (code == NULL) {
        return 500;
    }
    if (strcmp(code, "SERVER_BUSY") == 0) {
        return 503;
    }
    if (strcmp(code, "UPSTREAM_TIMEOUT") == 0) {
        return 504;
    }
    if (strcmp(code, "UPSTREAM_UNAVAILABLE") == 0) {
        return 502;
    }
    return strcmp(code, "INTERNAL_ERROR") == 0 ? 500 : 400;
}

static const char *reason(unsigned status)
{
    switch (status) {
        case 200:
            return "OK";
        case 400:
            return "Bad Request";
        case 404:
            return "Not Found";
        case 405:
            return "Method Not Allowed";
        case 408:
            return "Request Timeout";
        case 409:
            return "Conflict";
        case 410:
            return "Gone";
        case 411:
            return "Length Required";
        case 413:
            return "Content Too Large";
        case 415:
            return "Unsupported Media Type";
        case 417:
            return "Expectation Failed";
        case 431:
            return "Request Header Fields Too Large";
        case 501:
            return "Not Implemented";
        case 502:
            return "Bad Gateway";
        case 503:
            return "Service Unavailable";
        case 504:
            return "Gateway Timeout";
        default:
            return "Internal Server Error";
    }
}

int frame_encode(const Frame *frame, unsigned char **encoded, size_t *encoded_length)
{
    if (frame->body_length > RAGENT_MAX_BODY_SIZE) {
        return -1;
    }
    bool response = frame->type >= MESSAGE_RESPONSE && frame->type != MESSAGE_PING;
    char header[1024];
    const char *body = (const char *)frame->body;
    size_t length = frame->body_length;
    json_object *object = NULL;
    int header_length;
    if (response) {
        object = json_parse_object(frame->body, length);
        if (object == NULL) {
            return -1;
        }
        const char *kind = NULL;
        for (size_t index = 0; index < sizeof(response_kinds) / sizeof(response_kinds[0]);
             ++index) {
            if (response_kinds[index].type == frame->type) {
                kind = response_kinds[index].kind;
                break;
            }
        }
        if (kind == NULL) {
            json_object_put(object);
            return -1;
        }
        char identity[32];
        snprintf(identity, sizeof(identity), "%" PRIu64, frame->request_id);
        json_object_object_add(object, "request_id", json_object_new_string(identity));
        json_object_object_add(object, "kind", json_object_new_string(kind));
        body = json_object_to_json_string_ext(object, JSON_C_TO_STRING_PLAIN);
        length = strlen(body);
        unsigned status = response_status(frame, object);
        const char *allow = "";
        if (status == 405) {
            const char *message = json_object_get_string(json_object_object_get(object, "message"));
            allow = message != NULL && strstr(message, "GET") != NULL
                ? "Allow: GET\r\n" : "Allow: POST\r\n";
        }
        header_length = snprintf(header, sizeof(header),
            "HTTP/1.1 %u %s\r\nContent-Type: application/json; charset=utf-8\r\n"
            "Content-Length: %zu\r\nCache-Control: no-store\r\nConnection: %s\r\n%s\r\n",
            status, reason(status), length, frame->http_close ? "close" : "keep-alive", allow);
    } else {
        const char *path = NULL;
        char task_path[96];
        for (size_t index = 0; index < sizeof(request_routes) / sizeof(request_routes[0]);
             ++index) {
            if (request_routes[index].type == frame->type) {
                path = request_routes[index].path;
                break;
            }
        }
        if (path == NULL) {
            return -1;
        }
        if (frame->type >= MESSAGE_COMMAND_RESULT && frame->type <= MESSAGE_COMMAND_QUESTION
            && frame->type != MESSAGE_SESSION_OPEN) {
            snprintf(task_path, sizeof(task_path), "/v1/tasks/%" PRIu64 "/%s",
                frame->request_id, path);
            path = task_path;
        }
        if (frame->type == MESSAGE_PING) {
            length = 0;
        }
        header_length = snprintf(header, sizeof(header),
            "%s %s HTTP/1.1\r\nHost: localhost\r\nRagent-Request-Id: %" PRIu64 "\r\n"
            "%sContent-Type: application/json\r\nContent-Length: %zu\r\n"
            "Connection: keep-alive\r\n\r\n",
            frame->type == MESSAGE_PING ? "GET" : "POST", path, frame->request_id,
            frame->stream ? "Accept: application/x-ndjson\r\n" : "", length);
    }
    if (header_length < 0 || (size_t)header_length >= sizeof(header)
        || length > RAGENT_MAX_BODY_SIZE) {
        json_object_put(object);
        return -1;
    }
    size_t total = (size_t)header_length + length;
    unsigned char *bytes = malloc(total);
    if (bytes == NULL) {
        json_object_put(object);
        return -1;
    }
    memcpy(bytes, header, (size_t)header_length);
    if (length > 0) {
        memcpy(bytes + header_length, body, length);
    }
    json_object_put(object);
    *encoded = bytes;
    *encoded_length = total;
    return 0;
}
