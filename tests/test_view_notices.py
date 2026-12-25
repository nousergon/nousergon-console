"""Declared notices (`notices:`): a view whose source stops says so at its top.

The failure this guards: a page whose source was archived keeps rendering its
last figures in normal styling, and a reader takes a frozen page for a current
one.
"""
from __future__ import annotations

import json
import threading
import urllib.request

from console.index import notices, pages
from console.index.graph import Index
from console.model.envelope import AdapterResult, AdapterStatus
from console.server.app import serve

STOPS = "This page stops updating on 1 January, when its source is archived. Its replacement: none."
PAGE = {"incidents": {"title": "Incidents", "question": "Which incidents are open?",
                      "sections": [{"type": "text", "title": "About", "body": "Open incidents."}]}}


def _get(url: str) -> str:
    with urllib.request.urlopen(url) as resp:
        return resp.read().decode("utf-8")


def test_a_page_listed_as_stopping_renders_its_notice() -> None:
    idx = Index()
    idx.add_result(AdapterResult(name="f", status=AdapterStatus.OK))
    declared = pages.parse(PAGE)
    pages.attach(idx, declared)
    notices.attach(idx, notices.parse({"/page/incidents": STOPS}, {p.id for p in declared}))
    idx.finalize()
    server = serve(idx, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        html = _get(base + "/page/incidents")
        assert f'<p class="view-notice" role="note">{STOPS}</p>' in html
        assert html.index("view-notice") < html.index("<h1>Incidents</h1>")
        assert json.loads(_get(base + "/page/incidents.json"))["notice"] == STOPS
        # Every spelling the router resolves to the same view carries its notice.
        assert "view-notice" in _get(base + "/page/incidents/")
        assert "view-notice" in _get(base + "//page//incidents")
        assert json.loads(_get(base + "/page/incidents/.json"))["notice"] == STOPS
        assert "view-notice" not in _get(base + "/dashboards")
    finally:
        server.shutdown()
        server.server_close()


def test_a_notice_key_that_would_show_nowhere_fails_the_build() -> None:
    for key in ("/action", "/actions/", "/page/missing"):
        try:
            notices.parse({key: STOPS}, {"incidents"})
        except notices.NoticesConfigError:
            continue
        raise AssertionError(f"{key} was accepted")
