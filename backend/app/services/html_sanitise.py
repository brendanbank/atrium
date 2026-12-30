# Copyright (c) 2026 Brendan Bank
# SPDX-License-Identifier: BSD-2-Clause

"""Owner-authored HTML (email templates) → safe HTML.

The rich-text editor writes reasonably clean output, but we shouldn't
trust it — a compromised owner account could plant ``<script>``,
``onerror=…``, or ``javascript:`` URLs that execute for the next
admin to preview a template. nh3 (Python bindings for the Rust
``ammonia`` sanitiser) strips everything outside the allowed
tag/attribute set, drops any non-http(s)/mailto URL, and removes
``<script>`` / ``<style>`` together with their contents.

nh3 replaced ``bleach``, which is deprecated upstream and had an
unfixed advisory (GHSA-g75f-g53v-794x, in ``linkify``, which atrium
never called). The options below reproduce bleach's output exactly
for every seeded template; see ``tests/unit/test_html_sanitise.py``.

Jinja placeholders (``{{ ... }}`` / ``{% ... %}``) are preserved —
nh3 treats them as text, so template syntax survives the sanitise.
Variable *content* is separately escaped at render time by the Jinja
env (``autoescape=True``), so the defence is layered.
"""
from __future__ import annotations

import nh3

ALLOWED_TAGS = frozenset(
    [
        "a",
        "b",
        "blockquote",
        "br",
        "code",
        "em",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "hr",
        "i",
        "li",
        "ol",
        "p",
        "pre",
        "strong",
        "table",
        "tbody",
        "td",
        "th",
        "thead",
        "tr",
        "u",
        "ul",
    ]
)

ALLOWED_ATTRIBUTES = {
    # An empty "*" switches off nh3's default generic attributes
    # (``lang`` / ``title`` on every tag), keeping the list exact.
    "*": frozenset(),
    "a": frozenset(["href", "title", "rel"]),
    "th": frozenset(["align"]),
    "td": frozenset(["align"]),
}

ALLOWED_PROTOCOLS = frozenset(["http", "https", "mailto"])


def sanitise_template_body(html: str) -> str:
    """Strip dangerous tags / attributes / protocols from an owner-
    authored email template body. Safe input passes through unchanged
    (aside from HTML5 normalisation such as an implied ``<tbody>`` —
    typical rich-text editor output round-trips)."""
    return nh3.clean(
        html,
        tags=set(ALLOWED_TAGS),
        attributes={tag: set(attrs) for tag, attrs in ALLOWED_ATTRIBUTES.items()},
        url_schemes=set(ALLOWED_PROTOCOLS),
        strip_comments=True,
        # nh3 would add rel="noopener noreferrer" to every link and
        # refuse "rel" in ``attributes``; keep the author's rel as-is.
        link_rel=None,
    )
