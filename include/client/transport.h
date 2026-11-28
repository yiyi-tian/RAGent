#ifndef RAGENT_CLIENT_TRANSPORT_H
#define RAGENT_CLIENT_TRANSPORT_H

#include "client/options.h"
#include <signal.h>

/* phase为NULL时清除进度；回调和context均由会话保证在连接生命周期内有效。 */
typedef void (*ClientProgress)(void *context, const char *phase);
/* 提案Frame仅在回调期间借用；回调完成执行与续行，非零返回终止本次交换。 */
typedef int (*ClientProposal)(void *context, const Frame *frame);

/* 独占Socket和解码缓冲；会话维护请求顺序，不能并发收发。 */
typedef struct {
    int socket_fd;
    unsigned timeout_ms;
    bool whitelist_only;
    uint64_t next_request_id;
    FrameDecoder decoder;
    Frame deferred;
    volatile sig_atomic_t *interrupted;
    ClientProgress progress;
    void *progress_context;
} ClientTransport;

int64_t client_monotonic_ms(void);
int client_transport_open(ClientTransport *transport, const ClientOptions *options,
    volatile sig_atomic_t *interrupted, ClientProgress progress, void *context);
void client_transport_close(ClientTransport *transport);
bool client_transport_connected(const ClientTransport *transport);
int client_transport_send_json(ClientTransport *transport, MessageType type,
    uint64_t id, json_object *body);
/* 成功时将独占Frame交给调用方销毁；失败时不交付Frame。 */
int client_transport_receive(ClientTransport *transport, Frame *frame, bool show_wait);
int client_transport_exchange(ClientTransport *transport, MessageType type, const char *query,
    json_object *history, bool show_wait, ClientProposal proposal, void *context, Frame *reply);

#endif
