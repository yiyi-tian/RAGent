#ifndef RAGENT_SERVER_CONFIG_H
#define RAGENT_SERVER_CONFIG_H

#include "net/socket.h"
#include <stddef.h>

typedef struct {
    char host[INET_ADDRSTRLEN];
    char agent_url[1024];
    unsigned agent_timeout_ms;
    unsigned queue_timeout_ms;
    unsigned port;
    unsigned max_connections;
    unsigned max_pending_bytes;
    unsigned worker_threads;
    unsigned task_capacity;
    unsigned result_capacity;
} ServerOptions;

int server_parse_options(int argc, char **argv, ServerOptions *options,
    char *error, size_t error_size);

#endif
