"""A fixed path must not be hidden by a parameter route registered before it.

Starlette serves the first route that matches, so `/things/{id}` registered
ahead of `/things/all` answers requests meant for `/things/all`.
"""
from fastapi.routing import APIRoute
from starlette.routing import Match

from main import app


def test_no_fixed_path_is_hidden_by_an_earlier_route():
    hidden = []
    routes = [r for r in app.routes if isinstance(r, APIRoute)]
    for route in routes:
        if "{" in route.path:
            continue
        for method in route.methods:
            scope = {"type": "http", "method": method, "path": route.path, "root_path": "", "headers": []}
            first = next(r for r in routes if r.matches(scope)[0] is Match.FULL)
            if first is not route:
                hidden.append(f"{method} {route.path} is answered by {first.path}")

    assert hidden == []
