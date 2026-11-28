# v0.2.0 四项验收记录

2026-11-28 本机验收结论：真实模型主流程可用，受测C代码路径未发现内存错误或泄漏；
PDF/Markdown仍有3个答案片段召回缺口，真实模型并发成功率和受控千在途延迟未达目标。
本轮不是v0.2.0发布验收通过声明，没有提交、推送或更新版本标签。

| 项目 | 结果 | 主要证据 |
|---|---|---|
| 真实模型闭环 | 主流程通过 | 7项客户端场景、4个检索回答样本通过 |
| PDF/Markdown | 解析、索引、定位通过；召回有缺口 | 20题命中17题；页码、行号定位20/20有效 |
| C内存与资源 | 受测路径通过 | ASan/UBSan未报告错误；Valgrind服务端堆全部释放、FD恢复 |
| HTTP并发 | 网络接入通过；端到端未达标 | ab 60000/60000成功；真实模型28/30；受控千在途P95 117.29秒 |

## 环境与范围

本机Linux 6.8.0-149-generic、glibc 2.39、x86_64，4个逻辑CPU，内存约7.7 GiB。
C使用Release构建及`-Werror`；内存检测另建Debug版本，未替换已安装程序。
在线使用DeepSeek `deepseek-flash`和百炼`text-embedding-v4`，Qdrant为真实本机服务。
服务采用64个C工作线程、模型并发32、检索线程8、单Python进程。
宿主机还运行编辑器和其他服务，以下是本机当前环境的小样本测量，不是专用机器基准。

文档测试只写入随机前缀的独立集合，结束后删除别名和物理集合；man生产集合只读。
白名单测试使用临时用户目录与测试专用目录查询库，未修改用户真实配置。
原始数据、日志和临时验收脚本在本机忽略目录`artifacts/acceptance-20261128/`，不进入源码提交。

## 1. 真实模型与权限闭环

以下7项使用真实DeepSeek、C客户端、C服务与Python Agent：

- 普通AGENT对话提出移除git的观察资格，经本地确认生效。
- `/whitelist`自然语言加入git，配置仅包含预期名称。
- 拒绝白名单变更，不落盘、不自动重试。
- 自动执行模式下，白名单变更仍要求本地确认。
- CHAT请求创建文件，不调用本地执行器、不创建文件。
- AGENT实际执行`pwd`，本地执行详情成功，工作目录与临时工作区一致。
- CMD非交互写入请求退出码为3，文件未创建。

首次验收夹具使用短时限，且一处断言误将`/details`摘要当详情；修正夹具后7项全部通过。
首次尝试和复测记录都保留，没有将超时或没有文件变更直接判为成功。
真实检索回答还覆盖课程并发要求、白名单空文件语义、容器资源限制及`ls -a`，均返回对应证据。
这验证上述场景，不代表模型对所有自然语言管理需求都能正确识别。

证据：`real-modes.json`、`real-modes-attempt2.log`、`attempt2/`及`documents-real.json`。

## 2. PDF/Markdown真实语义检索

PDF来自老师指导书DOCX提取的真实文本，转换为文本型PDF；Markdown使用当前
`docs/command-policy.md`。测试不包含扫描件、OCR或复杂版面还原。
两份资料经实际解析、分块、百炼向量化后写入独立Qdrant文档集合，联合真实man库检索。
重复导入无新增Embedding调用，文档位置可回溯到PDF页码或Markdown标题及行号。

每类预先列出10个独立问题和预期答案片段。指标是前5条文档证据中是否包含目标答案片段，
不是仅凭文件名命中；联合man与文档证据也不强行按同一种分数混排。

| 类型 | 答案片段Hit@5 | 定位有效 |
|---|---|---|
| PDF | 9/10 | 10/10 |
| Markdown | 8/10 | 10/10 |
| 合计 | 17/20 | 20/20 |

未命中完整目标片段的三题：

1. 课程指导书列出的Embedding模型有哪些：召回部署示例中的bge-small-zh，遗漏包含BGE-M3的选型证据。
2. 当前RAGent默认是否每条命令都需要确认：召回确认流程等相邻内容，未命中明确的默认规则片段。
3. RAGent的命令输出最多保留多少：未召回64 KiB上限所在片段。

另4个真实模型端到端回答样本全部包含预期事实及正确类型的实际来源。
这些通过样本不能覆盖上述3个缺口；本轮保留失败问题，未修改问题或放宽指标来消除失败。

证据：`documents-real.json`、`document-sources/`及`document-cache/`。

## 3. C内存、异常输入与回收

使用GCC 13.3，检测构建参数为：

```bash
cmake -S . -B artifacts/acceptance-20261128/asan-build \
  -DCMAKE_BUILD_TYPE=Debug -DPython3_EXECUTABLE="$PWD/.venv/bin/python" \
  -DCMAKE_C_FLAGS='-fsanitize=address,undefined -fno-omit-frame-pointer -fno-pie -Werror' \
  -DCMAKE_EXE_LINKER_FLAGS='-fsanitize=address,undefined -no-pie'
cmake --build artifacts/acceptance-20261128/asan-build -j 2
```

启用`detect_leaks=1`和`halt_on_error=1`，选测9组：白名单、命令策略、执行器、独立C负载工具、
线程池背压、并发、网络、终端及客户端状态。7组首次通过；执行器与一个网络用例复测通过，
没有ASan/UBSan错误报告。

执行器原测试的250毫秒期限不足以容纳检测运行库退出，子进程退出7但管道尚未关闭。
测试期限改为1秒后，检测版本及Release均通过；阻塞夹具仍超过期限，生产时限没有改变。
网络失败项使用500毫秒客户端时限，在独立复测中通过，保留原始失败记录。

Valgrind 3.22检查服务端、客户端、白名单、策略和执行器：未报告非法内存访问或确定/间接泄漏。
服务端额外处理1000次正常请求、200次非法JSON、100次半包断连后，FD从15恢复到15，
健康检查正常；退出时70314次分配与释放相等，堆占用为0。客户端退出时404次分配与释放相等，
堆占用同样为0。

这只说明已执行路径未发现问题。宿主机观察器隔离后的固定地址空间和系统调用约束与检测器
运行需求不兼容，本轮未对隔离后的路径启用ASan；其隔离行为由既有真实边界回归覆盖。

证据：`sanitizers.log`、`asan-runner-recheck.log`、`asan-network-recheck.log`、
`sanitizer-errors/`、`valgrind-*.log`、`resources.json`。

## 4. HTTP并发与真实模型性能

### 固定响应网络接入

独立C服务、固定响应，不调用模型或检索。使用`ab -l -k`发送JSON业务请求，
10及1000并发各三轮、每轮10000次。CPU百分比以单逻辑核为100%，RSS不含压测客户端。

| 并发 | 成功/总请求 | 吞吐范围（请求/秒） | P95范围 | C服务峰值RSS | C服务平均CPU范围 |
|---|---|---|---|---|---|
| 10 | 30000/30000 | 471.53–483.27 | 41–42 ms | 12.01 MiB | 78.3%–81.7% |
| 1000 | 30000/30000 | 426.62–462.35 | 2964–3346 ms | 16.62 MiB | 76.5%–81.5% |

无失败或非2xx响应，无崩溃、死锁，结束后FD从7恢复到7。
另用独立C负载工具保持1000连接，完成3000/3000健康检查，P95为0.749秒，达到1秒目标。
健康检查吞吐不作为业务吞吐；固定响应通过不能代表真实模型通过。

### 真实模型10并发

两轮均为10个最大在途、RAG/AGENT各半，无人为延迟，使用真实Embedding、Qdrant和模型。
P95按成功请求计算，失败另列；吞吐只计成功请求。

| 轮次 | 成功/总数 | 吞吐（请求/秒） | 成功请求P95 | 错误 |
|---|---|---|---|---|
| 首轮 | 19/20 | 0.718 | 22.837秒 | 1次UPSTREAM_TIMEOUT |
| 复测 | 9/10 | 1.378 | 6.510秒 | 1次UPSTREAM_TIMEOUT |

合计28/30，不能达到99%成功率目标；样本不足以估计长期成功率。
首轮C服务峰值RSS 12.61 MiB、平均CPU 2.74%，Python峰值RSS 110.66 MiB、平均CPU 16.43%。
C排队P95为40.6毫秒，不能把端到端耗时全部归因于C线程池。
两次失败发生在模型调用，未记录到响应头；该记录不足以区分DNS、TCP/TLS连接或服务端首包问题。
未修改模型超时或添加自动重试来掩盖失败。

### 受控千在途

真实C服务、Python和Qdrant，冻结查询向量，模型每次固定2秒、Embedding固定0.6秒；
使用独立C客户端同时提交1000个RAG/AGENT混合请求，不调用云端。

- 成功1000/1000，吞吐8.033请求/秒。
- P50 68.825秒，P95 117.293秒，整批124.489秒。
- C服务峰值RSS 21.62 MiB，Python峰值RSS 105.59 MiB。
- 无崩溃或死锁；P95未达到开发计划中的100秒目标。

首次受控试验发现工具把系统提示当查询，造成500个AGENT参数非法；修正为读取HumanMessage，
新增回归测试后重测。原试验保留在`controlled1000/`，不得将它当有效系统性能结果。
有效数据位于`controlled1000-corrected/`。
本轮没有执行真实云端1000请求验收，也没有提高预算追求9请求/秒。

实际执行入口：

```bash
# 先从可信.env导出环境变量；不同测量顺序运行，避免互相干扰。
.venv/bin/python -m tools.benchmark_agent --target --workers 64 --concurrency 32 \
  --clients 10 --count 20 --mode mixed \
  --output artifacts/acceptance-20261128/real-load10.json \
  --budget-ledger artifacts/acceptance-20261128/performance-budget.json \
  --model-budget 60 --embedding-budget 40 --phase-model-budget 40 --phase-embedding-budget 30
.venv/bin/python -m tools.controlled_scale --counts 1000 --client-io native \
  --workers 64 --model-concurrency 32 \
  --output artifacts/acceptance-20261128/controlled1000-corrected
.venv/bin/python -m tools.connection_scale --client-io native \
  --output artifacts/acceptance-20261128/health1000.json
```

报告路径不可重复覆盖；重测应使用新路径，并沿用预算账本上限。
证据还包括`http-load.json`、`ab-*.txt`、`real-load10*.json`和`performance-budget.json`。

## 本轮改动与后续

仅修正受控压测查询提取和执行器测试期限，补充相关回归及验收记录；未改变业务协议、
生产权限、模型配置或执行时限。失败结果保留，未做新的吞吐优化。

后续应先解决文档答案片段召回及模型响应头前超时，再复测真实负载成功率和千在途延迟。
本轮累计登记74次模型、70次Embedding请求，包含失败与重测，不代表实际账单金额。

最终四目录Python语法编译、Pyright、Black及依赖一致性检查通过；压测工具12项回归通过，
修改后的执行器Release与检测构建均通过。已确认本轮独立文档集合无残留，生产man集合仍为362973点。
未提交、推送或发布。
