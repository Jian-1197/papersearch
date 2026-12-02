---
name: paperx
description: 需要搜索、下载、深读学术论文时使用——多源并发搜索（默认 arXiv/OpenReview/Europe PMC/OpenAlex/Crossref 5 源，按需支持 CORE/Zenodo）、下载 PDF/LaTeX/HTML、读取 arXiv 完整 LaTeX 源码与插图渲染、提取 HTML 表格、权威编号与 Zotero 元数据定版校验（resolve）、查引文图（谁引用了它/它引用了谁）、批量检索、主题订阅追踪新论文。适用于用户给出 arXiv id、DOI、PMID/PMCID，或要求"找论文""下载这篇""读原文/看表格/渲染插图""存进 Zotero / 核验正式期刊编号""谁引用了这篇""批量搜一批关键词"的任务。
---

# paperx 学术文献 CLI

## 前置检查

```bash
paperx --version
paperx sources          # 查看可用源、角色分工（default-search vs opt-in）、host 及是否需要 key
paperx config list      # 确认 email 是否已配置
```

- **未配置 `email` 时，DOI 论文会跳过 Unpaywall**（表现类似无开放版本）。首次使用提示用户配置：
  ```bash
  paperx config set email you@example.org
  ```
- 若 `paperx` 命令不存在，不要自行执行安装，把安装命令给用户。

## 常用命令

```bash
# ⚠ 同一时刻只跑一个 paperx 进程（见「注意事项」）

# 搜索（默认 5 源：arxiv,openreview,europepmc,openalex,crossref；core/zenodo 仅按需 -s 指定）
paperx search "attention is all you need" -s arxiv,crossref -n 5
paperx search "graph neural networks" --year 2020-2025 --fields title,venue,doi,year   # --year 支持 2024 / 2020-2025 / 2022- / -2024
paperx search "transformer" --sort citations --min-citations 100 --year 2020-          # 去重后按引用/日期排序（arxiv/openreview/zenodo 自身无引用数，按富化后 citations 过滤）
paperx search "gnn" --sort date --json
paperx search "gnn" --merge-fuzzy                    # 仅 search 支持：额外按归一化完整标题+第一作者姓氏跨源合并（收益有限，search-batch 未接入）
paperx search "gnn" --fail-on-source-error          # 有源失败时退出 3

# 单源原生 --filter 速查（仅限单源 openalex / crossref，多源或其它源报错退 1；ACM 论文用 crossref + prefix:10.1145；更多字段见 reference.md）
paperx search "diffusion" -s openalex --filter "is_oa:true,type:article,cited_by_count:>100"    # OpenAlex 常用：is_oa:true、type:article|preprint|review、cited_by_count:>100、primary_location.source.issn:<ISSN>
paperx search "graph learning" -s crossref --filter "type:journal-article,has-abstract:true"   # Crossref 常用：type:journal-article / type:proceedings-article（多值重复键逗号拼装）、prefix:10.1145（ACM）、prefix:10.1109（IEEE）、issn:<ISSN>、has-abstract:true

# 批量检索（几十条查询用这个，不要循环调 search）
paperx search-batch queries.json -o results.json
paperx search-batch queries.json -o results.json --fail-on-source-error
paperx search-batch queries.json -o results.json --fresh

# 下载到本地缓存（默认同时尝试 latex + html + pdf）
paperx fetch 1706.03762
paperx fetch 10.1038/nature12373 --pdf --json
paperx fetch 10.1093/bib/bbad467 --pdf --deep --json  # 默认仅查直链+Unpaywall，加 --deep 再查 CORE/EuropePMC/OpenAIRE
paperx fetch 1706.03762 --pdf -f                    # 忽略缓存强制重取

# 深读 arXiv：LaTeX 源码（默认，无损保留表格/公式/引用）
paperx tex 1706.03762                               # 拼接后的完整 LaTeX 源码
paperx tex 1706.03762 --files                       # 包内文件与图片清单（vector/raster）
paperx tex 1706.03762 --render 4 --output fig4.png  # 将第 4 张矢量图渲染为 PNG（光栅图默认按原格式导出）
paperx tex 1706.03762 --offset 12000                # 分页续读
paperx tex 1706.03762 --extract ./src               # 解包到目录

# 深读 arXiv：HTML 渲染（展开后的矩形表格与图片 URL）
paperx html 1706.03762                              # Markdown 投影
paperx html 1706.03762 --table 2                    # 按序号/id/标题片段提取单表
paperx html 1706.03762 --files                      # 表格与图片清单
paperx html 1706.03762 --raw                        # 原始 HTML

# 权威编号定版、Zotero 结构化元数据与校验（默认自动升级 arXiv/preprint DOI 到正式发表版）
paperx resolve 1512.03385 10.1038/nature12373 --json # 输出 identifiers(含 magic_wand_id)、zotero 字段、verification 告警与 pdf_lookup_id
paperx resolve 1512.03385 --preprint                 # 强制保留预印本（不升级）
paperx resolve 1512.03385 -f --json                  # 忽略本地 META 缓存强制重查
paperx resolve zenodo:19108062 core:42 --json        # 支持 Zenodo / CORE 编号或 URL

# 引文图、主题订阅、缓存维护与配置
paperx graph 1706.03762 --references                # 它引用了谁（默认）
paperx graph 1706.03762 --cited-by -n 10            # 谁引用了它
paperx graph 10.1038/nature12373 --cited-by --filter "from_publication_date:2024-01-01"
paperx watch add "diffusion models" -s arxiv
paperx watch check
paperx store stats
paperx store gc -y                                  # 不加 -y 为干跑
```

## Zotero 建条目与联网核验（重要）

**严禁直接拿 `search` 的粗粒度 `doi`/`published_date` 给 Zotero 魔法棒或直接写库。** 建条目必须走 `paperx resolve <id> --json`：

1. **给用户手贴魔法棒**：只输出 `identifiers.magic_wand_id`（`magic_wand_kind`）。若 `publication_status == "accepted_no_doi"`（如无 Crossref DOI 的 OpenReview 顶会）或命中高风险身份/真伪冲突（`checks.magic_wand_suppressed == true`），`magic_wand_id` 会故意置空——此时不要硬贴旧 ID 或未核实 DOI，应先核验后再改用 `zotero` 结构化数据走 `zotero-local-api`。
2. **用 `zotero-local-api` 自动建条目**：直接使用 `zotero` 对象（字段已按 Zotero `itemTypeFields` 白名单过滤，优先采用 Crossref/Europe PMC/Zenodo 原生拆分的 `firstName`/`lastName`，并清洗了 JATS/HTML 标签）；PDF 附件优先用 `pdf_lookup_id` 走 `paperx fetch <pdf_lookup_id> --pdf --deep --json` 获取并上传（非正式版 PDF 建议在附件标题注明来源版本如 `arXiv Preprint PDF`）。
3. **遇怀疑必须联网核验（`chrome-devtools-mcp` / CDP MCP）**：
   - 检查 `verification.needs_verification`、`verification.verification_reason`（区分 `upstream_unavailable` 与 `data_issue` / `upstream_and_data`）与 `verification.warnings`。只要为 `true`（如 `SUSPICIOUS_DOI_PROVENANCE` / `SPARSE_DOI_PROVENANCE` 疑似假/劫持/零参考文献 DOI、`INSTITUTIONAL_AUTHOR_ANOMALY` 作者栏混入机构地址、`UNCORROBORATED_TITLE_UPGRADE` 无第二源证实的标题升级、`CROSS_CHECK_UNAVAILABLE` / `SINGLE_SOURCE_UNVERIFIED` 交叉核验缺失、`MULTIPLE_PUBLISHED_CANDIDATES` 会议/期刊多版本碰撞、`JOURNAL_REF_OR_COMMENT_UNRESOLVED` 预印本含录用线索但未匹配上正式版、`FUZZY_TITLE_MATCH`、`HEURISTIC_AUTHOR_SPLIT`、`TYPE_AMBIGUITY_*`、`CROSS_SOURCE_*_MISMATCH`、`ALL_CAPS_METADATA`、或 OpenReview 遇挑战报错），**禁止直接写入 Zotero**。
   - 使用 **`chrome-devtools-mcp`（CDP MCP）**打开 `verification.verification_urls`（DOI 落地页 / arXiv / OpenReview 论坛 / PubMed 页面），在真实浏览器中核对标题、作者姓名顺序、正式期刊/会议录名称、卷期页码与年份后再写入或提示用户。

## 读论文路由

**先 `tex`，取表格精确数字用 `html --table N`，非 arXiv 或无源码回退 `fetch --pdf --json`。**

| 需求 | 推荐命令 | 说明 |
|---|---|---|
| 正文、公式、引用 | `paperx tex <arxiv-id>` | 自动拼接 `\input`，表格/公式/`\cite` 无损 |
| **表格行列数值** | `paperx html <arxiv-id> --table N` | 已展开 `rowspan`/`colspan`、折叠多行表头、保留 `<br>`、最优值加粗/次优值下划线与表注；拿不准序号先 `--files` |
| 查看矢量插图 | `paperx tex <arxiv-id> --files` → `--render N` | `#` 序号与 `--render N` 一一对应；`kind=vector` 必须渲染再看（纯 TikZ 或无伴随 PDF 的 EPS 改看 PDF） |
| 图片链接 / 补全缺表 | `paperx html <arxiv-id> --files` | 给完整不截断的多子图绝对 URL；`kind=inline-svg` / `missing` 需回退 PDF |
| 非 arXiv / 无源码 | `paperx fetch <id> --pdf --json` | 从返回的 `artifacts.pdf.path` 直接读 PDF |

- `html --files` 标为 `size=image`（正文显示 `[table published as an image; no extractable cells]`）表示图片型表格（如有链接会附在正文与 JSON `urls` 中），需回到 `tex` 或 PDF 查看。
- `html` 正文里的 `[[latex-error: ...]]` 与 `warnings` 提示表示 LaTeXML 渲染失败，以 `tex` 原文为准；引用论文核心关键数值时，也可回查 `tex` 交叉核验。
- 超过 400 行的 HTML 表格会截断并附带提示，需完整行时改用 `html --raw` 或 `tex`。

## 批量检索（`search-batch`）

输入支持 JSON 数组或 JSONL，每项为字符串或对象：

```json
[
  {"id": "q1", "query": "multi-organ segmentation", "sources": ["arxiv", "openalex"], "limit": 8, "year": "2020-2025", "sort": "citations", "min_citations": 10, "timeout": 45},
  {"id": "q2", "query": "diffusion", "sources": "openalex", "filter": "is_oa:true,type:article"},
  "segment anything medical"
]
```

- 允许字段：`id`、`query`、`sources`、`limit`、`year`（单年或区间 `2020-2025` / `2022-` / `-2024`）、`timeout`、`sort`、`min_citations`、`filter`（未知字段会报错；省略 `id` 自动编号；CLI 亦支持 `--sort` / `--min-citations` 设全局默认；不支持 `--merge-fuzzy`）。
- 每条完成后原子落盘，状态区分 `ok`、`partial`（有结果但部分源失败）与 `error`（零结果且源失败），并记录结构化 `source_status`、`completed_at` 与 `retry_after`；重跑时 `ok` 永久复用缓存，`partial` 仅在全部失败源均有 `retry_after`（如配额冷却）且仍在冷却窗口内时复用，超时等无 `retry_after` 的 `partial` 与 `error` 自动重试；加 `--fresh` 强制全量重跑。

## 标识符与退出码

- **支持标识符**：arXiv（`1706.03762`、`1706.03762v3`、`hep-th/9901001`、`arxiv.org` URL）、DOI（`10.1038/...`、`doi:...`、`doi.org` URL）、OpenReview（`openreview:<id>`、`openreview.net/forum?id=...`）、Zenodo（`zenodo:<id>`、`zenodo.org/records/<id>`）、CORE（`core:<id>`、`core.ac.uk/works/<id>`）、PMID（裸数字或 `pmid:<id>`）、PMCID（`PMC...`）、OpenAlex（`W...`）。
- **仅 arXiv 支持 `tex` / `html`**；`graph` 仅接受 DOI / arXiv ID / OpenAlex W-ID（不接受标题）。
- **退出码**：`0` 成功（含正常完成但零结果，以及 `search` 有结果时的单源部分失败）｜`1` 用法/输入错误（含空查询）｜`2` 未找到、未识别标识符或格式不可用｜`3` 部分源失败或查询未完成（有结果时传 `--fail-on-source-error`、零结果且源失败、`search-batch` 有 `failed` 条目、`resolve` 混批含失败或全部上游故障、或 `graph` 遇配额/上游故障）｜`130` 中断。
- `--json` 写在子命令前后均可；用 `--fields` 直接筛列，无需 `jq`。

## 注意事项与已知陷阱

1. **严禁同时运行多个 `paperx` 进程**（最重要）：限流在进程内生效，多终端并行跑 `search`/`fetch` 或脚本里循环 `subprocess` 会突破 arXiv 3 秒 IP 限制，导致 429 或封 IP。多查询一律用 `paperx search-batch`；多批次串行等待上一批完成。
2. **Windows PowerShell 5.1 重定向坑**：`>` 默认写 UTF-16 LE，会导致下游 JSON 解析失败。存文件必须用 `| Out-File -Encoding utf8` 或 PowerShell 7。
3. **`graph --filter` 方向与 CLI flag 相反**：`--references`（它引了谁）/ `--cited-by`（谁引了它）以目标论文为主语；`--filter` 直接透传 OpenAlex 原生语法（如 `cites:W123` 表示引用了 W123 的论文）。
4. **`tex` 只拉取 LaTeX 一种 artifact**：不会顺带缓存 HTML/PDF；需要全量缓存请显式用 `paperx fetch`。
5. **arXiv 老论文 `/e-print/` 可能实际是 PDF**：若 `tex` 提示 `is a PDF, not a LaTeX source package`，改用 `html` 或 `fetch --pdf --json`（`fetch --json` 的 `format` 字段由字节魔数判定）。
6. **单源失败且仍有结果时默认返回 `0`，零结果且源失败返回 `3`**：失败源记录在 `errors` / `source_status` / `warnings`，表格区分为 `QUOTA` / `TIMEOUT` / `NET` / `HTTP4XX` / `HTTP5XX` / `ERR` 并在底部汇总；不影响其它源。脚本需在部分成功时也视为失败可加 `--fail-on-source-error`（`search` 与 `search-batch` 均支持）。明确返回配额重置窗口（如 OpenAlex）的源会缓存冷却时间到 `~/.paperx/quota.json`，冷却期内直接跳过并发出提示；配置新 key 或执行 `paperx config unset quota`（或 `<source>_quota`）可清除。
7. **`store gc` 默认干跑**：必须加 `-y` 才实际删除孤儿对象。
8. **`html --table` 序号从 1 开始**：若论文含无编号表，序号可能与标题编号错位，先跑 `--files` 确认。
9. **PowerShell 下请用 `$LASTEXITCODE` 判退出码**：直接运行 `pwsh -Command "paperx ..."` 时，若 `paperx` 向 `stderr` 输出了 warning，外层 `pwsh` 进程退出码可能变成 `1`，而 `$LASTEXITCODE` 才是 `paperx` 的真实退出码（如部分源失败时的 `3`）；脚本/CI 中应检查 `$LASTEXITCODE` 或先重定向 `stderr`。

## 常见报错速查

| 报错 / 现象 | 处理 |
|---|---|
| `Unpaywall was not queried` | 执行 `paperx config set email ...` 后重试 |
| `core` 缺失 + 429 | 等 1 分钟，或配置 `core_api_key` |
| `paperx:QUOTA` / `skipped: quota resets in ...` | OpenAlex 当日配额耗尽；等待提示时间后恢复，或 `paperx config set openalex_api_key ...`；需强制重试可执行 `paperx config unset openalex_quota` |
| `resolve` 报 `needs_verification: true` | 按 `verification.warnings` 提示，用 `chrome-devtools-mcp` 打开 `verification_urls` 联网核验正式期刊/版本/作者后再写 Zotero |
| `no artifact available` | 跑 `paperx fetch <id>` 看详细回退报告（区分付费墙、缺邮箱或无效 ID） |
| `LaTeX source / HTML rendering is only available for arXiv papers` | 正常：非 arXiv 改用 `paperx fetch <id> --pdf --json` |
| `is a PDF, not a LaTeX source package` / `no .tex files` / `has no LaTeX source` | 改用 `paperx html <id>` 或 `paperx fetch <id> --pdf --json` |
| `no table matching` | 按提示列表改用 `--table <id>` 或先跑 `--files` |
| preprint 的 `graph --references` 为空 | 换该论文正式出版版本的 DOI 重查 |

## 参数纪律

不要凭记忆猜参数或字段名。完整 `--help` 与 JSON 返回结构见同目录 [reference.md](reference.md)，不确定时直接运行 `paperx <command> --help`。
