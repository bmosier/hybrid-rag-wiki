"""Git sources: change detection, a local mirror, and file contents at a commit.

Git is the watermark (wiki-search-plan §4.1). The changed set is
``git diff --name-status <watermark>..<head>``, a path missing from the tree
is a tombstone, and the per-file "last touched" date that the staleness pass
checks ``verified`` against comes from ``git log`` -- no clone of history is
needed beyond what the mirror already holds.

Credentials never go in a URL or on a command line. An HTTPS token travels as
an ``http.extraHeader`` through ``GIT_CONFIG_*`` environment variables, which
``ps`` does not show and which reach only the git child process.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class SourceConfig:
    id: str
    uri: str
    ref: str = "main"
    include: list[str] = field(default_factory=lambda: ["**/*.md", "**/*.tsv"])
    exclude: list[str] = field(default_factory=list)
    catalogue: str | None = None    # a markdown file describing the others (infra-docs: CLAUDE.md)
    registry: str | None = None     # the TSV that is the source's CMDB (infra-docs: docs/registry.tsv)
    meta: list[str] = field(default_factory=list)   # globs: about the corpus itself, never answer context
    web_url: str | None = None      # e.g. https://git.example.com/your-org/infra-docs
    token_env: str | None = None    # env var holding an HTTPS token, if any
    ssh_key_env: str | None = None  # env var holding a path to a deploy key, if any


@dataclass
class FileEntry:
    path: str
    blob: str
    size: int


@dataclass
class Change:
    status: str   # A M D R
    path: str
    old_path: str | None = None


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """``**`` spans directories, ``*`` and ``?`` do not. ``docs/**`` matches all below."""
    out, i = [], 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("^" + "".join(out) + "$")


class Matcher:
    def __init__(self, include: list[str], exclude: list[str]) -> None:
        self.inc = [glob_to_regex(p) for p in include]
        self.exc = [glob_to_regex(p) for p in exclude]

    def __call__(self, path: str) -> bool:
        return any(r.match(path) for r in self.inc) and not any(r.match(path) for r in self.exc)


class GitError(RuntimeError):
    pass


class GitSource:
    def __init__(self, cfg: SourceConfig, cache_dir: str | Path) -> None:
        self.cfg = cfg
        self.dir = Path(cache_dir) / f"{cfg.id}.git"
        self.match = Matcher(cfg.include, cfg.exclude)

    # --- plumbing -----------------------------------------------------------

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        key = os.environ.get(self.cfg.ssh_key_env) if self.cfg.ssh_key_env else None
        if key:
            # A read-only deploy key and a PINNED host key: StrictHostKeyChecking
            # stays on, the known_hosts file ships with the deployment.
            known = os.environ.get("ZARA_KNOWN_HOSTS", "/etc/zara/known_hosts")
            env["GIT_SSH_COMMAND"] = (f"ssh -i {key} -o IdentitiesOnly=yes -o BatchMode=yes "
                                      f"-o UserKnownHostsFile={known} -o StrictHostKeyChecking=yes")
        token = os.environ.get(self.cfg.token_env) if self.cfg.token_env else None
        if token:
            env["GIT_CONFIG_COUNT"] = "1"
            env["GIT_CONFIG_KEY_0"] = "http.extraHeader"
            env["GIT_CONFIG_VALUE_0"] = f"Authorization: token {token}"
        return env

    def _git(self, *args: str, cwd: Path | None = None, input: bytes | None = None,
             timeout: int = 120) -> bytes:
        proc = subprocess.run(["git", *args], cwd=cwd, input=input, env=self._env(),
                              capture_output=True, timeout=timeout)
        if proc.returncode != 0:
            err = proc.stderr.decode(errors="replace").strip()
            raise GitError(f"git {' '.join(args[:2])} failed: {err[-500:]}")
        return proc.stdout

    # --- remote ---------------------------------------------------------------

    def remote_head(self) -> str:
        """One ref lookup against the remote -- what source-watch runs every 5 minutes."""
        out = self._git("ls-remote", self.cfg.uri, f"refs/heads/{self.cfg.ref}",
                        timeout=30).decode().split()
        if not out:
            raise GitError(f"{self.cfg.uri} has no branch {self.cfg.ref!r}")
        return out[0]

    def sync(self) -> str:
        """Fetch the branch into a bare mirror; returns the head sha."""
        if not (self.dir / "HEAD").exists():
            self.dir.parent.mkdir(parents=True, exist_ok=True)
            self._git("init", "--bare", "-q", str(self.dir))
        ref = f"refs/heads/{self.cfg.ref}"
        self._git("fetch", "-q", "--prune", "--no-tags", self.cfg.uri,
                  f"+{ref}:{ref}", cwd=self.dir, timeout=600)
        return self._git("rev-parse", ref, cwd=self.dir).decode().strip()

    # --- content --------------------------------------------------------------

    def files(self, sha: str) -> list[FileEntry]:
        out = self._git("ls-tree", "-r", "-l", "-z", sha, cwd=self.dir)
        entries = []
        for rec in out.split(b"\0"):
            if not rec:
                continue
            meta, path = rec.split(b"\t", 1)
            mode, typ, blob, size = meta.split()
            p = path.decode()
            if typ == b"blob" and self.match(p):
                entries.append(FileEntry(p, blob.decode(), int(size) if size != b"-" else 0))
        return entries

    def read(self, sha: str, path: str) -> str:
        return self._git("show", f"{sha}:{path}", cwd=self.dir).decode("utf-8", errors="replace")

    def read_many(self, sha: str, paths: list[str]) -> dict[str, str]:
        """``git cat-file --batch``: one process for the whole changed set."""
        if not paths:
            return {}
        req = "".join(f"{sha}:{p}\n" for p in paths).encode()
        out = self._git("cat-file", "--batch", cwd=self.dir, input=req)
        result, pos = {}, 0
        for p in paths:
            nl = out.index(b"\n", pos)
            header = out[pos:nl].decode()
            pos = nl + 1
            if header.endswith("missing"):
                continue
            size = int(header.split()[2])
            result[p] = out[pos:pos + size].decode("utf-8", errors="replace")
            pos += size + 1
        return result

    def diff(self, old: str, new: str) -> list[Change]:
        out = self._git("diff", "--name-status", "-z", "--no-renames", old, new, cwd=self.dir)
        parts = [p.decode() for p in out.split(b"\0") if p]
        changes = []
        for i in range(0, len(parts) - 1, 2):
            status, path = parts[i][0], parts[i + 1]
            if self.match(path):
                changes.append(Change(status, path))
        return changes

    def has_commit(self, sha: str) -> bool:
        try:
            self._git("cat-file", "-e", f"{sha}^{{commit}}", cwd=self.dir)
            return True
        except GitError:
            return False

    def last_commits(self, sha: str, paths: list[str]) -> dict[str, tuple[str, str]]:
        """path → (commit sha, committer ISO date) of the last commit touching it.

        One ``git log`` walk for the whole set rather than a process per file.
        """
        want = set(paths)
        found: dict[str, tuple[str, str]] = {}
        if not want:
            return found
        out = self._git("log", "--format=%x00%H %cI", "--name-only", "--no-renames", sha,
                        "--", *sorted(want), cwd=self.dir, timeout=300).decode()
        commit = None
        for line in out.splitlines():
            if line.startswith("\0"):
                h, date = line[1:].split(" ", 1)
                commit = (h, date)
            elif line and commit and line in want and line not in found:
                found[line] = commit
                if len(found) == len(want):
                    break
        return found

    def blame_dates(self, sha: str, path: str) -> list[str]:
        """The committer date (YYYY-MM-DD) of every line of ``path`` at ``sha``.

        This is ``chunk.asserted_at``: when the statement a chunk makes was
        written down. Newer notes in registry.tsv contradict older ones, and
        without this nothing in ranking can prefer the newer (ADR 0001).
        """
        out = self._git("blame", "--porcelain", "-w", sha, "--", path,
                        cwd=self.dir, timeout=120).decode("utf-8", errors="replace")
        times: dict[str, str] = {}
        dates: list[str] = []
        current = None
        from datetime import datetime, timezone
        for line in out.split("\n"):
            if not line:
                continue
            if line.startswith("\t"):
                dates.append(times.get(current or "", ""))
                continue
            head = line.split(" ")
            if len(head[0]) == 40 and all(c in "0123456789abcdef" for c in head[0]):
                current = head[0]
            elif head[0] == "committer-time" and current:
                ts = datetime.fromtimestamp(int(head[1]), tz=timezone.utc)
                times[current] = ts.date().isoformat()
        return dates

    def commit_info(self, sha: str) -> tuple[str, str]:
        out = self._git("log", "-1", "--format=%cI%x00%s", sha, cwd=self.dir).decode().strip()
        date, _, subject = out.partition("\0")
        return date, subject
