from __future__ import annotations

import logging
import re

from autopeer.adapters.ansible import AnsibleRunner
from autopeer.adapters.git import GitClient, GitError
from autopeer.adapters.repository import ConfigRepository
from autopeer.core.config import Settings
from autopeer.db.sync import SyncStore
from autopeer.domain.errors import AutopeerError, PeeringDisabledError
from autopeer.domain.job import JobRecord, JobStatus
from autopeer.domain.peer import validate_dn42_autopeer_asn
from autopeer.services.peer_service import PeerService

LOG = logging.getLogger(__name__)


class SyncService:
    def __init__(self, settings: Settings, store: SyncStore):
        self.settings = settings
        self.store = store
        self.git = GitClient(settings)
        self.runner = AnsibleRunner(settings)

    def reconcile(self) -> str:
        """Confirm any interrupted publication, then discover external peer edits."""
        head = self.git.refresh()
        job = self.store.committing()
        candidate = job.result.get("candidate") if job else None
        if job and (
            not isinstance(candidate, str)
            or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", candidate)
            or not job.node
            or not job.peer_asn
            or job.result.get("state") not in ("present", "absent")
            or job.result.get("mode") not in ("local", "git", "deploy")
            or not self.git.contains(candidate, head)
        ):
            self.store.update(
                job.id,
                status=JobStatus.failed,
                error="Git publication was not confirmed. Please resubmit.",
            )
            job = None
        before = self.store.cursor()
        if before == head and not job:
            return head
        repo = ConfigRepository(self.git.root)
        enabled = {n.id for n in repo.list_nodes() if n.peering_enabled}
        # First run only establishes a baseline. Never mass-deploy existing peers.
        changed = set(self.git.changes(before, head)) if before else set()
        if job:
            key = (job.node, job.peer_asn)
            assert isinstance(candidate, str)
            if key not in set(self.git.changes(candidate, head)):
                changed.add(key)
            else:
                self.store.update(
                    job.id,
                    status=JobStatus.superseded,
                    result={"commit_sha": candidate},
                )
                job = None
        changes = {}
        for node, asn in changed:
            if node not in enabled:
                continue
            try:
                validate_dn42_autopeer_asn(asn)
            except ValueError:
                continue
            changes[node, asn] = "present" if repo.read_peer(node, asn) is not None else "absent"
        self.store.checkpoint(head, changes, enabled, self.settings.sync_mode == "deploy", job)
        return head

    def submit(self, job: JobRecord, head: str):
        self.store.update(job.id, status=JobStatus.validating)
        node, asn = job.node, job.peer_asn
        if (
            not node
            or not asn
            or (
                job.requested_by_asn != asn and job.requested_by_asn not in self.settings.admin_asns
            )
        ):
            raise AutopeerError("peer ownership mismatch")
        operation = job.payload["operation"]
        if (
            job.kind != operation + "_peer"
            or node != job.payload["node"]
            or asn != job.payload["asn"]
        ):
            raise ValueError("job scope mismatch")
        state = "absent" if operation == "delete" else "present"
        with self.git.checkout(head) as root:
            service = PeerService(self.settings.model_copy(update={"config_repo_path": root}))
            path = service.prepare(operation, node, asn, job.payload["data"])
            self.runner.run(root, node, asn, state, "validate")
            revision = self.git.commit(root, path, f"autopeer({node}): {operation} AS{asn}")
            self.store.update(
                job.id,
                status=JobStatus.committing,
                result=dict(candidate=revision, state=state, mode=self.settings.sync_mode),
            )
            if revision != head:
                self.git.publish(revision)

    def deploy(self, item: dict):
        node, asn, state = item["node"], item["asn"], item["desired_state"]
        try:
            # Recheck current policy, but use the immutable peer revision for templates.
            if not any(
                n.id == node and n.peering_enabled
                for n in ConfigRepository(self.git.root).list_nodes()
            ):
                raise PeeringDisabledError("peering disabled")
            with self.git.checkout(item["desired_revision"]) as root:
                if item["status"] == "synced":
                    self.runner.run(root, node, asn, state, "inspect")
                else:
                    self.store.progress(item, "applying")
                    self.runner.run(root, node, asn, state, "validate")
                    self.runner.run(root, node, asn, state, "apply")
            self.store.progress(item, "synced", self.settings.inspect_seconds)
        except PeeringDisabledError:
            LOG.warning("Peering disabled on %s; cancelling AS%s sync", node, asn)
            self.store.cancel(node, asn)
        except Exception:
            LOG.exception("Peer sync failed on %s AS%s", node, asn)
            delay = (30, 120, 600, 1800)[min(item["attempts"], 3)]
            self.store.progress(item, "retrying", delay, "Peer deployment or verification failed")

    def tick(self, periodic=False):
        # Resolve unknown push outcomes before accepting another mutation.
        pending = self.store.committing()
        due = self.settings.sync_mode == "deploy" and self.store.due()
        if not pending and not periodic and not due and not self.store.has_queued():
            return
        head = self.reconcile()
        job = self.store.claim_next()
        if job:
            try:
                self.submit(job, head)
            except Exception as exc:
                LOG.exception("Mutation failed for %s", job.id)
                if self.store.get(job.id).status != JobStatus.committing:
                    self.store.update(
                        job.id,
                        status=JobStatus.failed,
                        error=str(exc)
                        if isinstance(exc, (AutopeerError, GitError))
                        else "Peer validation or commit failed",
                    )
            self.reconcile()
        if self.settings.sync_mode == "deploy" and (item := self.store.due()):
            self.deploy(item)
