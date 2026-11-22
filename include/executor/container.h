#ifndef RAGENT_EXECUTOR_CONTAINER_H
#define RAGENT_EXECUTOR_CONTAINER_H
#include "executor/command.h"
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>

typedef struct {
    CommandResult command;
    bool invoked;
    bool cleanup_failed;
} ContainerResult;

/* 校验本地隔离能力并固定运行镜像身份，不执行用户命令；monitor用于进度与取消。 */
bool container_resolve_image(
    const char *socket, char image[72], CommandMonitor monitor, void *context,
    const volatile sig_atomic_t *cancelled);
/* 仅执行本地UI已批准的命令，workspace借用；容器默认联网，不注入宿主机凭证。
 * monitor覆盖准备、执行与清理；清理阶段只通知进度，忽略其取消返回值。
 * deadline为单调时钟截止毫秒，0使用120秒；返回后仍须检查outcome.cleanup_failed。
 */
int container_command(const char *command, int workspace, const char *cwd, const char *socket,
    const char *expected_image, int64_t deadline, CommandMonitor monitor, void *context,
    const volatile sig_atomic_t *cancelled, ContainerResult *outcome);
#endif
