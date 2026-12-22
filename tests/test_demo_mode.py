"""Demo mode (`/demo/...`, alpha-engine-config-I13023) — the hidden classes
never render.

A guided demo reuses the declared pages and sources and only decides what is
shown. These tests serve one index both ways and assert, over the served
bytes, that: demo mode is off unless declared; only the tour and the declared
page set are served (in both representations, contract § API); hidden rows, facet values and fields do not
exist in the demo; every built-in redaction class is redacted whatever a
source wrote; every internal link stays inside the prefix; and the numbers a
demo page shows are the same evaluation as the operator's page.
"""
from __future__ import annotations

import dataclasses
import html
import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest

from console import demo
from console.adapters import cloudwatch_metrics
from console.index import pages
from console.index.build import BuildInfo
from console.index.graph import Index
from console.model.entity import Entity, Provenance
from console.model.envelope import AdapterResult, AdapterStatus
from console.model.kinds import Kind, State
from console.render import html as render_html
from console.render import json as render_json
from console.server.app import serve

#: One sample of every class that must never reach an audience, planted in a
#: VISIBLE row's text field and source, so only redaction can stop it. The
#: credential-shaped samples are split literals, so a secret scanner reading
#: this file sees no credential — they exist only at run time.
SECRETS = {
    "ARN": "arn:aws:iam::123456789012:role/example-role",
    "account id": "210987654321",
    "access key": "AKIA" + "ABCDEFGHIJKLMNOP",
    "token": "ghp" + "_abcdefghijklmnopqrstuvwxyz0123456789",
    "credential": "pass" + "word=hunter2hunter2",
    "e-mail": "someone@example.org",
    "storage path": "s3://private-bucket/strategy/weights.json",
    "instance id": "i-0123456789abcdef0",
    "IP address": "10.20.30.40",
    "private key": "-----BEGIN RSA " + "PRIVATE KEY-----MIIEow-----END RSA " + "PRIVATE KEY-----",
    "declared prefix": "/example-org/telegram/BOT_TOKEN",
    "cloud console link": "https://console.aws.amazon.com/s3/buckets/example-bucket?prefix=private/",
    "cloud console link (GovCloud)": "https://console.amazonaws-us-gov.com/ec2/home?region=us-gov-west-1",
    "cloud console link (China)": "https://console.amazonaws.cn/s3/buckets/example-bucket",
    "cloud console link (mixed case)": "https://US-EAST-1.Console.AWS.Amazon.com/lambda/home",
    # One row per URL SHAPE the canonical view must see through (#411):
    "cloud console link (no scheme)": "console.aws.amazon.com/s3/buckets/example-bucket",
    "cloud console link (host form)": "http://console.aws.amazon.com.:443?bucket=example-bucket",
    "cloud console link (percent-encoded)":
        "https%3A%2F%2Fconsole.aws.amazon.com%2Fs3%2Fbuckets%2Fexample-bucket",
    "cloud console link (HTML references)": "https:&#x2F;&#x2F;console.aws.amazon.com&#x2F;s3",
    "cloud console link (JSON-escaped)": "https:\\/\\/console.aws.amazon.com\\/s3\\/buckets\\/example-bucket",
    "cloud console link (nested in a portal link)":
        "https://d-0000000000.awsapps.com/start/#/console?destination="
        "https%3A%2F%2Fconsole.aws.amazon.com%2Fs3%2Fbuckets%2Fexample-bucket",
    "cloud console link (account sign-in host)": "https://210987654321.signin.aws.amazon.com/console",
    # JSON/JavaScript escapes, and Go's default `&` -> `\u0026` in a query tail (#411 r2):
    "cloud console link (JSON \\u escapes)":
        "https:\\u002f\\u002fconsole.aws.amazon.com\\u002fs3\\u002fbuckets\\u002fexample-bucket",
    "cloud console link (escaped query tail)":
        "https://console.aws.amazon.com/s3/buckets/b?region=us-east-1\\u0026prefix=private/",
    # UTS #46 ignored code points inside the host (soft hyphen, ZWJ):
    "cloud console link (invisible characters)":
        "https://con\u00adsole.aws.ama\u200dzon.com/s3/buckets/example-bucket",
    "cloud console link (EU spelling)": "https://console.amazonaws.eu/s3/buckets/example-bucket",
    "cloud console link (portal, relative destination)":
        "https://d-0000000000.awsapps.com/start/#/console?destination=%2Fs3%2Fbuckets%2Fexample-bucket",
}
LEAKY_NOTE = " · ".join(SECRETS.values())


def _run(rid, facets, fields, label, state=State.HEALTHY,
         source="s3://private-bucket/rows.json"):
    return Entity(
        kind=Kind.RUN, id=rid, state=state,
        provenance=Provenance(source, "2026-11-01T12:00:00+00:00",
                              "https://github.com/example-org/example-repo/issues/1"),
        facets=facets, detail={"label": label, "fields": fields})


ROWS = (
    _run("arena:2026-10-30", {"area": "crucible", "owner": "harness"},
         {"promoted": {"value": 1, "render": "value"},
          "challengers": {"value": 4, "render": "value"},
          "cost_usd": {"value": 987.65, "unit": "USD", "render": "value"},
          "note": {"value": LEAKY_NOTE, "render": "value"}},
         "R slot promoted a challenger"),
    # Hidden by facet value: spend.
    _run("spend:aws", {"area": "crucible", "pane": "cost", "owner": "finance"},
         {"promoted": {"value": 0, "render": "value"}},
         "ZZ-SPEND-ROW-LABEL", state=State.FAILED),
    # Hidden by facet value: a personal portfolio.
    _run("portfolio:holdings", {"area": "crucible", "owner": "personal-portfolio"},
         {"promoted": {"value": 0, "render": "value"}},
         "ZZ-PORTFOLIO-ROW-LABEL", state=State.DEGRADED),
    # Hidden by kind.
    Entity(kind=Kind.INCIDENT, id="sev2:ZZ-OPS-INCIDENT", state="open",
           provenance=Provenance("tracker", "2026-11-01T12:00:00+00:00"),
           facets={"area": "crucible"}, detail={"label": "ZZ-OPS-INCIDENT"}),
)

PAGES = {
    "demo-harness": {
        "title": "The harness",
        "question": "What did the last experiment decide?",
        "variables": ["owner"],
        "links": [{"title": "Evidence", "url": "https://github.com/example-org/example-repo/issues/1"},
                  {"title": "Every run", "url": "/run?area=crucible"}],
        "sections": [
            {"type": "text", "title": "What this is",
             "body": "Four slots, each with an **incumbent** and challengers."},
            {"type": "tiles", "tiles": [
                {"label": "Promoted", "select": {"kind": "run", "facets": {"area": "crucible"}},
                 "field": "promoted"},
                {"label": "Spend", "select": {"kind": "run", "facets": {"area": "crucible"}},
                 "field": "cost_usd"}]},
            {"type": "table", "title": "Arena cycles",
             "select": {"facets": {"area": "crucible"}},
             "fields": ["promoted", "challengers", "cost_usd", "note"]},
            {"type": "exceptions", "title": "Open faults",
             "select": {"facets": {"area": "crucible"}}},
        ],
    },
    "demo-next": {
        "title": "What is next", "question": "What has it not shown yet?",
        "sections": [{"type": "text", "body": "Paper weeks before real capital."}],
    },
    "ops-internal": {
        "title": "ZZ-INTERNAL-PAGE", "question": "Internal only?",
        "sections": [{"type": "table", "title": "All",
                      "select": {"facets": {"area": "crucible"}}}],
    },
}

DEMO = {
    "enabled": True,
    "title": "Guided tour",
    "intro": "A few pages; each links to its evidence.",
    "pages": ["demo-harness", "demo-*"],
    "hide": {"kinds": ["incident"],
             "facets": {"pane": ["cost"], "owner": ["personal-portfolio"]},
             "fields": ["cost_usd"]},
    "redact": {"prefixes": ["/example-org/"]},
}

HIDDEN_TEXT = ("ZZ-SPEND-ROW-LABEL", "spend:aws", "ZZ-PORTFOLIO-ROW-LABEL",
               "portfolio:holdings", "personal-portfolio", "ZZ-OPS-INCIDENT",
               "cost_usd", "987.65", "ZZ-INTERNAL-PAGE", "private-bucket")


def _index(demo_decl=DEMO) -> Index:
    idx = Index()
    idx.add_result(AdapterResult(name="zz-internal-adapter", status=AdapterStatus.OK,
                                 entities=ROWS))
    idx.build_info = BuildInfo(built_at="2026-11-01T12:05:00Z")
    declared = pages.parse(PAGES)
    pages.attach(idx, declared)
    demo.attach(idx, demo.parse(demo_decl, page_ids={p.id for p in declared}))
    return idx


def _serve(idx):
    server = serve(idx, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


@pytest.fixture()
def live():
    server, base = _serve(_index())
    yield base
    server.shutdown()
    server.server_close()


@pytest.fixture()
def live_disabled():
    server, base = _serve(_index({**DEMO, "enabled": False}))
    yield base
    server.shutdown()
    server.server_close()


def _get(url: str, accept: str | None = None) -> tuple[int, str, str]:
    req = urllib.request.Request(url, headers={"Accept": accept} if accept else {})
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, resp.headers["Content-Type"], resp.read().decode()
    except urllib.error.HTTPError as err:
        return err.code, err.headers["Content-Type"], err.read().decode()


# ------------------------------------------------------------ off by default --

def test_absent_block_is_disabled():
    assert demo.parse(None) is demo.DISABLED
    assert demo.parse(None).enabled is False


def test_disabled_demo_is_a_plain_404_and_changes_nothing_else(live_disabled):
    for path in ("/demo", "/demo/", "/demo/page/demo-harness"):
        status, _, body = _get(live_disabled + path)
        assert status == 404, path
        assert "The harness" not in body
    status, _, body = _get(live_disabled + "/page/demo-harness")
    assert status == 200 and "987.65" in body  # the operator's page is untouched


# -------------------------------------------------------------- default deny --

@pytest.mark.parametrize("path", [
    "/demo/page/ops-internal", "/demo/run", "/demo/run/arena:2026-10-30",
    "/demo/search?q=spend", "/demo/reports", "/demo/planner", "/demo/exceptions",
    "/demo/dashboards", "/demo/doctor/spend:aws",
    "/demo/page/no-such-page", "/demo/history/run/arena:2026-10-30",
])
def test_only_the_tour_and_declared_pages_are_served(live, path):
    status, ctype, body = _get(live + path)
    assert status == 404, path
    assert ctype.startswith("text/html")
    assert "not part of the demo" in body
    for text in HIDDEN_TEXT:
        assert text not in body, (path, text)


@pytest.mark.parametrize("how", ["accept", "suffix"])
def test_json_is_the_same_filtered_view_at_the_same_url(live, how):
    url, accept = ((live + "/demo/page/demo-harness", "application/json") if how == "accept"
                   else (live + "/demo/page/demo-harness.json", None))
    status, ctype, body = _get(url, accept=accept)
    assert status == 200 and ctype.startswith("application/json")
    doc = json.loads(body)
    assert doc["demo"] is True and doc["schema_version"]
    assert [p["id"] for p in doc["pages"]] == ["demo-harness", "demo-next"]
    for text in HIDDEN_TEXT + ("zz-internal-adapter",):
        assert text not in body, text
    for label, sample in SECRETS.items():
        assert json.dumps(sample)[1:-1] not in body, label
    urls = re.findall(r'"url": ("[^"]*"|null)', body)
    assert urls and all(u == "null" or u.startswith('"/demo/') or u.startswith('"https://')
                        for u in urls), urls
    table = doc["page"]["sections"][2]
    assert [r["fields"] for r in table["rows"]][0]["promoted"] == 1


@pytest.mark.parametrize("path", ["/demo/run", "/demo/page/ops-internal.json",
                                  "/demo/search.json?q=spend"])
def test_a_refused_route_answers_404_in_json_when_json_was_asked(live, path):
    status, ctype, body = _get(live + path, accept="application/json")
    assert status == 404 and ctype.startswith("application/json")
    assert json.loads(body)["error"] == "not_found"
    assert "ZZ-INTERNAL-PAGE" not in body


def test_a_disabled_demo_404s_in_json_too(live_disabled):
    status, ctype, _ = _get(live_disabled + "/demo/page/demo-harness", accept="application/json")
    assert status == 404 and ctype.startswith("application/json")


def test_tour_json(live):
    status, _, body = _get(live + "/demo/", accept="application/json")
    doc = json.loads(body)
    assert status == 200 and doc["view"] == "tour"
    assert [p["url"] for p in doc["pages"]] == ["/demo/page/demo-harness", "/demo/page/demo-next"]


def test_tour_lists_the_declared_pages_in_order(live):
    status, _, body = _get(live + "/demo/")
    assert status == 200
    assert "A few pages; each links to its evidence." in body
    harness = body.index('href="/demo/page/demo-harness"')
    nxt = body.index('href="/demo/page/demo-next"')
    assert harness < nxt
    assert "ops-internal" not in body and "ZZ-INTERNAL-PAGE" not in body
    assert "demo view" in body  # the banner says what the reader is looking at


# ------------------------------------------------- the hidden classes never render --

def test_demo_page_never_renders_a_hidden_class(live):
    status, _, body = _get(live + "/demo/page/demo-harness")
    assert status == 200
    assert "R slot promoted a challenger" in body
    for text in HIDDEN_TEXT:
        assert text not in body, text
    for label, sample in SECRETS.items():
        assert sample not in body, label
    # The per-source read list is operator topology; a demo says only when.
    assert "zz-internal-adapter" not in body
    assert "data as of" in body


def test_a_variable_picker_offers_no_hidden_value(live):
    _, _, body = _get(live + "/demo/page/demo-harness?owner=personal-portfolio")
    assert "ZZ-PORTFOLIO-ROW-LABEL" not in body
    options = re.findall(r'<option value="([^"]*)"', body)
    assert "harness" in options and "finance" not in options


def test_every_internal_link_stays_inside_the_demo(live):
    for path in ("/demo/", "/demo/page/demo-harness", "/demo/page/ops-internal"):
        _, _, body = _get(live + path)
        for url in re.findall(r'(?:href|action)="(/[^"]*)"', body):
            assert url.startswith("/demo/") or url.startswith("/styles.css?v="), (path, url)
    _, _, body = _get(live + "/demo/page/demo-harness")
    # Row and tile links point at entity pages, which the demo does not serve:
    # they render as text, not as links that dead-end.
    assert "/run/" not in body
    assert 'href="https://github.com/example-org/example-repo/issues/1"' in body
    assert "Every run" in body and 'href="/demo/run' not in body


def test_text_sections_render_as_markdown(live):
    _, _, body = _get(live + "/demo/page/demo-harness")
    assert "<strong>incumbent</strong>" in body


def test_numbers_are_the_same_evaluation_in_both_views():
    idx = _index()
    found = pages.page(idx, "demo-harness")
    full = pages.evaluate(idx, found, {})
    shown = pages.evaluate(demo.view(idx), found, {})
    full_row = next(r for r in full["sections"][2]["rows"] if r["id"] == "arena:2026-10-30")
    demo_row = next(r for r in shown["sections"][2]["rows"] if r["id"] == "arena:2026-10-30")
    for name in ("promoted", "challengers"):
        assert demo_row["fields"][name] == full_row["fields"][name]
    assert demo_row["fields"]["cost_usd"] is None  # hidden, never altered
    assert {r["id"] for r in shown["sections"][2]["rows"]} == {"arena:2026-10-30"}


# --------------------------------------------------------------- redaction --

@pytest.mark.parametrize("label", sorted(SECRETS))
def test_every_builtin_class_is_redacted(label):
    d = demo.parse({"enabled": False, "redact": {"prefixes": ["/example-org/"]}})
    out = d.redact(f"<td>before {SECRETS[label]} after</td>")
    # The WHOLE sample is replaced: a redaction that kept a tail (a bucket
    # name after the host) or ate the markup around it fails here.
    assert re.fullmatch(r"<td>before (?:\[[^\]]+ hidden\])+ after</td>", out), out


@pytest.mark.parametrize("text", [
    "2026-11-01T12:05:00Z", "1,234.56 USD", "v2 rank-IC -0.031", "+0.02% vs SPY",
    '<a href="/demo/page/demo-harness">The harness</a>', "4 of 12 challengers",
    "see the AWS console", "https://docs.aws.amazon.com/console/latest/userguide/",
    "https://github.com/o/r/issues/1?a=1&amp;b=2",
])
def test_redaction_leaves_ordinary_text_alone(text):
    assert demo.DISABLED.redact(text) == text


#: Producer spellings the console's own encoders changed before redaction
#: saw them (#411 r3, r4): a backslash doubled by `str()` of a list or by
#: JSON, `\\u002f` escapes and a Go `\\u0026` tail.
ENCODED = (r"https:\/\/console.aws.amazon.com\/s3\/buckets\/private-bucket?prefix=secretprefix",
           r"https://console.aws.amazon.com/s3/buckets/b?region=us-east-1\u0026prefix=secretprefix/",
           r"https:\u002f\u002fconsole.aws.amazon.com\u002fs3\u002fbuckets\u002fprivate-bucket")
#: What must not reach an audience in any spelling: a fragment of each sample.
FRAGMENTS = ("example-bucket", "private-bucket", "secretprefix", "prefix=private",
             "region=us-east-1", "example-role", "123456789012", "210987654321",
             "ABCDEFGHIJKLMNOP", "abcdefghijklmnopqrstuvwxyz0123456789", "hunter2",
             "someone@example", "i-0123456789abcdef0", "10.20.30.40", "MIIEow",
             "BOT_TOKEN", "d-0000000000", "con\u00adsole")


def test_no_field_type_carries_a_hidden_value_into_a_served_demo_page():
    """Every value the model holds (a str, a list, a dict with the sample as a
    key and a value, a nested structure, an integer, the row's label and
    source) is redacted where it enters the demo view, before any formatter
    or encoder runs. The console's own encoders turned a list-valued field
    into its `str()` repr and a chart label into JSON first, which doubled a
    backslash and split the link for redaction (#411 r3, r4). Served through
    the real HTML and JSON routes, with every SECRETS row; `data-chart` must
    still parse."""
    samples = (*SECRETS.values(), *ENCODED)
    rows = tuple(_run(f"row:{n}", {"area": "crucible", "owner": "harness"},
                      {"s": {"value": v, "render": "value"},
                       "l": {"value": [v, n], "render": "value"},
                       "d": {"value": {"k": v, v: n}, "render": "value"},
                       "nested": {"value": {"a": [{"b": (v,)}]}, "render": "value"},
                       "acct": {"value": 210987654321, "render": "value"},
                       "n": {"value": n, "render": "value"}},
                      v, source=v)
                 for n, v in enumerate(samples))
    idx = Index()
    idx.add_result(AdapterResult(name="a", status=AdapterStatus.OK, entities=rows))
    idx.build_info = BuildInfo(built_at="2026-11-01T12:05:00Z")
    declared = pages.parse({"all": {
        "title": "All", "question": "Every type?", "sections": [
            {"type": "table", "title": "t", "select": {"facets": {"area": "crucible"}},
             "fields": ["s", "l", "d", "nested", "acct"], "limit": len(rows)},
            {"type": "chart", "title": "c", "select": {"facets": {"area": "crucible"}},
             "x": "s", "fields": ["n"], "limit": len(rows)}]}})
    pages.attach(idx, declared)
    demo.attach(idx, demo.parse({**DEMO, "pages": ["all"]}, page_ids={"all"}))
    server, base = _serve(idx)
    try:
        status, _, body = _get(base + "/demo/page/all")
        jstatus, _, jbody = _get(base + "/demo/page/all", accept="application/json")
    finally:
        server.shutdown()
        server.server_close()
    assert (status, jstatus) == (200, 200)
    (attr,) = re.findall(r'data-chart="([^"]*)"', body)
    chart = json.loads(html.unescape(attr))
    assert len(chart["labels"]) == len(samples)
    shown = {"html": html.unescape(body), "json": json.dumps(json.loads(jbody), ensure_ascii=False),
             "chart": json.dumps(chart, ensure_ascii=False)}
    for where, text in shown.items():
        for leak in FRAGMENTS:
            assert leak not in text, (where, leak)


#: The review's two markdown spellings (#411 r5): CommonMark drops a backslash
#: before punctuation, so the first rendered as a live console href and the
#: second's tail after the first `\_` reached the page.
MARKDOWN = (r"https://console\.aws\.amazon\.com/s3/buckets/example-bucket?prefix=secretprefix",
            r"https://console.aws.amazon.com/s3/buckets/acme\_private\_bucket?prefix=secretprefix",
            # `\&` dropped out of the token, so the tail after it leaked (#411 r6)
            r"https://console.aws.amazon.com/s3/buckets/b?region=us-east-1\&prefix=secretprefix",
            r"https:\&#x2F;\&#x2F;console.aws.amazon.com\&#x2F;s3\&#x2F;buckets\&#x2F;example-bucket")
MARKDOWN_FRAGMENTS = ("console.aws", "console\\.aws", "example-bucket", "private_bucket",
                      "private\\_bucket", "secretprefix")
#: For each canonicalisation layer, a console link spelled the way the
#: transformation that layer undoes would read it.
_LINK = "https://console.aws.amazon.com/s3/buckets/example-bucket?prefix=secretprefix"
SPELLED_FOR = {
    "json": _LINK.replace("/", r"\/").replace(".", r"\u002e"),
    "commonmark": _LINK.replace(".", r"\.").replace("/", r"\/").replace("?", r"\?"),
    "percent": urllib.parse.quote(_LINK, safe=""),
    "html": _LINK.replace(".", "&#46;").replace("/", "&#x2f;"),
    "canonical": _LINK.replace("console", "CON\u00adSOLE").replace(".com", "\uff0ecom"),
    "punycode": _LINK.replace("console", "xn--" + "\uff43\uff4f\uff4e\uff53\uff4f\uff4c\uff45".encode(
        "punycode").decode()),
}


def test_every_decoding_after_redaction_is_undone_by_a_layer_before_matching():
    """A transformation that runs after `DemoIndex` and decodes what
    redaction saw re-opens the link: CommonMark backslash escapes did (#411
    r5). Each listed transformation names a layer that exists, and each layer
    hides a link spelled for it, in its own spelling and after every
    downstream decoding."""
    passes = demo._ConsoleLinkPattern().layers()
    layers = {name for name, _ in passes}
    assert {v for v in demo.DOWNSTREAM_DECODINGS.values() if v} <= layers | {"canonical"}
    assert set(SPELLED_FOR) == layers | {"canonical"}
    for layer, text in SPELLED_FOR.items():
        shown = demo.DISABLED.redact(text)
        decoded = shown
        for _, decode in passes:
            decoded = decode(decoded)
        for leak in ("example-bucket", "secretprefix"):
            assert leak not in shown and leak not in decoded, (layer, shown)


def test_markdown_escapes_cannot_reopen_a_link_on_a_served_posts_page():
    """The review's two inputs through a real posts section, whose body is
    rendered as markdown after redaction, served as HTML and as JSON."""
    rows = tuple(_run(f"post:{n}", {"area": "crucible", "owner": "harness"},
                      {"body": {"value": text, "render": "text"}}, f"post {n}")
                 for n, text in enumerate(MARKDOWN))
    idx = Index()
    idx.add_result(AdapterResult(name="a", status=AdapterStatus.OK, entities=rows))
    idx.build_info = BuildInfo(built_at="2026-11-01T12:05:00Z")
    pages.attach(idx, pages.parse({"posts": {
        "title": "Posts", "question": "What was said?", "sections": [
            {"type": "posts", "title": "p", "select": {"facets": {"area": "crucible"}},
             "body": "body"}]}}))
    demo.attach(idx, demo.parse({**DEMO, "pages": ["posts"]}, page_ids={"posts"}))
    server, base = _serve(idx)
    try:
        status, _, body = _get(base + "/demo/page/posts")
        jstatus, _, jbody = _get(base + "/demo/page/posts", accept="application/json")
    finally:
        server.shutdown()
        server.server_close()
    assert (status, jstatus) == (200, 200)
    assert body.count("[cloud console link hidden]") == len(MARKDOWN)
    shown = {"html": html.unescape(body), "json": json.dumps(json.loads(jbody), ensure_ascii=False)}
    for where, text in shown.items():
        for leak in MARKDOWN_FRAGMENTS:
            assert leak not in text, (where, leak)


def test_the_cloudwatch_adapters_own_evidence_link_is_hidden_whole_on_a_served_page():
    """The adapter writes `query=~'AWS/Lambda*3a...`: the token ended at the
    apostrophe, so the function name showed on demo pages (#411 r7). RFC 3986
    allows `'` in a URL, so it no longer ends a token."""
    cloudwatch_metrics.reset_cache()
    result = cloudwatch_metrics.fetch(
        {"_name": "lambda-metrics", "region": "us-east-1", "namespace": "AWS/Lambda",
         "dimension": "FunctionName", "cadence_seconds": 900},
        enumerator=lambda ns, metric, dim: ["example-function"],
        reader=lambda queries, start, end: {q.query_id: [] for q in queries},
        clock=lambda: 0.0)
    cloudwatch_metrics.reset_cache()
    assert "'AWS/Lambda" in (result.entities[0].provenance.evidence or "")
    # A page selects rows by facet; the facet is the only thing added here.
    rows = tuple(dataclasses.replace(e, facets={"area": "functions"}) for e in result.entities)
    idx = Index()
    idx.add_result(dataclasses.replace(result, entities=rows))
    idx.build_info = BuildInfo(built_at="2026-11-01T12:05:00Z")
    pages.attach(idx, pages.parse({"lambdas": {
        "title": "Functions", "question": "What runs?", "sections": [
            {"type": "table", "title": "t", "select": {"facets": {"area": "functions"}}}]}}))
    demo.attach(idx, demo.parse({**DEMO, "pages": ["lambdas"]}, page_ids={"lambdas"}))
    server, base = _serve(idx)
    try:
        status, _, body = _get(base + "/demo/page/lambdas")
        jstatus, _, jbody = _get(base + "/demo/page/lambdas", accept="application/json")
    finally:
        server.shutdown()
        server.server_close()
    assert (status, jstatus) == (200, 200)
    assert "[cloud console link hidden]" in jbody
    for where, text in {"html": html.unescape(body), "json": jbody}.items():
        assert "FunctionName*3dexample-function" not in text, where


def test_a_measured_number_stays_a_number_and_two_keys_hidden_alike_stay_two():
    """A 12-digit metric became the account label, so its chart showed a gap;
    and two keys redacted to one label collapsed into one entry (#411 r5)."""
    d = demo.parse({"pages": ["demo-harness"]}, {"demo-harness"})
    out = demo.redacted({"spend": {"value": 210987654321, "render": "count", "unit": "USD"},
                         "account": {"value": 210987654321, "render": "value"},
                         "123456789012": "a", "210987654321": "b"}, d.redact)
    assert out["spend"] == {"value": 210987654321, "render": "count", "unit": "USD"}
    assert out["account"]["value"] == "[account id hidden]"
    assert out["[account id hidden]"] == "a" and out["[account id hidden] (2)"] == "b"


def test_bytes_are_redacted_as_text_and_reach_the_wire_as_text():
    """`redacted` did not walk bytes, so a bytes value carried a link past
    redaction, and the JSON wire raised on it (#411 r6)."""
    d = demo.parse({"pages": ["demo-harness"]}, {"demo-harness"})
    out = demo.redacted({"raw": b"see https://console.aws.amazon.com/s3/buckets/example-bucket \xff"},
                        d.redact)
    assert out == {"raw": "see [cloud console link hidden] \ufffd"}
    assert "example-bucket" not in render_json.dumps(out)


def test_a_view_read_follows_the_build_it_was_read_from():
    """The view cached each attribute it redacted, so a value the index
    replaced after the view was built stayed stale (#411 r5)."""
    idx = Index()
    idx.build_info = BuildInfo(built_at="2026-11-01T12:05:00Z")
    demo.attach(idx, demo.parse({**DEMO, "pages": ["demo-harness"]}, page_ids={"demo-harness"}))
    shown = demo.view(idx)
    assert shown.build_info.built_at == "2026-11-01T12:05:00Z"
    idx.build_info = BuildInfo(built_at="2026-11-02T12:05:00Z")
    assert shown.build_info.built_at == "2026-11-02T12:05:00Z"


def test_a_token_no_decoding_settles_is_hidden_under_a_neutral_label():
    # Still changing after the layer cap: not judged, so hidden, and not
    # claimed to be a console link (#411 r2).
    text = "https://example.com/?q=%" + "25" * 8 + "41"  # %41 nested 9 deep
    assert demo.DISABLED.redact(text) == "[encoded link hidden]"


def test_declared_patterns_add_to_the_builtin_classes():
    d = demo.parse({"redact": {"patterns": [r"ACME-\d+"]}})
    assert d.redact("ACME-42 and 123456789012") == "[hidden] and [account id hidden]"


# ------------------------------------------------------------- declaration --

@pytest.mark.parametrize("raw, message", [
    ("yes", "must be a mapping"),
    ({"enabled": "true", "pages": ["demo-harness"]}, "`enabled` must be true or false"),
    ({"enabled": True}, "at least one page"),
    ({"pages": ["no-such-*"]}, "matches no declared page"),
    ({"hide": {"facet": {"pane": ["cost"]}}}, "hide.{facet}: unknown key(s)"),
    ({"hidden": {}}, "demo.{hidden}: unknown key(s)"),
    ({"redact": {"patterns": ["("]}}, "is not a regex"),
    ({"hide": {"facets": {"pane": "cost"}}}, "must be a list"),
    ({"title": ""}, "`title` must be non-empty"),
    ({"links": {"external": []}}, "must name at least one pattern"),
    ({"links": {"external": ["("]}}, "is not a regex"),
    ({"links": {"internal": ["x"]}}, "links.{internal}: unknown key(s)"),
    ({"links": "x"}, "`links` must be a mapping"),
])
def test_a_bad_declaration_fails_the_build_by_name(raw, message):
    with pytest.raises(demo.DemoConfigError, match=re.escape(message)):
        demo.parse(raw, page_ids={"demo-harness"})


def test_a_text_section_needs_a_body_and_takes_no_empty():
    with pytest.raises(pages.PagesConfigError, match="`body` must be non-empty"):
        pages.parse({"p": {"title": "P", "question": "Q?",
                           "sections": [{"type": "text", "body": "  "}]}})
    with pytest.raises(pages.PagesConfigError, match="`empty` is for selector sections"):
        pages.parse({"p": {"title": "P", "question": "Q?",
                           "sections": [{"type": "text", "body": "x", "empty": "none"}]}})


def test_operator_page_renders_text_sections_too():
    idx = _index()
    out = render_html.page_page(idx, "demo-next")
    assert "Paper weeks before real capital." in out


# ------------------------------------- Codex review 2026-11-03 (0afbd50e) --

def test_a_relative_link_cannot_escape_the_demo():
    d = demo.parse({"pages": ["demo-harness"]}, {"demo-harness"})
    out = demo.finish('<p><a href="../../run">All runs</a> and '
                      '<a href="run">here</a></p>', d)
    assert "href" not in out
    assert out.count('class="demo-unlinked"') == 2


def test_external_and_declared_links_are_kept():
    d = demo.parse({"pages": ["demo-harness"]}, {"demo-harness"})
    out = demo.finish('<a href="https://nousergon.ai/x">site</a> '
                      '<a href="#top">top</a> <a href="/page/demo-harness">h</a> '
                      '<a href="//evil.example/run">x</a>', d)
    assert 'href="https://nousergon.ai/x"' in out
    assert 'href="#top"' in out
    assert f'href="{demo.PREFIX}/page/demo-harness"' in out
    assert 'href="//' not in out


@pytest.mark.parametrize("url", [
    "https://github.com/example-org/public/../private",
    "https://github.com/example-org/public/%2e%2e/private",
    "https://github.com/example-org/public/%2E%2e/private",
    "https://github.com/example-org/public/%252e%252e/private",
    "https://github.com/example-org/public\\..\\private",
    "https://github.com/example-org/public/./../private",
])
def test_a_dot_segment_cannot_walk_out_of_the_external_allowlist(url):
    """I13239 (codex b86dcdc622a85e14): the pattern matched the RAW url, which
    the browser resolves before navigating."""
    d = demo.parse({"pages": ["demo-harness"],
                    "links": {"external": [r"https://github\.com/example-org/public(/|$)"]}},
                   {"demo-harness"})
    assert d.external_allowed("https://github.com/example-org/public/issues/1")
    assert not d.external_allowed(url)


def test_a_numeric_account_id_is_redacted_in_json():
    d = demo.parse({"pages": ["demo-harness"]}, {"demo-harness"})
    out = demo.redacted({"account": 210987654321, "count": 4, "ok": True}, d.redact)
    assert out["account"] == "[account id hidden]"
    assert out["count"] == 4 and out["ok"] is True


def test_email_redaction_matches_the_regex_it_replaced():
    # The linear matcher must hide exactly what the old pattern hid,
    # including a second address that starts right after the first ends.
    import re
    old = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
    new = dict(demo.BUILTIN_REDACTIONS)["e-mail"]
    for text in ("someone@example.org", "a@b.com.x%y@c.org", "x@@y.co", "@a.bc",
                 "q.@w.er.ty@u.io z", "mail a.b+c@d-e.f.gh, then x@y", "no at sign"):
        assert new.sub("[e-mail hidden]", text) == old.sub("[e-mail hidden]", text), text


def test_redaction_and_link_scan_are_linear_on_hostile_bodies():
    # CodeQL py/polynomial-redos: a long run of letters with no `@` made the
    # e-mail regex quadratic (60 KB took ~6 s); repeated unclosed `<a ` made
    # the anchor scan quadratic. Both are linear now; the bound is generous.
    import time
    d = demo.DISABLED
    for body in ("a" * 300_000, "<a " * 100_000 + ">", "a@" * 150_000):
        started = time.monotonic()
        demo.finish(body, d)
        assert time.monotonic() - started < 3.0


def test_a_hidden_field_named_in_a_tiles_also_list_is_removed_by_name():
    # alpha-engine-config-I12783: `also:` names further fields; a hidden one
    # must not print even its name in the demo view.
    from console.demo import Demo

    demo = Demo(hide_fields=frozenset({"secret"}))
    page = {"sections": [{"type": "tiles", "tiles": [
        {"label": "x", "field": "mtd", "also": [
            {"field": "secret", "label": "secret", "text": "1", "unit": None},
            {"field": "vs_spy_pct", "label": "vs SPY", "text": "2", "unit": "%"}]}]}]}
    tiles = demo.page_doc(page)["sections"][0]["tiles"]
    assert [a["field"] for a in tiles[0]["also"]] == ["vs_spy_pct"]


# ------------------------------------------ links.external (I13023 polish) --

def test_undeclared_external_links_stay_links():
    d = demo.parse({"pages": ["demo-harness"]}, {"demo-harness"})
    assert d.external_links is None
    out = demo.finish('<a href="https://github.com/acme/private/issues/1">x</a>', d)
    assert 'href="https://github.com/acme/private/issues/1"' in out


def test_declared_external_links_keep_only_matches_in_html():
    d = demo.parse({"pages": ["demo-harness"],
                    "links": {"external": [r"https://github\.com/acme/public([/#?]|$)"]}},
                   {"demo-harness"})
    out = demo.finish('<a href="https://github.com/acme/public#readme">pub</a> '
                      '<a href="https://github.com/acme/public-ish/x">near</a> '
                      '<a href="https://github.com/acme/private/issues/1">priv</a> '
                      '<a href="#top">top</a> <a href="/page/demo-harness">h</a>', d)
    assert 'href="https://github.com/acme/public#readme"' in out
    assert 'href="https://github.com/acme/public-ish' not in out
    assert 'href="https://github.com/acme/private' not in out
    assert out.count('class="demo-unlinked"') == 2
    assert 'href="#top"' in out and f'href="{demo.PREFIX}/page/demo-harness"' in out


def test_declared_external_links_null_the_json_url():
    d = demo.parse({"pages": ["demo-harness"],
                    "links": {"external": [r"https://example\.org/"]}}, {"demo-harness"})
    out = demo._scrub({"links": [{"title": "a", "url": "https://example.org/x"},
                                 {"title": "b", "url": "https://elsewhere.example/x"},
                                 {"title": "c", "url": "#anchor"}]}, d)
    assert [link["url"] for link in out["links"]] == ["https://example.org/x", None, "#anchor"]


def test_a_grid_section_survives_the_demo_view():
    # alpha-engine-config-I14579: a grid's rows carry `cells`, not `fields`,
    # and its `columns` are days; the table branch raised KeyError and the
    # order book's demo view answered with an empty reply.
    from console.demo import Demo

    grid = {"type": "grid", "x": "trading_day", "y": "ticker",
            "field": "target_weight_pct", "columns": ["2026-11-24", "2026-11-25"],
            "rows": [{"label": "AAA", "cells": [{"value": 1.0, "url": None},
                                                {"value": 2.0, "url": None}]}]}
    out = Demo(hide_fields=frozenset({"secret"})).page_doc({"sections": [grid]})
    assert out["sections"] == [grid]
    hidden = Demo(hide_fields=frozenset({"target_weight_pct"}))
    assert hidden.page_doc({"sections": [grid]})["sections"] == []
