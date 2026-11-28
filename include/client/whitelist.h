#ifndef RAGENT_CLIENT_WHITELIST_H
#define RAGENT_CLIENT_WHITELIST_H

#include "client/ui.h"
#include "executor/local.h"

/* 返回独占结果；修改总是从TTY确认，不执行Shell、不写入命令详情。 */
json_object *client_whitelist_manage(json_object *request, ClientUI *ui,
    LocalTaskReady ready, void *context, bool display);
/* 识别本地管理子命令；未知首词由调用者作为自然语言交给受限管理任务。 */
json_object *client_whitelist_parse(const char *argument, size_t length, bool *recognized);
#endif
