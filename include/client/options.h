#ifndef RAGENT_CLIENT_OPTIONS_H
#define RAGENT_CLIENT_OPTIONS_H

#include "net/socket.h"
#include "protocol/protocol.h"
#include <stdbool.h>

typedef struct {
    char host[INET_ADDRSTRLEN];
    unsigned port;
    unsigned timeout_ms;
    const char *query;
    bool once;
    bool local_policy;
} ClientOptions;

int client_parse_options(int argc, char **argv, ClientOptions *options);

#endif
