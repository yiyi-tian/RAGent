# 验证说明

## 构建与运行

完整依赖安装与构建步骤见 [README](../README.md)。在仓库根目录使用同一 Python 环境：

```bash
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DPython3_EXECUTABLE="$PWD/.venv/bin/python"
cmake --build build -j 2
ctest --test-dir build --output-on-failure
.venv/bin/python -m compileall -q python rag tools tests
.venv/bin/pyright
.venv/bin/black --check python rag tools tests
```

Pyright统一覆盖`python/ragent`、`rag`、`tools`和`tests`，不能只凭单个目录通过宣称全部类型检查通过。
项目配置默认使用根目录的`.venv`。编辑器提示无法导入已安装依赖时，选择
`.venv/bin/python`作为Python解释器；已有解释器选择可能覆盖工作区默认值。
GitHub Actions在push及pull request时执行同范围的语法、类型、格式、Release构建与回归检查，
使用Mock和本地受控接口，无需配置云端密钥。检查失败须修复后再交付；分支保护仍由仓库管理员配置。

CTest 包含线程池背压、部署脚本、RAG、并发、网络、Agent、固定工作进程和
独立C负载发生器、命令策略、内核只读边界及终端转义。当前共15组。
Agent 测试依赖已安装的项目及
Python 运行依赖；依赖不齐时 CMake 会提示未启用，不能将其当作完整验收。
网络测试仅需 Python 标准库，服务与集成测试使用动态端口。Agent 测试串行运行，
覆盖子进程启动与清理，允许较慢环境中的首次导入。

也可以直接运行以显示每个用例：

~~~bash
python3 tests/integration/network_test.py ./build/agent-server ./build/agent
~~~

## 覆盖范围

- 独立按大端序构造20字节消息头，对照协议样例及高32位非零的request_id。
- CHAT/RAG/CMD/AGENT四种请求的固定响应、中文UTF-8、query原样保留和额外字段忽略。
- Agent作为交互客户端默认模式，普通输入发送AGENT_REQUEST；单次请求支持四种模式。
- 头和消息体各位置拆分、100帧合并发送，以及PING/PONG。
- 空消息体、非对象JSON、非法UTF-8、BOM、尾随垃圾、缺失或错误类型的query、空白query。
- 非法magic/version、超长头、未知消息类型、错误方向、0/重复/倒退请求ID。
- 1 MiB请求边界、1 MiB响应边界与编码后响应超限的INTERNAL_ERROR。
- 10个客户端通过同步屏障同时保持连接，每个客户端连续发送10条独立请求，核验ID及结果。
- 不完整帧中途断开、慢读取的大响应、发送缓冲超限后服务继续可用。
- C客户端单次请求、REPL模式切换、帮助和网络状态检查。
- 伪终端中的中文插入与删除、长行清空、上下历史、输入取消及任务取消后重新连接。
- 多行输入覆盖四种换行按键序列，验证换行不提前发送、完整换行传输、历史回填及整行清空。
- 伪终端中的等待动画、耗时与清除：覆盖成功、错误、断连、超时和 Ctrl+C；重定向不输出动画。
- 独立假服务器按字节发送响应，验证客户端接收半包；错误响应退出码、非法响应ID/类型、超时退出。
- 有连接时发送SIGINT，验证服务器及时停止。

大响应超过服务器每轮64 KiB写入预算，用于验证重复EPOLLOUT和发送偏移；慢客户端测试额外耗尽内核发送缓冲，验证用户态待发送数据上限。这些测试不代表端到端性能基准。

## Agent、模型与检索覆盖

- 四种模式、独立上下文、多轮工具调用、并行、模式授权、参数类型和部分失败。
- 重复调用 ID、单轮工具数与模型调用轮数限制、请求总超时。
- C HTTP 连接失败、超时、非法 JSON、字段缺失、错误码映射和响应大小边界。
- C 排队过期不调用后端、剩余预算不重置、PING 不受业务排队阻塞；Python 校验并应用剩余预算。
- 断连后跳过排队任务、中止活动 HTTP 请求、复用工作线程；检索线程传播截止时间与协作取消。
- 存活检查、非付费就绪检查及依赖故障后的恢复；CLI 关闭模型客户端与检索线程池。
- DeepSeek 适配器的受控 HTTP 往返、工具 ID 回填、认证、限流、超时、空回答及输出截断。
- 固定四进程同端口请求、整组就绪、正常退出与单进程故障后整组回收。
- JSON发送路径与SDK原路径的请求体、工具响应及Token用量一致性；本地持久连接复用与失败恢复。
- RAG 来源投影、空结果、检索失败，以及 Embedding/Qdrant 的集合一致性和依赖故障。
- 客户端检索来源展示与非法来源响应拒绝。

## 验收结果与限制

网络、Agent 与 RAG 的Release构建及回归检查通过；部署脚本隔离测试通过。
Pyright、Black、依赖一致性检查通过。
Python可编辑安装与wheel构建已验证，已核对包内模块与依赖声明。
受控 HTTP 测试不调用云端服务，不代表真实模型表现或语义检索质量。

当前uvloop实现已完成Release构建及回归、在线代码与多进程压测工具的Pyright检查。
wheel已重新构建并核对固定工作进程模块和uvloop依赖；项目依赖仍使用版本范围，没有锁定文件。
新版本四进程还完成16请求TLS闭环：模型与Embedding均连接本地HTTPS兼容接口，Qdrant使用
真实容器中的独立复制集合，24次模型、16次Embedding本地调用全部对应预期请求，没有云端
调用，临时容器与卷已清理，见`artifacts/performance/worker-uvloop-final-smoke/verdict.json`。
后续发布已完成独立Ubuntu文件系统中的全新虚拟环境安装与源码构建；另一台物理设备尚未验收。

四种模式的协议与工具行为由回归测试覆盖；当前uvloop版本尚未重新执行真实云端四模式冒烟。
当前知识库来源级指标与真实回答样本见[发布验收](release.md#数据与检索)。

客户端分级命令使用真实C策略组件及rootless容器，验证范围见下文。真实千在途已完成1000/1000成功，但吞吐8.822请求/秒，
本轮不再追求9请求/秒；uvloop版本未重新进行真实云端千请求测试，详见
[高并发配置与测量](performance-concurrency.md)。客户端保留本次会话内有界对话历史，不提供Tab补全；输入历史仅保留在当前进程内存中。隔离部署与Qdrant重启的验证范围见[发布验收](release.md#隔离部署验收范围)。

## 固定响应网络基准

构建后执行 `python3 tests/benchmark/network_benchmark.py build/agent-server --clients 16 --requests 100`。脚本输出请求数、错误数、吞吐、延迟分位数和服务器CPU使用率；需要Linux `/proc`。比较版本时使用相同构建类型、参数和空闲环境，并记录机器配置。该结果只反映固定响应，不代表模型或RAG性能。

## ThreadSanitizer 并发检查

ThreadSanitizer 在运行时检查已执行代码路径中的数据竞争；它不能证明所有线程调度都没有问题。以下命令使用独立构建目录，收集所有子进程的检测报告，并检查测试结果：

~~~bash
cmake -S . -B /tmp/ragent-tsan -DCMAKE_BUILD_TYPE=Debug \
  -DCMAKE_C_FLAGS='-fsanitize=thread -fno-omit-frame-pointer' \
  -DCMAKE_EXE_LINKER_FLAGS='-fsanitize=thread'
cmake --build /tmp/ragent-tsan -j2
report_dir=$(mktemp -d /tmp/ragent-tsan-report-XXXXXX)
TSAN_OPTIONS="halt_on_error=1:log_path=$report_dir/report" \
  setarch "$(uname -m)" -R ctest --test-dir /tmp/ragent-tsan --output-on-failure
find "$report_dir" -type f -print
~~~

本机的地址随机化配置会使ThreadSanitizer启动时报 `unexpected memory mapping`；`setarch -R` 仅关闭测试进程及其子进程的地址随机化，不修改系统设置。若环境不允许使用该选项，需要在允许的测试环境中运行。测试通过且报告目录为空才表示这些测试路径未发现数据竞争。

## 部署脚本验证

`deployment-unit` 使用临时目录、模拟 Docker/包管理命令和本地受控服务，验证
`scripts/start.sh`的部署创建、快照恢复入口、日常免安装构建与云端查询、启动清理、空库和端口占用处理。
`tests/rag/test_snapshot.py`覆盖版本兼容、清单、SHA256、流式传输、已有集合保护及恢复失败。
测试不安装软件、不访问云端；不能代替新机Docker拉取、实际快照恢复和真实问答验收。


## 千连接负载发生器

`BUILD_TESTING=ON` 时构建独立C客户端 `build/socket-probe`，不复用服务端编解码。
`native-probe-unit` 覆盖半包、递增ID、错误ID、非法JSON尾随数据、提前断开和多线程
原始样本汇总。千连接PING和冷连接过载各连续三轮通过，测量方法、
客户端线程数和局限见[性能验收](performance-concurrency.md)。这些网络复测没有云端用量。
独立C客户端同时支持RAG/AGENT业务突发，区分完整成功、工具失败、证据为空及协议错误；
受控千请求使用该客户端完成1000/1000成功、P95为97.206秒的回归。
Streams对照的P95为101.167秒，未达100秒目标，记录与方法限制一并保留。

## 隔离故障与持续运行

在仓库根目录加载可信 `.env`，并准备已有知识库与冻结查询向量：

```bash
set -a
source .env
set +a
.venv/bin/python -m tools.reliability --faults-only \
  --output artifacts/performance/new-faults
.venv/bin/python -m tools.reliability --duration 3600 \
  --output artifacts/performance/new-soak
```

输出目录须不存在。工具从 `ragent-qdrant-official` 获取本机镜像，复制当前集合到独立容器
和命名卷，验证数量后使用；只读原集合，结束后删除自建容器和卷。
冻结查询向量来自被忽略的 `artifacts/rag-optimization/final`，缺少时不能直接运行；
这是一项本机回归工具，不是首次部署所需步骤。

故障测试覆盖 Qdrant/Python/本地模型接口停启、401/402/429/500、非法 JSON、超时和断连。
每次故障都核对错误与恢复后新请求。模型接口使用本地兼容服务，不产生云端调用。
持续运行使用真实 C/Python/Qdrant，模型每轮固定2秒、Embedding固定0.6秒，冻结四条问题；
每秒2.5请求、最多32在途，预热10分钟、稳定45分钟、排空5分钟。
记录逐请求结果、每秒RSS/线程/FD、最近观察到的队列深度及退出时队列状态。
少于3600秒只算冒烟，不能通过完整稳定性验收，也不能代替真实模型千在途测试。

## 分级命令与容器验证

本机Ubuntu 24.04 amd64执行结果：

- Release构建使用 `-DCMAKE_C_FLAGS=-Werror`，15组CTest全部通过。
- Pyright、全范围语法编译和Black检查通过，覆盖python/ragent、rag、tools、tests。
- 只读边界实际拒绝写入、截断、创建、删除、凭证内容、硬链接、符号链接逃逸、网络、
  其他程序执行及进程内存读取；流水线、条件链、通配符、文件计数和Git已暂存敏感文件过滤通过。
- C客户端支持/permissions会话切换，默认所有命令确认，免确认仍保持分级隔离。
  命令高亮支持NO_COLOR及非TTY纯文本。客户端与任务续行测试覆盖TTY批准、拒绝、非交互拦截、
  无设置表单、会话记录保留、分页与按编号查看、跨连接令牌拒绝、一次性续行、心跳及实际客户端工作目录。
- 11项真实容器测试通过，包含写入回传与归属、敏感文件/硬链接/宿主机Socket隔离、工作区外拒绝、
  默认联网访问HTTPS、取消清理、显式代理传递，以及宿主机凭证不注入容器。
- 实际SIGKILL客户端后，回收服务删除遗留容器；此前写入保留，延迟写入没有发生。
- 安装后的ragent在含中文、空格的仓库外目录执行只读命令通过；实际日常启动与PING通过。
  这次启动只检查本地依赖，没有调用付费模型或Embedding。

常规CTest不要求部署Docker镜像，容器与TTY批准测试默认明确跳过。部署命令运行时后单独执行：

```bash
RAGENT_TEST_SANDBOX=1 ctest --test-dir build -R command-container-integration --output-on-failure
RAGENT_TEST_SANDBOX=1 RAGENT_SERVER="$PWD/build/agent-server" \
  .venv/bin/python -m unittest discover -s tests/agent -p test_task_transport.py -v
```

容器联网测试实际访问example.com，网络不可用时会失败，不将其替换为假成功。
不提供宿主机凭证注入或认证操作验收。
自定义敏感名配置已实际验证追加规则及非法配置拒绝；未在另一台全新主机上验证整套安装脚本，也未验证其他操作系统或架构。

## 真实模型闭环

当前默认联网版本通过上述本地回归，本次未新增付费模型或Embedding调用。
此前真实模型写文件验证如下；该记录不能替代当前网络边界的验收，联网行为由真实容器测试覆盖。

最新真实DeepSeek闭环：在临时工作区创建 `sum.c`，仅一次中风险确认，无时限、网络或凭证表单，
最终回复简要说明创建结果，未展示工具中间输出。随后独立在容器中编译程序，输入 `2 3` 输出 `5`。
该次消耗2次模型调用、0次Embedding，未增加判断或润色调用；共享账本累计57/80次模型、
6/40次Embedding，未重置或提高预算。记录位于忽略的 `artifacts/cmd-ux/`。

已有真实验证还覆盖客户端pwd、man(1)检索与pwd组合、非交互写入拦截，以及确认后的真实写入。
没有重新进行吞吐或千在途压测，既有吞吐数据不能代表本地命令执行性能。

ls -a组合用例曾检索到man(1)，模型说明证据不足，该用例不算检索质量通过。
已修正验收工具：检查后端实际sources及completed状态，不把回答中提到的手册名当作命中。
补测man -a组合用例返回了man(1)及对应选项证据，终态completed；原始报告和复核记录均保留。
这证明组合调用可用，不能据此宣称所有检索问题都能命中。

自动付费工具只验证固定只读/检索与非交互拦截，不自动批准写入。
只读用例显式启用会话免确认，但验收中介只交付完整命令恰为pwd、cwd为.的提案；
其他提案直接拒绝，写入拦截用例保留默认确认要求：

```bash
set -a
source .env
set +a
.venv/bin/python -m tools.validate_cmd --phase formal \
  --output artifacts/cmd-policy-implementation/real-model.json
```

调用前持久化计数，失败和预留也计入；precheck/formal/fix模型额度分别16/48/16。
报告、安装记录、构建与容器日志保存在忽略的 `artifacts/cmd-policy-implementation/`，
预算保存在 `artifacts/cmd-validation/budget.json`，不提交运行资料或凭证。

## 英文手册扫描与增量入库

```bash
.venv/bin/python -m unittest discover -s tests/rag -v
.venv/bin/python -m unittest discover -s tests/deployment -v
.venv/bin/pyright
.venv/bin/python -m compileall -q python/ragent rag tools tests
```

覆盖英文1至9节及扩展章节、压缩链接、引用边界和缓存升级；新增向量估算、预算拒绝、
模型与端点隔离、重复入库、正文更新与删除、数据库失败后向量复用、集合重建恢复、
并发上限，以及不加载全库的上下文检索、重复标题边界、临时错误重试和实验入口的写入保护。默认测试不调用云端接口。

可以额外指定本机Qdrant，验证真实数据库的完整增量闭环：

```bash
RAGENT_TEST_QDRANT_URL=http://127.0.0.1:6333 \
.venv/bin/python -m unittest discover -s tests/rag -p test_manual_import.py -v
```

该测试使用模拟Embedding和随机命名的独立集合，结束时删除自己创建的集合；
不读写生产集合，不产生云端用量。未提供地址时仅跳过这一项。
全量真实向量化、语义质量和端到端回答需另行验收，不能用模拟Embedding通过来替代。
本机全量真实入库、零新增重复同步、来源级评测和真实C客户端结果见[发布验收](release.md)。
