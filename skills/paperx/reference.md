# paperx CLI 参考手册

> 由 `paperx --help` 与各子命令 `--help` 实时采集（paperx 0.1.0）。
> 参数不确定时以本文为准；再不确定就实时跑 `paperx <command> --help`。

## paperx --help

```
usage: paperx [-h] [--version] [--json] <command> ...

Unified academic paper CLI: multi-source search plus deep arXiv reading.

positional arguments:
  <command>
    search      search academic sources
    search-batch
                run a resumable JSON/JSONL query batch
    sources     list available sources
    fetch       download a paper into the store
    tex         show a paper's complete LaTeX source
    html        show a paper's arXiv HTML rendering (Markdown projection)
    resolve     resolve authoritative IDs and Zotero metadata
    graph       one hop of the citation graph
    watch       save a topic and check it later
    store       inspect or clean the artifact store
    config      read or write the user config

options:
  -h, --help    show this help message and exit
  --version     show program's version number and exit
  --json        emit machine-readable JSON instead of tables

Run 'paperx <command> --help' for command-specific options.
```

## paperx search --help

```
usage: paperx search [-h] [--json] [-s SOURCES] [-n LIMIT]
                     [--fail-on-source-error] [--year YEAR]
                     [--sort {relevance,citations,date}] [--min-citations N]
                     [--filter FILTER] [--timeout TIMEOUT] [--merge-fuzzy]
                     [--fields LIST]
                     query

positional arguments:
  query                 search query

options:
  -h, --help            show this help message and exit
  --json                emit machine-readable JSON instead of tables
  -s SOURCES, --sources SOURCES
                        comma-separated source names (default: all)
  -n LIMIT, --limit LIMIT
                        results per source
  --fail-on-source-error
                        exit 3 if any requested source failed (useful in
                        scripts)
  --year YEAR           restrict by publication year or range (YYYY, YYYY-
                        YYYY, YYYY-, -YYYY)
  --sort {relevance,citations,date}
                        post-dedupe sort order (default: relevance;
                        arxiv/openreview/zenodo lack native citations)
  --min-citations N     keep papers with at least N post-dedupe citations
                        (enriched across sources)
  --filter FILTER       native upstream filter for a single source only
                        (openalex, crossref)
  --timeout TIMEOUT     per-source timeout in seconds
  --merge-fuzzy         also merge records sharing normalized title and first-
                        author surname
  --fields LIST         comma-separated paper fields to keep (e.g.
                        title,doi,year)
```

### `search` 增强参数说明

- **`--year`**：同时支持单年（`2024`）与年份区间（`2020-2025`、`2022-`、`-2024`；区间非法或 `start > end` 退出码 `1`）。自动翻译到全部已注册源（arXiv `submittedDate`、OpenAlex `publication_year`、Crossref `from-pub-date`/`until-pub-date`、Europe PMC `PUB_YEAR`、CORE `yearPublished`、Zenodo `publication_date`、OpenReview 客户端年份过滤）；默认搜索 5 源（`arxiv,openreview,europepmc,openalex,crossref`），`core` 与 `zenodo` 需通过 `-s` 显式启用。
- **`--sort` 与 `--min-citations`**：严格在跨源去重合并（`dedupe`）**之后**执行，不改变 first-wins 主身份（`source`/`paper_id`/`pdf_url` 仍由源优先级决定；遇到预印本与正式版合并时，会同步升级 `title`、`authors` 与 `published_date`）。`arxiv` / `openreview` / `zenodo` 自身不提供引用数，因此过滤与排序读取的是去重富化后的 `citations`。指定 `--sort citations` 或 `--min-citations` 时，文本表格会自动追加 `cited` 列（`--json` 不受影响）。
- **`--filter`**：仅支持单源 `openalex` 或 `crossref`（多源或其它单源一律报错并退出 `1`；ACM 论文用 `-s crossref --filter "prefix:10.1145"`）。若上游因字段/语法错返回 HTTP 400，会在 `errors`/`warnings` 中给出上游报错摘要。
- **`--merge-fuzzy`**：仅 `search` 支持（未接入 `search-batch`）。因真实跨源重复常卡在缺少作者或 DOI，开启后对多数查询收益有限，默认保持关闭。

## paperx search-batch --help

```
usage: paperx search-batch [-h] [--json] -o OUTPUT [-s SOURCES] [-n LIMIT]
                           [--sort {relevance,citations,date}]
                           [--min-citations N] [--timeout TIMEOUT]
                           [--fail-on-source-error] [--fresh]
                           input

positional arguments:
  input                 JSON array or JSONL query file

options:
  -h, --help            show this help message and exit
  --json                emit machine-readable JSON instead of tables
  -o OUTPUT, --output OUTPUT
                        checkpoint/result JSON path
  -s SOURCES, --sources SOURCES
                        default comma-separated sources
  -n LIMIT, --limit LIMIT
                        default results per source
  --sort {relevance,citations,date}
                        default post-dedupe sort order (default: relevance)
  --min-citations N     default minimum post-dedupe citations
  --timeout TIMEOUT     per-source timeout
  --fail-on-source-error
                        exit 3 if any query has a source error (useful in
                        scripts)
  --fresh               ignore successful cached queries
```

- `search-batch` 条目允许字段：`id`、`query`、`sources`、`limit`、`year`（支持 `2024`、`2020-2025`、`2022-`、`-2024`）、`timeout`、`sort`、`min_citations`、`filter`（仅单源 `openalex`/`crossref`；不支持 `merge_fuzzy`）。
- 条目状态区分 `ok`、`partial`（有论文返回但部分源失败）与 `error`（零结果且源失败/异常），每条条目同步写入结构化 `source_status`、`completed_at` 与 `retry_after`；`stats.failed` 仅统计 `error`，`stats.partial` 单独计数（摘要行在 `stats.source_errors > 0` 时一并输出 `source error(s)`）。断点续跑永久复用 `ok`，仅在全部失败源均有 `retry_after` 且仍在冷却窗口内时复用 `partial`（窗口到期或无 `retry_after` 的超时/异常条目自动重取）。
- `search-batch` 退出码策略与 `search` 一致：存在 `failed` 条目时必退 `3`；无 `failed` 条目但有 `partial` 源错时默认退 `0`，加 `--fail-on-source-error` 时退 `3`。
- `cache_key` 规范化：`2024` / `"2024"` / `"2024-2024"` 统一归一化为整数 `2024`，区间字符串去除首尾空格；未传 `sort`/`min_citations`/`filter` 或保持默认 `sort="relevance"` 时保持与旧版 checkpoint 兼容。

## paperx sources --help

```
usage: paperx sources [-h] [--json]

options:
  -h, --help  show this help message and exit
  --json      emit machine-readable JSON instead of tables
```

## paperx fetch --help

```
usage: paperx fetch [-h] [--json] [--tex | --html | --pdf] [-f] [--deep]
                    identifier

positional arguments:
  identifier   arXiv id, DOI, PMID or PMCID

options:
  -h, --help   show this help message and exit
  --json       emit machine-readable JSON instead of tables
  --tex        LaTeX source only
  --html       HTML rendering only
  --pdf        PDF only
  -f, --force  ignore the cache and refetch
  --deep       also query CORE, Europe PMC and OpenAIRE when Unpaywall finds
               no copy
```

## paperx tex --help

```
usage: paperx tex [-h] [--json] [--files] [--entry FILE] [--extract DIR]
                  [--keep-comments] [--offset OFFSET] [--max-chars MAX_CHARS]
                  [--render N] [--output FILE] [--page PAGE] [--dpi DPI]
                  identifier

positional arguments:
  identifier            arXiv id (LaTeX source exists only for arXiv)

options:
  -h, --help            show this help message and exit
  --json                emit machine-readable JSON instead of tables
  --files               list package members and figures, no text
  --entry FILE          force the entry .tex file
  --extract DIR         unpack the package into DIR and stop
  --keep-comments       do not strip percent comments
  --offset OFFSET       start character for text mode
  --max-chars MAX_CHARS
                        maximum characters to emit
  --render N            render or export the N-th figure from --files
                        (1-based)
  --output FILE         where to write the rendered figure
  --page PAGE           page inside a multi-page figure file
  --dpi DPI             raster resolution for --render
```

## paperx html --help

```
usage: paperx html [-h] [--json] [--raw] [--files] [--table N]
                   [--offset OFFSET] [--max-chars MAX_CHARS]
                   identifier

positional arguments:
  identifier            arXiv id (HTML rendering exists only for arXiv)

options:
  -h, --help            show this help message and exit
  --json                emit machine-readable JSON instead of tables
  --raw                 emit the stored HTML untouched instead of a projection
  --files               list tables and figures, no body text
  --table N             show one table by position (1-based), id, or caption
                        text
  --offset OFFSET       start character
  --max-chars MAX_CHARS
                        maximum characters to emit
```

## paperx resolve --help

```
usage: paperx resolve [-h] [--json] [--preprint] [-f]
                      identifiers [identifiers ...]

positional arguments:
  identifiers           one or more identifiers (arXiv id, DOI, OpenAlex W-id,
                        OpenReview id/URL, Zenodo id/URL, CORE id/URL, PMID or
                        PMCID)

options:
  -h, --help            show this help message and exit
  --json                emit machine-readable JSON instead of tables
  --preprint            keep preprint metadata instead of upgrading to the
                        published version
  -f, --force           ignore cached metadata and query sources again
```

`resolve --json` 顶层返回 `stats`（`{total, succeeded, failed, cached, upgraded, needs_verification}`）与 `entries`，每个成功条目包含：
- `publication_status`：`published` | `accepted_no_doi` | `preprint` | `repository_item`
- `identifiers`：严格分离 `magic_wand_id`（`magic_wand_kind`）、`published_doi`、`preprint_doi`、`arxiv_id`、`pmid`、`pmcid`、`openalex_id`、`openreview_id`、`zenodo_id`、`core_id`（高风险冲突或可疑假 DOI 时 `magic_wand_id` 会被置空，同时保留 `published_doi` 与 `verification_urls` 供核验）
- `zotero`：按 Zotero `itemTypeFields` 过滤后的 `{itemType, creators, ...}`（优先保留 Crossref/Europe PMC/Zenodo 原生 `firstName`/`lastName`，清洗 JATS/HTML 标签，保留原始日期精度）
- `verification`：`{status, confidence, needs_verification, verification_reason, warnings, checks, verification_urls}`（`verification_reason` 为 `verified` | `upstream_unavailable` | `data_issue` | `upstream_and_data`；`warnings[].category` 区分 `upstream` 与 `data`；`checks` 含 `cross_check_status`、`upstream_degraded`、`data_warnings`、`magic_wand_suppressed`）；若 `needs_verification=true`，应通过 `chrome-devtools-mcp`（CDP MCP）核验 `verification_urls`
- `pdf_lookup_id`：传给 `paperx fetch <id> --pdf --deep --json` 获取 OA 附件的最佳 ID

## paperx graph --help

```
usage: paperx graph [-h] [--json] [--references | --cited-by] [-n LIMIT]
                    [--filter FILTER] [--max-requests MAX_REQUESTS]
                    [--timeout TIMEOUT]
                    identifier

positional arguments:
  identifier            DOI, arXiv id, or OpenAlex work ID

options:
  -h, --help            show this help message and exit
  --json                emit machine-readable JSON instead of tables
  --references          works this paper cites (default)
  --cited-by            works that cite this paper
  -n LIMIT, --limit LIMIT
                        results to return
  --filter FILTER       extra OpenAlex filter, e.g.
                        'from_publication_date:2024-01-01'
  --max-requests MAX_REQUESTS
                        request budget for the lookup (2-8)
  --timeout TIMEOUT     total budget in seconds
```

## paperx watch --help 及子动作

```
usage: paperx watch [-h] [--json] <action> ...

positional arguments:
  <action>
    add       save a topic
    list      show saved topics
    remove    delete a saved topic
    check     search saved topics for new papers

options:
  -h, --help  show this help message and exit
  --json      emit machine-readable JSON instead of tables
```

## paperx store --help 及子动作

```
usage: paperx store [-h] [--json] <action> ...

positional arguments:
  <action>
    stats     show size and counts
    gc        delete objects no index entry references

options:
  -h, --help  show this help message and exit
  --json      emit machine-readable JSON instead of tables
```

## paperx config --help 及子动作

```
usage: paperx config [-h] [--json] <action> ...

positional arguments:
  <action>
    list      show every configured value
    path      print the config file location
    get       print one value
    set       store one value
    unset     remove one value

options:
  -h, --help  show this help message and exit
  --json      emit machine-readable JSON instead of tables
```

`config list` / `config get` / `config set` 默认对 `*_key`、`*_token`、`*_secret`、`*_password` 键掩码输出（含 `--json`）；需要查看明文时可在 `config list` 或 `config get` 后传 `--reveal`。另外，`paperx config unset quota`（或 `<source>_quota`，如 `openalex_quota`）可清除 `~/.paperx/quota.json` 中的配额冷却缓存；更新对应 API key / email 时也会自动失效该源冷却。

## --fields 可用字段（search）

`title` `authors` `year` `venue` `doi` `paper_id` `source` `published_date`
`citations` `pdf_url` `url` `abstract` `categories` `keywords`

`year` 是从 `published_date` 派生的（不用自己切字符串）。

## --filter 扩展速查表（单源透传）

仅限 `-s openalex` 或 `-s crossref`（多源或其它单源报错退 `1`）。多条件用英文逗号 `,` 表示 **AND**；同字段多值 **OR** 在 **OpenAlex** 用竖线 `|`（如 `type:article|review`），而在 **Crossref** 需用逗号重复同一字段名（如 `type:journal-article,type:proceedings-article`，Crossref 不接受 `|`）。

> **防混写提示**：**OpenAlex 字段名用下划线 `_`**（如 `is_oa`、`cited_by_count`、`from_publication_date`），**Crossref 字段名用连字符 `-`**（如 `has-abstract`、`has-full-text`、`from-pub-date`）。

### OpenAlex（`-s openalex`）

| 过滤表达式 | 含义与常见取值 |
|---|---|
| `is_oa:true` | 仅开放获取（Open Access）文献 |
| `type:article\|preprint\|review` | 文献类型（`article`、`preprint`、`review`、`book-chapter` 等） |
| `cited_by_count:>100` | 被引次数门槛（支持 `>N`、`<N`、`N-M`） |
| `primary_location.source.issn:<ISSN>` | 按期刊/会议 ISSN 精确限定 |
| `has_fulltext:true` | 索引有全文文本 |
| `language:en` | 语种过滤（ISO 639-1，如 `en`、`zh`） |
| `authorships.institutions.country_code:US\|CN` | 作者所属机构国家/地区代码 |
| `from_publication_date:2024-01-01` | 起始发表日期（`YYYY-MM-DD`），可配 `to_publication_date:...` |

### Crossref（`-s crossref`）

> 检索 ACM 文献请直接传 `-s crossref --filter "prefix:10.1145"`；传入的 `--filter` 与 `--year` 会按逗号安全拼接。

| 过滤表达式 | 含义与常见取值 |
|---|---|
| `type:journal-article` | Crossref 文献类型（`journal-article`、`proceedings-article`、`posted-content` 等；多值用逗号重复键如 `type:journal-article,type:proceedings-article`） |
| `issn:<ISSN>` | 按期刊 ISSN 限定 |
| `prefix:10.1109` | 按 DOI 前缀限定出版商（如 `10.1109` IEEE、`10.1038` Nature） |
| `has-abstract:true` | 仅返回含摘要记录 |
| `has-full-text:true` | 仅返回含全文链接记录 |
| `has-orcid:true` | 至少一位作者附带 ORCID |
| `funder:<Funder-ID>` | 按资助机构（Crossref Funder Registry ID / DOI）过滤 |
| `from-pub-date:2024-01-01` | 起始发表日期，可配 `until-pub-date:2024-12-31` |

## --json 输出结构样例

`paperx --json search "attention is all you need" -s arxiv -n 1 --fields title,doi,year`：

```json
{
  "query": "attention is all you need",
  "count": 1,
  "papers": [
    {
      "title": "Attention Is All You Need",
      "doi": "",
      "year": "2017"
    }
  ],
  "per_source": {
    "arxiv": 1
  },
  "errors": {},
  "source_status": {}
}
```

- `papers`：去重后的记录数组（无 --fields 时含全部字段）
- `deduped_count` / `filtered_out`：当 `--min-citations` 过滤掉了部分去重结果时出现，表格模式同时输出 `note: N deduped paper(s) filtered out by --min-citations K`
- `warnings`：低相关性词项重叠告警（如 CJK 查询零命中或多词查询结果完全未提及查询词）及失败源说明
- `per_source`：每源原始条数（失败源为 0）
- `errors`：源名 → 错误消息；有结果时默认**单源失败不置非零退出码**（加
  `--fail-on-source-error` 时退 3），零结果且源失败则退 3
- `source_status`：源名 → 结构化失败状态 `{kind, message, retry_after?, skipped?}`，`kind` 取值 `quota` / `timeout` / `network` / `http_4xx` / `http_5xx` / `unknown`
- 不带 `--fields` 的 `papers[i]` 字段：title, source, paper_id, authors(list),
  abstract, doi, published_date, updated_date, pdf_url, url, venue, categories(list),
  keywords(list), citations(int), references(list), extra(object)

`paperx --json fetch <id>` 的 `artifacts` 是
`{kind: {digest, size, path, format}}`，`notes` 是 `{kind: 原因}`
（"not available" / 失败详情 / 配置提示）。

**`format` 由字节魔数判定**，不信索引标签：`gzip`（tar.gz 源码包）、`pdf`、
`html`、`zip`。arXiv 对部分老论文的 `/e-print/` 直接返回 PDF，索引却记成
latex——这时 `format` 会如实报 `pdf`。

### tex --json

```json
{
  "identifier": "arxiv:1505.04597",
  "artifact": {"digest": "...", "size": 1418544, "path": "...", "format": "gzip"},
  "entry": "paper459.tex",
  "files": ["paper459.tex", "paper459.bbl", "overlap-tile.pdf", "..."],
  "included": ["paper459.tex"],
  "figures": [
    {"ref": "overlap-tile", "path": "overlap-tile.pdf",
     "kind": "vector", "resolved": true,
     "label": "fig:overlap-tile", "caption": "Overlap-tile strategy ..."}
  ],
  "warnings": [],
  "chars": 21201,
  "chunk": {"start": 0, "end": 12000, "total": 21201, "done": false, "chars": 12000},
  "text": "..."
}
```

- `included`：真正拼进来的文件（`\input` 展开后，按字面路径优先再补 `.tex`），多文件包会有多项
- `figures[].kind`：`vector`（矢量 PDF/SVG/EPS，**必须 `--render` 才能看**；EPS 若无伴随 `*-eps-converted-to.pdf` 需回退 PDF）、
  `raster`（png/jpg 可直接看）、`null` + `resolved:false`（源包里就没有）
- `warnings`：含多入口冲突、未解析 `\input` 以及 `\begin{tikzpicture}` 纯代码绘图提醒
- `--files` 只回清单不解析正文（figures 带 1-based `#` 列，与 `--render N` 严格一致）；`--extract DIR` 回 `extracted_to` + `files`
- `--render N` 按 `--files` 的 1-based 编号定位第 N 张图（若该项未解析则退 2 并提示），回 `figure` + `rendered`（矢量图含 `path`/`width`/`height`/`dpi`/`bytes`/`page`/`pages`；raster 图默认沿用源扩展名无损复制 `rendered.copied: true`，若显式传不同后缀的 `--output` 如 `.png` 则自动转码并记录 `rendered.converted_from`）。缺 PyMuPDF 或遇无法直渲的 EPS 时回 `error` + `hint`，退 2。

### html --json

```json
{
  "identifier": "arxiv:1809.10486",
  "artifact": {"digest": "...", "path": "...", "format": "html"},
  "title": "nnU-Net: Self-adapting Framework ...",
  "chars": 25806,
  "tables": [
    {"id": "S3.T2", "caption": "Table 2: Mean dice scores ...",
     "extractable": true, "rows": 9, "columns": 14,
     "markdown": "| label | BrainTumour / 1 | ... |"}
  ],
  "figures": [{"id": "S2.F1", "kind": "vector",
               "url": "https://arxiv.org/html/1809.10486v1/pyramid_figure_bw.svg",
               "urls": ["https://arxiv.org/html/1809.10486v1/pyramid_figure_bw.svg"],
               "caption": "..."}],
  "math": 25, "latex_errors": 2,
  "warnings": ["LaTeXML reported 2 rendering error(s) (marked [[latex-error: ...]])"],
  "chunk": {...}, "text": "..."
}
```

- `tables`：同时支持标准 `<table>` 与 `\resizebox`/`\adjustbox` 产生的 CSS 表格（`.ltx_tabular`）、单 figure 多表/子表及 `ltx_figure` 内嵌表；`extractable: false` 表示确实无表格结构的图片型表（若有图片链接则在 `urls` 字段与正文中保留，`--files` 显示 `size=image`）
- `markdown` 里的表格已展开 `rowspan`/`colspan`、折叠多行表头（`父分组 / 子列名`）、单元格内嵌表与 `<br>` 保留为 `<br>`、正文最优值加粗（`**...**`）/次优值下划线（`<u>...</u>`）与表外脚注保留；超过 400 行的表格截断至 400 行并在表尾与 `warnings` 注明；Algorithm 伪代码块保留为 `text` 代码块
- `figures[].url` 为首图绝对 URL，`figures[].urls` 为该 figure 全部子图的完整绝对 URL 列表（`--files` 不截断 URL）；`kind` 可为 `vector`、`raster`、`inline-svg`（附带 `inline_svg` 计数，需看 PDF 或 `--raw`）、`missing` 或 `null`
- `math` 与 `latex_errors` 如实统计公式数与 `ltx_ERROR` 数（存在渲染报错时同步写入 `warnings`）
- `--table N` 在顶层额外返回命中的 `table` 对象（文本模式仅渲染该表）；`--raw` 回原始 HTML 的 `chunk`+`text`

## 退出码

```
0   成功（包括"正常完成但零结果"，以及有结果时的部分源失败）
1   用法错误（参数错、空查询、未知源、未实现、批量输入文件不合法）
2   未找到（论文/章节不存在、未识别标识符、格式不可用、graph 404 或零关系）
3   部分源失败或查询未完成（有结果时传 --fail-on-source-error、零结果且源失败、search-batch 有 failed 条目、resolve 混批含失败或全部上游故障、或 graph 遇配额/上游故障）
130 Ctrl-C 中断
```

退出码 3 的判定细节：

- `search`：有源失败且 `count == 0` 时必退 `3`；`count > 0` 时默认退 `0`，仅在传了 `--fail-on-source-error` 时退 `3`。无源失败且 `count == 0` 退 `0`。
- `search-batch`：任一查询 `status=="error"`（`failed > 0`）必退 `3`；无 `error` 但存在 `source_errors` 时默认退 `0`，传 `--fail-on-source-error` 时退 `3`。全部 `ok`（含零结果）退 `0`。
- `graph`：HTTP 404 与目标论文无引文关系退 `2`；配额耗尽（含首次 429 与缓存跳过）、超时、网络或 5xx 上游不可用退 `3`。
- `resolve`：全部条目成功退 `0`；混批只要包含失败条目（无论是 `not_found` 还是上游错误）即退 `3`；全部条目失败且全为标识符无效/未找到退 `2`；全部条目失败且含配额/超时/网络/上游故障退 `3`。
- `argparse` 默认用法错误退 2，CLI 已重映射为 1（2 专用于"未找到"或未识别标识符）。
- Windows PowerShell 下若命令向 `stderr` 输出了 warning，外层 `pwsh` 进程退出码可能变成 1；脚本中应读取 `$LASTEXITCODE`（或重定向 `stderr`）以获取真实的 `paperx` 退出码。

## 其他说明

各命令的行为陷阱、并发使用限制见 SKILL.md 的「注意事项与已知陷阱」一节——那里是使用该工具
必须先掌握的信息，所以放在主文件而不是本参考手册里。
