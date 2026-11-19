# Linux 手册知识库

默认部署使用发布的预构建英文手册快照，下载官方Qdrant镜像后恢复到Docker命名卷，
不扫描部署机器的手册，也不重复支付全量向量化费用。日常查询Embedding和回答模型仍需配置。
标准库来源于构建主机的默认英文man1至man9，涵盖扩展章节，不按主题筛选；
各手册保留来源与软件包版本，内容不保证与部署机器安装的软件版本完全相同。

默认集合`linux_manual_en_v1`，百炼`text-embedding-v4`，1024维，Cosine距离。
当前版本5772份正文、362973个分块；构建和召回限制见[扩充验收](knowledge-base-checkpoint.md)。

## 快照部署与维护

快照工具不调用模型，也不打包或上传Docker官方镜像。
先在可信Shell中导出`.env`：

```bash
set -a
source .env
set +a
```

维护者导出到新的目录：

```bash
.venv/bin/python -m rag.snapshot export \
  --output artifacts/knowledge-base/新版本 --release 新版本
```

输出集合快照、`manifest.json`及`SHA256SUMS`。
可加`--source-report artifacts/manual-expansion/scan.json`，核对正文版本后附带`sources.json`与已有版权文本；
缺少本机版权文件时，可用`--license-overrides`提供按软件包版本匹配的上游许可、NOTICE及来源地址。
报告路径应替换为本次实际扫描报告。缺失项和人工许可核对状态会保留。版本名使用英文字母、数字、点、横线或下划线。
中断下载后可用`--snapshot-name`复用服务端已创建的快照，避免重新生成。
导出期间不要更新源集合。快照和运行记录已被`artifacts/`忽略，不提交到Git。

清单记录版本、集合名、点数、Qdrant版本、Embedding模型及维度、分块策略和SHA256。
`config/knowledge-base.json`固定当前标准库版本；快照不含API密钥和SQLite缓存。
发布资料附原始手册、逐份来源记录、软件包版权文本和Docker上游补充声明；资料继续适用各自许可。

默认清单已指定[发布页](https://github.com/yiyi-tian/RAGent/releases/tag/kb-english-20261119)的快照地址，
首次`start.sh --deploy`自动下载、校验并恢复。

需要离线部署时，将快照与`manifest.json`复制到同一目录，在`.env`中配置：

```bash
RAGENT_KNOWLEDGE_MANIFEST=/绝对路径/发布目录/manifest.json
```

`RAGENT_KNOWLEDGE_MANIFEST`也支持HTTPS清单地址；`RAGENT_KNOWLEDGE_SNAPSHOT`
可覆盖为其他HTTPS下载地址或本地文件。仅环回测试允许HTTP。

也可独立恢复或升级，目标集合必须不存在：

```bash
RAGENT_QDRANT_COLLECTION=linux_manual_en_next \
  .venv/bin/python -m rag.snapshot restore --manifest /绝对路径/manifest.json
```

下载按64 MiB区间传输，检查Content-Range；网络中断时保留`.part`，重新运行从断点继续，
最终校验完整SHA256后才恢复。损坏或不匹配的分段不会作为有效快照使用。
工具检查Qdrant版本、清单、模型、大小和SHA256，再流式上传恢复，不将快照整体载入内存。
恢复后检查精确点数、完整标记和正文指纹，仅对已验证快照绑定本机Embedding业务空间地址。
同名匹配完整集合直接复用；不同版本、不完整或点数不符时拒绝覆盖，不自动删除。
恢复中断后先检查目标集合；无法通过校验时使用新集合重试，确认无用后再手动删除失败集合。
恢复与下载实测用时保存在`${XDG_CACHE_HOME:-~/.cache}/ragent/knowledge/`，后续可参考同机记录。
预留快照、恢复临时文件及集合存储的空间，不以快照文件大小作为总磁盘需求。

升级后先验证新集合的检索和实际回答，再修改`.env`集合名并重启服务，保留旧集合供回退。
普通启动不下载、不恢复、不自动升级；`--skip-import`与`--yes`仅兼容旧命令，不再控制付费入库。

快照可恢复到同一minor且patch不低于源版本，或下一个minor；默认使用固定摘要的Qdrant官方镜像。
兼容规则及恢复接口见[Qdrant快照文档](https://qdrant.tech/documentation/snapshots/)。
发布时同时提供`knowledge-sources-and-licenses.tar.gz`，包含逐份来源、原始手册和版权资料。
Docker手册本机缺失的182条许可记录已按29.9.3上游补充；原始数据库中的扫描元数据保留。

## 可选：使用本机手册构建

需要匹配本机软件版本时，安装`man-db groff manpages manpages-dev`，
在独立自建集合扫描`/usr/share/man/man1`至`man9`。原始目录无需挂载进Qdrant。
下载恢复的发布集合禁止直接执行全量同步，避免删除标准库中本机不存在的手册。
先停止使用目标自建集合的Agent服务，再执行：

```bash
export RAGENT_QDRANT_COLLECTION=linux_manual_local
.venv/bin/ragent-manual import --all
```

命令先扫描并复用缓存，展示新增向量和字符数，再询问是否产生Embedding用量。
自动化运行可显式加 `--yes`；`--max-new-characters N` 可限制本轮新增文本字符数，
超过上限时在调用API前停止。该限制核对尚未缓存的全部分块规模，计入并发批次间的重复文本，
不包含失败重试可能产生的额外用量；字符数不是计费Token数或费用。
默认4本正文并发，每次请求最多10个分块，
`--embedding-workers 1..16` 可调整入库并发，在线检索并发不受此参数影响。

只做离线预检或估算新增用量：

```bash
.venv/bin/ragent-manual scan --output artifacts/manual-scan.json
.venv/bin/ragent-manual import --all --dry-run
```

`scan` 不需要模型配置，不连接Qdrant或云端。`--dry-run` 读取Embedding端点和模型配置来
匹配本地向量缓存，不调用外部接口。两者首次解析均可能耗时较长；完成结果可复用。
报告记录每个目录项的正文归属、别名、软件包版本、版权文件、分块数量及失败原因。
缺少元数据会明确标记并保留正文；任何实际正文解析失败都会阻止全量入库。
扫描成功退出0，有失败项退出2，顶层错误退出1，中断退出130。

符号链接和完整 `.so` 转发页合并为别名，同名不同章节分别处理。
链接指向未压缩名称而对应压缩正文存在时，直接解析真实正文，不修改系统链接。
合法外部英文man目标（如JDK或Maven手册）可以读取，翻译目录和非man目标仍会拒绝。

分块、向量及成功耗时记录保存在 `${XDG_CACHE_HOME:-~/.cache}/ragent/manuals/cache.sqlite3`。
`--cache-dir` 可指定缓存位置。向量以端点、模型和完整文本为键，每批成功后先保存再写Qdrant，
中断后重新执行相同命令可以续跑。远端集合即使被重建，也能从缓存恢复，不依赖本地“完成”标记。
未变化的正文跳过入库；变化的正文全部写入成功后才删除旧分块；整轮成功后清理已移除正文。
未完成的集合不能通过Agent就绪检查。

同一集合不得并发入库或边服务边更新；本机同缓存目录的并发构建会被文件锁拒绝。
不同机器或缓存目录之间不提供分布式构建锁。离线Embedding和幂等分块写入遇到临时网络错误、
429或服务端5xx时最多尝试3次，间隔1、2秒；权限和数据错误不重试。
重试仍失败会保留已完成缓存及写入，修复后续跑，不自动清空集合。
在线请求仍不自动重试。向量请求使用base64返回格式，兼容百炼旧网关返回的float数组；
仅改变传输编码，模型、维度及缓存身份保持一致。

构建成功后记录真实入库耗时，后续同集合显示参考用时；扫描及总流程用时分别记录。
依赖安装、C构建和服务启动不计入入库用时。参考时间受来源规模、缓存命中和并发影响；本机断点续跑耗时不能作为其他主机的冷启动基准。
更新本机软件或手册包后显式重新入库；日常 `start.sh` 不扫描、不向量化。

接口返回401或403时，先检查百炼服务开通、业务空间和API Key的模型权限，
具体原因以[百炼错误码](https://help.aliyun.com/zh/model-studio/error-code-start)为准。
恢复后使用相同端点、模型和集合续跑；只更换API Key不会丢失向量缓存。
不要通过更换模型或端点继续写入原集合，两者都是向量身份的一部分。

## 检索方式

英文全量库使用段落和条目两种粒度，一次查询Embedding后分别取得两路候选，融合排名。
全量库融合时条目权重为段落的1.5倍，避免只有细粒度命中的有效段落被压出最终证据。
按候选关联最多读取两层父段落、相邻段落及条目开头，再返回最多5条证据；正文扩展上限为1800字符。
Agent启动只校验集合，不预载全部正文；候选及关联内容仅在当前请求中持有。
已有小集合仍支持原有只读内存索引。更新或切换集合后需重启Agent。

默认仍可以显式指定少量手册进行实验，例如 `import ls grep`；该入口仅用于独立实验集合，
采用原有来源一致性检查。该入口会拒绝写入受全量同步管理的集合，避免覆盖同步标记。

## 配置与运行

可复制仓库根目录的 `.env.example` 为本地 `.env`，填写百炼业务空间地址和 API Key。程序不会自动读取该文件；在可信的 `.env` 所在 shell 中执行以下命令，将变量导出后再运行入库或检索：

```bash
cp .env.example .env
# 编辑 .env，填写必要配置。
set -a
source .env
set +a
```

在运行进程环境中配置以下变量。`RAGENT_EMBEDDING_BASE_URL` 为不含 `/embeddings` 的基础地址，必须是服务实际支持的兼容接口；外部服务必须使用 HTTPS；仅本机测试地址允许 HTTP。密钥不要写进仓库或命令历史。

- `RAGENT_EMBEDDING_BASE_URL` 和 `RAGENT_EMBEDDING_API_KEY`：必填；Base URL 使用百炼北京地域业务空间提供的 HTTPS 地址。
- `RAGENT_EMBEDDING_MODEL`：默认 `text-embedding-v4`，使用其默认 1024 维；更换模型需要使用新集合。
- `RAGENT_QDRANT_URL`：默认 `http://127.0.0.1:6333`。
- `RAGENT_QDRANT_COLLECTION`：默认 `linux_manual_en_v1`。
- `RAGENT_QDRANT_API_KEY`：可选，连接受保护的 Qdrant 服务时使用。
- `RAGENT_RETRIEVAL_STRATEGY`：默认 `context`，识别两种粒度后融合并补齐语境；`vector` 为单路向量检索。

集合记录 Embedding 模型名及基础地址的哈希，导入和检索都检查模型、地址、维度和余弦距离是否一致；缺少这些元数据的现有集合会被拒绝。接口不会自动清空或迁移集合。Embedding 单批最多 10 条文本，单条 UTF-8 文本最多 8192 字节；服务仍会按模型 token 上限验证输入。服务 URL 不接受嵌入的凭据和查询参数，HTTP 客户端不会跟随重定向。

## 组员启动 Qdrant

官方Qdrant镜像、命名卷、快照恢复和健康检查由[README](../README.md#首次部署)的脚本完成。
各部署机器共享同一发布版本；仅选择自建库时才读取本机手册。

## 当前机器的 Qdrant

当前机器已有官方 Qdrant 1.20.0 容器 `ragent-qdrant-official`，使用相同镜像摘要，REST 和 gRPC 端口仅映射到 `127.0.0.1`。它使用 Docker 命名卷 `ragent-linux-manual-qdrant`，挂载到容器内 `/qdrant/storage`，由 Docker 管理存储位置。容器配置为 `unless-stopped`，遥测已关闭。Docker 守护进程仍需运行。

Docker 服务已启用开机启动，docker0 使用与 Docker bridge IPAM 一致的
`172.17.0.1/16`。本机通过 `/etc/systemd/network/20-ragent-docker0.network` 持久化
静态地址并保留配置，重配置及地址删除后的恢复验证通过，Qdrant 6333 健康检查正常。
该配置只匹配 docker0；宿主机重启验收尚未完成。业务测量见[并发配置与测量](performance-concurrency.md)。
集合快照恢复已验证，完整数据目录备份恢复尚未验收。
不要让两个 Qdrant 容器同时挂载同一份数据。

当前命名卷已通过首版集合的容器重启与完整数据一致性验证：306 个点的 ID、载荷、向量、集合配置、
别名和查询结果一致。当前服务的数据存储仅依赖命名卷。

百炼的接口参数和地域地址以[官方文档](https://help.aliyun.com/zh/model-studio/embedding-interfaces-compatible-with-openai)为准。
选择独立自建集合并配置好服务后，可同步本机手册并查询：

```bash
.venv/bin/ragent-manual import --all
.venv/bin/python -m rag search '如何列出目录中的文件？' --limit 5
```

保留的旧评测集合 `linux_manual_v4` 使用百炼北京地域 `text-embedding-v4` 和 Qdrant 1.20.0，包含默认 8 本手册的 1456 个检索单元，已核对 ID、来源与数量。重复导入通过稳定块 ID 覆盖，避免重复条目。完整语料中，“如何修改用户密码？”首条来源为 passwd(1)，“如何列出目录中的文件？”首条来源为 ls(1)。该小样本不代表全面检索质量。多粒度分数为排名融合相关性，单路向量分数为余弦相似度，均不是概率；当前没有配置相关度阈值，非空集合可能对无关问题也返回结果，使用方必须判断证据是否足够。

## 已执行的本地检查

```bash
.venv/bin/python -m unittest discover -s tests/rag -v
```

测试使用受控 HTTP 服务验证批次、重复导入、版本冲突、检索字段、集合不匹配、
认证、限流和超时。在线检索、模型和 C HTTP 适配测试见[验证说明](testing.md)。
测试通过不证明语义检索质量。

## 首版知识库快照

首版 `linux-manual-v1` 本机交付文件位于 `artifacts/knowledge-base/linux-manual-v1-osejvh4r/`，包含集合快照、`manifest.json` 和 `SHA256SUMS`。该目录已加入 Git 忽略规则，快照暂未上传；清单包含 Qdrant 1.20.0、模型名、向量维度、分块规则与脚本哈希、手册来源、发行包版本及版权文件路径。版权文件路径是溯源线索，不代表已经完成向组员分发的许可审查。

导出时通过 Qdrant 的 `POST /collections/linux_manual_v1/snapshots?wait=true` 创建集合快照，并以返回的快照名从 `GET /collections/linux_manual_v1/snapshots/{快照名}` 下载；核对下载文件的 SHA-256 和返回的校验值与大小。清单需要同步记录集合配置、来源元数据和分块脚本的 SHA-256，并为快照和清单生成 `SHA256SUMS`。确认本地文件有效后，只删除本次创建的服务端临时快照，不删除集合或其他快照。

校验现有交付文件：

```bash
cd artifacts/knowledge-base/linux-manual-v1-osejvh4r
sha256sum -c SHA256SUMS
```

恢复前应确认本地 Qdrant 使用 1.20.0、已备份原数据，并确认目标集合不存在：上传恢复会覆盖同名集合，不能在现有数据上盲目执行。使用独立的空 Qdrant 后，从快照文件所在目录执行：

```bash
curl --noproxy '*' -fsS -X POST -F 'snapshot=@linux_manual_v1.snapshot' \
  'http://127.0.0.1:6333/collections/linux_manual_v1/snapshots/upload?priority=snapshot&wait=true'
```

上述恢复流程已在独立临时 Qdrant 1.20.0 容器中验证；恢复后集合配置和模型元数据，以及全部 306 个分块的 ID、载荷和向量与原集合一致。Qdrant 对跨版本快照恢复有限制，详见[官方快照文档](https://qdrant.tech/documentation/operations/snapshots/)。

快照包含手册文本、向量和集合元数据，但不包含 API Key；查询时仍需配置有权限的百炼密钥，并使用与原集合相同的模型及 Base URL。清单只记录地址哈希，不记录 Base URL。后续手册、分块规则或模型改变时应发布新版本快照和清单，不覆盖现有交付文件；组员收到快照前应先完成来源许可和分发范围确认。

## 检索评测

评测集、方法、真实基线和人工复核结果见[检索评测 v1](rag-evaluation-v1.md)。先按本文配置 Embedding 与 Qdrant 环境变量，再从仓库根目录运行：

```bash
.venv/bin/python -m tools.evaluate_rag --dataset tests/rag/evaluation_v1.json
```

输出包括每个问题的来源、分数和受限摘录，以及来源级统计；评测只读 Qdrant，但会调用百炼 Embedding 并产生 API 用量。可使用 `--output` 保存到新文件；文件已存在时拒绝覆盖。`artifacts/evaluation/` 已被 Git 忽略。服务出错时报告中保留失败计数，进程返回非零状态。

### 证据块对比评测

[证据块检索对比 v1](rag-evidence-v1.md)记录了基线和实验性来源过滤的真实结果。配置好百炼和 Qdrant，确保首版快照在本机，然后从仓库根目录运行：

```bash
RAGENT_QDRANT_COLLECTION=linux_manual_v1 RAGENT_RETRIEVAL_STRATEGY=vector \
.venv/bin/python -m tools.evaluate_evidence --dataset tests/rag/evidence_v1.json
```

评测会核对快照哈希、集合点数和标注来源；默认只打印报告，不修改 Qdrant 或快照。每个问题调用一次百炼 Embedding，会产生 API 用量。可用 `--snapshot` 指定已校验的首版快照，`--output` 写入不存在的报告文件。命令来源过滤仅用于实验，不是 Agent 可调用工具或生产默认策略。

## 当前质量与检索策略

默认 `multi-v4` 导入规则为每份手册建立段落与独立条目两种粒度。检索只生成一次查询
向量，分别取两种粒度各前 20 条，按原文位置关联、融合排名并补齐相关语境，返回最多
5 条证据。正文最多 1800 字符，保留锚点和内部引用块 ID；更新集合后重启 Python 服务。

全量英文库的25道中英文来源级评测命中23/25，原有24道问题命中原指定来源22/24。
复核发现部分结果属于有效替代手册；原始命中统计保持不变，不把替代来源重计为原来源命中。
来源命中不等于答案正确率。真实客户端已验证4个RAG/AGENT主流程，以及替代来源和证据不足的回答。
已知“标准信号与实时信号对比”的自然语言提问未召回signal(7)；该正文已入库，模型会说明本次证据不足。
详细方法、耗时和限制见[扩充验收](knowledge-base-checkpoint.md)。

八本手册的固定证据基线见[多粒度评测](rag-evaluation-v4.md)，其标注不直接用于英文全量库的覆盖率计算。
显式小集合实验仍可使用其他分块规则，须选择独立集合。

## 在线 Agent 检索入口

按上文导出环境变量，按 README 安装项目后运行：

```bash
.venv/bin/ragent-server --model deepseek --retrieval qdrant
./build/agent-server --config config/agent.json
./build/agent --timeout-ms 130000 --mode rag --query '如何列出目录中的文件？'
```

RAG 强制先检索，AGENT 可由模型自主调用检索工具，来源与 chunk_id 在客户端展示。
检索适配器只读集合。服务总时限默认 120 秒，底层检索 HTTP 时限为 20 秒；
异步取消不终止已开始的同步线程请求。必需检索失败时 RAG 返回上游错误。
使用 `--model mock` 可验证真实检索加模拟回答，不能据此评估模型回答质量。


在线服务启动时校验集合身份；全量英文库按需取上下文，小集合使用只读索引。
两种粒度的候选通过Qdrant批量查询取得。更新集合或切换模型后须重启服务，
不要在服务运行期间替换同名集合。
