"""The Rootly API operations this server may call: those in the bundled public spec.

The bundled spec is the published one (``make fetch-spec``), so a request that
matches no operation in it is not part of the public API and is refused before
it leaves the server, whichever tool built it.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

_SPEC_PATH = Path(__file__).parent / "data" / "swagger.json"
_METHODS = frozenset({"get", "post", "put", "patch", "delete"})


@lru_cache(maxsize=1)
def _operations() -> dict[str, tuple[re.Pattern[str], ...]]:
    spec = json.loads(_SPEC_PATH.read_text())
    patterns: dict[str, list[re.Pattern[str]]] = {}
    for path, item in spec.get("paths", {}).items():
        regex = re.compile(
            "^" + re.sub(r"\\\{[^/]+?\\\}", "[^/]+", re.escape(path.rstrip("/"))) + "/?$"
        )
        for method in item:
            if method in _METHODS:
                patterns.setdefault(method.upper(), []).append(regex)
    return {method: tuple(regexes) for method, regexes in patterns.items()}


def is_public(method: str, url: object, base_path: str = "") -> bool:
    path = urlsplit(str(url)).path or "/"
    base_path = base_path.rstrip("/")
    if base_path and path.startswith(base_path + "/"):
        path = path[len(base_path) :]
    method = method.upper()
    if method == "HEAD":
        method = "GET"
    return any(regex.match(path) for regex in _operations().get(method, ()))
