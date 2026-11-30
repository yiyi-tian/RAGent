#define _GNU_SOURCE
#include "client/options.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int client_parse_options(int argc, char **argv, ClientOptions *options)
{
    memset(options, 0, sizeof(*options));
    strcpy(options->host, "127.0.0.1");
    options->port = 9000;
    options->timeout_ms = 130000;
    options->local_policy = true;
    for (int index = 1; index < argc; ++index) {
        const char *argument = argv[index];
        if (strcmp(argument, "--remote-only") == 0) {
            options->local_policy = false;
            continue;
        }
        if (index + 1 >= argc) {
            fprintf(stderr, "参数缺少值: %s\n", argument);
            return -1;
        }
        const char *value = argv[++index];
        unsigned parsed = 0;
        if (strcmp(argument, "--host") == 0) {
            struct sockaddr_in address;
            if (strlen(value) >= sizeof(options->host) ||
                set_ipv4_address(value, 0, &address) != 0) {
                fprintf(stderr, "host必须是IPv4地址\n");
                return -1;
            }
            strcpy(options->host, value);
        } else if (strcmp(argument, "--port") == 0) {
            if (parse_unsigned(value, 1, 65535, &parsed) != 0) {
                goto invalid_number;
            }
            options->port = parsed;
        } else if (strcmp(argument, "--timeout-ms") == 0) {
            if (parse_unsigned(value, 1, 3600000, &parsed) != 0) {
                goto invalid_number;
            }
            options->timeout_ms = parsed;
        } else if (strcmp(argument, "--query") == 0) {
            options->query = value;
        } else {
            fprintf(stderr, "未知参数: %s\n", argument);
            return -1;
        }
        continue;
    invalid_number:
        fprintf(stderr, "数值参数格式错误或超出范围: %s\n", argument);
        return -1;
    }
    options->once = options->query != NULL;
    if (options->once && text_is_blank(options->query, strlen(options->query))) {
        fprintf(stderr, "query不能为空白\n");
        return -1;
    }
    return 0;
}
