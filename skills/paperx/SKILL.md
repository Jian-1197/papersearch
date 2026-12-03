---
name: paperx
description: 需要搜索、下载、深读学术论文或核验正式出版信息时使用。支持多源并发检索（默认 arXiv/OpenReview/Europe PMC/OpenAlex/Crossref，按需 CORE/Zenodo）、OA 回退下载 PDF/LaTeX/HTML、arXiv LaTeX 源码无损阅读与矢量插图渲染、HTML 表格精确提取、权威编号定版与 Zotero 结构化元数据及交叉核验（resolve）、引文图、批量检索与主题订阅；适用于用户给出 arXiv id、DOI、PMID/PMCID、OpenReview、Zenodo、CORE、OpenAlex 标识，或要求找论文、下载、读原文、看表格、渲染插图、存进 Zotero、核验期刊编号、查引用、批量检索的任务。
---

# paperx 学术文献 CLI

## 安装与前置检查

```bash
paperx --version          # 确认已安装；未安装时先看下方安装命令
paperx sources            # 可用源、角色（default-search / opt-in）、host、是否可选 key
paperx config list        # 确认 email 是否已配置
```

`paperx` 不存在时**不要自行安装**，把对应命令交给用户（需要 Python 3.11+）：

```bash
# 从 GitHub Releases 安装 wheel
uv tool install \
  "https://github.com/Jian-1197/papersearch/releases/download/<tag>/paperx-<version>-py3-none-any.whl"

# 或从 git 安装（[pdf] 额外启用 PDF 标题校验）
uv tool install "paperx[pdf] @ git+https://github.com/Jian-1197/papersearch.git@<tag>"
```

- **未配置 `email` 时 DOI 论文会跳过 Unpaywall**（表现类似“无开放版本”）。首次使用提示用户配置：
  `paperx config set email you@example.org`
- 配置键、环境变量与优先级（`PAPERX_<VAR>` > `<VAR>` > `~/.paperx/config.json`）见 [reference.md](reference.md#配置键与环境变量)。

## 常用命令

```bash
# ⚠ 同一时刻只跑一个 paperx 进程（见「注意事项」）

# 搜索：默认 5 源；core / zenodo 需 -s 显式启用
paperx search "attention is all you need" -s arxiv,crossref -n 5
paperx search "graph neural networks" --year 2020-2025 --fields title,venue,doi,year
paperx search "transformer" --sort citations --min-citations 100
paperx search "gnn" --sort date --json
paperx search "gnn" --merge-fuzzy              # 额外按归一化标题 + 第一作者姓氏合并跨源重复
paperx search "gnn" --fail-on-source-error     # 有源失败时退出 3

# 单源原生 --filter（仅限 -s openalex / -s crossref；多源或其它源报错退 1）
paperx search "diffusion" -s openalex --filter "is_oa:true,type:article,cited_by_count:>100"
paperx search "graph learning" -s crossref --filter "type:journal-article,has-abstract:true"

# 批量检索（几十条查询用这个，不要循环调 search）
paperx search-batch queries.json -o results.json
paperx search-batch queries.json -o results.json --fail-on-source-error
paperx search-batch queries.json -o results.json --fresh          # 忽略缓存全量重跑
paperx search-batch queries.json -o results.json --trust-empty    # 复用“零结果”缓存条目

# 下载到本地缓存（默认同时尝试 latex + html + pdf）
paperx fetch 1706.03762
paperx fetch 10.1038/nature12373 --pdf --json
paperx fetch 10.1093/bib/bbad467 --pdf --deep --json   # 默认只查直链 + Unpaywall
paperx fetch 1706.03762 --pdf -f                       # 忽略缓存强制重取

# 深读 arXiv：LaTeX 源码（无损保留表格 / 公式 / 引用）
paperx tex 1706.03762                               # 拼接后的完整 LaTeX
paperx tex 1706.03762 --files                       # 包内文件与图片清单（vector / raster）
paperx tex 1706.03762 --render 4 --output fig4.png  # 渲染第 4 张矢量图
paperx tex 1706.03762 --offset 12000                # 分页续读
paperx tex 1706.03762 --extract ./src               # 解包到目录

# 深读 arXiv：HTML 投影（展开后的矩形表格与图片 URL）
paperx html 1706.03762
paperx html 1706.03762 --table 2                    # 按序号 / id / 标题片段取单表
paperx html 1706.03762 --files
paperx html 1706.03762 --raw

# 权威编号定版、Zotero 元数据与核验（默认把 arXiv / preprint DOI 升级到正式发表版）
paperx resolve 1512.03385 10.1038/nature12373 --json
paperx resolve 1512.03385 --preprint                 # 强制保留预印本
paperx resolve zenodo:19108062 core:42 --json        # 支持 Zenodo / CORE 编号或 URL

# 引文图、主题订阅、缓存维护与配置
paperx graph 1706.03762 --references                 # 它引用了谁（默认）
paperx graph 1706.03762 --cited-by -n 10             # 谁引用了它
paperx graph 10.1038/nature12373 --cited-by --filter "from_publication_date:2024-01-01"
paperx watch add "diffusion models" -s arxiv
paperx watch check
paperx store stats
paperx store gc -y                                   # 不加 -y 为干跑
```

各参数的完整语义、`--help` 原文与 `--json` 字段见 [reference.md](reference.md)。

## 读论文路由

**先 `tex`；取表格精确数字用 `html --table N`；非 arXiv 或无源码回退 `fetch --pdf --json`。**

| 需求 | 推荐命令 | 说明 |
|---|---|---|
| 正文、公式、引用 | `paperx tex <arxiv-id>` | 自动拼接 `\input`，表格 / 公式 / `\cite` 无损 |
| **表格行列数值** | `paperx html <arxiv-id> --table N` | 已展开 `rowspan` / `colspan`、折叠多行表头、保留 `<br>`、最优值加粗 / 次优下划线；序号不确定先 `--files` |
| 查看矢量插图 | `paperx tex <arxiv-id> --files` → `--render N` | `#` 序号与 `--render N` 一一对应；`kind=vector` 必须渲染（纯 TikZ 或无伴随 PDF 的 EPS 改看 PDF） |
| 图片链接 / 补全缺表 | `paperx html <arxiv-id> --files` | 给完整不截断的多子图绝对 URL；`inline-svg` / `missing` 需回退 PDF |
| 非 arXiv / 无源码 | `paperx fetch <id> --pdf --json` | 直接读返回的 `artifacts.pdf.path` |

- `html --files` 显示 `size=image`（正文为 `[table published as an image; no extractable cells]`）表示图片型表格，需回 `tex` 或 PDF。
- `html` 正文中的 `[[latex-error: ...]]` 与 `warnings` 表示 LaTeXML 渲染失败，以 `tex` 原文为准；引用关键数值时可回查 `tex` 交叉核验。
- 超过 400 行的 HTML 表格会截断并提示，需要完整行时改用 `html --raw` 或 `tex`。

## Zotero 建条目与联网核验（重要）

**严禁直接用 `search` 的粗粒度 `doi` / `published_date` 建条目或喂给 Zotero 魔法棒。** 必须走 `paperx resolve <id> --json`：

1. **给用户手贴魔法棒**：只输出 `identifiers.magic_wand_id`（`magic_wand_kind`）。
   - `publication_status == "accepted_no_doi"`（如无 Crossref DOI 的 OpenReview 顶会）或 `checks.magic_wand_suppressed == true`（高风险身份 / 真伪冲突）时，`magic_wand_id` 会故意置空。
   - 此时不要硬贴旧 ID 或未核实 DOI，改用 `zotero` 结构化数据写入。
2. **用 Zotero 本地写入工具建条目**（如 `zotero-local-api`）：
   - 直接使用 `zotero` 对象：字段已按 Zotero `itemTypeFields` 白名单过滤，优先采用 Crossref / Europe PMC / Zenodo 原生 `firstName` / `lastName`，并清洗 JATS / HTML 标签。
   - PDF 附件优先用 `pdf_lookup_id` 走 `paperx fetch <pdf_lookup_id> --pdf --deep --json` 获取并上传；非正式版建议在附件标题注明来源（如 `arXiv Preprint PDF`）。
3. **`verification.needs_verification == true` 时必须联网核验**：
   - 先读 `verification.verification_reason`（`upstream_unavailable` / `data_issue` / `upstream_and_data`）与 `warnings[]` 的 `message`、`hint`、`severity`、`category`（`upstream` / `data`）。
   - 再用真实浏览器工具（如 `chrome-devtools-mcp`）打开 `verification.verification_urls`，核对标题、作者顺序、正式期刊 / 会议名、卷期页码与年份后**再写入**。
   - 告警码清单见 [reference.md](reference.md#核验告警码)。

## 批量检索（`search-batch`）

输入支持 JSON 数组或 JSONL，每项为字符串或对象：

```json
[
  {
    "id": "q1",
    "query": "multi-organ segmentation",
    "sources": ["arxiv", "openalex"],
    "limit": 8,
    "year": "2020-2025",
    "sort": "citations",
    "min_citations": 10,
    "timeout": 45
  },
  {"id": "q2", "query": "diffusion", "sources": "openalex", "filter": "is_oa:true,type:article"},
  "segment anything medical"
]
```

- 允许字段：`id`、`query`、`sources`、`limit`、`year`（`2024` / `2020-2025` / `2022-` / `-2024`）、`timeout`、`sort`、`min_citations`、`filter`（单源 openalex / crossref）、`merge_fuzzy`。
  - 未知字段报错；省略 `id` 自动编号；CLI 亦可用 `--sort` / `--min-citations` / `--merge-fuzzy` 设全局默认。
- 每条完成后原子落盘，`status` 为 `ok`（有结果且无源错）、`empty`（零结果且无源错）、`partial`（有结果但部分源失败）、`error`（零结果且源失败）或 `cached`，并记录 `source_status`、`completed_at`、`retry_after`。
- 续跑：
  - `ok` 永久复用。
  - `empty` 默认重查，`--trust-empty` 才复用。
  - `partial` 仅在全部失败源都有 `retry_after` 且仍在冷却窗口内时复用。
  - `error` 与无 `retry_after` 的超时条目自动重试。
  - `--fresh` 强制全量重跑。

## 标识符、退出码与冷却

- **支持标识符**：
  - arXiv：`1706.03762`、`1706.03762v3`、`hep-th/9901001`、`arxiv.org` URL
  - DOI：`10.1038/...`、`doi:...`、`doi.org` URL
  - OpenReview：`openreview:<id>`、`openreview.net/forum?id=...`
  - Zenodo：`zenodo:<id>`、`zenodo.org/records/<id>`
  - CORE：`core:<id>`、`core.ac.uk/works/<id>`
  - PubMed：PMID（裸数字或 `pmid:<id>`）、PMCID（`PMC...`）
  - OpenAlex：`W...`
- **命令适用范围**：
  - `tex` / `html` 仅支持 arXiv。
  - `graph` 仅接受 DOI / arXiv ID / OpenAlex W-ID，不接受标题与 PMID / PMCID。
  - `fetch` 的直链与 OA 回退只覆盖 arXiv / DOI / PMCID；`PMID`、`openreview:`、`zenodo:`、`core:`、`W...` 请先 `resolve` 取 `pdf_lookup_id` 或 DOI 再 `fetch`。
- **退出码**：`0` 成功（含正常完成但零结果，以及有结果时的单源部分失败）｜`1` 用法 / 输入错误（含空查询）｜`2` 未找到、未识别标识符或格式不可用｜`3` 部分源失败或查询未完成（见下）｜`130` 中断。
  - `search`：零结果且源失败必退 `3`；有结果时默认 `0`，加 `--fail-on-source-error` 才退 `3`。
  - `search-batch`：任一 `error` 条目必退 `3`；仅 `partial` 源错时默认 `0`，加 `--fail-on-source-error` 退 `3`。
  - `resolve`：全成功 `0`；混批含失败条目 `3`；全失败且均为标识符无效 / 未找到 `2`；全失败且含配额 / 超时 / 网络 / 上游故障 `3`。
  - `fetch` / `tex` / `html`：拿到产物 `0`；资源确实不存在 `2`；上游故障（超时、配额、网络、5xx、未确认的 403 等）`3`。
  - `graph`：404 或目标无引文关系 `2`；配额、超时、网络或 5xx `3`。
  - `watch check` 同 `search` 策略（支持 `--fail-on-source-error`）；`watch remove` / `config get` / `config unset` 未命中退 `2`。
- **冷却缓存**（`~/.paperx/quota.json`）：
  - 明确返回配额重置窗口的源（如 OpenAlex）会缓存冷却时间，冷却期内直接跳过并提示。
  - 连续 2 次 `HTTP 401/403/406` 会触发约 10 分钟本地冷却（`source_status.kind == "http_4xx"` 且带 `skipped: true`）。
  - 清除：`paperx config unset quota`（全部）或 `paperx config unset <source>_quota`（单源）；更新对应 key / email 会自动失效该源冷却。

## 注意事项与已知陷阱

1. **严禁同时运行多个 `paperx` 进程**（最重要）：
   - 限流在进程内生效，多终端并行跑 `search` / `fetch`，或脚本里循环 `subprocess`，会突破 arXiv 3 秒 IP 限制，导致 429 或封 IP。
   - 多查询一律用 `paperx search-batch`；多批次串行等待上一批完成。
2. **Windows PowerShell 两个坑**：
   - 5.1 的 `>` 默认写 UTF-16 LE，存 JSON 必须用 `| Out-File -Encoding utf8` 或 PowerShell 7。
   - `paperx` 向 `stderr` 输出 warning 时外层 `pwsh` 退出码可能变成 `1`，脚本 / CI 应读 `$LASTEXITCODE`（或先重定向 `stderr`）。
3. **`graph --filter` 方向与 CLI flag 相反**：`--references`（它引了谁）/ `--cited-by`（谁引了它）以目标论文为主语；`--filter` 直接透传 OpenAlex 原生语法（如 `cites:W123` 表示引用了 W123 的论文）。
4. **`tex` 只拉取 LaTeX 一种 artifact**：不会顺带缓存 HTML / PDF；需要全量缓存请显式用 `paperx fetch`。
5. **arXiv 老论文 `/e-print/` 可能实际是 PDF**：若 `tex` 提示 `is a PDF, not a LaTeX source package`，改用 `html` 或 `fetch --pdf --json`（`fetch --json` 的 `format` 由字节魔数判定）。
6. **`store gc` 默认干跑**：必须加 `-y` 才实际删除孤儿对象。
7. **`html --table` 序号从 1 开始**：若论文含无编号表，序号可能与标题编号错位，先跑 `--files` 确认。

## 常见报错速查

| 报错 / 现象 | 处理 |
|---|---|
| `Unpaywall was not queried` | 执行 `paperx config set email ...` 后重试 |
| `core` 缺失 + 429 | 等 1 分钟，或配置 `core_api_key` |
| `<source>:QUOTA` / `skipped: quota resets in ...` | 该源配额耗尽：等提示时间，或配置对应 `*_api_key`；需强制重试执行 `paperx config unset <source>_quota` |
| `HTTP 403` / `skipped: HTTP 403 repeated N times; cooling down` | 出版商拦截或源拒绝：配置 `email` 后可区分“确认付费墙”；本地冷却可 `paperx config unset <source>_quota` |
| `resolve` 报 `needs_verification: true` | 按 `warnings[].hint` 用浏览器工具打开 `verification_urls` 核验后再写 Zotero |
| `nothing fetched` / `no retrievable copy found` | 跑 `paperx fetch <id> --pdf --json` 看 `notes`（区分付费墙、缺邮箱或无效 ID） |
| `LaTeX source is only available for arXiv papers` | 正常：非 arXiv 改用 `paperx fetch <id> --pdf --json` |
| `is a PDF, not a LaTeX source package` / `no .tex files` | 改用 `paperx html <id>` 或 `paperx fetch <id> --pdf --json` |
| `no table matching` | 按提示列表改用 `--table <id>` 或先跑 `--files` |
| preprint 的 `graph --references` 为空 | 换该论文正式出版版本的 DOI 重查 |

## 参数纪律

不要凭记忆猜参数或字段名。完整 `--help`、`--json` 结构、配置键表、告警码与退出码矩阵见同目录 [reference.md](reference.md)；不确定时直接运行 `paperx <command> --help`。
