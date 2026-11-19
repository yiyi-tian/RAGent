# RAGent

面向 Linux 系统编程课程的命令行 Agent，支持 DeepSeek 对话、Linux 手册检索和命令执行。
C17 客户端通过 TCP 连接 C 服务，Python LangChain Agent 编排模型与工具；知识库存储在 Qdrant。
命令在客户端设备执行，工作区为启动客户端时所在的目录。

## 首次部署

以下命令从项目根目录执行，适用于 Ubuntu 24.04 amd64。需要 Python 3.11 以上、已启动的
Docker Engine（含 `dockerd-rootless.sh` 组件），以及可使用 sudo 和 `systemctl --user` 的普通用户。
首次部署需联网下载依赖和构建镜像。

### 1. 配置模型

```bash
test -f .env || cp .env.example .env
```

编辑 `.env`，填写 `RAGENT_API_KEY`（DeepSeek）、`RAGENT_EMBEDDING_BASE_URL`
和 `RAGENT_EMBEDDING_API_KEY`（百炼）。其余配置可先使用示例默认值。

### 2. 部署并启动服务端

```bash
bash scripts/start.sh --deploy
```

脚本安装依赖、构建程序，创建或复用官方Qdrant，下载并恢复预构建知识库，
再启动Python Agent HTTP服务和C TCP服务。已有匹配的完整集合直接复用；
不会扫描本机手册或执行全量向量化。日常查询仍会产生Embedding和DeepSeek用量。

默认从[发布页](https://github.com/yiyi-tian/RAGent/releases/tag/kb-english-20261119)下载已校验的知识库快照。
源码与知识库分开分发；发布页的`ragent-source-20261119.tar.gz`只包含配套源码，
知识库由部署脚本单独下载。
离线复制、快照升级和自建库操作见[知识库说明](docs/rag.md#快照部署与维护)。

保持此终端运行。Ctrl+C 停止 Agent 和 C 服务，Qdrant 及知识库数据保留。
服务日志位于脚本打印的 `artifacts/deploy-*/` 目录；端口占用时脚本退出，不终止已有服务。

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
远程使用时，客户端设备也需完成上述客户端安装。独立Ubuntu容器复现已通过，
另一台物理设备和其他架构尚未验收；详见[发布验收](docs/release.md)。

## 日常启动与更新

在项目根目录启动服务端：

```bash
bash scripts/start.sh
```

另开终端，在任务目录运行 `~/.local/bin/ragent`。

更新代码后，停止旧服务，再运行：

```bash
bash scripts/start.sh --deploy
```

该命令更新依赖并重新构建，复用匹配的现有知识库，不调用云端检索。
客户端设备重新执行首次部署中的客户端安装脚本，更新已安装程序及命令镜像。
知识库升级通过新集合恢复、验证后切换，不在普通启动时自动覆盖。
本机手册建库仍作为可选维护操作，使用独立集合，可能产生Embedding费用；
操作与缓存说明见[知识库说明](docs/rag.md)。

## 使用

默认进入 Agent 模式，直接输入任务；`/help` 查看指令，`/exit` 退出。

```text
agent> 解释 Linux 文件权限
agent> 帮我在当前工作区编写一个计算两数之和的 Python 程序
agent> /details
```

| 模式 | 行为 |
|---|---|
| `/agent` | 自动选择检索或命令工具，默认模式 |
| `/chat` | 普通对话，不调用工具 |
| `/rag` | 检索 Linux 手册后回答，显示来源 |
| `/cmd` | 提出命令，由客户端判定和执行 |

只读命令自动执行；其他命令展示完整内容及风险，经用户确认后在容器中执行。
输入 `y/yes/是` 批准，`n/no/否` 或空行取消整个任务。容器默认联网，不注入宿主机凭证；
写入反映到真实工作区，取消或断连不回滚已完成的修改。工具中间输出默认隐藏，
`/details` 查看最近任务的本地执行详情。具体边界见[命令执行说明](docs/command-policy.md)。

对话不保存跨请求历史。客户端默认等待130秒，可用 `--timeout-ms` 调整。
需要单次请求时可使用 `~/.local/bin/ragent --mode rag --query '如何列出隐藏文件？'`。

## 配置与开发文档

- [.env.example](.env.example)：模型、Embedding、Qdrant 与并发配置；密钥仅填写在本地 `.env`。
- [config/agent.json](config/agent.json)：C 服务监听地址、线程池和 Python Agent 地址。
  默认 C 服务端口9000、Agent 端口9001，Qdrant 本机端口6333。
- [开发计划](docs/development-plan.md)：当前进度与阶段验收。
- [验证说明](docs/testing.md)：构建、检查、测试与已知限制。
- [模块接口](docs/module-interfaces.md)与[TCP 协议](docs/protocol.md)：架构和通信约定。
- [CMD 开发指导](docs/cmd-development.md)：命令工具开发边界。
- [知识库](docs/rag.md)与[知识库验收](docs/knowledge-base-checkpoint.md)：入库、存储和质量结果。
- [并发配置与测量](docs/performance-concurrency.md)：性能数据及适用范围。
- [工具说明](tools/README.md)与[编码约定](AGENTS.md)：开发工具和协作要求。

不提交密钥、构建产物或运行资料。项目尚未指定开源许可证。
