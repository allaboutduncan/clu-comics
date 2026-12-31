"""Every plain ``requests`` call names CLU in its User-Agent.

NZBGeek's Cloudflare rule started refusing ``python-requests/x``, the agent
``requests`` sends when a caller sets none. Indexer tests, searches and NZB
fetches all failed until they sent ``CLU/<version>``. Any other host can add
the same rule, so the default agent must not come back anywhere.
"""

import ast
import os

import pytest

from core.version import CLU_USER_AGENT

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SKIP_DIRS = {
    ".claude", ".git", ".pytest_cache", ".venv", "__pycache__", "build",
    "dist", "node_modules", "tests", "venv",
}

VERBS = {"get", "post", "put", "patch", "delete", "head", "options", "request"}

# Modules whose requests carry another agent on purpose, or none that matters.
EXEMPT = {
    # The download engine: a browser agent, bound to its Cloudflare clearance.
    "api.py",
    # Loopback / LAN calls to the solver itself.
    "core/flaresolverr.py",
    "core/flaresolverr_supervisor.py",
    # The shared provider session; each provider passes its own headers.
    "core/http_client.py",
    # The one hand-built request copies mokkari's headers, which name CLU.
    "models/metron.py",
}


def _python_files():
    for dirpath, dirnames, filenames in os.walk(PROJECT_ROOT):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if name.endswith(".py"):
                yield os.path.join(dirpath, name)


def _requests_aliases(tree):
    return {
        alias.asname or alias.name
        for node in ast.walk(tree) if isinstance(node, ast.Import)
        for alias in node.names if alias.name == "requests"
    }


def _names_clu(node):
    return any(
        isinstance(n, ast.Name) and n.id == "CLU_USER_AGENT" for n in ast.walk(node)
    )


def anonymous_calls(source):
    """Line numbers of ``requests`` calls that do not send CLU_USER_AGENT."""
    tree = ast.parse(source)
    aliases = _requests_aliases(tree)
    if not aliases:
        return []
    found = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in aliases):
            continue
        if node.func.attr in VERBS:
            headers = [k.value for k in node.keywords if k.arg == "headers"]
            if not headers or not _names_clu(headers[0]):
                found.append(node.lineno)
        elif node.func.attr == "Session" and not _names_clu(tree):
            found.append(node.lineno)
    return sorted(found)


def test_no_request_goes_out_as_python_requests():
    offenders = []
    for path in _python_files():
        rel = os.path.relpath(path, PROJECT_ROOT).replace(os.sep, "/")
        if rel in EXEMPT:
            continue
        with open(path, encoding="utf-8") as fh:
            offenders += [f"{rel}:{line}" for line in anonymous_calls(fh.read())]
    assert not offenders, (
        "These send requests' default User-Agent; pass "
        'headers={"User-Agent": CLU_USER_AGENT} (core.version): '
        + ", ".join(sorted(offenders))
    )


@pytest.mark.parametrize("source, expected", [
    ("import requests\nrequests.get(u)", [2]),
    ("import requests as r\nr.post(u, headers={'Accept': 'x'})", [2]),
    ("import requests\nrequests.Session()", [2]),
    ("import requests\nrequests.get(u, headers={'User-Agent': CLU_USER_AGENT})", []),
])
def test_the_check_sees_an_anonymous_call(source, expected):
    assert anonymous_calls(source) == expected


def test_media_server_sessions_name_clu():
    from models.kavita import KavitaClient
    from models.komga import KomgaClient

    assert KavitaClient("http://k", "key").session.headers["User-Agent"] == CLU_USER_AGENT
    assert KomgaClient("http://k", "u", "p").session.headers["User-Agent"] == CLU_USER_AGENT
