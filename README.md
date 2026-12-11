# RAGent

面向 Linux 系统编程课程的命令行 Agent。C17 客户端通过 HTTP 连接 C 服务，Python
Agent 调用 DeepSeek、检索用户导入到 Qdrant 的资料，并提出由客户端审核和执行的命令。知识库支持
文本型 PDF／Markdown。客户端启动目录就是命令工作区。

## 首次部署

适用环境为 Ubuntu 24.04 amd64、Python 3.11 及以上、已启动的 Docker Engine，以及可使用
sudo 和 `systemctl --user` 的普通用户。以下部署命令从项目根目录执行。

1. 创建配置文件，填写 `RAGENT_API_KEY`、`RAGENT_EMBEDDING_BASE_URL` 和
   `RAGENT_EMBEDDING_API_KEY`。

   ```bash
   test -f .env || cp .env.example .env
   ```

2. 部署服务端。脚本安装依赖并构建，准备本机 Qdrant，然后启动 C 服务和 Python Agent。看到「服务已就绪」后保持此终端运行。

   ```bash
   bash scripts/start.sh --deploy
   ```

3. 另开终端安装客户端。脚本创建 rootless Podman 命令环境，构建命令镜像，并安装客户端、
   配置 Bash 的 `PATH`。

   ```bash
   bash scripts/setup-command-runtime.sh
   ```

4. 新开 Bash 终端，在任务目录启动客户端。默认连接 `127.0.0.1:9000`，连接远程服务时
   用 `--host` 和 `--port` 指定地址。客户端设备需完成第三步。

   ```bash
   cd /你的任务目录
   ragent
   ```

首次部署没有预置资料。下载或准备文档后，用 `/docs import ./文件名.pdf` 导入。
推荐资料、入库命令和升级步骤见[知识库维护](docs/rag.md)。

## 日常启动与更新

| 操作 | 命令 |
|---|---|
| 日常启动服务端 | `bash scripts/start.sh` |
| 更新服务端 | 停止旧服务后运行 `bash scripts/start.sh --deploy` |
| 更新已安装的客户端 | 构建后运行 `bash scripts/install-client.sh`，再重开客户端 |
| 更新命令镜像 | `bash scripts/setup-command-runtime.sh` |

模型、检索和并发见 [.env.example](.env.example)，密钥填入本机 `.env`。
[config/agent.json](config/agent.json) 配置 C 服务及 Python 上游。默认端口为 9000、9001，Qdrant 为 6333。

## 使用

- 默认 Agent 按需检索、提出命令或回答。输入 `/chat`、`/rag`、`/cmd` 切换受限模式，
  输入 `/agent` 返回默认模式。
- 交互终端收到完整回答后会快速逐段显示正文。按 Ctrl+C 可立即显示剩余内容。
- `/docs help` 查看同机文档库管理。示例配置使用 `ragent_workspace_docs`。
- `/rules help` 查看命令规则，`/details help` 查看执行记录用法，`/status` 查看会话状态。
- 输入 `/permissions` 切换本次会话的执行权限，再次输入恢复逐项确认。
- 单次请求可用 `ragent --query '如何列出隐藏文件？'`。

## 开发与测试

首次配置 CMake 时下载固定版本的 tree-sitter、tree-sitter-bash 和 picohttpparser，
校验 SHA-256 后解包到构建目录。 [依赖版本](cmake/ThirdParty.cmake) ·
[第三方许可证](licenses/third-party/)

- [开发计划](docs/development-plan.md) · [模块接口](docs/module-interfaces.md) · [HTTP 协议](docs/protocol.md)
- [命令与隔离](docs/command-policy.md) · [知识库管理](docs/rag.md)
- [验证说明](docs/testing.md) · [并发配置](docs/performance-concurrency.md) · [三机压测](docs/three-node-test/测试主机部署.md)
- [历史版本验收](docs/release.md) · [工具说明](tools/README.md) · [编码约定](AGENTS.md)
