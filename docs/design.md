# paperx 架构与设计说明

本文面向项目维护者与贡献者，记录 `paperx` 的分层约束、关键取舍及部分实测结论。日常使用与命令参数请见 [skills/paperx/SKILL.md](../skills/paperx/SKILL.md) 与 [skills/paperx/reference.md](../skills/paperx/reference.md)。

---

## 1. 分层与依赖隔离

```text
paperx/
├── core/          模型、标识符归一化、按 host 限流、429 分类、CAS 存储、用户配置
├── sources/       8 源并发搜索 + OpenAlex 引文图
├── fetch/         原子下载、OA 回退链、魔数与标题校验
├── cite.py        引用解析（arXiv→正式发表版升级）、META 缓存与规范 BibTeX/RIS 生成
├── texsource.py   arXiv LaTeX 源码无损拼接与图片渲染
├── htmlsource.py  arXiv LaTeXML HTML 投影与表格提取
└── cli/           argparse 参数树、search-batch、watch 与渲染
```

**分层铁律**：每一层只能依赖它下面的层。

- `sources/` 只负责发现与元数据归一化，**绝不写盘**。
- `fetch/` 是唯一拉取文件字节并写入本地 store 的层，**不解析正文内容**，且不反向依赖 `sources/`。
- `texsource.py` 与 `htmlsource.py` 只读取已落盘 artifact，**绝不联网**。
- `cli/` 只做参数映射、编排与输出排版，不在 CLI 层重复实现网络或解析逻辑。

### 依赖分组取舍

- **`pymupdf` 作为核心依赖**：实测真实 arXiv 源码包中约 **41% 的图片引用是矢量 PDF**（含绘图指令而无可提取文字）。如果把光栅化引擎做成可选依赖，默认安装下接近一半插图无法查看，因此将 `pymupdf` 放在核心依赖中，同时保持其余模块延迟导入。
- **刻意不引入 `lxml`**：BeautifulSoup 统一使用标准库 `html.parser`，避免引入体积最大的 C 扩展依赖，降低跨平台安装与后续打包复杂度。
- **`pypdf` 仅作为 `[pdf]` 可选依赖**：仅用于 `fetch` 阶段的 PDF 标题相似度校验，未安装时优雅降级为“无法校验”，不阻断下载。
- **CLI 使用标准库 `argparse`**：不引入 click/typer，避免额外依赖树，且 `subparsers` 与多子命令结构天然契合。

---

## 2. 标识符归一化与去重模型

### 统一标识符（`core/ids.py`）

arXiv / DOI / OpenReview / PMID / PMCID / OpenAlex 统一解析为 `PaperId`：

- arXiv 版本号单独拆出存储，使 `2406.13155` 与 `2406.13155v3` 映射到同一篇论文记录。
- 识别 arXiv 的 DataCite 预印本 DOI（`10.48550/arXiv.*`），将其与正式出版商 DOI 区分开。
- 老式带斜杠的 arXiv ID（如 `hep-th/9901001`）在落盘键中扁平化为 `hep-th__9901001`。
- URL 解析前先剥离 query/fragment（OpenReview 的 `id=` 参数除外），正文粘贴场景下剥离尾部标点（如 `)`、`.`）。

### 跨源去重与合并（`core/model.py`）

- 跨源合流使用**多键等价（`identity_keys()`）**：同时索引正式 DOI、arXiv stem（含 DataCite arXiv DOI）以及「归一化标题 + 第一作者姓氏（兼容 `Family, Given` 与去重音）」，解决 arXiv 无 DOI 而 ACM/Crossref 有 DOI 时无法合流的问题；若两条记录携带**不同正式出版商 DOI**，拒绝仅凭标题合并（避免混淆会议版与期刊扩展版）。
- 8 个默认源按优先级排序（`arxiv, openreview, acm, europepmc, openalex, crossref, core, zenodo`），合并采用 **Merge-Enrich**：主身份与 `pdf_url` 遵循 first-wins（优先保住 arXiv 原生 ID 与直链），同时吸收低优先级源提供的正式 `doi`、`venue`、卷期页码、`citations`、`references` 等书目字段，并在 `extra.sources` 记录合流来源。

### 引用解析与规范 BibTeX（`cite.py`）

- 默认优先解析**正式发表版（期刊/顶会）**，传 `--preprint` 可显式保留 arXiv 预印本。
- arXiv 升级链：`arXiv 自身 publisher DOI` → `OpenAlex (10.48550/arXiv.<id>)` → `OpenAlex 标题匹配` → `Crossref 标题匹配` → `OpenReview 已录用论文`（标题回退强制校验标题相似度 + 作者姓氏 + 年份下界，避免误升）；拿到正式 DOI 后进一步通过 Crossref 补全卷/期/页码与出版社；若升级链路遭遇 429/网络异常则不将未确认的预印本写入 `checked_published` 缓存，避免缓存污染。
- OpenReview ID/URL 引用在 OpenReview `/notes` 要求匿名交互验证时自动回退至 OpenAlex 的 landing URL 索引（`search -s openreview` 走 `/notes/search`，保持匿名可用）。
- 完整元数据按内容寻址写入 `Store(META)`，不再从残缺的 PDF/LaTeX 下载索引构造缺作者条目；BibTeX 区分 `@inproceedings`/`@article`/`@misc`（arXiv 标准 `eprint`/`archivePrefix`/`primaryClass`），对缩写/混排大小写词自动加花括号保护并生成批内无冲突 citekey。

---

## 3. 为什么采用 `tex` + `html` 双入口阅读

早期版本曾尝试把 LaTeX/HTML/PDF 统一清洗成纯文本章节树，但这类清洗往往会丢弃表格、公式、插图和 `\cite`——而科研阅读与 AI Agent 最常核查的正是表格里的数值和公式本身。因此项目改为**无损优先、双入口互补**的设计：

### 主入口：`tex`（`paperx/texsource.py`）

只做两件不丢信息的处理：

1. **拼接子文件**：递归展开 `\input` / `\include` / `\subfile` / `\InputIfFileExists`（带深度与总字符数上限，防止循环引用）。实测真实 arXiv 源码包中，多篇论文的入口 `main.tex` 仅包含约 3% 的正文（例如 1,719 字符 vs 拼接后 65,189 字符），核心表格往往位于被 `\input` 的子文件中。
2. **剥离未发布注释**：移除 `%` 注释（保留 `verbatim`/`lstlisting`/`minted` 环境与 `\%`）、`\begin{comment}...\end{comment}` 以及 `\iffalse...\fi`，避免把作者弃用的旧版实验表格重新当作正文输出。

入口 `.tex` 文件不靠文件名猜测，而是基于内容启发式挑选：若正文与附录同时包含 `\documentclass`，优先选择正文更长、`\section` 更多的文件，并在 `warnings` 中显式记录被忽略的候选文件。

图片解析按 LaTeX 规则展开 `\graphicspath`、扩展名与大小写，并区分 `raster`（png/jpg，可直接查看）、`vector`（pdf/eps，需 `--render` 光栅化）和缺失引用（`resolved: false`）。

### 第二入口：`html`（`paperx/htmlsource.py`）

arXiv 的 LaTeXML 渲染补足了纯 LaTeX 源码难以低成本表达的三类信息：

1. **真实表格网格**：LaTeXML 产出标准 `<td>`/`<th>` 及其 `rowspan`/`colspan`。将其展开为矩形网格后，按数据集分组的结果表不会因首行之后的空单元格导致数值归错组。
2. **源码缺失内容**：实测存在论文源码包只上传了 1 张 `tabular`，但 HTML 渲染页包含完整 6 张表的情况。
3. **现成图片 URL**：HTML 中的相对图片路径可直接解析为 `arxiv.org` 绝对 URL，无需解包源码。

同时它明确暴露自身边界而不静默跳过：

- **图片型表格**（实测约 17% 的表以图片发布）：标为 `extractable: false` / `size=image`，正文输出明确占位提示与 caption。
- **MathML 双重文本**：仅提取 `<annotation encoding="application/x-tex">`，避免 `get_text()` 将同一公式输出两遍。
- **LaTeXML 渲染错误**：保留 `ltx_ERROR` 并在正文与 `warnings` 中显式标记。

因为 HTML 存在一定比例的图片型表格，而 LaTeX 源码通常保留完整 `tabular`，所以 `tex` 为默认主入口，`html` 为表格与补全入口，非 arXiv 或无源码论文则通过 `fetch --pdf --json` 读取原始 PDF。

---

## 4. 并发搜索、限流与 429 分治

### 按 Host 分桶的共享限流（`core/ratelimit.py`）

- 所有请求通过同一个 `RateLimiterRegistry` 按目标 host 分桶，`sources/` 与 `fetch/` 共用同一套限流 gate，避免下载绕过搜索限流。
- **`acm` 与 `crossref` 共享 `api.crossref.org` gate**：ACM 搜索底层走 Crossref 的 DOI 前缀过滤（`prefix:10.1145`），按 connector 各自限流无法表达这一共享约束。
- **`arxiv.org` 与 `export.arxiv.org` 归并为同一 3 秒 gate**：arXiv 的请求间隔限制按 IP 全局生效，而非按子域名分别计算。
- `acquire(timeout)` 将等待间隔也纳入超时预算，超预算直接抛出 `GateTimeout` 且不消耗配额槽位。

### 为什么不引入跨进程文件锁，而提供 `search-batch`

进程内 `threading.Lock` 限流简单、无平台兼容性隐患；而多进程文件锁在 Windows 与受限沙箱环境下容易出现锁竞态与残留损坏。因此对于几十条以上的批量查询，设计了单进程串行、每条原子落盘、支持配置指纹校验与断点续跑的 `paperx search-batch`，从使用模式上消除多进程并发打爆上游 API 的问题。

### 429 分类与防雪崩重试（`core/http.py`、`sources/base.py`）

- **区分瞬时限速与额度耗尽**：收到 429 时检查 `X-RateLimit-Reset` 或超长 `Retry-After`；确认为额度耗尽时抛出 `QuotaExhausted` 立即失败并说明恢复时间，避免无意义重试加剧封禁；瞬时限速才执行指数退避重试。
- **20% 向下抖动（jitter）**：避免多线程同时触发 429 后在同一时刻集体重试造成惊群。
- **CORE 匿名档特判**：无 `CORE_API_KEY` 时每分钟配额极低，遇 429 直接返回带配置提示的错误，不连撞三次。
- **守护线程超时**：`search_all` 使用私有 daemon 线程池执行同步连接器，单源超时不会拖住进程退出；单源失败默认进入 `errors`/`warnings`（退出码 `0`），脚本需要严格模式时显式传 `--fail-on-source-error`（退出码 `3`）。

---

## 5. 取件回退链与内容寻址存储

### 内容寻址存储（`core/store.py`）

- 对象按字节内容的 `sha256` 落盘，不同标识符风格指向同一文件时自动去重、不会命名冲突。
- 写入统一走临时文件 + `os.replace` 原子替换，下载或写盘中断不会破坏已有缓存。
- 索引键同时做路径字符校验与 `resolve().is_relative_to(index_dir)` 双重防路径穿越检查。

### PDF 候选链与防错检（`fetch/fallback.py`、`fetch/verify.py`）

- 候选顺序：标识符原生直链（arXiv / PMCID）→ 元数据 `pdf_url` → OpenAIRE → Unpaywall（需配置 `email`）。
- **魔数校验**：拦截返回 HTTP 200 却是 HTML 登录/付费墙页的伪 PDF；同时 `fetch --json` 的 `format` 字段以实际字节魔数判定（纠正 arXiv 对部分早期论文 `/e-print/` 直接返回 PDF 却被标作 latex 的现象）。
- **非对称标题相似度校验**：包含度按参考标题（左侧）token 计分，既容忍仓储元数据追加副标题，又防止单向片段误判；`--force` 重取时自动回填索引中记录的旧标题做防篡改比对。

---

## 6. 配置优先级与 CLI 契约

- **配置文件优先于 `setx`**：`~/.paperx/config.json` 跨终端与计划任务持久生效，避免 Windows `setx` 仅对新进程生效导致的“静默跳过 Unpaywall”困惑；环境变量仍具备更高优先级（`PAPERX_<VAR>` > `<VAR>` > 配置文件），方便单次命令临时覆盖。
- **退出码契约**：
  - `0`：成功（含“正常完成但零结果”）。
  - `1`：用法或参数错误（主动捕获 `argparse` 默认的 `2` 并重映射为 `1`）。
  - `2`：资源未找到或当前标识符不支持该格式。
  - `3`：部分数据源失败（`search --fail-on-source-error` 或 `search-batch`）。
  - `130`：`Ctrl+C` 中断。
