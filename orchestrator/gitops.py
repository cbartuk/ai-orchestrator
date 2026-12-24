"""Git plumbing. Works on trees through a private index, so hooks never run and
nothing is staged by accident."""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from .errors import GitError

_SAFE = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false",
         "-c", "gc.auto=0", "-c", "core.quotePath=false"]
_IDENTITY = {"GIT_AUTHOR_NAME": "ai-orchestrator", "GIT_AUTHOR_EMAIL": "orchestrator@localhost",
             "GIT_COMMITTER_NAME": "ai-orchestrator", "GIT_COMMITTER_EMAIL": "orchestrator@localhost"}


class Git:
    def __init__(self, path: Path):
        self.path = Path(path)

    def run(self, *args: str, index: str | None = None, stdin: str | None = None,
            check: bool = True) -> str:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(_IDENTITY, GIT_TERMINAL_PROMPT="0", GIT_LITERAL_PATHSPECS="1", LC_ALL="C")
        if index:
            env["GIT_INDEX_FILE"] = index
        try:
            done = subprocess.run(["git", *_SAFE, *args], cwd=self.path, env=env, timeout=300,
                                  input=(stdin or "").encode("utf-8", "surrogateescape"), capture_output=True)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GitError(f"git {args[0]}: {exc}") from exc
        out = done.stdout.decode("utf-8", "surrogateescape")
        if check and done.returncode:
            detail = done.stderr.decode("utf-8", "replace").strip()[:500]
            raise GitError(f"git {args[0]} başarısız: {detail}")
        return out

    def toplevel(self) -> Path:
        return Path(self.run("rev-parse", "--show-toplevel").strip()).resolve()

    def common_dir(self) -> Path:
        return Path(self.run("rev-parse", "--path-format=absolute", "--git-common-dir").strip()).resolve()

    def commit_of(self, rev: str) -> str:
        return self.run("rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").strip()

    def head(self) -> str:
        return self.commit_of("HEAD")

    def branch(self) -> str:
        return self.run("symbolic-ref", "--short", "HEAD", check=False).strip()

    def is_dirty(self) -> bool:
        self._refuse_nested()
        return bool(self.run("status", "--porcelain", "-z", "--untracked-files=all"))

    def is_ancestor(self, old: str, new: str) -> bool:
        return self.run("merge-base", old, new, check=False).strip() == old

    def exists(self, commit: str, path: str) -> bool:
        path = path.removeprefix("./").rstrip("/")
        return bool(self.run("ls-tree", "-z", commit, "--", path, check=False))

    def read(self, commit: str, path: str) -> str:
        """Content of a file in a commit; empty if it does not exist there."""
        return self.run("cat-file", "blob", f"{commit}:{path}", check=False)

    def add_worktree(self, path: Path, branch: str, commit: str) -> None:
        self.run("worktree", "add", "-b", branch, str(path), commit)

    # --- working tree as a tree object ---------------------------------------------------

    def _refuse_nested(self) -> None:
        """A submodule directory of the run's worktree is empty. A repository in it was made by code from the
        worktree, and Git would run `status` in there with the filter commands of its configuration."""
        if not (self.path / ".git").is_file():
            return  # an operator's own checkout
        for entry in self.run("ls-tree", "-r", "-z", "HEAD").split("\0"):
            meta, _, path = entry.partition("\t")
            if meta.startswith("160000 ") and os.path.lexists(self.path / path / ".git"):
                raise GitError(f"alt modül dizininde beklenmeyen bir Git deposu var: {path}")

    def _with_index(self, action):
        self._refuse_nested()
        with tempfile.TemporaryDirectory(prefix="orch-index-") as tmp:
            index = os.path.join(tmp, "index")
            self.run("read-tree", "HEAD", index=index)
            self.run("add", "-A", index=index)
            return action(index)

    def snapshot(self) -> str:
        """Tree hash of all non-ignored content; doubles as a fingerprint."""
        return self._with_index(lambda index: self.run("write-tree", index=index).strip())

    def tree_of(self, commit: str) -> str:
        return self.run("rev-parse", "--verify", f"{commit}^{{tree}}").strip()

    def restore(self, tree: str) -> None:
        """Make the working files equal to tree. Ignored files are untouched."""
        self._with_index(lambda index: self.run("read-tree", "--reset", "-u", tree, index=index))
        self.run("read-tree", "HEAD")
        self.run("update-index", "-q", "--refresh", check=False)

    def revert_paths(self, paths: list[str], source: str = "HEAD") -> None:
        """Give these paths the content they have in source (a commit or tree); absent there = removed."""
        self._with_index(lambda index: self.run(
            "restore", f"--source={source}", "--staged", "--worktree", "--pathspec-from-file=-",
            "--pathspec-file-nul", index=index, stdin="\0".join(paths)))

    def ignored(self) -> list[str]:
        """Ignored files and directories in the worktree; whole ignored directories are one entry."""
        self._refuse_nested()
        raw = self.run("status", "--porcelain", "-z", "--ignored=traditional", "--untracked-files=normal")
        return [entry[3:].rstrip("/") for entry in raw.split("\0") if entry.startswith("!! ")]

    def changed_paths(self, old: str, new: str) -> list[str]:
        return [path for _, _, path in self.changes(self.tree_of(old), self.tree_of(new))]

    def changes(self, old: str, new: str) -> list[tuple[str, str, str]]:
        """[(status, new_mode, path)] with renames reported as delete + add."""
        raw = self.run("diff-tree", "-r", "-z", "--no-renames", old, new).split("\0")
        out = []
        for meta, path in zip(raw[::2], raw[1::2]):
            _, mode, _, _, status = meta.split(" ")
            out.append((status, mode, path))
        return out

    def commit_tree(self, tree: str, parent: str, message: str) -> str:
        return self.run("commit-tree", tree, "-p", parent, "-F", "-", stdin=message).strip()

    def advance(self, branch: str, new: str, old: str) -> None:
        self.run("update-ref", f"refs/heads/{branch}", new, old)
        self.run("read-tree", new)
        self.run("update-index", "-q", "--refresh", check=False)

    def merged_tree(self, ours: str, theirs: str) -> str | None:
        """Tree of a clean three-way merge, or None on conflicts. Touches neither files nor branches."""
        lines = self.run("merge-tree", "--write-tree", "--no-messages", ours, theirs, check=False).split()
        return lines[0] if len(lines) == 1 else None

    def keep_ref(self, name: str, commit: str) -> None:
        self.run("update-ref", name, commit)

    def refs(self, prefix: str) -> dict[str, str]:
        """{reference: tree} for all references to commits below prefix."""
        return dict(line.split(" ") for line in self.run(
            "for-each-ref", "--format=%(refname) %(tree)", prefix).splitlines())

    def message(self, commit: str) -> str:
        return self.run("log", "-1", "--format=%B", commit)

    def parent(self, commit: str) -> str:
        return self.run("rev-parse", "--verify", f"{commit}^", check=False).strip()

    def log(self, base: str, head: str) -> list[str]:
        return self.run("log", "--reverse", "--format=%h %s", f"{base}..{head}").splitlines()

    def rev_list(self, base: str, head: str) -> list[str]:
        return self.run("rev-list", "--reverse", f"{base}..{head}").split()
