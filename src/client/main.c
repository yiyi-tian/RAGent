#define _GNU_SOURCE
#include "client/options.h"
#include "client/session.h"
#include <locale.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>

static volatile sig_atomic_t interrupted = 0;

static void interrupt_handler(int signal_number)
{
    (void)signal_number;
    interrupted = 1;
}

int main(int argc, char **argv)
{
    setlocale(LC_CTYPE, "");
    if (argc == 2 && strcmp(argv[1], "--help") == 0) {
        puts("agent [--host IPv4] [--port PORT] [--timeout-ms N]\n"
             "      [--mode agent|chat|rag|cmd --query TEXT] [--remote-only]\n"
             "响应等待默认 130000 毫秒，可通过 --timeout-ms 调整。");
        return 0;
    }
    struct sigaction action;
    memset(&action, 0, sizeof(action));
    action.sa_handler = interrupt_handler;
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGINT, &action, NULL) != 0) {
        print_system_error("sigaction");
        return 1;
    }
    setvbuf(stdin, NULL, _IONBF, 0);
    ClientOptions options;
    if (client_parse_options(argc, argv, &options) != 0) {
        return 2;
    }
    return client_run(&options, &interrupted);
}
