"""Declared notices — "can I still trust what this view shows?"

A view whose source has stopped, or will stop on a known date, still renders
its last figures in normal styling: the console cannot tell a source that was
retired from one that is merely slow until its cadence has run out. A notice
is one plain sentence a deployment declares for a view, shown at the top of
that view (HTML) and carried as `notice` in its JSON, so nobody reads a frozen
page as current.

**One table, keyed by the view's canonical URL path** (`/`, `/actions`,
`/page/<id>`), so built-in views and declared pages are covered alike and the
notices for a deployment live in one place. A request is looked up by the
same canonical spelling the router resolves it by, so `/actions/` and
`/page/x/.json` carry the notice of `/actions` and `/page/x`. A key that is
not canonical, names no route, or names an undeclared page fails the build by
name: a typo must not look like a view with nothing to say.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from ..config_dir import entries
from ..refusal import refused

_ATTR = "_console_notices"
PAGE_PREFIX = "/page/"


class NoticesConfigError(ValueError):
    """A `notices:` declaration this build cannot honour."""


def parse(raw: Any, page_ids: set[str]) -> dict[str, str]:  # pyright: ignore[reportExplicitAny] - raw YAML
    """Validate and freeze the `notices:` block: a mapping of URL path to one
    sentence. ``page_ids`` is the set of declared page ids."""
    from ..server import router  # the router owns which paths are views

    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise refused(NoticesConfigError, "notices", "must be a mapping of URL path to text", raw)
    out: dict[str, str] = {}
    for path, text in entries(cast("Mapping[object, object]", raw)):
        where = f"notices {path!r}"
        if not path.startswith("/"):
            raise refused(NoticesConfigError, where, "a key is a URL path starting with /")
        if path != router.canonical(path):
            raise refused(NoticesConfigError, where, "must be written as the path the view resolves to", router.canonical(path))
        try:
            router.resolve(path)
        except router.UnknownRoute:
            raise refused(NoticesConfigError, where, "names no view the console serves") from None
        if path.startswith(PAGE_PREFIX) and path[len(PAGE_PREFIX):] not in page_ids:
            raise refused(NoticesConfigError, where, "names a page the `pages:` block does not declare")
        if not isinstance(text, str) or not text.strip():
            raise refused(NoticesConfigError, where, "must be a non-empty sentence", text)
        out[path] = " ".join(text.split())
    return out


def attach(index: Any, notices: dict[str, str]) -> None:  # pyright: ignore[reportExplicitAny]
    setattr(index, _ATTR, notices)


def for_path(index: Any, path: str) -> str | None:  # pyright: ignore[reportExplicitAny]
    """The notice declared for the view ``path`` resolves to, or None."""
    from ..server import router

    return cast("dict[str, str]", getattr(index, _ATTR, {})).get(router.canonical(path))
