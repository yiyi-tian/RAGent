# 并发配置与测量结果

本页的历史真实模型结果及 TCP 测量按原测试版本解释。当前 HTTP 测试入口见
[验证说明](testing.md#http接入与压测)，三机测试见[部署文档](three-node-test/测试主机部署.md)。

## 当前配置与运行

| 配置项 | 当前值 |
|---|---:|
| C 上游 I/O 线程 / 在途槽位 | 1 / 64 |
| 模型并发 | 128 |
| 在线检索并发名额 | 16 |
| Python固定工作进程 | 4 |
| 最大连接数 | 2048 |
| 任务/完成队列容量 | 64 / 256 |
| C 任务排队预算 | 3 秒 |
| C请求时限（含排队） | 125秒 |
| Python总时限 / 客户端时限 | 120 / 130秒 |

部署读取 `config/agent.json` 和 `.env`。表中的 Python 并发来自配置模板，
直接启动 Agent 且未配置环境变量时使用 1 个工作进程、32 个模型名额和 8 个检索名额。

C 上游由独立 I/O 线程通过 libcurl multi 驱动，`worker_threads` 为上游在途槽位数。
固定响应使用普通工作线程。网络线程统一收发客户端数据。排队超时或队列已满返回
`503 / SERVER_BUSY`，派发后继续使用请求剩余时限。

4 个 Python 工作进程由 forkserver 预加载依赖后派生，分别初始化各自的模型与检索客户端。
模型和检索并发按整组总量分配。四个进程全部就绪后接收请求。

## 三节点共享检索缓存

每个 Agent 进程最多缓存 128 条手册检索结果，默认有效期 60 秒。需要跨节点复用时，在各节点的
`.env` 使用同一个 Redis 地址和同一手册索引版本。

```dotenv
RAGENT_RETRIEVAL_REDIS_URL=redis://cache.internal:6379/0
RAGENT_RETRIEVAL_REDIS_INDEX_VERSION=abf6fe3886cc3f35733a3ff6ad8ed112b14347e9be4279f2a7c21a7643ad5f88
RAGENT_RETRIEVAL_CACHE_TTL_SECONDS=60
```

部署方提供 Redis。跨主机加密传输可使用 `rediss://`。上例索引版本是官方快照的 SHA-256，
应使用所部署快照在发布清单中记录的值。自建库在三节点发布同一份索引时使用共同的发布标识。
升级手册索引时更新版本并重启 Agent，旧记录由 Redis 到期清除。节点应使用相同的 Embedding
模型与端点标识才会共享记录。Redis 地址留空仅使用进程内缓存，有效期设为 0 关闭两层。

进程内未命中时读取 Redis，单次读写最多等待 100 ms。故障会回退至正常检索。共享的仅是
查询向量和手册证据，用户文档仍按当前别名检索，回答仍按请求生成。
检索观测记录 `retrieval_redis_hit`、`retrieval_redis_miss` 和 `retrieval_redis_error`。

## 测量口径

- 正常负载：每轮200请求，最多32在途，完成一个再补一个；衡量日常响应速度。
- 真实千在途：独立C客户端一次发出1000请求，包含排队、检索和真实模型调用；
  在途包含排队与执行，不等于1000路模型同时生成。
- 整批吞吐为成功请求数除以整批耗时，包含启动负载后的排空时间；P95取逐请求样本。
- RAG/AGENT各占50%，使用相同问题组、DeepSeek、百炼Embedding与真实Qdrant。
  不减少输出预算或工具轮次，不使用回答缓存或自动重试。

本机为4个可用CPU的Linux虚拟机。模型、上游负载和网络会波动，以下数字不是服务承诺。
测试报告中的业务成功检查协议终态、证据和工具状态，不等于人工核验每份回答的正确性。

## 历史真实模型结果

单进程默认配置三轮600/600成功，整批合并吞吐为3.944请求/秒，
RAG/AGENT合并P95为7.759/13.635秒。以下四进程测试采用C128线程、模型总并发128、
检索总线程16；整批合并吞吐为6.770请求/秒，相同正常负载下提高约71.7%。

三轮正常负载均为200请求、最多32在途，RAG与AGENT各100，真实DeepSeek、Embedding和
Qdrant，串行执行。与历史正常负载使用相同问题组，未同时运行类型检查或其他压测。

| 轮次 | 成功数 | 吞吐（请求/秒） | RAG P95（秒） | AGENT P95（秒） |
|---|---:|---:|---:|---:|
| 1 | 200/200 | 6.749 | 4.592 | 8.214 |
| 2 | 200/200 | 6.540 | 4.717 | 7.405 |
| 3 | 200/200 | 7.039 | 4.617 | 7.610 |

合并样本的RAG/AGENT P95为4.663/7.733秒，满足正常负载目标。
独立C客户端随后一次发送1000请求，RAG与AGENT各500，没有分批放行：

| 指标 | 实测 |
|---|---:|
| 客户端发送/服务端业务在途峰值 | 1000 / 1000 |
| 成功数 | 1000/1000 |
| 整批耗时 | 113.357秒 |
| 整批吞吐 | 8.822请求/秒 |
| 混合P95 | 106.894秒 |
| C排队P95 | 94.530秒 |
| C活动线程平均数 | 119.6 / 128 |
| 模型调用平均在途 | 73.3 / 128 |
| 实际模型/Embedding放行次数 | 1501 / 1252 |
| C RSS峰值 | 28164 KiB |
| 四个业务进程RSS峰值之和 | 501292 KiB |

业务进程RSS没有包含压测父进程，不能当作整机内存。未对1000份回答逐条进行人工语义审核；
成功检查协议终态、非空回答、证据及工具状态。该负载为固定问题组，不能外推为任意复杂任务
的吞吐承诺。原始数据为`capacity-v7-normal-{1,2,3}.json`、`capacity-v7-real-1000.json`，
源文件与二进制指纹见`capacity-v7-final-source.json`，判定见`capacity-v7-final-verdict.json`。

千请求混合P95主要由排队组成；不能把8.822请求/秒理解成低延迟交互能力。
正常负载达到原定成功率至少99%、吞吐至少2.5请求/秒、RAG/AGENT P95不超过15/25秒。
真实千请求没有达到原9请求/秒门槛，停止该目标后保留实测结果，不追溯修改历史判定文件。

### 当前源码与实测版本的边界

真实千请求之后，增加了固定工具定义绑定的复用并统一采用uvloop事件循环。
请求消息仍逐次独立，没有复用模型回答。这两项调整有自动化回归和本地TLS闭环验证，
但未重新进行付费千请求测试，不能把上面的真实结果当作当前源码的重新验收。
完整TLS兼容接口、真实Qdrant副本的受控千请求对照中，uvloop为1000/1000成功、
9.146请求/秒、P95为101.326秒；模型每轮固定2秒、Embedding固定0.6秒，
这是HTTP迁移前的本地受控数据，不是真实云端吞吐；当时源码的16请求TLS闭环全部成功。
当前客户端HTTP接入的回归范围与测量结果统一见[验证说明](testing.md#http接入与压测)。

## 网络、故障与稳定性

以下为HTTP迁移前的TCP协议测量，PING/PONG为当时的线上消息，不表示当前HTTP接口。
当时默认64线程配置使用独立C负载发生器完成三轮网络测试。先建立1000个空闲连接，
再执行三波同步PING；冷连接测试同时创建1100个业务连接和两个PING探测连接。
后端受控阻塞，任务队列满时明确拒绝，其余请求取消，不计作业务成功。

| 轮次 | PONG成功数 | 同步PING P95（秒） | 冷连接数 | 拒绝数 | 拒绝P95（秒） |
|---|---:|---:|---:|---:|---:|
| 1 | 3000/3000 | 0.572 | 1100 | 12 | 0.763 |
| 2 | 3000/3000 | 0.605 | 1100 | 12 | 0.574 |
| 3 | 3000/3000 | 0.612 | 1100 | 12 | 0.774 |

三轮均通过，最差轮次的PING/拒绝P95分别为0.612/0.774秒。服务日志确认每轮实际接纳
连接峰值1102（含两个PING探测连接）。其余1088请求在探测后取消，不计作成功。

10项隔离故障恢复全部通过，覆盖Qdrant、Python、本地模型接口停启，以及
401/402/429/500、非法响应、超时和断连。60分钟受控长测8250/8250成功，
RAG/AGENT P95为2.830/4.832秒；后段与预热后RSS中位数相比，C增长1124 KiB、
Python增长204 KiB，排空后队列为0。这些为当时单进程版本的本地验证，
不代表当前四进程的长测或真实云端容量。运行方式见[验证说明](testing.md)。

## 数据与工具保留

常用回归测试保留在`tests/`，可重复使用的测量工具保留在`tools/`，用途见
[工具说明](../tools/README.md)。原始响应、向量、预算账本、逐轮实验和日志保留在
本机被忽略的`artifacts/`，不随仓库分发，其他成员不能直接访问这些路径。
知识库当前方案与质量结果统一见[发布验收](release.md#数据与检索)。

真实模型报告为`artifacts/performance/capacity-v7-normal-{1,2,3}.json`、
`capacity-v7-real-1000.json`和`capacity-v7-final-source.json`；网络报告为
`full-final-network-{1,2,3}-ping.json`及对应`-cold/report.json`。
本轮容量预算账本`full-capacity-budget.json`保留累计预留8575次模型、7292次Embedding，
包含未使用预留，不等于供应商实际费用；停止优化后不清零、不退回、不再扩大预算。

## 复测

构建时保持 `BUILD_TESTING=ON`（默认开启），生成 `build/socket-probe`；CTest中的
`native-probe-unit` 验证半包、递增ID、错误ID、非法JSON、提前断开和多线程样本汇总。

```bash
cmake --build build -j4
.venv/bin/python -m tools.connection_scale --client-io native \
  --output artifacts/performance/new-ping.json
set -a
source .env
set +a
.venv/bin/python -m tools.controlled_scale --counts 1100 --client-io native \
  --output artifacts/performance/new-cold
.venv/bin/python -m tools.controlled_scale --counts 1000 --client-io native \
  --output artifacts/performance/new-controlled
```

过载工具输出目录须不存在。连接复用对照使用 `--preconnect --client-io stream`，
不要拿它替代冷连接测试。受控工具不会访问云端模型；Qdrant须可用。

下列命令会产生真实模型和 Embedding 用量。
新任务需设置明确预算并使用独立输出；同一轮继续运行必须沿用原预算账本，不得重置：

```bash
.venv/bin/python -m tools.benchmark_agent --target --mode mixed --clients 32 --count 200 \
  --model-budget 300 --embedding-budget 300 \
  --budget-ledger artifacts/performance/new-round-budget.json \
  --output artifacts/performance/new-round.json
```

连续三次失败，或至少20次完成后失败率超过5%，停止发出剩余请求；记录NOT_SENT和
BUDGET_STOP，不视为成功。报告区分检索名额等待、检索执行、模型等待与执行；固定到达
速率使用 `--arrival-rate`，延迟计入客户端等待发出的时间。

原生联网与低强度思考组合的端到端吞吐尚未测量；模型参数不同的测量不能作为当前组合的验收结果。
