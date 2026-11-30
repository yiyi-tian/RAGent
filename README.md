# RAGent

面向 Linux 系统编程课程的命令行 Agent，支持智能体对话、Linux 手册检索和命令执行。
C17 客户端通过HTTP连接C服务，Python LangChain Agent 编排模型与工具；知识库存储在 Qdrant。
命令在客户端设备执行，工作区为启动客户端时所在的目录。
知识库支持现有man快照与离线导入的文本型PDF/Markdown联合检索，导入及费用说明见[知识库文档](docs/rag.md)。

## 首次部署

以下命令从项目根目录执行，适用于 Ubuntu 24.04 amd64。需要 Python 3.11 以上、已启动的
Docker Engine，以及可使用 sudo 和 `systemctl --user` 的普通用户。
首次部署需联网下载依赖和构建镜像。CMake 会自动准备下文列出的第三方 C 依赖。

### 1. 配置模型

```bash
test -f .env || cp .env.example .env
```

编辑 `.env`，填写 `RAGENT_API_KEY`、`RAGENT_EMBEDDING_BASE_URL`
和 `RAGENT_EMBEDDING_API_KEY`。其余配置可先使用示例默认值。

### 2. 部署并启动服务端

```bash
bash scripts/start.sh --deploy
```

脚本会安装依赖、构建程序，使用官方Qdrant，下载并恢复预构建知识库。

默认从[发布页](https://github.com/yiyi-tian/RAGent/releases/tag/kb-english-20261119)下载已校验的知识库快照。
离线复制、快照升级和自建库操作见[知识库说明](docs/rag.md#快照部署与维护)。

### 3. 安装客户端与命令运行环境

另开终端，在项目根目录执行：

```bash
bash scripts/setup-command-runtime.sh
```

脚本创建独立的 rootless Docker 服务、构建命令执行镜像，并安装 `~/.local/bin/ragent`。
随后进入需要操作的目录启动客户端：

```bash
cd /你的任务目录
~/.local/bin/ragent
```

默认连接 `127.0.0.1:9000`。服务端地址或端口不同时，使用 `--host` 和 `--port` 指定。
远程使用时，客户端设备也需完成上述客户端安装。

## 日常启动与更新

在项目根目录启动服务端：

```bash
bash scripts/start.sh
```

另开终端，在任务目录运行：

```bash
~/.local/bin/ragent
```

更新代码后，停止旧服务，再运行：

```bash
bash scripts/start.sh --deploy
```

该命令更新依赖并重新构建，复用现有知识库。
知识库升级通过新集合恢复、验证后切换，不在普通启动时自动覆盖。
操作与缓存说明见[知识库说明](docs/rag.md)。

## 使用

在任务目录运行 `~/.local/bin/ragent`，直接输入问题或任务。Agent 会按需查询知识库、提出命令或直接回答。

- `/help` 查看操作说明，`/status` 查看会话状态，`/exit` 退出。
- 通过策略校验的只读命令直接执行，其余命令默认需要确认。确认时可输入 `?` 追问，执行记录可用 `/details` 查看。详见[命令执行说明](docs/command-policy.md)。

也可以发送单次请求：

```bash
~/.local/bin/ragent --query '如何列出隐藏文件？'
```

## 第三方 C 依赖

首次配置 CMake 时，会从 GitHub 下载固定版本的上游归档，校验 SHA-256 后解包到构建目录的
`_deps/`。服务端部署、客户端安装和直接配置 CMake 使用同一机制。同一构建目录可复用依赖，
日常启动直接使用已有程序。

| 依赖 | 固定版本 | 用途 |
|---|---|---|
| tree-sitter | v0.25.10 | 语法解析运行时 |
| tree-sitter-bash | v0.25.1 | Bash 解析器和扫描器 |
| picohttpparser | `dd573d8fa9264c646a400e96ce9f07dea6f156e4` | 解析 HTTP 请求和响应头 |

CMake 直接编译上游生成的 Bash 解析器。下载地址和校验值见
[依赖配置](cmake/ThirdParty.cmake)。MIT 和 Unicode 许可及版权声明位于
[第三方许可证](licenses/third-party/)，客户端安装时一并放入 `share/licenses/ragent/`。

## 配置与开发文档

命令容器需要代理时，在`.env`设置`RAGENT_COMMAND_HTTP_PROXY`和
`RAGENT_COMMAND_HTTPS_PROXY`，重开客户端生效，详见[命令网络配置](docs/command-policy.md)。

- [.env.example](.env.example)：模型、Embedding、Qdrant 与并发配置；密钥仅填写在本地 `.env`。
- [config/agent.json](config/agent.json)：C 服务监听地址、线程池和 Python Agent 地址。
  默认 C 服务端口9000、Agent 端口9001，Qdrant 本机端口6333。
- [开发计划](docs/development-plan.md)：当前进度与阶段验收。
- [验证说明](docs/testing.md)：构建、检查、测试与已知限制。
- [模块接口](docs/module-interfaces.md)与[HTTP 协议](docs/protocol.md)：架构和通信约定。
- [命令执行](docs/command-policy.md)：权限策略、隔离与工具扩展。
- [知识库](docs/rag.md)：快照恢复、自建库与维护。
- [发布验收](docs/release.md)：当前数据规模、检索质量、部署结果与限制。
- [并发配置与测量](docs/performance-concurrency.md)：性能数据及适用范围。
- [工具说明](tools/README.md)与[编码约定](AGENTS.md)：开发工具和协作要求。

不提交密钥、构建产物或运行资料。项目尚未指定开源许可证。
