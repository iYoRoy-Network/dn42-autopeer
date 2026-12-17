"""Exercise the production build with mocked HTTP responses in a local browser."""

import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest

DIST = Path(__file__).resolve().parents[2] / "frontend/dist"
ASN = 4242423001
NODE = "fra01-de"


@pytest.fixture
def ui():
    executable = os.getenv("AUTOPEER_TEST_CHROMIUM")
    if not executable:
        pytest.skip("build frontend and set AUTOPEER_TEST_CHROMIUM to run browser tests")
    from playwright.sync_api import sync_playwright

    responses = {
        "me": {"asn": ASN, "role": "user"},
        "nodes": [{"id": NODE, "name": "Frankfurt", "peer_count": 1, "peering_enabled": True}],
        f"nodes/{NODE}/peers": [{"node": NODE, "asn": ASN, "description": "test contact"}],
        "me/peers/status": [],
        "jobs": [],
        "sync": [],
    }
    writes = []
    errors = []

    def serve(route):
        path = urlsplit(route.request.url).path
        if path.startswith("/api/v1/"):
            key = path.removeprefix("/api/v1/")
            if route.request.method != "GET":
                writes.append((route.request.method, key))
            data = responses.get(key, 404)
            if isinstance(data, int):
                route.fulfill(status=data, json={"detail": "fixture error"})
            else:
                route.fulfill(json=data)
        elif path.startswith("/assets/"):
            route.fulfill(path=DIST / path[1:])
        else:
            route.fulfill(path=DIST / "index.html", content_type="text/html")

    with sync_playwright() as engine:
        browser = engine.chromium.launch(executable_path=executable)
        page = browser.new_page(locale="en-US")
        page.set_default_timeout(6000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", serve)
        yield page, responses, writes
        browser.close()
        assert not errors


def test_session_refresh_and_expiry(ui):
    page, responses, writes = ui
    key = f"nodes/{NODE}/peers"
    peers = responses[key]
    responses[key] = 503
    page.goto(f"http://autopeer.test/nodes/{NODE}")
    card = page.locator(".sessions-card")
    card.get_by_text("Could not refresh", exact=False).wait_for()
    assert not card.get_by_text("No sessions on this node").count()
    assert page.get_by_role("button", name="Start peering").is_disabled()
    responses[key] = peers
    card.get_by_role("button", name="Refresh").click()
    card.get_by_text("test contact").wait_for()
    card.get_by_role("button", name="Delete").click()
    page.get_by_text(f"Remove AS{ASN} from {NODE}?").wait_for()
    page.get_by_role("button", name="Cancel").click()
    assert not writes

    responses[key] = 401
    page.goto(f"http://autopeer.test/nodes/{NODE}/peers/{ASN}/edit")
    page.wait_for_url(f"http://autopeer.test/signin?redirect=/nodes/{NODE}/peers/{ASN}/edit")
    page.get_by_text("Sign in with DN42 OAuth", exact=True).wait_for()
    assert not page.get_by_text("test contact").count()
    assert not writes


def test_cached_sessions_and_jobs(ui):
    page, responses, writes = ui
    job = {"kind": "create_peer", "node": NODE, "peer_asn": ASN, "status": "saved"}
    responses["jobs"] = [
        {**job, "id": "new", "result": {"mode": "deploy"}},
        {**job, "id": "old", "result": {"mode": "git"}},
    ]
    responses["sync"] = [
        {
            "node": NODE,
            "asn": ASN,
            "status": "synced",
            "desired_revision": "abcdef012345",
            "applied_revision": "abcdef012345",
            "last_verified_at": 1700000000,
        }
    ]
    page.goto("http://autopeer.test/sessions")
    jobs = page.locator(".jobs")
    jobs.get_by_text("Pending", exact=True).wait_for()
    assert jobs.locator(".job").count() == 1
    jobs.get_by_role("button").click()
    jobs.get_by_text("Saved only", exact=True).wait_for()
    page.get_by_role("button", name="View", exact=True).click()
    page.get_by_text("Last verified", exact=False).wait_for()
    page.keyboard.press("Escape")
    responses[f"nodes/{NODE}/peers"] = 503
    page.get_by_role("button", name="Refresh").click()
    page.locator("#content").get_by_text("Cached sessions", exact=False).wait_for()
    row = page.locator("tbody tr").filter(has_text="test contact")
    assert row.get_by_role("button", name="Delete").is_disabled()
    assert row.get_by_role("button", name="Edit").is_disabled()
    assert row.get_by_role("button", name="View").is_enabled()
    assert not writes


def test_dual_session_edit_and_retry(ui):
    page, responses, writes = ui
    responses[f"nodes/{NODE}/peers"][0].update(
        wireguard_public_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        wireguard_endpoint="peer.example:51820",
        listen_port=51821,
        bgp={
            "ipv4_enabled": True,
            "ipv6_enabled": True,
            "ipv6_mode": "global",
            "ipv4_address": "172.20.1.6",
            "ipv6_address": "fd00::6",
            "sessions": [
                {"name": "ipv4", "neighbor": "172.20.1.6"},
                {"name": "ipv6", "neighbor": "fd00::6"},
            ],
        },
    )
    responses["sync"] = [
        {
            "node": NODE,
            "asn": ASN,
            "desired_revision": "12345678",
            "desired_state": "present",
            "status": "retrying",
            "next_retry_at": 1700000000,
        }
    ]
    retry = f"sync/{NODE}/{ASN}/retry"
    responses[retry] = {"status": "scheduled"}
    page.goto(f"http://autopeer.test/nodes/{NODE}")
    page.get_by_text("Independent IPv4 and IPv6 sessions").wait_for()
    page.get_by_role("button", name="Retry now").click()
    page.locator(".flash").get_by_text("Queued", exact=False).wait_for()
    responses["sync"][0]["next_retry_at"] = 0
    assert writes == [("POST", retry)]
    page.get_by_role("button", name="View", exact=True).click()
    drawer = page.locator(".ant-drawer-content")
    for address in ("172.20.1.6", "fd00::6"):
        drawer.get_by_text(address, exact=True).wait_for()
    drawer.get_by_role("button", name="Edit").click()
    page.get_by_placeholder("Email, Matrix ID, or other contact").fill("updated contact")
    page.get_by_role("button", name="Continue").click()
    page.get_by_role("button", name="Continue").click()
    page.get_by_text("51821", exact=True).wait_for()
    target = f"nodes/{NODE}/peers/{ASN}"
    responses[target] = {
        "id": "edit",
        "kind": "update_peer",
        "status": "queued",
        "node": NODE,
        "peer_asn": ASN,
        "result": {},
    }
    with page.expect_request(lambda req: req.method == "PATCH") as sent:
        page.get_by_role("button", name="Confirm and queue").click()
    assert sent.value.post_data_json == {"contact": "updated contact"}
    assert writes == [("POST", retry), ("PATCH", target)]
