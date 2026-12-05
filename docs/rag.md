# 用户文档知识库

首次部署从空库启动。需要 Linux 参考资料时可以下载：

- [The Linux Command Line 免费 PDF](https://linuxcommand.org/tlcl.php)，覆盖命令与 Shell。
- [Debian Reference 官方 PDF](https://www.debian.org/doc/manuals/debian-reference/debian-reference.en.pdf)，覆盖系统管理和网络。

下载后在客户端执行 `/docs import ./文件名.pdf`。首次导入会消耗 Embedding 额度，确认前会显示预计新增字符数。
交互终端在同一行刷新解析或写入进度及耗时。索引校验和发布完成后，文档才可检索。
空库查询直接显示导入指引；导入后无需重启。

## PDF 与 Markdown 入库

可导入文本型 PDF 或 UTF-8 Markdown。每次检索返回最多 5 条证据。正文的 `[1]` 等编号
对应末尾的文件名与页码或章节，同一位置合并显示。Markdown 无章节时使用行号。

`/rag` 通常按本轮问题检索。明确指代上一轮主题时，检索会带上最近一条用户问题。
简短问题首轮未命中时，可补充上一问的相关主题或已知术语的常见含义，再查一次。
查询本机实时状态或实际操作工作区请用 `/agent` 或 `/cmd`。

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

指令只管理当前服务配置的文档库。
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
默认的文档别名为 `ragent_workspace_docs`。
可用 `RAGENT_DOCUMENTS_COLLECTION` 指定其他名称，
不能与旧手册集合同名，也不能复用普通集合名。一个别名作为一个源目录的镜像，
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
- 空库查询提示如何导入。成功导入或更新后下一次查询可见，无需重启服务；
  文档库已存在但损坏或模型身份不匹配时明确报错，不伪装成无匹配片段。

文档检索评测可复用现有工具：

```bash
.venv/bin/ragent-evaluate --dataset /路径/evaluation.json \
  --output artifacts/document-evaluation.json
```

评测集沿用`version`、`cases`结构，每题包含`id`、`query`、`expected_sources`，可选标明
`source_type`（`pdf` 或 `markdown`）。预期来源填写完整定位标签，例如`guide.pdf，第3页`。
报告计算文档来源 Hit@5，并按 PDF 和 Markdown 汇总。
该命令每题调用一次真实Embedding，会产生相应用量；受控夹具测试仅证明解析与检索链路，
不能代表真实模型语义命中率。

## 升级

保留已有 Qdrant 卷和文档库。若原先配置了 `RAGENT_DOCUMENTS_COLLECTION`，沿用其值。
若旧版依靠缺省值使用 `linux_documents_v1`，请显式设置该名称再重启，即可沿用原文档和编号。
升级不会删除旧手册集合 `linux_manual_en_v1`，在线查询仅访问当前用户文档库。
