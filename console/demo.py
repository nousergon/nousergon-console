"""Demo mode — the same pages, shown to an audience, with what is private left out.

A guided demonstration (alpha-engine-config-I13023) reuses the console's own
declared pages and sources: it never computes a second number, it only decides
what is SHOWN. It is served under one URL prefix, ``/demo/...``, so the mode is
part of the URL (§3.2: a pasted link reproduces the view, there is no session
to lose) and every link a demo page renders stays inside the prefix — a
presenter clicking through cannot fall out of demo mode by accident.

**Off unless declared.** With no ``demo:`` block, or ``enabled: false``, every
``/demo`` URL is a 404 and nothing else about the console changes. Demo mode
changes nothing about authentication: it is served by the same process behind
the same edge identity as every other view.

**Default deny, at three layers.** Each layer holds on its own, so a mistake in
one is not a leak:

1. *Routes.* Only the declared page set (``pages:``, page-id patterns) and a
   generated tour index are served, each in both representations (the same
   URL serves HTML and JSON, as every console route does — contract § API).
   Every other view — home, lists, entity pages, search, reports, planner,
   registries, the doctor — answers "not part of the demo". A link on a demo
   page that points at a route outside the set is rendered as plain text, not
   as a link, and in JSON its `url` is null. With ``links.external`` declared,
   an external link matching none of its patterns is treated the same way, so
   an audience is never handed a link it cannot open.
2. *Rows and fields.* The pages are evaluated over a view of the index in which
   rows of a hidden kind or carrying a hidden facet value do not exist, and
   hidden field names are stripped from every remaining row. A selector cannot
   match what is not there, so neither can a variable picker, a tile or a
   count. Report sections (free text written by a source this module cannot
   read ahead of time) are not shown; a declared ``text`` section is, because
   it is config the demo's author wrote. The index's per-source read list is
   reduced to its build time.
3. *Text.* Every value a demo response shows passes a redaction filter for the
   classes that must never reach an audience whatever a source wrote: cloud
   account ids, ARNs, access-key and token shapes, private-key blocks, e-mail
   addresses, instance ids, storage URIs, cloud-console links (any partition,
   any spelling), IP addresses, and any declared prefix (parameter-store
   paths). These built-in classes cannot be disabled
   by config; config can only ADD patterns. Redaction happens once, where a
   value enters the demo (`DemoIndex`: every row and everything else read
   through the view; `parse`: the declaration's own title and intro), and
   never after a renderer, formatter or encoder has run.

**Threat model of the text layer.** Redaction protects against ACCIDENTAL
exposure of private text written by the console's own, trusted producers: a
registry row, a report, a source's free text. It holds for every spelling an
encoder produces without being asked to hide anything: raw text, JSON-escaped
(`\\/`, and `\\uXXXX`/`\\xXX` from any JSON or JavaScript encoder, such as Go's
default `&` -> `\\u0026`), percent-encoded (once or more), HTML-escaped,
markdown with CommonMark backslash escapes (`console\\.aws`), any letter
case, any cloud partition, and invisible Unicode (soft hyphen, zero-width
characters, variation selectors) inside a host: every decoding a consumer
downstream of redaction applies (`DOWNSTREAM_DECODINGS`). Deliberate
obfuscation by a producer is out of scope, a stated limit and not a gap:
producers are trusted, and a defanged `hxxp://` or `console[.]aws`, or a link
broken by markup (`<wbr>`), a line break, or a backslash before a letter or
digit (which no consumer decodes away), is no longer a working link.

The publication test that decides what a deployment hides (cost and spend,
personal portfolios, private strategy detail) is the deployment's: those are
facet values and field names in its own config. This module carries the
mechanism only, so nothing about any deployment lives in it.
"""
from __future__ import annotations

import dataclasses
import enum
import fnmatch
import functools
import html as _html
import re
import string
import unicodedata
import urllib.parse
from dataclasses import dataclass
from typing import Any, Callable, Container, Iterable, Iterator, Mapping, cast

from .config_dir import entries
from .model.fields import NUMERIC_RENDERS, Render
from .refusal import refused

PREFIX = "/demo"
_ATTR = "_console_demo"
_VIEW_ATTR = "_console_demo_view"

#: The closed key set of a `demo:` block. An unknown key fails the build: a
#: misspelt `hide` would otherwise hide nothing, silently.
_KEYS = {"enabled", "title", "intro", "pages", "hide", "redact", "links"}
_HIDE_KEYS = {"kinds", "facets", "fields"}
_REDACT_KEYS = {"prefixes", "patterns"}
_LINKS_KEYS = {"external"}

#: CommonMark's ASCII punctuation (spec § 2.1: U+0021-2F, 3A-40, 5B-60,
#: 7B-7E), which is exactly `string.punctuation`; a backslash before any of it
#: is a CommonMark escape.
_ASCII_PUNCTUATION = string.punctuation
#: The characters that end a redactable token: those RFC 3986 (§ 2, App. C)
#: excludes from a URI and that delimit one in text and markup: `"`, `<`,
#: `>`, whitespace and controls. `'` is a URI sub-delimiter (an AWS console
#: fragment carries `query=~'...`), so it stays inside a token; a quote that
#: closes prose after a link is redacted with it, which over-redacts one
#: character and never under-redacts. Redaction runs on raw data before any
#: HTML encoding, so an attribute's own quote never reaches it.
_TERMINATORS = "\"<>"
#: An HTML character reference that encodes a token terminator.
_HTML_TERMINATOR = r"&(?i:quot|lt|gt|#0*(?:34|60|62)|#x0*(?:22|3c|3e));"
#: One character of a redactable token in a producer's value: anything but
#: whitespace, a control, a terminator and a bare backslash, and not an escape
#: that ENCODES a terminator (`&quot;`, `&lt;`, `\u0022`, `\u003c`, `\x3e`,
#: `\"`, `\<` ...), since a producer's text may itself be markup, JSON or
#: markdown in those spellings and a link ends where its quote does. Any
#: other escape stays inside the token: `\/`, a `\uXXXX`/`\xXX` such as
#: Go's `\u0026` or `\u0027`, and a CommonMark backslash escape of any other
#: ASCII punctuation (`\.`, `\_`, `\\`, `\'`, `\&` unless a terminator
#: reference follows it), so a query tail after one is redacted with the
#: link. A backslash before anything else (a letter, a digit, whitespace)
#: still ends the token. Every built-in class that ends at a token boundary
#: uses this one definition.
_ESCAPED_TERMINATOR = ("(?:" + _HTML_TERMINATOR
                       + r"|\\(?i:u00(?:22|3c|3e)|x(?:22|3c|3e)|[\"<>]))")
_ESCAPED_PUNCTUATION = "[" + "".join(re.escape(c) for c in _ASCII_PUNCTUATION
                                     if c not in _TERMINATORS) + "]"
_TOKEN_CHAR = (r"(?:(?!" + _ESCAPED_TERMINATOR + r")"
               r"(?:\\(?:u[0-9A-Fa-f]{4}|x[0-9A-Fa-f]{2}|(?!" + _HTML_TERMINATOR + r")"
               + _ESCAPED_PUNCTUATION + r")|&)"
               r"|[^\s\x00-\x1f\x7f<>\"\\&])")
#: A CommonMark backslash escape: a backslash before ASCII punctuation.
_MD_ESCAPE = re.compile(r"\\([" + re.escape(_ASCII_PUNCTUATION) + "])")

#: Every transformation that runs on a value after `DemoIndex` redacted it,
#: on a demo render path or in the reader's client, and the
#: `_ConsoleLinkPattern.layers` layer that undoes what it decodes (None: it
#: decodes nothing, so a spelling redaction did not see cannot appear). The
#: one list of what redaction must see through; a new transformation is
#: added here with its layer, and `tests/test_demo_mode.py` checks that each
#: named layer exists and hides a link spelled for it.
DOWNSTREAM_DECODINGS: dict[str, str | None] = {
    "render/markdown.render: CommonMark backslash escapes": "commonmark",
    "render/markdown.render: entity and numeric character references": "html",
    "render/markdown.render: link destination percent-encoding (mdurl)": "percent",
    "render/markdown.render, link_text, link_value: bare-URL and citation links": None,
    "model/fields.format_value: str() of a value": None,
    "render/json.dumps, then the client's JSON.parse: JSON escapes": "json",
    "render/html.esc, then the browser's HTML parser: character references": "html",
    "browser URL parsing of an href: percent-decoding": "percent",
    "render/markdown.render: link text normalisation (normalizeLinkText), "
    "mdurl.decode of percent-encoding": "percent",
    "render/markdown.render: link text normalisation (normalizeLinkText), "
    "punycode.toUnicode of an xn-- host": "punycode",
    "browser host parsing: UTS #46 mapping": "canonical",
    "demo.finish: href prefixing and unlinking": None,
}


class _ConsoleLinkPattern:
    """The cloud-console class, judged on a canonical view of each token, the
    way a URL filter or DLP engine does, not on its raw spelling.

    A link reaches a page in many spellings (the module's threat model): with
    or without a scheme, any letter case, a port, a trailing-dot host, no
    path, percent-encoded (`https%3A%2F%2F...`, once or more), as HTML
    character references, JSON- or JavaScript-escaped (`\\/`, `\\u002f`,
    `\\x2f`), as CommonMark backslash escapes (`console\\.aws`), or nested as
    a query value (an IAM Identity Center portal's `destination=`, a sign-in
    `redirect_uri=`). A raw-text regex has to list every spelling and missed
    new ones twice. Instead each token is decoded layer by layer (`LAYERS`:
    JSON/JavaScript escapes, CommonMark backslash escapes, percent-decoding,
    HTML unescaping, punycode A-labels) until it stops changing, and the WHOLE original token is
    replaced when any layer's canonical view names a listed host. A token
    still changing after `_MAX_LAYERS` decodings cannot be judged and is
    replaced too (fail closed), under a neutral label, since nothing showed
    it was a console link.

    The canonical view is the one UTS #46 (IDNA processing, which browsers
    apply to a host) gives: NFKC, the ideographic and full-width dots mapped
    to `.`, lower case, and the code points UTS #46 maps to nothing removed
    (`_IGNORED`), so a soft hyphen or a zero-width joiner inside `console`
    does not hide the host. Neither Python's `encodings.idna` (IDNA 2003,
    per label, raising on what it rejects) nor the `idna` package (not a
    dependency) applies to free text, so the mapping is done here.

    A host is matched as a whole DNS name anywhere in a decoded layer
    (trailing dots allowed), not only in the authority that
    `urllib.parse.urlsplit` would return: the leak this class exists for is
    as often a console URL in a query VALUE or in schemeless text, where no
    URL parser looks for a host."""

    #: Console and sign-in hosts, by partition: a host is one of these or a
    #: subdomain of one (`us-east-1.console.aws.amazon.com`, the account form
    #: `111122223333.signin.aws.amazon.com`). Sources: sign-in hosts of all
    #: eight partitions from botocore's `signin` endpoint rule set
    #: (`botocore/data/signin/2023-01-01/endpoint-rule-set-1.json`, the
    #: `{Region}.signin.<domain>` templates); console hosts from AWS docs --
    #: "AWS Management Console endpoints" (commercial, GovCloud), the China
    #: regions' console (`console.amazonaws.cn`) and the European Sovereign
    #: Cloud. That console is listed under both spellings sources use
    #: (`console.amazonaws-eusc.eu` and `console.amazonaws.eu`): listing a
    #: host that does not resolve costs nothing, missing one leaks. The ISO
    #: partitions publish no console host, so only their sign-in hosts are
    #: listed. `awsapps.com` is the IAM Identity Center access portal
    #: (`<alias>.awsapps.com/start`), a sign-in host whose relative
    #: `destination=` (`%2Fs3%2Fbuckets%2F...`) names no console host at all;
    #: every `awsapps.com` subdomain names its organisation, so the whole
    #: domain is listed, not only `/start`. The AWS Health dashboard
    #: (`health.aws.amazon.com`, formerly `phd.aws.amazon.com`) and QuickSight
    #: (`<region>.quicksight.aws.amazon.com`) are console pages on hosts of
    #: their own. Hard-coded rather than read from botocore at run time: boto3
    #: is an optional extra and demo mode must hold without it.
    HOSTS: tuple[str, ...] = (
        "console.aws.amazon.com", "signin.aws.amazon.com",
        "health.aws.amazon.com", "phd.aws.amazon.com", "quicksight.aws.amazon.com",
        "awsapps.com",
        "console.amazonaws-us-gov.com", "signin.amazonaws-us-gov.com",
        "signin-fips.amazonaws-us-gov.com",
        "console.amazonaws.cn", "signin.amazonaws.cn",
        "console.amazonaws-eusc.eu", "console.amazonaws.eu", "signin.amazonaws-eusc.eu",
        "signin.c2shome.ic.gov", "signin.sc2shome.sgov.gov",
        "signin.csphome.adc-e.uk", "signin.csphome.hci.ic.gov",
    )
    _MAX_LAYERS = 6
    #: What a token no decoding settled is replaced with.
    UNDECODED = "[encoded link hidden]"
    #: A token, or an escaped terminator consumed whole so that no token
    #: starts inside one (`quot;https://...`, `u0022https://...`).
    _TOKEN = re.compile("(?P<terminator>" + _ESCAPED_TERMINATOR + ")|" + _TOKEN_CHAR + "+")
    #: A listed host as a whole DNS name or its subdomain: not preceded by a
    #: label character, and followed only by trailing dots and then something
    #: that is not a DNS-name character (a port, path, `?`, `#`, `&`, end).
    _HOST = re.compile(r"(?<![a-z0-9-])(?:" + "|".join(re.escape(h) for h in HOSTS)
                       + r")(?=\.*(?:[^a-z0-9.-]|\Z))")
    #: Whether a token can name a listed host at all: plain ASCII with no
    #: `%`, `&` or `\\` is its own canonical view and decodes to itself, so it
    #: names one only if it spells one (in any case). Derived from `HOSTS`.
    _WORTH_DECODING = re.compile("(?i)" + "|".join(re.escape(h) for h in HOSTS)
                                 + r"|[%&\\]|xn--|[^\x00-\x7f]")
    #: A JSON/JavaScript escape: `\/`, `\uXXXX`, `\xXX`.
    _ESCAPE = re.compile(r"\\(?:(/)|u([0-9A-Fa-f]{4})|x([0-9A-Fa-f]{2}))")
    #: Characters UTS #46 maps to a dot.
    _DOTS = str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."})
    #: Code points UTS #46 maps to nothing ("ignored"), beyond format
    #: characters (category Cf: soft hyphen U+00AD, ZWSP U+200B, ZWNJ/ZWJ
    #: U+200C/D, word joiner U+2060, BOM U+FEFF), which `_canonical` drops by
    #: category: the combining grapheme joiner, the Mongolian free variation
    #: selectors and the variation selectors.
    _IGNORED = re.compile("[\u034f\u180b-\u180f\ufe00-\ufe0f\U000e0100-\U000e01ef]")

    def _canonical(self, layer: str) -> str:
        layer = self._IGNORED.sub("", unicodedata.normalize("NFKC", layer))
        layer = "".join(c for c in layer if unicodedata.category(c) != "Cf")
        return layer.translate(self._DOTS).lower()

    def _unescape(self, layer: str) -> str:
        return self._ESCAPE.sub(
            lambda m: "/" if m.group(1) else chr(int(m.group(2) or m.group(3), 16)), layer)

    def _md_unescape(self, layer: str) -> str:
        return _MD_ESCAPE.sub(r"\1", layer)

    #: An IDNA A-label (`xn--` and its punycode).
    _A_LABEL = re.compile(r"xn--([a-z0-9-]+)", re.IGNORECASE)

    def _punycode(self, layer: str) -> str:
        def one(m: re.Match[str]) -> str:
            try:
                return m.group(1).encode("ascii").decode("punycode")
            except UnicodeError:
                return m.group()
        return self._A_LABEL.sub(one, layer)

    def layers(self) -> tuple[tuple[str, Callable[[str], str]], ...]:
        """The decodings one pass applies, in order, by name. Each is one a
        consumer downstream of redaction may apply to the text; every
        `DOWNSTREAM_DECODINGS` entry names the layer that covers it."""
        return (("json", self._unescape), ("commonmark", self._md_unescape),
                ("percent", urllib.parse.unquote), ("html", _html.unescape),
                ("punycode", self._punycode))

    def _judge(self, token: str, label: str) -> str:
        """`token` itself, `label` when a layer names a listed host, or
        `UNDECODED` when no layer settles within the cap."""
        if not self._WORTH_DECODING.search(token):
            # Plain ASCII with nothing to decode: the token is its own
            # canonical view, and it spells no listed host.
            return token
        layer = token
        for _ in range(self._MAX_LAYERS):
            canonical = self._canonical(layer)
            if self._HOST.search(canonical) is not None:
                return label
            decoded = canonical
            for _, decode in self.layers():
                decoded = decode(decoded)
            if decoded == canonical:
                return token
            layer = decoded
        return self.UNDECODED

    def sub(self, repl: str, text: str) -> str:
        return self._TOKEN.sub(
            lambda m: m.group() if m.group("terminator") is not None
            else self._judge(m.group(), repl), text)


#: Built-in redaction classes: (label, pattern). Always applied in demo mode;
#: config can add to them and never remove one. Each pattern stops at a token
#: boundary (`_TOKEN_CHAR`) or excludes the HTML metacharacters itself, so a
#: redaction can never split a tag or an attribute.
class _EmailPattern:
    """The e-mail class, matched exactly as the regex
    ``[A-Za-z0-9._%+-]+@<domain>`` would be under ``re.sub``, in linear time.

    That regex is unanchored and starts with a ``+`` run, so on a long run of
    letters with no ``@`` every start position rescans the rest of the run:
    quadratic (60 KB of letters took 6 s; CodeQL py/polynomial-redos). A match
    holds exactly one ``@`` and its local part is the class run just left of
    it, so the leftmost match is found from the ``@`` instead: walk left to
    the run start (never into the previous match, as ``re.sub`` resumes at its
    end), then match the domain anchored after the ``@``."""

    _LOCAL = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._%+-")
    _DOMAIN = re.compile(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")

    def sub(self, repl: str, text: str) -> str:
        out: list[str] = []
        last = 0
        at = text.find("@")
        while at >= 0:
            start = at
            while start > last and text[start - 1] in self._LOCAL:
                start -= 1
            domain = self._DOMAIN.match(text, at + 1) if start < at else None
            if domain:
                out.append(text[last:start])
                out.append(repl)
                last = domain.end()
            at = text.find("@", max(at + 1, last))
        out.append(text[last:])
        return "".join(out)


BUILTIN_REDACTIONS: tuple[tuple[str, re.Pattern[str] | _EmailPattern | _ConsoleLinkPattern], ...] = tuple(
    (label, re.compile(pattern) if isinstance(pattern, str) else pattern) for label, pattern in (
        # A cloud-console link names buckets, keys and resources in its path.
        ("cloud console link", _ConsoleLinkPattern()),
        ("private key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----[^<\"']*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"),
        ("ARN", r"\barn:aws[a-z-]*:" + _TOKEN_CHAR + "+"),
        ("access key", r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA)[0-9A-Z]{16}\b"),
        ("token", r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
                  r"|xox[abprs]-[A-Za-z0-9-]{10,}|sk-[A-Za-z0-9_-]{20,})"),
        ("credential", r"(?i)\b(?:password|passwd|secret|api[_-]?key|token)\s*[:=]\s*" + _TOKEN_CHAR + "+"),
        ("e-mail", _EmailPattern()),
        ("storage path", r"\bs3a?://" + _TOKEN_CHAR + "+"),
        ("instance id", r"\bi-(?:[0-9a-f]{17}|[0-9a-f]{8})\b"),
        ("account id", r"(?<![\w.:/-])(?:\d{12}|\d{4}-\d{4}-\d{4})(?![\w.-])"),
        ("IP address", r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])"),
    )
)


def _has_dot_segment(url: str) -> bool:
    """True when the URL's path carries a `.` or `..` segment, however spelled."""
    path = urllib.parse.urlsplit(str(url).replace("\\", "/")).path
    for _ in range(3):  # double-encoding (`%252e`) unwraps too
        path = urllib.parse.unquote(path)
    return any(seg in (".", "..") for seg in path.replace("\\", "/").split("/"))


class DemoConfigError(ValueError):
    """A `demo:` declaration this build cannot honour. Raised during
    `config.build_index`, so it fails the build naming the key rather than
    serving a demo that hides less than its author declared."""


@dataclass(frozen=True)
class Demo:
    enabled: bool = False
    title: str = "Guided tour"
    intro: str | None = None
    #: fnmatch patterns over declared page ids, in tour order.
    pages: tuple[str, ...] = ()
    hide_kinds: frozenset[str] = frozenset()
    #: facet name -> values; a row carrying any listed value is hidden.
    hide_facets: tuple[tuple[str, frozenset[str]], ...] = ()
    hide_fields: frozenset[str] = frozenset()
    redact_prefixes: tuple[str, ...] = ()
    redact_patterns: tuple[re.Pattern[str], ...] = ()
    #: `links.external`: regexes an external URL must match (from its start)
    #: to stay a link. None (undeclared) keeps every external link, as before;
    #: declared, an external link matching none renders as plain text and its
    #: JSON `url` is null, the same way an internal route outside the tour is
    #: treated. A deployment declares it so a visitor is never handed a link to
    #: a private repository or a cloud console they cannot open.
    external_links: tuple[re.Pattern[str], ...] | None = None

    def external_allowed(self, url: str) -> bool:
        if self.external_links is None:
            return True
        if _has_dot_segment(url):
            # The browser resolves `..` (also as `%2e%2e`, or behind a `\`)
            # BEFORE it navigates, so `https://host/public/../private` passes a
            # prefix pattern for `/public` and lands on `/private`. A link the
            # allowlist cannot judge as written is not a link (I13239, codex
            # b86dcdc622a85e14).
            return False
        return any(p.match(url) for p in self.external_links)

    # ---------------------------------------------------------------- rules --

    def page_allowed(self, page_id: str | None) -> bool:
        return bool(page_id) and any(fnmatch.fnmatchcase(page_id, p) for p in self.pages)

    def row_hidden(self, ent: Any) -> bool:
        kind = getattr(ent.kind, "value", ent.kind)
        if kind in self.hide_kinds:
            return True
        facets = ent.facets or {}
        return any(str(facets.get(name)) in values
                   for name, values in self.hide_facets if name in facets)

    def page_doc(self, pg: dict) -> dict:
        """An evaluated page with every declared mention of a hidden field
        removed: its table column, its tile, its chart. The rows already
        carry no such field (`DemoIndex`); this removes the NAME, which the
        page's own declaration would otherwise print as a header or as
        "carries no field ...". Report sections stay, marked for the renderer
        to withhold."""
        hidden = self.hide_fields
        sections = []
        for sec in pg["sections"]:
            sec = dict(sec)
            if sec["type"] == "tiles":
                sec["tiles"] = [
                    {**t, "also": [a for a in t["also"] if a["field"] not in hidden]}
                    if t.get("also") else t
                    for t in sec["tiles"] if t.get("field") not in hidden]
                if not sec["tiles"]:
                    continue
            elif sec["type"] == "chart" and sec.get("field") in hidden:
                continue
            elif sec["type"] == "report":
                # Free text from a source: shown to exist, never what it says.
                sections.append({"type": "report", "title": sec.get("title", ""),
                                 "withheld": "not shown in the demo view"})
                continue
            elif sec["type"] == "grid" and sec["field"] in hidden:
                continue
            # A grid's `columns` are x VALUES (days) and its rows carry `cells`,
            # not `fields`: the table branch raised KeyError on it and the order
            # book's demo view answered with an empty reply
            # (alpha-engine-config-I14579). Its one field is handled above.
            elif "columns" in sec and sec["type"] != "grid":
                sec["columns"] = [c for c in sec["columns"] if c not in hidden]
                sec["rows"] = [{**r, "fields": {k: v for k, v in r["fields"].items()
                                                if k not in hidden}}
                               for r in sec.get("rows", [])]
            sections.append(sec)
        return {**pg, "sections": sections}

    def tour(self, declared: tuple) -> list:
        """The declared pages this demo shows, in the order `pages:` lists
        their patterns (then declaration order within one pattern)."""
        out: list = []
        for pattern in self.pages:
            out += [p for p in declared
                    if fnmatch.fnmatchcase(p.id, pattern) and p not in out]
        return out

    # ------------------------------------------------------------ redaction --

    def redact(self, text: str) -> str:
        for label, pattern in BUILTIN_REDACTIONS:
            text = pattern.sub(f"[{label} hidden]", text)
        for pattern in self.redact_patterns:
            text = pattern.sub("[hidden]", text)
        for prefix in self.redact_prefixes:
            text = re.sub(r"(?<![\w/])" + re.escape(prefix) + _TOKEN_CHAR + "*", "[path hidden]", text)
        return text


DISABLED = Demo()


# ------------------------------------------------------------- declaration --

def _strings(raw: Any, where: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(v, str) and v.strip() for v in raw):
        raise refused(DemoConfigError, f"demo.{where}", "must be a list of non-empty strings")
    return tuple(v.strip() for v in raw)


def _closed(raw: Mapping[str, Any], keys: set[str], where: str) -> None:
    unknown = sorted(set(raw) - keys)
    if unknown:
        raise refused(DemoConfigError, f"{where}.{{{', '.join(unknown)}}}", "unknown key(s)")


def parse(raw: Any, page_ids: set[str] | None = None) -> Demo:
    """Parse a `demo:` block. Absent means disabled. `page_ids` is the set of
    declared page ids: a pattern that matches none of them fails the build, so
    a renamed page cannot quietly drop out of the tour."""
    if raw is None:
        return DISABLED
    if not isinstance(raw, Mapping):
        raise DemoConfigError("demo: must be a mapping")
    _closed(raw, _KEYS, "demo")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise DemoConfigError("demo: `enabled` must be true or false")
    pages = _strings(raw.get("pages"), "pages")
    if enabled and not pages:
        raise DemoConfigError("demo: `pages` must name at least one page when enabled")
    if page_ids is not None:
        for pattern in pages:
            if not any(fnmatch.fnmatchcase(pid, pattern) for pid in page_ids):
                raise refused(DemoConfigError, "demo.pages", "an entry matches no declared page")
    hide = raw.get("hide") or {}
    if not isinstance(hide, Mapping):
        raise DemoConfigError("demo: `hide` must be a mapping")
    _closed(hide, _HIDE_KEYS, "demo.hide")
    facets = hide.get("facets") or {}
    if not isinstance(facets, Mapping):
        raise DemoConfigError("demo: `hide.facets` must map a facet name to a list of values")
    hide_facets = tuple(
        (name, frozenset(_strings(values, f"hide.facets.{name}")))
        for name, values in sorted(entries(
            cast("Mapping[object, object]", facets)),
            key=lambda e: e[0]))
    redact = raw.get("redact") or {}
    if not isinstance(redact, Mapping):
        raise DemoConfigError("demo: `redact` must be a mapping")
    _closed(redact, _REDACT_KEYS, "demo.redact")
    patterns = []
    for p in _strings(redact.get("patterns"), "redact.patterns"):
        try:
            patterns.append(re.compile(p))
        except re.error as exc:
            raise refused(DemoConfigError, "demo.redact.patterns", "an entry is not a regex") from exc
    links = raw.get("links")
    external_links = None
    if links is not None:
        if not isinstance(links, Mapping):
            raise DemoConfigError("demo: `links` must be a mapping")
        _closed(links, _LINKS_KEYS, "demo.links")
        declared_external = _strings(links.get("external"), "links.external")
        if not declared_external:
            raise DemoConfigError("demo: `links.external` must name at least one pattern "
                                  "(omit `links` to keep every external link)")
        compiled = []
        for p in declared_external:
            try:
                compiled.append(re.compile(p))
            except re.error as exc:
                raise refused(DemoConfigError, "demo.links.external",
                              "an entry is not a regex") from exc
        external_links = tuple(compiled)
    intro = raw.get("intro")
    if intro is not None and (not isinstance(intro, str) or not intro.strip()):
        raise DemoConfigError("demo: `intro` must be non-empty text")
    title = raw.get("title", "Guided tour")
    if not isinstance(title, str) or not title.strip():
        raise DemoConfigError("demo: `title` must be non-empty text")
    declared = Demo(
        enabled=enabled, title=title.strip(),
        intro=intro.strip() if isinstance(intro, str) else None, pages=pages,
        hide_kinds=frozenset(_strings(hide.get("kinds"), "hide.kinds")),
        hide_facets=hide_facets,
        hide_fields=frozenset(_strings(hide.get("fields"), "hide.fields")),
        redact_prefixes=_strings(redact.get("prefixes"), "redact.prefixes"),
        redact_patterns=tuple(patterns),
        external_links=external_links,
    )
    # The declaration's own display text, redacted where it enters the demo
    # like every value the view reads (`DemoIndex`).
    return dataclasses.replace(declared, title=declared.redact(declared.title),
                               intro=declared.intro and declared.redact(declared.intro))


def attach(index: Any, demo: Demo) -> None:
    setattr(index, _ATTR, demo)


def declared(index: Any) -> Demo:
    return getattr(index, _ATTR, DISABLED)


# ------------------------------------------------------------ the index view --

class DemoIndex:
    """The built index as an audience sees it: hidden rows do not exist,
    hidden fields are stripped from the rest, and every value is redacted.

    This is the demo's one taint boundary (sanitise at ingress, encode at
    egress). Every row, and everything else a demo reads through the view
    (the declared pages, tick stores, citations, build info, and the result
    of any index method), passes `redacted` once, here, before any
    renderer, formatter or encoder sees it. So no rendering path can show a
    value redaction has not seen, and nothing is redacted after the
    console's own encoders (`str()` of a list, JSON, HTML escaping) have
    changed its spelling. The `demo:` declaration itself is the exception:
    it holds the redaction, and its own display text is redacted when it is
    parsed (`parse`)."""

    def __init__(self, index: Any, demo: Demo) -> None:
        self._index = index
        self._rows: dict[str, Any] = {}
        # name -> (the index's value, its redaction): recomputed when the
        # index's value is replaced, so a read is never staler than the build.
        self._read: dict[str, tuple[object, object]] = {}
        # One redaction per distinct string: rows repeat facet values, units,
        # states and field names across the whole index.
        self._redact = functools.cache(demo.redact)
        for ent in index.all():
            if not demo.row_hidden(ent):
                row = redacted(_strip(ent, demo.hide_fields), self._redact)
                self._rows[_distinct(str(getattr(row, "id")), self._rows)] = row

    def all(self) -> list:
        return list(self._rows.values())

    def entity(self, entity_id: str) -> Any:
        return self._rows.get(entity_id)

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._index, name)
        if name in (_ATTR, _VIEW_ATTR):
            return value
        if callable(value):
            method: Callable[..., object] = value

            def read(*args: object, **kwargs: object) -> object:
                return redacted(method(*args, **kwargs), self._redact)
            return read
        cached = self._read.get(name)
        if cached is None or cached[0] is not value:
            cached = (value, redacted(value, self._redact))
            self._read[name] = cached
        return cached[1]


def _distinct(key: str, taken: Container[object]) -> str:
    """`key`, or, when a redaction made it equal to a key already `taken`
    (two account ids both shown as the account label), that key with the
    first free ` (2)`, ` (3)` ... suffix, so neither entry replaces the other."""
    if key not in taken:
        return key
    n = 2
    while f"{key} ({n})" in taken:
        n += 1
    return f"{key} ({n})"


def _measured(spec: Mapping[object, object]) -> bool:
    """Whether `spec` is a field descriptor (`model/fields.py`) whose value is
    a measurement: a numeric render hint and a declared unit."""
    hint = Render.parse(spec.get("render", Render.VALUE.value))
    unit = spec.get("unit")
    return "value" in spec and hint in NUMERIC_RENDERS and isinstance(unit, str) and bool(unit)


def redacted(value: object, redact: Callable[[str], str], measured: bool = False) -> object:
    """`value` with every string in it passed through `redact`, at any depth:
    a str; every element of a list, tuple or set; every key and value of a
    mapping (two keys a redaction makes equal both kept, `_distinct`); every
    field of a dataclass (a row, its provenance, a declared page).

    An integer whose digits a class names (a 12-digit account id) becomes
    that class's label, except inside the value of a measured field (`_measured`:
    a numeric render hint and a unit), where a number is a measurement and
    stays one, so a chart or a total never loses it. An account id carries no
    unit. Enums, booleans, floats and anything else are kept."""
    if isinstance(value, (enum.Enum, bool)) or value is None:
        return value
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, (bytes, bytearray)):
        # Shown as text wherever a renderer meets it; the wire cannot spell
        # bytes, so they become the redacted text here.
        return redact(bytes(value).decode("utf-8", "replace"))
    if isinstance(value, int):
        if measured:
            return value
        text = str(value)
        hidden = redact(text)
        return value if hidden == text else hidden
    if isinstance(value, Mapping):
        spec = cast("Mapping[object, object]", value)
        field = _measured(spec)
        out: dict[object, object] = {}
        for k, v in spec.items():
            inside = measured or (field and k == "value")
            shown = redacted(k, redact)
            out[_distinct(shown, out) if isinstance(shown, str) else shown] = redacted(
                v, redact, inside)
        return out
    if isinstance(value, list):
        return [redacted(v, redact, measured) for v in cast("list[object]", value)]
    if isinstance(value, (set, frozenset)):
        members = {redacted(v, redact, measured) for v in cast("Iterable[object]", value)}
        return frozenset(members) if isinstance(value, frozenset) else members
    if isinstance(value, tuple):
        seq = cast("tuple[object, ...]", value)
        items = [redacted(v, redact, measured) for v in seq]
        if hasattr(seq, "_make"):  # a named tuple
            return cast("Callable[[list[object]], object]", getattr(seq, "_make"))(items)
        return tuple(items)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.replace(value, **{
            f.name: redacted(getattr(value, f.name), redact)
            for f in dataclasses.fields(value) if f.init})
    return value


def _strip(ent: Any, fields: frozenset[str]) -> Any:
    raw = ent.detail.get("fields") if isinstance(ent.detail, Mapping) else None
    if not fields or not isinstance(raw, Mapping) or not (fields & set(raw)):
        return ent
    kept = {k: v for k, v in raw.items() if k not in fields}
    return dataclasses.replace(ent, detail={**ent.detail, "fields": kept})


def view(index: Any) -> DemoIndex:
    """The demo view of one built index, computed once per index (an index
    is immutable once served, §5.9, so the view is too)."""
    cached = getattr(index, _VIEW_ATTR, None)
    if cached is None:
        cached = DemoIndex(index, declared(index))
        setattr(index, _VIEW_ATTR, cached)
    return cached


# ------------------------------------------------------------ the payloads --

def resolved(demo: Demo, index: Any, req: Any) -> bool:
    """Whether a resolved request is one the demo serves and that exists."""
    from .index import pages

    if req is None:
        return False
    if req.view == "landing":
        return True
    return (req.view == "page" and demo.page_allowed(req.page_id)
            and pages.page(index, req.page_id) is not None)


def payload(index: Any, demo: Demo, req: Any, schema_version: int) -> dict[str, Any]:
    """The JSON representation of a demo view: the same evaluation the HTML
    renders, over the same redacted view (`DemoIndex`), with internal URLs
    outside the demo nulled. Built as a structure and encoded once, so
    nothing is redacted after the encoder has run."""
    from .index import pages

    shown = view(index)
    tour = [{"id": p.id, "title": p.title, "question": p.question, "url": p.url}
            for p in demo.tour(pages.declared(shown))]
    doc: dict[str, Any] = {
        "schema_version": schema_version, "demo": True,
        "view": "page" if req.view == "page" else "tour",
        "title": demo.title, "intro": demo.intro, "pages": tour,
        "index": {"built_at": shown.build_info.built_at or None},
    }
    if req.view == "page":
        found = cast("pages.Page", pages.page(shown, req.page_id))  # `resolved` checked it
        doc["page"] = demo.page_doc(pages.evaluate(shown, found, dict(req.params)))
    return _scrub(doc, demo)


def _scrub(value: Any, demo: Demo, key: str | None = None) -> Any:
    if isinstance(value, Mapping):
        return {k: _scrub(v, demo, k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(v, demo) for v in value]
    if isinstance(value, str):
        if key == "url" and value.startswith("/"):
            return PREFIX + value if internal_allowed(demo, value) else None
        if key == "url" and _EXTERNAL_HREF.match(value) and not value.startswith("#") \
                and not demo.external_allowed(value):
            return None
    return value


# -------------------------------------------------------- the served bytes --

_HREF = re.compile(r'(\s(?:href|action))="(/[^"]*)"')
_ANCHOR_START = re.compile(r"<a\s")
# An href that leaves the console: a scheme (https:, mailto:) or a fragment.
# Everything else is internal — absolute (`/run`) or RELATIVE (`../../run`,
# which the browser resolves against /demo/page/<id> to an operator route).
_EXTERNAL_HREF = re.compile(r"^(?:[A-Za-z][A-Za-z0-9+.-]*:|#)")


def internal_allowed(demo: Demo, url: str) -> bool:
    """Whether an internal URL (as rendered, before the prefix) is a demo
    route: the tour index or a page in the declared set."""
    path = _html.unescape(url).split("?", 1)[0].split("#", 1)[0]
    if path in ("", "/"):
        return True
    segments = [s for s in path.split("/") if s]
    return len(segments) == 2 and segments[0] == "page" and demo.page_allowed(segments[1])


def _link_kept(demo: Demo, href: str) -> bool:
    target = _html.unescape(href).strip()
    if _EXTERNAL_HREF.match(target):
        return target.startswith("#") or demo.external_allowed(target)
    return href.startswith("/") and not href.startswith("//") and internal_allowed(demo, href)


def _anchors(body: str) -> Iterator[tuple[int, int, str, str]]:
    """Each ``<a ... href="X" ...>text</a>`` as (start, end, href, text).

    A scan with str.find, not one regex: the body is rendered from declared and
    adapter text, and a backtracking anchor pattern is polynomial on a body of
    repeated unclosed ``<a `` (CodeQL py/polynomial-redos). Linear in the body."""
    cursor = 0
    for m in _ANCHOR_START.finditer(body):
        start = m.start()
        if start < cursor:
            continue
        tag_end = body.find(">", start)
        if tag_end < 0:
            return
        href_at = body.find('href="', start, tag_end)
        href_end = body.find('"', href_at + 6, tag_end) if href_at >= 0 else -1
        if href_end < 0:
            # Every later `<a ` before tag_end shares this tag_end and finds
            # no complete href either; skipping them keeps the scan linear.
            cursor = tag_end
            continue
        close = body.find("</a>", tag_end)
        if close < 0:
            return
        yield start, close + 4, body[href_at + 6:href_end], body[tag_end + 1:close]
        cursor = close + 4


def _unlink_anchors(body: str, demo: Demo) -> str:
    out: list[str] = []
    last = 0
    for start, end, href, text in _anchors(body):
        if _link_kept(demo, href):
            continue
        out.append(body[last:start])
        out.append(f'<span class="demo-unlinked">{text}</span>')
        last = end
    out.append(body[last:])
    return "".join(out)


def finish(body: str, demo: Demo) -> str:
    """The last step of every demo HTML response: links outside the demo set
    become plain text, and links inside it gain the prefix.

    It redacts nothing. Every value a demo response shows was redacted where
    it entered the demo (`DemoIndex`, `parse`), before any renderer,
    formatter or encoder saw it."""
    body = _unlink_anchors(body, demo)
    return _HREF.sub(lambda m: f'{m.group(1)}="{PREFIX}{m.group(2)}"'
                     if m.group(2) != "/styles.css" else m.group(0), body)
