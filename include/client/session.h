#ifndef RAGENT_CLIENT_SESSION_H
#define RAGENT_CLIENT_SESSION_H

#include "client/options.h"
#include <signal.h>

/* 会话独占工作区及执行详情；界面只借用详情，不释放其中资源。 */
typedef struct Client Client;

typedef struct {
    char *query;
    uint64_t task_number;
    char *command;
    char *cwd;
    unsigned char *output;
    size_t length;
    bool capture_failed;
    json_object *result;
} CommandDetail;

/* 同步运行完整客户端生命周期，返回退出码；取消标记借用至本函数返回。 */
int client_run(const ClientOptions *options, volatile sig_atomic_t *interrupted);
int client_interactive_request(Client *client, const ClientOptions *options,
    MessageType type, const char *query);
/* 只切换本次本地会话的确认要求，不改变执行环境。返回切换后的确认要求。 */
bool client_toggle_permissions(Client *client);
int client_whitelist_command(Client *client, const ClientOptions *options,
    const char *argument, size_t length);
/* 记录编号从1开始；索引从0开始且须小于count，借用至会话销毁。 */
size_t client_command_count(const Client *client);
const CommandDetail *client_command_detail(const Client *client, size_t index);

#endif
