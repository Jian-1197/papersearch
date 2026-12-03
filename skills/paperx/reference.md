# paperx CLI 参考手册

> 本手册由 `paperx --help` 与各子命令（含子动作）`--help` 的实际输出整理，对应 paperx 0.2.x。
> 版本号以 `paperx --version` 为准；参数有疑问时优先看本文，仍不确定就直接跑 `paperx <command> --help`。
> `tests/test_skill_docs.py` 会逐块比对本文的 `--help` 片段与 `build_parser()` 输出，改动 CLI 后若不同步会直接失败。

## 目录

- [顶层 `paperx --help`](#顶层-paperx---help)
- [子命令 `--help`](#子命令---help)
- [search 参数详解](#search-参数详解)
- [search-batch 条目与续跑](#search-batch-条目与续跑)
- [resolve 输出详解](#resolve-输出详解)
- [配置键与环境变量](#配置键与环境变量)
- [`--fields` 可用字段](#--fields-可用字段)
- [`--filter` 速查表](#--filter-速查表)
- [`--json` 输出结构](#--json-输出结构)
- [核验告警码](#核验告警码)
- [退出码](#退出码)

## 顶层 `paperx --help`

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

`--json` 写在子命令前后均可；写在前面对所有子命令生效。

## 子命令 `--help`

### search

```
usage: paperx search [-h] [--json] [-s SOURCES] [-n LIMIT]
                     [--sort {relevance,citations,date}] [--min-citations N]
                     [--timeout TIMEOUT] [--merge-fuzzy]
                     [--fail-on-source-error] [--year YEAR] [--filter FILTER]
                     [--fields LIST]
                     query

positional arguments:
  query                 search query

options:
  -h, --help            show this help message and exit
  --json                emit machine-readable JSON instead of tables
  -s SOURCES, --sources SOURCES
                        comma-separated source names (default:
                        arxiv,openreview,europepmc,openalex,crossref)
  -n LIMIT, --limit LIMIT
                        results per source
  --sort {relevance,citations,date}
                        post-dedupe sort order (default: relevance;
                        arxiv/openreview/zenodo lack native citations)
  --min-citations N     keep papers with at least N post-dedupe citations
                        (enriched across sources)
  --timeout TIMEOUT     per-source timeout in seconds
  --merge-fuzzy         also merge records sharing normalized title and first-
                        author surname
  --fail-on-source-error
                        exit 3 if any requested source failed (useful in
                        scripts)
  --year YEAR           restrict by publication year or range (YYYY, YYYY-
                        YYYY, YYYY-, -YYYY)
  --filter FILTER       native upstream filter for a single source only
                        (openalex, crossref)
  --fields LIST         comma-separated paper fields to keep (e.g.
                        title,doi,year)
```

### search-batch

```
usage: paperx search-batch [-h] [--json] -o OUTPUT [-s SOURCES] [-n LIMIT]
                           [--sort {relevance,citations,date}]
                           [--min-citations N] [--timeout TIMEOUT]
                           [--merge-fuzzy] [--fail-on-source-error] [--fresh]
                           [--trust-empty]
                           input

positional arguments:
  input                 JSON array or JSONL query file

options:
  -h, --help            show this help message and exit
  --json                emit machine-readable JSON instead of tables
  -o OUTPUT, --output OUTPUT
                        checkpoint/result JSON path
  -s SOURCES, --sources SOURCES
                        default comma-separated source names
  -n LIMIT, --limit LIMIT
                        default results per source
  --sort {relevance,citations,date}
                        default post-dedupe sort order (default: relevance)
  --min-citations N     default minimum post-dedupe citations
  --timeout TIMEOUT     per-source timeout
  --merge-fuzzy         also merge records sharing normalized title and first-
                        author surname
  --fail-on-source-error
                        exit 3 if any query has a source error (useful in
                        scripts)
  --fresh               ignore successful cached queries
  --trust-empty         reuse cached zero-result entries on resume instead of
                        re-querying
```

### sources

```
usage: paperx sources [-h] [--json]

options:
  -h, --help  show this help message and exit
  --json      emit machine-readable JSON instead of tables
```

`--json` 每项返回 `{name, role, host, key_optional}`，`role` 为 `default-search` / `opt-in (fetch OA)` / `opt-in (dataset/repo)`。

### fetch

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

> 默认同时尝试 `latex + html + pdf`（`--tex/--html/--pdf` 三选一互斥）。`--tex` / `--html` 仅对 arXiv 有效；PDF 直链与 OA 回退覆盖 arXiv / DOI / PMCID，`PMID`、`openreview:`、`zenodo:`、`core:`、`W...` 需先 `resolve` 取 `pdf_lookup_id` 或 DOI。

### tex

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

### html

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

### resolve

```
usage: paperx resolve [-h] [--json] [--preprint] [-f]
                      identifiers [identifiers ...]

positional arguments:
  identifiers  one or more identifiers (arXiv id, DOI, OpenAlex W-id,
               OpenReview id/URL, Zenodo id/URL, CORE id/URL, PMID or PMCID)

options:
  -h, --help   show this help message and exit
  --json       emit machine-readable JSON instead of tables
  --preprint   keep preprint metadata instead of upgrading to the published
               version
  -f, --force  ignore cached metadata and query sources again
```

### graph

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

### watch（含子动作）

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

`watch add`：

```
usage: paperx watch add [-h] [--json] [-s SOURCES] topic

positional arguments:
  topic                 search query to follow

options:
  -h, --help            show this help message and exit
  --json                emit machine-readable JSON instead of tables
  -s SOURCES, --sources SOURCES
                        comma-separated sources
```

`watch list`：

```
usage: paperx watch list [-h] [--json]

options:
  -h, --help  show this help message and exit
  --json      emit machine-readable JSON instead of tables
```

`watch remove`：

```
usage: paperx watch remove [-h] [--json] topic

positional arguments:
  topic

options:
  -h, --help  show this help message and exit
  --json      emit machine-readable JSON instead of tables
```

`watch check`：

```
usage: paperx watch check [-h] [--json] [-n LIMIT] [--timeout TIMEOUT]
                          [--fail-on-source-error]
                          [topic]

positional arguments:
  topic                 only this topic

options:
  -h, --help            show this help message and exit
  --json                emit machine-readable JSON instead of tables
  -n LIMIT, --limit LIMIT
                        results per topic
  --timeout TIMEOUT
  --fail-on-source-error
                        exit 3 if any checked source failed
```

### store（含子动作）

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

`store stats`：

```
usage: paperx store stats [-h] [--json]

options:
  -h, --help  show this help message and exit
  --json      emit machine-readable JSON instead of tables
```

`store gc`：

```
usage: paperx store gc [-h] [--json] [-y]

options:
  -h, --help  show this help message and exit
  --json      emit machine-readable JSON instead of tables
  -y, --yes   actually delete (default: dry run)
```

### config（含子动作）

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

`config list`：

```
usage: paperx config list [-h] [--json] [--reveal]

options:
  -h, --help  show this help message and exit
  --json      emit machine-readable JSON instead of tables
  --reveal    show unmasked secret values
```

`config path`：

```
usage: paperx config path [-h] [--json]

options:
  -h, --help  show this help message and exit
  --json      emit machine-readable JSON instead of tables
```

`config get`：

```
usage: paperx config get [-h] [--json] [--reveal] key

positional arguments:
  key

options:
  -h, --help  show this help message and exit
  --json      emit machine-readable JSON instead of tables
  --reveal    show unmasked secret value
```

`config set`：

```
usage: paperx config set [-h] [--json] key value

positional arguments:
  key
  value

options:
  -h, --help  show this help message and exit
  --json      emit machine-readable JSON instead of tables
```

`config unset`：

```
usage: paperx config unset [-h] [--json] key

positional arguments:
  key

options:
  -h, --help  show this help message and exit
  --json      emit machine-readable JSON instead of tables
```

`config list` / `config get` 默认对 `*_key`、`*_token`、`*_secret`、`*_password` 键掩码（含 `--json`），`--reveal` 才显示明文。

## search 参数详解

- **`--year`**
  - 单年（`2024`）或区间（`2020-2025`、`2022-`、`-2024`）；区间非法或 `start > end` 退 `1`。
  - 自动翻译到各源：arXiv `submittedDate`、OpenAlex `publication_year`、Crossref `from-pub-date` / `until-pub-date`、Europe PMC `PUB_YEAR`、CORE `yearPublished`、Zenodo `publication_date`、OpenReview 客户端过滤。
- **`--sort` / `--min-citations`**
  - 严格在跨源去重（`dedupe`）**之后**执行，不改变 first-wins 主身份：`source` / `paper_id` / `pdf_url` 仍由源优先级决定；预印本与正式版合并时会同步升级 `title`、`authors`、`published_date`。
  - `arxiv` / `openreview` / `zenodo` 无原生引用数，过滤与排序读取去重富化后的 `citations`。
  - 指定 `--sort citations` 或 `--min-citations` 时文本表格追加 `cited` 列（`--json` 不受影响）。
- **`--filter`**
  - 仅支持单源 `openalex` 或 `crossref`（多源或其它单源报错退 `1`）。
  - 上游因字段 / 语法错返回 HTTP 400 时，`errors` / `warnings` 会带上游报错摘要。
- **`--merge-fuzzy`**
  - 在硬标识符去重之外，额外按归一化完整标题 + 第一作者姓氏合并（拒绝出版商 DOI 冲突）。
  - 默认关闭；`search` 与 `search-batch` 均支持。
- **`--fields`**：只保留指定列，`--json` 与表格输出同一套投影；未知字段直接报错退 `1`。

## search-batch 条目与续跑

- 输入：JSON 数组或 JSONL，每项为字符串或对象。
- 条目允许字段：`id`、`query`、`sources`、`limit`、`year`、`timeout`、`sort`、`min_citations`、`filter`（仅单源 `openalex` / `crossref`）、`merge_fuzzy`。
  - 未知字段报错；省略 `id` 自动编号为 `q001` 起。
- 每条完成后原子落盘，`status` 取值：
  - `pending`：尚未执行。
  - `ok`：有结果且无源错。
  - `empty`：零结果且无源错，与 `ok` 区分以便按需重查。
  - `partial`：有结果但部分源失败。
  - `error`：零结果且源失败 / 异常。
  - `cached`：本次由缓存复用。
- 条目记录 `options`、`cache_key`、`per_source`、`errors`、`source_status`、`completed_at`、`retry_after`。
- 续跑规则：
  - `ok`：永久复用。
  - `empty`：默认重查，传 `--trust-empty` 才复用。
  - `partial`：仅当全部失败源都有 `retry_after`（如配额冷却）且仍在窗口内才复用；窗口到期或无 `retry_after` 的超时条目自动重取。
  - `error`：一律重试。
  - `--fresh`：忽略所有缓存条目，全量重跑。
- `cache_key` 规范化：`2024` / `"2024"` / `"2024-2024"` 归一化为整数 `2024`，区间字符串去首尾空格；未传 `sort` / `min_citations` / `filter` 或保持默认 `sort="relevance"` 时与旧 checkpoint 兼容。
- 输出文件同时是续跑状态，`config_fingerprint` 变化时不会错误复用旧结果。

## resolve 输出详解

`resolve --json` 顶层为 `{stats, entries}`。

`stats`：`{total, succeeded, failed, cached, upgraded, needs_verification}`。

成功条目字段：

- `identifier`、`source`、`venue`、`pub_type`、`doi`、`upgraded`、`cached`、`pdf_lookup_id`，可选 `resolution_note`。
- `publication_status`：`published` | `accepted_no_doi` | `preprint` | `repository_item`。
- `identifiers`：`magic_wand_id` / `magic_wand_kind`、`published_doi`、`preprint_doi`、`arxiv_id`、`pmid`、`pmcid`、`openalex_id`、`openreview_id`、`zenodo_id`、`core_id`。
  - 高风险冲突时 `magic_wand_id` 置空，但保留 `published_doi` 与 `verification_urls` 供核验。
- `zotero`：按 Zotero `itemTypeFields` 白名单过滤后的 `{itemType, creators, ...}`，优先原生 `firstName` / `lastName`，清洗 JATS / HTML 标签。
- `verification`：`{status, confidence, needs_verification, verification_reason, warnings, checks, verification_urls}`。
  - `verification_reason`：`verified` | `upstream_unavailable` | `data_issue` | `upstream_and_data`。
  - `checks`：`cross_check_status`、`upstream_degraded`、`data_warnings`、`magic_wand_suppressed`、`upgrade_path`、`title_match_ratio`。

失败条目字段：`identifier`、`error`、可选 `error_kind` 与 `verification`（含 `UPSTREAM_LOOKUP_FAILED` 告警与 `verification_urls`）。

`pdf_lookup_id`：传给 `paperx fetch <id> --pdf --deep --json` 取 OA 附件的最佳 ID。

## 配置键与环境变量

配置文件：`~/.paperx/config.json`（`PAPERX_HOME` 可改根目录）。优先级：`PAPERX_<VAR>` > `<VAR>` > 配置文件。

| 配置键 | 对应环境变量 | 说明 |
|---|---|---|
| `email` | `PAPERX_EMAIL` / `EMAIL` | **推荐首配**：全局默认联系邮箱，其他邮箱项未设置时自动复用（Unpaywall / Crossref / OpenAlex） |
| `unpaywall_email` | `UNPAYWALL_EMAIL` | 可选；单独覆盖 Unpaywall 联系邮箱，未设时复用 `email` |
| `crossref_email` | `CROSSREF_EMAIL` | 可选；单独覆盖 Crossref 联系邮箱，未设时复用 `email` |
| `openalex_email` | `OPENALEX_EMAIL` | 可选；单独覆盖 OpenAlex 联系邮箱，未设时复用 `email` |
| `openalex_api_key` | `OPENALEX_API_KEY` | 可选；提升 OpenAlex 请求额度 |
| `core_api_key` | `CORE_API_KEY` | 可选；提升 CORE 速率上限（匿名档每分钟仅数次） |
| `zenodo_access_token` | `ZENODO_ACCESS_TOKEN` | 可选；提升 Zenodo 速率上限并访问受限记录 |

其他环境变量：

| 变量 | 作用 |
|---|---|
| `PAPERX_HOME` | 数据与配置根目录（默认 `~/.paperx`），含 `config.json`、`quota.json`、`watch.json`、`store/` |
| `PAPERX_NO_COLOR` / `NO_COLOR` | 关闭终端配色 |
| `PAPERX_DEBUG` | 异常时打印完整 traceback（默认只输出一行错误） |

`paperx config unset quota` 清除全部配额冷却缓存；`paperx config unset <source>_quota`（如 `openalex_quota`）只清该源。`config set` 更新对应 key / email 时会自动失效相关源的冷却。

## `--fields` 可用字段

`title` `authors` `year` `venue` `doi` `paper_id` `source` `published_date`
`citations` `pdf_url` `url` `abstract` `categories` `keywords`

`year` 由 `published_date` 派生（无需自己切字符串）。

## `--filter` 速查表

仅限 `-s openalex` 或 `-s crossref`（多源或其它单源报错退 `1`）。多条件用英文逗号 `,` 表示 **AND**；同字段多值 **OR**：OpenAlex 用竖线 `|`（如 `type:article|review`），Crossref 用逗号重复同一键（如 `type:journal-article,type:proceedings-article`，Crossref 不接受 `|`）。

> **防混写**：OpenAlex 字段名用下划线 `_`（`is_oa`、`cited_by_count`、`from_publication_date`）；Crossref 字段名用连字符 `-`（`has-abstract`、`has-full-text`、`from-pub-date`）。

### OpenAlex（`-s openalex`）

| 过滤表达式 | 含义与常见取值 |
|---|---|
| `is_oa:true` | 仅开放获取（Open Access）文献 |
| `type:article\|preprint\|review` | 文献类型（`article`、`preprint`、`review`、`book-chapter` 等） |
| `cited_by_count:>100` | 被引次数门槛（支持 `>N`、`<N`、`N-M`） |
| `primary_location.source.issn:<ISSN>` | 按期刊 / 会议 ISSN 精确限定 |
| `has_fulltext:true` | 索引有全文文本 |
| `language:en` | 语种过滤（ISO 639-1，如 `en`、`zh`） |
| `authorships.institutions.country_code:US\|CN` | 作者所属机构国家 / 地区代码 |
| `from_publication_date:2024-01-01` | 起始发表日期（`YYYY-MM-DD`），可配 `to_publication_date:...` |

### Crossref（`-s crossref`）

> 检索 ACM 文献用 `-s crossref --filter "prefix:10.1145"`；`--filter` 与 `--year` 会按逗号安全拼接。

| 过滤表达式 | 含义与常见取值 |
|---|---|
| `type:journal-article` | 文献类型（`journal-article`、`proceedings-article`、`posted-content` 等；多值用逗号重复键） |
| `issn:<ISSN>` | 按期刊 ISSN 限定 |
| `prefix:10.1145` / `prefix:10.1109` | 按 DOI 前缀限定出版商（ACM / IEEE；`10.1038` Nature 等同理） |
| `has-abstract:true` | 仅返回含摘要记录 |
| `has-full-text:true` | 仅返回含全文链接记录 |
| `has-orcid:true` | 至少一位作者附带 ORCID |
| `funder:<Funder-ID>` | 按资助机构（Crossref Funder Registry ID / DOI）过滤 |
| `from-pub-date:2024-01-01` | 起始发表日期，可配 `until-pub-date:2024-12-31` |

## `--json` 输出结构

### search

`paperx --json search "attention is all you need" -s arxiv -n 1 --fields title,doi,year`：

```json
{
  "query": "attention is all you need",
  "count": 1,
  "papers": [
    {"title": "Attention Is All You Need", "doi": "", "year": "2017"}
  ],
  "per_source": {"arxiv": 1},
  "errors": {},
  "source_status": {}
}
```

- `papers`：去重后的记录数组；带 `--fields` 时只含所选字段。
- `per_source`：每源原始条数（失败源为 0）。
- `errors`：源名 → 错误消息（仅失败源）。
- `source_status`：仅失败源 → `{kind, message, status_code?, retry_after?, skipped?}`，`kind` 为 `quota` / `timeout` / `network` / `http_4xx` / `http_5xx` / `unknown`。
- 可选字段：
  - `deduped_count` / `filtered_out`：`--min-citations` 过滤掉部分去重结果时出现；表格模式同时输出 `note: N deduped paper(s) filtered out by --min-citations K`。
  - `warnings`：低相关性词项重叠告警（CJK 零命中、多词查询结果未提及查询词）与失败源说明。
- 不带 `--fields` 的 `papers[i]` 字段：`title`、`source`、`paper_id`、`authors`(list)、`abstract`、`doi`、`published_date`、`updated_date`、`pdf_url`、`url`、`venue`、`categories`(list)、`keywords`(list)、`citations`(int)、`references`(list)、`extra`(object)。

### search-batch

```json
{
  "schema_version": 1,
  "config": {"sources": ["arxiv"], "limit": 10, "year": null, "timeout": 35.0},
  "config_fingerprint": "...",
  "output": "results.json",
  "queries": [
    {
      "id": "q1",
      "query": "diffusion",
      "options": {"sources": ["arxiv"], "limit": 8, "year": "2020-2025", "timeout": 45.0, "sort": "citations", "min_citations": 10},
      "cache_key": "...",
      "status": "ok",
      "papers": [],
      "per_source": {"arxiv": 8},
      "errors": {},
      "source_status": {},
      "error": null,
      "completed_at": 1733000000.123,
      "retry_after": null
    }
  ],
  "failed": 0,
  "source_errors": {},
  "stats": {"total": 1, "pending": 0, "ok": 1, "empty": 0, "partial": 0, "error": 0, "cached": 0, "failed": 0, "completed": 1, "papers": 8, "source_errors": 0}
}
```

- `stats.failed` 只统计 `error`，`stats.partial` 单独计数；`stats.source_errors` 是全部条目失败源数之和。

### fetch

`paperx --json fetch <id>`：

```json
{
  "identifier": "arxiv:1706.03762",
  "store": "~/.paperx/store",
  "artifacts": {
    "latex": {"digest": "...", "size": 12345, "path": "...", "format": "gzip"}
  },
  "notes": {"html": "not available"},
  "errors": {"html": "not_available"}
}
```

- `artifacts` 为 `{kind: {digest, size, path, format}}`；`notes` 为 `{kind: 原因}`；`errors` 为 `{kind: 失败类型}`，无失败时省略。
- 未识别标识符时只回 `identifier` + `artifacts: {}` + `notes.identifier`（无 `store` 字段），退 `2`。
- **`format` 由字节魔数判定**（`gzip` / `pdf` / `html` / `zip`），不信索引标签：arXiv 部分老论文 `/e-print/` 直接返回 PDF，索引却记成 latex，此时 `format` 如实报 `pdf`。
- 拿到任一产物即退 `0`；全部 `not_available` 退 `2`；上游故障（超时 / 配额 / 网络 / 5xx / 未确认 403）退 `3`。

### tex

```json
{
  "identifier": "arxiv:1505.04597",
  "artifact": {"digest": "...", "size": 1418544, "path": "...", "format": "gzip"},
  "entry": "paper459.tex",
  "files": ["paper459.tex", "paper459.bbl", "overlap-tile.pdf", "..."],
  "included": ["paper459.tex"],
  "figures": [
    {"ref": "overlap-tile", "path": "overlap-tile.pdf", "kind": "vector",
     "resolved": true, "label": "fig:overlap-tile", "caption": "Overlap-tile strategy ..."}
  ],
  "warnings": [],
  "chars": 21201,
  "chunk": {"start": 0, "end": 12000, "total": 21201, "done": false, "chars": 12000},
  "text": "..."
}
```

- `included`：真正拼进来的 `.tex`（`\input` 展开后，字面路径优先再补 `.tex`），多文件包有多项。
- `figures[].kind`：`vector`（矢量 PDF/SVG/EPS，必须 `--render` 才能看；EPS 若无伴随 `*-eps-converted-to.pdf` 需回退 PDF）、`raster`（png/jpg 可直接看）、`null` + `resolved:false`（源包里就没有）。
- `warnings`：多入口冲突、未解析 `\input`、纯 `\begin{tikzpicture}` 代码绘图提醒。
- `--files`：只回清单不解析正文（`figures` 带 1-based `#` 列，与 `--render N` 严格一致），不含 `chunk` / `text`。
- `--extract DIR`：回 `extracted_to` + `files`，不含正文。
- `--render N`：回 `figure` + `rendered`。矢量图含 `path` / `width` / `height` / `dpi` / `bytes` / `page` / `pages`；raster 图默认沿用源扩展名无损复制（`rendered.copied: true`），显式传不同后缀的 `--output` 时转码并记录 `rendered.converted_from`。缺 PyMuPDF 或 EPS 无法直渲时回 `error` + `hint`，退 `2`。

### html

```json
{
  "identifier": "arxiv:1809.10486",
  "artifact": {"digest": "...", "path": "...", "format": "html"},
  "title": "nnU-Net: Self-adapting Framework ...",
  "chars": 25806,
  "tables": [
    {"id": "S3.T2", "caption": "Table 2: Mean dice scores ...", "extractable": true,
     "rows": 9, "columns": 14, "markdown": "| label | BrainTumour / 1 | ... |"}
  ],
  "figures": [
    {"id": "S2.F1", "kind": "vector", "url": "https://arxiv.org/html/1809.10486v1/pyramid_figure_bw.svg",
     "urls": ["https://arxiv.org/html/1809.10486v1/pyramid_figure_bw.svg"], "caption": "..."}
  ],
  "math": 25,
  "latex_errors": 2,
  "warnings": ["LaTeXML reported 2 rendering error(s) (marked [[latex-error: ...]])"],
  "chunk": {"start": 0, "end": 12000, "total": 25806, "done": false},
  "text": "..."
}
```

- `tables`：支持标准 `<table>` 与 `\resizebox` / `\adjustbox` 产生的 CSS 表格（`.ltx_tabular`）、单 figure 多表 / 子表及 `ltx_figure` 内嵌表；`extractable: false` 表示图片型表格（若有图片链接则出现在 `urls` 与正文，`--files` 显示 `size=image`）。
- `markdown`：已展开 `rowspan` / `colspan`、折叠多行表头（`父分组 / 子列名`）、保留单元格内嵌表与 `<br>`、正文最优值加粗（`**...**`）/ 次优下划线（`<u>...</u>`）与表外脚注；超过 400 行截断并在表尾与 `warnings` 注明；Algorithm 伪代码保留为 `text` 代码块。
- `figures[].url` 为首图绝对 URL，`urls` 为该 figure 全部子图完整 URL（`--files` 不截断）；`kind` 可为 `vector`、`raster`、`inline-svg`（附 `inline_svg` 计数，需看 PDF 或 `--raw`）、`missing` 或 `null`。
- `math` / `latex_errors` 如实统计公式数与 `ltx_ERROR` 数（有渲染报错时同步写入 `warnings`）。
- `--table N`：顶层额外返回命中的 `table` 对象（文本模式仅渲染该表）；`--raw`：回原始 HTML 的 `chunk` + `text`。

### resolve

见 [resolve 输出详解](#resolve-输出详解)。

### graph

```json
{
  "identifier": "10.1038/nature12373",
  "requested": "10.1038/nature12373",
  "direction": "references",
  "work_id": "W2046820098",
  "count": 10,
  "total_available": 42,
  "truncated": true,
  "stop_reason": "page_budget",
  "papers": [],
  "note": "optional substitution note"
}
```

- `direction`：`references`（它引用了谁）/ `cited-by`（谁引用了它）。
- `truncated` + `stop_reason`：是否因 `--max-requests` / `--limit` 提前停止；`total_available` 为上游总数。
- 传入 arXiv ID 时会转成 DataCite DOI（`10.48550/arXiv.<id>`）查询，`note` 记录该替换。
- 参数范围：`-n/--limit` 为 1–500，`--max-requests` 为 2–8，`--timeout` 为 `(0, 60]` 秒；越界按用法错误退 `1`。`PMID` / `PMCID` / 标题会被拒绝（OpenAlex 不按它们索引引文图）。

### watch / store / config

| 命令 | `--json` 主要字段 |
|---|---|
| `watch list` | `watches[]`：`topic`、`sources`、`last_checked`、`created`、`seen`(计数) |
| `watch add` | `watch`：同上 |
| `watch remove` | `removed`（未命中时为 `error`） |
| `watch check` | `results[]`：`topic`、`new`、`total`、`errors`、`source_status`、`papers[]` |
| `store stats` | `root`、`objects`、`bytes`、`human`、`by_kind` |
| `store gc` | `root`、`dry_run`、`referenced`、`orphans`、`removed`、`bytes`、`human` |
| `config list` | `path`、`values`（密钥默认掩码）、`known`（键 → 说明） |
| `config get` | `key`、`value`（未设置时为 `null`，退 `2`） |
| `config set` | `path`、`key`、`value`（密钥掩码显示） |
| `config unset` | `key`、`removed`（未设置退 `2`） |
| `config path` | `path` |

## 核验告警码

`resolve` 的 `verification.warnings[]` 每项为 `{code, severity, message, hint, category}`，`severity` 取 `high` / `medium` / `low`，`category` 取 `upstream`（上游不可用导致）或 `data`（元数据本身可疑）。

`severity` 为 `high` / `medium` 时 `needs_verification` 必为 `true`；有 `high` 时 `confidence == "low"`，否则 `medium`。

| 类别 | 告警码 |
|---|---|
| 跨源冲突 | `CROSS_SOURCE_TITLE_MISMATCH`、`CROSS_SOURCE_AUTHOR_MISMATCH`、`CROSS_SOURCE_YEAR_MISMATCH` |
| 版本 / 定版 | `UPGRADE_CHECK_INCOMPLETE`、`JOURNAL_REF_OR_COMMENT_UNRESOLVED`、`MULTIPLE_PUBLISHED_CANDIDATES`、`FUZZY_TITLE_MATCH`、`AUTHOR_COUNT_CHANGED`、`PUBLICATION_YEAR_ANOMALY`、`UNCORROBORATED_TITLE_UPGRADE` |
| 交叉核验缺失 | `CROSS_CHECK_UNAVAILABLE`、`SINGLE_SOURCE_UNVERIFIED`、`OPENREVIEW_VIA_OPENALEX_FALLBACK`、`ARXIV_VIA_FALLBACK`、`UPSTREAM_LOOKUP_FAILED` |
| 类型歧义 | `TYPE_AMBIGUITY_BOOK_CHAPTER_VS_CONF`、`TYPE_AMBIGUITY_JOURNAL_VS_CONF`、`NO_DOI_MAGIC_WAND_UNAVAILABLE` |
| DOI 真伪 | `INSTITUTIONAL_AUTHOR_ANOMALY`、`SUSPICIOUS_DOI_PROVENANCE`、`SPARSE_DOI_PROVENANCE` |
| 字段质量 | `MISSING_TITLE`、`MISSING_AUTHORS`、`ABBREVIATED_AUTHORS`、`HEURISTIC_AUTHOR_SPLIT`、`MISSING_DATE`、`MISSING_VENUE`、`MISSING_ABSTRACT`、`ALL_CAPS_METADATA`、`ARTICLE_NUMBER_AS_PAGES` |

以下告警码会抑制 `magic_wand_id`（`checks.magic_wand_suppressed == true`）：
`CROSS_SOURCE_TITLE_MISMATCH`、`CROSS_SOURCE_AUTHOR_MISMATCH`、`MULTIPLE_PUBLISHED_CANDIDATES`、`UNCORROBORATED_TITLE_UPGRADE`、`INSTITUTIONAL_AUTHOR_ANOMALY`、`SUSPICIOUS_DOI_PROVENANCE`。

## 退出码

```
0   成功（包括"正常完成但零结果"，以及有结果时的部分源失败）
1   用法错误（参数错、空查询、未知源、未实现、批量输入文件不合法）
2   未找到（论文 / 章节不存在、未识别标识符、格式不可用、graph 404 或零关系）
3   部分源失败或查询未完成（见下方判定细节）
130 Ctrl-C 中断
```

判定细节：

- **`search`**：有源失败且 `count == 0` 必退 `3`；`count > 0` 默认 `0`，仅传 `--fail-on-source-error` 时退 `3`；无源失败且零结果退 `0`。
- **`search-batch`**：任一查询 `status == "error"`（`failed > 0`）必退 `3`；无 `error` 但有 `source_errors` 时默认 `0`，传 `--fail-on-source-error` 退 `3`；全部 `ok` / `empty` / `cached` 退 `0`。
- **`resolve`**：全成功退 `0`；混批含失败条目（无论 `not_found` 还是上游错误）退 `3`；全失败且全为标识符无效 / 未找到退 `2`；全失败且含配额 / 超时 / 网络 / 上游故障退 `3`。
- **`fetch` / `tex` / `html`**：拿到产物退 `0`；资源确实不存在（`not_available` / `not_found` / 未识别标识符）退 `2`；上游故障（超时、配额、网络、5xx、未确认 403）退 `3`。
- **`graph`**：HTTP 404 与目标无引文关系退 `2`；配额耗尽（含缓存跳过）、超时、网络或 5xx 退 `3`。
- **`watch check`**：与 `search` 同策略（支持 `--fail-on-source-error`）；查不存在的 topic 退 `2`。
- **`watch remove` / `config get` / `config unset`**：未命中退 `2`。
- **`argparse`**：默认用法错误退 `2`，CLI 已重映射为 `1`（`2` 专用于"未找到"或未识别标识符）；`watch` / `store` / `config` 缺少 `<action>` 也退 `1`。
- **Windows PowerShell**：`paperx` 向 `stderr` 输出 warning 时外层 `pwsh` 进程退出码可能变成 `1`，脚本应读 `$LASTEXITCODE`（或先重定向 `stderr`）。

各命令的行为陷阱与并发限制见 [SKILL.md](SKILL.md#注意事项与已知陷阱)。
