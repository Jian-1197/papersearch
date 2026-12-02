# paperx

简体中文 | [English](README_en.md)

**统一的学术文献命令行工具（CLI）：多源并发搜索、开放获取（OA）回退下载、引文图与 arXiv 无损深读。**

**设计初衷**：直接在 AI Agent 中全局挂载学术搜索与论文阅读类 MCP Server 时，动辄几十个工具声明会常驻每次请求，即使在非科研项目中也会持续消耗上下文。`paperx` 参考两个成熟的学术 MCP 项目，将多源文献发现与 arXiv 深度阅读整合重构为 **CLI + Skill** 模式——平时零上下文开销，仅在真正需要检索或精读论文时按需触发技能并调用 CLI，同时在底层统一了 `Paper` 模型、按 host 分桶限流器与内容寻址本地存储。

## 核心特性

- **分工明确的多源检索 + 去重富化**：默认 5 源并发检索（`arxiv`、`openreview`、`europepmc`、`openalex`、`crossref`），`core` 与 `zenodo` 按需通过 `-s` 启用（并由 `core` 服务 OA PDF 回退）；跨源按多键等价合流并升级正式版标题、作者、出版年份、DOI、venue、卷期页码与引用数。
- **可断点续跑的批量检索**：`paperx search-batch` 支持 JSON/JSONL 批量查询与逐条原子落盘。
- **OA 回退下载与校验**：内容寻址（`sha256`）缓存 PDF / LaTeX / HTML，内置 OpenAIRE / CORE / Europe PMC / Unpaywall 回退、魔数校验与标题相似度校验。
- **arXiv 无损深读**：`tex` 自动拼接 `\input` 并保留完整表格/公式/引用，支持 PyMuPDF 渲染矢量图为 PNG；`html` 将 LaTeXML 投影为 Markdown 并展开跨行跨列表格。
- **权威编号定版、Zotero 元数据校验、引文图与主题追踪**：`resolve` 自动将预印本升级到正式期刊/会议版本，严格分离 `published_doi` / `preprint_doi` 并输出符合 Zotero `itemTypeFields` 的结构化字段与交叉核验告警（支持 arXiv、DOI、OpenAlex、OpenReview、Zenodo、CORE、PMID/PMCID）；`graph` 查 OpenAlex 一跳引用/被引；`watch` 做本地主题订阅。
- **统一限流与 429 分治**：search 与 fetch 共用按 host 分桶的限流 gate，自动区分瞬时限速与额度耗尽。

## 安装

需要 Python 3.11+。

**直接安装（推荐，无需手动克隆仓库）**：

```bash
# 从 GitHub Releases 下载并安装对应版本的 wheel（见 Releases 页面）
uv tool install "https://github.com/Jian-1197/papersearch/releases/download/<tag>/paperx-<version>-py3-none-any.whl"

# 或直接从 Git 仓库安装指定 tag / 主分支（带 [pdf] 可额外启用下载 PDF 标题校验）
uv tool install "paperx[pdf] @ git+https://github.com/Jian-1197/papersearch.git@<tag>"
```

**本地源码 / 开发模式安装**：

```bash
git clone https://github.com/Jian-1197/papersearch.git
cd papersearch

# 使用 uv 全局安装（带 [pdf] 可额外启用下载 PDF 标题校验）
uv tool install -e ".[pdf]"    # 或直接 uv tool install -e .

# 或使用 pip 安装
pip install -e ".[pdf]"        # 或直接 pip install -e .
```

首次使用建议配置联系邮箱（一条配置同时生效于 Unpaywall OA 查询与 Crossref / OpenAlex polite pool）：

```bash
paperx config set email you@example.org
```

### 可配置参数

通过 `paperx config set <key> <value>` 持久化到 `~/.paperx/config.json`（查看全部配置可用 `paperx config list`），也可通过环境变量临时覆盖（优先级：`PAPERX_<VAR>` > `<VAR>` > 配置文件）：

| 配置键 | 对应环境变量 | 说明 |
|---|---|---|
| `email` | `PAPERX_EMAIL` / `EMAIL` | **推荐首配**：全局默认联系邮箱，其他邮箱项未设置时自动复用（Unpaywall / Crossref / OpenAlex） |
| `unpaywall_email` | `UNPAYWALL_EMAIL` | 可选；单独覆盖 Unpaywall 联系邮箱，未设时复用 `email` |
| `crossref_email` | `CROSSREF_EMAIL` | 可选；单独覆盖 Crossref 联系邮箱，未设时复用 `email` |
| `openalex_email` | `OPENALEX_EMAIL` | 可选；单独覆盖 OpenAlex 联系邮箱，未设时复用 `email` |
| `openalex_api_key` | `OPENALEX_API_KEY` | 可选；提升 OpenAlex 请求额度上限 |
| `core_api_key` | `CORE_API_KEY` | 可选；提升 CORE 速率上限（匿名档每分钟仅数次请求） |
| `zenodo_access_token` | `ZENODO_ACCESS_TOKEN` | 可选；提升 Zenodo 速率上限并访问受限记录 |

> 另可通过环境变量 `PAPERX_HOME` 指定数据与配置根目录（默认 `~/.paperx`），设置 `PAPERX_NO_COLOR=1` 或 `NO_COLOR=1` 关闭终端配色。

## Agent 技能包与使用指南

完整的命令用法、参数参考、JSON 输出样例、退出码以及常见陷阱，已直接打包为 AI Agent 技能包放在仓库内：

- 技能主文档：[skills/paperx/SKILL.md](skills/paperx/SKILL.md)
- 完整 `--help` 与 JSON 参考：[skills/paperx/reference.md](skills/paperx/reference.md)

将 `skills/paperx` 复制或软链接到你使用的 Agent 技能目录即可启用（如 `~/.codex/skills/paperx`、`~/.claude/skills/paperx` 等）；也可以在 [GitHub Releases](https://github.com/Jian-1197/papersearch/releases) 下载对应版本的 `paperx-skill-<tag>.zip` 解压使用，人类用户也可直接运行 `paperx --help` 或查阅上述两份文档。

## 项目结构

```text
paperx/
├── core/          # Paper 模型、标识符归一化、按 host 限流器、429 分类、CAS 存储与配置
├── sources/       # 7 个搜索源连接器（默认 5 源 + core/zenodo 按需）+ OpenAlex 引文图（不写盘）
├── fetch/         # 原子下载、OA 回退解析、魔数与标题相似度校验
├── resolve/       # 权威编号定版（预印本→正式发表版升级）、交叉核验与 Zotero 结构化元数据映射
├── texsource.py   # arXiv LaTeX 无损拼接与 PyMuPDF 图片渲染（不联网）
├── htmlsource.py  # arXiv LaTeXML HTML 投影与矩形表格提取（不联网）
└── cli/           # argparse 命令树、search-batch、watch 与表格/JSON 渲染
skills/paperx/     # AI Agent 技能包与完整 CLI 参考手册
docs/design.md     # 架构分层与设计取舍说明（供开发参考）
```

> 关于分层约束、为什么采用 `tex` + `html` 双入口阅读、限流与 429 分治等设计背景，详见 [docs/design.md](docs/design.md)。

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
