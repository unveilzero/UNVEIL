"""Auth middleware must evaluate the same path that Starlette routes."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import textwrap

import pytest

from core.middleware import (
    get_application_route_path,
    path_is_route_or_child,
    with_asgi_root_path,
)


ROOT = Path(__file__).resolve().parents[1]


def _login_page():
    return (ROOT / "static/login.html").read_text(encoding="utf-8")


def test_login_page_uses_mount_aware_urls():
    html = _login_page()

    # The base is the page address without its last segment.
    assert "const appBasePath = window.location.pathname.replace(/\\/+login$/, '');" in html
    assert "const appUrl = (path) => appBasePath + path;" in html
    assert set(re.findall(r"appUrl\('([^']*)'\)", html)) == {
        "/api/auth/status",
        "/api/auth/login",
        # Read after the login, for the first load of the app.
        "/api/sessions",
        "/api/auth/features",
        "/api/auth/settings",
        "/",
    }
    # Each request and each change of address goes through appUrl.
    assert html.count("/api/") == html.count("appUrl('/api/")
    assert html.count("location.replace(") == html.count("window.location.replace(appUrl('/'))") > 0
    for other_navigation in ("location.href", "location.assign(", "location ="):
        assert other_navigation not in html


def test_login_page_loads_no_other_file():
    html = _login_page()

    for forbidden in ("/static", "'static", '"static', 'rel="manifest"', "import(", "import ", "@import", "url("):
        assert forbidden not in html, forbidden
    loaded = re.findall(r"""\b(?:src|href|srcset|action|poster|data)\s*=\s*["']([^"']*)""", html)
    assert len(loaded) == 1 and loaded[0].startswith("data:image/svg+xml,")


@pytest.mark.parametrize(
    ("root_path", "path", "expected"),
    [
        ("", "/api/models", "/api/models"),
        ("/odysseus", "/odysseus/api/models", "/api/models"),
        ("/odysseus/", "/odysseus//api/models", "/api/models"),
        ("/", "//api/models", "/api/models"),
        ("/odysseus", "/odyssey/api/models", "/odyssey/api/models"),
        ("/app", "/application/api/models", "/application/api/models"),
        ("/odysseus", "/odysseus", ""),
    ],
)
def test_application_route_path_matches_starlette_semantics(
    root_path,
    path,
    expected,
):
    assert get_application_route_path({
        "root_path": root_path,
        "path": path,
    }) == expected


@pytest.mark.parametrize(
    ("root_path", "expected"),
    [
        ("", "/login"),
        ("/odysseus", "/odysseus/login"),
        ("/odysseus/", "/odysseus/login"),
        ("/", "/login"),
    ],
)
def test_client_redirect_path_includes_asgi_root_path(root_path, expected):
    assert with_asgi_root_path({"root_path": root_path}, "/login") == expected


def test_route_prefix_matching_is_segment_aware():
    assert path_is_route_or_child("/assets", "/assets") is True
    assert path_is_route_or_child("/assets/app.js", "/assets") is True
    assert path_is_route_or_child("/assets-v2/app.js", "/assets") is False


def test_real_auth_middleware_uses_application_relative_path(tmp_path):
    env = os.environ.copy()
    env.update({
        "AUTH_ENABLED": "true",
        "CHROMADB_CONNECT_TIMEOUT": "0.01",
        "CHROMADB_HOST": "127.0.0.1",
        "CHROMADB_PORT": "9",
        "DATABASE_URL": f"sqlite:///{tmp_path / 'app.db'}",
        "LOCALHOST_BYPASS": "false",
        "ODYSSEUS_DATA_DIR": str(tmp_path),
        "ODYSSEUS_DISABLE_MCP": "1",
        "OPENAI_API_KEY": "",
        "PYTHONPATH": str(ROOT),
        "PYTHON_DOTENV_DISABLED": "1",
    })
    probe = textwrap.dedent(
        """
        import asyncio
        import json

        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route

        import app as app_module


        class _AuthManager:
            def __init__(self, configured):
                self.is_configured = configured

            @staticmethod
            def validate_token(_token):
                return False

            @staticmethod
            def get_username_for_token(_token):
                return None


        def _scope(method, root_path, route_path, downstream):
            full_path = root_path + route_path
            return {
                "type": "http",
                "http_version": "1.1",
                "method": method,
                "scheme": "http",
                "path": full_path,
                "raw_path": full_path.encode(),
                "root_path": root_path,
                "query_string": b"",
                "headers": [],
                "client": ("192.0.2.10", 4321),
                "server": ("testserver", 80),
                "app": downstream,
            }


        async def _case(root_path, route_path, *, method="GET", configured=True):
            manager = _AuthManager(configured)
            app_module.auth_manager = manager
            calls = []

            async def endpoint(request):
                calls.append(request)
                return JSONResponse({"reached": True})

            downstream = Starlette(routes=[Route(route_path, endpoint, methods=[method])])
            downstream.state.auth_manager = manager
            middleware = app_module.AuthMiddleware(downstream)
            scope = _scope(method, root_path, route_path, downstream)
            sent = []
            request_sent = False

            async def receive():
                nonlocal request_sent
                if request_sent:
                    return {"type": "http.disconnect"}
                request_sent = True
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                sent.append(message)

            await middleware(scope, receive, send)
            response_start = next(m for m in sent if m["type"] == "http.response.start")
            headers = {k.decode().lower(): v.decode() for k, v in response_start["headers"]}
            return {
                "status": response_start["status"],
                "location": headers.get("location"),
                "body": b"".join(m.get("body", b"") for m in sent).decode(),
                "called": len(calls),
            }


        async def main():
            print("RESULT=" + json.dumps({
                "login_page": await _case("/odysseus", "/login"),
                "login": await _case("/odysseus", "/api/auth/login", method="POST"),
                "status": await _case("/odysseus", "/api/auth/status"),
                "mounted_api": await _case("/odysseus", "/api/models"),
                "default_api": await _case("", "/api/models"),
                "no_accounts": await _case("/odysseus", "/api/models", configured=False),
                "setup": await _case("/odysseus", "/api/auth/setup", method="POST", configured=False),
                "task_link": await _case(
                    "/odysseus", "/api/tasks/task-1/webhook/secret-token", method="POST",
                ),
                "static_child": await _case("/odysseus", "/static/app.js"),
                "static_lookalike": await _case("/odysseus", "/static-v2/app.js"),
                "mounted_browser": await _case("/odysseus", "/notes"),
                "mounted_browser_post": await _case("/odysseus", "/notes", method="POST"),
            }, sort_keys=True))


        asyncio.run(main())
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    result_line = next(
        (line for line in result.stdout.splitlines() if line.startswith("RESULT=")),
        None,
    )
    assert result_line is not None, result.stdout
    payload = json.loads(result_line.removeprefix("RESULT="))

    for name in ("login_page", "login", "status"):
        assert payload.pop(name) == {
            "status": 200,
            "location": None,
            "body": '{"reached":true}',
            "called": 1,
        }, name
    for name in ("static_lookalike", "mounted_browser"):
        assert payload.pop(name) == {
            "status": 302,
            "location": "/odysseus/login",
            "body": "",
            "called": 0,
        }, name
    # All that remains is refused with the same empty answer.
    assert set(payload) == {
        "mounted_api", "default_api", "no_accounts", "setup",
        "task_link", "static_child", "mounted_browser_post",
    }
    for name, answer in payload.items():
        assert answer == {"status": 401, "location": None, "body": "", "called": 0}, name
