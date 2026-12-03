# Linux 知识库

默认部署使用发布的预构建英文手册快照，下载官方Qdrant镜像后恢复到Docker命名卷，
不扫描部署机器的手册，也不重复支付全量向量化费用。日常查询Embedding和回答模型仍需配置。
标准库来源于构建主机的默认英文man1至man9，涵盖扩展章节，不按主题筛选；
各手册保留来源与软件包版本，内容不保证与部署机器安装的软件版本完全相同。

默认集合`linux_manual_en_v1`，百炼`text-embedding-v4`，1024维，Cosine距离。
当前版本5772份正文、362973个分块；构建和召回限制见[发布验收](release.md)。

## PDF 与 Markdown 入库

维护者可将本地目录中的文本型PDF和UTF-8 Markdown导入独立文档库。
不修改现有man集合和快照；RAG及AGENT每次仅生成一次查询向量，分别检索两库，
每库默认最多5条证据，不混排两种检索分数。模型回答和客户端来源包含文件名及页码、标题或行范围。

### 客户端管理

同机部署后，在文档所在目录运行 `ragent`。`.env.example` 预设文档库为
`ragent_workspace_docs`。如果已有 `.env` 使用其他配置，请核对后重启服务。

~~~text
/docs list
/docs import ./设备手册.pdf
/docs import ./项目资料
/docs update <编号> ./新版设备手册.pdf
/docs remove <编号>
/docs help
~~~

导入自动识别文件和目录。已有记录用 `update` 加列表中的完整编号显式替换，文档编号保持不变。
变更前显示目标、片段数和预计新增向量字符数，确认后原子发布。删除会移除活跃索引里的整份文档，
磁盘原件和保留的历史代际仍可存在。发布后无需重启即可检索新版本。

指令只管理当前服务配置的文档库。未指定名称、留空或指定 `linux_documents_v1` 时禁用管理。
本入口适用于客户端和服务同机运行的部署，客户端文件无需上传。

### 目录镜像同步

交互式管理和下方镜像同步可选用不同集合。镜像同步会用指定目录覆盖整库清单，
日常增删单个文件请使用 `/docs`。

更新依赖并构建后，在项目根目录加载可信配置，先预览，再确认导入：

```bash
set -a
source .env
set +a
.venv/bin/ragent-documents import --root /绝对路径/knowledge --dry-run
.venv/bin/ragent-documents import --root /绝对路径/knowledge --yes --max-new-characters 200000
```

`--dry-run`会解析文档并读取Qdrant当前清单，但不调用Embedding、不写入Qdrant。
正式导入先显示新增、修改、删除及新增向量字符数；不加`--yes`时要求终端确认，
非交互输入不会自动批准。字符数不是Token或最终费用；示例预算须按本次预览调整。
导入仍使用`.env`中的Embedding服务，可能产生调用费用，不调用DeepSeek。
部署模板的文档别名为 `ragent_workspace_docs`；未设置时回落到 `linux_documents_v1`。
可用 `RAGENT_DOCUMENTS_COLLECTION` 指定其他名称，
不能与man集合同名，也不能复用普通集合名。一个别名作为一个源目录的镜像，
不要轮流用不同内容的目录导入同一别名。

每次成功导入自动同步整个目录：删除或重命名源文件会清理旧索引；空目录会清空文档库，
预览会列出删除项。首次空目录不创建集合。重复导入没有变化时不调用Embedding，
更新或重命名时复用相同文本的缓存向量；改变模型、服务端点或解析版本时重新核对缓存。
源文件在导入期间应保持不变；离线导入采用单维护者、本机串行方式，不支持多主机同时写同一别名。

解析、预算检查和新集合写入全部完成后才原子切换别名，保留上一代完整索引，
下一次成功发布后清理更旧代次。正常写入失败不影响旧索引。
如果别名切换响应丢失，可能已发布成功，工具会报错并保留新集合，需检查别名指向后重试；
不会删除可能正在服务的新集合。向量及分块缓存默认位于`~/.cache/ragent/documents`，
可用`--cache-dir`修改；不要将缓存、模型密钥或私人文档提交到Git。

范围与限制：

- 支持`.pdf`、`.md`、`.markdown`，扩展名不区分大小写；Markdown接受UTF-8 BOM。
- PDF按页分块，不跨页；Markdown保留标题路径，行号指向包含证据的源块，代码和表格优先保留完整结构。
- 不做OCR、图片识别或链接下载，不执行代码块；纯扫描件、加密及损坏PDF报错，整个导入不发布。
  混合PDF中的无文字页会明确报告，图像内容不进入索引。复杂多栏和表格的PDF提取结果需要人工核对。
- 每文件最多50 MiB、PDF最多1000页、提取正文最多16 MiB；解析进程限制1 GiB地址空间和120秒，
  最终分块不超过6000 UTF-8字节。过长标题或表头无法合理分块时明确报错，不静默丢弃。
- 不跟随符号链接；目录不可读、解析失败或Embedding/Qdrant故障不会发布不完整镜像。
- 尚未导入文档库时正常使用man。成功导入或更新后下一次查询可见，无需重启服务；
  文档库已存在但损坏或模型身份不匹配时明确报错，不伪装成无匹配片段。

联合检索评测可复用现有工具：

```bash
.venv/bin/ragent-evaluate --documents --dataset /路径/evaluation.json \
  --output artifacts/document-evaluation.json
```

评测集沿用`version`、`cases`结构，每题包含`id`、`query`、`expected_sources`，并增加
`source_type`（`man`、`pdf`或`markdown`）。预期来源填写完整定位标签，例如`guide.pdf，第3页`。
报告分别计算各类型的Hit@5，并单独记录最多10条联合证据是否命中；联合结果不是全局Top5排序。
该命令每题调用一次真实Embedding，会产生相应用量；受控夹具测试仅证明解析与检索链路，
不能代表真实模型语义命中率。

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
  --output artifacts/knowledge-base/english-YYYYMMDD --release english-YYYYMMDD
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
日常启动复用现有快照。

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
test -f .env || cp .env.example .env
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

## 存储与验证

官方Qdrant镜像、命名卷、快照恢复和健康检查由[README](../README.md#首次部署)的脚本完成。
集合数据保存在Docker命名卷`ragent-linux-manual-qdrant`，挂载到容器`/qdrant/storage`。
原始man目录无需复制或挂载进Qdrant；向量缓存仅用于维护者后续增量构建。
不要让两个Qdrant实例同时挂载同一份数据。

当前数据规模、来源级评测和真实回答结果统一见[发布验收](release.md#数据与检索)。
来源命中不等于答案正确率；多粒度分数是排名融合分数，单路向量分数是余弦相似度，
均不表示概率。没有通用相关度阈值，非空集合可能返回与问题无关的结果，Agent仍须判断证据是否充分。

来源级评测使用当前英文库标注：

```bash
.venv/bin/python -m tools.evaluate_rag --dataset tests/rag/evaluation_english_v1.json
```

评测只读Qdrant，但调用百炼Embedding并产生用量。报告保留失败计数，失败时返回非零状态；
`--output`只能写入不存在的文件，建议保存在已忽略的`artifacts/evaluation/`。
原有八本手册的固定标注和对照工具继续用于回归，依赖对应语料、集合和缓存，
不能把它们的结果当作英文全量库的覆盖率。工具及前置条件见[工具说明](../tools/README.md#知识库评测工具)。

## 在线 Agent 检索入口

服务与交互客户端按[README](../README.md)启动；客户端输入`/rag`进入强制检索模式，
或在默认 AGENT 模式下由模型自主选择检索工具。在线文档检索仅保留余弦分数至少为 0.45 的候选，
手册仍按原有策略检索。回答正文用 `[证据N]` 引用片段，末尾按首次引用顺序展示对应来源和
`chunk_id`。重复引用只列一次，无效编号和未引用的候选不会进入来源列表。
检索适配器只读集合，不在请求中入库。

服务总时限默认 120 秒。在线检索使用异步 HTTP，单次调用受依赖超时和请求剩余时限共同约束。
必需检索失败时RAG返回上游错误。使用`--model mock`可验证真实检索加模拟回答，
不能据此评估模型回答质量。更新集合或切换模型后须重启服务，不要在服务运行期间替换同名集合。
自动化回归的运行方法与范围见[验证说明](testing.md)。
