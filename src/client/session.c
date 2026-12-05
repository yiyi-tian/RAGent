#define _GNU_SOURCE
#include "client/session.h"
#include "client/transport.h"
#include "client/ui.h"
#include "client/status.h"
#include "client/whitelist.h"
#include "executor/local.h"
#include "executor/policy.h"
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

struct Client {
    ClientTransport transport;
    ClientUI *ui;
    ClientStatus status;
    bool local_policy;
    bool require_confirmation;
    bool cleanup_failed;
    bool approval_required;
    bool questions_supported;
    bool whitelist_supported;
    CommandDetail *question_parents[4];
    unsigned question_depth;
    char consumed[16][33];
    unsigned consumed_count;
    int workspace;
    char workspace_name[4096];
    char observer[4096];
    char sandbox_socket[512];
    CommandDetail **details;
    size_t detail_count;
    size_t detail_capacity;
    unsigned task_detail_count;
    uint64_t task_number;
    const char *current_query;
    json_object *history;
    json_object *task_updates;
    Frame replacement;
    bool replacing;
    bool task_remembered;
};

static void clear_details(Client *client)
{
    for (size_t index = 0; index < client->detail_count; ++index) {
        CommandDetail *detail = client->details[index];
        free(detail->query);
        free(detail->command);
        free(detail->cwd);
        if (detail->output != NULL) {
            explicit_bzero(detail->output, detail->length);
            free(detail->output);
        }
        if (detail->result != NULL) {
            json_object_put(detail->result);
        }
        free(detail);
    }
    free(client->details);
    client->details = NULL;
    client->detail_count = 0;
    client->detail_capacity = 0;
}

/* 各记录独立分配，列表扩容不移动追问栈中借用的父命令。 */
static CommandDetail *append_detail(Client *client, const char *command, const char *cwd)
{
    if (client->detail_count == client->detail_capacity) {
        if (client->detail_capacity > SIZE_MAX / sizeof(*client->details) / 2) {
            return NULL;
        }
        size_t capacity = client->detail_capacity == 0 ? 16 : client->detail_capacity * 2;
        CommandDetail **details = realloc(client->details, capacity * sizeof(*details));
        if (details == NULL) {
            return NULL;
        }
        client->details = details;
        client->detail_capacity = capacity;
    }
    CommandDetail *detail = calloc(1, sizeof(*detail));
    if (detail == NULL) {
        return NULL;
    }
    detail->command = strdup(command);
    detail->cwd = strdup(cwd);
    detail->query = strdup(client->current_query);
    if (detail->command == NULL || detail->cwd == NULL || detail->query == NULL) {
        free(detail->command);
        free(detail->cwd);
        free(detail->query);
        free(detail);
        return NULL;
    }
    detail->task_number = client->task_number;
    client->details[client->detail_count++] = detail;
    ++client->task_detail_count;
    return detail;
}

static int client_init(Client *client, const ClientOptions *options, ClientUI *ui)
{
    memset(client, 0, sizeof(*client));
    client->transport.socket_fd = -1;
    client->ui = ui;
    client->workspace = -1;
    client->local_policy = options->local_policy;
    client->require_confirmation = true;
    if (client_status_init(&client->status) != 0) {
        return -1;
    }
    if (getcwd(client->workspace_name, sizeof(client->workspace_name)) == NULL) {
        return -1;
    }
    if (client->local_policy) {
        client->workspace = open(".", O_PATH | O_DIRECTORY | O_CLOEXEC);
        ssize_t length = readlink("/proc/self/exe", client->observer, sizeof(client->observer) - 1);
        if (client->workspace < 0 || length < 0 ||
            (size_t)length >= sizeof(client->observer) - 1) {
            return -1;
        }
        if (policy_protected_path(client->workspace_name)) {
            fputs("不能将凭证或执行器配置目录作为命令工作区。\n", stderr);
            errno = EPERM;
            return -1;
        }
        const char *forbidden[] = {
            "/",
            "/home",
            "/tmp",
            "/var",
            "/proc",
            "/sys",
            "/dev",
            "/run",
            "/etc",
            "/usr",
            "/bin",
            "/sbin",
            "/lib",
            "/lib64",
            "/boot",
            NULL,
        };
        for (size_t index = 0; forbidden[index] != NULL; ++index) {
            size_t prefix = strlen(forbidden[index]);
            bool subtree = index >= 4;
            if (strcmp(client->workspace_name, forbidden[index]) == 0 ||
                (subtree && strncmp(client->workspace_name, forbidden[index], prefix) == 0 &&
                 client->workspace_name[prefix] == '/')) {
                fputs("不能将系统控制目录作为命令工作区，请进入项目目录后启动。\n", stderr);
                errno = EPERM;
                return -1;
            }
        }
        client->observer[length] = '\0';
        char *slash = strrchr(client->observer, '/');
        if (slash == NULL || (size_t)(slash - client->observer) + 16 >= sizeof(client->observer)) {
            return -1;
        }
        strcpy(slash + 1, "ragent-observe");
        snprintf(client->sandbox_socket, sizeof(client->sandbox_socket),
                 "/run/user/%lu/ragent-sandbox-docker.sock", (unsigned long)getuid());
    }
    return client_transport_open(&client->transport, options, ui->interrupted,
        client_ui_progress, ui);
}

static void client_destroy(Client *client)
{
    clear_details(client);
    if (client->history != NULL) {
        json_object_put(client->history);
        client->history = NULL;
    }
    if (client->task_updates != NULL) {
        json_object_put(client->task_updates);
        client->task_updates = NULL;
    }
    frame_destroy(&client->replacement);
    if (client->workspace >= 0) {
        close(client->workspace);
        client->workspace = -1;
    }
    client_transport_close(&client->transport);
}

typedef struct {
    Client *client;
    uint64_t id;
    const char *token;
    bool live;
    CommandDetail *detail;
    const char *command_id;
    json_object *completed;
} LocalTask;

static bool task_alive(void *context)
{
    LocalTask *task = context;
    json_object *body = json_object_new_object();
    json_object_object_add(body, "continuation", json_object_new_string(task->token));
    int sent = client_transport_send_json(&task->client->transport,
        MESSAGE_TASK_HEARTBEAT, task->id, body);
    json_object_put(body);
    Frame response = {0};
    int received = sent == 0 ? client_transport_receive(&task->client->transport, &response,
        client_ui_animation_enabled()) : -1;
    client_ui_clear_wait(task->client->ui);
    if (received != 0) {
        task->live = false;
        return false;
    }
    bool valid = response.request_id == task->id && response.type == MESSAGE_TASK_STATUS;
    json_object *value = valid ? json_parse_object(response.body, response.body_length) : NULL;
    valid = value != NULL && frame_decoder_empty(&task->client->transport.decoder) &&
        json_object_get_boolean(json_object_object_get(value, "active"));
    if (value != NULL) {
        json_object_put(value);
    }
    if (!valid && response.type == MESSAGE_ERROR) {
        client_ui_display_response(task->client->ui, &response, MESSAGE_CMD_REQUEST);
    }
    frame_destroy(&response);
    task->live = valid;
    return valid;
}

static bool task_connected(void *context)
{
    LocalTask *task = context;
    client_ui_progress(task->client->ui, "执行本地命令");
    if (!task->live || !frame_decoder_empty(&task->client->transport.decoder)) {
        return false;
    }
    if (client_transport_connected(&task->client->transport)) {
        return true;
    }
    task->live = false;
    return false;
}

static void input_wait(void *context, bool waiting)
{
    LocalTask *task = context;
    client_ui_input_wait(task->client->ui, waiting);
}

static void capture_output(void *context, const CommandResult *captured)
{
    LocalTask *task = context;
    CommandDetail *detail = task->detail;
    if (captured->output_length == 0) {
        return;
    }
    detail->output = malloc(captured->output_length);
    if (detail->output == NULL) {
        detail->capture_failed = true;
        return;
    }
    memcpy(detail->output, captured->output, captured->output_length);
    detail->length = captured->output_length;
}

static int execute_proposals(void *context, const Frame *response);

static bool ask_question(void *context, json_object *policy)
{
    LocalTask *task = context;
    Client *client = task->client;
    if (client->question_depth >= 4) {
        puts("追问嵌套已达上限，请先完成当前查证的确认。");
        return true;
    }
    char *question = client_ui_question(client->ui);
    if (question == NULL) {
        return false;
    }
    size_t length = strlen(question);
    if (text_is_blank(question, length) || length > 8192) {
        if (length > 8192) {
            puts("追问过长，请缩短至8192字节以内。");
        }
        free(question);
        return !*client->ui->interrupted;
    }
    if (*client->ui->interrupted || !task_alive(task)) {
        free(question);
        return false;
    }
    json_object *body = json_object_new_object();
    json_object_object_add(body, "continuation", json_object_new_string(task->token));
    json_object_object_add(body, "command_id", json_object_new_string(task->command_id));
    json_object_object_add(body, "completed", json_object_get(task->completed));
    json_object *risk = json_object_new_object();
    json_object_object_add(risk, "level", json_object_get(json_object_object_get(policy, "level")));
    json_object_object_add(risk, "risks", json_object_get(json_object_object_get(policy, "risks")));
    json_object_object_add(body, "policy", risk);
    json_object_object_add(body, "question", json_object_new_string(question));
    json_object_array_add(client->task_updates, json_object_new_string(question));
    free(question);
    int sent = client_transport_send_json(&client->transport,
        MESSAGE_COMMAND_QUESTION, task->id, body);
    json_object_put(body);
    if (sent != 0) {
        task->live = false;
        return false;
    }
    client->question_parents[client->question_depth++] = task->detail;
    bool resume = false;
    client_ui_progress(client->ui, "回答追问");
    while (!*client->ui->interrupted) {
        Frame response = {0};
        if (client_transport_receive(&client->transport, &response,
                client_ui_animation_enabled()) != 0) {
            task->live = false;
            break;
        }
        if (response.request_id != task->id || !frame_decoder_empty(&client->transport.decoder)) {
            frame_destroy(&response);
            task->live = false;
            break;
        }
        client_ui_clear_wait(client->ui);
        json_object *replacement = json_parse_object(response.body, response.body_length);
        bool replacing = replacement != NULL && json_object_get_boolean(
            json_object_object_get(replacement, "replaces_pending"));
        if (replacement != NULL) {
            json_object_put(replacement);
        }
        if (replacing && (response.type == MESSAGE_COMMAND_PROPOSAL
                || response.type == MESSAGE_WHITELIST_PROPOSAL
                || response.type == MESSAGE_RESPONSE)) {
            client->replacement = response;
            memset(&response, 0, sizeof(response));
            client->replacing = true;
            task->live = false;
            puts("已撤销原提案，按新要求重新规划；已完成的修改保留。");
            break;
        }
        if (response.type == MESSAGE_COMMAND_PROPOSAL) {
            int result = execute_proposals(client, &response);
            frame_destroy(&response);
            if (result != 0 || client->replacing) {
                task->live = false;
                break;
            }
            client_ui_progress(client->ui, "回答追问");
            continue;
        }
        if (response.type == MESSAGE_QUESTION_RESPONSE) {
            client_status_record(&client->status, &response);
            json_object *answer = json_parse_object(response.body, response.body_length);
            json_object *token = answer == NULL ? NULL :
                json_object_object_get(answer, "continuation");
            json_object *status = answer == NULL ? NULL : json_object_object_get(answer, "status");
            bool valid = json_object_is_type(token, json_type_string) &&
                strcmp(json_object_get_string(token), task->token) == 0 &&
                json_object_is_type(status, json_type_string);
            const char *value = valid ? json_object_get_string(status) : "invalid";
            resume = valid && (strcmp(value, "completed") == 0 || strcmp(value, "failed") == 0);
            response.type = MESSAGE_RESPONSE;
            if (!valid) {
                fputs("追问响应非法，原命令未执行。\n", stderr);
                task->live = false;
                resume = false;
            } else if (strcmp(value, "cancelled") != 0) {
                client_ui_answer_header(MESSAGE_AGENT_REQUEST);
                if (client_ui_display_response(client->ui, &response,
                        MESSAGE_AGENT_REQUEST) < 0) {
                    task->live = false;
                    resume = false;
                }
            }
            if (answer != NULL) {
                json_object_put(answer);
            }
        } else if (response.type == MESSAGE_ERROR) {
            client_status_record(&client->status, &response);
            client_ui_display_response(client->ui, &response, MESSAGE_AGENT_REQUEST);
            resume = task_alive(task);
        } else {
            task->live = false;
        }
        frame_destroy(&response);
        break;
    }
    client_ui_clear_wait(client->ui);
    client->question_parents[--client->question_depth] = NULL;
    return resume && !*client->ui->interrupted && !client->cleanup_failed;
}

static bool original_command_pending(const Client *client, const char *command, const char *cwd)
{
    for (unsigned index = 0; index < client->question_depth; ++index) {
        const CommandDetail *parent = client->question_parents[index];
        if (strcmp(parent->command, command) == 0 && strcmp(parent->cwd, cwd) == 0) {
            return true;
        }
    }
    return false;
}

static int execute_whitelist_proposal(Client *client, const Frame *response)
{
    client_status_record(&client->status, response);
    json_object *body = json_parse_object(response->body, response->body_length);
    json_object *token = json_object_object_get(body, "continuation");
    json_object *proposal = json_object_object_get(body, "management");
    json_object *id = json_object_is_type(proposal, json_type_object)
        ? json_object_object_get(proposal, "id") : NULL;
    json_object *request = json_object_is_type(proposal, json_type_object)
        ? json_object_object_get(proposal, "request") : NULL;
    bool valid = client->local_policy && client->whitelist_supported
        && client->question_depth == 0 && client->consumed_count < 16
        && json_object_is_type(token, json_type_string)
        && json_object_get_string_len(token) == 32
        && strspn(json_object_get_string(token), "0123456789abcdef") == 32
        && json_object_is_type(id, json_type_string)
        && json_object_get_string_len(id) > 0 && json_object_get_string_len(id) <= 128
        && strlen(json_object_get_string(id)) == (size_t)json_object_get_string_len(id)
        && json_object_is_type(request, json_type_object);
    for (unsigned index = 0; valid && index < client->consumed_count; ++index) {
        valid = strcmp(client->consumed[index], json_object_get_string(token)) != 0;
    }
    if (!valid) {
        json_object_put(body);
        return -1;
    }
    strcpy(client->consumed[client->consumed_count++], json_object_get_string(token));
    LocalTask task = {
        .client = client,
        .id = response->request_id,
        .token = json_object_get_string(token),
        .live = true,
    };
    client_ui_clear_wait(client->ui);
    json_object *outcome = client_whitelist_manage(request, client->ui, task_alive, &task, false);
    json_object_object_add(outcome, "id", json_object_get(id));
    json_object *code = json_object_object_get(outcome, "code");
    if (code != NULL && strcmp(json_object_get_string(code), "CONFIRMATION_REQUIRED") == 0) {
        client->approval_required = true;
    }
    const char *status = json_object_get_string(json_object_object_get(outcome, "status"));
    bool cancelled = strcmp(status, "cancelled") == 0;
    json_object *results = json_object_new_array();
    json_object_array_add(results, outcome);
    json_object *submission = json_object_new_object();
    json_object_object_add(submission, "continuation", json_object_get(token));
    json_object_object_add(submission, "results", results);
    int result = task.live ? client_transport_send_json(&client->transport,
        cancelled ? MESSAGE_TASK_CANCEL : MESSAGE_COMMAND_RESULT,
        response->request_id, submission) : -1;
    json_object_put(submission);
    json_object_put(body);
    return result;
}

static int execute_proposals(void *context, const Frame *response)
{
    Client *client = context;
    if (response->type == MESSAGE_WHITELIST_PROPOSAL) {
        return execute_whitelist_proposal(client, response);
    }
    if (client->transport.whitelist_only) {
        fputs("白名单管理任务不允许执行Shell命令。\n", stderr);
        return -1;
    }
    client_status_record(&client->status, response);
    json_object *body = json_parse_object(response->body, response->body_length);
    json_object *commands = body == NULL ? NULL : json_object_object_get(body, "commands");
    json_object *token = body == NULL ? NULL : json_object_object_get(body, "continuation");
    if (!client->local_policy || !json_object_is_type(commands, json_type_array) ||
        json_object_array_length(commands) == 0 || json_object_array_length(commands) > 4 ||
        client->task_detail_count + json_object_array_length(commands) > 16 ||
        !json_object_is_type(token, json_type_string) || json_object_get_string_len(token) != 32) {
        if (body != NULL) {
            json_object_put(body);
        }
        return -1;
    }
    const char *continuation = json_object_get_string(token);
    if (strspn(continuation, "0123456789abcdef") != 32 || client->consumed_count >= 16) {
        json_object_put(body);
        return -1;
    }
    for (unsigned index = 0; index < client->consumed_count; ++index) {
        if (strcmp(client->consumed[index], continuation) == 0) {
            json_object_put(body);
            return -1;
        }
    }
    // 完整验证整轮提案，不能执行前一项后才发现后一项字段非法。
    for (size_t index = 0; index < json_object_array_length(commands); ++index) {
        json_object *entry = json_object_array_get_idx(commands, index);
        const char *fields[] = {"id", "command", "cwd"};
        const size_t limits[] = {128, 16384, 512};
        for (size_t field = 0; field < 3; ++field) {
            json_object *value = json_object_is_type(entry, json_type_object) ?
                json_object_object_get(entry, fields[field]) : NULL;
            if (!json_object_is_type(value, json_type_string) ||
                json_object_get_string_len(value) == 0 ||
                (size_t)json_object_get_string_len(value) > limits[field] ||
                strlen(json_object_get_string(value)) !=
                    (size_t)json_object_get_string_len(value)) {
                json_object_put(body);
                return -1;
            }
        }
        const char *id = json_object_get_string(json_object_object_get(entry, "id"));
        for (size_t previous = 0; previous < index; ++previous) {
            json_object *other = json_object_array_get_idx(commands, previous);
            if (strcmp(id, json_object_get_string(json_object_object_get(other, "id"))) == 0) {
                json_object_put(body);
                return -1;
            }
        }
    }
    strcpy(client->consumed[client->consumed_count++], continuation);
    LocalTask task = {
        .client = client,
        .id = response->request_id,
        .token = json_object_get_string(token),
        .live = true,
    };
    json_object *results = json_object_new_array();
    task.completed = results;
    bool cancelled = false;
    bool stopped = false;
    for (size_t index = 0; index < json_object_array_length(commands); ++index) {
        json_object *entry = json_object_array_get_idx(commands, index);
        if (!json_object_is_type(entry, json_type_object)) {
            task.live = false;
            break;
        }
        json_object *id = json_object_object_get(entry, "id");
        json_object *command = json_object_object_get(entry, "command");
        json_object *cwd = json_object_object_get(entry, "cwd");
        if (!json_object_is_type(id, json_type_string) ||
            !json_object_is_type(command, json_type_string) ||
            !json_object_is_type(cwd, json_type_string) ||
            strlen(json_object_get_string(command)) !=
                (size_t)json_object_get_string_len(command) ||
            strlen(json_object_get_string(cwd)) != (size_t)json_object_get_string_len(cwd)) {
            task.live = false;
            break;
        }
        CommandDetail *detail = append_detail(client,
            json_object_get_string(command), json_object_get_string(cwd));
        if (detail == NULL) {
            task.live = false;
            break;
        }
        task.detail = detail;
        task.command_id = json_object_get_string(id);
        const char *failure = NULL;
        if (stopped) {
            failure = "先前命令未成功完成，后续命令未执行";
        } else if (original_command_pending(client, detail->command, detail->cwd)) {
            failure = "原命令仍在等待确认，不能作为查证命令执行";
        }
        json_object *outcome;
        if (failure != NULL) {
            outcome = json_object_new_object();
            json_object_object_add(outcome, "status", json_object_new_string("failed"));
            json_object_object_add(outcome, "effect", json_object_new_string("none"));
            json_object_object_add(outcome, "text", json_object_new_string(failure));
        } else {
            outcome = local_command(json_object_get_string(command), client->workspace,
                json_object_get_string(cwd), client->question_depth > 0,
                client->require_confirmation,
                client->observer, client->sandbox_socket,
                capture_output, task_alive,
                client->questions_supported ? ask_question : NULL, input_wait,
                task_connected, &task, client->ui->interrupted);
        }
        client_ui_clear_wait(client->ui);
        if (client->replacing) {
            json_object_object_add(outcome, "text", json_object_new_string("原提案已撤销，未执行"));
            detail->result = outcome;
            json_object_put(results);
            json_object_put(body);
            if (client->question_depth == 0) {
                client->transport.deferred = client->replacement;
                memset(&client->replacement, 0, sizeof(client->replacement));
                client->replacing = false;
            }
            return 0;
        }
        json_object_object_add(outcome, "id", json_object_get(id));
        json_object *code = json_object_object_get(outcome, "code");
        if (code != NULL && strcmp(json_object_get_string(code), "CONFIRMATION_REQUIRED") == 0) {
            client->approval_required = true;
        }
        const char *status = json_object_get_string(json_object_object_get(outcome, "status"));
        const char *effect = json_object_get_string(json_object_object_get(outcome, "effect"));
        detail->result = json_object_get(outcome);
        json_object_array_add(results, outcome);
        client->cleanup_failed = client->cleanup_failed ||
            json_object_get_boolean(json_object_object_get(outcome, "cleanup_failed"));
        if (strcmp(status, "cancelled") == 0 ||
            json_object_get_boolean(json_object_object_get(outcome, "cleanup_failed"))) {
            cancelled = true;
            break;
        }
        client->cleanup_failed = client->cleanup_failed ||
            json_object_get_boolean(json_object_object_get(outcome, "cleanup_failed"));
        if (client->cleanup_failed) {
            fputs("执行环境清理失败，已停止后续操作；已完成的修改不会回滚。\n", stderr);
        }
        stopped = strcmp(status, "failed") == 0 ||
            strcmp(effect, "unknown") == 0 ||
            json_object_get_boolean(json_object_object_get(outcome, "cleanup_failed"));
    }
    json_object *submission = json_object_new_object();
    json_object_object_add(submission, "continuation", json_object_get(token));
    json_object_object_add(submission, "results", results);
    int result = task.live ? client_transport_send_json(&client->transport,
        cancelled ? MESSAGE_TASK_CANCEL : MESSAGE_COMMAND_RESULT, response->request_id,
        submission) : -1;
    json_object_put(submission);
    json_object_put(body);
    return client->cleanup_failed ? -1 : result;
}

static int register_workspace(Client *client)
{
    json_object *body = json_object_new_object();
    const char *name = strrchr(client->workspace_name, '/');
    name = name == NULL ? client->workspace_name : name + 1;
    json_object_object_add(body, "name", json_object_new_string(name));
    json_object_object_add(body, "revisions", json_object_new_boolean(true));
    json_object_object_add(body, "whitelist_management", json_object_new_boolean(true));
    uint64_t id = client->transport.next_request_id++;
    int sent = client_transport_send_json(&client->transport, MESSAGE_SESSION_OPEN, id, body);
    json_object_put(body);
    Frame response = {0};
    if (sent != 0 || client_transport_receive(&client->transport, &response, false) != 0) {
        return -1;
    }
    int status = response.request_id == id && response.type == MESSAGE_SESSION_READY ? 0 : -1;
    if (status != 0) {
        fputs("服务端未启用本地命令任务接口，未执行任何本地命令。\n", stderr);
    }
    if (status == 0) {
        client_status_configure(&client->status, &response);
        json_object *capabilities = json_parse_object(response.body, response.body_length);
        json_object *questions = capabilities == NULL ? NULL :
            json_object_object_get(capabilities, "questions");
        client->questions_supported = json_object_is_type(questions, json_type_boolean) &&
            json_object_get_boolean(questions);
        client->whitelist_supported = json_object_get_boolean(
            json_object_object_get(capabilities, "whitelist_management"));
        if (capabilities != NULL) {
            json_object_put(capabilities);
        }
    }
    frame_destroy(&response);
    return status;
}

static json_object *history_text(const char *text, size_t limit)
{
    size_t length = strlen(text);
    if (length > limit) {
        length = limit;
        while (((unsigned char)text[length] & 0xc0) == 0x80) {
            --length;
        }
    }
    return json_object_new_string_len(text, (int)length);
}

static json_object *history_entry(const char *role, const char *text)
{
    json_object *entry = json_object_new_object();
    json_object_object_add(entry, "role", json_object_new_string(role));
    json_object_object_add(entry, "content", history_text(text, 2048));
    return entry;
}

static void remember_exchange(Client *client, const char *query, const char *answer)
{
    if (client->history == NULL) {
        client->history = json_object_new_array();
    }
    if (json_object_array_length(client->history) >= 16) {
        json_object_array_del_idx(client->history, 0, 2);
    }
    json_object *user = history_entry("user", query);
    size_t count = json_object_array_length(client->task_updates);
    if (count > 0) {
        json_object *followups = json_object_new_array();
        size_t start = count > 4 ? count - 4 : 0;
        for (size_t index = start; index < count; ++index) {
            const char *text = json_object_get_string(
                json_object_array_get_idx(client->task_updates, index));
            json_object_array_add(followups, history_text(text, 512));
        }
        json_object_object_add(user, "followups", followups);
    }
    json_object_array_add(client->history, user);
    json_object *assistant = history_entry("assistant", answer);
    json_object *actions = json_object_new_array();
    for (size_t index = 0; index < client->detail_count; ++index) {
        const CommandDetail *detail = client->details[index];
        if (detail->task_number != client->task_number || detail->result == NULL) {
            continue;
        }
        json_object *action = json_object_new_object();
        json_object_object_add(action, "command", history_text(detail->command, 256));
        json_object_object_add(action, "status", json_object_get(
            json_object_object_get(detail->result, "status")));
        json_object_object_add(action, "exit_code", json_object_get(
            json_object_object_get(detail->result, "exit_code")));
        json_object_object_add(action, "effect", json_object_get(
            json_object_object_get(detail->result, "effect")));
        json_object *stage = json_object_object_get(detail->result, "execution");
        json_object_object_add(action, "execution", stage == NULL ?
            json_object_new_string("not_started") : json_object_get(stage));
        json_object_array_add(actions, action);
        if (json_object_array_length(actions) == 4) {
            break;
        }
    }
    if (json_object_array_length(actions) > 0) {
        json_object_object_add(assistant, "execution", actions);
    } else {
        json_object_put(actions);
    }
    json_object_array_add(client->history, assistant);
    client->task_remembered = true;
}

static void remember_response(Client *client, const char *query, const Frame *response)
{
    if (response->type != MESSAGE_RESPONSE && response->type != MESSAGE_ERROR) {
        return;
    }
    json_object *body = json_parse_object(response->body, response->body_length);
    json_object *text = body == NULL ? NULL : json_object_object_get(body,
        response->type == MESSAGE_ERROR ? "message" : "text");
    if (json_object_is_type(text, json_type_string)) {
        remember_exchange(client, query, json_object_get_string(text));
        json_object *context = json_object_object_get(body, "web_context");
        if (json_object_is_type(context, json_type_object)
            && strlen(json_object_to_json_string_ext(context, JSON_C_TO_STRING_PLAIN)) <= 32768) {
            size_t count = json_object_array_length(client->history);
            json_object *entry = json_object_array_get_idx(client->history, count - 1);
            json_object_object_add(entry, "web_context", json_object_get(context));
        }
    }
    if (body != NULL) {
        json_object_put(body);
    }
}

static int client_request(Client *client, MessageType type, const char *query)
{
    client_ui_request_begin(client->ui, type);
    int result = -1;
    if (!client->cleanup_failed) {
        if (type != MESSAGE_PING) {
            if (client->task_updates != NULL) {
                json_object_put(client->task_updates);
            }
            client->task_updates = json_object_new_array();
            client->task_remembered = false;
            ++client->task_number;
            client->task_detail_count = 0;
        }
        client->current_query = query;
        client->consumed_count = 0;
        Frame response = {0};
        if (client_transport_exchange(&client->transport, type, query,
                client->history, client_ui_animation_enabled(),
                execute_proposals, client, &response) == 0) {
            client_ui_request_finish(client->ui);
            if (type == MESSAGE_PING) {
                client_status_configure(&client->status, &response);
            } else {
                client_status_record(&client->status, &response);
            }
            result = client_ui_display_response(client->ui, &response, type);
            if (type != MESSAGE_PING) {
                remember_response(client, query, &response);
            }
            frame_destroy(&response);
        }
    }
    if (type == MESSAGE_PING) {
        client_status_display(&client->status, client->workspace_name,
            client->require_confirmation, result == 0);
    }
    client->current_query = NULL;
    client_ui_request_end(client->ui);
    return result;
}

int client_interactive_request(Client *client, const ClientOptions *options,
    MessageType type, const char *query)
{
    client_ui_answer_header(type);
    int result = client_request(client, type, query);
    if (client->cleanup_failed) {
        return -1;
    }
    if (!*client->ui->interrupted) {
        return result;
    }
    if (type != MESSAGE_PING && !client->task_remembered) {
        remember_exchange(client, query,
            "用户中断本轮请求，未收到最终回答；已执行操作以本地记录为准，不自动重试。");
    }
    *client->ui->interrupted = 0;
    clearerr(stdin);
    puts("\n已取消当前任务；已完成的文件修改会保留。");
    /* 先关闭旧连接取消服务端任务，再注册工作区，不自动重发原问题。 */
    client_transport_close(&client->transport);
    Client replacement;
    if (client_init(&replacement, options, client->ui) != 0 ||
        (options->local_policy && register_workspace(&replacement) != 0)) {
        client_destroy(&replacement);
        fputs("重新连接失败，请重新启动客户端。\n", stderr);
        return -1;
    }
    replacement.require_confirmation = client->require_confirmation;
    replacement.status = client->status;
    replacement.status.usage_complete = false;
    replacement.status.last_input_known = false;
    replacement.history = client->history;
    client->history = NULL;
    replacement.details = client->details;
    replacement.detail_count = client->detail_count;
    replacement.detail_capacity = client->detail_capacity;
    replacement.task_number = client->task_number;
    client->details = NULL;
    client->detail_count = 0;
    client->detail_capacity = 0;
    client_destroy(client);
    *client = replacement;
    return 0;
}

int client_whitelist_command(Client *client, const ClientOptions *options,
    const char *argument, size_t length)
{
    if (length == 4 && memcmp(argument, "help", 4) == 0) {
        puts("/rules 或 /rules list              查看全部类别\n"
             "/rules list 类别                   仅查看一个类别\n"
             "/rules add 类别 程序 [参数...]     添加规则\n"
             "/rules remove 类别 程序 [参数...]  移除规则，参数须与原规则一致\n"
             "/rules reset                       恢复默认规则\n"
             "/rules 自然语言                    用自然语言提出管理请求\n"
             "\n类别\n"
             "safe_commands         内置只读校验通过后在宿主机执行；"
             "自定义精确规则在无网络容器中执行。\n"
             "conditional_commands  完整参数匹配且通过校验后，在无网络容器中执行。\n"
             "dangerous_commands    每次执行都须确认，只填写程序名。\n"
             "forbidden_commands    直接拦截，只填写程序名。\n"
             "\n"
             "示例：/rules add conditional_commands touch notes.txt\n"
             "自定义放行规则省略参数时，仅匹配无参数调用。\n"
             "参数中含空格时用引号括起来。修改规则始终需要本地确认。");
        return 0;
    }
    bool recognized;
    json_object *request = client_whitelist_parse(argument, length, &recognized);
    if (recognized) {
        if (request == NULL) {
            puts("规则参数无效，输入 /rules help 查看用法。");
            return 0;
        }
        json_object *outcome = client_whitelist_manage(request, client->ui, NULL, NULL, true);
        const char *status = json_object_get_string(json_object_object_get(outcome, "status"));
        const char *action = json_object_get_string(json_object_object_get(request, "action"));
        if (strcmp(status, "success") != 0 && strcmp(action, "show") != 0) {
            puts(json_object_get_string(json_object_object_get(outcome, "text")));
        }
        json_object_put(outcome);
        json_object_put(request);
        if (*client->ui->interrupted) {
            *client->ui->interrupted = 0;
            clearerr(stdin);
        }
        return 0;
    }
    if (!client->local_policy || !client->whitelist_supported) {
        puts("当前连接不支持自然语言管理。输入 /rules help 查看本地管理用法。");
        return 0;
    }
    char *query = strndup(argument, length);
    if (query == NULL) {
        return -1;
    }
    client->transport.whitelist_only = true;
    int result = client_interactive_request(client, options, MESSAGE_CMD_REQUEST, query);
    client->transport.whitelist_only = false;
    free(query);
    return result;
}

bool client_toggle_permissions(Client *client)
{
    client->require_confirmation = !client->require_confirmation;
    return client->require_confirmation;
}

size_t client_command_count(const Client *client)
{
    return client->detail_count;
}

const CommandDetail *client_command_detail(const Client *client, size_t index)
{
    return client->details[index];
}

int client_run(const ClientOptions *options, volatile sig_atomic_t *interrupted)
{
    ClientUI ui = {
        .interrupted = interrupted,
        .request_start_ms = -1,
        .last_wait_update_ms = -1,
        .interactive = !options->once,
    };
    Client client;
    if (client_init(&client, options, &ui) != 0) {
        print_system_error("连接Agent失败");
        client_destroy(&client);
        return 1;
    }
    if (options->local_policy && register_workspace(&client) != 0) {
        client_destroy(&client);
        return 1;
    }
    int result;
    if (options->once) {
        result = client_request(&client, client_mode_message_type(options->mode), options->query);
        if (result > 0) {
            result = 3;
        } else if (result < 0) {
            result = 1;
        }
    } else {
        result = client_ui_repl(&client, options, &ui, client.workspace_name) == 0 ? 0 : 1;
    }
    if (client.approval_required) {
        result = 3;
    }
    if (result != 0 && !client.cleanup_failed && !client.approval_required) {
        for (size_t index = 0; index < client.detail_count; ++index) {
            if (client.details[index]->task_number != client.task_number) {
                continue;
            }
            json_object *value = client.details[index]->result;
            if (value != NULL && strcmp(json_object_get_string(
                    json_object_object_get(value, "effect")), "none") != 0) {
                fputs("本次已有命令执行，工作区可能已修改；请检查任务目录。\n", stderr);
                break;
            }
        }
    }
    client_destroy(&client);
    if (*interrupted && !options->once && !client.cleanup_failed) {
        return 0;
    }
    return result;
}
