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

脚本安装依赖、构建程序，创建或复用官方Qdrant，下载并恢复预构建知识库，
再启动Python Agent HTTP服务和C HTTP服务。已有匹配的完整集合直接复用；
不会扫描本机手册或执行全量向量化。日常查询仍会产生Embedding和模型API用量。

默认从[发布页](https://github.com/yiyi-tian/RAGent/releases/tag/kb-english-20261119)下载已校验的知识库快照。
源码与知识库分开分发；发布页的`ragent-source-20261119.tar.gz`只包含配套源码，
知识库由部署脚本单独下载。
离线复制、快照升级和自建库操作见[知识库说明](docs/rag.md#快照部署与维护)。

保持此终端运行。Ctrl+C 停止 Agent 和 C 服务，Qdrant 及知识库数据保留。
启动就绪后显示整秒启动耗时，并记录到`artifacts/deploy-*/startup-time.txt`；
服务日志位于同一目录；端口占用时脚本退出，不终止已有服务。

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
客户端与C服务必须同步更新，使用相同的HTTP接口。
知识库升级通过新集合恢复、验证后切换，不在普通启动时自动覆盖。
本机手册建库仍作为可选维护操作，使用独立集合，可能产生Embedding费用；
操作与缓存说明见[知识库说明](docs/rag.md)。

## 使用

默认进入 Agent 模式，直接输入任务；`/help` 查看指令，`/status` 查看会话状态，`/exit` 退出。
`/whitelist`管理宿主机观察白名单，移除后命令仍可进入容器；变更始终单独确认。
配置和自然语言用法见[命令策略](docs/command-policy.md#宿主机观察白名单)。

```text
agent> 解释 Linux 文件权限
agent> 帮我在当前工作区编写一个计算两数之和的 Python 程序
agent> /details
```

| 模式 | 行为 |
|---|---|
| `/agent` | 自动选择检索或命令工具，默认模式 |
| `/chat` | 模型对话，可自主联网，不操作工作区 |
| `/rag` | 检索 Linux 知识库后回答，显示来源 |
| `/cmd` | 提出命令，由客户端判定和执行 |

交互输入支持中文编辑、左右移动，Enter发送、Shift+Enter换行；终端需支持区分这两个按键。
上下键选择本次会话最近100条输入，历史不写入磁盘。
Ctrl+U清空整行，Ctrl+C取消当前输入或任务并返回提示符；`/exit`或空行Ctrl+D退出。
提示符与回答标识使用不同颜色，`NO_COLOR`可关闭配色。
等待时显示本次任务累计耗时，回答末尾显示整秒耗时（如`1h10m34s`、`34s`），包含模型、检索和命令执行，不包含用户确认及输入追问的等待；
确认输入时暂停动态刷新，容器准备、执行、清理及模型等待期间持续刷新。重定向输出不包含动态状态或耗时附注。

命令完整显示原文与风险；通过白名单及参数校验的只读命令直接执行，其余命令默认确认。
`/permissions`切换其余命令的“逐项确认 / 自动执行”，
仅本次客户端会话有效，再次输入切回；重新启动恢复逐项确认。自动执行模式不再逐条询问，
仍保留策略拒绝、超时和隔离：只读观察在受限宿主机执行，写入及联网在容器中执行。
确认时输入`?`可先追问，必要的查证工具仍受同一权限策略约束；回答后返回原命令确认。
输入 `y/yes/是` 批准，`n/no/否` 或空行取消整个任务。容器默认联网，不注入宿主机凭证；
写入反映到真实工作区，取消或断连不回滚已完成的修改。工具中间输出默认隐藏，
`/details` 分页列出本次会话的执行摘要，默认最近一页；`/details 编号`查看完整详情，
`/details --last`查看最近一条，`/details --page 页码`翻页。具体边界见[命令执行说明](docs/command-policy.md)。

命令原文使用独立高亮；`NO_COLOR`或重定向输出时使用纯文本。
CHAT、AGENT和CMD使用DeepSeek原生联网搜索、图片搜索与网页读取，搜索过程不执行本地命令。
AGENT/CMD可在检索后提出下载命令，下载和其他文件操作仍遵守客户端权限策略。
本地业务工具为`search_linux_manual`和`run_command`；RAG仅依据man及导入文档的知识库证据回答。
CHAT每轮只发起一次API请求，原生联网的多步处理由服务商内部完成。
原生联网要求支持该能力的`deepseek-flash`接口；AGENT/CMD同时提供函数工具时使用低强度思考模式。
网络不可达或服务商拒绝访问时如实报告，不保证能获取所有网页和资源。
`.env`中的`RAGENT_MAX_MODEL_CALLS=8`控制主任务及每次确认追问各自的模型调用上限（1至16），最后一次保留给收尾。
修改后重启服务端生效；120秒服务端累计计算时限及单任务16条本地命令限制仍独立生效。

`/status`显示本地Session ID、工作目录、执行权限、C服务连接及模型统计。
Token仅统计对话模型，按本次会话累计（包含工具循环和追问，不含Embedding），上下文占用使用最近一次调用的实际输入Token。
模型信息在收到业务响应后更新；尚未收到、接口未报告用量或连接中断时明确显示未知或统计不完整。
`.env`的`RAGENT_CONTEXT_WINDOW_TOKENS`填写模型的上下文总容量，默认0表示未知；
该值仅用于状态展示，不改变模型输入限制。连接正常只表示C服务HTTP健康检查成功，不代表模型或Qdrant健康。

客户端会话内向模型分别提供最近8轮问题、回答和执行摘要；摘要会裁剪，退出后清除，不代表当前文件状态或执行授权。客户端默认等待130秒，可用 `--timeout-ms` 调整。
CHAT可联网但不操作工作区，RAG只检索知识库；实际文件操作使用`/agent`或`/cmd`。
当前日期和时间由服务端系统时钟提供，默认使用服务端时区；可在问题中明确指定其他时区。
需要单次请求时可使用 `~/.local/bin/ragent --mode rag --query '如何列出隐藏文件？'`。

## 第三方 C 依赖

首次配置 CMake 时，会从 GitHub 下载固定版本的上游归档，校验 SHA-256 后解包到构建目录的
`_deps/`。服务端部署、客户端安装和直接配置 CMake 使用同一机制。同一构建目录可复用依赖，
日常启动直接使用已有程序。

| 依赖 | 固定版本 | 用途 |
|---|---|---|
| tree-sitter | v0.25.10 | 语法解析运行时 |
| tree-sitter-bash | v0.25.1 | Bash 解析器和扫描器 |
| picohttpparser | `dd573d8fa9264c646a400e96ce9f07dea6f156e4` | 解析 HTTP 请求和响应头 |

CMake 直接编译上游生成的 Bash 解析器，无需 Node.js。下载地址和校验值见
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
