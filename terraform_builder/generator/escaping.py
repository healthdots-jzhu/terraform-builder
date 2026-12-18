"""Post-render escaping so generated files can be used as Backstage skeleton files.

Backstage's ``fetch:template`` action renders *every* file in a skeleton with
Nunjucks, configured with ``${{`` / ``}}`` as the variable delimiters (block
tags ``{% %}`` and comments ``{# #}`` keep their Nunjucks defaults). GitHub
Actions expressions use that same ``${{ ... }}`` shape, so a generated
workflow dropped into a skeleton as-is has every expression evaluated by
Backstage: some fail the scaffold outright (``&&``, ``format(...)`` are not
valid Nunjucks), the rest silently render to an empty string.

With ``output_escaping: backstage`` set, each generated file is passed through
:func:`escape_for_backstage`, which wraps every non-Backstage ``${{ ... }}``
expression, and any stray ``{%`` / ``{#``, in ``{% raw %}...{% endraw %}`` so
Backstage copies it through literally. Backstage scaffolder tokens
(``${{ values.<name> }}``, as passed in through config fields such as
``project_name``) are left outside the raw spans so Backstage still
substitutes them — including when one sits *inside* a GitHub Actions
expression, where the raw span is closed around it and reopened after it.

Files with no Nunjucks syntax other than Backstage tokens are returned
unchanged, so Terraform/Dockerfile output stays as readable as before.
"""

from __future__ import annotations

import re

RAW_OPEN = "{% raw %}"
RAW_CLOSE = "{% endraw %}"

# A Backstage scaffolder token: ${{ values.name }}, optionally with filters
# (${{ values.name | lower }}). Only these are meant for Backstage.
BACKSTAGE_TOKEN = re.compile(r"\$\{\{\s*values\.[A-Za-z_][\w.]*(?:\s*\|[^{}]*?)?\s*\}\}")


class BackstageEscapingError(ValueError):
    """Raised when a generated file cannot be represented safely."""


def escape_for_backstage(text: str, source: str = "<generated>") -> str:
    """Return ``text`` with all non-Backstage Nunjucks syntax made literal."""
    if RAW_CLOSE in text:
        raise BackstageEscapingError(
            f"{source}: contains a literal '{RAW_CLOSE}', which cannot appear "
            "inside a raw span"
        )

    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        token = BACKSTAGE_TOKEN.match(text, i)
        if token:
            out.append(token.group(0))
            i = token.end()
            continue

        if text.startswith("${{", i):
            i = _copy_gha_expression(text, i, out, source)
            continue

        if text.startswith("{%", i) or text.startswith("{#", i):
            out.append(RAW_OPEN + text[i : i + 2] + RAW_CLOSE)
            i += 2
            continue

        out.append(text[i])
        i += 1
    return "".join(out)


def _copy_gha_expression(text: str, start: int, out: list[str], source: str) -> int:
    """Copy one GitHub Actions ``${{ ... }}`` expression wrapped in raw spans.

    Backstage tokens inside it are spliced out of the raw span. Returns the
    index just past the expression's closing ``}}``.
    """
    out.append(RAW_OPEN + "${{")
    i = start + 3
    in_string = False
    while i < len(text):
        # A Backstage token is spliced out of the raw span wherever it sits,
        # quoted or not (the common case is a quoted one:
        # format('{0}-x', '${{ values.name }}')).
        token = BACKSTAGE_TOKEN.match(text, i)
        if token:
            out.append(RAW_CLOSE + token.group(0) + RAW_OPEN)
            i = token.end()
            continue
        ch = text[i]
        # Quoted strings are tracked so a "}}" inside one isn't taken as the end.
        if ch == "'":
            in_string = not in_string
        elif not in_string and text.startswith("}}", i):
            out.append("}}" + RAW_CLOSE)
            return i + 2
        out.append(ch)
        i += 1
    raise BackstageEscapingError(
        f"{source}: unterminated GitHub Actions expression starting at offset {start}"
    )
