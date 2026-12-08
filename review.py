#!/usr/bin/env python3
"""Local Bitbucket Cloud review helper. Only explicit review actions write remotely."""

import argparse
import base64
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Literal, overload

import review_discussion as discussions
from review_ai import AIReviewError, agent_status, ai_state, repo_scope, run_ai_review
from review_comments import (
    body_of,
    comment_fingerprint,
    map_comments,
    owns,
    sidebar_comments,
)
from review_editor import EditorError, open_file, pinned_cursor, socket_path, wait_ready
from review_files import (
    carry_reviewed_files,
    identify_files,
    set_reviewed,
    visible_reviewed_ids,
)
from review_git import GitActionError, WorktreeGit, remote_slug
from review_git import render as git_message
from review_repo import RepoError, Repository, checked_path, permitted

HOST = "api.bitbucket.org"
API = f"https://{HOST}/2.0"
HERE = Path(__file__).resolve().parent
STATE = Path(os.environ.get("HERDR_REVIEW_STATE", Path.home() / ".local/state/herdr-bitbucket-review"))
APP_HOME = Path(os.environ.get("HERDR_APP_HOME", Path.home() / ".config/herdr-app"))
SLUG = r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+"
OID = r"[0-9a-f]{12,40}"
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
LIMIT = 8 * 1024 * 1024
PAGE = 100
BITBUCKET_PAGE = 50
CI_BATCH = 12


class ReviewError(Exception):
    pass


class DraftConflict(ReviewError):
    pass


class ResponseError(ReviewError):
    def __init__(self, status, message):
        super().__init__(f"Bitbucket HTTP {status}: {message}")
        self.status = status


def require(ok, message):
    if not ok:
        raise ReviewError(message)


def api_url(url):
    parts = urllib.parse.urlsplit(url)
    require(parts.scheme == "https" and parts.netloc == HOST and parts.path.startswith("/2.0/"),
            "Refusing to send credentials outside the Bitbucket Cloud API.")
    return url


class SameOrigin(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        api_url(newurl)
        require(req.get_method() == "GET", "Unexpected redirect on write; check Bitbucket before retrying.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def credentials():
    email = os.getenv("BITBUCKET_EMAIL")
    token = os.getenv("BITBUCKET_API_TOKEN")
    if email and token:
        return f"{email}:{token}".encode()
    # The macOS GUI may not inherit exports from the user's interactive zsh.
    # Read only these variables and never echo or persist the shell's output.
    if sys.platform == "darwin" and os.getenv("SHELL", "/bin/zsh") == "/bin/zsh":
        script = '''unsetopt xtrace
if [[ -n "$BITBUCKET_EMAIL" && -n "$BITBUCKET_API_TOKEN" ]]; then
  builtin print -r -- "herdr-pr-auth:$BITBUCKET_EMAIL:$BITBUCKET_API_TOKEN"
fi'''
        try:
            result = subprocess.run(["/bin/zsh", "-lic", script], capture_output=True, timeout=5)
            if result.returncode == 0:
                for line in reversed(result.stdout.splitlines()):
                    if line.startswith(b"herdr-pr-auth:"):
                        return line.removeprefix(b"herdr-pr-auth:")
        except (OSError, subprocess.TimeoutExpired):
            pass
    raise ReviewError("Set BITBUCKET_EMAIL and BITBUCKET_API_TOKEN in your login environment.")


class Bitbucket:
    def __init__(self):
        self.auth = "Basic " + base64.b64encode(credentials()).decode()

    def request(self, path, *, method=None, text=False, body=None):
        url = api_url(path if path.startswith("https://") else API + path)
        headers = {"Authorization": self.auth, "Accept": "text/plain" if text else "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        # api_url verifies the exact HTTPS origin, including redirect targets.
        req = urllib.request.Request(url, headers=headers, method=method,  # noqa: S310
                                     data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.build_opener(SameOrigin()).open(req, timeout=15) as result:
                if result.status == 204:
                    return None
                raw = result.read(LIMIT + 1)
        except urllib.error.HTTPError as e:
            message = e.reason
            if e.code == 401:
                message = "API credentials rejected. Check your email and scoped API token."
            elif e.code == 403:
                message = "API token or account lacks permission for this action."
            elif e.code == 429:
                message = "Rate limited. Try again later."
            raise ResponseError(e.code, message) from None
        except (urllib.error.URLError, TimeoutError) as e:
            raise ReviewError(f"Bitbucket connection failed: {e}") from None
        require(len(raw) <= LIMIT, "Bitbucket response is too large for this review.")
        if text:
            return raw.decode("utf-8", errors="replace")
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, UnicodeError) as e:
            raise ReviewError("Bitbucket did not return valid JSON.") from e

    def pages(self, path):
        while path:
            page = self.request(path)
            if not isinstance(page, dict):
                raise ReviewError("Bitbucket returned an invalid list.")
            yield from page["values"]
            path = page.get("next")
            if path:
                api_url(path)

    def pr(self, repo, number):
        return self.request(pr_endpoint(repo, number))


@overload
def git(folder, *args, check: Literal[True] = True, timeout: int = 15) -> bytes: ...


@overload
def git(folder, *args, check: Literal[False], timeout: int = 15) -> bytes | None: ...


def git(folder, *args, check=True, timeout=15):
    try:
        result = subprocess.run(["git", "-C", str(folder), "-c", "core.hooksPath=/dev/null", *args],
                                capture_output=True, timeout=timeout,
                                env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1"})
    except subprocess.TimeoutExpired:
        raise ReviewError(f"Git {args[0]} timed out.") from None
    if result.returncode:
        if not check:
            return None
        raise ReviewError(f"Git {args[0]} failed: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout


def repo_at(folders):
    for folder in dict.fromkeys(folders):
        root = git(folder, "rev-parse", "--show-toplevel", check=False)
        if not root:
            continue
        root = root.decode().strip()
        origin = git(root, "remote", "get-url", "origin", check=False)
        slug = remote_slug(origin.decode().strip()) if origin else None
        if slug:
            common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()
            primary = git(root, "worktree", "list", "--porcelain", "-z").split(b"\0\0", 1)[0].split(b"\0")
            first = primary[0].removeprefix(b"worktree ")
            main = root if not first or b"bare" in primary else os.fsdecode(first)
            if not Path(main).is_dir():
                main = root
            return {"root": str(Path(main).resolve()), "repo": slug, "common": str(Path(common).resolve())}
    return None


def json_config(file):
    try:
        return json.loads(file.read_text())
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as e:
        raise ReviewError(f"Invalid configuration: {file}") from e


def review_path(ctx, number, sid, app_home):
    main = Path(ctx["root"])
    custom = json_config(app_home / "bitbucket-review.json").get("repositories", {}).get(ctx["repo"], {})
    configured = json_config(app_home / "settings.json").get("worktrees", {}).get("directory")
    sibling = main.with_name(f"{main.name}-wt")
    if custom.get("worktreesDirectory"):
        directory = Path(custom["worktreesDirectory"]).expanduser()
    elif sibling.is_dir() or not configured:
        directory = sibling
    else:
        directory = Path(configured).expanduser() / ctx["repo"].split("/")[1]
    require(directory.is_absolute(), "The review worktree directory must be absolute or ~/….")
    directory = directory.resolve()
    require(not directory.is_relative_to(main), "Review worktrees must be outside the main Git checkout.")
    return directory / f"pr-{number}-{sid[:12]}"


def pr_endpoint(repo, number=None):
    require(re.fullmatch(SLUG, repo) and all(part not in {".", ".."} for part in repo.split("/")),
            "Invalid Bitbucket repository.")
    return f"/repositories/{repo}/pullrequests" + (f"/{number}" if number is not None else "")


def ci_status(api, repo, number):
    try:
        statuses = {row.get("state") for row in api.pages(pr_endpoint(repo, number) + "/statuses")}
    except ReviewError:
        return "unavailable"
    for state, result in [("FAILED", "failed"), ("STOPPED", "stopped"), ("INPROGRESS", "running"),
                          ("SUCCESSFUL", "passed")]:
        if state in statuses:
            return result
    return "none"


def list_ci(api, repo, numbers):
    pr_endpoint(repo)
    require(0 < len(numbers) <= CI_BATCH and all(n > 0 for n in numbers),
            f"Request 1–{CI_BATCH} positive PR numbers for build status.")
    unique = list(dict.fromkeys(numbers))
    with ThreadPoolExecutor(max_workers=4) as pool:
        states = pool.map(lambda number: ci_status(api, repo, number), unique)
        return {str(number): state for number, state in zip(unique, states, strict=True)}


def participant_verdict(participant):
    state = (participant.get("state") or "").lower().replace("-", "_")
    if state in {"changes_requested", "request_changes", "requested_changes", "needs_work"}:
        return "request-changes"
    return "approve" if state == "approved" or participant.get("approved") else "none"


def list_review_status(pr, viewer):
    participants = pr.get("participants")
    if not isinstance(participants, list):
        return {"state": "unknown"}
    reviewers = pr.get("reviewers")
    assigned = len(reviewers) if isinstance(reviewers, list) else sum(p.get("role") == "REVIEWER" for p in participants)
    approvals = sum(participant_verdict(p) == "approve" for p in participants)
    changes = sum(participant_verdict(p) == "request-changes" for p in participants)
    state = "request-changes" if changes else "approve" if approvals else "waiting" if assigned else "unassigned"
    return {"state": state, "approvals": approvals, "changes": changes, "assigned": assigned,
            "mine": reviewer_state(pr, viewer) if viewer else None}


def list_prs(api, context, mode, page):
    require(page > 0, "PR page number must be positive.")
    repo = context["repo"]
    query = 'state = "OPEN"'
    viewer = None
    if mode != "all":
        viewer = api.request("/user")
        field = "author" if mode == "mine" else "reviewers"
        query += f" AND {field}.uuid = {json.dumps(viewer['uuid'])}"
    # This Bitbucket endpoint accepts at most 50. Herdr pages cover two API pages.
    batches = PAGE // BITBUCKET_PAGE
    params = urllib.parse.urlencode({"q": query, "pagelen": BITBUCKET_PAGE, "page": (page - 1) * batches + 1,
                                    "sort": "-updated_on", "fields": "+values.reviewers,+values.participants"})
    path = pr_endpoint(repo) + "?" + params
    prs = {}
    for _ in range(batches):
        data = api.request(path)
        for p in data["values"]:
            if p.get("state") == "OPEN":
                prs.setdefault(p["id"], p)
        path = data.get("next")
        if not path:
            break
    return {"context": context, "next": bool(path), "rows": [
        {"id": p["id"], "title": p["title"], "author": p["author"].get("display_name", ""),
         "head": ((p.get("source") or {}).get("commit") or {}).get("hash"),
         "draft": p.get("draft", False), "review": list_review_status(p, viewer)} for p in prs.values()
    ]}


def revision(pr):
    return tuple(pr[side]["commit"]["hash"] for side in ("source", "destination"))


def available(pr, s):
    if pr["state"] != "OPEN":
        return "closed"
    return "current" if revision(pr) == (s["remote_head"], s["remote_target"]) else "updated"


def parse_path(value, prefix):
    # Git quotes paths with C-style octal escapes, not shell escapes.
    if value.startswith('"'):
        value = value.removesuffix('"')[1:].encode()
        escapes = {b"t": b"\t", b"n": b"\n", b"r": b"\r", b"\\": b"\\", b'"': b'"'}
        value = re.sub(rb"\\([0-7]{3}|.)", lambda m: bytes([int(m[1], 8)]) if len(m[1]) == 3
                       else escapes.get(m[1], m[1]), value).decode()
    else:
        value = value.removesuffix("\t")
    if value == "/dev/null":
        return None
    require(value.startswith(prefix), "Unrecognized path in Bitbucket diff.")
    return value[len(prefix):]


def changed_lines(patch):
    """Index only +/- lines in complete hunks. Context/unknown lines cannot be posted."""
    index = {"old": {}, "new": {}}
    old = new = hunk = None
    for line in patch.split("\n"):
        if hunk and (hunk[1] or hunk[3]):
            before, minus, after, plus, anchors = hunk
            if line.startswith("\\ No newline at end of file"):
                continue
            if line.startswith("-") and minus:
                anchors.append(("old", old, before, line[1:], new or old))
                hunk[:2] = before + 1, minus - 1
            elif line.startswith("+") and plus:
                anchors.append(("new", new, after, line[1:], new or old))
                hunk[2:4] = after + 1, plus - 1
            elif line.startswith(" ") and minus and plus:
                hunk[:4] = before + 1, minus - 1, after + 1, plus - 1
            else:
                hunk = None  # Discard partial / truncated hunks.
            if hunk and hunk[1] == hunk[3] == 0:
                for side, path, number, content, api_path in anchors:
                    if path:
                        index[side].setdefault(path, {})[str(number)] = [content, api_path]
                hunk = None
            continue
        if line.startswith("diff --git "):
            old = new = hunk = None
        elif line.startswith("--- "):
            old = parse_path(line[4:], "a/")
        elif line.startswith("+++ "):
            new = parse_path(line[4:], "b/")
        elif (match := HUNK.match(line)) and (old or new):
            a, ac, b, bc = match.groups()
            hunk = [int(a), int(ac or 1), int(b), int(bc or 1), []]
    return index


def source_branch(root, ref) -> str:
    name = (ref.get("branch") or {}).get("name")
    if not isinstance(name, str) or name.startswith("-"):
        raise ReviewError("Invalid Git branch.")
    require(git(root, "check-ref-format", f"refs/heads/{name}", check=False) is not None, "Invalid Git branch.")
    return name


def resolve_commit(root, ref):
    require(re.fullmatch(OID, ref["commit"]["hash"]), "Bitbucket returned an invalid Git hash.")
    oid = ref["commit"]["hash"]
    resolved = git(root, "rev-parse", "--verify", f"{oid}^{{commit}}", check=False)
    if not resolved:
        full = "refs/heads/" + source_branch(root, ref)
        git(root, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
            "--refmap=", "origin", full, timeout=150)
        resolved = git(root, "rev-parse", "--verify", f"{oid}^{{commit}}", check=False)
    if not resolved:
        raise ReviewError("The pinned commit is not available in Git; refresh the PR and try again.")
    return resolved.decode().strip()


@contextlib.contextmanager
def database():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(STATE / "reviews.sqlite3", timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS inline_comments (session TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS ai_reviews (session TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS review_threads (
                pr TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, created_sid TEXT NOT NULL,
                active_sid TEXT NOT NULL, ordinal INTEGER NOT NULL, anchor TEXT, note TEXT, note_sid TEXT,
                resolved_at INTEGER, PRIMARY KEY (pr, id)
            );
            CREATE TABLE IF NOT EXISTS reviewed_files (
                session TEXT NOT NULL, file TEXT NOT NULL, PRIMARY KEY (session, file)
            );
            CREATE TABLE IF NOT EXISTS pr_comments (
                repo TEXT NOT NULL, number INTEGER NOT NULL, read_at INTEGER NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY (repo, number)
            );
            CREATE TABLE IF NOT EXISTS drafts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT NOT NULL,
                side TEXT NOT NULL, path TEXT NOT NULL, line INTEGER NOT NULL,
                content TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'draft',
                remote_id INTEGER, origin TEXT NOT NULL DEFAULT 'manual', UNIQUE(session, side, path, line)
            );
        """)
        if not db.execute("SELECT 1 FROM pragma_table_info('drafts') WHERE name='origin'").fetchone():
            with db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM pragma_table_info('drafts') WHERE name='origin'").fetchone():
                    db.execute("ALTER TABLE drafts ADD COLUMN origin TEXT NOT NULL DEFAULT 'manual'")
        with db:
            yield db
    finally:
        db.close()


def get_session(db, sid):
    require(re.fullmatch(r"[0-9a-f]{24}", sid), "Invalid session.")
    row = db.execute("SELECT payload FROM sessions WHERE id = ?", (sid,)).fetchone()
    require(row, "Review session no longer exists.")
    try:
        return json.loads(row["payload"])
    except json.JSONDecodeError as e:
        raise ReviewError("The saved review session is invalid.") from e


def add_file_ids(s):
    if all("review_id" in file for file in s["files"]):
        return False
    s["files"] = identify_files(s["files"], git(s["root"], "ls-tree", "-r", "-z", s["base"]),
                                git(s["root"], "ls-tree", "-r", "-z", s["head"]))
    return True


def migrate_file_ids(db, s):
    if add_file_ids(s):
        with db:
            db.execute("UPDATE sessions SET payload=json_set(payload, '$.files', json(?)) WHERE id=?",
                       (json.dumps(s["files"]), s["id"]))


def preceding_session(db, s, explicit):
    if explicit:
        previous = get_session(db, explicit)
        require(all(previous.get(k) == s[k] for k in ("repo", "number", "root"))
                and (not previous.get("common") or previous["common"] == s["common"]),
                "Can’t carry file reviews from a different pull request or checkout.")
        return previous["id"]
    row = db.execute("""
        SELECT id FROM sessions WHERE id != ? AND json_extract(payload,'$.repo') = ?
        AND json_extract(payload,'$.number') = ? AND json_extract(payload,'$.root') = ?
        ORDER BY rowid DESC LIMIT 1
    """, (s["id"], s["repo"], s["number"], s["root"])).fetchone()
    return row["id"] if row else None


def prepare(db, api, location, number, app_home=APP_HOME, from_session=None):
    ctx = repo_at([location])
    if not ctx:
        raise ReviewError("No Bitbucket Cloud origin in this checkout.")
    root, repo = ctx["root"], ctx["repo"]
    pr = api.pr(repo, number)
    require(pr["state"] == "OPEN", "This PR is no longer open.")
    require(all(pr[k]["repository"]["full_name"].lower() == repo for k in ("source", "destination")),
            "Fork PRs aren’t supported in this first slice.")
    branch = source_branch(root, pr["source"])
    remote_head, remote_target = revision(pr)
    head, target = (resolve_commit(root, pr[k]) for k in ("source", "destination"))
    sid = hashlib.sha256(json.dumps([ctx["common"], repo, number, head, target]).encode()).hexdigest()[:24]
    path = review_path(ctx, number, sid, app_home)
    if db.execute("SELECT 1 FROM sessions WHERE id = ?", (sid,)).fetchone():
        data = get_session(db, sid)
    else:
        base = git(root, "merge-base", target, head).decode().strip()
        url = pr_endpoint(repo, number)
        files = [{"old": (item.get("old") or {}).get("path"), "new": (item.get("new") or {}).get("path"),
                  "status": item["status"]} for item in api.pages(url + "/diffstat?pagelen=100")]
        index = changed_lines(api.request(url + "/diff", text=True))
        data = {"id": sid, "repo": repo, "number": number, "head": head, "base": base,
                "remote_head": remote_head, "remote_target": remote_target, "files": files, "index": index}
        require(available(api.pr(repo, number), data) == "current", "PR changed during setup; start again.")
    data.update(root=root, repo=repo, number=number, common=ctx["common"], worktree=str(path), title=pr["title"], source_branch=branch,
                draft_pr=pr.get("draft", False))
    add_file_ids(data)
    with worktree_lock():
        data["worktree"] = str(review_branch_worktree(db, data))
        attach_branch(data, create=True)
        git(root, "update-ref", f"refs/herdr-review/{sid}/target", target)
        with db:
            db.execute("BEGIN IMMEDIATE")
            new = db.execute("INSERT OR IGNORE INTO sessions VALUES (?, ?)", (sid, json.dumps(data)))
            if new.rowcount:
                previous = preceding_session(db, data, from_session)
                if previous:
                    carry_reviewed_files(db, data, previous)
            else:
                db.execute("UPDATE sessions SET payload=? WHERE id=?", (json.dumps(data), sid))
    return public_session(data)


@contextlib.contextmanager
def worktree_lock():
    with (STATE / "worktrees.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def worktree_head(s):
    path = Path(s["worktree"])
    require(path.is_dir() and not path.is_symlink(), "Review worktree is missing or is a symlink.")
    root = git(path, "rev-parse", "--show-toplevel", check=False)
    require(root and Path(os.fsdecode(root).rstrip("\n")).resolve() == path.resolve(), "Review worktree is missing.")
    if s.get("common"):
        common = os.fsdecode(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")).rstrip("\n")
        require(str(Path(common).resolve()) == s["common"], "Review worktree belongs to a different Git checkout.")
    return git(path, "rev-parse", "--verify", "HEAD").decode().strip()


def verify_checkout(s):
    require(worktree_head(s) == s["head"], "Local branch is not at the pinned commit. Open the corresponding PR revision before drafting or posting.")


def checked_out_branch(path):
    ref = git(path, "symbolic-ref", "-q", "HEAD", check=False)
    return os.fsdecode(ref).rstrip("\n").removeprefix("refs/heads/") if ref else None


def upstream(root, branch):
    return tuple(git(root, "config", "--get-all", f"branch.{branch}.{key}", check=False) for key in ("remote", "merge"))


def source_checkouts(s):
    ref = os.fsencode(f"branch refs/heads/{s['source_branch']}")
    rows = git(s["root"], "worktree", "list", "--porcelain", "-z").split(b"\0\0")
    return [Path(os.fsdecode(fields[0].removeprefix(b"worktree "))).resolve()
            for row in rows if ref in (fields := row.split(b"\0")) and fields[0].startswith(b"worktree ")]


def branch_in_use(s, path):
    return ReviewError(f"PR branch {s['source_branch']} is already checked out at {path}. Use that checkout or switch it to another branch first.")


def review_branch_worktree(db, s):
    path = Path(s["worktree"])
    occupied = source_checkouts(s)
    if not occupied or occupied == [path]:
        return path
    require(len(occupied) == 1, "The PR branch is checked out in more than one worktree. Check your Git worktrees first.")
    existing = occupied[0]
    owned = db.execute("""
        SELECT 1 FROM sessions WHERE json_extract(payload,'$.worktree') = ?
        AND json_extract(payload,'$.common') = ? AND json_extract(payload,'$.repo') = ?
        AND json_extract(payload,'$.number') = ? LIMIT 1
    """, (str(existing), s["common"], s["repo"], s["number"])).fetchone()
    if not owned:
        raise branch_in_use(s, existing)
    return existing


def set_review_upstream(s):
    root, name = s["root"], s["source_branch"]
    tracking = (b"origin\n", os.fsencode(f"refs/heads/{name}\n"))
    current = upstream(root, name)
    require(current in {tracking, (None, None)}, f"Local branch {name} has a different upstream. Check its Git tracking settings first.")
    if current == (None, None):
        git(root, "config", "--local", f"branch.{name}.remote", "origin")
        git(root, "config", "--local", f"branch.{name}.merge", f"refs/heads/{name}")


def legacy_alias(s, branch):
    stem = f"herdr-pr-{s['number']}-{s['id'][:12]}"
    return branch and re.fullmatch(re.escape(stem) + r"(?:-\d+)?", branch) is not None


def attach_branch(s, *, create=False):
    path, source, root = Path(s["worktree"]), s["source_branch"], s["root"]
    for occupied in source_checkouts(s):
        if occupied != path:
            raise branch_in_use(s, occupied)
    tip = git(root, "show-ref", "--verify", "--hash", f"refs/heads/{source}", check=False)
    wanted = tip.decode().strip() if tip else None
    if path.exists() or path.is_symlink() or not create:
        head = worktree_head(s)
        checked = checked_out_branch(path)
        if checked == source:
            set_review_upstream(s)
        else:
            alias = legacy_alias(s, checked)
            if alias:
                expected = (b"origin\n", os.fsencode(f"refs/heads/{source}\n"))
                require(upstream(path, checked) == expected, "This local branch no longer tracks the PR source; it was not renamed.")
            else:
                require(not checked and head == s["head"], "The worktree is on a different branch or commit. Switch it to the PR source manually to keep your local work.")
            require(not wanted or wanted == head, f"Local branch {source} points at a different commit. It was not reset; reconcile the branches in the worktree terminal.")
            if alias and not wanted:
                # Renaming the old managed alias keeps its tip, upstream, and dirty files intact.
                git(path, "branch", "-m", "--", source)
            else:
                if not wanted:
                    git(root, "branch", "--no-track", "--", source, head)
                set_review_upstream(s)
                git(path, "switch", "--no-guess", "--no-overwrite-ignore", "--", source, timeout=150)
    else:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not wanted:
            git(root, "branch", "--no-track", "--", source, s["head"])
        set_review_upstream(s)
        # Honor an existing branch tip, including unpublished commits. The diff is pinned separately.
        git(root, "worktree", "add", "--", path, source, timeout=150)
    worktree_head(s)
    require(checked_out_branch(path) == source, "Git did not check out the PR source branch.")
    git(root, "update-ref", f"refs/herdr-review/{s['id']}/head", s["head"])


def migrate_branch(db, s):
    with worktree_lock():
        worktree_head(s)
        if s.get("source_branch") and checked_out_branch(s["worktree"]) == s["source_branch"]:
            return
        origin = git(s["root"], "remote", "get-url", "origin", check=False)
        require(origin and remote_slug(origin.decode().strip()) == s["repo"], "Origin no longer matches this PR.")
        if not s.get("source_branch"):
            pr = Bitbucket().pr(s["repo"], s["number"])
            if not pr:
                raise ReviewError("Couldn’t read this PR’s source branch.")
            require(all(pr[k]["repository"]["full_name"].lower() == s["repo"] for k in ("source", "destination")),
                    "Fork PRs aren’t supported.")
            s["source_branch"] = source_branch(s["root"], pr["source"])
        attach_branch(s)
        with db:
            db.execute("UPDATE sessions SET payload=json_set(payload, '$.source_branch', ?) WHERE id=?",
                       (s["source_branch"], s["id"]))


def update_checkout_head(tool, branch):
    require(not tool.in_progress(), "Finish the current Git operation before updating this worktree.")
    require(tool.active_branch() == f"refs/heads/{branch}", "Check out the PR source branch before updating it.")
    expected = (b"origin\n", os.fsencode(f"refs/heads/{branch}\n"))
    tracking = tuple(tool.git_output("config", "--get-all", f"branch.{branch}.{key}", codes=(0, 1)) for key in ("remote", "merge"))
    require(tracking == expected, "The local PR branch is not tracking its Bitbucket source on origin.")
    return tool.commit_id("HEAD")


def branch_update_state(api, s):
    pr = api.pr(s["repo"], s["number"])
    require(pr and pr["state"] == "OPEN", "This PR is no longer open.")
    require(all(pr[k]["repository"]["full_name"].lower() == s["repo"] for k in ("source", "destination")),
            "Fork PRs aren’t supported.")
    branch = source_branch(s["root"], pr["source"])
    require(branch == s.get("source_branch"), "The PR source branch changed or is unknown. Reopen the current PR first.")
    tool = WorktreeGit(Repository(repo_scope(s, live=True)), checked_path, permitted)
    tool.safe_config()
    tool.approved_origin()
    local = update_checkout_head(tool, branch)
    sha = pr["source"]["commit"]["hash"]
    require(isinstance(sha, str) and re.fullmatch(r"[a-f0-9]{12,64}", sha), "Bitbucket returned an invalid source commit.")
    try:
        remote = tool.commit_id(sha)
    except GitActionError:
        # A preview can download the object without updating any tracking refs or FETCH_HEAD.
        code, _, error = tool.command(*tool.fetch_args(branch), timeout=55)
        require(code == 0, f"Couldn’t load the PR source from origin: {git_message(error)}")
        remote = tool.commit_id(sha)
    require(remote.startswith(sha), "Git did not resolve the Bitbucket source commit.")
    ahead, behind = map(int, tool.git_output("rev-list", "--left-right", "--count", f"{local}...{remote}").split())
    return tool, {"branch": branch, "local": local, "remote": remote, "ahead": ahead, "behind": behind,
                  "dirty": any(tool.status_rows()), "reviewUpdated": available(pr, s) == "updated"}


def plan_branch_update(api, s):
    return branch_update_state(api, s)[1]


def apply_branch_update(api, s, mode, expected_local, expected_remote):
    require(mode in {"fast-forward", "match-with-backup"}, "Choose a supported branch update action.")
    with worktree_lock():
        tool, plan = branch_update_state(api, s)
        branch, local, remote = plan["branch"], plan["local"], plan["remote"]
        require((local, remote) == (expected_local, expected_remote), "The local or Bitbucket tip changed. Preview the update again.")
        require(local != remote, "The local branch already matches Bitbucket.")
        require(not plan["dirty"], "The worktree and index must be clean. Save or stash uncommitted changes first.")
        if mode == "fast-forward":
            require(not plan["ahead"] and plan["behind"], "This branch cannot fast-forward; it has local-only commits.")
        else:
            require(plan["ahead"], "No local-only commits to back up; choose fast-forward instead.")
        require(tool.origin_tip(branch) == remote,
                "Git origin and Bitbucket disagree about the source tip. The local branch was not changed; preview the update again.")
        tracking = f"refs/remotes/origin/{branch}"
        require(not tool.git_output("symbolic-ref", "-q", tracking, codes=(0, 1)),
                "The remote-tracking ref is symbolic. Update this branch from the worktree terminal instead.")
        require(update_checkout_head(tool, branch) == local, "Your local branch changed during the origin check. Preview the update again.")
        require(not any(tool.status_rows()), "The worktree and index must be clean. Save or stash uncommitted changes first.")
        tool.protect_local_files(remote)
        # Never let a symbolic tracking ref redirect this write to another branch or a review pin.
        tool.git_output("update-ref", "--no-deref", "-m", "Herdr PR source update", tracking, remote)
        backup = None
        if mode == "match-with-backup":
            backup = f"herdr-backup/pr-{s['number']}-{local[:12]}-{secrets.token_hex(4)}"
            tool.git_output("update-ref", "--no-deref", "--create-reflog", f"refs/heads/{backup}", local, "0" * len(local))
        if update_checkout_head(tool, branch) != local:
            raise ReviewError("The local branch changed again. No update was applied." + (f" Backup: {backup}." if backup else ""))
        code, _, error = tool.command("switch", "--no-guess", "--no-track", "--no-overwrite-ignore", "-C", branch, remote, timeout=55)
        require(code == 0, f"Couldn’t update the local branch: {git_message(error)}" + (f" Backup: {backup}." if backup else ""))
        require(update_checkout_head(tool, branch) == remote, "Couldn’t verify the new local tip. Check the worktree terminal.")
    return {"head": remote, "backup": backup, "reviewUpdated": plan["reviewUpdated"]}


def run_pnpm(s, pnpm, action, node_bin, *, child_umask):
    code = 1
    try:
        worktree_head(s)
        folder = Path(s["worktree"])
        require((folder / "package.json").is_file(), "The live PR worktree has no root package.json.")
        env = os.environ.copy()
        if node_bin:
            env["PATH"] = str(node_bin) + os.pathsep + env.get("PATH", os.defpath)
        result = subprocess.run([pnpm, action], cwd=folder, env=env, umask=child_umask, check=False)
        code = 128 - result.returncode if result.returncode < 0 else result.returncode
    except KeyboardInterrupt:
        code = 130
    except (ReviewError, OSError) as exc:
        print(str(exc), file=sys.stderr, flush=True)
    print(f"\npnpm {action} exited with code {code}.", flush=True)
    if sys.stdin.isatty():
        with contextlib.suppress(EOFError, KeyboardInterrupt):
            input("Press Enter to close this pane. ")
    raise SystemExit(code)


def checkout_info(s):
    try:
        head = worktree_head(s)
        branch = checked_out_branch(s["worktree"])
        source = s.get("source_branch")
        push = None
        if source and branch and upstream(s["worktree"], branch) == (b"origin\n", os.fsencode(f"refs/heads/{source}\n")):
            urls = git(s["worktree"], "remote", "get-url", "--push", "--all", "origin", check=False)
            if urls and all(remote_slug(url) == s["repo"] for url in urls.decode().splitlines()):
                push = shlex.join(["git", "-C", s["worktree"], "push", "--no-follow-tags", "origin",
                                   f"refs/heads/{branch}:refs/heads/{source}"])
        return {"branch": branch, "head": head, "pinned": head == s["head"], "push": push,
                "packageJson": (Path(s["worktree"]) / "package.json").is_file()}
    except (ReviewError, OSError):
        return {"missing": True, "pinned": False}


def public_session(s):
    return {k: v for k, v in s.items() if k != "index"}


def list_drafts(db, sid):
    return [dict(row) for row in db.execute("SELECT * FROM drafts WHERE session = ? ORDER BY id", (sid,))]


def cached_pr_comments(db, s):
    row = db.execute("SELECT payload FROM pr_comments WHERE repo = ? AND number = ?",
                     (s["repo"], s["number"])).fetchone()
    try:
        return json.loads(row["payload"]) if row else None
    except json.JSONDecodeError as e:
        raise ReviewError("Could not read the cached Bitbucket discussion.") from e


def reviewer_state(pr, viewer):
    if not viewer or not (viewer.get("uuid") or viewer.get("account_id")):
        return "unknown"
    for participant in pr.get("participants") or []:
        if owns(participant, viewer):
            verdict = participant_verdict(participant)
            if verdict != "none":
                return verdict
    return "none"


def sync_comments(db, api, s):
    before = api.pr(s["repo"], s["number"])
    started = time.time_ns()
    url = pr_endpoint(s["repo"], s["number"])
    try:
        comments = list(api.pages(url + "/comments?pagelen=100"))
    except ReviewError as e:
        return {"status": available(before, s), "comment_error": str(e)}
    result = {}
    try:
        viewer = api.request("/user") or {}
    except ReviewError:
        viewer = {}
        result["comment_error"] = "Couldn’t verify your Bitbucket identity; published comments are read-only."
    after = api.pr(s["repo"], s["number"])
    with db:
        changed = db.execute("""
            INSERT INTO pr_comments VALUES (?, ?, ?, ?)
            ON CONFLICT(repo, number) DO UPDATE SET read_at=excluded.read_at, payload=excluded.payload
            WHERE pr_comments.read_at <= excluded.read_at
        """, (s["repo"], s["number"], started, json.dumps(sidebar_comments(comments, viewer))))
        pinned = (s["remote_head"], s["remote_target"])
        if changed.rowcount and revision(before) == revision(after) == pinned:
            db.execute("""
                INSERT INTO inline_comments VALUES (?, ?)
                ON CONFLICT(session) DO UPDATE SET payload=excluded.payload WHERE payload != excluded.payload
            """, (s["id"], json.dumps(map_comments(comments, s["files"], s["base"]))))
    result["status"] = available(after, s)
    result["verdict"] = reviewer_state(after, viewer)
    return result


def annotations(db, s):
    row = db.execute("SELECT payload FROM inline_comments WHERE session = ?", (s["id"],)).fetchone()
    try:
        remote = json.loads(row["payload"]) if row else []
    except json.JSONDecodeError as e:
        raise ReviewError("Could not read the cached Bitbucket comments.") from e
    latest = cached_pr_comments(db, s)
    if latest is not None:
        visible = {comment["id"]: comment for comment in latest if not comment["pending"]}
        # Edits and deletions follow the PR; coordinates never move on a pinned diff.
        remote = [{**item, "content": visible[item["id"]]["content"], "resolved": visible[item["id"]]["resolved"]}
                  for item in remote if item["id"] in visible]
    local = [{"id": draft["id"], "side": draft["side"], "path": draft["path"], "line": draft["line"],
              "content": draft["content"], "state": draft["state"], "origin": draft["origin"]}
             for draft in list_drafts(db, s["id"]) if draft["state"] != "posted"]
    return {"comments": remote + local}


def comment_url(s, comment):
    root = f"/{s['repo']}/pull-requests/{s['number']}"
    url = urllib.parse.urlsplit(comment.get("url") or "")
    if url.scheme == "https" and url.netloc == "bitbucket.org" and (url.path == root or url.path.startswith(root + "/")):
        return url.geturl()
    suffix = "/_/diff" if comment.get("path") else "/overview"
    return f"https://bitbucket.org{root}{suffix}#comment-{comment['id']}"


def comment_target(db, s, kind, comment_id, revision_sid=None):
    if kind == "draft" and revision_sid and revision_sid != s["id"]:
        previous = get_session(db, revision_sid)
        require((previous["repo"], previous["number"]) == (s["repo"], s["number"]),
                "That draft belongs to another pull request.")
        s = previous
    if kind == "remote":
        row = next((r for r in cached_pr_comments(db, s) or [] if r["id"] == comment_id), None)
    else:
        row = next((r for r in list_drafts(db, s["id"]) if r["id"] == comment_id and r["state"] != "posted"), None)
    if not row:
        raise ReviewError("That comment is no longer available. Refresh comments first.")
    visible = next((r for r in annotations(db, s)["comments"] if r["id"] == comment_id
                    and (r["state"] == "bitbucket") == (kind == "remote")), None)
    if visible and not row.get("outdated"):
        for number, file in enumerate(s["files"], 1):
            if file[visible["side"]] == visible["path"]:
                return {"file": number, "side": visible["side"], "line": visible["line"], "kind": kind,
                        "id": comment_id, "session": public_session(s)}
    if kind == "remote":
        return {"url": comment_url(s, row)}
    raise ReviewError("This draft has no location in its pinned review.")


def open_comment_link(db, s, comment_id):
    comment = next((r for r in cached_pr_comments(db, s) or [] if r["id"] == comment_id), None)
    if not comment:
        raise ReviewError("That Bitbucket comment is no longer available.")
    opener = "/usr/bin/open" if sys.platform == "darwin" else shutil.which("xdg-open")
    if not opener:
        raise ReviewError("No browser opener is available.")
    result = subprocess.run([opener, comment_url(s, comment)], capture_output=True, timeout=10)
    require(result.returncode == 0, "Couldn’t open the comment in the browser.")
    return {"opened": True}


def locate(s, side, path, line):
    anchor = s["index"][side].get(path, {}).get(str(line))
    require(anchor, "Only added or removed lines shown in Bitbucket’s diff can take an inline draft.")
    require(any(f[side] == path for f in s["files"]), "This is not a changed file in the pinned PR.")
    oid = s["base"] if side == "old" else s["head"]
    blob = git(s["worktree"], "cat-file", "blob", f"{oid}:{path}").split(b"\n")
    require(0 < line <= len(blob) and blob[line - 1].decode(errors="replace").removesuffix("\r")
            == anchor[0].removesuffix("\r") and "\ufffd" not in anchor[0],
            "Git and Bitbucket disagree on this line; nothing was saved or posted.")
    api_path = anchor[1]
    return {"path": api_path, "from" if side == "old" else "to": line}


def validate_comment(content):
    require(bool(content.strip()) and len(content) <= 10000, "Enter a comment of 1–10,000 characters.")


def draft(db, s, side, path, line, content, visible, *, replace=True, origin="manual"):
    validate_comment(content)
    verify_checkout(s)
    locate(s, side, path, line)
    require(s["index"][side][path][str(line)][0].removesuffix("\r") == visible,
            "The editor line no longer matches the pinned diff; reopen the file.")
    if side == "new":
        file = Path(s["worktree"]) / path
        require(not file.is_symlink() and file.resolve().is_relative_to(Path(s["worktree"]).resolve())
                and file.read_bytes() == git(s["worktree"], "cat-file", "blob", f"{s['head']}:{path}"),
                "The file in the review worktree was modified; restore it before drafting.")
    cur = db.execute("""
        INSERT INTO drafts(session, side, path, line, content, origin) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(session, side, path, line) DO UPDATE SET content=excluded.content
        WHERE drafts.state='draft' AND ?
    """, (s["id"], side, path, line, content, origin, replace))
    if cur.rowcount != 1:
        db.rollback()
        raise DraftConflict("This line already has a private, posted, or unconfirmed draft.")
    db.commit()
    return {"saved": True}


def promote_finding(db, s, finding_id, token):
    result = ai_state(db, STATE, s["id"])
    require(result["status"] == "complete" and result.get("token") == token,
            "The AI findings changed. Refresh the list before drafting.")
    finding = next((item for item in result["findings"] if item["id"] == finding_id), None)
    if not finding:
        raise ReviewError("That AI finding no longer exists.")
    return save_finding_draft(db, s, finding)


def save_finding_draft(db, s, finding):
    side, path, line = finding["side"], finding["path"], finding["line"]
    visible = s["index"][side][path][str(line)][0].removesuffix("\r")
    return draft(db, s, side, path, line, f"{finding['title']}\n\n{finding['body']}", visible, replace=False, origin="ai")


def draft_findings(db, s, findings):
    counts = {"created": 0, "existing": 0, "unavailable": 0}
    for finding in findings:
        try:
            save_finding_draft(db, s, finding)
        except DraftConflict:
            counts["existing"] += 1
        except (ReviewError, KeyError, OSError, sqlite3.Error):
            db.rollback()
            counts["unavailable"] += 1
        else:
            counts["created"] += 1
    return counts


def fingerprint(row):
    return hashlib.sha256(row["content"].encode()).hexdigest()


def change_draft(db, s, draft_id, expected, *, delete=False, edit=None):
    if edit is not None:
        validate_comment(edit)
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM drafts WHERE session = ? AND id = ?", (s["id"], draft_id)).fetchone()
        require(row and row["state"] == "draft" and fingerprint(row) == expected,
                "The draft changed or is no longer pending. Refresh the preview first.")
        if delete:
            db.execute("DELETE FROM drafts WHERE id = ?", (draft_id,))
        elif edit is not None:
            db.execute("UPDATE drafts SET content = ? WHERE id = ?", (edit, draft_id))
        else:
            db.execute("UPDATE drafts SET state = 'sending' WHERE id = ?", (draft_id,))
    return row


def change_remote_comment(db, api, s, comment_id, expected, *, edit=None):
    if edit is not None:
        validate_comment(edit)
    require(comment_id > 0, "Invalid comment ID.")
    url = f"{pr_endpoint(s['repo'], s['number'])}/comments/{comment_id}"
    viewer = api.request("/user") or {}
    current = api.request(url)
    require(isinstance(current, dict) and current.get("id") == comment_id and not current.get("deleted"),
            "The comment no longer exists.")
    require(owns(current, viewer), "Only the author can edit or delete this comment.")
    require(comment_fingerprint(current) == expected, "The comment changed in Bitbucket. Refresh and try again.")
    updated = current
    try:
        if edit is None:
            api.request(url, method="DELETE")
        else:
            body = {"content": {"raw": edit}, **({"pending": True} if current.get("pending") else {})}
            updated = api.request(url, method="PUT", body=body)
            if not isinstance(updated, dict) or updated.get("id") != comment_id:
                raise ReviewError("Couldn’t verify the comment returned by Bitbucket.")
    except ResponseError as e:
        if e.status in {400, 401, 403, 404, 409, 422, 429}:
            raise
        raise ReviewError("Couldn’t confirm the Bitbucket change. Refresh before retrying.") from e
    except (ReviewError, OSError, ValueError) as e:
        raise ReviewError("Couldn’t confirm the Bitbucket change. Refresh before retrying.") from e
    completed = time.time_ns()
    with db:
        db.execute("BEGIN IMMEDIATE")
        latest = cached_pr_comments(db, s)
        if latest is not None:
            if edit is None:
                latest = [comment for comment in latest if comment["id"] != comment_id]
            else:
                for comment in latest:
                    if comment["id"] == comment_id:
                        comment.update(content=body_of(updated), pending=bool(updated.get("pending")),
                                       fingerprint=comment_fingerprint(updated))
            db.execute("UPDATE pr_comments SET read_at = MAX(read_at, ?), payload = ? WHERE repo = ? AND number = ?",
                       (completed, json.dumps(latest), s["repo"], s["number"]))
        if edit is None:
            db.execute("""
                DELETE FROM drafts WHERE state = 'posted' AND remote_id = ? AND session IN (
                    SELECT id FROM sessions WHERE json_extract(payload, '$.repo') = ?
                    AND json_extract(payload, '$.number') = ?
                )
            """, (comment_id, s["repo"], s["number"]))
    return {"deleted" if edit is None else "edited": comment_id}


def edit_file(key):
    require(re.fullmatch(r"[0-9a-f]{32}", key), "Invalid edit ticket.")
    return STATE / "edits" / key


def stage_edit():
    key = secrets.token_hex(16)
    path = edit_file(key)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    return {"key": key, "path": str(path.absolute())}


def read_edit(key):
    path = edit_file(key)
    try:
        with path.open("rb") as f:
            raw = f.read(40001)
        require(len(raw) <= 40000, "Comment text is too large.")
        return raw.decode()
    finally:
        path.unlink(missing_ok=True)


def set_state(db, draft_id, state, remote_id=None):
    db.execute("UPDATE drafts SET state = ?, remote_id = ? WHERE id = ?", (state, remote_id, draft_id))
    db.commit()


def check_inline(s, row, live):
    num = str(row["line"])
    require(live[row["side"]].get(row["path"], {}).get(num)
            == s["index"][row["side"]].get(row["path"], {}).get(num),
            "Bitbucket’s diff changed. Draft kept; no comment posted.")


def submit(db, api, s, draft_id, expected, *, live=None):
    row = db.execute("SELECT * FROM drafts WHERE session = ? AND id = ?", (s["id"], draft_id)).fetchone()
    require(row and row["state"] == "draft" and fingerprint(row) == expected, "Refresh the draft preview first.")
    if live is None:
        verify_checkout(s)
    inline = locate(s, row["side"], row["path"], row["line"])
    url = pr_endpoint(s["repo"], s["number"])
    if live is None:
        require(available(api.pr(s["repo"], s["number"]), s) == "current",
                "PR changed or closed. Draft kept; no comment posted.")
        live = changed_lines(api.request(url + "/diff", text=True))
    check_inline(s, row, live)
    require(available(api.pr(s["repo"], s["number"]), s) == "current",
            "PR changed or closed. Draft kept; no comment posted.")
    row = change_draft(db, s, draft_id, expected)
    try:
        response = api.request(url + "/comments", body={"content": {"raw": row["content"]}, "inline": inline})
        remote_id = response["id"]
    except ResponseError as e:
        confirmed_rejection = e.status in {400, 401, 403, 404, 409, 422, 429}
        set_state(db, draft_id, "draft" if confirmed_rejection else "uncertain")
        if confirmed_rejection:
            raise
        raise ReviewError("Posting outcome unknown. Check Bitbucket before attempting any retry.") from None
    except Exception:
        set_state(db, draft_id, "uncertain")
        raise ReviewError("Posting outcome unknown. Check Bitbucket before attempting any retry.") from None
    set_state(db, draft_id, "posted", remote_id)
    warning = None
    try:
        if available(api.pr(s["repo"], s["number"]), s) != "current":
            warning = "Bitbucket accepted the comment, but the PR moved during submission. Verify its placement in Bitbucket."
    except ReviewError:
        warning = "Comment posted, but the final revision check failed. Verify its placement in Bitbucket."
    return {"posted": remote_id, "warning": warning}


def pending_drafts(db, sid):
    return [row for row in list_drafts(db, sid) if row["state"] == "draft"]


def review_snapshot(rows):
    return hashlib.sha256(json.dumps([[row["id"], fingerprint(row)] for row in rows]).encode()).hexdigest()


def check_review_pr(api, s):
    pr = api.pr(s["repo"], s["number"])
    require(available(pr, s) == "current", "The PR changed or closed. Open the current revision before submitting.")
    return pr


def send_verdict(api, url, verdict):
    try:
        api.request(f"{url}/{verdict}", method="POST")
    except ResponseError as e:
        if e.status in {400, 401, 403, 404, 409, 422, 429}:
            raise
        raise ReviewError("Couldn’t confirm the verdict. Refresh the Bitbucket verdict before retrying.") from e
    except (ReviewError, OSError, ValueError) as e:
        raise ReviewError("Couldn’t confirm the verdict. Refresh the Bitbucket verdict before retrying.") from e


def submit_review(db, api, s, verdict, expected, expected_verdict):
    require(verdict in {"comment-only", "approve", "request-changes"}, "Invalid review verdict.")
    rows = pending_drafts(db, s["id"])
    require(review_snapshot(rows) == expected, "Drafts changed. Preview the review again before submitting.")
    require(rows or verdict != "comment-only", "There are no private drafts to post.")
    verify_checkout(s)
    pr = check_review_pr(api, s)
    viewer = {}
    if verdict != "comment-only":
        viewer = api.request("/user") or {}
        actual = reviewer_state(pr, viewer)
        require(actual != "unknown", "Couldn’t verify your Bitbucket identity.")
        require(actual == expected_verdict, "Your Bitbucket verdict changed. Refresh and preview the review again.")
    url = pr_endpoint(s["repo"], s["number"])
    live = changed_lines(api.request(url + "/diff", text=True)) if rows else {}
    for row in rows:
        locate(s, row["side"], row["path"], row["line"])
        check_inline(s, row, live)
    result = {"comments": [], "verdict": None, "warning": None}
    for row in rows:
        try:
            posted = submit(db, api, s, row["id"], fingerprint(row), live=live)
            result["comments"].append(posted["posted"])
        except (ReviewError, OSError, ValueError, sqlite3.Error) as e:
            result["warning"] = f"Stopped posting comments: {e}"
            return result
        if posted["warning"]:
            result["warning"] = posted["warning"]
            return result
    if verdict == "comment-only":
        return result
    try:
        require(not pending_drafts(db, s["id"]), "New drafts are waiting. Preview them before submitting a verdict.")
        pr = check_review_pr(api, s)
        current = reviewer_state(pr, viewer)
        require(current == expected_verdict, "Your Bitbucket verdict changed. Refresh before submitting.")
    except ReviewError as e:
        result["warning"] = f"Verdict not submitted: {e}"
        return result
    try:
        if current != verdict:
            send_verdict(api, url, verdict)
        result["verdict"] = verdict
        if available(api.pr(s["repo"], s["number"]), s) != "current":
            result["warning"] = "Bitbucket accepted the verdict, but the PR moved. Check the latest revision."
    except ReviewError as e:
        result["warning"] = str(e)
    return result


@contextlib.contextmanager
def submission_lock(sid):
    with (STATE / f"submit-{sid}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            raise ReviewError("A submission is already running for this revision.") from e
        yield


def main(*, child_umask=-1):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("list")
    p.add_argument("--mode", choices=["all", "mine", "review"], default="all")
    p.add_argument("--page", type=int, default=1)
    p.add_argument("folders", nargs="+")
    p = commands.add_parser("ci")
    p.add_argument("repo")
    p.add_argument("numbers", type=int, nargs="+")
    p = commands.add_parser("prepare")
    p.add_argument("folder")
    p.add_argument("number", type=int)
    p.add_argument("--app-home", type=Path, default=APP_HOME)
    p.add_argument("--from-session")
    commands.add_parser("stage-edit")
    commands.add_parser("clear-edit").add_argument("ticket")
    p = commands.add_parser("run-pnpm")
    p.add_argument("session")
    p.add_argument("pnpm", type=Path)
    p.add_argument("action", choices=["install", "start"])
    p.add_argument("--node-bin", type=Path)
    for command in ("inspect", "checkout-branch", "branch-update-plan", "apply-branch-update", "preview", "status", "sync-comments", "annotations", "editor", "draft", "discard", "submit",
                    "edit-draft", "edit-comment", "delete-comment", "reviewed-files", "set-file-reviewed", "submit-review", "open-file",
                    "ai-review", "findings", "draft-finding", "comment-target", "open-comment-link", "review-cursor", "wait-editor",
                    "discussion", "new-thread", "launch-chat", "discussion-context", "record-context", "suggest-note", "approve-note"):
        p = commands.add_parser(command)
        p.add_argument("session")
        if command == "apply-branch-update":
            p.add_argument("mode", choices=["fast-forward", "match-with-backup"])
            p.add_argument("expected_local")
            p.add_argument("expected_remote")
        if command == "ai-review":
            p.add_argument("--draft-findings", action="store_true")
            p.add_argument("--herdr-agent", action="store_true")
        if command in {"ai-review", "launch-chat", "suggest-note"}:
            p.add_argument("pi")
            p.add_argument("--app-home", type=Path, default=APP_HOME)
        if command in {"launch-chat", "record-context", "suggest-note", "approve-note"}:
            p.add_argument("thread")
        if command in {"launch-chat", "discussion-context"}:
            p.add_argument("--published-comment", nargs=2, metavar=("ID", "FINGERPRINT"))
        if command in {"new-thread", "launch-chat", "discussion-context", "record-context"}:
            p.add_argument("--file", type=int, default=0)
            p.add_argument("--side", choices=["auto", "old", "new"], default="auto")
            p.add_argument("--line", type=int, default=0)
        if command == "new-thread":
            p.add_argument("--title-ticket")
        if command == "approve-note":
            p.add_argument("revision")
            p.add_argument("ticket")
        if command == "draft-finding":
            p.add_argument("finding", type=int)
            p.add_argument("token")
        if command == "submit-review":
            p.add_argument("verdict", choices=["comment-only", "approve", "request-changes"])
            p.add_argument("snapshot")
            p.add_argument("expected_verdict")
        if command == "set-file-reviewed":
            p.add_argument("file")
            p.add_argument("reviewed", choices=["yes", "no"])
        if command == "comment-target":
            p.add_argument("kind", choices=["draft", "remote"])
            p.add_argument("--revision")
        if command in {"comment-target", "open-comment-link"}:
            p.add_argument("comment_id", type=int)
        if command in {"review-cursor", "wait-editor"}:
            p.add_argument("nvim")
            p.add_argument("--endpoint", required=True)
        if command in {"editor", "open-file"}:
            p.add_argument("nvim")
            if command == "editor":
                p.add_argument("--app-bin")
            p.add_argument("--comment-kind", choices=["none", "draft", "remote"], default="none")
            p.add_argument("--comment-id", type=int, default=0)
            p.add_argument("--endpoint", required=command == "open-file")
            p.add_argument("--file", type=int, default=0, required=command == "open-file")
            p.add_argument("--side", choices=["auto", "old", "new"], default="auto")
            p.add_argument("--line", type=int, default=0)
        if command == "draft":
            p.add_argument("side", choices=["old", "new"])
            p.add_argument("line", type=int)
            p.add_argument("path")
        if command in {"submit", "discard", "edit-draft", "edit-comment", "delete-comment"}:
            p.add_argument("id", type=int)
            p.add_argument("fingerprint")
        if command in {"edit-draft", "edit-comment"}:
            p.add_argument("ticket")
    a = parser.parse_args()
    if a.command == "stage-edit":
        return stage_edit()
    if a.command == "clear-edit":
        edit_file(a.ticket).unlink(missing_ok=True)
        return {"cleared": True}
    if a.command == "list":
        ctx = repo_at(a.folders)
        if not ctx:
            return {"context": None, "rows": []}
        try:
            return list_prs(Bitbucket(), ctx, a.mode, a.page)
        except ReviewError as e:
            return {"context": ctx, "rows": [], "problem": str(e)}
    if a.command == "ci":
        return {"statuses": list_ci(Bitbucket(), a.repo, a.numbers)}
    if a.command == "run-pnpm":
        with database() as db:
            s = get_session(db, a.session)
        run_pnpm(s, a.pnpm, a.action, a.node_bin, child_umask=child_umask)
    with database() as db:
        if a.command == "prepare":
            return prepare(db, Bitbucket(), a.folder, a.number, a.app_home, a.from_session)
        s = get_session(db, a.session)
        if a.command in {"inspect", "preview", "reviewed-files", "set-file-reviewed"}:
            migrate_file_ids(db, s)
        if a.command in {"reviewed-files", "set-file-reviewed"}:
            if a.command == "set-file-reviewed":
                require(re.fullmatch(r"[0-9a-f]{64}", a.file) and any(f["review_id"] == a.file for f in s["files"]),
                        "That file change doesn’t belong to this review revision.")
                set_reviewed(db, s["id"], a.file, a.reviewed == "yes")
            return {"reviewed": visible_reviewed_ids(db, s)}
        if a.command == "submit-review":
            with submission_lock(s["id"]):
                return submit_review(db, Bitbucket(), s, a.verdict, a.snapshot, a.expected_verdict)
        if a.command == "inspect":
            return public_session(s)
        if a.command == "checkout-branch":
            migrate_branch(db, s)
            return checkout_info(s)
        if a.command == "branch-update-plan":
            return plan_branch_update(Bitbucket(), s)
        if a.command == "apply-branch-update":
            return apply_branch_update(Bitbucket(), s, a.mode, a.expected_local, a.expected_remote)
        if a.command == "ai-review":
            custom = json_config(a.app_home / "bitbucket-review.json").get("repositories", {}).get(s["repo"], {})
            save_drafts = (lambda findings: draft_findings(db, s, findings)) if a.draft_findings else None
            return run_ai_review(db, STATE, s, git, a.pi, custom.get("aiModel"), save_drafts=save_drafts,
                                 report=agent_status if a.herdr_agent else None)
        if a.command == "findings":
            return ai_state(db, STATE, s["id"])
        if a.command == "discussion":
            return discussions.discussion(db, s)
        if a.command in {"new-thread", "launch-chat", "discussion-context", "record-context"}:
            anchor = discussions.selection(s, a.file, a.side, a.line, git)
            if a.command == "new-thread":
                return discussions.create_thread(db, s, anchor, read_edit(a.title_ticket) if a.title_ticket else "")
            if a.command == "record-context":
                return discussions.mark_context(db, s, a.thread, anchor)
            comment = ""
            if a.published_comment:
                comment = discussions.selected_comment(cached_pr_comments(db, s) or [], *a.published_comment)
            if a.command == "discussion-context":
                return discussions.context_message(db, s, anchor, comment)
            custom = json_config(a.app_home / "bitbucket-review.json").get("repositories", {}).get(s["repo"], {})
            return discussions.launch_chat(db, STATE, s, a.thread, anchor, git, a.pi, custom.get("aiModel"), comment)
        if a.command == "suggest-note":
            custom = json_config(a.app_home / "bitbucket-review.json").get("repositories", {}).get(s["repo"], {})
            return discussions.suggest_note(db, STATE, s, a.thread, a.pi, custom.get("aiModel"))
        if a.command == "approve-note":
            return discussions.approve_note(db, s, a.thread, a.revision, read_edit(a.ticket))
        if a.command == "wait-editor":
            return wait_ready(a.nvim, socket_path(STATE, s["id"], a.endpoint), s["id"])
        if a.command == "review-cursor":
            point = pinned_cursor(a.nvim, socket_path(STATE, s["id"], a.endpoint))
            anchor = discussions.selection(s, point["file"], point["side"], point["line"], git)
            require(anchor, "Place the cursor on a line in the pinned PR diff.")
            return anchor
        if a.command == "comment-target":
            return comment_target(db, s, a.kind, a.comment_id, a.revision)
        if a.command == "open-comment-link":
            return open_comment_link(db, s, a.comment_id)
        if a.command == "draft-finding":
            return promote_finding(db, s, a.finding, a.token)
        if a.command == "preview":
            rows = list_drafts(db, s["id"])
            older = [dict(row) for row in db.execute("""
                SELECT drafts.id, drafts.session, drafts.path, drafts.side, drafts.line, drafts.content, drafts.state, drafts.origin,
                       json_extract(sessions.payload, '$.head') AS head,
                       json_extract(sessions.payload, '$.remote_target') AS target
                FROM drafts JOIN sessions ON sessions.id = drafts.session
                WHERE sessions.id != ? AND drafts.state != 'posted'
                  AND json_extract(sessions.payload, '$.repo') = ?
                  AND json_extract(sessions.payload, '$.number') = ?
                ORDER BY drafts.id DESC
            """, (s["id"], s["repo"], s["number"]))]
            return {"session": public_session(s), "checkout": checkout_info(s), "comments": cached_pr_comments(db, s),
                    "reviewed": visible_reviewed_ids(db, s), "ai": ai_state(db, STATE, s["id"]),
                    "discussion": discussions.discussion(db, s),
                    "submit_snapshot": review_snapshot([row for row in rows if row["state"] == "draft"]),
                    "older": [{**row, "fingerprint": fingerprint(row)} for row in older],
                    "drafts": [{**row, "fingerprint": fingerprint(row)} for row in rows]}
        if a.command == "status":
            return {"status": available(Bitbucket().pr(s["repo"], s["number"]), s)}
        if a.command == "sync-comments":
            return sync_comments(db, Bitbucket(), s)
        if a.command == "annotations":
            return annotations(db, s)
        if a.command == "draft":
            try:
                payload = json.loads(sys.stdin.read(LIMIT + 1))
            except json.JSONDecodeError as e:
                raise ReviewError("Invalid draft input from the editor.") from e
            require(payload.get("worktree") == s["worktree"], "Reopen the review in its new worktree before drafting.")
            return draft(db, s, a.side, a.path, a.line, payload["content"], payload["visible"])
        if a.command == "discard":
            change_draft(db, s, a.id, a.fingerprint, delete=True)
            return {"discarded": True}
        if a.command == "submit":
            with submission_lock(s["id"]):
                return submit(db, Bitbucket(), s, a.id, a.fingerprint)
        if a.command == "edit-draft":
            change_draft(db, s, a.id, a.fingerprint, edit=read_edit(a.ticket))
            return {"edited_draft": a.id}
        if a.command in {"edit-comment", "delete-comment"}:
            edit = read_edit(a.ticket) if a.command == "edit-comment" else None
            return change_remote_comment(db, Bitbucket(), s, a.id, a.fingerprint, edit=edit)
        if a.command in {"editor", "open-file"}:
            require(0 <= a.file <= len(s["files"]) and a.line >= 0, "That location is not in this pinned review.")
            endpoint = socket_path(STATE, s["id"], a.endpoint) if a.endpoint else None
            if a.command == "open-file" and endpoint:
                return open_file(a.nvim, endpoint, a.file, a.side, a.line, a.comment_kind, a.comment_id)
            worktree_head(s)
            os.chdir(s["worktree"])
            os.environ.update(HERDR_REVIEW_SESSION=s["id"], HERDR_REVIEW_PYTHON=sys.executable,
                              HERDR_REVIEW_HELPER=str(Path(__file__).resolve()),
                              HERDR_REVIEW_DATABASE=str((STATE / "reviews.sqlite3").absolute()))
            if a.app_bin:
                os.environ["HERDR_REVIEW_APP"] = a.app_bin
            if a.endpoint:
                os.environ["HERDR_REVIEW_ENDPOINT"] = a.endpoint
            os.environ.update(HERDR_REVIEW_INITIAL_FILE=str(a.file), HERDR_REVIEW_INITIAL_SIDE=a.side,
                              HERDR_REVIEW_INITIAL_LINE=str(a.line), HERDR_REVIEW_INITIAL_COMMENT_KIND=a.comment_kind,
                              HERDR_REVIEW_INITIAL_COMMENT_ID=str(a.comment_id))
            plugin = "luafile " + str(HERE / "nvim/review.lua").replace(" ", "\\ ")
            args = [a.nvim, "--cmd", "set noexrc nomodeline", "-c", plugin]
            if endpoint:
                args.extend(["--listen", str(endpoint)])
            os.execv(a.nvim, args)  # noqa: S606 — explicit argv, no shell


if __name__ == "__main__":
    original_umask = os.umask(0o077)
    try:
        print(json.dumps(main(child_umask=original_umask)))
    except (ReviewError, AIReviewError, EditorError, discussions.DiscussionError, GitActionError, RepoError, KeyError, ValueError, OSError,
            sqlite3.Error, subprocess.TimeoutExpired) as e:
        print(str(e), file=sys.stderr)
        sys.exit(1)
