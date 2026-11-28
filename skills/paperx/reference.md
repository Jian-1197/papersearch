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
    cite        emit a citation entry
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
                     [--timeout TIMEOUT] [--fields LIST]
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
  --year YEAR           restrict to a publication year
  --timeout TIMEOUT     per-source timeout in seconds
  --fields LIST         comma-separated paper fields to keep (e.g.
                        title,doi,year)
```

## paperx search-batch --help

```
usage: paperx search-batch [-h] [--json] -o OUTPUT [-s SOURCES] [-n LIMIT]
                           [--timeout TIMEOUT] [--fresh]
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
  --timeout TIMEOUT     per-source timeout
  --fresh               ignore successful cached queries
```

## paperx sources --help

```
usage: paperx sources [-h] [--json]

options:
  -h, --help  show this help message and exit
  --json      emit machine-readable JSON instead of tables
```

## paperx fetch --help

```
usage: paperx fetch [-h] [--json] [--tex | --html | --pdf] [-f] identifier

positional arguments:
  identifier   arXiv id, DOI, PMID or PMCID

options:
  -h, --help   show this help message and exit
  --json       emit machine-readable JSON instead of tables
  --tex        LaTeX source only
  --html       HTML rendering only
  --pdf        PDF only
  -f, --force  ignore the cache and refetch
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
  --render N            render the N-th resolved figure to a PNG (vector PDFs
                        need this)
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

## paperx cite --help

```
usage: paperx cite [-h] [--json] [--format {bibtex,ris}] [--preprint] [-f]
                   identifiers [identifiers ...]

positional arguments:
  identifiers           one or more identifiers (arXiv id, DOI, OpenAlex W-id,
                        OpenReview id/URL, PMID or PMCID)

options:
  -h, --help            show this help message and exit
  --json                emit machine-readable JSON instead of tables
  --format {bibtex,ris}
                        citation format
  --preprint            keep arXiv preprint metadata instead of upgrading to
                        the published version
  -f, --force           ignore cached citation metadata and query sources
                        again
```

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

## --fields 可用字段（search）

`title` `authors` `year` `venue` `doi` `paper_id` `source` `published_date`
`citations` `pdf_url` `url` `abstract` `categories` `keywords`

`year` 是从 `published_date` 派生的（不用自己切字符串）。

## --json 输出结构样例

`paperx --json search "attention is all you need" -s arxiv -n 1 --fields title,doi,year`：

```json
{
  "query": "attention is all you need",
  "count": 1,
  "papers": [
    {
      "title": "Tool Attention Is All You Need: ...",
      "doi": "",
      "year": "2026"
    }
  ],
  "per_source": {
    "arxiv": 1
  },
  "errors": {}
}
```

- `papers`：去重后的记录数组（无 --fields 时含全部字段）
- `per_source`：每源原始条数（失败源为 0）
- `errors`：源名 → 错误消息；默认**单源失败不置非零退出码**（加
  `--fail-on-source-error` 时才退 3）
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

- `included`：真正拼进来的 .tex（`\input` 展开后），多文件包会有多项
- `figures[].kind`：`vector`（矢量 PDF/EPS，**必须 `--render` 才能看**）、
  `raster`（png/jpg 可直接看）、`null` + `resolved:false`（源包里就没有）
- `--files` 只回清单不解析正文；`--extract DIR` 回 `extracted_to` + `files`
- `--render N` 回 `figure` + `rendered`（`path`/`width`/`height`/`dpi`/
  `bytes`/`page`/`pages`）。矢量图必须走这条路才看得到内容；raster 图会被直接
  复制（`rendered.copied: true`）。缺 PyMuPDF 时回 `error` + `hint`，退 2。

### html --json

```json
{
  "identifier": "arxiv:1809.10486",
  "artifact": {"digest": "...", "path": "...", "format": "html"},
  "title": "nnU-Net: Self-adapting Framework ...",
  "chars": 25806,
  "tables": [
    {"id": "S3.T2", "caption": "Table 2: Mean dice scores ...",
     "extractable": true, "rows": 10, "columns": 14,
     "markdown": "|  | BrainTumour | ... |"}
  ],
  "figures": [{"id": "S2.F1", "kind": "vector",
               "url": "https://arxiv.org/html/1809.10486v1/pyramid_figure_bw.svg",
               "caption": "..."}],
  "math": 0, "latex_errors": 0, "warnings": [],
  "chunk": {...}, "text": "..."
}
```

- `tables[].extractable: false` = 该表以**图片**发布，无单元格可提取，
  只有 caption。`--files` 里显示为 `size=image`。
- `markdown` 里的表格已展开 `rowspan`/`colspan`（分组标签会重复到每一行）
- `figures[].url` 是**绝对 URL**，可直接下载；`kind` 同 tex（vector/raster）
- `--table N` 只回 `table` 一个对象；`--raw` 回原始 HTML 的 `chunk`+`text`

## 退出码

```
0   成功（包括"搜到了但没结果"）
1   用法错误（参数错、未知源、未实现、批量输入文件不合法）
2   未找到（论文/章节不存在、config get 未设键、watch 无此主题）
3   部分来源失败（--fail-on-source-error 下有源失败；search-batch 有失败条目）
130 Ctrl-C 中断
```

退出码 3 的判定细节：

- `search`：仅在传了 `--fail-on-source-error` **且** `errors` 非空时为 3。
  不传该 flag 时，源失败只进 warnings，退出码仍是 0。
- `search-batch`：任一查询 `status=="error"` 或有 `source_errors` 即为 3；
  全部成功（含"零结果"）为 0。
- `argparse` 默认用法错误退 2，CLI 已重映射为 1（2 专用于"未找到"）。

## 其他说明

各命令的行为陷阱、并发使用限制见 SKILL.md 的「注意事项与已知陷阱」一节——那里是使用该工具
必须先掌握的信息，所以放在主文件而不是本参考手册里。
