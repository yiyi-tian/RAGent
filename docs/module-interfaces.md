# RAGent 模块接口

本文描述当前网络、Agent、模型与检索接口。命令策略与执行由客户端C组件承担，工作区为客户端启动目录。
HTTP接口以[协议规范](protocol.md)为准。

## C入口与模块边界

| 模块 | 职责 |
|---|---|
| `src/client/main.c` | 命令行入口、locale与信号处理，启动客户端生命周期 |
| `src/client/options.c` | 启动参数校验与模式映射 |
| `src/client/transport.c` | Socket、HTTP收发、超时及命令提案的协议往返 |
| `src/client/session.c` | 工作区注册、命令执行续行、取消重连、执行记录所有权 |
| `src/client/whitelist.c` | 本地 `/rules` 指令、变更预览和确认 |
| `src/client/ui.c` | Readline、交互指令、回答与详情展示、颜色和累计耗时 |
| `src/server/main.c` | 命令行入口，解析配置并启动服务 |
| `src/server/config.c` | 默认配置、JSON配置和命令行参数校验 |
| `src/server/runtime.c` | 服务生命周期、连接与发送缓冲、epoll循环及完成结果投递 |

对应头文件统一放在`include/client/`和`include/server/`。
客户端完整`Client`状态只在`session.c`定义，界面只借用会话执行记录；
服务端`Server`、`Connection`及输出队列只在`runtime.c`定义。
客户端传输层通过进度回调通知界面，不直接绘制ANSI状态；提案回调交回会话处理，
避免网络层持有工作区、命令详情或Readline状态。保持现有线程模型，HTTP承载业务消息。

## C 网络与资源所有权

`Frame`是内部业务消息，包含类型、request_id、body、body_length及HTTP状态和关闭标志；
所有者通过 `frame_destroy`
释放 body。编码函数返回独立HTTP缓冲，由调用方释放。`FrameDecoder`持有累计HTTP接收缓冲，不再解析二进制帧头。

网络线程拥有 Socket、连接状态和发送缓冲，处理 accept、HTTP解码、健康检查、部分写入。
工作任务持有完整请求数据和稳定 connection_id，不借用网络缓冲，也不写客户端 Socket。
完成结果通过有界队列和 eventfd 回到网络线程；断连结果丢弃，队列满返回 SERVER_BUSY。
连接与已提交任务共同持有引用计数取消状态。连接销毁后，排队任务取出时直接释放，
运行中的 libcurl 请求通过进度回调中止；迟到结果仍按 connection_id 丢弃。

HTTP 配置在线程启动前复制，调用期间不变。C 上游 I/O 线程使用 libcurl multi 调用 Agent，
限制响应为 1 MiB，并检查 HTTP 状态、JSON 字段及错误码。返回的 Frame 仍由调用方释放。
未配置 agent_url 时使用固定响应处理器。

## 内部 HTTP 接口

Python 默认监听 `127.0.0.1:9001`，在 `uvloop` 上提供 `POST /agent` 和 `POST /tasks`。

`--workers 1..4`（环境变量 `RAGENT_AGENT_WORKERS`，默认1）设置固定HTTP工作进程数。
多进程入口通过 `forkserver` 预加载 Agent 依赖。事件循环及在线客户端由各工作进程自行创建。
各进程使用同一端口，独立持有模型客户端和异步检索连接池。全量库按需读取上下文，小集合可持有只读索引。
模型和检索并发按进程均分整组总量。全部进程开始监听后才报告就绪，任一工作进程异常退出时停止整组。
部署模板默认使用 4 个工作进程，完整参数见[并发配置](performance-concurrency.md#当前配置与运行)。

```json
{"request_id":"1","mode":"rag","query":"如何列出隐藏文件？"}
```

request_id 使用字符串避免 64 位整数精度问题；该入口mode为chat或rag；CMD/AGENT使用下文的/tasks。
成功返回 `text` 字符串、`sources` 数组和 `actions` 数组。来源形状见 HTTP协议；
actions 每项包含 `tool`、`status`、`summary`，status 为 success 或 failed。
失败返回 `code`、`message`，C 负责映射为 HTTP错误 并保留原 request_id。
内部请求可携带 timeout_ms，类型为 1 至 600000 的整数，表示扣除 C 排队后的剩余毫秒数。
Python 取其与服务总时限的较小值；未提供时使用 Python 服务总时限。该字段不改客户端公开接口。

`GET /health` 仅表示 Python HTTP 服务存活；`GET /ready` 检查当前 Qdrant 集合身份、
向量维度和上下文索引是否可用，依赖失败返回 HTTP 503，恢复后可重新就绪。
两者均不调用云端模型或 Embedding，`cloud_checked=false`，不能证明云端余额和配额可用。

非法请求使用 INVALID_REQUEST；模型限流使用 SERVER_BUSY；模型超时使用
UPSTREAM_TIMEOUT；模型连接、认证、非法响应及必需检索失败使用 UPSTREAM_UNAVAILABLE。
未预期异常使用 INTERNAL_ERROR。外部服务错误正文不直接返回客户端。

## Agent 与工具

每请求创建独立消息上下文，保存原始问题、模型实际返回的 AIMessage、工具调用 ID
及对应 ToolMessage。工具执行前校验工具名、参数和模式权限，独立调用并行执行。
工具失败保留失败摘要与成功结果，不伪造调用历史。
AGENT 调用真实手册检索时，保留用户原问题；模型提供不同查询词时追加为检索重点，
避免将具体操作缩成一个命令名；合并超过检索长度上限时仅保留原问题。
RAG 和已调用检索的 AGENT 会加入只依据证据作答的
系统提示，证据不足时要求说明缺口；提示约束不代表模型一定遵守。CHAT 不受此约束。

| 模式 | 工具策略 |
|---|---|
| CHAT | 模型原生联网，无本地函数工具 |
| RAG | 编排层强制检索后提供证据，不插入伪造的模型工具调用 |
| CMD | `run_command` 命令提案及模型原生联网 |
| AGENT | `search_linux_manual`、`run_command` 及模型原生联网 |

每请求模型调用上限由`RAGENT_MAX_MODEL_CALLS`配置，每轮最多4个工具。服务总时限默认 120 秒，可通过
`--request-timeout` 设置；无成功结果时总超时返回错误，有成功工具结果时返回未完成摘要。
达到调用限制时返回已有摘要。客户端携带会话历史，需要确认的任务按续行协议传递状态。

## 模型与检索

`--model mock|deepseek` 选择模型，默认 mock。DeepSeek 适配器使用 LangChain
ChatOpenAI。工具决策轮先收集结果，协商后逐段输出最终正文，定稿调用计入原有上限。
原生联网与函数工具并用时启用低强度思考。模型请求不自动重试。
在线检索使用 aiohttp 连接池，模型与检索并发见[配置表](performance-concurrency.md#当前配置与运行)。
服务退出时关闭连接池；离线入库继续使用同步 HTTP。
环境变量见 `.env.example`；启动时由 shell 导出。配置缺失或非法时启动失败。
空回答、非法工具参数与输出截断形成明确错误。

`--retrieval mock|qdrant` 选择检索，默认 mock。在线适配器调用
`rag.async_search.AsyncSearch`，异步请求 Embedding 与 Qdrant。来源仅投影为协议字段，不泄露内部路径。
检索片段按任务分配稳定引用编号，终态只返回正文引用的有效来源。
默认 `linux_manual_en_v1 + context` 在启动时校验完整同步状态，一次查询Embedding后，分别
查询段落和条目两种粒度各前 20 条，通过原文位置关联并融合排名，再补齐语境返回最多
5 条。chunk_id 为锚点，text 可包含同源相关块，score 为排名融合相关性分数。
全量英文库按命中块关联最多读取两层上下文，不预载全部正文；已有小集合仍支持只读内存索引。
单粒度集合的context策略仍使用余弦分数。更新集合后需重启Python服务；
vector策略不加载索引，直接执行单路向量检索。HTTP和在线检索返回字段不变。
空结果提供未找到资料的说明。在线 HTTP 请求使用剩余时限，任务取消时释放连接和检索名额。

离线入库不使用 LangChain，不参与在线请求处理，负责抽取、分块、来源元数据和向量写入。
集合一致性、重复导入和快照操作见[知识库说明](rag.md)。

## 配置与请求时限

`config/agent.json` 配置网络、上游槽位和 Python HTTP 地址，agent_timeout_ms 为 125 秒，包含入队后的等待和 HTTP 执行。
模型和检索由 Python 启动参数选择。客户端等待默认 130 秒，可用 `--timeout-ms` 调整。
模型单次超时与 Token 上限由环境提供。不带配置文件启动 C 服务时使用固定响应。

命令边界见[命令执行](command-policy.md)，不提升宿主机权限。
自动写操作必须限制在隔离工作区，隔离不可用时禁用，不向 Agent 暴露 Docker 管理套接字。

排队过期任务在工作线程取出时返回 UPSTREAM_TIMEOUT，不再发起后端调用。
C HTTP 使用剩余时限，Python 模型信号量等待与工具循环均计入 Python 请求时限。
完成队列与 Socket 发送仍受原有容量边界约束；此预算不承诺响应一定送达。
HTTP 调用方断开会取消 Python 请求。已提交云端的调用可能仍产生用量，取消不保证
撤销远端执行；写工具需单独落实取消与回收语义。

CLI在线服务持有的模型客户端、检索连接池与执行器在应用退出时关闭；模型初始化失败时回收已创建的检索器。
通过 `create_app` 注入的共享资源由调用者管理，应用不自动关闭。模型异步客户端关闭失败时，
仍释放同步客户端并保留原异常。

## 可暂停的命令任务

`POST /tasks`承载CMD和AGENT。初次请求包含query、mode和workspace；恢复请求包含
C网络线程保存的task_state与按原tool_call ID排序的results。Python工作进程不持有待确认会话。
模型调用保持实际AIMessage和ToolMessage，调用上限由RAGENT_MAX_MODEL_CALLS配置；
每轮至多4工具，最后一次调用只用于收尾，按序执行命令。

Python返回 `kind=command_proposal`、commands和私有state。C网络线程保存state，
删除其公开副本，生成一次性continuation。客户端只收到命令，不收到模型历史。
结果继续使用原request_id；跨连接、重复及错误continuation均拒绝。
等待确认最多15分钟，期间不占用C业务线程，也没有进行中的Python Agent上游请求。
客户端HTTP长连接继续保留，工作区与续行令牌绑定该连接；同连接只允许一个命令任务。
确认到期后释放任务状态，下一次心跳或续行返回HTTP 410，不主动推送响应。
最多64个保留状态的续行任务，每个私有状态512 KiB；计算和排队累计预算120秒，确认等待另计。

本地C接口 `command_policy`解析完整命令；`local_command`固定工作区描述符、根据本地会话权限决定是否读取TTY授权，
再调用只读观察器或容器管理器。观察器接收fd3，按命令区分目录列举与操作数正文授权，
避免元数据命令全量扫描工作区；容器挂载后核对工作区设备号与inode。
命令结果包含status、effect、exit_code及cleanup_failed；execution标识执行生命周期，effect标识变更确定性；正常非零退出可交回模型分析，
中断或清理失败停止自动续行，不得声称回滚。`run_command(command, cwd=".")`只提出命令，不接收批准或凭证。
`container_command` 接收固定的执行截止时间。普通容器使用桥接网络，精确放行使用无网络容器。
`local_command`通过借用结果的回调交付原始输出；客户端按记录复制输出，每条最多64 KiB，会话内保留，
不在执行函数内直接打印。`/details`仅访问本地缓存。
命令执行前展示原文与风险。`/permissions` 只切换普通容器命令的会话确认方式。
精确放行以解析后的参数直接执行。其他容器调用使用原始命令字符串。
最终回答使用同一任务的模型续行，不新增判断或润色调用。
HTTP消息与续行流程见[协议](protocol.md)。


确认前追问通过`LocalQuestion`回调交回会话层；执行器不连接模型或网络服务。
会话层用同一连接与任务ID发送COMMAND_QUESTION，独立保存当前本地命令。
C任务桥保存父状态并持有新的查证状态，等待时不占业务工作线程；结束后恢复父令牌，
Python只在独立上下文解释与查证，不向未完成的主工具调用历史中插入伪造结果。

客户端保留最多8组会话摘要，通过history可选字段传给在线Agent；C协议层和Python入口均校验角色及字节上限。
确认期间revise_task只产生替换控制结果，C桥撤销旧令牌，客户端退出旧确认栈后再处理新提案。

native_web模块保留DeepSeek原生联网记录与引用；模型适配器在请求中声明服务端工具，
将server_tool_calls、reasoning_content和annotations保留到AIMessage.additional_kwargs。
函数工具与原生工具分开处理，服务端联网记录不伪装成客户端ToolMessage。
limits模块统一读取RAGENT_MAX_MODEL_CALLS，新任务保存上限，续行和修改任务沿用快照，最后一次不提供工具。

## 会话状态与模型用量

客户端status模块持有本地Session ID和累计统计，会话模块逐个消费提案、终态及追问响应，
避免替换提案在延迟交付时重复计数。Ctrl+C重连保留Session ID与已知用量，但标记可能缺失的统计。
/status使用GET /health连接检查，输出当前权限和工作目录，不额外调用模型。

Python `/health`通过`model_info`提供模型名和配置容量，不调用云服务。
C服务启动时读取并缓存，会话就绪响应（`kind=session_ready`）和
`GET /health`响应（`kind=health`）附带配置，客户端据此初始化状态。
Python telemetry模块以ContextVar隔离每次HTTP处理，TrackedModel包裹所有模式和追问的模型调用。
使用AIMessage.usage_metadata的真实计数，缺失或失败明确标记；不按字符数估算Token。
响应以可选telemetry传回C服务，C服务透传；追问错误转换时保留该字段。
DeepSeekModel读取RAGENT_CONTEXT_WINDOW_TOKENS（0为未知），仅用于显示窗口占用，不施加输入限制。

## 模式能力与时间上下文

prompts模块按当前请求模式说明能力，历史中的工具描述不改变当前工具集合。
CHAT只使用模型原生联网，不提供工作区工具；RAG只检索知识库；越权工具调用直接返回切换/agent或/cmd的指引，不执行或伪造工具结果。
AGENT/CMD的命令仍由客户端中介执行，模型文字和JSON不构成执行事实或授权。

history模块将普通回答保留为AIMessage，将有界的执行与追问摘要单独作为历史资料传入。
不将内部execution/answer包装当成历史回答示例；用户明确要求JSON时仍按要求输出JSON。

DeepSeekModel在实际发出每次模型请求时追加服务端当前时间、星期和UTC偏移，
包括工具续行和确认追问；时间不写入跨请求历史，不额外调用模型或联网工具。
默认按服务端时区解释今天和现在；用户指定其他时区时换算，不假定服务端与客户端时区相同。

普通历史回答可带web_context（至多32 KiB），保留原生联网签名和必要的原始回答。
RAG只保留普通对话摘要，不恢复历史网页内容或原生联网记录，继续只依据知识库证据回答。
模型适配器将server_tool_calls与reasoning_content原样带回接口，引用只在用户回答中整理展示；
任务与历史中不裁剪签名，不将私有思考或联网记录直接打印给用户。
原生联网用量可能覆盖多步推理，此时计费Token继续累计，上下文占用标记未知。

## PDF/Markdown文档库

同机客户端的 `/docs` 管理服务所用的非默认文档库，保留稳定文档编号。
`ragent-documents import` 提供目录镜像同步。两种入口均复用向量缓存并原子发布，
操作步骤和限制见[知识库文档](rag.md)。

异步检索器可同时查询手册与文档存储，查询向量共享，默认每库最多5条证据；
保留man内部排序，不直接比较两库分数。新别名尚不存在时仅返回man；已存在库的故障须上报。
工具名仍为search_linux_manual，sources保持source/chunk_id/text/score，source带页码或标题及行范围，
来源字段沿用现有结构。文档仅作为证据，不能改变模式、工具权限或执行授权。

## 命令规则配置与管理

C 层从用户的 `rules.yaml` 加载规则，对完整命令分析风险。
策略结果包括 `level`、`environment`、`host_readonly_allowed`、`risks`、`programs` 和
`denial_reason`。`force_confirmation` 表示须逐次确认，`direct_argv` 表示可直接在无网络容器
中执行的静态调用。客户端在执行前复核配置版本，观察器在进入 Landlock 前加载并使用本地快照。

Python 根据协商能力提供 `manage_whitelist`。直接指令和自然语言提案均由客户端核对并从 TTY
确认，随后在配置锁内比较快照并原子发布。结果回填原始 ToolMessage。
配置格式见[命令策略](command-policy.md#宿主机观察白名单)，
协商及结果格式见[协议](protocol.md#白名单管理控制)。
