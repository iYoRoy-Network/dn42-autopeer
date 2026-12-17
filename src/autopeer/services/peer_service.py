from __future__ import annotations

from pathlib import Path
from typing import Any

from autopeer.adapters.repository import ConfigRepository
from autopeer.core.config import Settings
from autopeer.core.security import Principal
from autopeer.domain.errors import ConflictError, NotFoundError, PeeringDisabledError
from autopeer.domain.peer import (
    BgpCreate,
    PeerCreateRequest,
    PeerPatchRequest,
    PeerResponse,
    validate_dn42_autopeer_asn,
)


class PeerService:
    """Query a snapshot or prepare a peer mutation in an isolated checkout."""

    def __init__(self, settings: Settings):
        self.repo = ConfigRepository(settings.config_repo_path)

    def list_nodes(self):
        self.repo.ensure_exists()
        return self.repo.list_nodes()

    def list_node_ids(self) -> list[str]:
        self.repo.ensure_exists()
        return self.repo.list_inventory_nodes()

    def list_peers_for_principal(self, node: str, principal: Principal) -> list[PeerResponse]:
        self.repo.require_node(node)
        if principal.is_admin:
            return self.repo.list_peers(node)
        data = self.repo.read_peer(node, principal.asn)
        return [self.repo.peer_to_response(node, principal.asn, data)] if data else []

    def get_peer(self, node: str, asn: int, principal: Principal) -> PeerResponse:
        principal.require_peer_access(asn)
        data = self.repo.read_peer(node, asn)
        if data is None:
            raise NotFoundError(f"peer AS{asn} on {node} not found")
        return self.repo.peer_to_response(node, asn, data)

    def prepare(self, operation: str, node: str, asn: int, payload: dict[str, Any]) -> Path:
        validate_dn42_autopeer_asn(asn)
        self.repo.require_node(node)
        if not any(n.id == node and n.peering_enabled for n in self.repo.list_nodes()):
            raise PeeringDisabledError("peering disabled")
        existing = self.repo.read_peer(node, asn)
        if operation == "create" and existing is not None:
            raise ConflictError("peer already exists")
        if operation in {"update", "delete"} and existing is None:
            raise NotFoundError("peer does not exist")
        if operation == "delete":
            return self.repo.delete_peer(node, asn)
        if operation not in {"create", "update"}:
            raise ValueError("unknown operation")
        request = self._request_from_payload(operation, payload)
        data = self._merge_peer(node=node, asn=asn, existing=existing, request=request)
        self.repo.peer_to_response(node, asn, data)
        return self.repo.write_peer(node, asn, data)

    def _request_from_payload(
        self, operation: str, data: dict[str, Any]
    ) -> PeerCreateRequest | PeerPatchRequest:
        if operation == "create":
            return PeerCreateRequest.model_validate(data)
        return PeerPatchRequest.model_validate(data)

    def _merge_peer(
        self,
        *,
        node: str,
        asn: int,
        existing: dict[str, Any] | None,
        request: PeerCreateRequest | PeerPatchRequest,
    ) -> dict[str, Any]:
        if isinstance(request, PeerCreateRequest):
            return self.repo.build_peer_yaml(
                node=node,
                asn=asn,
                description=request.contact,
                public_key=request.wireguard.public_key,
                endpoint=request.wireguard.endpoint,
                bgp=request.bgp,
                listen_port=self.repo.allocated_listen_port(node, asn),
                mtu=request.wireguard.mtu,
            )

        assert existing is not None
        wg = existing.setdefault("wireguard", {})
        bgp = existing.setdefault("bgp", {})
        if "contact" in request.model_fields_set:
            existing["description"] = request.contact
        if request.wireguard is not None:
            if (
                "public_key" in request.wireguard.model_fields_set
                and request.wireguard.public_key is not None
            ):
                wg["public_key"] = request.wireguard.public_key
            if (
                "endpoint" in request.wireguard.model_fields_set
                and request.wireguard.endpoint is not None
            ):
                if wg.get("endpoints"):
                    raise ValueError("Multiple endpoints require an operator edit")
                wg["endpoint"] = request.wireguard.endpoint
            if "mtu" in request.wireguard.model_fields_set and request.wireguard.mtu is not None:
                wg["mtu"] = request.wireguard.mtu
        wg["listen_port"] = self.repo.allocated_listen_port(node, asn, existing)
        if request.bgp is not None:
            current = self.repo.editable_bgp(existing)
            patch = request.bgp.model_dump(exclude_unset=True)
            merged_bgp = BgpCreate.model_validate({**current, **patch})
            rebuilt = self.repo.build_peer_yaml(
                node=node,
                asn=asn,
                description=existing.get("description"),
                public_key=wg["public_key"],
                endpoint=wg.get("endpoint", ""),
                bgp=merged_bgp,
                listen_port=wg["listen_port"],
                mtu=wg.get("mtu", 1420),
            )
            previous = {item["name"]: item for item in bgp.get("sessions", [])}
            for session in rebuilt["bgp"]["sessions"]:
                old = previous.pop(session["name"], {})
                for key, value in old.items():
                    if key not in {
                        "source",
                        "interface",
                        "transport",
                        "neighbor",
                        "address_families",
                        "extended_next_hop",
                    }:
                        session.setdefault(key, value)
            if any("geo" in s or "port" in s for s in previous.values()):
                raise ValueError("session overrides require manual migration")
            bgp.update(rebuilt["bgp"])
            for key in ("lla", "src", "dst"):
                existing.pop(key, None)
                if key in rebuilt:
                    existing[key] = rebuilt[key]
        return existing
