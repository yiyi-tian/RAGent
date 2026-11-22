#ifndef RAGENT_SERVER_RUNTIME_H
#define RAGENT_SERVER_RUNTIME_H

#include "server/config.h"

/* 持有服务全部资源至停止，失败同样释放已初始化资源；返回进程退出码。 */
int server_execute(const ServerOptions *options);

#endif
