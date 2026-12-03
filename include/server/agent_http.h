#ifndef RAGENT_AGENT_HTTP_H
#define RAGENT_AGENT_HTTP_H
#include "protocol/protocol.h"
#include <curl/curl.h>
typedef struct AgentHttpTransfer AgentHttpTransfer;
/* 在线程启动前配置并复制 url；空字符串保留固定响应。成功返回 0，失败返回 -1。 */
int agent_http_configure(const char *url, unsigned timeout_ms);
bool agent_http_enabled(void);
bool agent_http_tasks_enabled(void);
/* 将启动时缓存的模型配置加入响应；不访问HTTP，不转移Frame所有权。 */
int agent_http_add_model_info(Frame *response);
/* 1 表示待加入 multi，0 表示已生成即时响应，-1 表示无法构造结果。 */
int agent_http_prepare(const Frame *request, unsigned remaining_ms,
                       AgentHttpTransfer **prepared, Frame *response);
/* 回调在 multi 线程中同步投递增量；返回失败时中止本次传输。 */
void agent_http_set_stream(AgentHttpTransfer *transfer,
                           int (*emit)(void *, const unsigned char *, size_t), void *context);
CURL *agent_http_handle(const AgentHttpTransfer *transfer);
/* 成功时 response 独立持有结果。调用方将句柄从 multi 移除后销毁 transfer。 */
int agent_http_complete(AgentHttpTransfer *transfer, const Frame *request, CURLcode status,
                        Frame *response);
void agent_http_destroy(AgentHttpTransfer *transfer);

#endif
