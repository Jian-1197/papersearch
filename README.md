# paperx

简体中文 | [English](README_en.md)

**学术文献命令行工具，支持多源检索、开放获取（OA）全文下载、引文查询和 arXiv 源码与图表阅读。**

`paperx` 把论文检索和阅读集中在一个 CLI 中，可以直接在终端使用，也可以通过配套 Skill 交给 Agent 调用。这样做是为了减少全局挂载多个学术 MCP 服务时，工具声明在无关任务中占用的上下文。以 Codex 为例，发现技能时只需加载名称、描述等元数据，选中技能后才读取操作说明，具体参数和输出字段按需查阅。

## 核心特性

- **多源检索**　`search` 默认并发查询 `arxiv`、`openreview`、`europepmc`、`openalex` 和 `crossref`，按标识符合并重复记录，补全出版信息与引用数。可用 `-s` 指定来源，包括 `core` 和 `zenodo`。
- **批量检索**　`search-batch` 串行执行 JSON 或 JSONL 中的多个查询式，逐条保存结果，支持断点续跑。同一进程按主机限制请求频率，区分临时限速和配额耗尽。
- **全文下载**　`fetch` 按内容哈希缓存 PDF、LaTeX 和 HTML，并检查文件格式。用 DOI 查找开放版本时，默认查询 Unpaywall，加 `--deep` 可继续尝试 CORE、Europe PMC 和 OpenAIRE。
- **精读 arXiv**　`tex` 拼接 `\input` 引用的源码，保留公式、表格和引用，还可渲染矢量图。`html` 将正文转为 Markdown，展开表格中跨行、跨列的单元格。
- **出版核验**　`resolve` 接受 DOI、arXiv ID、PMID 等[论文标识符](skills/paperx/reference.md#标识符)。默认查找正式发表版，加 `--preprint` 可保留预印本。结果区分正式版与预印本 DOI，提供 Zotero 结构化元数据和交叉核验告警。
- **引文与订阅**　`graph` 通过 OpenAlex 查询参考文献和被引论文。`watch` 在本地保存检索主题，运行 `watch check` 时报告新增论文。

## 安装

需要 Python 3.11+。以下直接安装命令使用 [uv](https://docs.astral.sh/uv/guides/tools/)，任选一种。将 `<tag>` 和 `<version>` 替换为 [GitHub Releases](https://github.com/Jian-1197/papersearch/releases) 中的标签和对应版本号，例如 `v0.3.1` 和 `0.3.1`。

**直接安装**

```bash
# 安装已发布的 wheel
uv tool install "https://github.com/Jian-1197/papersearch/releases/download/<tag>/paperx-<version>-py3-none-any.whl"

# 或从 Git 标签安装，带 [pdf] 可额外启用 PDF 标题校验
uv tool install "paperx[pdf] @ git+https://github.com/Jian-1197/papersearch.git@<tag>"
```

**从本地源码安装**

```bash
git clone https://github.com/Jian-1197/papersearch.git
cd papersearch

# 使用 uv 全局安装（带 [pdf] 可额外启用下载 PDF 标题校验）
uv tool install -e ".[pdf]"    # 或直接 uv tool install -e .

# 或使用 pip 安装
pip install -e ".[pdf]"        # 或直接 pip install -e .
```

### 快速开始

安装后检查命令是否可用，再用一个查询式检索两个来源。`-n 5` 表示每个来源最多取 5 条，合并去重后返回的总数可能超过 5 条。

```bash
paperx --version
paperx search "graph neural networks" -s arxiv,openalex -n 5 --json
```

多个独立查询式请用 [`search-batch`](skills/paperx/reference.md#search-batch-条目与续跑)。限流器只在进程内共享，避免同时启动多个进程访问同一来源。

精读图表时，先用 `paperx tex 1706.03762 --files` 查看主图分组。图 2 的两幅子图对应 `--render 2` 和 `--render 3`，图 3 对应 `--render 4`。用 `paperx html 1706.03762 --files` 核对图注和表格位置，再用 `--table N` 提取第 N 张表。数字从 1 起，越界返回退出码 2。

### 升级到 0.3.1

用 `uv tool` 安装的用户可以在原安装命令的 `install` 后加 `--reinstall`，将标签和版本换成 `v0.3.1`、`0.3.1`。本地可编辑安装请在更新源码后，从仓库根目录运行 `uv tool install --reinstall -e ".[pdf]"`。升级后用 `paperx --version` 确认版本，并同步更新 Agent 技能包。

从 0.2.x 升级时，另请注意以下变化。

- **缓存与版本**　无需删除 `~/.paperx`。首次核验会重新获取旧版元数据，可匹配的旧全文仍可复用。精读指定版本时，在 `fetch`、`tex` 和 `html` 中保留版本号，例如 `paperx fetch 1706.03762v7 --pdf`。不带版本号的请求单独缓存，使用 `-f` 刷新。
- **脚本与引用**　检索有结果时请同时检查 `errors`，需要任一来源失败就返回非零退出码时加 `--fail-on-source-error`。`resolve` 的 `verification.checks.cross_check_status` 新增 `conflict`。遇到冲突或 `magic_wand_id` 为空时，请先核对原始记录。`extra.abstract_dois` 只列出摘要中提到的 DOI。

### 可配置参数

Unpaywall 需要联系邮箱。没有可用邮箱时，`fetch` 会跳过该服务，普通检索仍可使用。将示例地址换成自己的邮箱，以下设置也可供 Crossref 和 OpenAlex 使用。

```bash
paperx config set email you@example.org
```

`paperx config set <key> <value>` 默认写入 `~/.paperx/config.json`。`paperx config list` 只列出文件配置。运行命令时，环境变量优先于文件，同一变量优先读取带 `PAPERX_` 前缀的值。在环境变量和文件各自内部，专用邮箱优先于通用邮箱。详见[配置查找顺序](skills/paperx/reference.md#配置键与环境变量)。

| 配置键 | 对应环境变量 | 说明 |
|---|---|---|
| `email` | `PAPERX_EMAIL` / `EMAIL` | 通用联系邮箱 |
| `unpaywall_email` | `PAPERX_UNPAYWALL_EMAIL` / `UNPAYWALL_EMAIL` | Unpaywall 专用邮箱 |
| `crossref_email` | `PAPERX_CROSSREF_EMAIL` / `CROSSREF_EMAIL` | Crossref 专用邮箱 |
| `openalex_email` | `PAPERX_OPENALEX_EMAIL` / `OPENALEX_EMAIL` | OpenAlex 专用邮箱 |
| `openalex_api_key` | `PAPERX_OPENALEX_API_KEY` / `OPENALEX_API_KEY` | 使用 OpenAlex 账户的请求额度 |
| `core_api_key` | `PAPERX_CORE_API_KEY` / `CORE_API_KEY` | 使用 CORE 账户的请求额度 |
| `zenodo_access_token` | `PAPERX_ZENODO_ACCESS_TOKEN` / `ZENODO_ACCESS_TOKEN` | 访问账户有权限读取的 Zenodo 记录 |

> `PAPERX_HOME` 指定数据与配置根目录，默认为 `~/.paperx`。设置 `PAPERX_NO_COLOR=1` 或 `NO_COLOR=1` 可关闭终端配色。

## Agent 技能包与使用指南

只在终端使用时，安装 CLI 即可。要让 Agent 调用 `paperx`，先在 Agent 使用的终端环境中确认 `paperx --version` 可运行，再安装技能包。

从 [GitHub Releases](https://github.com/Jian-1197/papersearch/releases) 下载与 CLI 版本匹配的 `paperx-skill-<tag>.zip`，将其中的 `paperx/` 文件夹解压到技能目录。也可以直接复制仓库里的 [skills/paperx/](skills/paperx/) 或创建指向它的符号链接。请保留同一目录下的两个文件。

- [SKILL.md](skills/paperx/SKILL.md) 帮助 Agent 选择命令、判断结果和处理回退。
- [reference.md](skills/paperx/reference.md) 收录完整 `--help`、批量输入示例、JSON 字段、退出码和故障排查，供按需查阅。

| 本地客户端 | 用户级安装路径 | 仅当前项目的安装路径 |
|---|---|---|
| [Codex](https://learn.chatgpt.com/docs/build-skills) | `~/.agents/skills/paperx/` | `.agents/skills/paperx/` |
| [Claude Code](https://code.claude.com/docs/en/skills) | `~/.claude/skills/paperx/` | `.claude/skills/paperx/` |

## 项目结构

```text
paperx/
├── core/          # Paper 模型、标识符归一化、按 host 限流器、429 分类、CAS 存储与配置
├── sources/       # 7 个搜索源连接器与 OpenAlex 引文图
├── fetch/         # 原子下载、OA 回退解析、魔数与标题相似度校验
├── resolve/       # 权威编号定版（预印本→正式发表版升级）、交叉核验与 Zotero 结构化元数据映射
├── texsource.py   # arXiv LaTeX 无损拼接与 PyMuPDF 图片渲染（不联网）
├── htmlsource.py  # arXiv LaTeXML HTML 投影与矩形表格提取（不联网）
└── cli/           # argparse 命令树、search-batch、watch 与表格/JSON 渲染
skills/paperx/     # AI Agent 技能包与完整 CLI 参考手册
docs/design.md     # 架构分层与设计取舍说明（供开发参考）
docs/git-workflow.md  # 提交、标签与发布流程
```

开发者可查阅[架构与设计取舍](docs/design.md)和[提交与发布流程](docs/git-workflow.md)。

## 测试与验证

```bash
uv sync --all-extras
uv run pytest tests -q

# 独立离线行为验证脚本
uv run python scripts/verify_core.py
uv run python scripts/verify_sources.py      # 加 --online 可做真实联网校验
uv run python scripts/verify_fetch.py        # 加 --online 可做真实下载校验
uv run python scripts/verify_cli.py
```

## 上游参考与致谢

`paperx` 在设计与改造过程中参考了以下两个开源 MCP 项目：

- [**openags/paper-search-mcp**](https://github.com/openags/paper-search-mcp)（MIT License）——参考了多源学术检索连接器、统一 `Paper` 模型、开放获取 PDF 回退链及 OpenAlex 引文图查询。
- [**blazickjp/arxiv-mcp-server**](https://github.com/blazickjp/arxiv-mcp-server)（Apache-2.0 License）——参考了 arXiv 标识符归一化、同步/异步共用限流器、原子暂存下载以及 arXiv 深度阅读工作流。

## 许可证

基于 [MIT License](LICENSE) 开源。
