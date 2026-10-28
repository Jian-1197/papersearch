"""Settings resolution and source policy."""

from __future__ import annotations

import os
from pathlib import Path

from paperx.core.config import DEFAULT_SOURCES, ENV_HOME, Settings


class TestResolution:
    def test_explicit_home_wins(self, tmp_path: Path):
        settings = Settings.resolve(tmp_path / "px")
        assert settings.home == (tmp_path / "px").resolve()
        assert settings.store == settings.home / "store"

    def test_env_home(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv(ENV_HOME, str(tmp_path / "fromenv"))
        settings = Settings.resolve()
        assert settings.home == (tmp_path / "fromenv").resolve()

    def test_default_home(self, monkeypatch):
        monkeypatch.delenv(ENV_HOME, raising=False)
        settings = Settings.resolve()
        assert settings.home.name == ".paperx"

    def test_ensure_creates_dirs(self, tmp_path: Path):
        settings = Settings.resolve(tmp_path / "px").ensure()
        assert settings.store.is_dir()
        assert settings.cache.is_dir()


class TestIntervals:
    def test_known_host(self):
        settings = Settings.resolve(".")
        assert settings.interval_for("https://export.arxiv.org/api/query") == 3.0

    def test_unknown_host_default(self):
        settings = Settings.resolve(".")
        assert settings.interval_for("https://nope.invalid/x") == 1.0

    def test_bare_host(self):
        settings = Settings.resolve(".")
        assert settings.interval_for("export.arxiv.org") == 3.0


class TestSourcePolicy:
    def test_eight_sources(self):
        assert len(DEFAULT_SOURCES) == 8

    def test_expected_members(self):
        assert set(DEFAULT_SOURCES) == {
            "arxiv", "openreview", "acm", "europepmc",
            "openalex", "crossref", "core", "zenodo",
        }

    def test_dropped_sources_absent(self):
        """Humanities-first and unstable sources were cut deliberately.

        'dblp' joined this list last: its search endpoints now sit behind an
        Anubis proof-of-work challenge that rejects scripted clients outright,
        so keeping the connector meant shipping a source that always fails.
        """
        for dropped in ("dblp", "hal", "ssrn", "doaj", "base", "citeseerx", "openaire", "google_scholar"):
            assert dropped not in DEFAULT_SOURCES
