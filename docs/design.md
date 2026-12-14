# papersearch (`paperx`) Architecture & Design

The CLI coordinates search, downloads, reading and publication checks. A companion skill helps agents select commands and interpret results.

## 1. Layer Architecture & Dependency Rules

The [import checks](../tests/test_layering_ast.py) enforce the dependencies below. Each row lists the other application layers a module may import.

| Layer | May import | Responsibilities |
|---|---|---|
| `core/` | Python standard library only | Identifiers, models, HTTP policy, rate limits, configuration, quotas and storage |
| `sources/` | `core` | Search, deduplication, metadata and the OpenAlex citation graph. Connectors use `core.quota` to persist cooldowns. |
| `fetch/` | `core` | Download, validate and store artifacts. PDF title checks can read the file when `pypdf` is installed. |
| `texsource.py` and `htmlsource.py` | `core` | Parse local artifacts independently, without network access or imports between readers. |
| `resolve/` | `core`, `sources` | Resolve identifiers, compare editions, cache metadata and prepare Zotero fields. Only `engine.py` imports `sources` directly. |
| `cli/` | All of the above | Parse commands, coordinate operations and render results. |

`cli/output.py` uses only the standard library. `cli/policy.py` and `cli/renderers.py` may import `core` and `cli/output.py`, keeping presentation and exit-code decisions independent of the network and document readers.

### Dependency Packaging Decisions

- **Runtime dependencies.** The base install includes `requests`, `feedparser`, `beautifulsoup4` and `pymupdf` so every command works after `uv tool install .` or `pip install .`. The `tex --render` command uses PyMuPDF to rasterize vector figures in arXiv source packages. The empty `[search]` extra preserves older install commands.
- **Deliberately no `lxml`**: BeautifulSoup uses stdlib `html.parser` to avoid heavy C-extension build/packaging dependencies.
- **`pypdf` as optional `[pdf]` extra**: Used solely for PDF title similarity verification in `fetch`; when absent, verification degrades gracefully without blocking downloads.
- **Stdlib `argparse` CLI**: Zero third-party CLI framework dependencies (`click`/`typer`), keeping startup fast and subcommands self-contained.

## 2. Identifiers, Deduplication & Authoritative Resolution

### Unified Identifiers (`paperx/core/ids.py`)

arXiv, DOI, OpenReview, PMID, PMCID, OpenAlex, Zenodo, and CORE identifiers parse into a single immutable `PaperId`:

- arXiv version suffixes (`v3`) are split out into `PaperId.version`, ensuring `2406.13155` and `2406.13155v3` refer to the same work during search. File and metadata indexes retain the requested revision.
- arXiv DataCite DOIs (`10.48550/arXiv.*`) and Zenodo repository DOIs (`10.5281/zenodo.<id>`) are distinguished from publisher DOIs.
- Legacy slashed arXiv IDs (`hep-th/9901001`) flatten safely to `hep-th__9901001` on disk.
- Bare numeric strings map strictly to `PMID`; CORE and Zenodo IDs require explicit `core:<id>` / `zenodo:<id>` prefixes or canonical URLs so numeric CORE IDs never collide with PubMed IDs.

### Cross-source identity, merging and ranking

- Default cross-source deduplication uses **hard identifiers only** (`identity_keys(include_title=False)`): publisher/preprint DOI, arXiv stem, explicit `PMID:`, `PMCID`, OpenAlex `W...`, `zenodo:<id>`, and `core:<id>`. Passing `--merge-fuzzy` adds normalized full title + non-empty first-author surname matching while rejecting conflicting publisher DOIs.
- Registered sources follow priority order (`arxiv, openreview, europepmc, openalex, crossref` by default; `core, zenodo` opt-in via `-s`). Merging follows **first-wins** for primary identity and `pdf_url` while absorbing formal DOIs, venues, biblio fields, citations, and references from lower-priority connectors.
- `is_published_record()` in `core/publication.py` is the single source of truth for formal publication state (reused by `resolve/rules.py:is_published_candidate()`).

The public imports in `core.model` remain available. `core.identity` builds matching keys and checks conflicting publication identifiers. `core.merge` combines records, `core.text` normalizes names and titles, and `core.ranking` filters and sorts the merged results. Single and batch searches use `SearchOptions.execute` to apply the same ranking rules once.

Only structured provider fields and explicit publication links supply a work DOI. DOIs mentioned in the abstract are exposed separately in `extra.abstract_dois` and cannot establish an identity. Watches store the IDs behind each alias. Both search and watches reject merges through conflicting aliases. A conflicting DOI, arXiv stem, PMID or PMCID makes that title ambiguous for future checks. Legacy title-only history remains usable. When a legacy watch contains DOIs without title associations, exact keys take precedence to avoid hiding a new work.

### Authoritative Resolution & Zotero Mapping (`paperx/resolve/`)

The resolver produces identifiers, structured Zotero metadata and a verification report. It leaves library writes to the caller.

- **`models.py`**: `ResolveResult`, `ResolutionRecord`, `UpgradeOutcome`.
- **`rules.py`**: Publication status classification, `CONFERENCE_SERIES_RE`, `infer_entry_type` (distinguishing formal Zenodo publications such as `publication/book` from `dataset`/`software` repository items), venue normalization, and internal OpenReview `_bibtex` field hydration (`parse_bibtex_fields`, `hydrate_from_embedded_bibtex`).
- **`matching.py`** checks whether a published candidate belongs to the preprint. Explicit links and shared arXiv IDs are checked for incompatible titles, authors, dates and arXiv identifiers before promotion. Otherwise, title-based matching checks title similarity, publication type, available publication years, author overlap and explicit venue hints. For title-based matches with both years known, the candidate must fall between one year before and three years after the preprint. `score_and_pick_match` ranks candidates by exact title match, published DOI, author quality, references, venue, pages, citation count and Crossref provenance, in that order.
- **`corroborate.py`**: Single unified secondary cross-check & enrichment pipeline producing structured `cross_check_status` (`verified` | `conflict` | `unavailable` | `not_found` | `not_applicable`) and secondary reference counts. Records are checked before enrichment. Conflicting records contribute no metadata, and transient failures are retried on a subsequent lookup.
- **`upgrade.py`**: Tier 1 explicit provenance upgrades (`declared_doi`, OpenAlex `10.48550/arXiv.*`) and Tier 2 gated title fallback (`upgrade_preprint`, `promote_openalex_work`), tracking whether candidates carried independent preprint provenance prior to trace attachment.
- **`zotero.py`**: Zotero `itemTypeFields`-validated payload builder, `magic_wand_id` separation (`accepted_no_doi` and `apply_magic_wand_guard` on high-risk identity/authenticity conflicts suppress `magic_wand_id` while keeping `published_doi` and `verification_urls`), `normalize_pages`, and script-aware `split_flat_author` (treating Latin diacritics and middle initials cleanly while flagging non-Latin scripts, particles, and 4+ multi-word flat names).
- **`audit.py`** separates upstream failures from data-quality issues. A high- or medium-severity warning sets `verification.needs_verification`. The report provides hints and URLs for checking official pages in the agent's built-in browser or an external browser connected via CDP. The CLI itself requires no browser integration.
- **`cache.py`**: Content-addressed `META` cache (`META_SCHEMA_VERSION = 8`), refusing to poison `checked_published` cache on transient upgrade errors.
- **`engine.py`**: Dispatch table across `ARXIV`, `DOI` (delegating `10.5281/zenodo.<id>` to Zenodo), `OPENALEX`, `OPENREVIEW` (with OpenAlex landing-URL fallback), `PMID`/`PMCID`, `ZENODO`, and `CORE`.

## 3. Why Dual `tex` + `html` Reading Backends

Flattening papers into plain-text section trees strips tables, equations, figures, and `\cite` keys—exactly what researchers and agents need to verify. `paperx` keeps reading lossless via two complementary backends:

- **Primary backend: `tex` (`paperx/texsource.py`)**
  1. Recursively splices `\input` / `\include` / `\subfile` / `\InputIfFileExists` (literal path before `.tex` suffix so `.bbl` and dotted filenames stay intact, path-confined inside the unpacked archive, depth- and size-bounded). In empirical checks of real arXiv source tarballs, `main.tex` alone can hold as little as **3%** of the body text (`1,719` chars vs `65,189` chars spliced) with core tables living in included subfiles.
  2. Strips comments without losing verbatim environments (`verbatim`, `verbatim*`, `lstlisting`, `minted`), ignoring commented pseudo-openings (`% \begin{verbatim}`), handling `\begin{comment}...\end{comment}`, and resolving nested `\if...\fi` / `\iffalse...\else...\fi` blocks safely (excluding math `\iff`, `\newif`/`\def`/`\newcommand`, and `\\if` linebreaks).
  3. Selects the main `.tex` entry by content heuristics when multiple `\documentclass` files exist (reporting ignored candidates in `warnings`), tracks `\includegraphics` ranges inside float environments (`figure`, `table`, `subfigure`, etc.), and renders PDF and SVG figures via PyMuPDF. For EPS it prefers a companion `*-eps-converted-to.pdf` and recommends inspecting the compiled paper if rendering fails. Raster images retain their original format unless `--output` requests conversion.
- **Secondary backend: `html` (`paperx/htmlsource.py`)**
  1. Extracts structured rectangular grids from both `<table>` and CSS `.ltx_tabular` (`\resizebox` / `\adjustbox`), expanding `rowspan`/`colspan`, folding multi-row headers, preserving bold best / underlined runner-up cell formatting, table notes, and pseudo-code algorithms, and capping oversized tables at 400 rows with explicit truncation warnings.
  2. Recovers tables missing from source packages (some arXiv tarballs ship only 1 `tabular` while LaTeXML HTML contains 6 full tables) and exposes full un-truncated subfigure URLs.
  3. Surfaces limitations explicitly rather than silently dropping data: image-only tables (`extractable: false`), inline `<svg>` (`kind="inline-svg"`), missing figures (`kind="missing"`), deduplicated MathML `<annotation encoding="application/x-tex">`, and `ltx_ERROR` markers (`latex_errors`).

## 4. Concurrency, Rate Limiting & 429 Separation

- **Process-local rate limiting.** Search and fetch use the same `RateLimiterRegistry` within a process. `arxiv.org` and `export.arxiv.org` share a three-second interval. `acquire(timeout)` counts time spent waiting against the request deadline.
- **Batch queries.** Separate CLI processes do not share the registry. `search-batch` keeps queries in one process to avoid coordinating file locks across platforms. It restores all reusable rows before the first write, runs queries serially, checks partial-result expiry again at execution time and saves after each new result. See the [resume rules](../skills/paperx/reference.md#search-batch-条目与续跑) for how empty and partial results are reused.
- **Transient throttling vs quota exhaustion (`paperx/core/http.py`)**: HTTP 429 checks `X-RateLimit-Reset` and long `Retry-After` headers; confirmed quota exhaustion raises `QuotaExhausted` immediately and persists credential-scoped cooldowns to `~/.paperx/quota.json`, while transient 429/5xx triggers bounded exponential backoff with 20% downward jitter (`RetryPolicy` + `run_retrying_request`). CORE transparently strips invalid/stale keys on 401/403 and retries anonymously once.
- **Bounded search workers.** `sources/registry.py` constructs connectors. `sources/workers.py` runs at most two blocking calls per registered source, using public thread and future APIs. Queue waits count against the search budget. Each request applies the connector’s credentials only to its own origin. Requests that time out signal cancellation, and queued calls are removed. In-flight blocking I/O may finish later in a daemon thread. `sources/search.py` aggregates results and `SourceHealth` in source order. A malformed arXiv response surfaces as an error, while a valid empty Atom feed returns zero results.

## 5. Fetch Fallback Chain & Content-Addressed Storage

- **Content-addressed store (`paperx/core/store.py`)**: Artifacts store by `sha256` digest with atomic `os.replace` writes and dual path-traversal validation (`resolve().is_relative_to(...)`).
- **arXiv revisions.** Searches group revisions by stem. Artifact and metadata bindings distinguish the bare request from each explicit revision. Legacy bindings are reused only when the stored identifier, version and kind match. Other providers use a digest of the identifier namespace, value and revision to avoid numeric collisions and case folding on Windows. `--force` refreshes the selected binding. A pinned PDF cannot fall back to a different edition through a publisher URL. `resolve` preserves explicit revisions in `pdf_lookup_id`.
- **PDF lookup.** `fetch/pdf.py` tries direct arXiv or PMCID links and available metadata URLs first. If a DOI is available, it tries Unpaywall when a contact address is configured. With `--deep` it can continue to CORE, Europe PMC and OpenAIRE, stopping at the first valid PDF. Resolver failures appear in the download report.
- **File validation.** The downloader checks file signatures to reject HTML login pages served as successful PDF downloads. `fetch --json` reports the detected format, including PDF files returned by older arXiv source endpoints. When an expected title is available, the optional `[pdf]` extra enables a title comparison.

## 6. Configuration Precedence & CLI Contract

[`core/env.py`](../paperx/core/env.py) checks environment variables before the configuration file. For provider email addresses it tries the provider-specific variables, the shared email variables, the provider-specific file entry and finally the shared file entry. The `PAPERX_` prefix wins within each pair of variables. `config list` shows file settings only.

[`cli/policy.py`](../paperx/cli/policy.py) maps command outcomes to exit codes. Search results can be useful even when a source fails. Check `errors` and `source_status` for individual searches or `source_errors` for batches. The [exit-code matrix](../skills/paperx/reference.md#退出码) covers strict mode, partial results and upstream failures.

## 7. Agent Skill Distribution

The [release workflow](../.github/workflows/release.yml) packages [`skills/paperx/`](../skills/paperx/) separately from the Python CLI. The archive includes two files.

- [`SKILL.md`](../skills/paperx/SKILL.md) guides command selection, interpretation and recovery. It includes a minimal installation command so the skill remains usable without the repository README.
- [`reference.md`](../skills/paperx/reference.md) provides command help, examples, output fields, configuration, exit codes and troubleshooting on demand.

The [README](../README_en.md) covers setup and motivation. The [contribution guide](git-workflow.md) covers updating the skill with CLI changes.

## Verification

Offline verification runs with zero network access:

```powershell
.venv\Scripts\python.exe -m pytest tests -m "not live" -q
.venv\Scripts\python.exe scripts\verify_core.py
.venv\Scripts\python.exe scripts\verify_sources.py
.venv\Scripts\python.exe scripts\verify_fetch.py
.venv\Scripts\python.exe scripts\verify_cli.py
```

[`tests/test_skill_docs.py`](../tests/test_skill_docs.py) checks the skill package, frontmatter, standalone installation hint and batch resume guidance. It compares the reference's flag set, subcommand usage lines and help blocks with `build_parser()`. The comparison normalizes the formatting of short-option metavariables across Python versions. JSON examples and task instructions still need to be checked against command behavior.
