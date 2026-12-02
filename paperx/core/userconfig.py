"""User configuration: a small JSON file under PAPERX_HOME.

Why a file at all, when everything already reads environment variables:

* The Unpaywall contact address is **required** for the DOI fallback to run at
  all. Making users discover that by reading source code, and then set a
  persistent shell variable for it, is a bad trade for one string.
* A config file survives across shells, IDE runtimes and scheduled tasks. An
  environment variable does not: 'setx' only affects *future* processes, which
  is exactly the kind of thing that silently fails once and then confuses
  everyone.

Precedence is deliberate and documented in 'get_env': a real environment
variable always wins, so 'UNPAYWALL_EMAIL=... paperx fetch ...' works for a
one-off override, and the file is the durable default.

JSON rather than TOML because Python 3.11 ships 'tomllib' for reading only;
writing TOML would mean another dependency for no benefit at this size.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Optional

from .config import Settings
from .io import atomic_write_json

CONFIG_FILENAME = "config.json"


@dataclass(frozen=True, slots=True)
class ConfigKeySpec:
    """Single source of truth for a user config key, its env var, and quota scope."""

    description: str
    env_var: str
    quota_sources: tuple[str, ...] = ()


CONFIG_KEYS: dict[str, ConfigKeySpec] = {
    "email": ConfigKeySpec(
        description="default contact email (reused by Unpaywall, Crossref and OpenAlex)",
        env_var="EMAIL",
        quota_sources=("openalex", "crossref", "unpaywall"),
    ),
    "unpaywall_email": ConfigKeySpec(
        description="Unpaywall contact email (overrides 'email')",
        env_var="UNPAYWALL_EMAIL",
        quota_sources=("unpaywall",),
    ),
    "crossref_email": ConfigKeySpec(
        description="Crossref contact email (overrides 'email')",
        env_var="CROSSREF_EMAIL",
        quota_sources=("crossref",),
    ),
    "openalex_email": ConfigKeySpec(
        description="OpenAlex contact email (overrides 'email')",
        env_var="OPENALEX_EMAIL",
        quota_sources=("openalex",),
    ),
    "core_api_key": ConfigKeySpec(
        description="CORE API key (raises the anonymous rate limit)",
        env_var="CORE_API_KEY",
        quota_sources=("core",),
    ),
    "openalex_api_key": ConfigKeySpec(
        description="OpenAlex key (raises the rate limit)",
        env_var="OPENALEX_API_KEY",
        quota_sources=("openalex",),
    ),
    "zenodo_access_token": ConfigKeySpec(
        description="Zenodo token for restricted records",
        env_var="ZENODO_ACCESS_TOKEN",
        quota_sources=("zenodo",),
    ),
}

#: Keys paperx understands, with a human description used by 'paperx config'.
KNOWN_KEYS: dict[str, str] = {
    key: spec.description for key, spec in CONFIG_KEYS.items()
}

#: Config keys map onto the environment variable names the layers read.
_KEY_TO_ENV: dict[str, str] = {
    key: spec.env_var for key, spec in CONFIG_KEYS.items()
}


def quota_sources_for_key(key: str) -> tuple[str, ...]:
    """Return source/resolver names whose cached quota scope depends on ``key``."""
    normalized = (key or "").strip().lower().replace("-", "_")
    spec = CONFIG_KEYS.get(normalized)
    return spec.quota_sources if spec is not None else ()

#: Provider-specific email variables that inherit the shared 'email' default
#: when they are not set explicitly.
EMAIL_FALLBACK_ENVS: frozenset[str] = frozenset({
    "UNPAYWALL_EMAIL",
    "CROSSREF_EMAIL",
    "OPENALEX_EMAIL",
})

_SECRET_KEY_SUFFIXES = ("_key", "_token", "_secret", "_password")


def is_secret_key(key: str) -> bool:
    """True when 'key' names a sensitive credential such as an API key or token."""
    normalized = (key or "").strip().lower().replace("-", "_")
    return any(normalized.endswith(suffix) for suffix in _SECRET_KEY_SUFFIXES)


def mask_secret(value: Any) -> Any:
    """Mask a secret string so logs and terminals do not leak credentials."""
    if value is None or value == "":
        return value
    if not isinstance(value, str) or len(value) <= 8:
        return "****"
    return f"{value[:4]}\u2026{value[-4:]}"


def redact_values(values: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of config values with secret keys masked."""
    return {
        k: (mask_secret(v) if is_secret_key(k) else v)
        for k, v in values.items()
    }


def config_path(settings: Optional[Settings] = None) -> Path:
    """Location of the user config file."""
    resolved = (settings or Settings.resolve())
    return resolved.home / CONFIG_FILENAME


def load(settings: Optional[Settings] = None) -> dict[str, Any]:
    """Read the config file, returning {} when it is absent or unreadable.

    A corrupt file is not fatal: it holds preferences, not data, and refusing
    to run because a JSON file got truncated would be worse than ignoring it.
    """
    path = config_path(settings)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def save(values: dict[str, Any], settings: Optional[Settings] = None) -> Path:
    """Write the config atomically. Returns the path written."""
    path = config_path(settings)
    return atomic_write_json(
        path,
        values,
        indent=2,
        prefix=".config.",
        suffix=".part",
    )


def set_value(key: str, value: str, settings: Optional[Settings] = None) -> Path:
    """Set one key. Unknown keys are rejected rather than silently stored."""
    normalized = key.strip().lower().replace("-", "_")
    if normalized not in KNOWN_KEYS:
        raise KeyError(
            f"unknown config key {key!r}; known keys: {', '.join(sorted(KNOWN_KEYS))}"
        )
    current = load(settings)
    current[normalized] = value
    return save(current, settings)


def unset_value(key: str, settings: Optional[Settings] = None) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    current = load(settings)
    if normalized not in current:
        return False
    del current[normalized]
    save(current, settings)
    return True


def lookup(name: str, settings: Optional[Settings] = None) -> str:
    """Return the configured value for an *environment variable* name.

    Checks the exact matching key first (e.g. 'unpaywall_email' for
    'UNPAYWALL_EMAIL'), then falls back to the shared 'email' key for
    provider-specific email variables when unset.
    """
    values = load(settings)
    env_upper = name.strip().upper()
    for key, env_name in _KEY_TO_ENV.items():
        if env_name == env_upper and values.get(key):
            return str(values[key]).strip()
    # Also accept a direct match on the lower-cased name.
    direct = values.get(name.strip().lower())
    if direct:
        return str(direct).strip()
    if env_upper in EMAIL_FALLBACK_ENVS and values.get("email"):
        return str(values["email"]).strip()
    return ""
