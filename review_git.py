"""Read-only Git inspection, with separate allowlisted worktree mutations."""

import contextlib
import os
import re
import signal
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

NETWORK_OPTIONS = ("-c", "protocol.allow=never", "-c", "protocol.ssh.allow=always", "-c", "protocol.https.allow=always",
                   "-c", "http.followRedirects=false", "-c", "http.sslVerify=true")
INSPECTIONS = {"status", "log", "refs", "diff", "show"}
PINNED_INSPECTIONS = {"log", "show"}
TEXT_DIFF_OPTIONS = ("--no-ext-diff", "--no-textconv", "--no-renames", "--no-color", "--submodule=short")
HISTORY_OPTIONS = ("--no-notes", "--no-show-signature")


class GitActionError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise GitActionError(message)


def remote_slug(remote):
    if not remote or re.search(r"[\x00-\x20\x7f\\]", remote):
        return None
    scp = re.fullmatch(r"git@(?:ssh\.)?bitbucket\.org:([^:]+)", remote, re.I)
    if scp:
        path = scp[1]
    else:
        try:
            url = urlsplit(remote)
            if url.query or url.fragment or not url.path.startswith("/"):
                return None
            if url.scheme == "https":
                if url.hostname != "bitbucket.org" or url.port not in (None, 443):
                    return None
            elif url.scheme == "ssh":
                if (url.hostname not in {"bitbucket.org", "ssh.bitbucket.org"} or url.username != "git"
                        or url.password is not None or url.port not in (None, 22, 443)):
                    return None
            else:
                return None
            path = url.path.removeprefix("/")
        except ValueError:
            return None
    slug = path.removesuffix("/").lower().removesuffix(".git")
    if not re.fullmatch(r"[a-z0-9._-]+/[a-z0-9._-]+", slug) or any(p in {".", ".."} for p in slug.split("/")):
        return None
    return slug


def render(raw):
    text = raw[:15_000].decode("utf-8", errors="replace")
    text = re.sub(r"(?i)(https?://)[^/@\s]+@", r"\1[redacted]@", text)
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", text)
    return text.rstrip() + ("\n[output clipped]" if len(raw) > 15_000 else "")


def interrupted(_signal, _frame):
    raise GitActionError("Git was interrupted. Inspect status before retrying.")


class WorktreeGit:
    def __init__(self, repo, checked_path, permitted):
        self.repo = repo
        self.checked_path = checked_path
        self.permitted = permitted
        self.env = {**repo.env, "GIT_EDITOR": ":", "GIT_SEQUENCE_EDITOR": "false", "LC_ALL": "C"}

    def command(self, *args, timeout=8):
        opts = ["--literal-pathspecs", "-c", "submodule.recurse=false",
                "-c", "commit.gpgSign=false", "-c", "rebase.updateRefs=false", "-c", "rebase.autoStash=false",
                "-c", "credential.interactive=false", "-c", "fetch.writeCommitGraph=false", "-c", "maintenance.auto=false"]
        with subprocess.Popen(self.repo.argv(*opts, *args), env=self.env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, start_new_session=True) as proc:
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except BaseException:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                raise
        return proc.returncode, stdout, stderr

    def git_output(self, *args, codes=(0,)):
        code, stdout, _ = self.command(*args)
        require(code in codes, "Git could not inspect the requested ref or path.")
        return stdout

    def commit_id(self, rev):
        require(isinstance(rev, str) and 0 < len(rev) <= 256 and not rev.startswith("-")
                and re.fullmatch(r"[\w._/@+\-]+(?:[~^][0-9]*)?", rev), "Choose a local ref or commit ID, not Git options.")
        code, raw, _ = self.command("rev-parse", "--verify", "--end-of-options", rev + "^{commit}")
        require(code == 0, "That Git ref or commit was not found in this clone. No fetch was performed.")
        oid = raw.decode().strip()
        require(re.fullmatch(r"[0-9a-f]{40,64}", oid), "Git returned an invalid commit ID.")
        return oid

    def history_tip(self, args, field="target"):
        value = args.get(field)
        if self.repo.live:
            return self.commit_id(value if value is not None else "HEAD")
        pinned = self.repo.revision(args)
        if value is None:
            return pinned
        require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{7,64}", value),
                "Independent review history uses the pinned head or base, not a moving branch. Use a commit ID from that history.")
        oid = self.commit_id(value)
        code, _, _ = self.command("merge-base", "--is-ancestor", oid, pinned)
        require(code == 0, "That commit is outside the selected pinned revision's history.")
        return oid

    @staticmethod
    def page(args):
        limit, offset = args.get("limit", 20), args.get("offset", 0)
        require(type(limit) is int and 1 <= limit <= 60 and type(offset) is int and 0 <= offset <= 100_000,
                "Use a limit of 1–60 and a non-negative history offset up to 100,000.")
        return limit, offset

    @staticmethod
    def query_text(args):
        value = args.get("query", "")
        require(isinstance(value, str) and len(value) <= 200 and not re.search(r"[\x00-\x1f\x7f]", value),
                "Use a single-line literal query of at most 200 characters.")
        return value

    def inspection_paths(self, args):
        values = args.get("paths", [])
        require(isinstance(values, list) and len(values) <= 40, "Name up to 40 repository-relative paths.")
        return list(dict.fromkeys(self.checked_path(p) for p in values))

    def show(self, args):
        tip = self.history_tip(args)
        opts = [*HISTORY_OPTIONS, *TEXT_DIFF_OPTIONS, "--diff-merges=first-parent"]
        changed = [p for p in self.names("show", *opts, "--format=", "--name-only", tip) if self.permitted(p)]
        wanted = set(self.inspection_paths(args))
        files = [p for p in changed if p in wanted]
        if files:
            text = self.git_output("show", *opts, "--format=fuller", tip, "--", *files)
        else:
            text = self.git_output("show", *opts, "--no-patch", "--format=fuller", tip, "--")
        return {"commit": tip, "output": render(text), "changedPaths": changed[:60], "morePaths": len(changed) > 60}

    def inspect(self, args):
        operation = args.get("operation")
        require(operation in (INSPECTIONS if self.repo.live else PINNED_INSPECTIONS),
                "This tool only inspects Git. For writes or fetch, use an authorized /edit-worktree turn.")
        if operation == "status":
            self.safe_config(inspecting=True)
            _, branch, _ = self.command("symbolic-ref", "--short", "-q", "HEAD")
            rows = [os.fsdecode(row) for row in self.status_rows() if len(row) > 3 and self.permitted(os.fsdecode(row[3:]))]
            return {"head": self.commit_id("HEAD"), "branch": render(branch) or "detached", "inProgress": self.in_progress(),
                    "status": rows[:80], "limitReached": len(rows) > 80}
        if operation == "log":
            limit, offset = self.page(args)
            query = self.query_text(args)
            cmd = ["log", *HISTORY_OPTIONS, "--no-patch", "--format=%H %aI %an | %s", f"--skip={offset}", f"--max-count={limit + 1}"]
            if query:
                cmd += ["--fixed-strings", "--regexp-ignore-case", "--grep=" + query]
            cmd.append(self.history_tip(args))
            if args.get("against") is not None:
                cmd.append("^" + self.history_tip(args, "against"))
            rows = self.git_output(*cmd, "--", *self.inspection_paths(args)).split(b"\n")
            rows = [row for row in rows if row]
            return {"output": "\n".join(render(row[:220]) for row in rows[:limit]),
                    "nextOffset": offset + limit if len(rows) > limit else None}
        if operation == "refs":
            limit, offset = self.page(args)
            query = self.query_text(args).casefold()
            rows = self.git_output("for-each-ref", "--sort=-committerdate", "--format=%(objectname:short) %(refname)",
                                   "refs/heads", "refs/remotes", "refs/tags").splitlines()
            rows = [row for row in rows if query in os.fsdecode(row).casefold()]
            return {"output": "\n".join(render(row[:220]) for row in rows[offset:offset + limit]),
                    "nextOffset": offset + limit if len(rows) > offset + limit else None}
        if operation == "show":
            return self.show(args)
        base = ["diff", *TEXT_DIFF_OPTIONS]
        if args.get("target") is not None or args.get("against") is not None:
            require(args.get("target") and args.get("against") and not args.get("staged"),
                    "For a committed diff, supply target and against (without staged).")
            base += [self.history_tip(args, "against"), self.history_tip(args)]
        else:
            if args.get("staged") is True:
                base.append("--cached")
            else:
                self.safe_config(inspecting=True)
        wanted = set(self.inspection_paths(args))
        paths = [p for p in self.names(*base, "--name-only") if self.permitted(p) and (not wanted or p in wanted)]
        if not paths:
            return {"ok": True, "output": "No changes to show for permitted paths."}
        return {"ok": True, "output": render(self.git_output(*base, "--", *paths[:40])), "morePaths": len(paths) > 40}

    def active_branch(self):
        code, ref, _ = self.command("symbolic-ref", "-q", "HEAD")
        require(code == 0 and ref.startswith(b"refs/heads/"), "This operation requires a checked-out local branch.")
        # Git normally won't allow this; defend against a worktree opened with --ignore-other-worktrees.
        listings = self.git_output("worktree", "list", "--porcelain", "-z").split(b"\0")
        require(listings.count(b"branch " + ref.rstrip(b"\n")) == 1, "This branch is checked out in another worktree too.")
        return os.fsdecode(ref).rstrip("\n")

    def safe_config(self, *, inspecting=False):
        pattern = r"^filter\..*\.(process|clean|smudge)$" if inspecting else r"^(filter\..*\.(process|clean|smudge)|merge\..*\.driver)$"
        configured = self.git_output("config", "--get-regexp", pattern, codes=(0, 1))
        message = ("Working-tree reads may run configured external filters here. Commit history, committed diffs, and the staged diff are still available."
                   if inspecting else "This repository has external Git filters or merge drivers. Run this operation yourself in the worktree terminal.")
        require(not configured.strip(), message)

    def status_rows(self):
        return self.git_output("status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all").split(b"\0")

    def names(self, *args):
        return [os.fsdecode(p) for p in self.git_output(*args, "-z", "--").split(b"\0") if p]

    def paths(self, args):
        values = args.get("paths")
        require(isinstance(values, list) and 0 < len(values) <= 40, "Name the exact paths (up to 40).")
        paths = list(dict.fromkeys(self.checked_path(p) for p in values))
        for path in paths:
            # A directory pathspec can match descendants including excluded paths; stage only actual files.
            if not self.repo.file_exists(path):
                require(not os.path.lexists(self.repo.root / path), "Use a regular file, not a symlink or directory.")
                indexed = self.git_output("ls-files", "-z", "--", path).split(b"\0")
                previous = self.git_output("ls-tree", "-r", "--name-only", "-z", "HEAD", "--", path).split(b"\0")
                require(os.fsencode(path) in indexed + previous, "The path is not a regular file or a tracked deletion.")
        return paths

    def protect_local_files(self, target):
        additions = self.names("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "--diff-filter=A", "HEAD", target)
        require(not any(os.path.lexists(self.repo.root / path) for path in additions),
                "The target would replace a local path not tracked at HEAD (possibly ignored). Move it aside or use the worktree terminal.")

    def git_dir(self):
        return Path(os.fsdecode(self.git_output("rev-parse", "--absolute-git-dir")).rstrip("\n"))

    def in_progress(self):
        directory = self.git_dir()
        for marker, action in (("rebase-merge", "rebase"), ("rebase-apply", "rebase"), ("MERGE_HEAD", "merge"),
                               ("CHERRY_PICK_HEAD", "cherry-pick"), ("REVERT_HEAD", "revert"), ("sequencer", "another Git operation")):
            if (directory / marker).exists():
                return action
        return None

    def rebase_state(self, operation):
        state = self.git_dir() / "rebase-merge"
        require(state.is_dir() and not state.is_symlink(), "No supported merge-backend rebase is in progress in this worktree.")
        require(not (state / "update-refs").exists(), "This rebase can update other refs. Finish or abort it yourself in the worktree terminal.")
        branch = (state / "head-name").read_bytes().strip()
        require(branch.startswith(b"refs/heads/"), "This rebase isn't associated with a local branch.")
        listings = self.git_output("worktree", "list", "--porcelain", "-z").split(b"\0")
        require(b"branch " + branch not in listings, "The original branch is checked out in another worktree.")
        if operation != "rebase-abort":
            todo = (state / "git-rebase-todo").read_text(encoding="utf-8")
            require(all(not line.strip() or line.lstrip().startswith("#") or line.split()[0] in {"pick", "p"}
                        for line in todo.splitlines()), "Only a normal rebase with pick steps can continue here. Use the worktree terminal for an interactive rebase.")

    def approved_origin(self, *, push=False):
        flags = ["--push"] if push else []
        urls = self.git_output("remote", "get-url", *flags, "--all", "origin").decode().splitlines()
        expected = self.repo.scope.get("repo")
        require(expected and len(urls) == 1 and remote_slug(urls[0]) == expected,
                "Git network operations are only allowed against this PR's Bitbucket origin.")
        service = "receivepack" if push else "uploadpack"
        custom = self.git_output("config", "--get-regexp", rf"^remote\.origin\.(vcs|{service})$", codes=(0, 1))
        require(not custom.strip(), "Origin uses a custom Git transport. Use the worktree terminal instead.")

    def fetch_args(self, branch=None):
        self.approved_origin()
        spec = "+refs/heads/*:refs/remotes/origin/*" if branch is None else f"refs/heads/{branch}"
        if branch is not None:
            self.git_output("check-ref-format", spec)
        return [*NETWORK_OPTIONS, "fetch", "--atomic", "--no-tags", "--no-prune", "--no-prune-tags",
                "--no-recurse-submodules", "--no-write-fetch-head", "--refmap=", "origin", spec]

    def origin_tip(self, branch):
        self.approved_origin()
        ref = f"refs/heads/{branch}"
        self.git_output("check-ref-format", ref)
        code, stdout, stderr = self.command(*NETWORK_OPTIONS, "ls-remote", "--exit-code", "--refs", "origin", ref, timeout=55)
        require(code != 2, "The PR source branch is no longer on origin. Refresh the PR and try again.")
        require(code == 0, f"Couldn’t verify the PR source on origin: {render(stderr)}")
        sha, _, name = stdout.rstrip(b"\n").partition(b"\t")
        require(name == os.fsencode(ref) and re.fullmatch(rb"(?:[a-f0-9]{40}|[a-f0-9]{64})", sha),
                "Git returned an unexpected source ref from origin.")
        return sha.decode()

    def push_args(self, args):
        require(not set(args) - {"operation", "expectedHead", "forceWithLease"}, "The push target is fixed to this PR's source branch.")
        branch = self.active_branch().removeprefix("refs/heads/")
        require(not self.in_progress(), "Finish the current Git operation before pushing this branch.")
        head = self.commit_id("HEAD")
        require(args.get("expectedHead") == head, "Local HEAD changed. Inspect status and confirm the new commit before pushing.")
        source = self.repo.scope.get("source_branch")
        pin = self.repo.scope.get("head")
        require(isinstance(source, str) and source and isinstance(pin, str) and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", pin),
                "This review has no saved source branch or full pinned commit. Reopen the current PR before pushing.")
        ref = "refs/heads/" + source
        self.git_output("check-ref-format", ref)
        remote = self.git_output("config", "--get-all", f"branch.{branch}.remote", codes=(0, 1))
        merge = self.git_output("config", "--get-all", f"branch.{branch}.merge", codes=(0, 1))
        require(remote == b"origin\n" and merge == os.fsencode(ref + "\n"), "The checked-out branch does not track the PR source on origin.")
        self.approved_origin(push=True)
        mirror = self.git_output("config", "--type=bool", "--get-all", "remote.origin.mirror", codes=(0, 1))
        require(b"true" not in mirror.splitlines(), "Origin is configured as a mirror. Use the worktree terminal instead.")
        for mapping in self.git_output("config", "--get-all", "remote.origin.fetch", codes=(0, 1)).splitlines():
            name, _, destination = mapping.removeprefix(b"+").partition(b":")
            require(name.startswith(b"refs/heads/") and destination == b"refs/remotes/origin/" + name.removeprefix(b"refs/heads/"),
                    "Origin has a nonstandard ref mapping. Push from the worktree terminal instead.")
        options = self.git_output("config", "--get-all", "push.pushOption", codes=(0, 1))
        require(not options.strip(), "This checkout has custom Git push options. Use the worktree terminal instead.")
        if args.get("forceWithLease") is not True:
            code, _, _ = self.command("merge-base", "--is-ancestor", pin, head)
            require(code == 0, "Not a fast-forward from the reviewed commit. Explicitly request a force-push with lease after inspecting the rebase.")
        # Never use the tracking ref or a model-supplied expected remote SHA. Fetch cannot widen this lease.
        return [*NETWORK_OPTIONS, "push", "--porcelain", "--no-mirror", "--no-follow-tags", "--no-tags", "--signed=false",
                "--no-force-if-includes", "--recurse-submodules=no", f"--force-with-lease={ref}:{pin}", "origin", f"{head}:{ref}"]

    def run(self, args):
        operation = args.get("operation")
        if operation in INSPECTIONS:  # Older running hubs can still inspect during their edit turns.
            return self.inspect(args)
        if operation not in {"fetch", "push", "create-branch"}:
            self.safe_config()
        if operation == "stage":
            cmd = ["add", "-A", "--", *self.paths(args)]
        elif operation == "unstage":
            cmd = ["restore", "--staged", "--", *self.paths(args)]
        elif operation == "commit":
            self.active_branch()
            paths = set(self.paths(args))
            staged = set(self.names("diff", "--cached", "--name-only", "--no-renames"))
            require(staged and paths == staged, "Commit paths must match exactly the staged changes. Inspect the index first.")
            message = args.get("message", "")
            require(isinstance(message, str) and 0 < len(message.strip()) <= 2000, "Provide a commit message (up to 2,000 characters).")
            cmd = ["commit", "--no-gpg-sign", "--message", message]
        elif operation == "fetch":
            cmd = self.fetch_args()
        elif operation == "push":
            cmd = self.push_args(args)
        elif operation == "rebase":
            self.active_branch()
            require(not self.in_progress(), "Finish the current Git operation before starting another.")
            cmd = ["rebase", "--merge", "--no-update-refs", "--no-autostash", "--no-autosquash", "--no-rebase-merges", "--no-gpg-sign"]
            target = self.commit_id(args.get("target"))
            onto = self.commit_id(args["onto"]) if args.get("onto") else None
            self.protect_local_files(onto or target)
            if onto:
                cmd += ["--onto", onto]
            cmd.append(target)
        elif operation in {"rebase-continue", "rebase-abort", "rebase-skip"}:
            self.rebase_state(operation)
            cmd = ["rebase", "--" + operation.removeprefix("rebase-")]
        elif operation in {"merge", "cherry-pick"}:
            self.active_branch()
            require(not self.in_progress(), "Finish the current Git operation before starting another.")
            require(not any(row and not row.startswith(b"?? ") for row in self.status_rows()), "Start from a clean tracked worktree and index.")
            flags = ["--no-edit", "--no-autostash", "--no-overwrite-ignore"] if operation == "merge" else []
            cmd = [operation, "--no-gpg-sign", *flags, self.commit_id(args.get("target"))]
        elif operation in {"merge-continue", "merge-abort", "cherry-pick-continue", "cherry-pick-abort"}:
            self.active_branch()
            action, step = operation.rsplit("-", 1)
            require(self.in_progress() == action, f"No {action} is in progress here.")
            if action == "cherry-pick":
                require(not (self.git_dir() / "sequencer").exists(), "Only single-commit cherry-picks can be continued here.")
            cmd = [action, "--" + step]
        elif operation == "create-branch":
            name = args.get("branch")
            require(isinstance(name, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", name)), "Choose a valid local branch name.")
            self.git_output("check-ref-format", "refs/heads/" + name)
            cmd = ["branch", "--no-track", "--", name, self.commit_id(args.get("target", "HEAD"))]
        elif operation == "move-branch":
            self.active_branch()
            require(args.get("expectedHead") == self.commit_id("HEAD"), "HEAD changed. Inspect status before moving this branch.")
            require(not any(self.status_rows()), "Moving the branch requires a clean worktree and index, including no untracked files.")
            require(not self.in_progress(), "Finish the current Git operation before moving this branch.")
            target = self.commit_id(args.get("target"))
            self.protect_local_files(target)
            cmd = ["reset", "--keep", target, "--"]
        else:
            raise GitActionError("Unsupported Git operation. Use the worktree terminal for arbitrary Git commands.")
        code, out, err = self.command(*cmd, timeout=55)
        result = {"ok": code == 0, "exitCode": code, "output": render(out), "gitMessage": render(err)}
        if operation == "push" and code and b"stale info" in out + err:
            result["gitMessage"] += "\nThe PR source moved since this review was pinned. Inspect the new revision; fetching does not change the lease."
        return result
