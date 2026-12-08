"""Scoped file and Git inspection tools, with mutations gated by an authorized edit turn."""

import contextlib
import hashlib
import itertools
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
from pathlib import Path

from review_git import GitActionError, WorktreeGit, interrupted

SENSITIVE_NAMES = re.compile(
    r"(^|/)(?:\.env[^/]*|\.npmrc|\.netrc|\.pypirc|\.git-credentials|\.dockercfg|\.docker/config\.json|"
    r"id_(?:rsa|dsa|ecdsa|ed25519)|[^/]*(?:secret|credential|private[-_]?key)[^/]*)(?:/|$)|"
    r"\.(?:pem|key|pfx|p12|jks|keystore|kdbx)$", re.IGNORECASE,
)
PRIVATE_DIRS = {".git", ".pi", ".ssh", ".aws", ".gnupg", ".docker", "node_modules"}
TEXT_LIMIT = 2 * 1024 * 1024
PAGE_LINES = 150
OUTPUT_CHARS = 15_000


class RepoError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise RepoError(message)


def permitted(path):
    return (isinstance(path, str) and 0 < len(path) <= 1024 and not re.search(r"[\x00-\x1f\x7f\\]", path)
            and not any(p in {"", ".", ".."} or p.casefold() in PRIVATE_DIRS for p in path.split("/"))
            and SENSITIVE_NAMES.search(path) is None)


def checked_path(value):
    require(permitted(value), "Use a repository-relative path without traversal or private files.")
    return value


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def decode(raw):
    require(len(raw) <= TEXT_LIMIT and b"\x00" not in raw, "Only text files up to 2 MiB are supported.")
    try:
        return raw.decode("utf-8")
    except UnicodeError as e:
        raise RepoError("Only UTF-8 text files are supported.") from e


@contextlib.contextmanager
def parent_at(root, path, *, create=False):
    parts = checked_path(path).split("/")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in parts[:-1]:
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, dir_fd=fd)
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, parts[-1]
    finally:
        os.close(fd)


def read_at(fd, name):
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as file:
        info = os.fstat(file.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Only ordinary files inside this worktree are accessible.")
        require(info.st_size <= TEXT_LIMIT, "Only text files up to 2 MiB are supported.")
        return file.read(TEXT_LIMIT + 1), info


def same_file(a, b):
    return (a.st_dev, a.st_ino, a.st_size, a.st_mtime_ns, a.st_ctime_ns) == (b.st_dev, b.st_ino, b.st_size, b.st_mtime_ns, b.st_ctime_ns)


def write_at(fd, name, content, previous=None):
    require(len(content) <= TEXT_LIMIT and b"\x00" not in content, "Only text files up to 2 MiB are supported.")
    temp = f".herdr-edit-{secrets.token_hex(8)}"
    mode = stat.S_IMODE(previous.st_mode) & 0o777 if previous else 0o644
    with os.fdopen(os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode, dir_fd=fd), "wb") as file:
        try:
            if previous:
                os.fchmod(file.fileno(), mode)
            file.write(content)
            file.flush()
            if previous:
                require(same_file(previous, os.stat(name, dir_fd=fd, follow_symlinks=False)), "File changed during the edit; read it again.")
                os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
            else:
                os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=fd)


class Repository:
    def __init__(self, scope):
        self.live = scope["kind"] == "worktree"
        require(self.live or scope["kind"] == "pinned", "Invalid repository scope.")
        self.root = Path(scope["root"])
        self.writable = self.live and scope.get("writable") is True
        require(self.root.is_absolute() and not self.root.is_symlink(), "The configured checkout is not available.")
        self.scope = scope
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1")
        if self.live:
            top = Path(os.fsdecode(self.git("rev-parse", "--show-toplevel")).rstrip("\n"))
            common = Path(os.fsdecode(self.git("rev-parse", "--path-format=absolute", "--git-common-dir")).rstrip("\n"))
            require(top.resolve() == self.root.resolve() and str(common.resolve()) == scope.get("common"),
                    "The worktree no longer belongs to this review repository.")

    def argv(self, *args):
        return ["git", "--no-pager", "-C", str(self.root), "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                "-c", "grep.recurseSubmodules=false", *args]

    def git(self, *args):
        result = subprocess.run(self.argv(*args), env=self.env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8)
        require(result.returncode == 0, "The requested Git object is unavailable.")
        return result.stdout

    def revision(self, args):
        side = args.get("revision", "head")
        if self.live:
            require(side == "head", "This chat reads the live worktree, not a pinned revision.")
            return None
        require(side in ("head", "base"), "Choose head or base.")
        rev = self.scope[side]
        require(re.fullmatch(r"[0-9a-f]{40,64}", rev), "Invalid pinned Git revision.")
        return rev

    def file_exists(self, path):
        try:
            with parent_at(self.root, path) as (fd, name):
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                return stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        except OSError:
            return False

    @staticmethod
    def tree_entry(line):
        info, path = line.split(b"\t", 1)
        mode, _, oid = info.split()
        return os.fsdecode(path), oid.decode(), mode in {b"100644", b"100755"}

    def paths(self, rev):
        if self.live:
            paths = set(self.git("ls-files", "-co", "--exclude-standard", "-z").split(b"\0"))
            for raw in sorted(paths):
                path = os.fsdecode(raw)
                if permitted(path) and self.file_exists(path):
                    yield path
        else:
            for item in self.git("ls-tree", "-r", "-z", rev).split(b"\0"):
                if item:
                    path, _, regular = self.tree_entry(item)
                    if regular and permitted(path):
                        yield path

    def read(self, rev, path):
        if self.live:
            with parent_at(self.root, path) as (fd, name):
                return read_at(fd, name)[0]
        entry = self.git("--literal-pathspecs", "ls-tree", "-z", rev, "--", path)
        require(bool(entry), "File is not tracked at this revision.")
        listed, oid, regular = self.tree_entry(entry.split(b"\0", 1)[0])
        require(regular and listed == path, "Only regular files tracked at this revision can be read.")
        require(int(self.git("cat-file", "-s", oid)) <= TEXT_LIMIT, "Only text files up to 2 MiB are supported.")
        return self.git("cat-file", "blob", oid)

    def search(self, rev, query, prefix):
        require(isinstance(query, str) and 0 < len(query) <= 300 and not any(c in query for c in "\r\n\x00"),
                "Search for a non-empty literal on one line.")
        cmd = ["--literal-pathspecs", "grep", "-n", "-I", "-F", "-z", "--no-color", "--no-textconv", "-e", query]
        cmd += [rev] if rev else ["--untracked", "--exclude-standard"]
        cmd += ["--", prefix] if prefix else ["--"]
        matches = []
        checked = {}
        clipped = False
        with subprocess.Popen(self.argv(*cmd), env=self.env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                assert proc.stdout is not None
                for row in proc.stdout:
                    fields = row.rstrip(b"\n").split(b"\0", 2)
                    if len(fields) != 3 or not fields[1].isdigit():
                        continue
                    path = os.fsdecode(fields[0]).removeprefix(f"{rev}:") if rev else os.fsdecode(fields[0])
                    if not permitted(path) or not path.startswith(prefix):
                        continue
                    if self.live:
                        if path not in checked:
                            checked[path] = self.file_exists(path)
                        if not checked[path]:
                            continue
                    matches.append({"path": path, "line": int(fields[1]), "text": fields[2][:600].decode("utf-8", errors="replace")})
                    if len(matches) >= 30:
                        clipped = True
                        break
                if not clipped:
                    require(proc.wait(timeout=2) in (0, 1), "Git could not search this checkout.")
            finally:
                if proc.poll() is None:
                    proc.kill()
        return {"matches": matches, "limitReached": clipped}

    def mutate(self, action, args):
        path = checked_path(args.get("path"))
        with parent_at(self.root, path, create=action == "create") as (fd, name):
            if action == "create":
                write_at(fd, name, args["content"].encode("utf-8"))
                return {"created": path}
            raw, before = read_at(fd, name)
            text = decode(raw)
            require(args.get("sha256") == digest(raw), "File changed; read it again before editing.")
            if action == "delete":
                try:
                    require(same_file(before, os.stat(name, dir_fd=fd, follow_symlinks=False)), "File changed; read it again before deleting.")
                    os.unlink(name, dir_fd=fd)
                except OSError as e:
                    raise RepoError("Couldn’t delete this file; it may have changed.") from e
                return {"deleted": path}
            old = args["oldText"]
            require(bool(old) and text.count(old) == 1 and text.find(old, text.index(old) + 1) == -1,
                    "Exact old text must occur once. Read the file and include unique surrounding lines.")
            write_at(fd, name, text.replace(old, args["newText"], 1).encode("utf-8"), before)
            return {"edited": path}

    def run(self, action, args, *, authorized=False):
        if action == "git-inspect":
            return WorktreeGit(self, checked_path, permitted).inspect(args)
        if action in {"edit", "create", "delete", "git"}:
            require(self.writable and authorized is True, "This turn is read-only. Only the reviewer can authorize an edit turn.")
            if action == "git":
                return WorktreeGit(self, checked_path, permitted).run(args)
            return self.mutate(action, args)
        rev = self.revision(args)
        if action == "read":
            path = checked_path(args.get("path"))
            raw = self.read(rev, path)
            lines = decode(raw).split("\n")
            start = args.get("start", 1)
            require(type(start) is int and 1 <= start <= len(lines), "Start line is outside the file.")
            out = []
            chars = 0
            for line in lines[start - 1:start - 1 + PAGE_LINES]:
                line = line if len(line) <= 1800 else line[:1800] + " … [line clipped]"
                chars += len(line) + 1
                if chars > OUTPUT_CHARS:
                    break
                out.append(line)
            end = start + len(out)
            return {"path": path, "start": start, "lines": out, "nextLine": end if end <= len(lines) else None, "sha256": digest(raw)}
        prefix = args.get("prefix", "").rstrip("/")
        prefix = checked_path(prefix) + "/" if prefix else ""
        if action == "search":
            return self.search(rev, args.get("query"), prefix)
        require(action == "list", "Unknown repository tool.")
        needle = args.get("contains", "").casefold()
        offset = args.get("offset", 0)
        require(type(offset) is int and offset >= 0, "Invalid file-list offset.")
        all_paths = (path for path in self.paths(rev) if path.startswith(prefix) and needle in path.casefold())
        page = list(itertools.islice(all_paths, offset, offset + 61))
        return {"files": page[:60], "nextOffset": offset + 60 if len(page) > 60 else None}


def main():
    try:
        scope = json.loads(os.environ["HERDR_PR_REPO_SCOPE"])["scope"]
        req = json.loads(sys.stdin.read(100_000))
        if req.get("action") in {"git", "git-inspect"}:
            signal.signal(signal.SIGTERM, interrupted)
        result = Repository(scope).run(req["action"], req["args"], authorized=req.get("authorized", False))
        print(json.dumps(result, ensure_ascii=True))
    except (RepoError, GitActionError) as e:
        print(json.dumps({"error": str(e)}))
    except subprocess.TimeoutExpired:
        print(json.dumps({"error": "Operation timed out. Inspect Git status before retrying a Git action."}))
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        print(json.dumps({"error": "The file or checkout is unavailable, the path crosses a symlink, or the operation failed."}))


if __name__ == "__main__":
    main()
