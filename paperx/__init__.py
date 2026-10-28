"""paperx -- unified academic literature CLI.

Layering (one implementation per concern):

    core/         shared models, identifiers, rate limiting, storage, config
    sources/      multi-source discovery & citation graph -> list[Paper]
    fetch/        retrieve bytes into the store           -> Artifact
    texsource.py  lossless arXiv LaTeX splicing & figure rendering
    htmlsource.py arXiv HTML (LaTeXML) projection to Markdown & tables
    cli/          command-line interface & rendering

Design rule: a layer may call the layer below it and nothing else.
'sources' never writes to disk; 'fetch' never interprets document content;
'texsource' and 'htmlsource' never touch the network.
"""

__version__ = "0.1.0"
__all__ = ["__version__"]
