# papersearch (`paperx`) Architecture & Design

`paperx` is structured into unidirectional layers with clear ownership boundaries so low-level reliability primitives, data models, external APIs, document parsers, authoritative resolution pipelines, and CLI rendering stay decoupled and independently testable.

## 1. Layer Architecture & Dependency Rules

Dependencies flow strictly downward, enforced repository-wide by AST import checks in `tests/test_layering_ast.py` (and `tests/test_reliability.py`):

```text
cli        (parser, commands, renderers, app, policy, output, search_batch, search_options, watch)
  │
resolve    (engine, upgrade, corroborate, rules, matching, zotero, audit, cache, models)
  │
fetch      (download, pdf, tex, html, fallback, verify, errors)
  │
sources    (base, 7 connectors, openalex_relations, SearchResult aggregation)
  │
parsers    (texsource, htmlsource — isolated document readers; never touch network)
  │
core       (stdlib-only foundation: io, dates, ids, model, http, health, ratelimit, quota, store, config, env, userconfig)
```

- **Strict downward-only imports**:
  - `paperx/core/` uses Python stdlib only (no third-party imports such as `requests`) and never imports any upper layer.
  - `sources/` handles discovery, metadata normalization, deduplication, and relevance diagnostics; it **never writes to disk** and never imports `fetch`, `resolve`, `parsers`, or `cli`.
  - `fetch/` is the only layer that downloads bytes and writes artifacts into the CAS store; it **never parses document contents** and never imports `sources`, `resolve`, `parsers`, or `cli`.
  - `texsource.py` and `htmlsource.py` only read already-stored artifacts (`core.io` + parser libs), **never touch the network**, and never cross-import each other.
  - `resolve/` handles authoritative identifier resolution, preprint upgrades, cross-source corroboration, and Zotero schema mapping; only `resolve/engine.py` imports `sources` (via `SourceFactory`), and `resolve` never imports `fetch`, `parsers`, or `cli`.
  - `cli/` handles CLI argument parsing, command orchestration, exit-code policy, and output rendering; `cli/output.py` uses stdlib only, and `cli/policy.py` / `cli/renderers.py` stay decoupled from `sources`, `fetch`, `resolve`, and `parsers`.

### Dependency Packaging Decisions

- **Batteries-included runtime dependencies**: `requests`, `feedparser`, `beautifulsoup4`, and `pymupdf` live in core `dependencies` so `uv tool install .` / `pip install .` works out of the box across all subcommands. In real arXiv source packages, ~**41% of `\includegraphics` references are vector PDFs** that cannot be inspected visually without rasterization. (`[search]` remains an empty extra alias for backward compatibility.)
- **Deliberately no `lxml`**: BeautifulSoup uses stdlib `html.parser` to avoid heavy C-extension build/packaging dependencies.
- **`pypdf` as optional `[pdf]` extra**: Used solely for PDF title similarity verification in `fetch`; when absent, verification degrades gracefully without blocking downloads.
- **Stdlib `argparse` CLI**: Zero third-party CLI framework dependencies (`click`/`typer`), keeping startup fast and subcommands self-contained.

## 2. Identifiers, Deduplication & Authoritative Resolution

### Unified Identifiers (`paperx/core/ids.py`)

arXiv, DOI, OpenReview, PMID, PMCID, OpenAlex, Zenodo, and CORE identifiers parse into a single immutable `PaperId`:

- arXiv version suffixes (`v3`) are split out into `PaperId.version`, ensuring `2406.13155` and `2406.13155v3` map to the same record.
- arXiv DataCite DOIs (`10.48550/arXiv.*`) and Zenodo repository DOIs (`10.5281/zenodo.<id>`) are distinguished from publisher DOIs.
- Legacy slashed arXiv IDs (`hep-th/9901001`) flatten safely to `hep-th__9901001` on disk.
- Bare numeric strings map strictly to `PMID`; CORE and Zenodo IDs require explicit `core:<id>` / `zenodo:<id>` prefixes or canonical URLs so numeric CORE IDs never collide with PubMed IDs.

### Cross-Source Dedupe & Merge-Enrich (`paperx/core/model.py`)

- Default cross-source deduplication uses **hard identifiers only** (`identity_keys(include_title=False)`): publisher/preprint DOI, arXiv stem, explicit `PMID:`, `PMCID`, OpenAlex `W...`, `zenodo:<id>`, and `core:<id>`. Passing `--merge-fuzzy` adds normalized full title + non-empty first-author surname matching while rejecting conflicting publisher DOIs.
- Registered sources follow priority order (`arxiv, openreview, europepmc, openalex, crossref` by default; `core, zenodo` opt-in via `-s`). Merging follows **first-wins** for primary identity and `pdf_url` while absorbing formal DOIs, venues, biblio fields, citations, and references from lower-priority connectors.
- `is_published_record()` in `core/model.py` is the single source of truth for formal publication state (reused by `resolve/rules.py:is_published_candidate()`).

### Authoritative Resolution & Zotero Mapping (`paperx/resolve/`)

Decomposed from a single module into focused single-responsibility components (with BibTeX/RIS export completely removed in favor of verified Zotero IDs and structured JSON):

- **`models.py`**: `ResolveResult`, `ResolutionRecord`, `UpgradeOutcome`.
- **`rules.py`**: Publication status classification, `CONFERENCE_SERIES_RE`, `infer_entry_type` (distinguishing formal Zenodo publications such as `publication/book` from `dataset`/`software` repository items), venue normalization, and internal OpenReview `_bibtex` field hydration (`parse_bibtex_fields`, `hydrate_from_embedded_bibtex`).
- **`matching.py`**: Title/author/year/venue compatibility checks and edition scoring (`is_same_paper_for_upgrade`, `score_and_pick_match`), enforcing Tier 2 title-search safety gates:
  1. Reject non-article/non-proceedings reprint anthologies (allowing `book-chapter` only when matching `CONFERENCE_SERIES_RE` / `CONF_VENUE_RE`).
  2. Bound publication lag (`-1 <= cand_year - pre_year <= 3`).
  3. Require non-empty candidate authors, non-institutional author names, and surname overlap when preprint has authors.
  4. Reject explicit `journal_ref` / accepted-comment venue conflicts (with canonical venue-family alias equivalence such as `NeurIPS` ↔ `Advances in Neural Information Processing Systems`).
  5. Rank matched editions by reference presence (`reference_count` / `references`), clean authors, and `citations` so sparse zero-reference clones cannot outrank genuine publications.
- **`corroborate.py`**: Single unified secondary cross-check & enrichment pipeline producing structured `cross_check_status` (`verified` | `unavailable` | `not_found` | `not_applicable`) and secondary reference counts without swallowing upstream failures.
- **`upgrade.py`**: Tier 1 explicit provenance upgrades (`declared_doi`, OpenAlex `10.48550/arXiv.*`) and Tier 2 gated title fallback (`upgrade_preprint`, `promote_openalex_work`), tracking whether candidates carried independent preprint provenance prior to trace attachment.
- **`zotero.py`**: Zotero `itemTypeFields`-validated payload builder, `magic_wand_id` separation (`accepted_no_doi` and `apply_magic_wand_guard` on high-risk identity/authenticity conflicts suppress `magic_wand_id` while keeping `published_doi` and `verification_urls`), `normalize_pages`, and script-aware `split_flat_author` (treating Latin diacritics and middle initials cleanly while flagging non-Latin scripts, particles, and 4+ multi-word flat names).
- **`audit.py`**: Structured provenance audit warnings (`UNCORROBORATED_TITLE_UPGRADE`, `CROSS_CHECK_UNAVAILABLE`, `SINGLE_SOURCE_UNVERIFIED`, `MULTIPLE_PUBLISHED_CANDIDATES`, `INSTITUTIONAL_AUTHOR_ANOMALY`, `SUSPICIOUS_DOI_PROVENANCE`, `SPARSE_DOI_PROVENANCE`, etc.), categorizing `upstream` vs `data` issues (`verification_reason`) and enforcing `needs_verification=True` with Chrome DevTools MCP (CDP) hints whenever corroboration is missing or DOI provenance is suspicious.
- **`cache.py`**: Content-addressed `META` cache (`META_SCHEMA_VERSION = 6`), refusing to poison `checked_published` cache on transient upgrade errors.
- **`engine.py`**: Dispatch table across `ARXIV`, `DOI` (delegating `10.5281/zenodo.<id>` to Zenodo), `OPENALEX`, `OPENREVIEW` (with OpenAlex landing-URL fallback), `PMID`/`PMCID`, `ZENODO`, and `CORE`.

## 3. Why Dual `tex` + `html` Reading Backends

Flattening papers into plain-text section trees strips tables, equations, figures, and `\cite` keys—exactly what researchers and agents need to verify. `paperx` keeps reading lossless via two complementary backends:

- **Primary backend: `tex` (`paperx/texsource.py`)**
  1. Recursively splices `\input` / `\include` / `\subfile` / `\InputIfFileExists` (literal path before `.tex` suffix so `.bbl` and dotted filenames stay intact, path-confined inside the unpacked archive, depth- and size-bounded). In empirical checks of real arXiv source tarballs, `main.tex` alone can hold as little as **3%** of the body text (`1,719` chars vs `65,189` chars spliced) with core tables living in included subfiles.
  2. Strips comments without losing verbatim environments (`verbatim`, `verbatim*`, `lstlisting`, `minted`), ignoring commented pseudo-openings (`% \begin{verbatim}`), handling `\begin{comment}...\end{comment}`, and resolving nested `\if...\fi` / `\iffalse...\else...\fi` blocks safely (excluding math `\iff`, `\newif`/`\def`/`\newcommand`, and `\\if` linebreaks).
  3. Selects the main `.tex` entry by content heuristics when multiple `\documentclass` files exist (reporting ignored candidates in `warnings`), tracks `\includegraphics` ranges inside float environments (`figure`, `table`, `subfigure`, etc.), and renders vector figures (`PDF`/`SVG`/`EPS`) via PyMuPDF while preserving raster images natively unless transcoded via `--output`.
- **Secondary backend: `html` (`paperx/htmlsource.py`)**
  1. Extracts structured rectangular grids from both `<table>` and CSS `.ltx_tabular` (`\resizebox` / `\adjustbox`), expanding `rowspan`/`colspan`, folding multi-row headers, preserving bold best / underlined runner-up cell formatting, table notes, and pseudo-code algorithms, and capping oversized tables at 400 rows with explicit truncation warnings.
  2. Recovers tables missing from source packages (some arXiv tarballs ship only 1 `tabular` while LaTeXML HTML contains 6 full tables) and exposes full un-truncated subfigure URLs.
  3. Surfaces limitations explicitly rather than silently dropping data: image-only tables (`extractable: false`), inline `<svg>` (`kind="inline-svg"`), missing figures (`kind="missing"`), deduplicated MathML `<annotation encoding="application/x-tex">`, and `ltx_ERROR` markers (`latex_errors`).

## 4. Concurrency, Rate Limiting & 429 Separation

- **Shared per-host rate limiting (`paperx/core/ratelimit.py`)**: All `sources/` and `fetch/` calls share one `RateLimiterRegistry` keyed by host. Both `arxiv.org` and `export.arxiv.org` share a 3s gate because arXiv enforces its floor per IP, and `acquire(timeout)` counts wait time against the request deadline (`GateTimeout`).
- **Why `search-batch` instead of cross-process file locks**: In-process `threading.Lock` limiting avoids cross-platform lock races and stale lock corruption on Windows/sandboxes. For large query sets, `paperx search-batch` provides serial, per-item atomic checkpointing with option fingerprinting and resume support.
- **Transient throttling vs quota exhaustion (`paperx/core/http.py`)**: HTTP 429 checks `X-RateLimit-Reset` and long `Retry-After` headers; confirmed quota exhaustion raises `QuotaExhausted` immediately and persists credential-scoped cooldowns to `~/.paperx/quota.json`, while transient 429/5xx triggers bounded exponential backoff with 20% downward jitter (`RetryPolicy` + `run_retrying_request`). CORE transparently strips invalid/stale keys on 401/403 and retries anonymously once.
- **Daemon worker pool & typed health (`paperx/sources/__init__.py`, `core/health.py`)**: `search_all` runs connectors in daemon threads so a timed-out connector cannot block process exit; source outcomes collapse into `SourceHealth` (`quota`, `timeout`, `network`, `http_4xx`, `http_5xx`, `unknown`), and `search_all` computes `deduped_count`, `filtered_out`, and deterministic query-relevance warnings without altering ranking or dropping items.

## 5. Fetch Fallback Chain & Content-Addressed Storage

- **Content-addressed store (`paperx/core/store.py`)**: Artifacts store by `sha256` digest with atomic `os.replace` writes and dual path-traversal validation (`resolve().is_relative_to(...)`).
- **PDF candidate chain (`paperx/fetch/fallback.py`, `fetch/verify.py`)**: Direct ID links (`arXiv` / `PMCID`) → metadata `pdf_url` → Unpaywall (requires configured `email`), plus `--deep` lazy resolvers (`CORE → Europe PMC → OpenAIRE`, 8s per-stage budget) that report actual resolver failures instead of claiming no OA copy exists.
- **Magic-byte & asymmetric title verification**: Rejects HTML paywall/login pages served with HTTP 200; determines `format` in `fetch --json` from byte magic (correcting early arXiv `/e-print/` records that serve raw PDFs); checks title overlap asymmetrically against the reference title so repository subtitles don't cause false rejections.

## 6. Configuration Precedence & CLI Contract

- **Config precedence**: `PAPERX_<VAR>` > `<VAR>` > `~/.paperx/config.json`, ensuring `paperx config set email ...` works immediately across terminals and scheduled tasks without Windows `setx` pitfalls.
- **Exit codes (`paperx/cli/policy.py`)**:
  - `0`: Success (including empty search results, and `search` with partial source failures when `count > 0` unless `--fail-on-source-error` is passed).
  - `1`: Usage/input error (`argparse` default `2` is remapped to `1`).
  - `2`: Not found / unrecognised identifier / unsupported format.
  - `3`: Partial failure or incomplete execution (`search` zero results with source errors or `--fail-on-source-error`; `search-batch` failed items; `resolve` mixed batches with any failed entry or all-failed with upstream error; `graph` quota/timeout/upstream error).
  - `130`: Interrupted (`Ctrl+C`).

## Verification

Offline verification runs with zero network access:

```powershell
.venv\Scripts\python.exe -m pytest tests -m "not live" -q
.venv\Scripts\python.exe scripts\verify_core.py
.venv\Scripts\python.exe scripts\verify_sources.py
.venv\Scripts\python.exe scripts\verify_fetch.py
.venv\Scripts\python.exe scripts\verify_cli.py
```

`tests/test_skill_docs.py` additionally keeps the shipped Agent skill honest: every
fenced `--help` block in `skills/paperx/reference.md` must equal the parser's own
`format_help()` output, and the documented flag set must match `build_parser()`
exactly in both directions. Because the release workflow packages `skills/paperx/`
as a standalone zip, drift there reaches agents without the README as a fallback.

The help-block comparison normalizes one purely cosmetic difference first: Python
3.13 stopped repeating a metavar after every option name
(`-s SOURCES, --sources SOURCES` became `-s, --sources SOURCES`, gh-101599 /
gh-103372). CI runs the same guard on 3.11, 3.12 and 3.13, so the short option's
metavar is collapsed before diffing — renamed metavars, dropped options and edited
help strings still fail on every version.
