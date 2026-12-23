"""Which requests are a CORS preflight.

A preflight carries no login by design. AuthMiddleware is the outermost
middleware, so it lets CORSMiddleware answer a genuine preflight and passes on
the status and headers. `is_cors_preflight` decides what is genuine. The answer
of the whole app is checked in test_open_requests.py.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from core.middleware import is_cors_preflight

PREFLIGHT = {"origin": "http://localhost", "access-control-request-method": "POST"}


def test_genuine_preflight_is_detected():
    assert is_cors_preflight("OPTIONS", PREFLIGHT) is True


@pytest.mark.parametrize("missing", ["origin", "access-control-request-method"])
def test_options_without_both_headers_needs_a_login(missing):
    headers = {name: value for name, value in PREFLIGHT.items() if name != missing}
    assert is_cors_preflight("OPTIONS", headers) is False


def test_real_methods_are_never_preflight():
    for method in ("GET", "POST", "PUT", "DELETE", "PATCH"):
        assert is_cors_preflight(method, PREFLIGHT) is False
