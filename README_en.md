# paperx

[简体中文](README.md) | English

**A command-line tool for searching academic sources, downloading open-access papers, tracing citations and reading arXiv source files, tables and figures.**

Use `paperx` directly in a terminal or let an agent call it through the companion skill. This keeps academic search and reading tools available without loading multiple MCP servers' tool definitions into unrelated tasks. Codex, for example, starts with metadata such as the skill name and description. It reads the instructions when it selects the skill and looks up flags and output fields as needed.

## Features

- **Multi-source search.** `search` queries `arxiv`, `openreview`, `europepmc`, `openalex` and `crossref` concurrently by default. It merges records by identifier and fills in publication details and citation counts. Use `-s` to select sources, including `core` and `zenodo`.
- **Resumable batches.** `search-batch` runs queries from JSON or JSONL in sequence and saves each result. Each process limits requests per host and distinguishes temporary throttling from exhausted quotas.
- **Full-text downloads.** `fetch` checks file formats and caches PDFs, LaTeX and HTML by content hash. DOI lookups use Unpaywall by default. Add `--deep` to also try CORE, Europe PMC and OpenAIRE.
- **arXiv reading.** `tex` expands `\input` files, preserves equations, tables and citations, and can render vector figures. `html` converts the text to Markdown and expands merged table cells.
- **Publication checks.** `resolve` accepts [paper identifiers](skills/paperx/reference.md#标识符) such as DOIs, arXiv IDs and PMIDs. It looks for the published version by default. Use `--preprint` to keep the preprint. Results separate published and preprint DOIs and include structured Zotero metadata and cross-check warnings.
- **Citations and topic tracking.** `graph` uses OpenAlex to find references and citing papers. `watch` saves topics locally. Run `watch check` to see new papers.

## Installation

Requires Python 3.11+. Choose one of the following [uv](https://docs.astral.sh/uv/guides/tools/) commands. Replace `<tag>` and `<version>` with the tag and matching version from [GitHub Releases](https://github.com/Jian-1197/papersearch/releases), for example `v0.3.1` and `0.3.1`.

**Direct installation**

```bash
# Install a released wheel
uv tool install "https://github.com/Jian-1197/papersearch/releases/download/<tag>/paperx-<version>-py3-none-any.whl"

# Or install from a Git tag with the optional [pdf] extra for PDF title checks
uv tool install "paperx[pdf] @ git+https://github.com/Jian-1197/papersearch.git@<tag>"
```

**Editable installation from source**

```bash
git clone https://github.com/Jian-1197/papersearch.git
cd papersearch

# Install globally with uv (add [pdf] for PDF title verification on download)
uv tool install -e ".[pdf]"    # or simply: uv tool install -e .

# Or install with pip
pip install -e ".[pdf]"        # or simply: pip install -e .
```

### Quick start

Check the installation, then run one query against two sources. `-n 5` requests up to five results **per source**, so the merged list may contain more than five papers.

```bash
paperx --version
paperx search "graph neural networks" -s arxiv,openalex -n 5 --json
```

Use [`search-batch`](skills/paperx/reference.md#search-batch-条目与续跑) for multiple independent queries. Rate limits are shared only within a process. Avoid running multiple processes against the same source at once.

To inspect figure groups, run `paperx tex 1706.03762 --files`. The two panels of Figure 2 use `--render 2` and `--render 3`. Figure 3 uses `--render 4`. Check captions and table positions with `paperx html 1706.03762 --files`, then select a table with `--table N`. Positions start at 1. An out-of-range position returns exit code 2.

### Upgrading to 0.3.1

For a `uv tool` installation, add `--reinstall` after `install` in the original command and use `v0.3.1` and `0.3.1` for the tag and version. For an editable installation, update the source and run `uv tool install --reinstall -e ".[pdf]"` from the repository root. Check `paperx --version` and update the Agent skill to match.

If you are upgrading from 0.2.x, also review the following changes.

- **Cache and revisions.** Keep `~/.paperx`. Older metadata is refreshed on the next lookup. Matching full-text files can still be reused. For a specific revision, keep the suffix in `fetch`, `tex` and `html`, as in `paperx fetch 1706.03762v7 --pdf`. Unversioned requests use a separate cache entry. Refresh it with `-f`.
- **Scripts and citations.** Check `errors` even when a search returns papers. Pass `--fail-on-source-error` to require all requested sources to succeed. The `resolve` field `verification.checks.cross_check_status` now supports `conflict`. Review the original record when sources conflict or `magic_wand_id` is empty. The `extra.abstract_dois` list contains only DOI mentions in the abstract.

### Configuration Keys

Unpaywall requires a contact email. Without one, `fetch` skips that service. Ordinary searches still work. Replace the example address with your own. Crossref and OpenAlex can use this address too.

```bash
paperx config set email you@example.org
```

`paperx config set <key> <value>` writes to `~/.paperx/config.json` by default. `paperx config list` shows only file settings. Environment variables take precedence over the file, and the `PAPERX_` form of each variable takes precedence over the unprefixed form. Within each source, provider-specific emails take precedence over the shared email. See the [lookup order](skills/paperx/reference.md#配置键与环境变量).

| Key | Environment Variable | Purpose |
|---|---|---|
| `email` | `PAPERX_EMAIL` / `EMAIL` | Shared contact email |
| `unpaywall_email` | `PAPERX_UNPAYWALL_EMAIL` / `UNPAYWALL_EMAIL` | Unpaywall contact email |
| `crossref_email` | `PAPERX_CROSSREF_EMAIL` / `CROSSREF_EMAIL` | Crossref contact email |
| `openalex_email` | `PAPERX_OPENALEX_EMAIL` / `OPENALEX_EMAIL` | OpenAlex contact email |
| `openalex_api_key` | `PAPERX_OPENALEX_API_KEY` / `OPENALEX_API_KEY` | Use your OpenAlex account quota |
| `core_api_key` | `PAPERX_CORE_API_KEY` / `CORE_API_KEY` | Use your CORE account quota |
| `zenodo_access_token` | `PAPERX_ZENODO_ACCESS_TOKEN` / `ZENODO_ACCESS_TOKEN` | Access Zenodo records your account can read |

> `PAPERX_HOME` sets the data and configuration directory, which defaults to `~/.paperx`. Set `PAPERX_NO_COLOR=1` or `NO_COLOR=1` to disable ANSI colors.

## Agent Skill & Full Usage Guide

For terminal use, the CLI is all you need. To use `paperx` with an agent, first check that `paperx --version` works in the agent's shell, then install the skill.

Download `paperx-skill-<tag>.zip` for your CLI version from [GitHub Releases](https://github.com/Jian-1197/papersearch/releases) and extract its `paperx/` folder into the skills directory. Alternatively, copy or symlink [skills/paperx/](skills/paperx/) from this repository. Keep the two Chinese-language files together.

- [SKILL.md](skills/paperx/SKILL.md) guides command selection, result interpretation and fallbacks.
- [reference.md](skills/paperx/reference.md) provides the full `--help` text, batch input examples, JSON fields, exit codes and troubleshooting guidance on demand.

| Local client | All projects for this user | Current project only |
|---|---|---|
| [Codex](https://learn.chatgpt.com/docs/build-skills) | `~/.agents/skills/paperx/` | `.agents/skills/paperx/` |
| [Claude Code](https://code.claude.com/docs/en/skills) | `~/.claude/skills/paperx/` | `.claude/skills/paperx/` |

## Architecture

```text
paperx/
├── core/          # Paper model, ID normalization, per-host rate limiter, 429 handling, CAS store, config
├── sources/       # 7 search connectors and the OpenAlex citation graph
├── fetch/         # Atomic staging downloads, OA fallback resolvers, magic-byte & title verification
├── resolve/       # Authoritative ID resolution, preprint upgrade, cross-source audit & Zotero metadata mapping
├── texsource.py   # Lossless arXiv LaTeX splicing & PyMuPDF figure rendering (never touches network)
├── htmlsource.py  # arXiv LaTeXML HTML projection & rectangular table extraction (never touches network)
└── cli/           # argparse command tree, search-batch, watch, and table/JSON rendering
skills/paperx/     # AI Agent skill package & full CLI reference
docs/design.md     # Architecture & design rationale for developers
docs/git-workflow.md  # Commits, tags and releases
```

See the [architecture and design rationale](docs/design.md) and the [commit and release guide](docs/git-workflow.md).

## Testing & Verification

```bash
uv sync --all-extras
uv run pytest tests -q

# Standalone offline behavioral verification suites
uv run python scripts/verify_core.py
uv run python scripts/verify_sources.py      # pass --online for live API checks
uv run python scripts/verify_fetch.py        # pass --online for live download checks
uv run python scripts/verify_cli.py
```

## Upstream References & Acknowledgments

`paperx` draws inspiration and design references from two open-source MCP projects:

- [**openags/paper-search-mcp**](https://github.com/openags/paper-search-mcp) (MIT License) — Reference for multi-source academic connectors, the unified `Paper` metadata model, open-access PDF fallback chains, and OpenAlex citation-graph queries.
- [**blazickjp/arxiv-mcp-server**](https://github.com/blazickjp/arxiv-mcp-server) (Apache-2.0 License) — Reference for arXiv identifier normalization, shared sync/async rate-limiting gates, atomic staging downloads, and deep arXiv reading workflows.

## License

Released under the [MIT License](LICENSE).
