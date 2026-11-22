# RAGent TCP协议规范 v2

状态：TCP v2（客户端与服务端须同时升级），支持 CHAT、RAG、CMD、AGENT 请求、成功与错误响应以及 PING/PONG。

## 1. 范围与原则

客户端和Agent使用TCP长连接，采用固定二进制消息头和UTF-8 JSON消息体。TCP是字节流，一次读取不等于一条消息；接收端必须处理半包、粘包，发送端必须处理部分写入。

本文仅规定客户端与Agent之间的TCP应用协议。Agent与大模型、Embedding及Qdrant之间使用各自的HTTP/JSON服务接口，不复用此TCP帧。

消息头确定边界、类型和请求标识，JSON表达业务数据。客户端默认将普通输入作为AGENT_REQUEST发送；CHAT、RAG、CMD是显式单一模式。模式只影响当前请求类型和可用工具，不保存为连接状态。

本版包含命令任务暂停与取消，不包含身份认证、TLS、流式输出、断线续传和自动重试，部署于受控课程实验网络。

## 2. 消息头与帧边界

```text
固定20字节消息头 | body_length字节JSON消息体
```

| 偏移 | 字段 | 无符号整数宽度 | 约定 |
|---|---|---|---|
| 0 | magic | 32位 | 0x52414754，ASCII为RAGT |
| 4 | version | 16位 | 2 |
| 6 | message_type | 16位 | 见消息类型表 |
| 8 | body_length | 32位 | JSON编码后的字节数 |
| 12 | request_id | 64位 | 请求标识，响应原样返回 |

所有整数使用大端序（网络字节序），包括64位request_id。按偏移逐字段编码和解码，不直接收发C结构体内存，也不以sizeof结构体计算线上头长度。

消息体最多1 MiB，即1,048,576字节；限制对两个方向均有效。收到完整头后先校验magic、version和长度，再等待或分配消息体。长度为0时消息边界有效，但消息体不是合法JSON对象，按INVALID_REQUEST处理。

### 编码样例

CHAT_REQUEST、request_id=1、消息体为无换行的`{"query":"hello"}`，消息体长度为17字节，其头部应为：

```text
52 41 47 54  00 02  00 01  00 00 00 11  00 00 00 00 00 00 00 01
```

头部后紧接17字节消息体，不添加分隔符、NUL或额外换行。JSON内部空白合法，但实际发送的空白也必须计入body_length。中文按UTF-8字节数计算，不能使用字符数。

## 3. 消息类型与JSON约定

| 类型 | 编号 | 方向 | 含义 |
|---|---|---|---|
| CHAT_REQUEST | 1 | 客户端→Agent | 普通对话 |
| RAG_REQUEST | 2 | 客户端→Agent | 本地知识库问答 |
| CMD_REQUEST | 3 | 客户端→Agent | 受控操作 |
| AGENT_REQUEST | 4 | 客户端→Agent | 默认Agent模式，可组合本次允许的工具 |
| COMMAND_RESULT | 5 | 客户端→Agent | 原任务命令结果及一次性续行令牌 |
| TASK_CANCEL | 6 | 客户端→Agent | 用户拒绝，结束整个任务 |
| SESSION_OPEN | 7 | 客户端→Agent | 登记客户端工作区显示名称 |
| TASK_HEARTBEAT | 8 | 客户端→Agent | 执行前验证任务仍有效 |
| COMMAND_QUESTION | 9 | 客户端→Agent | 对当前待确认命令追问，不授权执行 |
| COMMAND_PROPOSAL | 102 | Agent→客户端 | commands及continuation，等待本地执行 |
| SESSION_READY | 103 | Agent→客户端 | 工作区登记成功 |
| TASK_STATUS | 104 | Agent→客户端 | 心跳响应active，取消后为false |
| QUESTION_RESPONSE | 105 | Agent→客户端 | 追问结束，恢复原提案的确认令牌 |
| RESPONSE | 100 | Agent→客户端 | 业务成功 |
| ERROR | 101 | Agent→客户端 | 请求失败 |
| PING | 200 | 客户端→Agent | 网络存活检查 |
| PONG | 201 | Agent→客户端 | PING响应 |

消息体必须是合法UTF-8 JSON对象，不包含BOM或尾随非空白数据。业务类型只由头部决定，不在JSON中重复放type。字段类型必须准确，不将数字自动转换为字符串。未知字段忽略；改变字段含义或新增必填字段属于不兼容修改，需要升级版本。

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
新增字段可选，TCP版本不变；完整分离历史需要客户端与Python服务同时更新。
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

CHAT、CMD 及固定响应的 sources 为空。RAG 和执行检索的 AGENT 返回来源，形状如下：

```json
{
  "text": "ls -a 可以显示隐藏文件。",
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

在线 Agent 成功响应包含 `actions` 数组，每项含 `tool`、`status`、`summary`
字符串；status 为 success 或 failed。固定响应可省略 actions。摘要描述实际成功或失败的
工具调用；模拟诊断明确标注模拟性质。模型内部消息不通过 TCP 返回。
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

/status继续发送PING，不调用模型、检索或其他依赖。会话ID由客户端生成，仅用于显示，
不构成授权标识；工作目录和执行权限来自本地，模型名称与窗口来自最近收到的业务统计。
上下文百分比为最近输入Token/已配置窗口，不是会话累计消耗，窗口配置不构成输入裁剪策略。
SESSION_READY和PONG可携带`model_info`，模型名和容量来自C服务启动时读取的Python `/health`。
初始化成功且尚无调用时显示0%；容量为0显示“未配置”。配置元数据不增加Token消耗，
不覆盖已有调用的占用统计。此扩展字段可选，旧客户端可忽略；Python不可达时仍可提供TCP服务。
TCP版本与原消息类型保持不变，旧客户端可忽略该字段；升级客户端与Python服务后可显示统计。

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
| UNSUPPORTED_MESSAGE_TYPE | 消息类型未知或方向不合法 |
| SERVER_BUSY | 有界容量已满，请求未接纳 |
| UPSTREAM_UNAVAILABLE | 外部服务不可连接或返回失败 |
| UPSTREAM_TIMEOUT | 外部服务调用超时 |
| COMMAND_NOT_ALLOWED | 操作或参数不在白名单内 |
| COMMAND_TIMEOUT | 命令执行超时 |
| COMMAND_OUTPUT_LIMIT | 命令输出超限 |
| COMMAND_FAILED | 命令启动失败或非零状态退出 |
| INTERNAL_ERROR | Agent内部处理失败 |

各阶段仅实现已接入能力对应的错误码。错误与成功响应均回显原请求request_id。

### PING/PONG

PING消息体为`{}`。PONG可附带可选`model_info`对象，例如
`{"model_info":{"model":"deepseek-flash","context_window_tokens":1048576}}`。
SESSION_READY也可携带同一字段，旧客户端忽略该字段。C服务在线程启动前读取Python
`/health`的模型配置并缓存，最长等待2秒；失败只记录警告，不阻止网络服务启动。
配置读取不调用模型，也不计入Token消耗；Python配置变更后需重启C服务刷新缓存。
首次调用前上下文占用为0%，容量为0时显示“未配置”；配置不可用时保留未知状态。
PING由网络线程直接处理，不进入业务任务队列；PONG回显request_id。PONG只表示Agent网络循环能响应，不代表RAG、Qdrant或LLM健康。

`/status`显示本地会话与最近业务统计，并使用PING检查服务连接，不检查模型、检索等依赖健康；不能把PONG当成所有服务健康，也不能将本地模式切换发送成业务请求。

## 4. 请求生命周期

新请求的request_id从1开始，在同一连接中随请求（包括PING）递增且不复用；命令结果、取消、追问和任务心跳使用原任务ID及当前continuation。重连可从1重新开始。服务器遇到0或不递增的ID时关闭连接并记录协议错误，避免重复ID产生歧义。64位ID耗尽前客户端应重建连接。

同一连接允许多个在途请求，响应不保证请求顺序。客户端通过request_id匹配；CLI一次仅发送并等待一个逻辑任务。客户端收到无对应在途请求的响应或非法服务端帧时，将连接视为异常并关闭。

对合法请求，服务器生成一个终态结果：业务请求为RESPONSE或ERROR，PING为PONG或请求校验错误。连接可用时尝试发送；断开或发送失败后不保证送达，不跨连接补发。消息格式错误且边界可信时返回ERROR；无法信任消息头时直接关闭。

客户端默认不自动重试。等待超时不代表服务端已经停止；尤其不能据此重发CMD。request_id用于匹配，不提供业务去重或恰好一次执行保证。客户端响应等待超时后关闭连接，并报告结果未知。

## 5. 解码、错误和资源行为

接收循环累计字节，头不足20字节则等待；头合法且消息体未齐则等待；完整帧到达后消费它，再继续解析缓冲区中的下一帧。不要等待下一次可读事件才处理已完整的后续帧。

| 情况 | 行为 |
|---|---|
| magic错误、version不支持、长度超限 | 立即关闭，不搜索下一个magic重新同步 |
| 消息边界有效，JSON或字段错误 | 返回INVALID_REQUEST，继续使用连接 |
| 消息边界有效，类型未知或方向非法 | 返回UNSUPPORTED_MESSAGE_TYPE，继续使用连接 |
| EOF且残留不完整帧 | 丢弃残留，记录原因并清理连接 |
| EOF、连接重置、不可恢复读写错误 | 清理连接，迟到结果丢弃 |
| 任务队列满 | 返回SERVER_BUSY，不入队 |
| 接收或发送缓冲达到上限且无法继续容纳数据 | 关闭连接并记录资源限制原因 |

不承诺支持TCP半关闭：客户端发送完请求后必须保持连接可读写，直到收到结果。

接收端须增量消费合法数据，避免把“单次读到多个合法帧”误当成单帧超限。每连接收发缓冲、任务队列和完成结果内存均须有界；具体容量与等待超时为实现阶段配置，不能无限堆积。发送时保留尚未写出的字节，仅在有待发送数据时关注EPOLLOUT。

## 6. 验收场景

网络与客户端：

- 使用上述字节样例验证头部编码；再使用非零高32位request_id验证64位大端序。
- 验证中文长度、空消息体、非对象JSON、无效UTF-8、缺字段、错类型和空白query。
- 按任意位置拆分头与体，并把多帧合并发送，确认连续解析且ID正确。
- 验证1 MiB长度边界、超限头、错误magic/version、未知类型、非法方向和重复ID。
- 模拟部分写入与中途断开，确认数据不丢、服务器继续运行。
- 验证CHAT/RAG/CMD/AGENT四种请求和单次请求共用编解码，Agent为客户端默认模式；固定响应与PING/PONG符合约定。

线程池与并发：

- 同一连接多个任务乱序完成，客户端按ID匹配。
- 验证任务队列满时SERVER_BUSY及慢客户端触发发送上限。
- 客户端断开后新连接复用同一fd，旧任务结果不能发送给新连接。
- 验证完成结果内存有界及有序停止；日志能解释未送达结果的原因。

自动化覆盖及运行方式见[验证说明](testing.md)。

## 7. 命令提案与续行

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
容器默认联网，执行授权仅来自客户端本地权限策略：默认逐条TTY确认，
用户可通过/permissions在当前客户端会话启用免确认；该设置不通过协议传输，服务端不能修改。TCP版本保持v2。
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
确认等待15分钟过期后返回UPSTREAM_TIMEOUT并释放任务，客户端不得继续执行。
断连释放私有状态并取消本机执行；已经完成的写入保留，不跨连接续行。


### 确认前追问

SESSION_READY提供可选`questions: true`能力字段；未声明时客户端不显示追问入口。
客户端在SESSION_OPEN以`revisions: true`声明可处理提案替换，服务端回显；未声明时不提供修改任务工具。
TCP版本仍为v2，新增9和105两种消息，不改变原消息；使用追问须同步更新C服务与Python Agent。

COMMAND_QUESTION使用当前任务ID，示例：

```json
{"continuation":"当前令牌","command_id":"call-1","question":"这个命令会覆盖文件吗？"}
```

question非空，最多8192字节；command_id必须属于当前pending提案。可带`policy`对象，
其中level为1至3的整数、risks为数组，仅供模型解释风险，不构成授权。
服务端保存原提案和令牌，追问使用独立模型上下文，可检索手册及提出查证命令。
查证仍返回COMMAND_PROPOSAL，并使用新的续行令牌；原令牌在查证期间不能提交结果。
查证命令复用客户端策略与本地确认，批准辅助操作不批准原命令。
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
