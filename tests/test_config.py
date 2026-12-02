"""Settings resolution and source policy."""

from __future__ import annotations

import os
from pathlib import Path

from paperx.core.config import (
    DEFAULT_SOURCES,
    ENV_HOME,
    OPT_IN_SOURCES,
    REGISTERED_SOURCES,
    Settings,
)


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
    def test_source_role_split(self):
        assert len(DEFAULT_SOURCES) == 5
        assert len(OPT_IN_SOURCES) == 2
        assert len(REGISTERED_SOURCES) == 7
        assert REGISTERED_SOURCES == DEFAULT_SOURCES + OPT_IN_SOURCES

    def test_expected_members(self):
        assert set(DEFAULT_SOURCES) == {
            "arxiv", "openreview", "europepmc", "openalex", "crossref",
        }
        assert set(OPT_IN_SOURCES) == {"core", "zenodo"}
        assert set(REGISTERED_SOURCES) == {
            "arxiv", "openreview", "europepmc",
            "openalex", "crossref", "core", "zenodo",
        }

    def test_dropped_sources_absent(self):
        """Humanities-first, redundant, and unstable sources were cut deliberately.

        'dblp' joined this list due to Anubis PoW; 'acm' was dropped because it
        duplicated 'crossref' with prefix:10.1145 while injecting Cloudflare-blocked
        PDF URLs.
        """
        for dropped in ("acm", "dblp", "hal", "ssrn", "doaj", "base", "citeseerx", "openaire", "google_scholar"):
            assert dropped not in REGISTERED_SOURCES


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


class TestSecretMasking:
    def test_mask_secret_helpers(self):
        from paperx.core.userconfig import is_secret_key, mask_secret, redact_values

        assert is_secret_key("core_api_key")
        assert is_secret_key("zenodo_access_token")
        assert is_secret_key("custom-secret")
        assert not is_secret_key("email")
        assert not is_secret_key("unpaywall_email")

        assert mask_secret("short") == "****"
        assert mask_secret("12345678") == "****"
        assert mask_secret("abcdefghijklmnop") == "abcd\u2026mnop"
        assert mask_secret("") == ""

        redacted = redact_values(
            {
                "email": "user@example.org",
                "core_api_key": "secret-core-key-9876",
                "zenodo_access_token": "tok123",
            }
        )
        assert redacted == {
            "email": "user@example.org",
            "core_api_key": "secr\u20269876",
            "zenodo_access_token": "****",
        }

    def test_cli_config_masks_secrets_and_supports_reveal(self, tmp_path: Path, monkeypatch, capsys):
        import json
        from paperx.cli import app
        from paperx.cli.output import EXIT_OK
        from paperx.core.userconfig import load

        monkeypatch.setenv(ENV_HOME, str(tmp_path))

        assert app.main(["config", "set", "email", "user@example.org"]) == EXIT_OK
        capsys.readouterr()

        secret = "core_secret_token_xyz9"
        assert app.main(["--json", "config", "set", "core_api_key", secret]) == EXIT_OK
        set_json = json.loads(capsys.readouterr().out)
        assert set_json["value"] == "core\u2026xyz9"
        assert secret not in json.dumps(set_json)
        assert load()["core_api_key"] == secret

        assert app.main(["config", "list"]) == EXIT_OK
        list_txt = capsys.readouterr().out
        assert "user@example.org" in list_txt
        assert "core\u2026xyz9" in list_txt
        assert secret not in list_txt

        assert app.main(["--json", "config", "list"]) == EXIT_OK
        list_json = json.loads(capsys.readouterr().out)
        assert list_json["values"]["email"] == "user@example.org"
        assert list_json["values"]["core_api_key"] == "core\u2026xyz9"

        assert app.main(["config", "get", "core_api_key"]) == EXIT_OK
        get_txt = capsys.readouterr().out.strip()
        assert get_txt == "core\u2026xyz9"

        assert app.main(["--json", "config", "get", "core_api_key"]) == EXIT_OK
        assert json.loads(capsys.readouterr().out)["value"] == "core\u2026xyz9"

        # --reveal returns plaintext for both list and get
        assert app.main(["--json", "config", "list", "--reveal"]) == EXIT_OK
        assert json.loads(capsys.readouterr().out)["values"]["core_api_key"] == secret

        assert app.main(["config", "get", "core_api_key", "--reveal"]) == EXIT_OK
        assert capsys.readouterr().out.strip() == secret

        assert app.main(["config", "get", "email"]) == EXIT_OK
        assert capsys.readouterr().out.strip() == "user@example.org"

        # Non-string secret values must still be masked, and key names in set/unset output normalized.
        from paperx.core.userconfig import mask_secret, redact_values

        assert mask_secret(123456) == "****"
        assert mask_secret(["token"]) == "****"
        assert mask_secret(None) is None
        assert mask_secret("") == ""
        redacted = redact_values({"core_api_key": 987654321, "email": "user@example.org"})
        assert redacted["core_api_key"] == "****"

        assert app.main(["--json", "config", "set", "CORE-API-KEY", secret]) == EXIT_OK
        norm_set = json.loads(capsys.readouterr().out)
        assert norm_set["key"] == "core_api_key"
        assert norm_set["value"] == "core\u2026xyz9"
        assert secret not in json.dumps(norm_set)

        assert app.main(["--json", "config", "unset", "CORE-API-KEY"]) == EXIT_OK
        norm_unset = json.loads(capsys.readouterr().out)
        assert norm_unset == {"key": "core_api_key", "removed": True}
