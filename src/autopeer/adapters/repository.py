from __future__ import annotations

import ipaddress
import re
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

from autopeer.domain.node import NodePeeringMetadata, NodeSummary
from autopeer.domain.peer import (
    BgpCreate,
    BgpSessionMode,
    BgpTransport,
    BgpTransportMode,
    ListenPortMode,
    PeerConnectionInfo,
    PeerResponse,
    allocate_listen_port,
    listen_port_for_asn,
)


def load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    return data or {}


def dump_yaml(path: Path, data: dict[str, Any], mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)


class ConfigRepository:
    """Filesystem adapter for the Bird2-Configuration repository.

    This layer is the only place that understands the Ansible/YAML layout. The
    rest of the backend deals with validated API/domain models instead of raw
    paths, and intentionally reads peer files directly instead of relying on
    ansible-inventory's recursive host_vars merge behavior.
    """

    def __init__(self, root: Path):
        self.root = root
        self.ansible_dir = self.root / "ansible"
        self._inventory_nodes: list[str] = []
        self._node_summaries: dict[str, NodeSummary] = {}
        self._peer_records: dict[str, dict[int, dict[str, Any]]] = {}
        self._dn42_sources: dict[str, dict[str, str | None]] = {}
        self._snapshot_ready = False

    def refresh_snapshot(self) -> None:
        self.ensure_exists()
        inventory = load_yaml(self.ansible_dir / "inventory.yml")
        hosts = ((inventory.get("bird_nodes") or {}).get("hosts")) or {}
        inventory_nodes = sorted(hosts)
        peer_records = {}
        summaries = {}
        sources = {}
        for node in inventory_nodes:
            directory = self.node_dir(node)
            current = (directory / "node.yml").is_file()
            node_vars = load_yaml(directory / ("node.yml" if current else "main.yml"))
            dn42 = (
                load_yaml(directory / ("dn42.yml" if current else "bird-dn42.yml")).get("dn42")
                or {}
            )
            meta = node_vars.get("node") or {}
            peering = meta.get("peering") or {}
            records = {}
            directory = self.peer_dir(node)
            for path in (
                sorted(directory.glob("*.yml"), key=lambda item: item.name)
                if directory.exists()
                else []
            ):
                asn = int(path.stem)
                data = load_yaml(path)
                if data.get("asn") != asn:
                    raise ValueError(f"peer file {path} has mismatched ASN {data.get('asn')}")
                records[asn] = data
            peer_records[node] = records
            summaries[node] = NodeSummary(
                id=node,
                name=meta.get("name", node),
                peering_enabled=peering.get("enabled") is True
                and dn42.get("enabled", not current) is True,
                peer_count=len(records),
                peering=NodePeeringMetadata.from_yaml(
                    peering if peering.get("enabled") is True or not current else {}
                ),
            )
            sources[node] = {"ipv4": dn42.get("own_ip"), "ipv6": dn42.get("own_ipv6")}
        self._inventory_nodes = inventory_nodes
        self._peer_records = peer_records
        self._node_summaries = summaries
        self._dn42_sources = sources
        self._snapshot_ready = True

    def ensure_exists(self) -> None:
        if not self.ansible_dir.is_dir():
            raise FileNotFoundError(f"not an Ansible config repo: {self.root}")

    def _ensure_snapshot(self) -> None:
        if not self._snapshot_ready:
            self.refresh_snapshot()

    def node_dir(self, node: str) -> Path:
        self._validate_node_id(node)
        return self.ansible_dir / "host_vars" / node

    def peer_dir(self, node: str) -> Path:
        return self.node_dir(node) / "dn42-peers"

    def peer_file(self, node: str, asn: int) -> Path:
        return self.peer_dir(node) / f"{asn}.yml"

    def list_inventory_nodes(self) -> list[str]:
        self._ensure_snapshot()
        return list(self._inventory_nodes)

    def list_nodes(self) -> list[NodeSummary]:
        self._ensure_snapshot()
        return [self._node_summaries[node] for node in self._inventory_nodes]

    def node_metadata(self, node: str) -> NodePeeringMetadata:
        self.require_node(node)
        return self._node_summaries[node].peering

    def allocated_listen_port(
        self,
        node: str,
        asn: int,
        existing: dict[str, Any] | None = None,
    ) -> int:
        current = ((existing or {}).get("wireguard") or {}).get("listen_port")
        if current is not None:
            return int(current)
        metadata = self.node_metadata(node)
        policy = metadata.listen_port_policy
        used = {
            int((peer.get("wireguard") or {})["listen_port"])
            for peer in self._peer_records.get(node, {}).values()
            if (peer.get("wireguard") or {}).get("listen_port") is not None
        }
        return allocate_listen_port(
            asn,
            mode=ListenPortMode(policy.mode),
            port_min=policy.port_min,
            port_max=policy.port_max,
            used_ports=used,
        )

    def require_node(self, node: str) -> None:
        self._ensure_snapshot()
        if node not in self._node_summaries:
            raise KeyError(node)

    def read_peer(self, node: str, asn: int) -> dict[str, Any] | None:
        self.require_node(node)
        peer = self._peer_records[node].get(asn)
        return deepcopy(peer) if peer is not None else None

    def list_peer_asns(self, node: str) -> list[int]:
        self.require_node(node)
        return list(self._peer_records[node])

    def list_peers(self, node: str) -> list[PeerResponse]:
        self.require_node(node)
        return [
            self.peer_to_response(node, asn, data) for asn, data in self._peer_records[node].items()
        ]

    def write_peer(self, node: str, asn: int, data: dict[str, Any]) -> Path:
        data = dict(data)
        data["asn"] = asn
        path = self.peer_file(node, asn)
        dump_yaml(path, data)
        self._peer_records.setdefault(node, {})[asn] = data
        summary = self._node_summaries.get(node)
        if summary is not None:
            self._node_summaries[node] = summary.model_copy(
                update={"peer_count": len(self._peer_records[node])}
            )
        return path

    def delete_peer(self, node: str, asn: int) -> Path:
        path = self.peer_file(node, asn)
        if path.exists():
            path.unlink()
        self._peer_records.setdefault(node, {}).pop(asn, None)
        summary = self._node_summaries.get(node)
        if summary is not None:
            self._node_summaries[node] = summary.model_copy(
                update={"peer_count": len(self._peer_records[node])}
            )
        return path

    def node_dn42_source(self, node: str, mode: BgpTransportMode) -> str | None:
        self.require_node(node)
        if mode == BgpTransportMode.ipv4:
            return self._dn42_sources[node].get("ipv4")
        if mode == BgpTransportMode.ipv6:
            return self._dn42_sources[node].get("ipv6")
        return None

    def connection_info(
        self,
        node: str,
        asn: int,
        transport: BgpTransport,
        existing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        metadata = self.node_metadata(node)
        port = self.allocated_listen_port(node, asn, existing)
        local_address: str | None
        if transport.mode == BgpTransportMode.ipv6_link_local:
            local_address = "fe80::2024"
        else:
            local_address = self.node_dn42_source(node, transport.mode)
            if not local_address:
                raise ValueError(f"node {node} has no source address for {transport.mode}")
            local_address = ipaddress.ip_address(local_address).compressed
        endpoint = f"{metadata.endpoint}:{port}" if metadata.endpoint else None
        return {
            "wireguard_endpoint": endpoint,
            "public_key": metadata.publickey,
            "listen_port": port,
            "bgp_transport": transport.mode,
            "bgp_local_address": local_address,
        }

    def agent_peer_payload(self, node: str, asn: int, data: dict[str, Any]) -> dict[str, Any]:
        """Convert canonical peer YAML into the agent's semantic request."""
        self.require_node(node)
        bgp, sessions = self.normalized_sessions(data)
        payload_bgp: dict[str, Any] = {
            "mp_bgp": bgp.get("mode") == "mp_bgp",
        }
        for session in sessions:
            name = session.get("name")
            if name == "ipv4":
                payload_bgp["ipv4"] = {"neighbor": session.get("neighbor")}
            elif name in {"ipv6", "mp-bgp"}:
                payload_bgp["ipv6"] = {
                    "lla": session.get("transport") == BgpTransportMode.ipv6_link_local,
                    "neighbor": session.get("neighbor"),
                }
        wireguard = data.get("wireguard") or {}
        return {
            "description": data.get("description"),
            "wireguard": {
                "public_key": wireguard.get("public_key"),
                "endpoint": wireguard.get("endpoint"),
                "listen_port": int(wireguard["listen_port"]),
                "mtu": int(wireguard.get("mtu", 1420)),
            },
            "bgp": payload_bgp,
        }

    def _bgp_sessions(self, node: str, asn: int, bgp: BgpCreate) -> list[dict[str, Any]]:
        if bgp.mp_bgp:
            address = (
                bgp.ipv6_link_local_address if bgp.ipv6_mode == "link_local" else bgp.ipv6_address
            )
            transport = (
                BgpTransportMode.ipv6_link_local
                if bgp.ipv6_mode == "link_local"
                else BgpTransportMode.ipv6
            )
            return [
                {
                    "name": "mp-bgp",
                    "transport": transport.value,
                    "remote_address": address,
                    "interface": f"dn42_{asn}",
                }
            ]
        sessions: list[dict[str, Any]] = []
        if bgp.ipv4_enabled:
            sessions.append(
                {
                    "name": "ipv4",
                    "transport": BgpTransportMode.ipv4.value,
                    "remote_address": bgp.ipv4_address,
                }
            )
        if bgp.ipv6_enabled:
            transport = (
                BgpTransportMode.ipv6_link_local
                if bgp.ipv6_mode == "link_local"
                else BgpTransportMode.ipv6
            )
            address = (
                bgp.ipv6_link_local_address if bgp.ipv6_mode == "link_local" else bgp.ipv6_address
            )
            sessions.append(
                {
                    "name": "ipv6",
                    "transport": transport.value,
                    "remote_address": address,
                    "interface": f"dn42_{asn}",
                }
            )
        return sessions

    def build_peer_yaml(
        self,
        *,
        node: str,
        asn: int,
        description: str | None,
        public_key: str,
        endpoint: str,
        bgp: BgpCreate,
        listen_port: int | None = None,
        mtu: int = 1420,
    ) -> dict[str, Any]:
        """Translate the public peer request into explicit BIRD sessions."""
        wireguard: dict[str, Any] = {
            "public_key": public_key,
            "listen_port": listen_port if listen_port is not None else listen_port_for_asn(asn),
            "fwmark": "4242",
            "mtu": mtu,
            "endpoint": endpoint,
        }
        sessions = self._bgp_sessions(node, asn, bgp.normalized())
        serialized_sessions: list[dict[str, Any]] = []
        for session in sessions:
            item = {
                "name": session["name"],
                "address_families": ["ipv4", "ipv6"] if bgp.mp_bgp else [session["name"]],
                "extended_next_hop": bgp.mp_bgp,
                "neighbor": session["remote_address"],
                "transport": session["transport"],
            }
            if session.get("interface"):
                item["interface"] = session["interface"]
            transport = session["transport"]
            if transport != BgpTransportMode.ipv6_link_local:
                source = self.node_dn42_source(node, transport)
                if not source:
                    raise ValueError(f"node {node} has no source address for {transport}")
                item["source"] = ipaddress.ip_address(source).compressed
            serialized_sessions.append(item)
        result: dict[str, Any] = {
            "description": description or f"AS{asn}",
            "asn": asn,
            "wireguard": wireguard,
            "bgp": {
                "mode": "mp_bgp" if bgp.mp_bgp else "independent",
                "sessions": serialized_sessions,
                "extended_next_hop": bgp.mp_bgp,
            },
        }
        # Keep the legacy top-level transport fields for WireGuard route hooks
        # and older renderers while the BIRD source uses explicit sessions.
        for session in serialized_sessions:
            if session["transport"] == BgpTransportMode.ipv6_link_local:
                result["lla"] = session["neighbor"]
            elif "dst" not in result:
                result["dst"] = session["neighbor"]
                result["src"] = session["source"]
        return result

    @staticmethod
    def normalized_sessions(data: dict[str, Any]) -> tuple[dict, list[dict]]:
        """Read legacy files without rewriting them. Keep explicit session overrides."""
        bgp = deepcopy(data.get("bgp") or {})
        sessions = bgp.get("sessions") or []
        if not sessions:
            address = (
                data.get("dst") or data.get("lla") or (data.get("neighbor") or {}).get("address")
            )
            if not address:
                raise ValueError("missing peer neighbor")
            ip = ipaddress.ip_address(address)
            extended = bgp.get(
                "extended_next_hop", (data.get("ipv4") or {}).get("extended_next_hop", False)
            )
            family = f"ipv{ip.version}"
            sessions = [
                dict(
                    name="mp-bgp" if extended else family,
                    neighbor=address,
                    address_families=["ipv4", "ipv6"] if extended else [family],
                    extended_next_hop=extended,
                )
            ]
        for item in sessions:
            ip = ipaddress.ip_address(item["neighbor"])
            item.setdefault(
                "transport",
                "ipv6_link_local" if ip.version == 6 and ip.is_link_local else f"ipv{ip.version}",
            )
            if item["transport"] == "ipv6_link_local":
                item.setdefault(
                    "interface", data.get("wireguard", {}).get("interface", f"dn42_{data['asn']}")
                )
            item.setdefault(
                "name", "mp-bgp" if len(item["address_families"]) == 2 else f"ipv{ip.version}"
            )
        mp = len(sessions) == 1 and set(sessions[0]["address_families"]) == {"ipv4", "ipv6"}
        bgp.update(
            mode="mp_bgp" if mp else "independent",
            sessions=sessions,
            extended_next_hop=any(
                item.get("extended_next_hop", bgp.get("extended_next_hop", False))
                for item in sessions
            ),
        )
        return bgp, sessions

    @classmethod
    def editable_bgp(cls, data: dict[str, Any]) -> dict[str, Any]:
        bgp, sessions = cls.normalized_sessions(data)
        fields: dict[str, Any] = dict(
            mp_bgp=bgp["mode"] == "mp_bgp", ipv4_enabled=False, ipv6_enabled=False
        )
        for item in sessions:
            if item["transport"] == "ipv4":
                fields.update(ipv4_enabled=True, ipv4_address=item["neighbor"])
            elif item["transport"] == "ipv6_link_local":
                fields.update(
                    ipv6_enabled=True,
                    ipv6_mode="link_local",
                    ipv6_link_local_address=item["neighbor"],
                )
            else:
                fields.update(ipv6_enabled=True, ipv6_mode="global", ipv6_address=item["neighbor"])
        return fields

    def peer_to_response(self, node: str, asn: int, data: dict[str, Any]) -> PeerResponse:
        wg = data.get("wireguard") or {}
        bgp, sessions = self.normalized_sessions(data)
        fields = self.editable_bgp(data)
        response_bgp = {**bgp, **fields}
        first = sessions[0]
        transport = BgpTransport(mode=first["transport"], remote_address=first["neighbor"])
        families = list(dict.fromkeys(f for item in sessions for f in item["address_families"]))
        if fields["mp_bgp"] or len(sessions) > 1:
            prefix = "mp_bgp" if fields["mp_bgp"] else "dual"
            session_mode = BgpSessionMode(f"{prefix}_ipv6_{fields.get('ipv6_mode', 'global')}")
        else:
            session_mode = BgpSessionMode(families[0])
        return PeerResponse(
            node=node,
            asn=asn,
            description=data.get("description"),
            wireguard_public_key=wg.get("public_key", ""),
            wireguard_endpoint=wg.get("endpoint"),
            listen_port=int(wg.get("listen_port") or self.allocated_listen_port(node, asn, data)),
            mtu=int(wg.get("mtu", 1420)),
            bgp_transport=transport,
            address_families=families,
            extended_next_hop=bool(bgp.get("extended_next_hop", False)),
            session_mode=session_mode,
            bgp=response_bgp,
            connection_info=PeerConnectionInfo.model_validate(
                self.connection_info(node, asn, transport, data)
            ),
        )

    def _validate_node_id(self, node: str) -> None:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", node):
            raise ValueError("invalid node id")
