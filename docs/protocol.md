# RAGent HTTP 协议

客户端与C服务使用HTTP/1.1长连接和UTF-8 JSON，同时支持HTTP/1.0。客户端与服务端须同步升级。
本接口不提供认证、TLS、自动重试或跨连接任务恢复，适用于受控实验网络。
Python Agent内部HTTP接口见[模块接口](module-interfaces.md)。

## 接口

| 方法与路径 | 内部业务消息 | 作用 |
|---|---|---|
| GET /health | PING / PONG | C服务存活与缓存模型配置 |
| POST /v1/session | SESSION_OPEN / SESSION_READY | 工作区登记与能力协商 |
| POST /v1/chat | CHAT_REQUEST | 无本地工具对话 |
| POST /v1/rag | RAG_REQUEST | 知识库问答 |
| POST /v1/cmd | CMD_REQUEST | 命令任务 |
| POST /v1/agent | AGENT_REQUEST | 默认综合模式 |
| POST /v1/tasks/{id}/results | COMMAND_RESULT | 执行结果与任务续行 |
| POST /v1/tasks/{id}/question | COMMAND_QUESTION | 确认前追问、查证与修改方案 |
| POST /v1/tasks/{id}/heartbeat | TASK_HEARTBEAT / TASK_STATUS | 校验任务与续期 |
| POST /v1/tasks/{id}/cancel | TASK_CANCEL | 取消整个任务 |

表中的大写名称仅供实现描述，不作为数字类型在线上传输。请求由路由决定模式。
可选头部`Ragent-Request-Id`为正十进制64位整数；未提供时服务端按连接递增分配。
官方客户端提供该头部，新请求ID递增，续行使用原任务ID，路径与头部必须一致。
会话和工作区绑定连接；续行还须携带当前一次性continuation令牌，不允许跨连接使用。

```bash
curl -H 'Content-Type: application/json' \
  -d '{"query":"什么是epoll？"}' http://127.0.0.1:9000/v1/chat
```

所有响应为JSON对象，保留业务字段，并包含字符串`request_id`与`kind`。
kind取值为response、error、command_proposal、whitelist_proposal、question_response、session_ready、task_status、health。
命令提案与正常业务结果使用HTTP 200，具体执行是否成功由结果字段表达。
错误在报文ID尚不可识别时使用request_id字符串"0"。

```json
{"request_id":"1","kind":"response","text":"回答正文","sources":[]}
```

下文业务示例省略上述两个信封字段。

## 流式回答

RAGent 客户端接收单条 JSON 响应，在交互终端逐段显示已收到的完整正文。
其他调用方可在四种模式请求及工具结果续行中发送
`Accept: application/x-ndjson` 协商流式响应。固定响应和未启用流式的模型返回单条 JSON。
需要确认的命令提案和确认前追问继续使用原有 JSON 交互。

开始生成正文后，C 服务返回 HTTP 200、`Content-Type: application/x-ndjson`
和 `Transfer-Encoding: chunked`。每个分块包含一条以换行结尾的 JSON 记录。
正文增量包含 `kind: "text_delta"`、`request_id` 和 `delta`，终态仍采用原有的
`response` 或 `error` 对象。终态之后发送 HTTP 结束分块。流开始后的业务错误由终态
`error` 表示。终态正文仍完整返回，用于记录历史和用量，客户端只显示一次。

C 到 Python 使用相同的媒体类型。多节点部署的 HAProxy 转发这个内部连接，
C 服务使用 libcurl 处理 HTTP 分块，并按换行区分上游记录。

## HTTP边界与错误

POST必须提供Content-Length及application/json，可声明UTF-8 charset；GET /health不接受消息体。
头部最多16 KiB、64项，消息体最多1 MiB，响应信封也计入上限。长度以UTF-8字节计算。
使用 picohttpparser 增量解析 HTTP 头。请求和普通 JSON 响应使用固定长度消息体。
仅协商后的流式响应使用 chunked，消息体不压缩。
重复或冲突Content-Length、同时出现Transfer-Encoding与Content-Length等歧义报文拒绝并关闭连接。
不支持Expect请求头。HTTP/1.1必须提供唯一非空Host。

| HTTP状态 | 语义 |
|---|---|
| 400 | INVALID_REQUEST、非法JSON、字段或请求ID |
| 404 / 405 | 未知接口 / 方法错误（附Allow） |
| 408 | 请求头10秒或消息体30秒接收超时 |
| 409 | 续行状态、令牌或连接冲突 |
| 410 | 授权等待过期，UPSTREAM_TIMEOUT |
| 411 / 413 / 431 | 缺Content-Length / 消息体超限 / 头部超限 |
| 415 / 417 / 501 | 不支持媒体类型或压缩 / Expect / Transfer-Encoding |
| 503 | SERVER_BUSY，任务队列满、排队超时或上游限流 |
| 502 / 504 / 500 | UPSTREAM_UNAVAILABLE / UPSTREAM_TIMEOUT / INTERNAL_ERROR |

JSON及业务字段错误在边界可信时可继续使用连接；HTTP报文错误返回错误后关闭。
固定长度响应包含 Content-Length、Content-Type、Cache-Control: no-store 和 Connection。
HTTP/1.1默认keep-alive，HTTP/1.0默认close，遵守Connection设置。
同一连接顺序处理请求，前一响应发送完成后再处理下一请求，缓冲与队列保持有界。
接收超时仅约束正在组装的报文，不限制交互空闲时间、模型计算或用户确认等待。
标准部署使用 64 条任务队列和 3 秒排队预算，超出时返回 `503 / SERVER_BUSY`。

## 业务字段

### 业务请求

CHAT_REQUEST、RAG_REQUEST、CMD_REQUEST、AGENT_REQUEST共用：

```json
{
  "query":"什么是 epoll？"
}
```

query必须是非空白字符串；判空白至少覆盖空格、制表符、回车和换行。判空不代表修改原始query。可带`history`会话摘要，不传用户身份或模型参数。
`history`最多16项，按user、assistant交替成对排列；每项为role、content，content至多2048 UTF-8字节，
不得含NUL。只接受这两种角色，不接受系统消息、工具调用或授权令牌；历史只供理解上下文。
user项可带followups数组（最近4项，每项至多512字节）；assistant项可带execution数组（至多4项）。
execution每项包含command（至多256字节）、status（success/failed/cancelled）、
effect（none/committed/unknown）、execution（completed/interrupted/not_started），
以及可选exit_code（null或-1至255的整数）。这些摘要只来自客户端本地记录，不从模型回答提取。
content只保存该轮问题或回答正文，分别按UTF-8边界裁剪；不将回答与执行数组打包成一个JSON字符串。
Python将补充资料单独标记为历史数据，不把它变成AI回答、SystemMessage或ToolMessage。
历史字段均可选，客户端与Python服务保持一致。
assistant历史项与成功业务响应可带web_context对象，总编码至多32 KiB，包含content字符串、
非空server_tool_calls对象数组，以及可选reasoning_content字符串、annotations数组。
这些是服务商原生联网的私有续行数据，不是本地工具结果、权限或要显示的摘要。
签名必须完整保留；超限不保留该对象，普通回答和引用仍可使用。C与Python均校验容量和形状。



### 成功响应

RESPONSE统一包含text字符串和sources数组：

```json
{
  "text":"epoll 是 Linux 提供的 I/O 事件通知机制。",
  "sources":[]
}
```

CHAT、CMD 及固定响应的 sources 为空。RAG 和执行检索的 AGENT 按正文首次引用顺序
返回有效的检索来源，同一片段只返回一次。正文没有引用时，sources 为空。

```json
{
  "text": "ls -a 可以显示隐藏文件。[证据1]",
  "sources": [
    {
      "source": "ls(1)",
      "chunk_id": "chunk-12",
      "text": "-a, --all: do not ignore entries starting with .",
      "score": 0.86
    }
  ]
}
```

source、chunk_id、text均为字符串，score为有限JSON数值，表示检索相关性，不解释为概率。source使用可展示的文档标识，不暴露服务器私有绝对路径。

PDF/Markdown来源继续使用上述sources结构；source可为带相对路径和定位信息的字符串，
例如`guide.pdf，第3页`、`guide.md，安装 > 依赖，行12–28`。联合检索默认每库最多5条、共最多10条；
score为对应来源检索器的分数，两个来源的数值不可直接比较，数组不表示全局相似度排序。

在线 Agent 成功响应包含 `actions` 数组，每项含 `tool`、`status`、`summary`
字符串；status 为 success 或 failed。固定响应可省略 actions。摘要描述实际成功或失败的
工具调用；模拟诊断明确标注模拟性质。模型内部消息不通过HTTP返回。
达到调用限制或总时限时，部分响应须明确未完成状态，不能将工具失败伪报为成功。

编码后的响应也必须满足1 MiB限制。不能截断已编码JSON；结果过大且业务层未预先限制时，返回小体积INTERNAL_ERROR。CMD输出超限使用专用错误码。

### 可选模型统计

Python业务响应、命令提案及追问响应可携带`telemetry`；不携带私有模型消息或密钥：

```json
{"telemetry":{"model":"模型名称","context_window_tokens":0,"calls":1,
"input_tokens":1240,"output_tokens":856,"complete":true,"last_input_tokens":1240}}
```

各Token计数与calls为非负整数；context_window_tokens为0表示未配置窗口。
统计只覆盖当前一次HTTP处理，不是整个任务的重复累计快照。客户端对每个响应只累加一次，
包含工具循环、追问和重新规划；取消响应中calls=0不重复计算之前的调用。
complete=false表示至少一次调用未报告有效用量，已知计数仍保留，不能视为完整账单。
last_input_tokens为最近一次模型调用的实际输入Token；未知时为null，零调用响应不覆盖上一值。
失败或断连可能无法回传用量，客户端须显示不完整；缺少该可选字段的旧服务仍可正常对话。

/status使用GET /health，不调用模型、检索或其他依赖。会话ID由客户端生成，仅用于显示，
不构成授权标识；工作目录和执行权限来自本地，模型名称与窗口来自最近收到的业务统计。
上下文百分比为最近输入Token/已配置窗口，不是会话累计消耗，窗口配置不构成输入裁剪策略。
会话就绪和健康响应可携带`model_info`，模型名和容量来自C服务启动时读取的Python `/health`。
初始化成功且尚无调用时显示0%；容量为0显示“未配置”。配置元数据不增加Token消耗，
不覆盖已有调用的占用统计。此扩展字段可选，Python不可达时仍可提供HTTP服务。

### 错误响应

ERROR统一为：

```json
{
  "code":"SERVER_BUSY",
  "message":"任务队列已满，请稍后重试。"
}
```

code用于程序判断，message用于展示，不应解析message文字；message不能包含密钥、私有堆栈或未经限制的外部服务输出。

| code | 含义 |
|---|---|
| INVALID_REQUEST | JSON、必填字段或字段类型非法 |
| SERVER_BUSY | 有界容量已满，请求未接纳 |
| UPSTREAM_UNAVAILABLE | 外部服务不可连接或返回失败 |
| UPSTREAM_TIMEOUT | 外部服务调用超时 |
| COMMAND_NOT_ALLOWED | 操作或参数不在白名单内 |
| COMMAND_TIMEOUT | 命令执行超时 |
| COMMAND_OUTPUT_LIMIT | 命令输出超限 |
| COMMAND_FAILED | 命令启动失败或非零状态退出 |
| INTERNAL_ERROR | Agent内部处理失败 |

各阶段仅实现已接入能力对应的错误码。错误与成功响应均回显原请求request_id。

## 健康检查与生命周期

`GET /health`由C网络线程直接响应，不进入工作队列，不调用模型、检索或其他依赖。
可附带model_info，内容来自C启动时读取的Python /health，配置读取最长等待2秒；
失败记录警告但不阻止C服务启动。/status使用此接口，不能据此判断所有依赖健康。

每个连接一次仅处理一个HTTP请求；一个逻辑命令任务可经历多次请求与响应。
授权等待15分钟过期后立即释放任务状态，等下一次心跳或续行返回410，不主动推送报文。
断连取消排队和正在调用上游的任务，迟到结果按连接唯一标识丢弃；已完成的本地写入不回滚。
等待超时后客户端关闭连接，报告结果未知，不自动重试，不将request_id视为幂等保证。
客户端应保持双向连接直到完成响应，不支持发送侧半关闭。

## 命令提案与续行

客户端先发送SESSION_OPEN：`{"name":"my-project","revisions":true}`，服务端返回SESSION_READY。
名称仅用于显示，不是远程可选择的宿主机路径。CMD/AGENT初始请求仍为query对象。
COMMAND_PROPOSAL与初始请求使用相同request_id，例如：

```json
{"commands":[{"id":"call-1","command":"ls -a","cwd":"."}],"continuation":"32位十六进制令牌"}
```

commands为1至4项；id非空且至多128字节，command非空且至多16384字节，cwd为至多512字节的
工作区相对目录。每轮id不重复。服务端不发送私有模型历史、凭证或信任客户端提交的task_state。
客户端独立验证整个提案，重新分级，必要时从本地TTY确认；执行结果按令牌仅提交一次。

命令提案只包含id、command、cwd；网络和凭证不设提案字段或授权消息。
普通容器命令默认联网并要求本地确认。符合本地规则的只读观察及精确放行免确认，
精确放行使用无网络容器。危险规则强制确认，禁止规则直接拦截。
`/permissions` 只切换本会话普通容器命令的确认方式，该设置不通过协议传输。
客户端和Python服务须同步更新，使工具定义与本地执行策略一致。

完成后COMMAND_RESULT携带同一continuation及按提案顺序的results；每项含id、status
（success/failed/cancelled）、text（最多64 KiB）、effect（none/committed/unknown）。
结果可带`execution`（completed/interrupted/not_started）、signal、output_truncated。
execution描述受控执行是否正常结束，effect描述文件变更是否已知，两者不可混用。
正常结束但非零退出保留事实并交回模型分析；当前批次剩余命令不执行，模型可另提新命令并重新确认。
中断、超时、输出超限或清理失败停止自动续行；旧客户端未提供execution且effect=unknown时仍停止。
下一轮使用新令牌，主任务模型调用上限由RAGENT_MAX_MODEL_CALLS配置，包含一次收尾。

TASK_CANCEL带continuation及已完成的结果前缀，立即结束整个任务，不再调用模型。
TASK_HEARTBEAT带continuation，服务端返回TASK_STATUS；令牌仍有效且刷新等待期限，任务取消后active为false。
令牌绑定连接、任务和轮次；重复结果、旧令牌及跨连接令牌返回INVALID_REQUEST。
确认等待15分钟过期后释放任务，下一次心跳或续行返回410及UPSTREAM_TIMEOUT，客户端不得继续执行。
断连释放私有状态并取消本机执行；已经完成的写入保留，不跨连接续行。


### 确认前追问

SESSION_READY提供可选`questions: true`能力字段；未声明时客户端不显示追问入口。
客户端在SESSION_OPEN以`revisions: true`声明可处理提案替换，服务端回显；未声明时不提供修改任务工具。

COMMAND_QUESTION使用当前任务ID，示例：

```json
{"continuation":"当前令牌","command_id":"call-1","question":"这个命令会覆盖文件吗？"}
```

question非空，最多8192字节；command_id必须属于当前pending提案。可带`policy`对象，
其中level为1至3的整数、risks为数组，仅供模型解释风险，不构成授权。
服务端保存原提案和令牌，追问使用独立模型上下文，可检索手册及提出查证命令。
查证仍返回COMMAND_PROPOSAL，并使用新的续行令牌；原令牌在查证期间不能提交结果。
查证命令复用客户端策略：只读观察直接执行，其余按会话权限确认；辅助操作完成不批准原命令。
同一提案中若已有前序命令执行，COMMAND_QUESTION可带`completed`结果前缀，必须与目标前的命令ID顺序一致，
使模型获知已有实际变更；该前缀不授权当前或后续命令。
执行观测摘要在私有状态内跨追问与重新规划保留，命令和输出各最多1024字节并标明截断，不发给客户端作为授权。

追问结束返回QUESTION_RESPONSE，包含text、sources、actions、status及恢复后的原continuation；
私有状态和追问历史不发给客户端。普通上游错误返回status=failed，可继续原确认；
累计计算预算耗尽、上下文超限或断连则结束任务，不执行原命令。
拒绝任一查证命令会标记整任务取消，父任务只允许继续取消，不再接受执行结果或新的追问。
客户端逐层取消至主任务结束，已经完成的辅助修改保留并进入操作摘要。

主任务与每次追问使用任务建立时的RAGENT_MAX_MODEL_CALLS上限（默认8，1至16），
最后一次只允许生成总结，不再执行新工具；共享原任务120秒服务端累计计算与排队预算。
最多4层追问，所有保留状态合计仍不得超过512 KiB；追问历史只保留最近8组问答。
客户端每个任务至多接收16条命令；本地执行记录跨任务保留至会话结束。
原确认的本地等待时限不因追问重置。

### 确认期间修改任务

用户明确修改目标或方案时，Python使用独立的revise_task控制调用重新规划；不得与执行工具并行调用。
C桥清除原提案及所有父追问状态，使旧continuation失效；保留已有操作事实与剩余计算预算。
新COMMAND_PROPOSAL带`replaces_pending: true`和新令牌，客户端先退出旧确认栈再展示并确认新命令。
若修改后无需操作，则返回带同一标志的RESPONSE。原提案不能恢复，已完成的写入不回滚。
该扩展需客户端、C服务和Python Agent同步更新；未协商revisions的客户端保留取消后重新提问的行为。

## 白名单管理控制

SESSION_OPEN可携带`whitelist_management: true`，SESSION_READY回显该能力。
未声明能力的连接不提供管理工具，也不接收管理提案；本地直接`/rules`管理不依赖服务端支持。
公开业务工具仍为检索和命令执行，manage_whitelist为独立内部控制，不解释为Shell命令。

支持能力的CMD/AGENT请求可带`intent: "whitelist_management"`，对应`/rules 自然语言`，
该任务只允许管理控制，客户端也拒绝其中的Shell提案。普通AGENT/CMD对话可调用管理控制；
CHAT/RAG不因此获得本地操作权限，用户仍可使用显式的本地`/rules`入口。

管理提案使用独立的`kind=whitelist_proposal`，例如：

```json
{"kind":"whitelist_proposal","request_id":"2",
 "management":{"id":"call-1","request":{"action":"update","remove":["git"]}},
 "continuation":"32位十六进制令牌"}
```

管理请求中的 `action` 可取 `show`、`update`、`reset`、`rule_add` 或 `rule_remove`。
`show` 可附带 `group`。兼容的 `update` 使用 `add` 和 `remove` 名称数组，
每个数组最多 11 项，仅用于内置观察程序。
`rule_add` 和 `rule_remove` 使用 `group` 和 `entry`，前者为 YAML 分类名称，后者为
程序名或完整参数数组。有效规则和安全范围由客户端校验，授权来自本地确认。
管理须单独提出，不与Shell或其他工具混在同一轮。管理确认不提供追问入口，拒绝结束整个任务。

通过原任务的results接口回传单项结果，id与提案一致，scope固定为client_configuration，
包含status、effect和text；status为success/failed/cancelled，effect为none/committed/unknown。
show不写入、不询问；实际变更始终本地确认。取消复用cancel接口；非交互输入不能批准变更。
配置变更与工作区写入分别记录，不能声称修改了工作区文件。
复用连接绑定、一次性令牌、计算预算、15分钟确认时限及私有状态容量限制。
模型或服务端提供的等级、路径和批准值不能改变本地授权。
