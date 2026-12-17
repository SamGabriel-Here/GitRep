import asyncio
import base64
import functools

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main
from app.github import client
from app.github.client import GitHubError


def response(status, headers=None):
    return httpx.Response(status, headers=headers or {}, request=httpx.Request("GET", "https://api.github.com/x"))


def test_a_404_is_a_genuine_absence():
    assert client._is_rate_limited(response(404)) is False


def test_a_403_with_requests_left_is_a_permission_problem_not_a_limit():
    assert client._is_rate_limited(response(403, {"X-RateLimit-Remaining": "17"})) is False


@pytest.mark.parametrize("status", [403, 429])
def test_an_exhausted_limit_is_recognised(status):
    assert client._is_rate_limited(response(status, {"X-RateLimit-Remaining": "0"})) is True


def test_the_limit_error_says_when_to_come_back():
    import time

    res = response(429, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time()) + 600)})
    error = client._rate_limit_error(res)
    assert error.status_code == 429
    assert "rate limit" in error.detail.lower()
    assert "minute" in error.detail


def _side_files_returning(monkeypatch, res):
    """Run _fetch_side_files with every GitHub call answered by `res`.

    Driven through asyncio.run rather than an async test so the suite needs no
    pytest plugin beyond pytest itself.
    """

    async def fake_get(_client, _path):
        return res

    monkeypatch.setattr(client, "_get", fake_get)
    return asyncio.run(client._fetch_side_files(None, "owner", "repo"))


def test_running_out_mid_fetch_raises_instead_of_reporting_no_readme(monkeypatch):
    """The bug this guards: a 429 on the README read as "no README", so a
    well-documented repo scored as undocumented and the report came back
    confidently wrong rather than honestly missing."""
    with pytest.raises(GitHubError) as caught:
        _side_files_returning(monkeypatch, response(429, {"X-RateLimit-Remaining": "0"}))
    assert caught.value.status_code == 429


def test_an_ordinary_missing_readme_still_degrades_quietly(monkeypatch):
    readme, root, workflows = _side_files_returning(monkeypatch, response(404))
    assert readme is None
    assert root == set()
    assert workflows is False


README, ROOT, WORKFLOWS = "/readme", "/contents", "/contents/.github/workflows"

SECONDARY_LIMIT = {
    "message": "You have exceeded a secondary rate limit. Please wait a few minutes before you try again.",
    "documentation_url": "https://docs.github.com/rest/overview/rate-limits-for-the-rest-api",
}


def _timeout(request):
    raise httpx.ReadTimeout("too slow", request=request)


def _secondary_limit(_request):
    # Requests are left in the hourly budget, so the headers look healthy.
    return httpx.Response(403, headers={"X-RateLimit-Remaining": "4900"}, json=SECONDARY_LIMIT)


def _status(code):
    return lambda _request: httpx.Response(code)


@pytest.fixture
def github(monkeypatch):
    """A fake GitHub behind the real client: one well-kept repo, owner/repo.

    Put a handler in the returned dict to break one endpoint.
    """
    repo = {
        "name": "repo",
        "full_name": "owner/repo",
        "owner": {"login": "owner"},
        "html_url": "https://github.com/owner/repo",
    }
    text = base64.b64encode(b"# Title\n\nSome words.").decode()
    routes = {
        "/repos/owner/repo": lambda _r: httpx.Response(200, json=repo),
        "/users/owner": lambda _r: httpx.Response(200, json={"login": "owner"}),
        "/users/owner/repos": lambda _r: httpx.Response(200, json=[repo]),
        README: lambda _r: httpx.Response(200, json={"content": text}),
        ROOT: lambda _r: httpx.Response(200, json=[{"name": "tests"}]),
        WORKFLOWS: lambda _r: httpx.Response(200, json=[{"name": "ci.yml"}]),
    }

    def handle(request):
        path = request.url.path
        return routes[path if path in routes else path.removeprefix("/repos/owner/repo")](request)

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, "AsyncClient", functools.partial(httpx.AsyncClient, transport=transport))
    monkeypatch.setattr(client, "_cache", {})
    return routes


def _analyse(target):
    return TestClient(main.app).post("/api/analyze", json={"github_url": target})


@pytest.mark.parametrize("endpoint", [README, ROOT, WORKFLOWS])
@pytest.mark.parametrize(
    "failure, status, says",
    [(_timeout, 504, "too long"), (_status(500), 502, "HTTP 500"), (_secondary_limit, 429, "rate limit")],
    ids=["timeout", "500", "secondary-limit"],
)
def test_a_failed_read_is_an_error_not_a_low_score(github, endpoint, failure, status, says):
    healthy = github[endpoint]
    github[endpoint] = failure
    res = _analyse("owner/repo")
    assert res.status_code == status
    assert says in res.json()["detail"]

    # Nothing from the failed attempt may be cached: GitHub recovers, so do we.
    github[endpoint] = healthy
    report = _analyse("owner/repo").json()
    assert report["readme"]["present"] is True
    assert report["repo"]["has_tests"] is True
    assert report["repo"]["has_workflows"] is True


def test_a_real_404_still_means_the_file_is_not_there(github):
    github.update({README: _status(404), ROOT: _status(404), WORKFLOWS: _status(404)})
    res = _analyse("owner/repo")
    assert res.status_code == 200
    assert res.json()["readme"]["present"] is False
    assert res.json()["repo"]["has_workflows"] is False
    assert _analyse("owner").json()["degraded"] == 0


@pytest.mark.parametrize("endpoint", [README, ROOT, WORKFLOWS])
@pytest.mark.parametrize("failure", [_timeout, _status(500)], ids=["timeout", "500"])
def test_a_profile_counts_a_repo_it_could_not_read_in_full(github, endpoint, failure):
    github[endpoint] = failure
    report = _analyse("owner").json()
    assert report["analysed"] == 1
    assert report["degraded"] == 1


def test_a_profile_keeps_what_it_could_read(github):
    """Losing the workflow listing must not throw away a README that arrived."""
    github[WORKFLOWS] = _status(500)
    [graded] = asyncio.run(client.fetch_profile("owner")).repos
    assert graded.readme.startswith("# Title")
    assert graded.repo["has_tests"] is True


def test_a_profile_stops_on_a_secondary_limit(github):
    github[README] = _secondary_limit
    assert _analyse("owner").status_code == 429


def test_a_secondary_limit_waits_for_retry_after_not_the_hourly_reset():
    headers = {"X-RateLimit-Remaining": "4900", "X-RateLimit-Reset": "99999999999", "Retry-After": "120"}
    res = response(403, headers)
    assert client._is_rate_limited(res) is True
    assert "about 2 minutes" in client._rate_limit_error(res).detail
