"""paperx -- unified academic literature CLI.

Layering (one implementation per concern):

    core/         shared models, identifiers, rate limiting, storage, config
    sources/      multi-source discovery & citation graph -> list[Paper]
    fetch/        retrieve bytes into the store           -> Artifact
    texsource.py  lossless arXiv LaTeX splicing & figure rendering
    htmlsource.py arXiv HTML (LaTeXML) projection to Markdown & tables
    resolve/      publication matching, cross-checks and Zotero metadata
    cli/          command-line interface & rendering

The core provides shared storage and request policy. Sources record cooldowns
through core. The TeX and HTML readers operate on local artifacts only.
"""

try:
    from ._version import __version__
except ImportError:
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as _pkg_version

    try:
        __version__ = _pkg_version("paperx")
    except PackageNotFoundError:
        __version__ = "0.0.0+unknown"

__all__ = ["__version__"]
