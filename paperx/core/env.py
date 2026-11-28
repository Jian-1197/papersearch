"""Environment lookup.

Lives in core because two layers need it and neither may import the other:
'sources/' reads API keys, 'fetch/' reads the Unpaywall contact address. A copy
in each layer is how the two upstream projects ended up with subtly different
precedence rules for the same variable.
"""

from __future__ import annotations

import os

#: Namespaced prefix, checked before the bare name so an existing shell
#: configuration written for the upstream tool keeps working.
ENV_PREFIX = "PAPERX_"
EMAIL_ENV = "EMAIL"
EMAIL_FALLBACK_ENVS: frozenset[str] = frozenset({
    "UNPAYWALL_EMAIL",
    "CROSSREF_EMAIL",
    "OPENALEX_EMAIL",
})


def get_env(name: str, default: str = "") -> str:
    """Resolve a setting, most specific source first.

    Order:

    1. 'PAPERX_<NAME>'   -- a one-off override scoped to this tool
    2. '<NAME>'          -- what the upstream tool used, so an existing shell
                            configuration keeps working
    3. 'PAPERX_EMAIL' / 'EMAIL' (only when '<NAME>' is a provider email such
       as 'UNPAYWALL_EMAIL' or 'OPENALEX_EMAIL')
    4. the user config file ('~/.paperx/config.json'), checking the specific
       key first and falling back to 'email' for provider email variables

    The file is last so a real environment variable always wins; that makes
    'PAPERX_EMAIL=a@b.c paperx ...' or 'UNPAYWALL_EMAIL=a@b.c paperx fetch ...'
    behave the way anyone would expect, while the file supplies the durable
    default.
    """
    for key in (f"{ENV_PREFIX}{name}", name):
        value = os.environ.get(key)
        if value and value.strip():
            return value.strip()

    if name in EMAIL_FALLBACK_ENVS:
        for key in (f"{ENV_PREFIX}{EMAIL_ENV}", EMAIL_ENV):
            value = os.environ.get(key)
            if value and value.strip():
                return value.strip()

    # Imported lazily: 'userconfig' imports 'config', and 'config' must not
    # depend on the config file at import time.
    try:
        from .userconfig import lookup

        stored = lookup(name)
    except Exception:  # pragma: no cover - a broken config must not crash a run
        stored = ""
    return stored or default
