#define _GNU_SOURCE
#include "client/ui.h"
#include "client/transport.h"
#include "client/terminal.h"
#include <inttypes.h>
#include <ctype.h>
#include <errno.h>
#include <math.h>
#include <readline/history.h>
#include <readline/readline.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <termios.h>
#include <time.h>
#include <unistd.h>

static ClientUI *editing_ui;

static void display_command_detail(const CommandDetail *detail, size_t number)
{
    printf("命令 %zu（任务 %" PRIu64 "）：\n", number, detail->task_number);
    terminal_write(stdout, (const unsigned char *)detail->query, strlen(detail->query));
    fputc('\n', stdout);
    terminal_command_write(stdout, (const unsigned char *)detail->command, strlen(detail->command));
    fputc('\n', stdout);
    if (detail->result != NULL) {
        printf("状态：%s；实际影响：%s\n",
            json_object_get_string(json_object_object_get(detail->result, "status")),
            json_object_get_string(json_object_object_get(detail->result, "effect")));
    }
    if (detail->capture_failed) {
        puts("本地输出缓存不足，无法展示完整详情。");
    }
    if (detail->length > 0) {
        terminal_write(stdout, detail->output, detail->length);
        if (detail->output[detail->length - 1] != '\n') {
            fputc('\n', stdout);
        }
    } else if (detail->result != NULL) {
        const char *text = json_object_get_string(json_object_object_get(detail->result, "text"));
        terminal_write(stdout, (const unsigned char *)text, strlen(text));
        fputc('\n', stdout);
    }
}

/* 按UTF-8字符边界截取单行摘要，避免半个汉字或换行打乱记录列表。 */
static void display_summary(const char *text, size_t limit)
{
    size_t end = 0;
    size_t characters = 0;
    while (text[end] != '\0') {
        if (((unsigned char)text[end] & 0xc0) != 0x80) {
            if (characters == limit) {
                break;
            }
            ++characters;
        }
        ++end;
    }
    char *summary = strndup(text, end);
    if (summary == NULL) {
        fputs("（摘要不可用）", stdout);
        return;
    }
    for (size_t index = 0; index < end; ++index) {
        if (summary[index] == '\n' || summary[index] == '\r' || summary[index] == '\t') {
            summary[index] = ' ';
        }
    }
    terminal_write(stdout, (const unsigned char *)summary, end);
    free(summary);
    if (text[end] != '\0') {
        fputs("…", stdout);
    }
}

static const char *detail_status(const CommandDetail *detail)
{
    if (detail->result == NULL) {
        return "未完成";
    }
    const char *status = json_object_get_string(json_object_object_get(detail->result, "status"));
    if (strcmp(status, "success") == 0) {
        return "成功";
    }
    if (strcmp(status, "cancelled") == 0) {
        return "已取消";
    }
    return "失败";
}

static void display_details(const Client *client, const char *argument, size_t length)
{
    if (length == 4 && memcmp(argument, "help", 4) == 0) {
        puts("/details              查看最近一页执行摘要，每页 10 条\n"
             "/details 编号         查看指定命令的完整原文与输出\n"
             "/details --last       查看最近一条完整记录\n"
             "/details --page 页码  查看指定页\n"
             "执行记录仅在本次会话中保留。");
        return;
    }
    const size_t count = client_command_count(client);
    if (count == 0) {
        puts("本次会话没有本地执行记录。");
        return;
    }
    char *option = strndup(argument, length);
    if (option == NULL) {
        fputs("无法读取详情参数。\n", stderr);
        return;
    }
    size_t page = (count - 1) / 10 + 1;
    bool listing = length == 0;
    size_t number = count;
    bool valid = true;
    if (length > 0 && strcmp(option, "--last") != 0) {
        char *value = option;
        if (strncmp(value, "--page", 6) == 0 && isspace((unsigned char)value[6])) {
            listing = true;
            value += 6;
            while (isspace((unsigned char)*value)) {
                ++value;
            }
        }
        char *end;
        errno = 0;
        uintmax_t parsed = strtoumax(value, &end, 10);
        valid = isdigit((unsigned char)*value) && *end == '\0' &&
            errno != ERANGE && parsed > 0 && parsed <= SIZE_MAX;
        if (valid) {
            if (listing) {
                page = (size_t)parsed;
            } else {
                number = (size_t)parsed;
            }
        }
    }
    free(option);
    if (!valid) {
        puts("详情参数无效，输入 /details help 查看用法。");
        return;
    }
    if (!listing) {
        if (number > count) {
            printf("记录不存在；当前编号范围为1至%zu。\n", count);
            return;
        }
        display_command_detail(client_command_detail(client, number - 1), number);
        return;
    }
    size_t pages = (count - 1) / 10 + 1;
    if (page > pages) {
        printf("页码不存在；共%zu页。\n", pages);
        return;
    }
    printf("本次会话的本地执行记录（第%zu/%zu页，共%zu条）：\n", page, pages, count);
    puts("编号  任务 / 问题 | 命令摘要 | 结果");
    size_t start = (page - 1) * 10;
    size_t end = count - start > 10 ? start + 10 : count;
    for (size_t index = start; index < end; ++index) {
        const CommandDetail *detail = client_command_detail(client, index);
        printf("%zu  [任务%" PRIu64 "] ", index + 1, detail->task_number);
        display_summary(detail->query, 20);
        fputs(" | ", stdout);
        display_summary(detail->command, 32);
        printf(" | %s\n", detail_status(detail));
    }
    puts("输入 /details help 查看详情用法。");
}

static int input_event(void)
{
    if (*editing_ui->interrupted) {
        rl_replace_line("", 0);
        /* 让Readline正常处理换行退出，避免在半个UTF-8字符处强行结束编辑。 */
        rl_stuff_char('\n');
    }
    return 0;
}

/* 排空Readline预读缓冲时以EOF代替实际终端读取，避免等待新的键盘输入。 */
static int input_end(FILE *stream)
{
    (void)stream;
    return EOF;
}

static int discard_input(void)
{
    int status;
    do {
        status = tcflush(STDIN_FILENO, TCIFLUSH);
    } while (status != 0 && errno == EINTR);
    if (status != 0) {
        return -1;
    }

    /* clear_pending_input仅清单个待处理键，内部预读队列须通过公共读取接口排空。 */
    rl_free_line_state();
    rl_clear_pending_input();
    rl_getc_func_t *reader = rl_getc_function;
    rl_hook_func_t *event = rl_event_hook;
    rl_getc_function = input_end;
    rl_event_hook = NULL;
    while (rl_read_key() != EOF) {
    }
    rl_getc_function = reader;
    rl_event_hook = event;
    return 0;
}

static bool terminal_style(void)
{
    const char *term = getenv("TERM");
    return isatty(STDIN_FILENO) && isatty(STDOUT_FILENO) && term != NULL &&
           strcmp(term, "dumb") != 0 && getenv("NO_COLOR") == NULL;
}

static int insert_input_newline(int count, int key)
{
    (void)count;
    (void)key;
    return rl_insert_text("\n");
}

static int configure_input(void)
{
    /* Readline准备TTY时会按终端配置重新绑定Ctrl+U，须在准备完成后设置。 */
    rl_bind_key(21, rl_kill_full_line);
    rl_bind_key('\t', rl_insert);
    /* 兼容终端快捷键映射、CSI-u及xterm扩展键编码；普通Enter仍提交。 */
    rl_bind_keyseq("\033\r", insert_input_newline);
    rl_bind_keyseq("\033\n", insert_input_newline);
    rl_bind_keyseq("\033[13;2u", insert_input_newline);
    rl_bind_keyseq("\033[27;2;13~", insert_input_newline);
    return 0;
}

void client_ui_clear_wait(ClientUI *ui)
{
    if (ui->wait_visible) {
        fputs("\r\033[2K", stderr);
        fflush(stderr);
        ui->wait_visible = false;
    }
}

static void update_wait(ClientUI *ui, const char *phase)
{
    if (ui->request_start_ms < 0 || ui->input_waiting) {
        return;
    }
    int64_t now = client_monotonic_ms();
    if (now < 0 || (ui->wait_visible && now - ui->last_wait_update_ms < 200)) {
        return;
    }
    const char symbols[] = "|/-\\";
    int64_t elapsed = now - ui->request_start_ms - ui->input_wait_ms;
    unsigned step = (unsigned)(elapsed / 200) % 4;
    char duration[32];
    terminal_format_duration(elapsed, duration);
    fprintf(stderr, "\r\033[2K%c %s %s（Ctrl+C 取消当前任务）",
        symbols[step], phase, duration);
    fflush(stderr);
    ui->wait_visible = true;
    ui->last_wait_update_ms = now;
}

static const char citation_color[] = "\033[38;2;198;160;246m";

static size_t write_answer_batch(const char *text, size_t start, size_t end, size_t source_count)
{
    size_t plain_start = start;
    for (size_t index = start; source_count > 0 && index < end; ++index) {
        if (text[index] != '[' || text[index + 1] < '1' || text[index + 1] > '9') {
            continue;
        }
        char *closing = NULL;
        unsigned long long number = strtoull(text + index + 1, &closing, 10);
        if (*closing != ']' || number > source_count) {
            continue;
        }
        /* 一次写完整个引用，避免动画刷新从编号中间断开。 */
        size_t citation_end = (size_t)(closing - text) + 1;
        fwrite(text + plain_start, 1, index - plain_start, stdout);
        fputs(citation_color, stdout);
        fwrite(text + index, 1, citation_end - index, stdout);
        fputs("\033[0m", stdout);
        if (end < citation_end) {
            end = citation_end;
        }
        plain_start = citation_end;
        index = citation_end - 1;
    }
    fwrite(text + plain_start, 1, end - plain_start, stdout);
    return end;
}

static void display_answer_text(
    ClientUI *ui, const unsigned char *data, size_t length, size_t source_count)
{
    const char *term = getenv("TERM");
    bool animate = ui->interactive && ui->finished_ms >= 0 && !*ui->interrupted &&
        isatty(STDIN_FILENO) && isatty(STDOUT_FILENO) &&
        term != NULL && strcmp(term, "dumb") != 0;
    size_t colored_sources = terminal_style() ? source_count : 0;
    if (!animate && colored_sources == 0) {
        terminal_write(stdout, data, length);
        return;
    }

    /* 先按常规终端规则净化，再沿 UTF-8 字符边界输出。 */
    char *text = terminal_text(data, length);
    if (text == NULL) {
        return;
    }
    size_t bytes = strlen(text);
    if (!animate) {
        write_answer_batch(text, 0, bytes, colored_sources);
        free(text);
        return;
    }
    size_t batch_size = (bytes + 63) / 64;
    if (batch_size < 12) {
        batch_size = 12;
    }
    const struct timespec interval = {.tv_nsec = 15000000};
    int64_t started = client_monotonic_ms();
    size_t offset = 0;
    while (offset < bytes && !*ui->interrupted) {
        size_t end = offset + batch_size;
        if (end > bytes) {
            end = bytes;
        }
        while (end < bytes && ((unsigned char)text[end] & 0xc0) == 0x80) {
            ++end;
        }
        offset = write_answer_batch(text, offset, end, colored_sources);
        fflush(stdout);
        int64_t now = client_monotonic_ms();
        if (offset == bytes || started < 0 || now < 0 || now - started >= 985 ||
            *ui->interrupted) {
            break;
        }
        if (nanosleep(&interval, NULL) != 0) {
            break;
        }
    }
    if (offset < bytes) {
        write_answer_batch(text, offset, bytes, colored_sources);
    }
    /* 最终响应已到达，此时 Ctrl+C 只跳过正文动画。 */
    *ui->interrupted = 0;
    free(text);
}

int client_ui_display_response(ClientUI *ui, const Frame *frame, MessageType request_type)
{
    client_ui_clear_wait(ui);
    json_object *body = json_parse_object(frame->body, frame->body_length);
    if (body == NULL) {
        fprintf(stderr, "服务端返回非法JSON响应\n");
        return -1;
    }
    if (frame->type == MESSAGE_ERROR) {
        json_object *code = NULL;
        json_object *message = NULL;
        if (!json_object_object_get_ex(body, "code", &code) ||
            !json_object_is_type(code, json_type_string) ||
            !json_object_object_get_ex(body, "message", &message) ||
            !json_object_is_type(message, json_type_string)) {
            json_object_put(body);
            fprintf(stderr, "非法错误响应\n");
            return -1;
        }
        terminal_write(stderr, (const unsigned char *)json_object_get_string(code),
                       (size_t)json_object_get_string_len(code));
        fputs(": ", stderr);
        terminal_write(stderr, (const unsigned char *)json_object_get_string(message),
                       (size_t)json_object_get_string_len(message));
        fputc('\n', stderr);
        json_object_put(body);
        return 1;
    }
    if (request_type == MESSAGE_PING && frame->type == MESSAGE_PONG) {
        json_object_put(body);
        return 0;
    }
    if (request_type == MESSAGE_PING || frame->type != MESSAGE_RESPONSE) {
        json_object_put(body);
        fprintf(stderr, "非法响应类型\n");
        return -1;
    }
    json_object *text = NULL;
    json_object *sources = NULL;
    if (!json_object_object_get_ex(body, "text", &text) ||
        !json_object_is_type(text, json_type_string) ||
        !json_object_object_get_ex(body, "sources", &sources) ||
        !json_object_is_type(sources, json_type_array)) {
        json_object_put(body);
        fprintf(stderr, "非法成功响应\n");
        return -1;
    }
    for (size_t index = 0; index < json_object_array_length(sources); ++index) {
        json_object *source = json_object_array_get_idx(sources, index);
        json_object *name = NULL;
        json_object *chunk_id = NULL;
        json_object *excerpt = NULL;
        json_object *score = NULL;
        if (!json_object_is_type(source, json_type_object) ||
            !json_object_object_get_ex(source, "source", &name) ||
            !json_object_is_type(name, json_type_string) ||
            !json_object_object_get_ex(source, "chunk_id", &chunk_id) ||
            !json_object_is_type(chunk_id, json_type_string) ||
            !json_object_object_get_ex(source, "text", &excerpt) ||
            !json_object_is_type(excerpt, json_type_string) ||
            !json_object_object_get_ex(source, "score", &score) ||
            !(json_object_is_type(score, json_type_double) ||
              json_object_is_type(score, json_type_int)) ||
            !isfinite(json_object_get_double(score))) {
            json_object_put(body);
            fprintf(stderr, "非法检索来源\n");
            return -1;
        }
    }
    size_t source_count = json_object_array_length(sources);
    if (!frame->stream) {
        display_answer_text(ui, (const unsigned char *)json_object_get_string(text),
                            (size_t)json_object_get_string_len(text), source_count);
    }
    putchar('\n');
    if (source_count > 0) {
        puts("来源：");
    }
    bool color = terminal_style();
    for (size_t index = 0; index < source_count; ++index) {
        json_object *source = json_object_array_get_idx(sources, index);
        json_object *name = json_object_object_get(source, "source");
        if (color) {
            fputs(citation_color, stdout);
        }
        printf("[%zu]", index + 1);
        if (color) {
            fputs("\033[0m", stdout);
        }
        putchar(' ');
        terminal_write(stdout, (const unsigned char *)json_object_get_string(name),
                       (size_t)json_object_get_string_len(name));
        putchar('\n');
    }
    json_object_put(body);
    return 0;
}

static void manage_documents(const ClientOptions *options, const char *argument, size_t length)
{
    if (length == 0 || (length == 4 && memcmp(argument, "help", 4) == 0)) {
        puts("/docs list                    列出文档编号、路径和片段数\n"
             "/docs import <文件或目录>      导入 PDF 或 Markdown\n"
             "/docs update <编号> <文件>     显式替换已有文档\n"
             "/docs remove <编号>           从文档库移除整份文档\n"
             "路径可含空格，直接输入即可。仅支持同机部署的非默认文档库。");
        return;
    }
    if (!options->local_policy) {
        fputs("当前客户端未启用本地文档管理。\n", stderr);
        return;
    }
    const char *helper = getenv("RAGENT_DOCS_HELPER");
    if (helper == NULL || helper[0] != '/') {
        fputs("文档管理入口未配置，请使用项目安装的 ragent。\n", stderr);
        return;
    }
    char *command = strndup(argument, length);
    if (command == NULL) {
        fputs("无法读取文档指令。\n", stderr);
        return;
    }
    char port[16];
    snprintf(port, sizeof(port), "%u", options->port);
    char *args[] = {"/bin/bash", (char *)helper, (char *)options->host, port, command, NULL};
    pid_t child;
    fflush(stdout);
    int result = posix_spawn(&child, args[0], NULL, NULL, args, environ);
    free(command);
    if (result != 0) {
        fprintf(stderr, "无法启动文档管理入口：%s\n", strerror(result));
        return;
    }
    while (waitpid(child, NULL, 0) < 0) {
        if (errno != EINTR) {
            perror("等待文档管理进程");
            return;
        }
    }
}

static void print_help(void)
{
    puts("指令          说明\n"
         "/agent        Agent 自动选择可用工具\n"
         "/chat         模型对话，可自主联网，不操作工作区\n"
         "/rag          检索用户文档后回答，并显示来源\n"
         "/cmd          调用操作工具并解释结果\n"
         "/details      查看本次会话的本地执行记录\n"
         "/permissions  切换执行权限：逐项确认 / 自动执行\n"
         "/rules        管理命令规则，可接自然语言\n"
         "/docs         管理导入的 PDF 和 Markdown\n"
         "/status       查看会话、模型用量和执行权限\n"
         "/clear        清屏\n"
         "/help         显示帮助\n"
         "/exit         退出\n"
         "\n"
         "按键        操作\n"
         "Ctrl+U      清空整行输入\n"
         "Ctrl+C      取消当前输入或任务，返回提示符\n"
         "Ctrl+D      输入为空时退出\n"
         "\n"
         "输入 /rules help、/docs help、/details help 或 /permissions help 查看用法。");
}

int client_ui_repl(Client *client, const ClientOptions *options, ClientUI *ui,
    const char *workspace)
{
    puts("\n"
         "  ____      _    ____            _   \n"
         " |  _ \\    / \\  / ___| ___ _ __ | |_ \n"
         " | |_) |  / _ \\| |  _ / _ \\ '_ \\| __|\n"
         " |  _ <  / ___ \\ |_| |  __/ | | | |_ \n"
         " |_| \\_\\/_/   \\_\\____|\\___|_| |_|\\__|\n");
    printf("连接地址 %s:%u，默认使用 agent 模式；输入 /help 查看帮助。\n",
           options->host,
           options->port);
    if (options->local_policy) {
        fputs("工作目录：", stdout);
        terminal_write(stdout, (const unsigned char *)workspace, strlen(workspace));
        fputc('\n', stdout);
    }
    editing_ui = ui;
    ClientMode mode = CLIENT_MODE_AGENT;
    const bool interactive = isatty(STDIN_FILENO) && isatty(STDOUT_FILENO);
    if (interactive) {
        rl_catch_signals = 0;
        rl_event_hook = input_event;
        rl_pre_input_hook = configure_input;
        rl_initialize();
        using_history();
        stifle_history(100);
    }
    char *line = NULL;
    size_t capacity = 0;
    int input_status = 0;
    while (true) {
        ssize_t length;
        if (interactive) {
            char prompt[96];
            snprintf(prompt, sizeof(prompt), terminal_style() ?
                "\n\001\033[1;38;2;102;204;255m\002%s> \001\033[0m\002" :
                "\n%s> ", client_mode_name(mode));
            free(line);
            line = readline(prompt);
            if (*editing_ui->interrupted) {
                *ui->interrupted = 0;
                free(line);
                line = NULL;
                clearerr(stdin);
                if (discard_input() != 0) {
                    fprintf(stderr, "清除终端输入失败：%s\n", strerror(errno));
                    input_status = -1;
                    break;
                }
                continue;
            }
            if (line == NULL) {
                break;
            }
            length = (ssize_t)strlen(line);
            if (length > 0) {
                add_history(line);
            }
        } else {
            printf("%s> ", client_mode_name(mode));
            fflush(stdout);
            length = getline(&line, &capacity, stdin);
            if (length < 0) {
                break;
            }
        }
        size_t input_start = 0;
        size_t input_end = (size_t)length;
        while (input_start < input_end && strchr(" \t\r\n", line[input_start]) != NULL) {
            ++input_start;
        }
        while (input_end > input_start && strchr(" \t\r\n", line[input_end - 1]) != NULL) {
            --input_end;
        }
        if (input_start == input_end) {
            continue;
        }
        if (line[input_start] != '/') {
            size_t query_length = (size_t)length;
            if (!interactive && line[query_length - 1] == '\n') {
                --query_length;
            }
            char *query = strndup(line, query_length);
            if (query == NULL) {
                break;
            }
            const int result = client_interactive_request(
                client, options, client_mode_message_type(mode), query);
            free(query);
            if (result < 0) {
                free(line);
                return -1;
            }
            continue;
        }

        const size_t command_start = input_start;
        size_t command_end = command_start;
        while (command_end < input_end && line[command_end] != ' ' && line[command_end] != '\t') {
            ++command_end;
        }
        size_t argument_start = command_end;
        while (argument_start < input_end &&
               (line[argument_start] == ' ' || line[argument_start] == '\t')) {
            ++argument_start;
        }
        const char *argument = line + argument_start;
        const size_t argument_length = input_end - argument_start;
        const size_t command_length = command_end - command_start;
        struct {
            const char *name;
            ClientMode mode;
        } commands[] = {
            {"/agent", CLIENT_MODE_AGENT},
            {"/chat", CLIENT_MODE_CHAT},
            {"/rag", CLIENT_MODE_RAG},
            {"/cmd", CLIENT_MODE_CMD},
        };
        bool mode_command = false;
        for (size_t index = 0; index < sizeof(commands) / sizeof(commands[0]); ++index) {
            if (strlen(commands[index].name) != command_length ||
                memcmp(line + command_start, commands[index].name, command_length) != 0) {
                continue;
            }
            mode_command = true;
            if (argument_length == 0) {
                mode = commands[index].mode;
            } else {
                char *query = strndup(argument, argument_length);
                if (query == NULL) {
                    free(line);
                    return -1;
                }
                const int result =
                    client_interactive_request(client, options,
                        client_mode_message_type(commands[index].mode), query);
                free(query);
                if (result < 0) {
                    free(line);
                    return -1;
                }
            }
            break;
        }
        if (mode_command) {
            continue;
        }
        if (command_length == strlen("/docs") &&
            memcmp(line + command_start, "/docs", command_length) == 0) {
            manage_documents(options, argument, argument_length);
            *ui->interrupted = 0;
            continue;
        }
        if (command_length == strlen("/details") &&
            memcmp(line + command_start, "/details", command_length) == 0) {
            display_details(client, argument, argument_length);
            continue;
        }
        if (command_length == strlen("/rules") &&
            memcmp(line + command_start, "/rules", command_length) == 0) {
            if (client_whitelist_command(client, options, argument, argument_length) < 0) {
                free(line);
                return -1;
            }
            continue;
        }
        if (command_length == strlen("/permissions") &&
            memcmp(line + command_start, "/permissions", command_length) == 0) {
            if (argument_length == 4 && memcmp(argument, "help", 4) == 0) {
                puts("/permissions 切换普通容器命令的逐项确认 / 自动执行，仅在本次会话生效。\n"
                     "启动时默认逐项确认。只读观察和精确匹配的放行规则直接执行，"
                     "危险规则和配置变更始终确认，禁止规则直接拦截。\n"
                     "确认时输入 y/yes/是执行，输入 n/no/否或空行取消。"
                     "支持追问时可输入 ?。");
            } else if (argument_length == 0) {
                bool required = client_toggle_permissions(client);
                puts(required ? "当前执行权限：逐项确认（本次会话有效）" :
                    "当前执行权限：自动执行（本次会话有效）");
            } else {
                puts("权限参数无效，输入 /permissions help 查看用法。");
            }
            continue;
        }
        if (argument_length > 0) {
            puts("此命令不接受参数。");
            continue;
        }
        const size_t command_length_exit = strlen("/exit");
        if (command_length == command_length_exit &&
            memcmp(line + command_start, "/exit", command_length) == 0) {
            break;
        }
        if ((command_length == strlen("/help") &&
             memcmp(line + command_start, "/help", command_length) == 0) ||
            (command_length == 1 && line[command_start] == '/')) {
            print_help();
        } else if (command_length == strlen("/clear") &&
                   memcmp(line + command_start, "/clear", command_length) == 0) {
            fputs("\033[2J\033[H", stdout);
        } else if (command_length == strlen("/status") &&
                   memcmp(line + command_start, "/status", command_length) == 0) {
            if (client_interactive_request(client, options, MESSAGE_PING, "") < 0) {
                free(line);
                return -1;
            }
        } else {
            puts("未知命令，输入 /help 查看帮助。");
        }
    }
    free(line);
    if (interactive) {
        clear_history();
        rl_event_hook = NULL;
        rl_pre_input_hook = NULL;
        editing_ui = NULL;
    }
    return input_status;
}

char *client_ui_question(ClientUI *ui)
{
    ClientUI *previous = editing_ui;
    rl_hook_func_t *event = rl_event_hook;
    rl_hook_func_t *input = rl_pre_input_hook;
    int signals = rl_catch_signals;
    editing_ui = ui;
    rl_catch_signals = 0;
    rl_event_hook = input_event;
    rl_pre_input_hook = configure_input;
    rl_initialize();
    client_ui_input_wait(ui, true);
    char *question = readline("\n追问> ");
    client_ui_input_wait(ui, false);
    rl_event_hook = event;
    rl_pre_input_hook = input;
    rl_catch_signals = signals;
    editing_ui = previous;
    return question;
}

bool client_ui_animation_enabled(void)
{
    const char *term = getenv("TERM");
    return isatty(STDERR_FILENO) && isatty(STDOUT_FILENO) && term != NULL &&
        strcmp(term, "dumb") != 0;
}

void client_ui_progress(void *context, const char *phase)
{
    ClientUI *ui = context;
    if (phase == NULL) {
        client_ui_clear_wait(ui);
    } else {
        update_wait(ui, phase);
    }
}

void client_ui_input_wait(ClientUI *ui, bool waiting)
{
    if (ui->input_waiting == waiting) {
        return;
    }
    int64_t now = client_monotonic_ms();
    if (waiting) {
        client_ui_clear_wait(ui);
        ui->input_started_ms = now;
    } else if (now >= ui->input_started_ms && ui->input_started_ms >= 0) {
        ui->input_wait_ms += now - ui->input_started_ms;
    }
    ui->input_waiting = waiting;
}

void client_ui_request_begin(ClientUI *ui, MessageType type)
{
    ui->input_wait_ms = 0;
    ui->input_waiting = false;
    ui->started_ms = client_monotonic_ms();
    ui->finished_ms = -1;
    ui->timed = type != MESSAGE_PING && isatty(STDOUT_FILENO);
    const char *term = getenv("TERM");
    ui->request_start_ms = ui->timed && isatty(STDERR_FILENO) && term != NULL &&
        strcmp(term, "dumb") != 0 ? ui->started_ms : -1;
    ui->last_wait_update_ms = -1;
    update_wait(ui, "等待服务响应");
}

void client_ui_request_finish(ClientUI *ui)
{
    ui->finished_ms = client_monotonic_ms();
    client_ui_clear_wait(ui);
    ui->request_start_ms = -1;
}

void client_ui_request_end(ClientUI *ui)
{
    if (ui->finished_ms < 0) {
        client_ui_request_finish(ui);
    }
    int64_t finished = ui->finished_ms;
    if (ui->timed && ui->started_ms >= 0 && finished >= ui->started_ms) {
        char duration[32];
        terminal_format_duration(finished - ui->started_ms - ui->input_wait_ms, duration);
        printf("\n总耗时：%s\n", duration);
        fflush(stdout);
    }
}

void client_ui_answer_header(MessageType type)
{
    if (isatty(STDIN_FILENO) && isatty(STDOUT_FILENO) && type != MESSAGE_PING) {
        fputs(terminal_style() ? "\n\033[1;38;2;57;197;187mRAGent\033[0m\n" :
            "\nRAGent\n", stdout);
        fflush(stdout);
    }
}
