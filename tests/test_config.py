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


class TestEmailFallback:
    def _clear_email_envs(self, monkeypatch):
        for var in (
            "PAPERX_EMAIL",
            "EMAIL",
            "PAPERX_UNPAYWALL_EMAIL",
            "UNPAYWALL_EMAIL",
            "PAPERX_CROSSREF_EMAIL",
            "CROSSREF_EMAIL",
            "PAPERX_OPENALEX_EMAIL",
            "OPENALEX_EMAIL",
        ):
            monkeypatch.delenv(var, raising=False)

    def test_standalone_email_env_reused_by_providers(self, tmp_path: Path, monkeypatch):
        from paperx.core.env import get_env

        self._clear_email_envs(monkeypatch)
        monkeypatch.setenv(ENV_HOME, str(tmp_path))

        monkeypatch.setenv("EMAIL", "bare@example.org")
        assert get_env("EMAIL") == "bare@example.org"
        assert get_env("UNPAYWALL_EMAIL") == "bare@example.org"
        assert get_env("CROSSREF_EMAIL") == "bare@example.org"
        assert get_env("OPENALEX_EMAIL") == "bare@example.org"

        monkeypatch.setenv("PAPERX_EMAIL", "scoped@example.org")
        assert get_env("EMAIL") == "scoped@example.org"
        assert get_env("UNPAYWALL_EMAIL") == "scoped@example.org"
        assert get_env("CROSSREF_EMAIL") == "scoped@example.org"
        assert get_env("OPENALEX_EMAIL") == "scoped@example.org"

        # Provider-specific env overrides shared EMAIL without affecting others.
        monkeypatch.setenv("OPENALEX_EMAIL", "oa@example.org")
        monkeypatch.setenv("CROSSREF_EMAIL", "cr@example.org")
        assert get_env("OPENALEX_EMAIL") == "oa@example.org"
        assert get_env("CROSSREF_EMAIL") == "cr@example.org"
        assert get_env("UNPAYWALL_EMAIL") == "scoped@example.org"

    def test_providers_do_not_cross_fallback_to_other_specific_emails(self, tmp_path: Path, monkeypatch):
        from paperx.core.env import get_env
        from paperx.sources.crossref import CrossRefSearcher

        self._clear_email_envs(monkeypatch)
        monkeypatch.setenv(ENV_HOME, str(tmp_path))
        monkeypatch.setenv("UNPAYWALL_EMAIL", "only-unpaywall@example.org")

        assert get_env("UNPAYWALL_EMAIL") == "only-unpaywall@example.org"
        assert get_env("CROSSREF_EMAIL") == ""
        assert get_env("OPENALEX_EMAIL") == ""
        assert CrossRefSearcher().email == CrossRefSearcher.DEFAULT_MAILTO

    def test_config_email_shared_and_overridable_per_provider(self, tmp_path: Path, monkeypatch):
        from paperx.core.env import get_env
        from paperx.core.userconfig import set_value

        self._clear_email_envs(monkeypatch)
        monkeypatch.setenv(ENV_HOME, str(tmp_path))

        set_value("email", "default@example.org")
        assert get_env("EMAIL") == "default@example.org"
        assert get_env("UNPAYWALL_EMAIL") == "default@example.org"
        assert get_env("CROSSREF_EMAIL") == "default@example.org"
        assert get_env("OPENALEX_EMAIL") == "default@example.org"

        set_value("unpaywall_email", "unpaywall@example.org")
        assert get_env("UNPAYWALL_EMAIL") == "unpaywall@example.org"
        assert get_env("CROSSREF_EMAIL") == "default@example.org"
        assert get_env("OPENALEX_EMAIL") == "default@example.org"

        set_value("crossref_email", "crossref@example.org")
        set_value("openalex_email", "openalex@example.org")
        assert get_env("CROSSREF_EMAIL") == "crossref@example.org"
        assert get_env("OPENALEX_EMAIL") == "openalex@example.org"
        assert get_env("UNPAYWALL_EMAIL") == "unpaywall@example.org"

        # PAPERX_EMAIL env overrides config file.
        monkeypatch.setenv("PAPERX_EMAIL", "env@example.org")
        assert get_env("EMAIL") == "env@example.org"
        assert get_env("UNPAYWALL_EMAIL") == "env@example.org"
        assert get_env("CROSSREF_EMAIL") == "env@example.org"
        assert get_env("OPENALEX_EMAIL") == "env@example.org"
