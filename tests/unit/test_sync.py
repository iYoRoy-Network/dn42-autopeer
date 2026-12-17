import asyncio
import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from autopeer.adapters.ansible import AnsibleRunner
from autopeer.adapters.repository import ConfigRepository, dump_yaml, load_yaml
from autopeer.api.routes.jobs import retry_sync, sync_states
from autopeer.core.config import Settings
from autopeer.core.security import Principal
from autopeer.db.sync import SyncStore
from autopeer.domain.job import JobStatus
from autopeer.services.config_cache_service import ConfigCacheService
from autopeer.services.job_service import JobService
from autopeer.services.metrics_service import MetricsService
from autopeer.services.sync_service import SyncService

ASN = 4242423001
NODE = "test01"
PEER = Path("ansible/host_vars/test01/dn42-peers")
DATA = {
    "contact": "a",
    "wireguard": {
        "public_key": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        "endpoint": "example.org:50000",
    },
    "bgp": {"mp_bgp": True, "ipv6_link_local_address": "fe80::10"},
}


def git(path, *args):
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@localhost", *args],
        check=True,
        cwd=path,
        text=True,
        capture_output=True,
    ).stdout.strip()


@pytest.fixture
def sync(tmp_path):
    remote = tmp_path / "remote.git"
    root = tmp_path / "worker"
    git(tmp_path, "init", "--bare", "-b", "dev", str(remote))
    git(tmp_path, "init", "-b", "dev", str(root))
    dump_yaml(root / "ansible/inventory.yml", {"bird_nodes": {"hosts": {NODE: None, "off": None}}})
    dump_yaml(root / PEER.parent / "node.yml", {"node": {"peering": {"enabled": True}}})
    dump_yaml(
        root / PEER.parent / "dn42.yml",
        {"dn42": {"enabled": True, "own_ip": "172.20.1.5", "own_ipv6": "fd01::1"}},
    )
    dump_yaml(
        root / "ansible/host_vars/off/node.yml",
        {"node": {"peering": {"enabled": False, "protocol_stack": ""}}},
    )
    git(root, "add", "ansible")
    git(root, "commit", "-m", "base")
    git(root, "remote", "add", "origin", str(remote))
    git(root, "push", "-u", "origin", "dev")
    git(tmp_path, "clone", str(remote), "manual")
    svc = SyncService(
        Settings(
            _env_file=None,
            sync_mode="deploy",
            config_repo_path=root,
            database_path=tmp_path / "queue.db",
        ),
        SyncStore(tmp_path / "queue.db"),
    )
    svc.runner = Mock()
    svc.tick(periodic=True)
    return svc


def enqueue(svc, asn=ASN, operation="create", data=DATA, actor=None):
    return svc.store.create(
        kind=operation + "_peer",
        node=NODE,
        peer_asn=asn,
        requested_by_asn=actor or asn,
        payload=dict(operation=operation, asn=asn, node=NODE, data=data),
    ).id


def edit(svc, path, data):
    manual = svc.git.root.parent / "manual"
    git(manual, "pull", "--ff-only")
    if data is None:
        (manual / path).unlink()
    else:
        dump_yaml(manual / path, data)
    git(manual, "add", "--", str(path))
    git(manual, "commit", "-m", "manual")
    git(manual, "push")
    svc.tick(periodic=True)


def test_push_failure_never_leaks_into_next_commit(sync):
    root = sync.git.root
    git(root, "remote", "set-url", "--push", "origin", str(root.parent / "missing"))
    first = enqueue(sync)
    sync.tick()
    assert sync.store.get(first).status == "failed"
    assert not (root / PEER).exists()
    git(root, "remote", "set-url", "--push", "origin", str(root.parent / "remote.git"))
    second = enqueue(sync, ASN + 1)
    sync.tick()
    assert sync.store.get(second).status == "succeeded"
    assert git(root.parent / "remote.git", "rev-list", "--count", "dev") == "2"
    assert git(root, "ls-files", str(PEER)) == str(PEER / f"{ASN + 1}.yml")


def test_router_offline_retry_and_drift(sync):
    job = enqueue(sync)
    sync.runner.run.side_effect = lambda *args: (
        (_ for _ in ()).throw(RuntimeError()) if args[-1] == "apply" else None
    )
    sync.tick()
    record = sync.store.get(job)
    assert record.status == "retrying"
    sha = record.result["commit_sha"]
    assert sha == git(sync.git.root, "rev-parse", "HEAD")
    jobs = JobService(sync.store)
    assert sync_states(Principal(asn=ASN + 1), jobs) == []
    with pytest.raises(HTTPException):
        retry_sync(NODE, ASN, Principal(asn=ASN + 1), jobs)
    retry_sync(NODE, ASN, Principal(asn=ASN), jobs)
    sync.runner.run.side_effect = None
    sync.tick()
    assert sync.store.get(job).status == "succeeded"
    assert sync.store.list_sync(ASN)[0]["applied_revision"] == sha
    with sync.store.connect() as conn:
        conn.execute("UPDATE peer_sync SET next_retry_at=0")
    sync.runner.run.side_effect = RuntimeError()
    sync.tick()
    assert sync.runner.run.call_args.args[-1] == "inspect"
    assert sync.store.list_sync(ASN)[0]["status"] == "retrying"


def test_manual_changes_and_deletion(sync):
    edit(sync, Path("ansible/group_vars/other.yml"), {"other": True})
    sync.runner.run.assert_not_called()
    path = PEER / f"{ASN}.yml"
    edit(
        sync,
        path,
        {
            "asn": ASN,
            "lla": "fe80::10",
            "bgp": {"extended_next_hop": True},
            "wireguard": {**DATA["wireguard"], "listen_port": 23001},
            "geo": {"country": "JAPAN"},
        },
    )
    assert sync.runner.run.call_args.args[-2:] == ("present", "apply")
    repo = ConfigRepository(sync.git.root)
    assert repo.list_peers(NODE)[0].bgp["mp_bgp"]
    enqueue(sync, operation="update", data={"bgp": {"ipv6_link_local_address": "fe80::9"}})
    sync.tick()
    assert load_yaml(sync.git.root / path)["geo"]["country"] == "JAPAN"
    edit(sync, path, None)
    assert sync.runner.run.call_args.args[-2:] == ("absent", "apply")


def test_crash_before_and_after_push(sync):
    job = enqueue(sync)
    sync.store.claim_next()
    sync.store.recover()
    sync.submit(sync.store.claim_next(), sync.store.cursor())
    assert sync.store.get(job).status == "committing"
    sync.store.recover()
    sync.tick()
    assert sync.store.get(job).status == "succeeded"
    assert git(sync.git.root, "rev-list", "--count", "HEAD") == "2"
    assert sync.runner.run.call_args.args[-1] == "apply"


def test_crash_during_apply_keeps_durable_retry(sync):
    job = enqueue(sync)
    sync.store.claim_next()
    sync.store.recover()
    sync.submit(sync.store.claim_next(), sync.store.cursor())
    sync.reconcile()
    item = sync.store.due()
    sync.store.progress(item, "applying")
    sync.store.recover()

    assert sync.store.list_sync(ASN)[0]["status"] == "pending"
    assert sync.store.get(job).status == JobStatus.applying

    sync.tick()

    assert sync.store.get(job).status == JobStatus.succeeded
    assert sync.runner.run.call_args.args[-1] == "apply"


@pytest.mark.parametrize("result", [{}, {"candidate": "HEAD"}, {"candidate": "current"}])
def test_incomplete_committing_job_fails_without_blocking_queue(sync, result):
    job = enqueue(sync)
    if result.get("candidate") == "current":
        result = {"candidate": sync.store.cursor()}
    sync.store.update(job, status=JobStatus.committing, result=result)
    second = enqueue(sync, ASN + 1)

    sync.tick()

    record = sync.store.get(job)
    assert record.status == JobStatus.failed
    assert "not confirmed" in (record.error or "")
    assert sync.store.get(second).status == JobStatus.succeeded


def test_disabled_after_pull_and_wrong_owner(sync):
    first = enqueue(sync, actor=ASN + 1)
    sync.tick()
    assert sync.store.get(first).status == "failed"
    job = enqueue(sync)
    edit(sync, PEER.parent / "dn42.yml", {"dn42": {"enabled": False}})
    assert sync.store.get(job).status == "failed"
    sync.runner.run.assert_not_called()


@pytest.mark.parametrize(
    ("path", "data"),
    [
        (
            Path("ansible/host_vars/test01/node.yml"),
            {
                "node": {
                    "peering": {
                        "enabled": False,
                        "protocol_stack": "",
                        "endpoint": "",
                        "publickey": "",
                    }
                }
            },
        ),
        (
            PEER.parent / "dn42.yml",
            {"dn42": {"enabled": False, "own_ip": "172.20.1.5", "own_ipv6": "fd01::1"}},
        ),
    ],
)
def test_disabling_node_cancels_existing_retries(sync, path, data):
    job = enqueue(sync)
    sync.runner.run.side_effect = [None, None, RuntimeError()]
    sync.tick()
    assert sync.store.get(job).status == JobStatus.retrying

    sync.runner.run.reset_mock()
    edit(sync, path, data)
    calls = sync.runner.run.call_count
    sync.tick(periodic=True)

    assert sync.store.get(job).status == JobStatus.superseded
    assert sync.store.list_sync(ASN) == []
    assert sync.runner.run.call_count == calls


def test_supersede_offline_creation_with_delete(sync):
    first = enqueue(sync)
    sync.runner.run.side_effect = [None, None, RuntimeError()]
    sync.tick()
    assert sync.store.get(first).status == "retrying"
    sync.runner.run.side_effect = None
    last = enqueue(sync, operation="delete", data={})
    sync.tick()
    assert sync.store.get(first).status == "superseded"
    assert sync.store.get(last).status == "succeeded"
    assert sync.runner.run.call_args.args[-2:] == ("absent", "apply")


@pytest.mark.parametrize("mode", ["git", "local"])
def test_save_modes_and_dual_patch(sync, mode):
    sync.settings.sync_mode = mode
    job = enqueue(
        sync,
        data={**DATA, "bgp": {"ipv4_address": "172.20.1.3", "ipv6_link_local_address": "fe80::10"}},
    )
    sync.tick()
    assert sync.store.get(job).status == "saved"
    peer = ConfigRepository(sync.git.root).list_peers(NODE)[0]
    assert peer.session_mode == "dual_ipv6_link_local"
    assert peer.address_families == ["ipv4", "ipv6"]
    patch = enqueue(
        sync, operation="update", data={"bgp": {"ipv6_mode": "global", "ipv6_address": "fd00::2"}}
    )
    sync.tick()
    assert sync.store.get(patch).status == "saved"
    peer = ConfigRepository(sync.git.root).list_peers(NODE)[0]
    assert peer.bgp["ipv6_address"] == "fd00::2"
    assert all(c.args[-1] == "validate" for c in sync.runner.run.call_args_list)
    assert git(sync.git.root.parent / "remote.git", "rev-list", "--count", "dev") == (
        "1" if mode == "local" else "3"
    )


def test_api_cache_refreshes_after_confirmed_cursor(sync):
    cache = ConfigCacheService(ConfigRepository(sync.git.root), sync.store)
    asyncio.run(cache.refresh_once())
    assert cache.repository.list_peers(NODE) == []

    enqueue(sync)
    sync.tick()

    assert cache.repository.list_peers(NODE) == []
    asyncio.run(cache.refresh_if_changed())
    assert len(cache.repository.list_peers(NODE)) == 1


def test_legacy_and_unsafe_settings_are_rejected():
    with pytest.raises(ValidationError, match="Remove legacy deployment flags"):
        Settings(_env_file=None, git_push_enabled=True)
    with pytest.raises(ValidationError, match="Production requires"):
        Settings(_env_file=None, app_env="prod", sync_mode="local")


@pytest.mark.asyncio
async def test_api_and_worker_share_confirmed_state_with_slow_metrics(sync, monkeypatch):
    from autopeer.core import config

    settings = sync.settings.model_copy(update={"embedded_worker": False})
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    from autopeer import main
    from autopeer.api import deps

    monkeypatch.setattr(main, "get_settings", lambda: settings)
    started = asyncio.Event()

    async def slow_refresh(self):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(MetricsService, "refresh_once", slow_refresh)
    app = main.create_app()
    app.dependency_overrides[deps.get_settings] = lambda: settings
    headers = {"X-Autopeer-ASN": str(ASN)}
    other = {"X-Autopeer-ASN": str(ASN + 1)}
    url = f"/api/v1/nodes/{NODE}/peers"

    async def exercise():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
            ) as client,
        ):
            await started.wait()
            assert (await client.get(url)).json() == []
            response = await client.post(url, json=DATA)
            assert response.status_code == 202
            job = response.json()["id"]
            assert (await client.get(url)).json() == []
            await asyncio.to_thread(sync.tick)
            recent = (await client.get("/api/v1/jobs")).json()
            assert recent[0]["id"] == job and "payload" not in recent[0]
            assert recent[0]["status"] == "succeeded"
            assert (await client.get(url)).json()[0]["asn"] == ASN
            assert (await client.get("/api/v1/sync")).json()[0][
                "applied_revision"
            ] == sync.store.cursor()
            assert (await client.get("/api/v1/sync", headers=other)).json() == []
            assert (await client.get(f"/api/v1/jobs/{job}", headers=other)).status_code == 403
            assert (await client.post("/api/v1/auth/logout")).status_code == 204

    await asyncio.wait_for(exercise(), timeout=5)


@pytest.mark.parametrize(
    "receipt,code", [(None, 0), ("wrong 4242423001 present", 0), ("test01 4242423001 present", 1)]
)
def test_ansible_requires_matching_receipt_and_success(tmp_path, monkeypatch, receipt, code):
    def run(argv, **kwargs):
        variables = json.loads(argv[-1])
        if receipt:
            Path(variables["peer_receipt"]).write_text(receipt)
        return subprocess.CompletedProcess(argv, code, stdout=b"private output")

    monkeypatch.setattr(subprocess, "run", run)
    runner = AnsibleRunner(Settings(_env_file=None, sync_mode="deploy"))
    with pytest.raises(RuntimeError, match="verified receipt") as exc:
        runner.run(tmp_path, NODE, ASN, "present", "inspect")
    assert "private output" not in str(exc.value)


def test_unknown_push_result_is_confirmed_before_next_job(sync, monkeypatch):
    publish = sync.git.publish

    def lose_reply(revision):
        publish(revision)
        raise TimeoutError("lost push response")

    monkeypatch.setattr(sync.git, "publish", lose_reply)
    job = enqueue(sync)
    sync.tick()
    assert sync.store.get(job).status == JobStatus.succeeded
    assert sync.store.get(job).result["commit_sha"] == sync.store.cursor()
    assert git(sync.git.root, "rev-list", "--count", "HEAD") == "2"
