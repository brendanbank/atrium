# Copyright (c) 2026 Brendan Bank
# SPDX-License-Identifier: BSD-2-Clause

"""The email-template sanitiser (nh3) keeps bleach's allow-list exactly.

The expected outputs below are what bleach produced before the switch,
except for ``<script>``: nh3 drops its text too, where bleach kept it.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from app.services.html_sanitise import sanitise_template_body

VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        # Event handlers and scripts go; the script's text goes with it.
        ('<p onclick="x()">hi</p><script>alert(1)</script>', "<p>hi</p>"),
        ("<style>p{color:red}</style><p>x</p>", "<p>x</p>"),
        ("<img src=x onerror=alert(1)>", ""),
        # Only http(s), mailto and relative URLs survive.
        ('<a href="javascript:alert(1)">x</a>', "<a>x</a>"),
        ('<a href="data:text/html,x">d</a>', "<a>d</a>"),
        ('<a href="mailto:a@b.c">m</a>', '<a href="mailto:a@b.c">m</a>'),
        ('<a href="/relative">r</a>', '<a href="/relative">r</a>'),
        # The author's rel is kept as written, none is added.
        ('<a href="https://x.test" rel="noopener">x</a>', '<a href="https://x.test" rel="noopener">x</a>'),
        ('<a href="https://x.test">x</a>', '<a href="https://x.test">x</a>'),
        # No generic attributes: title / lang / style / class are dropped.
        ('<p title="x" lang="nl" style="c" class="k">t</p>', "<p>t</p>"),
        ('<td align="right" title="x">1</td>', "1"),
        (
            '<table><tr><td align="right">1</td></tr></table>',
            '<table><tbody><tr><td align="right">1</td></tr></tbody></table>',
        ),
        # Disallowed tags are stripped, their text kept; comments go.
        ("<div><span>a</span></div>", "a"),
        ("<p>a<!-- c -->b</p>", "<p>ab</p>"),
        # Jinja survives, in text and in attributes.
        ('<a href="{{ link }}">go</a>', '<a href="{{ link }}">go</a>'),
        ("<p>{% if a %}x &amp; y{% endif %}</p>", "<p>{% if a %}x &amp; y{% endif %}</p>"),
        ('<p>{{ user["full_name"] }} & co</p>', '<p>{{ user["full_name"] }} &amp; co</p>'),
    ],
)
def test_sanitise(given: str, expected: str) -> None:
    assert sanitise_template_body(given) == expected


def _seeded_bodies() -> list[str]:
    bodies = []
    for path in sorted(VERSIONS.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and "<p" in node.value:
                bodies.append(node.value)
    return bodies


SEEDED = _seeded_bodies()
_JINJA = re.compile(r"\{\{.*?\}\}|\{%.*?%\}")


def test_seeded_templates_found() -> None:
    # Guards the glob: an empty list would make the next test vacuous.
    assert len(SEEDED) >= 30


@pytest.mark.parametrize("body", SEEDED)
def test_seeded_templates_round_trip(body: str) -> None:
    clean = sanitise_template_body(body)
    # Every placeholder survives, and a second pass changes nothing.
    assert _JINJA.findall(clean) == _JINJA.findall(body)
    assert sanitise_template_body(clean) == clean
    # Only the inline style the seeds carry (which bleach also dropped) may go.
    assert re.sub(r' style="[^"]*"', "", body) == clean
