"""Opt-in, local-only contract test against a bird2-conf-dev checkout."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from autopeer.adapters.ansible import AnsibleRunner
from autopeer.core.config import Settings
from autopeer.services.peer_service import PeerService

NODE = "fra01-de"
KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
V4 = {"ipv4_address": "172.20.1.6"}
LLA = {"ipv6_link_local_address": "fe80::6"}
ULA = {"ipv6_address": "fd00::6", "ipv6_mode": "global"}
MODES = [
    {"mp_bgp": True, **LLA},
    {"mp_bgp": True, **ULA},
    {"ipv6_enabled": False, **V4},
    {"ipv4_enabled": False, **LLA},
    {"ipv4_enabled": False, **ULA},
    {**V4, **LLA},
    {**V4, **ULA},
]


@pytest.fixture
def bird_tree(tmp_path, monkeypatch):
    source = os.getenv("AUTOPEER_TEST_BIRD_REPO")
    if not source:
        pytest.skip("set AUTOPEER_TEST_BIRD_REPO to run local Ansible rendering")
    root = Path(source).resolve()
    files = subprocess.check_output(
        ["git", "ls-files", "-z", "--", "ansible", "ansible.cfg"], cwd=root, text=True
    )
    # Include the new playbook and tasks even before their first commit.
    required = {
        "ansible/playbooks/validate-dn42-peer.yml",
        "ansible/tasks/dn42-peer-receipt.yml",
        "ansible/tasks/inspect-dn42-peer.yml",
        "ansible/tasks/read-dn42-wireguard.yml",
    }
    for name in set(files.split("\0")) | required:
        if not name or name.startswith("ansible/secrets/") or not (root / name).is_file():
            continue
        dest = tmp_path / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / name, dest)
    monkeypatch.setenv("ANSIBLE_HOME", str(tmp_path / ".ansible"))
    monkeypatch.setenv("ANSIBLE_CONFIG", str(tmp_path / "ansible.cfg"))
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "ansible", "ansible.cfg"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@localhost",
            "commit",
            "-qm",
            "fixture",
        ],
        cwd=tmp_path,
        check=True,
    )
    return tmp_path


def render(root, play):
    placeholders = {
        "bird_secrets": {"bgp_passwords": {"fra01_iana_upstream_64515": "test-only"}},
        "wireguard_secrets": {"private_keys": {f"{NODE}/default": KEY}, "preshared_keys": {}},
        "ansible_connection": "local",
    }
    subprocess.run(
        [
            "ansible-playbook",
            "-i",
            "ansible/inventory.yml",
            f"ansible/playbooks/{play}.yml",
            "--limit",
            NODE,
            "-e",
            json.dumps(placeholders),
        ],
        cwd=root,
        check=True,
        timeout=120,
    )


def test_render_and_validate_peer_modes(bird_tree):
    settings = Settings(_env_file=None, config_repo_path=bird_tree)
    service = PeerService(settings)
    runner = AnsibleRunner(settings)
    bird = bird_tree / ".rendered" / NODE
    wg = bird_tree / ".rendered-wireguard" / NODE
    assert not service.repo.list_peer_asns(NODE), "the first-peer fixture requires an empty node"
    render(bird_tree, "render")
    assert 'include "dn42/ebgp.conf"' in (bird / "bird.conf").read_text()
    first = 4242423900
    for asn, bgp in enumerate(MODES, first):
        service.prepare(
            "create",
            NODE,
            asn,
            {
                "contact": "integration@example.net",
                "wireguard": {"public_key": KEY, "endpoint": "peer.example:51820"},
                "bgp": bgp,
            },
        )
    runner.run(bird_tree, NODE, first, "present", "validate")
    render(bird_tree, "render")
    render(bird_tree, "render-wireguard")
    subprocess.run(["bird", "-p", "-c", "bird.conf"], cwd=bird, check=True)
    for asn, bgp in enumerate(MODES, first):
        config = (bird / f"dn42/peers/dn42_{asn}.conf").read_text()
        tunnel = wg / f"dn42_{asn}.conf"
        hooks = tunnel.read_text()
        subprocess.run(["wg-quick", "strip", str(tunnel)], check=True, stdout=subprocess.DEVNULL)
        assert "dn42_ebgp_export_v" in config and f"({asn}, " in config
        assert "FwMark = 4242" in hooks
        if bgp.get("mp_bgp"):
            assert f"'dn42_peer_{asn}'" in config
            assert "extended next hop;" in config
        for family in ("ipv4", "ipv6"):
            if not bgp.get("mp_bgp") and bgp.get(f"{family}_enabled", True):
                assert f"'dn42_peer_{asn}_{family}'" in config
            if address := bgp.get(f"{family}_address"):
                assert f"neighbor {address}" in config
                assert f"peer {address}/" in hooks
        if "ipv6_link_local_address" in bgp:
            assert f"neighbor fe80::6 % 'dn42_{asn}'" in config
    service.prepare("delete", NODE, first, {})
    runner.run(bird_tree, NODE, first, "absent", "validate")


def test_inspection_receipts(bird_tree):
    """Use local command fixtures to exercise the real inspection and receipt tasks."""
    asn = 4242423001
    device = f"dn42_{asn}"
    protocol = f"dn42_peer_{asn}"
    receipt = bird_tree / "result"
    stage, live = bird_tree / "stage", bird_tree / "live"
    for folder in (stage, live):
        for name in ("wireguard", "bird/dn42/peers"):
            path = folder / name / f"{device}.conf"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture")
    commands = bird_tree / "commands"
    commands.mkdir()
    (commands / "wg").write_text(
        '#!/bin/sh\ncase "$*" in\n'
        '  "show interfaces") echo "$DEVICES";;\n'
        f'  "show {device} peers") echo "$PEERS";;\n'
        f'  "show {device} listen-port") echo "$PORT";;\n'
        "  *) exit 1;;\nesac\n"
    )
    (commands / "birdc").write_text('#!/bin/sh\necho "$PROTOCOLS"\n')
    for command in commands.iterdir():
        command.chmod(0o700)
    play = bird_tree / "ansible/playbooks/fixture.yml"
    play.write_text("""
- hosts: bird_nodes
  gather_facts: false
  become: false
  environment: "{{ fixture_environment }}"
  tasks:
    - ansible.builtin.include_tasks: ../tasks/inspect-dn42-peer.yml
    - ansible.builtin.include_tasks: ../tasks/dn42-peer-receipt.yml
""")
    header = "name     proto    table    state  since       info\n"
    listing = header + f"{protocol} BGP --- start 12:00:00 Active"
    variables = {
        "ansible_connection": "local",
        "peer_interface": device,
        "peer_stage": {"path": str(stage)},
        "peer_receipt": str(receipt),
        "wireguard_deploy": {"remote_dir": str(live / "wireguard")},
        "bird_deploy": {"remote_dir": str(live / "bird")},
        "target_peer_asn": asn,
        "effective_wireguard_interfaces": [
            {"name": device, "listen_port": 51820, "peer": {"public_key": KEY}}
        ],
        "effective_dn42_peer_sessions": [{"sessions": [{"protocol": protocol}]}],
    }

    def check(success, present=True, **overrides):
        receipt.unlink(missing_ok=True)
        state = "present" if present else "absent"
        variables.update(
            peer_present=present,
            target_peer_state=state,
            fixture_environment={
                "PATH": f"{commands}:{os.environ['PATH']}",
                "DEVICES": device if present else "other",
                "PEERS": KEY,
                "PORT": "51820",
                "PROTOCOLS": listing if present else header,
                **overrides,
            },
        )
        result = subprocess.run(
            [
                "ansible-playbook",
                "-i",
                "ansible/inventory.yml",
                str(play),
                "--limit",
                NODE,
                "-e",
                json.dumps(variables),
            ],
            cwd=bird_tree,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert (result.returncode == 0) == success, result.stdout + result.stderr
        if success:
            assert receipt.read_text().strip() == f"{NODE} {asn} {state}"
        else:
            assert not receipt.exists()

    check(True)
    check(False, PORT="51821")
    check(False, PEERS="wrong")
    check(False, DEVICES="other")
    check(False, PROTOCOLS=listing + f"\n{protocol}_ipv4 BGP --- up")
    shutil.rmtree(live)
    check(True, present=False)
    check(False, present=False, PROTOCOLS="")
    check(False, present=False, PROTOCOLS=listing)
