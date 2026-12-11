#ifndef RAGENT_EXECUTOR_POLICY_TREE_H
#define RAGENT_EXECUTOR_POLICY_TREE_H

#include "executor/policy.h"
#include <tree_sitter/api.h>

/* tree 可为 NULL。请求保留语法树时，仅在准许宿主机执行时移交所有权。 */
json_object *analyze_command_policy(const char *command, int workspace, const char *root,
    const char *cwd, TSTree **tree);

#endif
