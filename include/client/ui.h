#ifndef RAGENT_CLIENT_UI_H
#define RAGENT_CLIENT_UI_H

#include "client/session.h"

/* 界面状态只在客户端主线程使用；取消标记由入口信号处理函数置位。 */
typedef struct {
    volatile sig_atomic_t *interrupted;
    int64_t request_start_ms;
    int64_t last_wait_update_ms;
    bool wait_visible;
    int64_t started_ms;
    int64_t finished_ms;
    bool interactive;
    bool timed;
    bool input_waiting;
    int64_t input_started_ms;
    int64_t input_wait_ms;
} ClientUI;

/* 返回调用者释放的追问文本；EOF或取消返回NULL。 */
char *client_ui_question(ClientUI *ui);
bool client_ui_animation_enabled(void);
void client_ui_progress(void *context, const char *phase);
void client_ui_clear_wait(ClientUI *ui);
void client_ui_input_wait(ClientUI *ui, bool waiting);
void client_ui_request_begin(ClientUI *ui, MessageType type);
void client_ui_request_finish(ClientUI *ui);
void client_ui_request_end(ClientUI *ui);
void client_ui_answer_header(MessageType type);
int client_ui_display_response(ClientUI *ui, const Frame *frame, MessageType request_type);
int client_ui_repl(Client *client, const ClientOptions *options, ClientUI *ui,
    const char *workspace);

#endif
