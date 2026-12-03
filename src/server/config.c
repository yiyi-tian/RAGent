#define _GNU_SOURCE
#include "server/config.h"
#include "protocol/protocol.h"
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

enum {
    MAX_WORKER_THREADS = 256
};

static void set_error(char *buffer, size_t capacity, const char *message)
{
    if (capacity > 0) {
        snprintf(buffer, capacity, "%s", message);
    }
}

static ServerOptions default_options(void)
{
    ServerOptions options = {
        .host = "127.0.0.1",
        .port = 9000,
        .agent_timeout_ms = 125000,
        .max_connections = 2048,
        .max_pending_bytes = 2U * 1024U * 1024U,
        .worker_threads = 64,
        .task_capacity = 1024,
        .result_capacity = 256,
    };
    return options;
}

static int parse_config_number(json_object *value, const char *key, unsigned minimum,
                               unsigned maximum, unsigned *result, char *error, size_t error_size)
{
    if (!json_object_is_type(value, json_type_int)) {
        snprintf(error, error_size, "%s必须是整数", key);
        return -1;
    }
    const int64_t integer = json_object_get_int64(value);
    if (integer < 0 || (uint64_t)integer > UINT_MAX ||
        parse_unsigned(json_object_to_json_string_ext(value, JSON_C_TO_STRING_PLAIN),
                       minimum,
                       maximum,
                       result) != 0) {
        snprintf(error, error_size, "%s超出范围", key);
        return -1;
    }
    return 0;
}

static int load_config(const char *path, ServerOptions *options, char *error, size_t error_size)
{
    FILE *file = fopen(path, "rb");
    if (file == NULL) {
        snprintf(error, error_size, "无法读取配置文件: %s", path);
        return -1;
    }
    if (fseek(file, 0, SEEK_END) != 0) {
        fclose(file);
        set_error(error, error_size, "无法读取配置文件长度");
        return -1;
    }
    const long file_length = ftell(file);
    if (file_length < 0 || file_length > (long)RAGENT_MAX_BODY_SIZE ||
        fseek(file, 0, SEEK_SET) != 0) {
        fclose(file);
        set_error(error, error_size, "配置文件大小非法");
        return -1;
    }
    unsigned char *text = malloc((size_t)file_length + 1U);
    if (text == NULL) {
        fclose(file);
        set_error(error, error_size, "无法分配配置文件缓冲区");
        return -1;
    }
    const size_t count = fread(text, 1, (size_t)file_length, file);
    const int read_error = ferror(file);
    fclose(file);
    if (read_error || count != (size_t)file_length) {
        free(text);
        set_error(error, error_size, "读取配置文件失败");
        return -1;
    }
    text[count] = '\0';
    json_object *root = json_parse_object(text, count);
    free(text);
    if (root == NULL) {
        set_error(error, error_size, "配置文件必须是合法JSON对象");
        return -1;
    }

    json_object_object_foreach(root, key, value)
    {
        if (strcmp(key, "agent_url") == 0) {
            if (!json_object_is_type(value, json_type_string) ||
                strlen(json_object_get_string(value)) >= sizeof(options->agent_url)) {
                json_object_put(root);
                return -1;
            }
            strcpy(options->agent_url, json_object_get_string(value));
        } else if (strcmp(key, "agent_timeout_ms") == 0) {
            if (parse_config_number(
                    value, key, 1, 600000, &options->agent_timeout_ms, error, error_size) != 0) {
                json_object_put(root);
                return -1;
            }
        } else if (strcmp(key, "host") == 0) {
            if (!json_object_is_type(value, json_type_string)) {
                set_error(error, error_size, "host必须是字符串");
                json_object_put(root);
                return -1;
            }
            const char *host = json_object_get_string(value);
            if (strlen(host) >= sizeof(options->host)) {
                set_error(error, error_size, "host长度超限");
                json_object_put(root);
                return -1;
            }
            strcpy(options->host, host);
        } else if (strcmp(key, "port") == 0) {
            if (parse_config_number(value, key, 0, 65535, &options->port, error, error_size) != 0) {
                json_object_put(root);
                return -1;
            }
        } else if (strcmp(key, "max_connections") == 0) {
            if (parse_config_number(
                    value, key, 1, 4096, &options->max_connections, error, error_size) != 0) {
                json_object_put(root);
                return -1;
            }
        } else if (strcmp(key, "max_pending_bytes") == 0) {
            if (parse_config_number(value,
                                    key,
                                    RAGENT_MAX_HEADER_SIZE + RAGENT_MAX_BODY_SIZE,
                                    64U * 1024U * 1024U,
                                    &options->max_pending_bytes,
                                    error,
                                    error_size) != 0) {
                json_object_put(root);
                return -1;
            }
        } else if (strcmp(key, "queue_timeout_ms") == 0) {
            if (parse_config_number(value, key, 0, 600000, &options->queue_timeout_ms,
                                    error, error_size) != 0) {
                json_object_put(root);
                return -1;
            }
        } else if (strcmp(key, "worker_threads") == 0 || strcmp(key, "task_capacity") == 0 ||
                   strcmp(key, "result_capacity") == 0) {
            unsigned *target;
            unsigned maximum = 4096;
            if (strcmp(key, "worker_threads") == 0) {
                target = &options->worker_threads;
                maximum = MAX_WORKER_THREADS;
            } else if (strcmp(key, "task_capacity") == 0) {
                target = &options->task_capacity;
            } else {
                target = &options->result_capacity;
            }
            if (parse_config_number(value, key, 1, maximum, target, error, error_size) != 0) {
                json_object_put(root);
                return -1;
            }
        } else {
            snprintf(error, error_size, "未知配置字段: %s", key);
            json_object_put(root);
            return -1;
        }
    }
    json_object_put(root);
    return 0;
}

int server_parse_options(int argc, char **argv, ServerOptions *options,
    char *error, size_t error_size)
{
    *options = default_options();
    for (int index = 1; index < argc; ++index) {
        if (strcmp(argv[index], "--config") == 0) {
            if (index + 1 >= argc) {
                set_error(error, error_size, "--config缺少路径");
                return -1;
            }
            if (load_config(argv[++index], options, error, error_size) != 0) {
                return -1;
            }
        }
    }
    for (int index = 1; index < argc; ++index) {
        const char *argument = argv[index];
        if (index + 1 >= argc) {
            snprintf(error, error_size, "参数缺少值: %s", argument);
            return -1;
        }
        const char *value = argv[++index];
        unsigned parsed = 0;
        if (strcmp(argument, "--config") == 0) {
            continue;
        } else if (strcmp(argument, "--host") == 0) {
            struct sockaddr_in address;
            if (strlen(value) >= sizeof(options->host) ||
                set_ipv4_address(value, 0, &address) != 0) {
                set_error(error, error_size, "host必须是IPv4地址");
                return -1;
            }
            strcpy(options->host, value);
        } else if (strcmp(argument, "--port") == 0) {
            if (parse_unsigned(value, 0, 65535, &parsed) != 0) {
                goto invalid_number;
            }
            options->port = parsed;
        } else if (strcmp(argument, "--max-connections") == 0) {
            if (parse_unsigned(value, 1, 4096, &parsed) != 0) {
                goto invalid_number;
            }
            options->max_connections = parsed;
        } else if (strcmp(argument, "--max-pending-bytes") == 0) {
            if (parse_unsigned(value,
                               RAGENT_MAX_HEADER_SIZE + RAGENT_MAX_BODY_SIZE,
                               64U * 1024U * 1024U,
                               &parsed) != 0) {
                goto invalid_number;
            }
            options->max_pending_bytes = parsed;
        } else if (strcmp(argument, "--queue-timeout-ms") == 0) {
            if (parse_unsigned(value, 0, 600000, &parsed) != 0) {
                goto invalid_number;
            }
            options->queue_timeout_ms = parsed;
        } else if (strcmp(argument, "--worker-threads") == 0 ||
                   strcmp(argument, "--task-capacity") == 0 ||
                   strcmp(argument, "--result-capacity") == 0) {
            unsigned maximum =
                strcmp(argument, "--worker-threads") == 0 ? MAX_WORKER_THREADS : 4096;
            if (parse_unsigned(value, 1, maximum, &parsed) != 0) {
                goto invalid_number;
            }
            unsigned *target;
            if (strcmp(argument, "--worker-threads") == 0) {
                target = &options->worker_threads;
            } else if (strcmp(argument, "--task-capacity") == 0) {
                target = &options->task_capacity;
            } else {
                target = &options->result_capacity;
            }
            *target = parsed;
        } else {
            snprintf(error, error_size, "未知参数: %s", argument);
            return -1;
        }
        continue;
    invalid_number:
        snprintf(error, error_size, "数值参数格式错误或超出范围: %s", argument);
        return -1;
    }
    return 0;
}
