#ifndef RAGENT_EXECUTOR_POLICY_H
#define RAGENT_EXECUTOR_POLICY_H

#include <json-c/json.h>
#include <stdbool.h>

#define POLICY_COMMAND_LIMIT 16384U

/* 输入为完整UTF-8命令；返回由调用方释放的策略结果，不执行命令或展开。 */
json_object *command_policy(const char *command);
/* workspace 是已打开的工作区目录；root 和 cwd 分别为其绝对路径与命令相对目录。 */
json_object *command_workspace_policy(const char *command, int workspace, const char *root,
    const char *cwd);
/* 检查规范化的绝对目录是否保留给系统，不能用作命令工作区。 */
bool policy_workspace_reserved(const char *path);

/* 默认及本机追加的保护路径规则；调用者仍需用内核权限落实实际访问边界。 */
bool policy_protected_path(const char *path);
/* 本次提案可申请只读挂载的系统安装目录，实际挂载仍需用户批准和身份核对。 */
bool policy_tool_directory(const char *path);
const char *const *policy_protected_names(void);
const char *const *policy_observer_names(void);

#endif
