#define _GNU_SOURCE
#include "client/transport.h"
#include "client/terminal.h"
#include <errno.h>
#include <limits.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

int64_t client_monotonic_ms(void)
{
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) {
        return -1;
    }
    return (int64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

static int wait_socket(ClientTransport *transport, short events, int64_t deadline_ms,
    int64_t request_started_ms)
{
    int result = -1;
    while (!*transport->interrupted) {
        struct timespec now;
        if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) {
            break;
        }
        const int64_t current_ms = (int64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000;
        const int64_t remaining = deadline_ms - current_ms;
        if (remaining <= 0) {
            errno = ETIMEDOUT;
            break;
        }
        int poll_ms = remaining > INT_MAX ? INT_MAX : (int)remaining;
        if (request_started_ms >= 0 && poll_ms > 200) {
            poll_ms = 200;
        }
        struct pollfd descriptor = {
            .fd = transport->socket_fd,
            .events = events,
            .revents = 0,
        };
        if (request_started_ms >= 0) {
            transport->progress(transport->progress_context, "等待服务响应");
        }
        const int count = poll(&descriptor, 1, poll_ms);
        if (count < 0) {
            if (errno == EINTR) {
                continue;
            }
            break;
        }
        if (count == 0) {
            if (request_started_ms >= 0) {
                transport->progress(transport->progress_context, "等待服务响应");
            }
            continue;
        }
        if ((descriptor.revents & (events | POLLERR | POLLHUP)) != 0) {
            result = 0;
            break;
        }
        if ((descriptor.revents & POLLNVAL) != 0) {
            errno = EBADF;
            break;
        }
    }
    int saved_errno = *transport->interrupted ? EINTR : errno;
    if (result != 0) {
        transport->progress(transport->progress_context, NULL);
    }
    if (result != 0 && saved_errno == ETIMEDOUT) {
        fprintf(stderr, "网络等待超时，连接关闭；请求执行结果未知，不自动重试\n");
    }
    if (*transport->interrupted && request_started_ms >= 0) {
        fprintf(stderr, "已停止等待；服务端任务可能仍在执行，不自动重试。\n");
    }
    errno = saved_errno;
    return result;
}

static int64_t deadline_after(unsigned timeout_ms)
{
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (int64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000 + timeout_ms;
}

int client_transport_open(ClientTransport *transport, const ClientOptions *options,
    volatile sig_atomic_t *interrupted, ClientProgress progress, void *context)
{
    transport->interrupted = interrupted;
    transport->progress = progress;
    transport->progress_context = context;
    transport->socket_fd = make_ipv4_socket();
    transport->timeout_ms = options->timeout_ms;
    transport->next_request_id = 1;
    frame_decoder_init(&transport->decoder);
    transport->decoder.allow_stream = true;
    if (transport->socket_fd < 0) {
        return -1;
    }
    struct sockaddr_in address;
    if (set_ipv4_address(options->host, options->port, &address) != 0) {
        goto failure;
    }
    const int result = connect(transport->socket_fd, (struct sockaddr *)&address, sizeof(address));
    if (result < 0 && errno != EINPROGRESS) {
        goto failure;
    }
    if (result < 0) {
        if (wait_socket(transport, POLLOUT, deadline_after(transport->timeout_ms), -1) != 0) {
            goto failure;
        }
        int socket_error = 0;
        socklen_t error_size = sizeof(socket_error);
        if (getsockopt(transport->socket_fd, SOL_SOCKET, SO_ERROR,
                &socket_error, &error_size) != 0) {
            goto failure;
        }
        if (socket_error != 0) {
            errno = socket_error;
            goto failure;
        }
    }
    return 0;

failure:
    {
        const int saved_errno = errno;
        close(transport->socket_fd);
        transport->socket_fd = -1;
        frame_decoder_destroy(&transport->decoder);
        errno = saved_errno;
        return -1;
    }
}

void client_transport_close(ClientTransport *transport)
{
    frame_destroy(&transport->deferred);
    if (transport->socket_fd >= 0) {
        close(transport->socket_fd);
    }
    frame_decoder_destroy(&transport->decoder);
    transport->socket_fd = -1;
}

bool client_transport_connected(const ClientTransport *transport)
{
    unsigned char byte;
    ssize_t count = recv(transport->socket_fd, &byte, 1, MSG_PEEK | MSG_DONTWAIT);
    return count < 0 && (errno == EAGAIN || errno == EINTR);
}

int client_transport_send_json(ClientTransport *transport, MessageType type,
    uint64_t id, json_object *body)
{
    const char *text = json_object_to_json_string_ext(body, JSON_C_TO_STRING_PLAIN);
    Frame frame = {
        .type = type,
        .stream = type == MESSAGE_COMMAND_RESULT,
        .request_id = id,
        .body = (unsigned char *)text,
        .body_length = strlen(text),
    };
    unsigned char *encoded = NULL;
    size_t length;
    if (frame_encode(&frame, &encoded, &length) != 0) {
        return -1;
    }
    size_t offset = 0;
    int64_t deadline = deadline_after(transport->timeout_ms);
    while (offset < length) {
        if (wait_socket(transport, POLLOUT, deadline, -1) != 0) {
            free(encoded);
            return -1;
        }
        ssize_t count = send(transport->socket_fd, encoded + offset, length - offset, MSG_NOSIGNAL);
        if (count < 0 && (errno == EINTR || errno == EAGAIN)) {
            continue;
        }
        if (count <= 0) {
            free(encoded);
            return -1;
        }
        offset += (size_t)count;
    }
    free(encoded);
    return 0;
}

int client_transport_receive(ClientTransport *transport, Frame *frame, bool show_wait)
{
    int64_t deadline = deadline_after(transport->timeout_ms);
    while (!*transport->interrupted) {
        const char *error = NULL;
        int decoded = frame_decoder_next(&transport->decoder, frame, &error);
        if (decoded > 0) {
            return 0;
        }
        int64_t started = show_wait ? deadline - transport->timeout_ms : -1;
        if (decoded < 0 || wait_socket(transport, POLLIN, deadline, started) != 0) {
            return -1;
        }
        unsigned char bytes[16384];
        ssize_t count = recv(transport->socket_fd, bytes, sizeof(bytes), 0);
        if (count < 0 && (errno == EINTR || errno == EAGAIN)) {
            continue;
        }
        if (count <= 0 || frame_decoder_append(&transport->decoder, bytes, (size_t)count) != 0) {
            return -1;
        }
    }
    return -1;
}

int client_transport_exchange(ClientTransport *transport, MessageType type, const char *query,
    json_object *history, bool show_wait, ClientProposal proposal, void *context, Frame *reply)
{
    if (transport->next_request_id == UINT64_MAX) {
        fprintf(stderr, "请求ID耗尽，请重新连接\n");
        return -1;
    }
    json_object *body = json_object_new_object();
    if (body == NULL) {
        return -1;
    }
    if (type != MESSAGE_PING) {
        json_object_object_add(body, "query", json_object_new_string(query));
        if (history != NULL && json_object_array_length(history) > 0) {
            json_object_object_add(body, "history", json_object_get(history));
        }
    }
    if (transport->whitelist_only) {
        json_object_object_add(body, "intent", json_object_new_string("whitelist_management"));
    }
    const char *json = json_object_to_json_string_ext(body, JSON_C_TO_STRING_PLAIN);
    Frame request = {
        .type = type,
        .stream = type >= MESSAGE_CHAT_REQUEST && type <= MESSAGE_AGENT_REQUEST,
        .request_id = transport->next_request_id++,
        .body = (unsigned char *)json,
        .body_length = strlen(json),
    };
    unsigned char *encoded = NULL;
    size_t encoded_length = 0;
    if (frame_encode(&request, &encoded, &encoded_length) != 0) {
        json_object_put(body);
        fprintf(stderr, "无法编码HTTP请求\n");
        return -1;
    }
    int64_t deadline = deadline_after(transport->timeout_ms);
    size_t offset = 0;
    while (offset < encoded_length) {
        if (wait_socket(transport, POLLOUT, deadline, -1) != 0) {
            goto io_error;
        }
        const ssize_t sent =
            send(transport->socket_fd, encoded + offset, encoded_length - offset, MSG_NOSIGNAL);
        if (sent < 0) {
            if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK) {
                continue;
            }
            goto io_error;
        }
        if (sent == 0) {
            errno = EPIPE;
            goto io_error;
        }
        offset += (size_t)sent;
    }
    free(encoded);
    json_object_put(body);

    int64_t request_started_ms = -1;
    if (show_wait && type != MESSAGE_PING) {
        request_started_ms = deadline - transport->timeout_ms;
    }
    unsigned proposal_rounds = 0;
    unsigned char buffer[16384];
    bool displayed = false;
    while (true) {
        Frame response = {0};
        const char *decode_error = NULL;
        int decoded;
        if (transport->deferred.body != NULL) {
            response = transport->deferred;
            memset(&transport->deferred, 0, sizeof(transport->deferred));
            decoded = 1;
        } else {
            decoded = frame_decoder_next(&transport->decoder, &response, &decode_error);
        }
        if (decoded < 0) {
            transport->progress(transport->progress_context, NULL);
            fprintf(
                stderr, "服务端HTTP响应非法: %s\n", decode_error == NULL ? "未知错误" : decode_error);
            return -1;
        }
        if (decoded > 0 && response.type == MESSAGE_TEXT_DELTA) {
            json_object *body = json_parse_object(response.body, response.body_length);
            json_object *delta = json_object_object_get(body, "delta");
            bool valid = request.stream && response.request_id == request.request_id &&
                json_object_is_type(delta, json_type_string);
            if (valid) {
                transport->progress(transport->progress_context, NULL);
                valid = terminal_write(stdout, (const unsigned char *)json_object_get_string(delta),
                                       (size_t)json_object_get_string_len(delta)) == 0 &&
                    fflush(stdout) == 0;
            }
            json_object_put(body);
            frame_destroy(&response);
            if (!valid) {
                fputs("流式回答中断：收到非法正文增量。\n", stderr);
                return -1;
            }
            displayed = true;
            request_started_ms = -1;
            continue;
        }
        if (decoded > 0) {
            if (response.request_id != request.request_id ||
                !frame_decoder_empty(&transport->decoder)) {
                frame_destroy(&response);
                fprintf(stderr, "服务端响应ID或HTTP消息数量错误\n");
                return -1;
            }
            transport->progress(transport->progress_context, NULL);
            if (response.type == MESSAGE_COMMAND_PROPOSAL
                || response.type == MESSAGE_WHITELIST_PROPOSAL) {
                if (++proposal_rounds > 16 || proposal(context, &response) != 0) {
                    frame_destroy(&response);
                    return -1;
                }
                frame_destroy(&response);
                deadline = deadline_after(transport->timeout_ms);
                transport->progress(transport->progress_context, "等待服务响应");
                continue;
            }
            response.stream = displayed;
            if (displayed && response.type == MESSAGE_ERROR) {
                fputc('\n', stdout);
                fflush(stdout);
                fputs("流式回答中断。\n", stderr);
            }
            *reply = response;
            return 0;
        }
        if (wait_socket(transport, POLLIN, deadline, request_started_ms) != 0) {
            if (displayed) {
                fputc('\n', stdout);
                fputs("流式回答中断。\n", stderr);
            }
            return -1;
        }
        const ssize_t received = recv(transport->socket_fd, buffer, sizeof(buffer), 0);
        if (received < 0) {
            if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK) {
                continue;
            }
            return -1;
        }
        if (received == 0) {
            transport->progress(transport->progress_context, NULL);
            if (displayed) {
                fputc('\n', stdout);
            }
            fprintf(stderr, "服务端关闭连接或响应不完整\n");
            return -1;
        }
        if (frame_decoder_append(&transport->decoder, buffer, (size_t)received) != 0) {
            transport->progress(transport->progress_context, NULL);
            fprintf(stderr, "服务端响应超过接收缓冲上限\n");
            return -1;
        }
    }

io_error:
    free(encoded);
    json_object_put(body);
    print_system_error("网络请求");
    return -1;
}
