from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

from autopeer.core.config import Settings


class AnsibleRunner:
    """Run only the peer-scoped contract from the selected Git tree."""

    def __init__(self, settings: Settings):
        self.settings = settings

    def run(self, root: Path, node: str, asn: int, state: str, action: str) -> None:
        if action not in {"validate", "apply", "inspect"} or state not in {"present", "absent"}:
            raise ValueError("Invalid peer action or state")
        if action != "validate" and self.settings.sync_mode != "deploy":
            raise ValueError("Remote operations require deploy mode")
        local = action == "validate"
        play = "validate" if local else "deploy"
        inventory = self.settings.local_inventory if local else self.settings.production_inventory
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "result"
            variables = dict(
                target_peer_asn=asn,
                target_peer_state=state,
                peer_inspect_only=action == "inspect",
                peer_receipt=str(receipt),
                peer_secrets_file=str(
                    self.settings.wireguard_secrets_file.resolve()
                    if self.settings.wireguard_secrets_file
                    else self.settings.config_repo_path.resolve() / "ansible/secrets/wireguard.yml"
                ),
            )
            result = subprocess.run(
                [
                    "ansible-playbook",
                    "-i",
                    inventory,
                    f"ansible/playbooks/{play}-dn42-peer.yml",
                    "--limit",
                    node,
                    "-e",
                    json.dumps(variables),
                ],
                cwd=root,
                capture_output=True,
                timeout=self.settings.command_timeout_seconds,
            )
            # A play with zero matching hosts can also exit 0. Never expose Ansible output.
            if (
                result.returncode
                or not receipt.is_file()
                or receipt.read_text().strip() != f"{node} {asn} {state}"
            ):
                raise RuntimeError(f"Peer {action} failed or returned no verified receipt")
