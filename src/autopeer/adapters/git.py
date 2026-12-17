from __future__ import annotations

import fcntl
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from autopeer.core.config import Settings

PEER_PATH = re.compile(
    r"ansible/host_vars/([A-Za-z0-9][A-Za-z0-9_-]*)/dn42-peers/([1-9][0-9]{0,9})\.yml"
)


class GitError(RuntimeError):
    pass


class GitClient:
    """Only confirmed revisions enter the shared checkout. Never push its local branch."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.root = settings.config_repo_path.resolve()
        self.branch = settings.git_branch

    def run(self, *args: str, cwd: Path | None = None, allowed=(0,)) -> str:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd or self.root,
            text=True,
            capture_output=True,
            timeout=self.settings.command_timeout_seconds,
        )
        if result.returncode not in allowed:
            raise GitError(f"git {args[0]} failed (exit {result.returncode})")
        return result.stdout.rstrip("\n")

    def contains(self, revision: str, head: str) -> bool:
        # A failed push can leave a detached commit that is later garbage collected.
        if not self.run("rev-parse", "--verify", "--quiet", revision + "^{commit}", allowed=(0, 1)):
            return False
        return self.run("merge-base", revision, head) == revision

    def fast_forward(self, revision: str):
        with self.settings.database_path.with_suffix(".checkout.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.run("merge", "--ff-only", revision)

    def refresh(self) -> str:
        if self.run("status", "--porcelain", "--untracked-files=all"):
            raise GitError("config checkout must be clean")
        head = self.run("rev-parse", "HEAD")
        if self.settings.sync_mode == "local":
            return head
        if self.run("branch", "--show-current") != self.branch:
            raise GitError("wrong branch in dedicated checkout")
        self.run("fetch", "--no-tags", "origin", f"refs/heads/{self.branch}")
        remote = self.run("rev-parse", "FETCH_HEAD")
        if head != remote:
            if not self.contains(head, remote):
                raise GitError("checkout ahead or diverged, refusing to publish")
            self.fast_forward(remote)
        return remote

    @contextmanager
    def checkout(self, revision: str):
        with tempfile.TemporaryDirectory(prefix="autopeer-") as temp:
            root = Path(temp) / "tree"
            self.run("worktree", "add", "--detach", str(root), revision)
            try:
                yield root
            finally:
                self.run("worktree", "remove", "--force", str(root))

    def commit(self, root: Path, path: Path, message: str) -> str:
        relative = path.relative_to(root).as_posix()
        if not PEER_PATH.fullmatch(relative):
            raise ValueError("unexpected peer path")
        self.run("add", "--", relative, cwd=root)
        staged = self.run("diff", "--cached", "--name-only", cwd=root)
        if not staged:
            return self.run("rev-parse", "HEAD", cwd=root)
        if staged != relative:
            raise GitError("unexpected changes in candidate")
        self.run(
            "-c",
            f"user.name={self.settings.git_author_name}",
            "-c",
            f"user.email={self.settings.git_author_email}",
            "commit",
            "-m",
            message,
            cwd=root,
        )
        return self.run("rev-parse", "HEAD", cwd=root)

    def publish(self, revision: str):
        if self.settings.sync_mode == "local":
            self.fast_forward(revision)
        else:
            self.run("push", "origin", f"{revision}:refs/heads/{self.branch}")

    def changes(self, before: str, after: str):
        if not self.contains(before, after):
            raise GitError("sync cursor diverged from branch")
        names = self.run(
            "diff", "--no-renames", "--name-only", "-z", before, after, "--", "ansible/host_vars"
        )
        for name in names.split("\0"):
            if match := PEER_PATH.fullmatch(name):
                yield match[1], int(match[2])
