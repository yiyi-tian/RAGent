#ifndef RAGENT_EXECUTOR_LOCAL_H
#define RAGENT_EXECUTOR_LOCAL_H
#include "executor/command.h"
#include <json-c/json.h>
#include <signal.h>
#include <stdbool.h>

/* 客户端在确认前后验证任务仍有效；不得由服务端直接提供批准值。 */
typedef bool (*LocalTaskReady)(void *context);
/* waiting只覆盖本地确认输入，不含命令执行。 */
typedef void (*LocalInputWait)(void *context, bool waiting);
/* 仅本地回调，result借用且只在回调期间有效；调用者需要保留输出时须复制。 */
typedef void (*LocalCommandOutput)(void *context, const CommandResult *result);

/* 白名单管理始终本地确认，不受普通命令的免确认设置影响。 */
bool local_confirm_change(LocalInputWait input_wait, void *context,
    const volatile sig_atomic_t *cancelled);

/* 工作区目录借用；观察工具路径来自客户端。返回对象由调用者释放。
 * require_confirmation来自本地会话，默认true；只读观察免确认，其他命令按该值确认。
 * task_grant 由客户端在每个新任务开始时清零，仅用于普通断网容器命令。
 * 确认仅从本地TTY读取，拒绝取消整个任务。
 */
json_object *local_command(const char *command, int workspace, const char *cwd,
    bool require_confirmation, bool *task_grant, bool network_requested,
    const char *resource,
    const char *observer, LocalCommandOutput output, LocalTaskReady ready,
    LocalInputWait input_wait,
    CommandMonitor monitor, void *context,
    const volatile sig_atomic_t *cancelled);
#endif
