---
name: paperx
description: 用 paperx 单次或批量检索学术论文、下载全文、精读 arXiv 原文和图表、查引文或跟踪主题。也适用于根据 DOI、PMID 等标识核验正式出版信息、获取 Zotero 元数据。
---

# paperx 学术文献检索与阅读

**串行运行联网命令。** 限流器只在进程内共享。不要并行启动多个进程访问同一来源，也不要循环启动 `search`。跨进程连续访问 arXiv 时仍需留出 3 秒间隔。

## 选择命令

| 任务 | 命令 |
|---|---|
| 一个查询式，可同时查多个来源 | `paperx search "关键词" --json` |
| 多个独立查询式，或需要断点续跑 | `paperx search-batch queries.json -o results.json` |
| 下载 PDF | `paperx fetch <id> --pdf --json` |
| 读 arXiv 正文、公式和引用 | `paperx tex <arxiv-id> --json` |
| 查 arXiv 表格数值或图片链接 | `paperx html <arxiv-id> --files` |
| 核验出版版本、准备 Zotero 字段 | `paperx resolve <id> [<id> ...] --json` |
| 查参考文献或被引论文 | `paperx graph <id> --references` 或 `--cited-by` |
| 查看订阅、缓存或配置 | `paperx watch list`、`paperx store stats`、`paperx config list` |

参数不确定时运行 `paperx <command> --help`。按需查看[标识符格式](reference.md#标识符)、[JSON 字段](reference.md#--json-输出结构)或[退出码](reference.md#退出码)。

## 检索与续跑

- `-n` 限制每个来源的结果数。用 `paperx sources` 查看可用来源，`core` 和 `zenodo` 需要用 `-s` 指定。原生 `--filter` 仅适用于单源 `openalex` 或 `crossref`。见[搜索参数](reference.md#search-参数详解)。
- 检查 `errors` 和 `source_status`。部分来源失败时，有结果仍可能退出 `0`，应说明覆盖范围。零结果且有来源失败时退出 `3`，不能据此断言没有相关论文。需要任一来源失败都退出 `3` 时加 `--fail-on-source-error`。
- 批量输入可用 UTF-8 JSON 数组或 JSONL，例如 `["graph learning", "diffusion models"]`。输入和输出文件须不同。续跑时沿用原输出文件，`--fresh` 全量重查。
- `empty` 默认重查，`--trust-empty` 才复用。`partial` 仅在所有失败来源都有有效冷却时间时复用。即使状态为 `cached`，仍要检查 `errors`。见[批量输入与续跑](reference.md#search-batch-条目与续跑)。

## 下载与精读

`fetch` 可直接用 arXiv ID、DOI 或 PMCID。其他标识先用 `resolve`，检查 `entries[].pdf_lookup_id` 或 DOI 是否为上述类型。若仍只有原始 PMID 等不适用的标识，说明缺少下载所需的编号。

- 指定 arXiv 版本时保留 `vN` 后缀。`resolve` 返回的 `pdf_lookup_id` 会保留所请求的版本。
- 从 `artifacts.pdf.path` 读取 PDF。未取到时查 `notes` 和 `errors`。DOI 查不到开放版本时可加 `--deep`。若提示 `Unpaywall was not queried`，按[配置说明](reference.md#配置键与环境变量)检查联系邮箱。
- `tex` 和 `html` 只支持 arXiv。读长文时若 `chunk.done` 为 `false`，用 `--offset` 传入 `chunk.end` 续读。没有 LaTeX 源码时试 `html`，再回退到 PDF。
- **取表格**用 `paperx html <arxiv-id> --table N`，也可传表格 ID 或标题片段。纯数字只按 `html --files` 中从 1 起的位置查找，可能与论文编号不同。表题配对告警、图片型表格或 LaTeXML 报错时回查原文。表格截断时用 `html --raw` 或 `tex`。
- **看插图**先用 `paperx tex <arxiv-id> --files --json`，按图注和标签定位 `figure_groups`，再对该组的 `render_indices` 逐个用 `--render N --output figure-N.png`。组号、图片序号和论文图号可能不同。用 `html --files --json` 对照图号与子图 `panels`。纯 TikZ 或无法渲染的 EPS 改看 PDF。

## 版本核验与 Zotero

用 `resolve --json` 获取建条目所需字段，避免直接采用 `search` 的 DOI 和日期。`extra.abstract_dois` 只代表摘要中出现的 DOI。默认优先正式版，用户指定预印本时加 `--preprint`。

1. 逐项检查 `entries[]`。有 `error` 的条目单独报告，区分未找到与上游故障。
2. 若 `verification.needs_verification` 为真或 `verification.checks.cross_check_status` 为 `conflict`，打开 `verification.verification_urls` 中的官方页面，按 `verification.warnings[].hint` 核对出版信息。优先用智能体自带的浏览器（如侧边栏浏览器），也可通过 CDP（如 Chrome DevTools MCP）连接外部浏览器，或用其他能读取原页面的网页工具。无法确认或仍有冲突时标注待核验，暂缓建条目。
3. `identifiers.magic_wand_id` 为空时，不要自行补入旧 ID 或未核实的 DOI。核验后使用 `zotero` 对象。只有用户要求写入文献库时才执行相应操作。

字段含义见[定版结果](reference.md#resolve-输出详解)和[核验告警码](reference.md#核验告警码)。

## 引文与本地操作

- `graph` 接受 DOI、arXiv ID 或 OpenAlex W-ID。`--references` 查目标论文引用了谁，`--cited-by` 查谁引用了它。预印本参考文献为空时，尝试用正式版 DOI 重查。
- 需要订阅时用 `paperx watch add "主题"`，`paperx watch check` 会查询新增论文并更新已见论文列表。
- 清理缓存先运行 `paperx store gc` 预览，用户要求实际删除时才加 `-y`。
- 遇到配额、HTTP 403 或文件格式问题，查看[故障排查](reference.md#故障排查)。

## 找不到命令时

若 `paperx --version` 提示找不到命令，且用户未要求安装，提供下面的安装方式（需要 Python 3.11+；如需锁定特定版本可在仓库地址后追加 `@<tag>`）。

```powershell
uv tool install "paperx[pdf] @ git+https://github.com/Jian-1197/papersearch.git"
```
