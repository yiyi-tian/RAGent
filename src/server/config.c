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

typedef struct {
    const char *key;
    const char *flag;
    unsigned minimum;
    unsigned maximum;
    unsigned *target;
} NumberOption;

static const NumberOption *find_number(const NumberOption *numbers, const char *name, bool cli)
{
    for (; numbers->key != NULL; ++numbers) {
        const char *candidate = cli ? numbers->flag : numbers->key;
        if (candidate != NULL && strcmp(candidate, name) == 0) {
            return numbers;
        }
    }
    return NULL;
}

static int load_config(const char *path, ServerOptions *options, const NumberOption *numbers,
                       char *error, size_t error_size)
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
        } else {
            const NumberOption *number = find_number(numbers, key, false);
            if (number == NULL) {
                snprintf(error, error_size, "未知配置字段: %s", key);
            } else if (!json_object_is_type(value, json_type_int)) {
                snprintf(error, error_size, "%s必须是整数", key);
            } else {
                int64_t integer = json_object_get_int64(value);
                if (integer >= number->minimum && integer <= number->maximum) {
                    *number->target = (unsigned)integer;
                    continue;
                }
                snprintf(error, error_size, "%s超出范围", key);
            }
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
    const NumberOption numbers[] = {
        {"port", "--port", 0, 65535, &options->port},
        {"max_connections", "--max-connections", 1, 4096, &options->max_connections},
        {"max_pending_bytes", "--max-pending-bytes", RAGENT_MAX_HEADER_SIZE + RAGENT_MAX_BODY_SIZE,
         64U * 1024U * 1024U, &options->max_pending_bytes},
        {"queue_timeout_ms", "--queue-timeout-ms", 0, 600000, &options->queue_timeout_ms},
        {"worker_threads", "--worker-threads", 1, MAX_WORKER_THREADS, &options->worker_threads},
        {"task_capacity", "--task-capacity", 1, 4096, &options->task_capacity},
        {"result_capacity", "--result-capacity", 1, 4096, &options->result_capacity},
        {"agent_timeout_ms", NULL, 1, 600000, &options->agent_timeout_ms},
        {0},
    };
    *options = default_options();
    for (int index = 1; index < argc; ++index) {
        if (strcmp(argv[index], "--config") == 0) {
            if (index + 1 >= argc) {
                set_error(error, error_size, "--config缺少路径");
                return -1;
            }
            if (load_config(argv[++index], options, numbers, error, error_size) != 0) {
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
        } else {
            const NumberOption *number = find_number(numbers, argument, true);
            if (number == NULL) {
                snprintf(error, error_size, "未知参数: %s", argument);
                return -1;
            }
            if (parse_unsigned(value, number->minimum, number->maximum, number->target) != 0) {
                snprintf(error, error_size, "数值参数格式错误或超出范围: %s", argument);
                return -1;
            }
        }
    }
    return 0;
}
