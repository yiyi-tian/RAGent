#define _GNU_SOURCE
#include "executor/container.h"
#include "protocol/protocol.h"
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static volatile sig_atomic_t cancelled;

static void stop(int number)
{
    (void)number;
    cancelled = 1;
}

int main(int argc, char **argv)
{
    if (argc != 4 || signal(SIGPIPE, SIG_IGN) == SIG_ERR) {
        return 2;
    }
    int root = open(argv[1], O_PATH | O_DIRECTORY | O_CLOEXEC);
    if (root < 0) {
        return 2;
    }
    struct sigaction action = { 0 };
    action.sa_handler = stop;
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGTERM, &action, NULL) != 0) {
        close(root);
        return 2;
    }
    ContainerResult *outcome = calloc(1, sizeof(*outcome));
    if (outcome == NULL) {
        close(root);
        return 2;
    }
    int status = container_command(
        argv[2], root, ".", argv[3], NULL, 0, NULL, NULL, &cancelled, outcome);
    json_object *result = json_object_new_object();
    json_object_object_add(result, "status", json_object_new_int(status));
    json_object_object_add(result, "invoked", json_object_new_boolean(outcome->invoked));
    json_object_object_add(
        result, "cleanup_failed", json_object_new_boolean(outcome->cleanup_failed));
    json_object_object_add(result,
        "output",
        json_object_new_string_len(outcome->command.output, (int)outcome->command.output_length));
    json_object_object_add(result, "exit_code", json_object_new_int(outcome->command.exit_code));
    puts(json_object_to_json_string_ext(result, JSON_C_TO_STRING_PLAIN));
    json_object_put(result);
    free(outcome);
    close(root);
    return 0;
}
