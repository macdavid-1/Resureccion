"""Two-user contract + AI-crawler wall.

- The owner (row 1) signs in with the configured credentials.
- "User 1" (row 2) has no password until their FIRST sign-in with that exact
  username, and that typed password becomes the account's password.
- User 1 can only ever reach their own runs; the owner sees both accounts and
  can monitor User 1's runs (prompt/mode, spend, reports).
- AI crawlers always get an error; a human browser never does.
"""
from __future__ import annotations

from fastapi.testclient import TestClient


def _login(client: TestClient, username: str, password: str):
    return client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )


def _token(client: TestClient, username: str, password: str) -> str:
    res = _login(client, username, password)
    assert res.status_code == 200, res.text
    return res.json()["token"]


def _headers(token: str) -> dict[str, str]:
    return {"X-Auth-Token": token}


def test_owner_and_user1_me_roles(client: TestClient) -> None:
    owner = _token(client, "owner", "hunter2")
    body = client.get("/api/auth/me", headers=_headers(owner)).json()
    assert body == {"username": "owner", "role": "owner", "user_id": 1}


def test_user1_first_login_claims_the_password(client: TestClient) -> None:
    first = _login(client, "User 1", "first-secret")
    assert first.status_code == 200, first.text
    token = first.json()["token"]
    me = client.get("/api/auth/me", headers=_headers(token)).json()
    assert me["username"] == "User 1"
    assert me["role"] == "user"
    assert me["user_id"] == 2

    # The typed password became the account password.
    assert _login(client, "User 1", "first-secret").status_code == 200
    assert _login(client, "User 1", "another-secret").status_code == 401


def test_user1_never_reaches_owner_surfaces_or_runs(client: TestClient) -> None:
    owner = _token(client, "owner", "hunter2")
    owner_session = client.post(
        "/api/sessions",
        headers=_headers(owner),
        json={"mode": "auto"},
    ).json()["session"]

    user1 = _token(client, "User 1", "user1-pass")
    # Owner-only monitoring API.
    assert client.get("/api/owner/runs", headers=_headers(user1)).status_code == 403
    # Another account's session reads as 404, never as data.
    assert (
        client.get(
            f"/api/sessions/{owner_session['id']}", headers=_headers(user1)
        ).status_code
        == 404
    )
    # The archive list is scoped to the caller.
    assert client.get("/api/sessions", headers=_headers(user1)).json()["sessions"] == []


def test_owner_monitors_user1_runs_and_spend(client: TestClient) -> None:
    owner = _token(client, "owner", "hunter2")
    user1 = _token(client, "User 1", "user1-pass")

    run = client.post(
        "/api/sessions",
        headers=_headers(user1),
        json={"mode": "prompt", "prompt": "Low-content logbooks for night-shift nurses"},
    ).json()["session"]
    assert run["user_id"] == 2

    data = client.get("/api/owner/runs", headers=_headers(owner)).json()
    ids = [r["id"] for r in data["runs"]]
    assert run["id"] in ids
    row = next(r for r in data["runs"] if r["id"] == run["id"])
    assert row["initial_prompt"] == "Low-content logbooks for night-shift nurses"
    assert row["mode"] == "prompt"
    assert row["reports"] == []
    assert data["summary"]["runs"] == len(data["runs"])

    # A date range that cannot contain the run returns nothing.
    empty = client.get(
        "/api/owner/runs", headers=_headers(owner), params={"from": "2000-01-01", "to": "2000-01-02"}
    ).json()
    assert empty["runs"] == []
    assert empty["summary"]["runs"] == 0


def test_owner_reads_user1_full_reports_and_user1_cannot_open_user1_browser(
    client: TestClient,
) -> None:
    owner = _token(client, "owner", "hunter2")
    user1 = _token(client, "User 1", "user1-pass")

    run = client.post(
        "/api/sessions", headers=_headers(user1), json={"mode": "auto"}
    ).json()["session"]
    saved = client.post(
        f"/api/sessions/{run['id']}/reports",
        headers=_headers(user1),
        json={"kind": "final", "title": "Night-shift logbooks", "body_markdown": "# Report\n\nVerified."},
    )
    assert saved.status_code == 200, saved.text
    report_id = saved.json()["report"]["id"]

    # The owner sees the report listed on the run...
    data = client.get("/api/owner/runs", headers=_headers(owner)).json()
    row = next(r for r in data["runs"] if r["id"] == run["id"])
    assert [rep["id"] for rep in row["reports"]] == [report_id]
    # ...and can read its full body.
    full = client.get(
        f"/api/sessions/{run['id']}/reports/{report_id}", headers=_headers(owner)
    )
    assert full.status_code == 200
    assert full.json()["body_markdown"].startswith("# Report")

    # The isolated User 1 browser is an owner surface, never User 1's.
    assert (
        client.post(
            "/api/browser/interactive/start",
            headers=_headers(user1),
            json={"purpose": "kdspy_setup", "scope": "user1"},
        ).status_code
        == 403
    )


def test_ai_crawler_gets_an_error_humans_do_not(client: TestClient) -> None:
    crawler = client.get(
        "/api/health", headers={"User-Agent": "Mozilla/5.0 (compatible; GPTBot/1.2)"}
    )
    assert crawler.status_code == 403
    assert "not permitted" in crawler.json()["detail"]

    human = client.get(
        "/api/health",
        headers={
            "User-Agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
            )
        },
    )
    assert human.status_code == 200
    assert human.json() == {"ok": True}

    # The login page itself is untouched for a person.
    assert client.get("/", headers={"User-Agent": "Mozilla/5.0"}).status_code == 200
