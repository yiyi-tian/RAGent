#define _POSIX_C_SOURCE 200809L
#include "server/agent_http.h"
#include <curl/curl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <time.h>

static char endpoint[1024];
static unsigned timeout = 12000;
static bool tasks_enabled;
static json_object *model_info;

static void load_model_info(void);
typedef struct {
    unsigned char *data;
    size_t length;
} Buffer;

struct AgentHttpTransfer {
    CURL *handle;
    json_object *request_body;
    struct curl_slist *headers;
    Buffer response_body;
    Buffer stream_line;
    bool stream;
    bool terminal;
    size_t streamed_bytes;
    int (*emit)(void *, const unsigned char *, size_t);
    void *context;
};

int agent_http_configure(const char *url, unsigned timeout_ms)
{
    if (strlen(url) >= sizeof(endpoint)) {
        return -1;
    }
    strcpy(endpoint, url);
    size_t length = strlen(url);
    tasks_enabled = length >= 6 && strcmp(url + length - 6, "/tasks") == 0;
    timeout = timeout_ms;
    if (curl_global_init(CURL_GLOBAL_DEFAULT) != CURLE_OK) {
        return -1;
    }
    load_model_info();
    return 0;
}

bool agent_http_enabled(void)
{
    return endpoint[0] != '\0';
}

bool agent_http_tasks_enabled(void)
{
    return tasks_enabled;
}

static size_t receive_body(char *data, size_t size, size_t count, void *context)
{
    Buffer *buffer = context;
    size_t length = size * count;
    if (length > RAGENT_MAX_BODY_SIZE - buffer->length) {
        return 0;
    }
    unsigned char *next = realloc(buffer->data, buffer->length + length + 1);
    if (!next) {
        return 0;
    }
    buffer->data = next;
    memcpy(next + buffer->length, data, length);
    buffer->length += length;
    next[buffer->length] = 0;
    return length;
}

static size_t stream_header(char *data, size_t size, size_t count, void *context)
{
    AgentHttpTransfer *transfer = context;
    size_t length = size * count;
    const char prefix[] = "Content-Type: application/x-ndjson";
    if (length >= 5 && memcmp(data, "HTTP/", 5) == 0) {
        transfer->stream = false;
    } else if (length >= sizeof(prefix) &&
               strncasecmp(data, prefix, sizeof(prefix) - 1) == 0 &&
               (data[sizeof(prefix) - 1] == '\r' || data[sizeof(prefix) - 1] == ';')) {
        transfer->stream = true;
    }
    return length;
}

static size_t stream_body(char *data, size_t size, size_t count, void *context)
{
    AgentHttpTransfer *transfer = context;
    if (!transfer->stream) {
        return receive_body(data, size, count, &transfer->response_body);
    }
    size_t length = size * count;
    size_t offset = 0;
    while (offset < length) {
        char *line = data + offset;
        char *newline = memchr(line, '\n', length - offset);
        size_t part = newline == NULL ? length - offset : (size_t)(newline - line);
        if (transfer->terminal || receive_body(line, 1, part, &transfer->stream_line) != part) {
            return 0;
        }
        if (newline == NULL) {
            break;
        }
        Buffer *record = &transfer->stream_line;
        json_object *object = json_parse_object(record->data, record->length);
        if (object == NULL) {
            return 0;
        }
        json_object *delta = json_object_object_get(object, "delta");
        if (json_object_is_type(delta, json_type_string)) {
            if (record->length + 1 > RAGENT_MAX_BODY_SIZE - transfer->streamed_bytes ||
                transfer->emit(transfer->context, record->data, record->length) != 0) {
                json_object_put(object);
                return 0;
            }
            transfer->streamed_bytes += record->length + 1;
        } else {
            transfer->terminal = true;
            if (receive_body((char *)record->data, 1, record->length,
                             &transfer->response_body) != record->length) {
                json_object_put(object);
                return 0;
            }
        }
        json_object_put(object);
        record->length = 0;
        offset += part + 1;
    }
    return length;
}

void agent_http_set_stream(AgentHttpTransfer *transfer,
                           int (*emit)(void *, const unsigned char *, size_t), void *context)
{
    transfer->emit = emit;
    transfer->context = context;
    curl_easy_setopt(transfer->handle, CURLOPT_HEADERFUNCTION, stream_header);
    curl_easy_setopt(transfer->handle, CURLOPT_HEADERDATA, transfer);
    curl_easy_setopt(transfer->handle, CURLOPT_WRITEFUNCTION, stream_body);
    curl_easy_setopt(transfer->handle, CURLOPT_WRITEDATA, transfer);
}

/* 仅在线程启动前读取本地配置；网络线程只使用缓存，不访问HTTP。 */
static void load_model_info(void)
{
    json_object_put(model_info);
    model_info = NULL;
    if (!endpoint[0]) {
        return;
    }
    char target[sizeof(endpoint) + 8];
    strcpy(target, endpoint);
    char *path = strrchr(target, '/');
    if (path == NULL || (strcmp(path, "/tasks") != 0 && strcmp(path, "/agent") != 0)) {
        return;
    }
    strcpy(path, "/health");
    CURL *curl = curl_easy_init();
    if (curl == NULL) {
        return;
    }
    Buffer buffer = {0};
    curl_easy_setopt(curl, CURLOPT_URL, target);
    curl_easy_setopt(curl, CURLOPT_TIMEOUT_MS, 2000L);
    curl_easy_setopt(curl, CURLOPT_NOSIGNAL, 1L);
    curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, receive_body);
    curl_easy_setopt(curl, CURLOPT_WRITEDATA, &buffer);
    CURLcode result = curl_easy_perform(curl);
    long status = 0;
    curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &status);
    curl_easy_cleanup(curl);
    json_object *body = result == CURLE_OK && status == 200
        ? json_parse_object(buffer.data, buffer.length) : NULL;
    json_object *info = body == NULL ? NULL : json_object_object_get(body, "model_info");
    if (json_object_is_type(info, json_type_object)) {
        model_info = json_object_get(info);
        json_object *documents = json_object_object_get(body, "documents_identity");
        if (json_object_is_type(documents, json_type_string)) {
            json_object_object_add(model_info, "documents_identity", json_object_get(documents));
        }
    } else {
        fputs("[WARN] 无法读取Agent模型配置，初始状态信息不可用\n", stderr);
    }
    json_object_put(body);
    free(buffer.data);
}

int agent_http_add_model_info(Frame *response)
{
    if (model_info == NULL) {
        return 0;
    }
    json_object *body = json_parse_object(response->body, response->body_length);
    if (body == NULL) {
        return -1;
    }
    json_object_object_add(body, "model_info", json_object_get(model_info));
    const char *text = json_object_to_json_string(body);
    unsigned char *copy = (unsigned char *)strdup(text);
    if (copy == NULL) {
        json_object_put(body);
        return -1;
    }
    free(response->body);
    response->body = copy;
    response->body_length = strlen(text);
    json_object_put(body);
    return 0;
}

int agent_http_prepare(const Frame *request, unsigned remaining_ms,
                       AgentHttpTransfer **prepared, Frame *response)
{
    if (remaining_ms == 0) {
        return frame_make_error(request->request_id, "UPSTREAM_TIMEOUT", "请求时限已到", response);
    }
    struct timespec started;
    if (clock_gettime(CLOCK_MONOTONIC, &started) != 0) {
        return frame_make_error(request->request_id, "INTERNAL_ERROR", "无法读取请求时钟", response);
    }
    json_object *body = json_parse_object(request->body, request->body_length);
    if (body == NULL) {
        return frame_make_error(request->request_id, "INVALID_REQUEST",
                                "消息体必须是合法UTF-8 JSON对象", response);
    }
    int checked = validate_request_body(body, request->request_id, response);
    if (checked != 0) {
        json_object_put(body);
        return checked < 0 ? -1 : 0;
    }
    const char *modes[] = {"", "chat", "rag", "cmd", "agent"};
    char id[32];
    snprintf(id, sizeof(id), "%llu", (unsigned long long)request->request_id);
    json_object_object_add(body, "request_id", json_object_new_string(id));
    json_object_object_add(body, "mode", json_object_new_string(modes[request->type]));
    unsigned budget_ms = remaining_ms < timeout ? remaining_ms : timeout;
    if (tasks_enabled && (request->type == MESSAGE_CMD_REQUEST ||
                          request->type == MESSAGE_AGENT_REQUEST)) {
        json_object *deadline_value = json_object_object_get(body, "private_deadline_ms");
        int64_t deadline = json_object_get_int64(deadline_value);
        int64_t left = deadline - ((int64_t)started.tv_sec * 1000 + started.tv_nsec / 1000000);
        if (left <= 0) {
            json_object_put(body);
            return frame_make_error(request->request_id, "UPSTREAM_TIMEOUT",
                                    "任务累计计算时限已到", response);
        }
        if ((uint64_t)left < budget_ms) {
            budget_ms = (unsigned)left;
        }
    }
    json_object_object_del(body, "private_deadline_ms");
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) {
        json_object_put(body);
        return frame_make_error(request->request_id, "INTERNAL_ERROR", "无法读取请求时钟", response);
    }
    int64_t elapsed_ms = (int64_t)(now.tv_sec - started.tv_sec) * 1000 +
                         (now.tv_nsec - started.tv_nsec) / 1000000;
    if (elapsed_ms >= budget_ms) {
        json_object_put(body);
        return frame_make_error(request->request_id, "UPSTREAM_TIMEOUT", "请求时限已到", response);
    }
    if (elapsed_ms > 0) {
        budget_ms -= (unsigned)elapsed_ms;
    }

    AgentHttpTransfer *transfer = calloc(1, sizeof(*transfer));
    if (transfer == NULL) {
        json_object_put(body);
        return -1;
    }
    transfer->request_body = body;
    transfer->handle = curl_easy_init();
    transfer->headers = curl_slist_append(NULL, "Content-Type: application/json");
    if (transfer->handle == NULL || transfer->headers == NULL) {
        agent_http_destroy(transfer);
        return -1;
    }
    if (request->stream) {
        struct curl_slist *headers = curl_slist_append(
            transfer->headers, "Accept: application/x-ndjson");
        if (headers == NULL) {
            agent_http_destroy(transfer);
            return -1;
        }
        transfer->headers = headers;
    }
    char target[sizeof(endpoint)];
    strcpy(target, endpoint);
    if (tasks_enabled && request->type != MESSAGE_CMD_REQUEST &&
        request->type != MESSAGE_AGENT_REQUEST) {
        strcpy(target + strlen(target) - 6, "/agent");
    }
    json_object_object_add(body, "timeout_ms", json_object_new_int64(budget_ms));
    CURL *curl = transfer->handle;
    curl_easy_setopt(curl, CURLOPT_URL, target);
    curl_easy_setopt(curl, CURLOPT_HTTPHEADER, transfer->headers);
    curl_easy_setopt(curl, CURLOPT_POSTFIELDS, json_object_to_json_string(body));
    curl_easy_setopt(curl, CURLOPT_TIMEOUT_MS, (long)budget_ms);
    curl_easy_setopt(curl, CURLOPT_NOSIGNAL, 1L);
    curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, receive_body);
    curl_easy_setopt(curl, CURLOPT_WRITEDATA, &transfer->response_body);
    *prepared = transfer;
    return 1;
}

CURL *agent_http_handle(const AgentHttpTransfer *transfer)
{
    return transfer->handle;
}

void agent_http_destroy(AgentHttpTransfer *transfer)
{
    if (transfer->handle != NULL) {
        curl_easy_cleanup(transfer->handle);
    }
    curl_slist_free_all(transfer->headers);
    json_object_put(transfer->request_body);
    free(transfer->response_body.data);
    free(transfer->stream_line.data);
    free(transfer);
}

int agent_http_complete(AgentHttpTransfer *transfer, const Frame *request, CURLcode status,
                        Frame *response)
{
    Buffer buffer = transfer->response_body;
    long http_status = 0;
    curl_easy_getinfo(transfer->handle, CURLINFO_RESPONSE_CODE, &http_status);
    bool complete = status == CURLE_OK && (!transfer->stream || transfer->terminal);
    json_object *result = complete ? json_parse_object(buffer.data, buffer.length) : NULL;
    if (transfer->stream && json_object_object_get(result, "code") != NULL) {
        http_status = 502;
    }
    json_object *text = NULL;
    json_object *sources = NULL;
    json_object *code = NULL;
    json_object *message = NULL;
    bool success = result && http_status == 200 &&
                   json_object_object_get_ex(result, "text", &text) &&
                   json_object_is_type(text, json_type_string) &&
                   json_object_object_get_ex(result, "sources", &sources) &&
                   json_object_is_type(sources, json_type_array);
    json_object *kind = result == NULL ? NULL : json_object_object_get(result, "kind");
    bool proposal = tasks_enabled && http_status == 200 &&
        json_object_is_type(kind, json_type_string) &&
        (strcmp(json_object_get_string(kind), "command_proposal") == 0
            || strcmp(json_object_get_string(kind), "whitelist_proposal") == 0);
    bool failure = result && http_status >= 400 &&
                   json_object_object_get_ex(result, "code", &code) &&
                   json_object_is_type(code, json_type_string) &&
                   json_object_object_get_ex(result, "message", &message) &&
                   json_object_is_type(message, json_type_string);
    if (failure) {
        const char *value = json_object_get_string(code);
        failure = strcmp(value, "INVALID_REQUEST") == 0 || strcmp(value, "SERVER_BUSY") == 0 ||
                  strcmp(value, "UPSTREAM_TIMEOUT") == 0 ||
                  strcmp(value, "UPSTREAM_UNAVAILABLE") == 0 ||
                  strcmp(value, "INTERNAL_ERROR") == 0;
    }
    if (success || failure || proposal) {
        response->type = MESSAGE_ERROR;
        if (proposal) {
            response->type = strcmp(json_object_get_string(kind), "whitelist_proposal") == 0
                ? MESSAGE_WHITELIST_PROPOSAL : MESSAGE_COMMAND_PROPOSAL;
        } else if (success) {
            response->type = MESSAGE_RESPONSE;
        }
        response->request_id = request->request_id;
        response->body = buffer.data;
        transfer->response_body.data = NULL;
        response->body_length = buffer.length;
        json_object_put(result);
        return 0;
    }
    json_object_put(result);
    fprintf(stderr, "[WARN] upstream req=%llu curl=%d http=%ld bytes=%zu\n",
            (unsigned long long)request->request_id, (int)status, http_status, buffer.length);
    return frame_make_error(request->request_id,
                            status == CURLE_OPERATION_TIMEDOUT ? "UPSTREAM_TIMEOUT"
                                                               : "UPSTREAM_UNAVAILABLE",
                            "Agent 服务不可用或响应非法",
                            response);
}
