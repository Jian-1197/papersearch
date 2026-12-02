"""Filesystem locations and static policy for paperx.

Everything path-shaped is resolved once here so no layer invents its own
directory convention -- unifying path resolution here keeps all layers aligned.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ENV_HOME = "PAPERX_HOME"


@dataclass(slots=True)
class Settings:
    """Resolved runtime paths.

    'home' holds machine-managed state (store, cache). Human-facing
    downloads are written wherever the caller asks, never implicitly.
    """

    home: Path
    store: Path
    cache: Path
    #: Rate limits in seconds per host, mirroring each provider's policy.
    #: The arXiv entry is the strictest and is why a shared limiter exists.
    host_intervals: dict[str, float] = field(default_factory=dict)

    @classmethod
    def resolve(cls, home: str | os.PathLike[str] | None = None) -> "Settings":
        raw = home or os.environ.get(ENV_HOME) or (Path.home() / ".paperx")
        resolved = Path(raw).expanduser().resolve()
        return cls(
            home=resolved,
            store=resolved / "store",
            cache=resolved / "cache",
            host_intervals=dict(DEFAULT_HOST_INTERVALS),
        )

    def ensure(self) -> "Settings":
        for path in (self.home, self.store, self.cache):
            path.mkdir(parents=True, exist_ok=True)
        return self

    def interval_for(self, url_or_host: str) -> float:
        host = url_or_host
        for scheme in ("https://", "http://"):
            if host.startswith(scheme):
                host = host[len(scheme):]
                break
        host = host.split("/", 1)[0]
        return self.host_intervals.get(host, DEFAULT_INTERVAL)


#: Seconds to wait between requests per host.
#:
#: arXiv publishes a 3s floor in its API terms; the rest are conservative
#: values that keep us inside each provider's polite-usage band.
DEFAULT_HOST_INTERVALS: dict[str, float] = {
    "export.arxiv.org": 3.0,
    "arxiv.org": 3.0,
    "api.crossref.org": 1.0,
    "api.openalex.org": 0.2,
    "api.semanticscholar.org": 1.0,
    "www.ebi.ac.uk": 0.25,
    "api.core.ac.uk": 1.0,
    "api2.openreview.net": 1.0,
    "zenodo.org": 1.0,
    "scholar.google.com": 5.0,
    # fetch-layer resolvers (search layer never talks to these):
    "api.openaire.eu": 1.0,
    "api.unpaywall.org": 1.0,
}

DEFAULT_INTERVAL = 1.0

#: Default concurrent search sources (fast, high-signal discovery engines).
#: 'core' (repository aggregator with tight rate limits) and 'zenodo'
#: (datasets/software/reports) remain registered as opt-in sources via '-s',
#: and 'core' continues serving the fetch fallback chain.
DEFAULT_SOURCES: tuple[str, ...] = (
    "arxiv",
    "openreview",
    "europepmc",
    "openalex",
    "crossref",
)

#: Registered sources excluded from default multi-source search unless named
#: explicitly with '-s core' / '-s zenodo'.
OPT_IN_SOURCES: tuple[str, ...] = (
    "core",
    "zenodo",
)

#: Every registered source in priority order (default search + opt-in).
REGISTERED_SOURCES: tuple[str, ...] = DEFAULT_SOURCES + OPT_IN_SOURCES
