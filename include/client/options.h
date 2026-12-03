#ifndef RAGENT_CLIENT_OPTIONS_H
#define RAGENT_CLIENT_OPTIONS_H

#include "net/socket.h"
#include "protocol/protocol.h"
#include <stdbool.h>

typedef enum {
    CLIENT_MODE_AGENT,
    CLIENT_MODE_CHAT,
    CLIENT_MODE_RAG,
    CLIENT_MODE_CMD
} ClientMode;

typedef struct {
    char host[INET_ADDRSTRLEN];
    unsigned port;
    unsigned timeout_ms;
    ClientMode mode;
    const char *query;
    bool once;
    bool local_policy;
} ClientOptions;

const char *client_mode_name(ClientMode mode);
MessageType client_mode_message_type(ClientMode mode);
int client_parse_options(int argc, char **argv, ClientOptions *options);

#endif
