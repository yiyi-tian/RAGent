#include "server/config.h"
#include "server/runtime.h"
#include <stdio.h>
#include <string.h>

int main(int argc, char **argv)
{
    if (argc == 2 && strcmp(argv[1], "--help") == 0) {
        puts("agent-server [--config PATH] [--host IPv4] [--port 0..65535]\n"
             "             [--max-connections N] [--max-pending-bytes N]\n"
             "             [--worker-threads N] [--task-capacity N] [--result-capacity N]\n"
             "             [--queue-timeout-ms N]");
        return 0;
    }
    ServerOptions options;
    char error[256] = {0};
    if (server_parse_options(argc, argv, &options, error, sizeof(error)) != 0) {
        fprintf(stderr, "agent-server: %s\n", error);
        return 2;
    }
    return server_execute(&options);
}
