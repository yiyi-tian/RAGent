# RAGent 开发与验收

## 当前实现

| 模块 | 范围 |
|---|---|
| C 客户端与服务 | HTTP 长连接、单 epoll 网络线程、有界任务及结果队列；libcurl multi 异步调用 Python |
| Python Agent | 默认 Agent 综合编排，另有 CHAT、RAG、CMD 三种受限模式；支持 DeepSeek 原生联网和最终正文流式输出 |
| 知识库 | Qdrant 从空库启动；同机使用 `/docs` 管理 PDF／Markdown |
| 受控命令 | 宿主机只读观察、rootless 容器执行及本地确认；`/rules` 管理规则，`/details` 查看执行记录 |
| 并发 | 部署模板使用 4 个 Python 工作进程，模型和检索并发为每机总量 |

[模块接口](module-interfaces.md)描述职责、配置和所有权，[HTTP 协议](protocol.md)为通信接口依据。
命令权限见[命令执行说明](command-policy.md)，知识库导入和维护见[知识库文档](rag.md)。

## 交付验收

1. 按 [README](../README.md) 在干净环境部署，检查空库启动、服务就绪和客户端连接。
2. 验证四种模式的工具范围，覆盖流式正文、命令提案及续行和断连取消。
3. 验证用户文档的检索。通过 `/docs` 执行导入、查询、更新和移除，
   检查来源、发布失败及默认文档库保护。
4. 验证命令规则、容器隔离、确认与拒绝，以及超时后的资源释放。
5. 分别测量固定响应、真实模型和三节点业务。记录业务成功率、吞吐、延迟及资源峰值，
   并单列过载、超时和其他失败。

[验证说明](testing.md)给出运行命令和测试边界。[历史验收](release.md)和
[历史性能数据](performance-concurrency.md)按各自测试版本解释。三节点环境按
[部署说明](three-node-test/测试主机部署.md)单独验收。
