#define _GNU_SOURCE
#include "server/runtime.h"
#include "server/agent_http.h"

#include "net/socket.h"
#include "protocol/protocol.h"
#include "server/worker_pool.h"
#include "server/task_bridge.h"

#include <errno.h>
#include <inttypes.h>
#include <limits.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/resource.h>
#include <time.h>
#include <sys/signalfd.h>
#include <sys/socket.h>
#include <unistd.h>

typedef struct OutputChunk {
    unsigned char *data;
    size_t length;
    struct OutputChunk *next;
} OutputChunk;

typedef struct {
    int socket_fd;
    uint64_t id;
    uint64_t last_request_id;
    uint64_t expired_task_id;
    bool in_flight;
    bool stream_open;
    bool close_after_response;
    int64_t received_ms;
    int64_t body_started_ms;
    WorkerLifetime *lifetime;
    TaskBridge task;
    FrameDecoder decoder;
    OutputChunk *output_head;
    OutputChunk *output_tail;
    size_t output_offset;
    size_t pending_bytes;
    uint32_t interest;
} Connection;

typedef struct {
    ServerOptions options;
    int listener_fd;
    int epoll_fd;
    int signal_fd;
    Connection *connections;
    size_t connection_count;
    uint64_t next_connection_id;
    WorkerPool *workers;
} Server;

static int64_t monotonic_ms(void)
{
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (int64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

static int watch_fd(Server *server, int operation, int fd, uint64_t id, uint32_t flags)
{
    struct epoll_event event = {.events = flags, .data.u64 = id};
    return epoll_ctl(server->epoll_fd, operation, fd, &event);
}

static void output_chunks_destroy(OutputChunk *chunk)
{
    while (chunk != NULL) {
        OutputChunk *next = chunk->next;
        free(chunk->data);
        free(chunk);
        chunk = next;
    }
}

static void connection_destroy(Connection *connection)
{
    worker_lifetime_cancel(connection->lifetime);
    worker_lifetime_release(connection->lifetime);
    if (connection->socket_fd >= 0) {
        close(connection->socket_fd);
    }
    task_bridge_destroy(&connection->task);
    frame_decoder_destroy(&connection->decoder);
    output_chunks_destroy(connection->output_head);
    memset(connection, 0, sizeof(*connection));
    connection->socket_fd = -1;
}

static void remove_connection(Server *server, size_t index)
{
    connection_destroy(&server->connections[index]);
    worker_pool_wake(server->workers);
    --server->connection_count;
}

static size_t find_connection(const Server *server, uint64_t id)
{
    if (id < 3) {
        return server->options.max_connections;
    }
    size_t index = (size_t)((id - 3) % server->options.max_connections);
    if (server->connections[index].socket_fd >= 0 && server->connections[index].id == id) {
        return index;
    }
    return server->options.max_connections;
}

static int update_interest(Server *server, Connection *connection)
{
    uint32_t interest = EPOLLRDHUP;
    if (!connection->in_flight && !connection->close_after_response) {
        interest |= EPOLLIN;
    }
    if (connection->output_head != NULL) {
        interest |= EPOLLOUT;
    }
    if (interest == connection->interest) {
        return 0;
    }
    if (watch_fd(server, EPOLL_CTL_MOD, connection->socket_fd, connection->id, interest) != 0) {
        return -1;
    }
    connection->interest = interest;
    return 0;
}

static int encode_stream(Connection *connection, OutputChunk *chunk, const Frame *frame)
{
    unsigned char *encoded = NULL;
    size_t length = 0;
    if (frame_encode(frame, &encoded, &length) != 0) {
        return -1;
    }
    unsigned char *body = memmem(encoded, length, "\r\n\r\n", 4);
    if (body == NULL) {
        free(encoded);
        return -1;
    }
    body += 4;
    size_t body_length = length - (size_t)(body - encoded);
    const char *header = connection->stream_open ? "" :
        "HTTP/1.1 200 OK\r\nContent-Type: application/x-ndjson\r\n"
        "Transfer-Encoding: chunked\r\nCache-Control: no-store\r\n";
    const char *connection_header = connection->stream_open ? "" :
        connection->close_after_response ? "Connection: close\r\n\r\n" :
        "Connection: keep-alive\r\n\r\n";
    char prefix[256];
    int prefix_length = snprintf(prefix, sizeof(prefix), "%s%s%zx\r\n",
                                 header, connection_header, body_length + 1);
    bool more = frame->type == MESSAGE_TEXT_DELTA;
    const char *suffix = more ? "\n\r\n" : "\n\r\n0\r\n\r\n";
    size_t suffix_length = strlen(suffix);
    if (prefix_length < 0 || (size_t)prefix_length >= sizeof(prefix)) {
        free(encoded);
        return -1;
    }
    chunk->length = (size_t)prefix_length + body_length + suffix_length;
    chunk->data = malloc(chunk->length);
    if (chunk->data == NULL) {
        free(encoded);
        return -1;
    }
    memcpy(chunk->data, prefix, (size_t)prefix_length);
    memcpy(chunk->data + prefix_length, body, body_length);
    memcpy(chunk->data + prefix_length + body_length, suffix, suffix_length);
    free(encoded);
    connection->stream_open = more;
    return 0;
}

static int queue_frame(Server *server, Connection *connection, Frame *frame)
{
    if ((frame->type == MESSAGE_PONG || frame->type == MESSAGE_SESSION_READY)
        && agent_http_add_model_info(frame) != 0) {
        return -1;
    }
    frame->http_close = connection->close_after_response;
    OutputChunk *chunk = calloc(1, sizeof(*chunk));
    if (chunk == NULL) {
        return -1;
    }
    if (connection->stream_open || frame->type == MESSAGE_TEXT_DELTA) {
        if (encode_stream(connection, chunk, frame) != 0) {
            free(chunk);
            return -1;
        }
    } else if (frame_encode(frame, &chunk->data, &chunk->length) != 0) {
        Frame error = {0};
        int status = frame_make_error(frame->request_id, "INTERNAL_ERROR",
            "编码后的HTTP响应超过上限或编码失败", &error);
        error.http_close = connection->close_after_response;
        if (status == 0) {
            status = frame_encode(&error, &chunk->data, &chunk->length);
        }
        frame_destroy(&error);
        if (status != 0) {
            free(chunk);
            return -1;
        }
    }
    if (chunk->length > server->options.max_pending_bytes - connection->pending_bytes) {
        free(chunk->data);
        free(chunk);
        errno = ENOBUFS;
        return -1;
    }
    if (connection->output_tail == NULL) {
        connection->output_head = chunk;
    } else {
        connection->output_tail->next = chunk;
    }
    connection->output_tail = chunk;
    connection->pending_bytes += chunk->length;
    return 0;
}

static int process_frame(Server *server, uint64_t connection_id, Connection *connection,
                         Frame *request)
{
    bool continuation = agent_http_tasks_enabled() &&
        (request->type == MESSAGE_COMMAND_RESULT || request->type == MESSAGE_TASK_CANCEL ||
         request->type == MESSAGE_TASK_HEARTBEAT || request->type == MESSAGE_COMMAND_QUESTION);
    if (request->request_id == 0) {
        if (connection->last_request_id == UINT64_MAX) {
            errno = EPROTO;
            return -1;
        }
        request->request_id = connection->last_request_id + 1;
    }
    if ((!continuation && request->request_id <= connection->last_request_id)
        || (continuation && request->request_id == connection->expired_task_id)) {
        Frame error = {0};
        bool expired = continuation && request->request_id == connection->expired_task_id;
        if (frame_make_error(request->request_id,
                expired ? "UPSTREAM_TIMEOUT" : "INVALID_REQUEST",
                expired ? "授权等待超时，任务已结束" : "request_id必须递增", &error) != 0) {
            return -1;
        }
        error.http_status = expired ? 410 : 400;
        int result = queue_frame(server, connection, &error);
        frame_destroy(&error);
        return result;
    }
    if (!continuation) {
        connection->last_request_id = request->request_id;
    }
    if (agent_http_tasks_enabled() || request->type == MESSAGE_SESSION_OPEN) {
        Frame direct = {0};
        int prepared = task_bridge_input(&connection->task, request, &direct);
        if (prepared < 0) {
            return -1;
        }
        if (prepared == 1) {
            int status = queue_frame(server, connection, &direct);
            frame_destroy(&direct);
            return status;
        }
    }
    if (request->type != MESSAGE_PING && request->type >= MESSAGE_CHAT_REQUEST &&
        request->type <= MESSAGE_AGENT_REQUEST) {
        WorkItem item = {
            .connection_id = connection_id,
            .lifetime = connection->lifetime,
            .frame = *request,
        };
        if (worker_pool_submit(server->workers, &item)) {
            request->body = NULL;
            return 0;
        }
        fprintf(stderr,
                "[INFO] conn=%" PRIu64 " req=%" PRIu64 " stage=queue status=SERVER_BUSY\n",
                connection_id,
                request->request_id);
        Frame busy = {0};
        if (frame_make_error(
                request->request_id, "SERVER_BUSY", "任务队列已满，请稍后重试。", &busy) != 0) {
            return -1;
        }
        if (agent_http_tasks_enabled() && task_bridge_output(&connection->task, &busy) != 0) {
            frame_destroy(&busy);
            return -1;
        }
        int result = queue_frame(server, connection, &busy);
        frame_destroy(&busy);
        return result;
    }
    Frame response = {0};
    if (handle_fixed_request(request, &response) != 0) {
        return -1;
    }
    int result = queue_frame(server, connection, &response);
    frame_destroy(&response);
    if (result != 0) {
        return -1;
    }
    return 0;
}

static int http_error(Server *server, Connection *connection, uint64_t request_id, unsigned status,
    const char *message)
{
    Frame error = {0};
    if (frame_make_error(request_id, "INVALID_REQUEST", message, &error) != 0) {
        return -1;
    }
    error.http_status = status;
    connection->in_flight = true;
    connection->close_after_response = true;
    int result = queue_frame(server, connection, &error);
    frame_destroy(&error);
    return result;
}

static int process_buffered(Server *server, Connection *connection)
{
    if (connection->in_flight || connection->close_after_response
        || frame_decoder_empty(&connection->decoder)) {
        return 0;
    }
    Frame request = {0};
    const char *error = NULL;
    int decoded = frame_decoder_next(&connection->decoder, &request, &error);
    if (decoded < 0) {
        uint64_t request_id = request.request_id;
        frame_destroy(&request);
        return http_error(server, connection, request_id, connection->decoder.http_status, error);
    }
    if (decoded == 0) {
        if (connection->decoder.header_length > 0 && connection->body_started_ms == 0) {
            connection->body_started_ms = monotonic_ms();
        }
        return 0;
    }
    connection->in_flight = true;
    connection->close_after_response = request.http_close;
    connection->received_ms = 0;
    connection->body_started_ms = 0;
    int result = process_frame(server, connection->id, connection, &request);
    frame_destroy(&request);
    return result;
}

static int read_requests(Server *server, Connection *connection)
{
    unsigned char bytes[16384];
    for (unsigned read_count = 0; read_count < 4 && !connection->in_flight; ++read_count) {
        const ssize_t count = recv(connection->socket_fd, bytes, sizeof(bytes), 0);
        if (count == 0) {
            errno = ECONNRESET;
            return -1;
        }
        if (count < 0) {
            if (errno == EINTR) {
                continue;
            }
            return errno == EAGAIN || errno == EWOULDBLOCK ? 0 : -1;
        }
        if (connection->received_ms == 0) {
            connection->received_ms = monotonic_ms();
        }
        if (frame_decoder_append(&connection->decoder, bytes, (size_t)count) != 0) {
            return http_error(server, connection, 0, 413, "接收缓冲超过上限");
        }
        if (process_buffered(server, connection) != 0) {
            return -1;
        }
    }
    return 0;
}

static int write_responses(Server *server, Connection *connection)
{
    size_t budget = 65536U;
    while (connection->output_head != NULL && budget > 0) {
        OutputChunk *chunk = connection->output_head;
        const size_t remaining = chunk->length - connection->output_offset;
        const size_t to_write = remaining < budget ? remaining : budget;
        const ssize_t count = send(
            connection->socket_fd, chunk->data + connection->output_offset, to_write, MSG_NOSIGNAL);
        if (count < 0) {
            if (errno == EINTR) {
                continue;
            }
            if (errno == EAGAIN || errno == EWOULDBLOCK) {
                return 0;
            }
            return -1;
        }
        if (count == 0) {
            errno = EPIPE;
            return -1;
        }
        connection->output_offset += (size_t)count;
        connection->pending_bytes -= (size_t)count;
        budget -= (size_t)count;
        if (connection->output_offset == chunk->length) {
            connection->output_head = chunk->next;
            if (connection->output_head == NULL) {
                connection->output_tail = NULL;
            }
            free(chunk->data);
            free(chunk);
            connection->output_offset = 0;
        }
    }
    if (connection->output_head == NULL && !connection->stream_open) {
        if (connection->close_after_response) {
            errno = ECONNRESET;
            return -1;
        }
        connection->in_flight = false;
        if (!frame_decoder_empty(&connection->decoder)) {
            connection->received_ms = monotonic_ms();
            return process_buffered(server, connection);
        }
    }
    return 0;
}

static void accept_connections(Server *server)
{
    for (unsigned accepted = 0; accepted < 64; ++accepted) {
        const int client_fd =
            accept4(server->listener_fd, NULL, NULL, SOCK_NONBLOCK | SOCK_CLOEXEC);
        if (client_fd < 0) {
            if (errno == EINTR || errno == ECONNABORTED) {
                continue;
            }
            if (errno == EAGAIN || errno == EWOULDBLOCK) {
                return;
            }
            print_system_error("accept4");
            return;
        }
        if (server->connection_count >= server->options.max_connections ||
            server->next_connection_id == UINT64_MAX) {
            fprintf(stderr,
                    "[INFO] stage=reject reason=%s\n",
                    server->connection_count >= server->options.max_connections
                        ? "max_connections"
                        : "connection_id_exhausted");
            close(client_fd);
            continue;
        }
        size_t slot = 0;
        while (server->connections[slot].socket_fd >= 0) {
            ++slot;
        }
        uint64_t id = server->next_connection_id;
        uint64_t remainder = (id - 3) % server->options.max_connections;
        uint64_t adjustment =
            (slot + server->options.max_connections - remainder) % server->options.max_connections;
        if (id > UINT64_MAX - adjustment - 1) {
            close(client_fd);
            return;
        }
        id += adjustment;
        server->next_connection_id = id + 1;
        WorkerLifetime *lifetime = worker_lifetime_create();
        if (lifetime == NULL) {
            close(client_fd);
            return;
        }
        if (watch_fd(server, EPOLL_CTL_ADD, client_fd, id, EPOLLIN | EPOLLRDHUP) != 0) {
            worker_lifetime_release(lifetime);
            print_system_error("epoll_ctl(ADD client)");
            close(client_fd);
            continue;
        }
        Connection *connection = &server->connections[slot];
        ++server->connection_count;
        memset(connection, 0, sizeof(*connection));
        connection->socket_fd = client_fd;
        connection->id = id;
        connection->lifetime = lifetime;
        connection->interest = EPOLLIN | EPOLLRDHUP;
        frame_decoder_init(&connection->decoder);
        fprintf(stderr, "[INFO] conn=%" PRIu64 " stage=accept\n", id);
    }
}

static int ensure_file_limit(const ServerOptions *options)
{
    struct rlimit limits;
    if (getrlimit(RLIMIT_NOFILE, &limits) != 0) {
        return -1;
    }
    const rlim_t required = options->max_connections + 2U * options->worker_threads + 64U;
    if (limits.rlim_cur >= required) {
        return 0;
    }
    if (limits.rlim_max < required) {
        fprintf(stderr, "文件描述符硬限制不足，需要至少 %ju\n", (uintmax_t)required);
        errno = EMFILE;
        return -1;
    }
    // 只提高本进程软限制，覆盖客户端、上游 HTTP 及控制描述符，不修改系统硬限制。
    limits.rlim_cur = required;
    return setrlimit(RLIMIT_NOFILE, &limits);
}

static int server_init(Server *server, const ServerOptions *options)
{
    memset(server, 0, sizeof(*server));
    server->listener_fd = -1;
    server->epoll_fd = -1;
    server->signal_fd = -1;
    server->options = *options;
    server->next_connection_id = 3;
    if (ensure_file_limit(options) != 0) {
        return -1;
    }
    server->connections = calloc(options->max_connections, sizeof(*server->connections));
    if (server->connections == NULL) {
        return -1;
    }
    for (size_t i = 0; i < options->max_connections; ++i) {
        server->connections[i].socket_fd = -1;
    }
    server->listener_fd = make_ipv4_socket();
    if (server->listener_fd < 0) {
        return -1;
    }
    int reuse = 1;
    if (setsockopt(server->listener_fd, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse)) != 0) {
        return -1;
    }
    struct sockaddr_in address;
    if (set_ipv4_address(options->host, options->port, &address) != 0) {
        return -1;
    }
    if (bind(server->listener_fd, (struct sockaddr *)&address, sizeof(address)) != 0 ||
        listen(server->listener_fd, (int)options->max_connections) != 0) {
        return -1;
    }
    socklen_t address_size = sizeof(address);
    if (getsockname(server->listener_fd, (struct sockaddr *)&address, &address_size) != 0) {
        return -1;
    }
    server->options.port = ntohs(address.sin_port);

    sigset_t mask;
    sigemptyset(&mask);
    sigaddset(&mask, SIGINT);
    sigaddset(&mask, SIGTERM);
    if (sigprocmask(SIG_BLOCK, &mask, NULL) != 0) {
        return -1;
    }
    server->signal_fd = signalfd(-1, &mask, SFD_NONBLOCK | SFD_CLOEXEC);
    if (server->signal_fd < 0) {
        return -1;
    }
    if (agent_http_configure(options->agent_url, options->agent_timeout_ms) != 0) {
        return -1;
    }
    server->workers = worker_pool_create(
        options->worker_threads, options->task_capacity, options->result_capacity,
        options->agent_timeout_ms, options->queue_timeout_ms);
    if (!server->workers) {
        return -1;
    }
    server->epoll_fd = epoll_create1(EPOLL_CLOEXEC);
    if (server->epoll_fd < 0) {
        return -1;
    }
    if (watch_fd(server, EPOLL_CTL_ADD, server->listener_fd, 0, EPOLLIN) != 0 ||
        watch_fd(server, EPOLL_CTL_ADD, server->signal_fd, 1, EPOLLIN) != 0 ||
        watch_fd(server, EPOLL_CTL_ADD, worker_pool_event_fd(server->workers), 2, EPOLLIN) != 0) {
        return -1;
    }
    return 0;
}

static void server_destroy(Server *server)
{
    for (size_t index = 0; server->connections && index < server->options.max_connections;
         ++index) {
        if (server->connections[index].socket_fd >= 0) {
            connection_destroy(&server->connections[index]);
        }
    }
    worker_pool_destroy(server->workers);
    free(server->connections);
    if (server->listener_fd >= 0) {
        close(server->listener_fd);
    }
    if (server->epoll_fd >= 0) {
        close(server->epoll_fd);
    }
    if (server->signal_fd >= 0) {
        close(server->signal_fd);
    }
}

static void deliver_completion(Server *server, WorkItem *item)
{
    size_t index = find_connection(server, item->connection_id);
    if (index == server->options.max_connections) {
        fprintf(stderr,
                "[INFO] conn=%" PRIu64 " req=%" PRIu64 " stage=discard reason=disconnect\n",
                item->connection_id,
                item->frame.request_id);
    } else {
        Connection *connection = &server->connections[index];
        if ((item->frame.type != MESSAGE_TEXT_DELTA && agent_http_tasks_enabled() &&
             task_bridge_output(&connection->task, &item->frame) != 0) ||
            item->frame.body == NULL || queue_frame(server, connection, &item->frame) != 0 ||
            update_interest(server, connection) != 0) {
            fprintf(stderr,
                    "[INFO] conn=%" PRIu64 " stage=close reason=发送缓冲达到上限或响应失败\n",
                    item->connection_id);
            remove_connection(server, index);
        }
    }
    frame_destroy(&item->frame);
}

static int process_completions(Server *server)
{
    uint64_t count;
    int fd = worker_pool_event_fd(server->workers);
    ssize_t n;
    do {
        n = read(fd, &count, sizeof(count));
    } while (n < 0 && errno == EINTR);
    if (n < 0 && errno != EAGAIN) {
        return -1;
    }
    for (unsigned i = 0; i < 64; ++i) {
        WorkItem item;
        if (!worker_pool_take(server->workers, &item)) {
            break;
        }
        deliver_completion(server, &item);
    }
    if (worker_pool_has_results(server->workers)) {
        uint64_t one = 1;
        do {
            n = write(fd, &one, sizeof(one));
        } while (n < 0 && errno == EINTR);
        if (n < 0 && errno != EAGAIN) {
            return -1;
        }
    }
    return 0;
}

static int server_run(Server *server)
{
    printf("Listening on %s:%u\n", server->options.host, server->options.port);
    fflush(stdout);
    struct epoll_event events[64];
    while (true) {
        for (size_t index = 0; index < server->options.max_connections; ++index) {
            Connection *connection = &server->connections[index];
            if (connection->socket_fd < 0) {
                continue;
            }
            Frame expired = {0};
            int state = task_bridge_expire(&connection->task, &expired, time(NULL));
            if (state == 1) {
                connection->expired_task_id = expired.request_id;
            }
            frame_destroy(&expired);
            if (state < 0) {
                remove_connection(server, index);
                continue;
            }
            if (!connection->in_flight && connection->received_ms != 0) {
                int64_t now = monotonic_ms();
                bool body = connection->body_started_ms != 0;
                int64_t start = body ? connection->body_started_ms : connection->received_ms;
                if (now - start >= (body ? 30000 : 10000)) {
                    if (http_error(server, connection, 0, 408, "HTTP报文接收超时") != 0
                        || update_interest(server, connection) != 0) {
                        remove_connection(server, index);
                    }
                }
            }
        }
        int wait_ms = 1000;
        for (unsigned index = 0; index < 64; ++index) {
            WorkItem item;
            int expired = worker_pool_expire(server->workers, &item, &wait_ms);
            if (expired < 0) {
                return -1;
            }
            if (expired == 0) {
                break;
            }
            deliver_completion(server, &item);
            if (index == 63) {
                wait_ms = 0;
            }
        }
        const int event_count = epoll_wait(server->epoll_fd, events, 64, wait_ms);
        if (event_count < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -1;
        }
        for (int event_index = 0; event_index < event_count; ++event_index) {
            const uint64_t id = events[event_index].data.u64;
            if (id == 1) {
                fprintf(
                    stderr, "[INFO] stage=shutdown connections=%zu\n", server->connection_count);
                return 0;
            }
            if (id == 2) {
                if (process_completions(server) != 0) {
                    return -1;
                }
                continue;
            }
            if (id == 0) {
                accept_connections(server);
                continue;
            }
            const size_t connection_index = find_connection(server, id);
            if (connection_index == server->options.max_connections) {
                continue;
            }
            Connection *connection = &server->connections[connection_index];
            const uint32_t flags = events[event_index].events;
            int failed = (flags & (EPOLLERR | EPOLLHUP | EPOLLRDHUP)) != 0;
            if (failed) {
                errno = ECONNRESET;
            }
            if (!failed && (flags & EPOLLIN) != 0 && read_requests(server, connection) != 0) {
                failed = 1;
            }
            // 网络线程刚生成的 PONG 或拒绝响应可立即尝试发送，EAGAIN 时再等待 EPOLLOUT。
            if (!failed && connection->output_head != NULL
                && write_responses(server, connection) != 0) {
                failed = 1;
            }
            if (!failed) {
                if (update_interest(server, connection) != 0) {
                    failed = 1;
                }
            }
            if (failed) {
                const char *reason;
                if (errno == ENOBUFS) {
                    reason = "发送缓冲达到上限";
                } else if (errno == EPROTO) {
                    reason = "HTTP消息或request_id非法";
                } else if (errno == ECONNRESET) {
                    reason = "连接断开";
                } else {
                    reason = strerror(errno == 0 ? ECONNRESET : errno);
                }
                fprintf(stderr, "[INFO] conn=%" PRIu64 " stage=close reason=%s\n", id, reason);
                remove_connection(server, connection_index);
            }
        }
    }
}

int server_execute(const ServerOptions *options)
{
    Server server;
    if (server_init(&server, options) != 0) {
        print_system_error("agent-server 初始化失败");
        server_destroy(&server);
        return 1;
    }
    const int result = server_run(&server);
    if (result != 0) {
        print_system_error("agent-server");
    }
    server_destroy(&server);
    return result == 0 ? 0 : 1;
}
