from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from autopeer.api.routes.admin import admin_node_peer_status, get_admin_peer
from autopeer.core.security import Principal
from autopeer.domain.errors import NotFoundError


class FakePeerService:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls = []

    def get_peer(self, node, asn, principal):
        self.calls.append((node, asn, principal))
        if self.error is not None:
            raise self.error
        return self.result


def test_get_admin_peer_requires_admin():
    service = FakePeerService(result={"asn": 4242420001})

    with pytest.raises(HTTPException) as exc_info:
        get_admin_peer("fra01", 4242420001, Principal(asn=4242420002), service)

    assert exc_info.value.status_code == 403
    assert service.calls == []


def test_get_admin_peer_delegates_to_service():
    principal = Principal(asn=4242420002, role="admin")
    service = FakePeerService(result={"asn": 4242420001})

    result = get_admin_peer("fra01", 4242420001, principal, service)

    assert result == {"asn": 4242420001}
    assert service.calls == [("fra01", 4242420001, principal)]


def test_get_admin_peer_maps_not_found_to_404():
    service = FakePeerService(error=NotFoundError("peer not found"))

    with pytest.raises(HTTPException) as exc_info:
        get_admin_peer("fra01", 4242420001, Principal(asn=1, role="admin"), service)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "peer not found"


class FakeListPeerService:
    def __init__(self, peers_by_node):
        self.peers_by_node = peers_by_node

    def list_nodes(self):
        return [SimpleNamespace(id=node) for node in self.peers_by_node]

    def list_peers_for_principal(self, node, principal):
        return self.peers_by_node[node]


class FakeBatchMetricsService:
    def __init__(self):
        self.calls = []

    def statuses_for_node(self, node, asns):
        self.calls.append((node, set(asns)))
        return [{"asn": asn} for asn in sorted(asns)]


def test_admin_node_peer_status_requires_admin():
    metrics = FakeBatchMetricsService()

    with pytest.raises(HTTPException) as exc_info:
        admin_node_peer_status("hkg02", Principal(asn=4242420002), FakeListPeerService({}), metrics)

    assert exc_info.value.status_code == 403
    assert metrics.calls == []


def test_admin_node_peer_status_scopes_asns_to_the_node():
    principal = Principal(asn=4242420001, role="admin")
    peers = FakeListPeerService(
        {
            "fra01": [SimpleNamespace(asn=4242420002), SimpleNamespace(asn=4242420003)],
            "hkg02": [SimpleNamespace(asn=4242420003)],
        }
    )
    metrics = FakeBatchMetricsService()

    result = admin_node_peer_status("hkg02", principal, peers, metrics)

    # Only hkg02's own ASNs, not the union across every node.
    assert metrics.calls == [("hkg02", {4242420003})]
    assert [item["asn"] for item in result] == [4242420003]


def test_admin_node_peer_status_passes_an_empty_node_through():
    """A node with no peers is a valid answer, not an error or a whole-cluster scan."""
    principal = Principal(asn=4242420001, role="admin")
    metrics = FakeBatchMetricsService()

    result = admin_node_peer_status("fra01", principal, FakeListPeerService({"fra01": []}), metrics)

    assert metrics.calls == [("fra01", set())]
    assert result == []
