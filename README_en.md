# paperx

[简体中文](README.md) | English

**Unified academic literature CLI: multi-source search, open-access fetching, citation graphs, and lossless arXiv reading.**

**Motivation**: Globally mounting academic search and paper-reading MCP servers injects dozens of tool schemas into every prompt—wasting context window even in non-research projects. `paperx` consolidates and refactors the core capabilities of two mature academic MCP servers into a **CLI + Skill** workflow: zero baseline context overhead, loaded on demand only when searching or reading papers, backed by a single `Paper` model, a shared per-host rate limiter, and a content-addressed local store.

## Features

- **Role-Separated Multi-Source Search + Merge-Enrich Deduplication**: Defaults to 5 high-signal search connectors (`arxiv`, `openreview`, `europepmc`, `openalex`, `crossref`), while keeping `core` and `zenodo` as opt-in (`-s`) discovery sources (`core` also serves OA PDF fallback); merges cross-source duplicates and upgrades preprints with formal titles, authors, publication dates, DOIs, venues, biblio fields, and citations.
- **Resumable Batch Search**: `paperx search-batch` runs JSON/JSONL query lists serially with atomic per-item checkpoints.
- **OA Fallback & Verification**: Content-addressed (`sha256`) storage for PDF / LaTeX / HTML with OpenAIRE / CORE / Europe PMC / Unpaywall fallback, magic-byte validation, and title-similarity checks.
- **Lossless arXiv Reading**: `tex` splices `\input` trees while keeping tables, equations, and citations intact (plus PyMuPDF PNG rendering for vector figures); `html` projects LaTeXML into Markdown with expanded rectangular tables.
- **Authoritative ID & Zotero Resolution, Citation Graph & Topic Watch**: `resolve` upgrades preprints to formal published versions by default (`--preprint` opt-out), separates `published_doi` vs `preprint_doi`, and emits Zotero-validated structured metadata with cross-source verification warnings (supporting arXiv, DOI, OpenAlex, OpenReview, Zenodo, CORE, and PMID/PMCID), alongside 1-hop OpenAlex citation graphs (`graph`) and local topic tracking (`watch`).
- **Unified Rate Limiting & 429 Handling**: Shared per-host gates across search and fetch, distinguishing transient throttling from quota exhaustion.

## Installation

Requires Python 3.11+.

**Direct installation (recommended, no manual clone required)**:

```bash
# Install a wheel directly from GitHub Releases (see the Releases page for tags)
uv tool install "https://github.com/Jian-1197/papersearch/releases/download/<tag>/paperx-<version>-py3-none-any.whl"

# Or install directly from a Git tag/branch (add [pdf] for PDF title verification on download)
uv tool install "paperx[pdf] @ git+https://github.com/Jian-1197/papersearch.git@<tag>"
```

**Local / editable development installation**:

```bash
git clone https://github.com/Jian-1197/papersearch.git
cd papersearch

# Install globally with uv (add [pdf] for PDF title verification on download)
uv tool install -e ".[pdf]"    # or simply: uv tool install -e .

# Or install with pip
pip install -e ".[pdf]"        # or simply: pip install -e .
```

Configure a contact email once (automatically shared by Unpaywall OA lookups and the Crossref / OpenAlex polite pools):

```bash
paperx config set email you@example.org
```

### Configuration Keys

Persist settings to `~/.paperx/config.json` with `paperx config set <key> <value>` (inspect with `paperx config list`), or override per invocation via environment variables (precedence: `PAPERX_<VAR>` > `<VAR>` > config file):

| Key | Environment Variable | Purpose |
|---|---|---|
| `email` | `PAPERX_EMAIL` / `EMAIL` | **Recommended**: default contact email automatically reused by Unpaywall, Crossref, and OpenAlex when provider-specific emails are unset |
| `unpaywall_email` | `UNPAYWALL_EMAIL` | Optional; Unpaywall-specific email overriding `email` |
| `crossref_email` | `CROSSREF_EMAIL` | Optional; Crossref-specific email overriding `email` |
| `openalex_email` | `OPENALEX_EMAIL` | Optional; OpenAlex-specific email overriding `email` |
| `openalex_api_key` | `OPENALEX_API_KEY` | Optional; raises OpenAlex rate/quota limits |
| `core_api_key` | `CORE_API_KEY` | Optional; raises CORE rate limits (anonymous tier allows only a few requests/min) |
| `zenodo_access_token` | `ZENODO_ACCESS_TOKEN` | Optional; raises Zenodo rate limits and unlocks restricted records |

> Runtime environment variables: `PAPERX_HOME` overrides the data/config directory (default `~/.paperx`); `PAPERX_NO_COLOR=1` or `NO_COLOR=1` disables ANSI colors.

## Agent Skill & Full Usage Guide

Detailed CLI workflows, command flags, JSON output schemas, exit codes, and known pitfalls are bundled as a ready-to-use AI Agent skill inside this repository (in Chinese):

- Skill guide: [skills/paperx/SKILL.md](skills/paperx/SKILL.md)
- Full `--help` & JSON reference: [skills/paperx/reference.md](skills/paperx/reference.md)

Copy or symlink `skills/paperx` into your agent's skills directory (e.g., `~/.codex/skills/paperx`, `~/.claude/skills/paperx`), download the ready-to-unzip `paperx-skill-<tag>.zip` archive attached to each [GitHub Release](https://github.com/Jian-1197/papersearch/releases), or run `paperx --help` directly.

## Architecture

```text
paperx/
├── core/          # Paper model, ID normalization, per-host rate limiter, 429 handling, CAS store, config
├── sources/       # 7 registered connectors (5 default search + opt-in core/zenodo) + OpenAlex citation graph (never writes to disk)
├── fetch/         # Atomic staging downloads, OA fallback resolvers, magic-byte & title verification
├── resolve/       # Authoritative ID resolution, preprint upgrade, cross-source audit & Zotero metadata mapping
├── texsource.py   # Lossless arXiv LaTeX splicing & PyMuPDF figure rendering (never touches network)
├── htmlsource.py  # arXiv LaTeXML HTML projection & rectangular table extraction (never touches network)
└── cli/           # argparse command tree, search-batch, watch, and table/JSON rendering
skills/paperx/     # AI Agent skill package & full CLI reference
docs/design.md     # Architecture & design rationale for developers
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
