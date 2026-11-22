#ifndef RAGENT_CLIENT_STATUS_H
#define RAGENT_CLIENT_STATUS_H

#include "protocol/protocol.h"

typedef struct {
    char session_id[64];
    char model[256];
    uint64_t input_tokens;
    uint64_t output_tokens;
    uint64_t context_window;
    uint64_t last_input_tokens;
    bool usage_complete;
    bool last_input_known;
} ClientStatus;

/* 生成本地会话标识；失败返回-1，不访问模型或依赖服务。 */
int client_status_init(ClientStatus *status);
/* 只消费本次HTTP处理的增量；同一Frame不得重复记录。缺少统计时保留未知标记。 */
void client_status_record(ClientStatus *status, const Frame *response);
/* 读取配置元数据，不增加用量，也不覆盖已有调用的上下文占用。 */
void client_status_configure(ClientStatus *status, const Frame *response);
void client_status_display(const ClientStatus *status, const char *workspace,
    bool require_confirmation, bool connected);

#endif
