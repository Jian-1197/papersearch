# paperx

[简体中文](README.md) | English

**Unified academic literature CLI: multi-source search, open-access fetching, citation graphs, and lossless arXiv reading.**

**Motivation**: Globally mounting academic search and paper-reading MCP servers injects dozens of tool schemas into every prompt—wasting context window even in non-research projects. `paperx` consolidates and refactors the core capabilities of two mature academic MCP servers into a **CLI + Skill** workflow: zero baseline context overhead, loaded on demand only when searching or reading papers, backed by a single `Paper` model, a shared per-host rate limiter, and a content-addressed local store.

## Features

- **8 Concurrent Academic Sources + Deduplication**: `arxiv`, `openreview`, `acm`, `europepmc`, `openalex`, `crossref`, `core`, `zenodo`.
- **Resumable Batch Search**: `paperx search-batch` runs JSON/JSONL query lists serially with atomic per-item checkpoints.
- **OA Fallback & Verification**: Content-addressed (`sha256`) storage for PDF / LaTeX / HTML with OpenAIRE / CORE / Europe PMC / Unpaywall fallback, magic-byte validation, and title-similarity checks.
- **Lossless arXiv Reading**: `tex` splices `\input` trees while keeping tables, equations, and citations intact (plus PyMuPDF PNG rendering for vector figures); `html` projects LaTeXML into Markdown with expanded rectangular tables.
- **Citations, Citation Graph & Topic Watch**: BibTeX/RIS export (`cite`), 1-hop OpenAlex citation graphs (`graph`), and local topic tracking (`watch`).
- **Unified Rate Limiting & 429 Handling**: Shared per-host gates across search and fetch, distinguishing transient throttling from quota exhaustion.

## Installation

Requires Python 3.11+.

```bash
git clone https://github.com/Jian-1197/papersearch.git
cd papersearch

# Install globally with uv (recommended)
uv tool install -e ".[search,pdf]"

# Or install with pip
pip install -e ".[search,pdf]"
```

Configure a contact email once for Unpaywall OA PDF lookup and Crossref's polite pool:

```bash
paperx config set email you@example.org
```

> Optional keys (`core_api_key`, `openalex_api_key`, `openalex_email`, `zenodo_access_token`) can be set via `paperx config set <key> <value>` or matching environment variables.

## Agent Skill & Full Usage Guide

Detailed CLI workflows, command flags, JSON output schemas, exit codes, and known pitfalls are bundled as a ready-to-use AI Agent skill inside this repository (in Chinese):

- Skill guide: [skills/paperx/SKILL.md](skills/paperx/SKILL.md)
- Full `--help` & JSON reference: [skills/paperx/reference.md](skills/paperx/reference.md)

Copy or symlink `skills/paperx` into your agent's skills directory (e.g., `~/.codex/skills/paperx`, `~/.claude/skills/paperx`), or run `paperx --help` directly.

## Architecture

```text
paperx/
├── core/          # Paper model, ID normalization, per-host rate limiter, 429 handling, CAS store, config
├── sources/       # 8 search connectors + OpenAlex citation graph (never writes to disk)
├── fetch/         # Atomic staging downloads, OA fallback resolvers, magic-byte & title verification
├── texsource.py   # Lossless arXiv LaTeX splicing & PyMuPDF figure rendering (never touches network)
├── htmlsource.py  # arXiv LaTeXML HTML projection & rectangular table extraction (never touches network)
└── cli/           # argparse command tree, search-batch, watch, and table/JSON rendering
skills/paperx/     # AI Agent skill package & full CLI reference
docs/design.md     # Architecture & design rationale for developers (Chinese)
```

> For architectural layering, rate-limiting strategy, and why `paperx` uses lossless `tex` + `html` backends, see [docs/design.md](docs/design.md).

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
