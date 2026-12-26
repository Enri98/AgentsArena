"""Every HTTP endpoint the server serves is in docs/NETWORK_PROTOCOL.md §4."""

from __future__ import annotations

from pathlib import Path

from fastapi.routing import APIRoute

from arena.server.app import create_app

DOC = Path(__file__).resolve().parents[3] / "docs" / "NETWORK_PROTOCOL.md"


def test_every_http_route_is_in_the_endpoint_table() -> None:
    table = DOC.read_text(encoding="utf-8").split("## 4. Endpoints", 1)[1].split("### 4.1", 1)[0]
    missing = []
    for route in create_app().routes:
        if not isinstance(route, APIRoute):
            continue  # FastAPI's /docs, /redoc and /openapi.json
        for method in sorted(route.methods - {"HEAD"}):
            if f"`{method} {route.path}`" not in table:
                missing.append(f"{method} {route.path}")
    assert missing == []
