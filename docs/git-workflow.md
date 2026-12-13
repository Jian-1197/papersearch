# paperx Git 提交与 Tag 版本规范

本文档结合本仓库现状（[pyproject.toml](../pyproject.toml)、[.github/workflows/ci.yml](../.github/workflows/ci.yml)、[.github/workflows/release.yml](../.github/workflows/release.yml) 与已有提交/标签历史）编写，作为本地日常提交、发版打 tag 与 CI/Release 触发的维护参考。

---

## 1. Git 提交规范（Conventional Commits）

仓库已有提交历史采用 **Conventional Commits**（小写英文祈使句），结构如下：

```text
<type>[optional scope][!]: <summary>

[optional body]

[optional BREAKING CHANGE: <description>]
```

### 1.1 常用 `type` 约定

| `type` | 适用场景 | 会触发版本升级（参考） |
|---|---|---|
| `feat` | 新增外部能力或用户可感知功能（新子命令、新标志、新解析源等） | Minor（`0.X.0`） |
| `fix` | 修复 bug、异常行为、边界条件或回归问题 | Patch（`0.X.Y`） |
| `refactor` | 内部重构、拆层或去冗余，**不改变外部契约** | 一般不单独发版，随下个版本发布 |
| `perf` | 性能优化（不改变外部语义） | Patch |
| `docs` | 仅文档更新（`README*.md`、`docs/`、`skills/paperx/`） | 不发版或随版本打包 |
| `test` | 新增或修正测试（`tests/`、`scripts/verify_*.py`），含 AST 分层门禁 | 不发版 |
| `build` / `ci` | 构建配置（`pyproject.toml`、`uv.lock`）或 `.github/workflows/` 调整 | 视变更性质而定 |
| `chore` | 杂项维护（`.gitignore`、目录整理、清理无用文件） | 不发版 |

### 1.2 推荐 `scope`（与架构分层一一对应）

为了配合项目单向分层并让 GitHub Release `--generate-notes` 自动生成清晰日志，可选按包分层填写 `scope`：

- `core`：`paperx/core/*`（模型、ID 解析、IO、限流、配额、CAS 存储、配置）
- `sources`：`paperx/sources/*`（各数据源连接器、`search_all`、引文图）
- `fetch`：`paperx/fetch/*`（原子下载、OA 回退、魔数/标题校验）
- `resolve`：`paperx/resolve/*`（预印本升级、交叉核验、Zotero 映射与 META 缓存）
- `tex` / `html`：`texsource.py`、`htmlsource.py`
- `cli`：`paperx/cli/*`（参数树、命令处理、退出码策略、渲染、`search-batch`、`watch`）
- `skills`：`skills/paperx/*`

### 1.3 书写规则

1. **标题行（Subject）**：
   - 使用英文小写祈使句（如 `add`、`fix`、`remove`、`unify`，不用 `added` / `fixes`），长度控制在 **72 字符以内**，末尾**不加句号**。
   - 若包含破坏性变更（删参数、改退出码、删子命令、不兼容 schema 等），在冒号前加 `!`（如 `refactor(resolve)!: remove cite exports and split resolve package`），并在正文补充 `BREAKING CHANGE:` 说明迁移方式。
2. **正文（Body）**：
   - 标题已足够清晰时可省略；若改动涉及**为什么这样改**、缓存版本号递增（如 `META_SCHEMA_VERSION`）、或实测约束，在空一行后补充要点说明。
3. **原子性原则**：
   - 不要把不相关的多件事混在同一个 commit；测试与对应源码/文档调整放在同一或紧邻的 commit，确保每个 commit 都能独立通过 `pytest` 与 AST 分层门禁。
   - 更改 CLI 参数、退出码或 `--json` 字段时，同步更新受影响的技能文档和示例。

### 1.4 同步 CLI 与技能文档

[发布工作流](../.github/workflows/release.yml) 单独打包 `skills/paperx/`，生成 `paperx-skill-<tag>.zip`。下载技能包的用户可能没有仓库 README。根据变更影响选择要更新的文件。

| 变更内容 | 更新位置 |
|---|---|
| 命令选择、结果判断、失败回退、独立使用所需的最短安装提示 | [SKILL.md](../skills/paperx/SKILL.md) |
| 参数、帮助文本、输入输出示例、配置、退出码、故障排查 | [reference.md](../skills/paperx/reference.md) |
| 项目用途、安装、快速开始、技能启用方式 | [中文 README](../README.md) 和 [英文 README](../README_en.md) |
| 实现原理、设计取舍、分层约束 | [设计文档](design.md) |

用 `uv run pytest tests/test_skill_docs.py -q` 检查技能包和 CLI 帮助的一致性。若修改了 JSON 示例或操作流程，还要核对对应命令的实际输出或离线测试。若更改了小节标题，检查指向该小节的链接。

### 1.5 禁止提交到本地仓库的文件

以下路径已在 `.gitignore` 中排除，提交前用 `git status` 检查不要误加（尤其是 `git add -f`）：

- `.paperx/`（本地运行时配置、缓存与配额状态）
- `paperx/_version.py`（由 `hatch-vcs` 在构建/同步时动态生成）
- `figure-*.png`（`paperx tex --render` 在当前目录生成的默认渲染图）
- `archive/`（本地轮次笔记与交接归档）
- `.venv/`、`dist/`、`build/`、`__pycache__/` 等构建与环境产物

---

## 2. 版本号与 Tag 规范

### 2.1 版本号来源

[pyproject.toml](../pyproject.toml) 使用 `hatch-vcs` 在构建时根据 Git 状态计算版本，无法获取版本时回退到 `0.1.0`。在干净的发布标签 `vX.Y.Z` 上构建时，包版本为 `X.Y.Z`。标签后的提交或工作区改动可能产生开发版本号。

`paperx --version` 优先读取构建时生成的 `paperx/_version.py`。本地切换提交或新建标签后，已有环境可能仍显示上次构建的版本。见[发版步骤](#32-打-tag-与发布流程)中的重新安装命令。

### 2.2 语义化版本（SemVer）递进规则

在 `0.x.y` 初始开发阶段（`Development Status :: 3 - Alpha`）与稳定期遵循以下递进规则：

| 版本位 | Tag 格式 | 适用条件 |
|---|---|---|
| **Major (`vX.0.0`)** | `v1.0.0` 及以上 | CLI 参数、退出码、JSON schema 与技能契约进入长期稳定承诺期后，出现不兼容变更时启用 |
| **Minor (`vX.Y.0`)** | `v0.Y.0` | **破坏性变更**（`0.x` 阶段删除命令/参数、修改退出码、不兼容存储 schema）或**重要新能力**（新增/重组架构层、支持全新权威源解析） |
| **Patch (`vX.Y.Z`)** | `v0.Y.Z` | **向后兼容**的 bug 修复、连接器适配、文档/技能修正、性能或测试补强 |

> **判断口诀**：只要用户或上游脚本需要改命令、改参数或改对退出码的判断，在 `0.x` 阶段**必须升 Minor（如 `0.Y.0`）**，不可只升 Patch。

### 2.3 预发布版本（Prerelease）格式约定

[发布工作流](../.github/workflows/release.yml) 使用以下正则表达式识别预发布标签。

```bash
^v[0-9]+\.[0-9]+\.[0-9]+(-|a|b|rc|dev)
```

为保持标签与构建产物的版本写法一致，本仓库统一使用 [PEP 440 规范化形式](https://peps.python.org/pep-0440/#pre-release-separators)，省略 `-rc.1`、`-alpha.1` 等写法中的分隔符。

- Alpha：`vX.Y.Za1`
- Beta：`vX.Y.Zb1`
- Release Candidate：`vX.Y.Zrc1`

上述标签会让发布工作流为 `gh release create` 加上 `--prerelease`。

---

## 3. 完整提交流程与发版 Checklist

### 3.1 提交前自检（每次 commit 前）

```powershell
# 1. 确认没有误包含调试文件或本地缓存
git status

# 2. 离线单测 + AST 分层门禁
uv run pytest tests -m "not live" -q

# 3. 四个独立离线行为校验脚本
uv run python scripts/verify_core.py
uv run python scripts/verify_sources.py
uv run python scripts/verify_fetch.py
uv run python scripts/verify_cli.py

# 4. 代码风格检查（pyproject.toml 已配 ruff 规则，dev 依赖未内置 ruff）
uvx ruff@0.17.7 check paperx tests scripts
```

> [.github/workflows/ci.yml](../.github/workflows/ci.yml) 在推送到 `main` 或提交 PR 时运行 Python 3.11 至 3.14 的离线 pytest 和四个独立验证脚本。3.11 任务还检查 Ruff。手动触发工作流可在 3.14 上追加联网实测。

### 3.2 打 Tag 与发布流程

推送匹配 `v*` 的 tag 会**立即触发** [.github/workflows/release.yml](../.github/workflows/release.yml)（跑测试 → `uv build` → 隔离验证 wheel → 打包 `paperx-skill-<tag>.zip` → 生成 `SHA256SUMS.txt` → 自动创建 GitHub Release）。

因此**严格按以下顺序操作，切勿跳过**（以下以 `<tag>` 代指目标版本如 `vX.Y.Z`）：

```powershell
# 1. 确认在 main 分支、工作区完全干净且与远端同步
git checkout main
git status                    # 必须无未提交修改

# 2. 跑全量离线验证（如有条件可设 $env:PAPERX_LIVE_TESTS="1" 加测 live）
uv run pytest tests -m "not live" -q
uv run python scripts/verify_core.py
uv run python scripts/verify_sources.py
uv run python scripts/verify_fetch.py
uv run python scripts/verify_cli.py

# 3. 推送主分支并等待 GitHub Actions CI 通过
git push origin main

# 4. 创建附注标签（Annotated Tag，不要用轻量 tag）
git tag -a <tag> -m "Release <tag>"

# 5. 重新构建本地 paperx，确认输出与目标版本一致
uv sync --all-extras --reinstall-package paperx
uv run paperx --version

# 6. 仅推送该新标签触发 Release 工作流（避免 --tags 误推临时本地标签）
git push origin <tag>
```

### 3.3 标签纠错原则

- **尚未推送到远端**：可直接删改重打：
  ```powershell
  git tag -d <tag>
  git tag -a <tag> -m "Release <tag>"
  ```
- **已经推送到远端且触发了 Release**：**严禁删除重推同名 tag**（已发布的 wheel、`SHA256SUMS.txt` 与用户缓存会失效不一致），应修复后直接递增版本号打下一个 tag（如升 Patch 位）。
