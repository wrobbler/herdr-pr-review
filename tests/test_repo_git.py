import contextlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import review
import review_ai
from review_git import GitActionError, WorktreeGit
from review_repo import RepoError, Repository, checked_path, permitted


class WorktreeGitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name).resolve()
        self.root, self.worktree = folder / "main", folder / "pr-worktree"
        self.root.mkdir()
        review.git(self.root, "init", "-qb", "main")
        review.git(self.root, "config", "user.name", "PR Git Fixture")
        review.git(self.root, "config", "user.email", "fixture@example.test")
        self.base = self.commit(self.root, "shared.txt", "base\n")
        review.git(self.root, "worktree", "add", "-b", "pr", self.worktree, self.base)
        self.scope = review_ai.repo_scope({"repo": "workspace/repo", "root": str(self.root), "worktree": str(self.worktree),
                                          "common": str(self.root / ".git"), "base": self.base, "head": self.base},
                                         live=True, writable=True)
        self.repo = Repository(self.scope)

    def sha(self, folder, rev="HEAD"):
        return review.git(folder, "rev-parse", "--verify", rev).decode().strip()

    def commit(self, root, path, text):
        (root / path).write_text(text)
        review.git(root, "add", "--", path)
        review.git(root, "commit", "--no-gpg-sign", "-qm", f"Fixture {path}")
        return self.sha(root)

    def git_action(self, operation, **args):
        return self.repo.run("git", {"operation": operation, **args}, authorized=True)

    def test_git_mutations_are_not_available_without_an_authorized_hub_turn(self):
        with self.assertRaisesRegex(RepoError, "read-only"):
            self.repo.run("git", {"operation": "fetch"})
        thread = Repository({**self.scope, "writable": False})
        with self.assertRaisesRegex(RepoError, "read-only"):
            thread.run("git", {"operation": "rebase", "target": "main"}, authorized=True)
        for action in ("fetch", "rebase", "stage", "commit", "push", "update-ref"):
            with self.assertRaisesRegex(GitActionError, "only inspects Git"):
                self.repo.run("git-inspect", {"operation": action}, authorized=True)
        for action in ("update-ref", "config", "worktree", "reset"):
            with self.assertRaisesRegex(GitActionError, "Unsupported"):
                self.git_action(action, target="refs/herdr-review/example/head")
        with self.assertRaisesRegex(GitActionError, "not Git options"):
            self.git_action("rebase", target="--exec=anything")

    def test_ordinary_discussion_can_read_current_and_other_local_or_cached_branch_history(self):
        topic = self.commit(self.worktree, "topic.ts", "PR only\n")
        earlier = self.commit(self.root, "other.ts", "old upstream\n")
        upstream = self.commit(self.root, "other.ts", "new upstream\n")
        self.commit(self.root, ".env.local", "password=fixture\n")
        review.git(self.root, "update-ref", "refs/remotes/origin/develop", upstream)
        index_path = Path(review.git(self.worktree, "rev-parse", "--path-format=absolute", "--git-path", "index").decode().strip())
        before = (index_path.read_bytes(), index_path.stat().st_mtime_ns, review.git(self.root, "show-ref"))
        thread = Repository({**self.scope, "writable": False})

        def inspect(operation, **args):
            return thread.run("git-inspect", {"operation": operation, **args})

        self.assertIn(topic, inspect("log")["output"])
        first = inspect("log", target="origin/develop", paths=["other.ts"], query="fixture", limit=1)
        self.assertIn(upstream, first["output"])
        self.assertEqual(first["nextOffset"], 1)
        self.assertIn(earlier, inspect("log", target="origin/develop", paths=["other.ts"], limit=1, offset=first["nextOffset"])["output"])
        self.assertNotIn(self.base, inspect("log", target="main", against="HEAD")["output"])
        self.assertIn("refs/remotes/origin/develop", inspect("refs", query="develop")["output"])
        commit = inspect("show", target=upstream, paths=["other.ts"])
        self.assertEqual(commit["changedPaths"], ["other.ts"])
        self.assertIn("+new upstream", commit["output"])
        self.assertEqual(inspect("show", target="main")["changedPaths"], [])
        self.assertNotIn("password=fixture", inspect("diff", target="main", against="HEAD")["output"])
        self.assertEqual(inspect("status")["head"], topic)
        with self.assertRaisesRegex(GitActionError, "No fetch was performed"):
            inspect("log", target="origin/not-fetched")
        self.assertEqual(before, (index_path.read_bytes(), index_path.stat().st_mtime_ns, review.git(self.root, "show-ref")))
        self.assertEqual(self.sha(self.worktree), topic)

    def test_independent_history_is_limited_to_the_pinned_head_or_base(self):
        pin = self.commit(self.worktree, "reviewed.ts", "pinned\n")
        newer = self.commit(self.worktree, "not-reviewed.ts", "later\n")
        pinned = Repository({**self.scope, "kind": "pinned", "root": str(self.root), "head": pin, "writable": False})
        out = pinned.run("git-inspect", {"operation": "log"})["output"]
        self.assertIn(pin, out)
        self.assertNotIn(newer, out)
        self.assertNotIn(pin, pinned.run("git-inspect", {"operation": "log", "revision": "base"})["output"])
        self.assertEqual(pinned.run("git-inspect", {"operation": "show", "target": self.base})["commit"], self.base)
        with self.assertRaisesRegex(GitActionError, "outside the selected pinned revision"):
            pinned.run("git-inspect", {"operation": "show", "target": newer})
        with self.assertRaisesRegex(GitActionError, "not a moving branch"):
            pinned.run("git-inspect", {"operation": "log", "target": "pr"})
        with self.assertRaises(GitActionError):
            pinned.run("git-inspect", {"operation": "status"})

    def test_rebase_updates_only_the_checked_out_branch_even_when_git_config_enables_update_refs(self):
        feature = self.commit(self.worktree, "feature.ts", "feature\n")
        upstream = self.commit(self.root, "upstream.ts", "upstream\n")
        pin = "refs/herdr-review/fixture/head"
        review.git(self.root, "update-ref", pin, feature)
        review.git(self.root, "branch", "keep-at-old-tip", feature)
        review.git(self.root, "config", "rebase.updateRefs", "true")
        result = self.git_action("rebase", target="main")
        self.assertTrue(result["ok"], result)
        self.assertNotEqual(self.sha(self.worktree), feature)
        self.assertEqual(self.sha(self.worktree, "HEAD^"), upstream)
        self.assertEqual(self.sha(self.root, "main"), upstream)
        self.assertEqual(self.sha(self.root, pin), feature)
        self.assertEqual(self.sha(self.root, "keep-at-old-tip"), feature)
        self.assertEqual(self.git_action("status")["status"], [])

    def test_conflicted_rebase_can_abort_then_resolve_and_continue(self):
        original = self.commit(self.worktree, "shared.txt", "PR edit\n")
        upstream = self.commit(self.root, "shared.txt", "Upstream edit\n")
        self.assertFalse(self.git_action("rebase", target="main")["ok"])
        self.assertEqual(self.git_action("status")["inProgress"], "rebase")
        result = self.git_action("rebase-abort")
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.sha(self.worktree), original)
        self.assertFalse(self.git_action("rebase", target="main")["ok"])
        (self.worktree / "shared.txt").write_text("resolved\n")
        result = self.git_action("stage", paths=["shared.txt"])
        self.assertTrue(result["ok"], result)
        result = self.git_action("rebase-continue")
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.sha(self.worktree, "HEAD^"), upstream)
        self.assertEqual((self.worktree / "shared.txt").read_text(), "resolved\n")

    def test_move_branch_checks_head_and_clean_tree_and_leaves_main_alone(self):
        upstream = self.commit(self.root, "upstream.ts", "upstream\n")
        with self.assertRaisesRegex(GitActionError, "HEAD changed"):
            self.git_action("move-branch", target="main", expectedHead=upstream)
        (self.worktree / "shared.txt").write_text("user changes\n")
        with self.assertRaisesRegex(GitActionError, "clean worktree"):
            self.git_action("move-branch", target="main", expectedHead=self.base)
        self.assertEqual((self.worktree / "shared.txt").read_text(), "user changes\n")
        (self.worktree / "shared.txt").write_text("base\n")
        result = self.git_action("move-branch", target="main", expectedHead=self.base)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.sha(self.worktree), upstream)
        self.assertEqual(self.sha(self.root), upstream)
        self.assertTrue((self.worktree / "upstream.ts").is_file())

    def test_rebase_and_branch_move_refuse_to_replace_ignored_local_files(self):
        self.commit(self.root, ".gitignore", "runtime.local\n")
        review.git(self.worktree, "merge", "--ff-only", "main")
        start = self.sha(self.worktree)
        (self.worktree / "runtime.local").write_text("local value\n")
        (self.root / "runtime.local").write_text("now tracked\n")
        review.git(self.root, "add", "-f", "--", "runtime.local")
        review.git(self.root, "commit", "--no-gpg-sign", "-qm", "Track runtime settings")
        for action in ("rebase", "move-branch"):
            with self.assertRaisesRegex(GitActionError, "replace a local path"):
                self.git_action(action, target="main", expectedHead=start)
        self.assertEqual(self.sha(self.worktree), start)
        self.assertEqual((self.worktree / "runtime.local").read_text(), "local value\n")

    def test_ref_changing_actions_stage_exact_files_and_protect_unrelated_changes(self):
        (self.worktree / "new.ts").write_text("new\n")
        (self.worktree / "shared.txt").write_text("changed\n")
        self.assertTrue(self.git_action("stage", paths=["new.ts", "shared.txt"])["ok"])
        with self.assertRaisesRegex(GitActionError, "paths must match"):
            self.git_action("commit", paths=["new.ts"], message="Add file")
        self.assertTrue(self.git_action("unstage", paths=["shared.txt"])["ok"])
        self.assertTrue(self.git_action("commit", paths=["new.ts"], message="Add file")["ok"])
        self.assertEqual(self.git_action("status")["status"], [" M shared.txt"])
        with self.assertRaises(RepoError):
            self.git_action("stage", paths=[".env.local"])

    def test_can_merge_and_cherry_pick_without_switching_worktrees(self):
        target = self.commit(self.root, "one.ts", "one\n")
        self.assertTrue(self.git_action("cherry-pick", target=target)["ok"])
        self.assertTrue((self.worktree / "one.ts").exists())
        self.commit(self.root, "two.ts", "two\n")
        self.assertTrue(self.git_action("merge", target="main")["ok"])
        self.assertTrue((self.worktree / "two.ts").exists())
        self.assertEqual(self.git_action("status")["branch"], "pr")

    def test_fetch_is_pinned_to_the_pr_remote_and_cannot_change_local_refs(self):
        tool = WorktreeGit(self.repo, checked_path, permitted)
        for url in (b"git@bitbucket.org:another/repo.git\n", b"file:///somewhere/repo\n"):
            with patch.object(tool, "git_output", return_value=url), self.assertRaisesRegex(GitActionError, "Bitbucket origin"):
                tool.fetch_args()
        with patch.object(tool, "git_output", side_effect=[b"git@bitbucket.org:workspace/repo.git\n", b""]):
            args = tool.fetch_args()
        self.assertEqual(args[-2:], ["origin", "+refs/heads/*:refs/remotes/origin/*"])
        self.assertIn("--refmap=", args)
        self.assertIn("--no-prune", args)

    def push_fixture(self):
        remote = self.root.parent / "origin.git"
        review.git(self.root.parent, "init", "--bare", "-q", remote)
        pin = self.commit(self.worktree, "feature.ts", "first version\n")
        review.git(self.root, "remote", "add", "origin", str(remote))
        review.git(self.root, "config", "branch.pr.remote", "origin")
        review.git(self.root, "config", "branch.pr.merge", "refs/heads/feature/source")
        review.git(self.worktree, "push", "origin", "HEAD:refs/heads/feature/source", "main:refs/heads/main")
        self.scope.update(head=pin, source_branch="feature/source")
        return remote, pin

    @contextlib.contextmanager
    def loopback_push(self):
        # Only the test substitutes the network transport; Git still enforces the real refspec and lease.
        with (patch.object(WorktreeGit, "approved_origin"),
              patch("review_git.NETWORK_OPTIONS", ("-c", "protocol.allow=never", "-c", "protocol.file.allow=always"))):
            yield

    def test_force_with_lease_pushes_the_rebased_tracking_branch_to_the_pr_source_only(self):
        remote, pin = self.push_fixture()
        base_on_remote = self.sha(remote, "refs/heads/main")
        upstream = self.commit(self.root, "upstream.ts", "upstream\n")
        self.assertTrue(self.git_action("rebase", target=upstream)["ok"])
        rebased = self.sha(self.worktree)
        self.assertNotEqual(rebased, pin)
        with self.loopback_push():
            with self.assertRaisesRegex(GitActionError, "Local HEAD changed"):
                self.git_action("push", expectedHead=pin, forceWithLease=True)
            with self.assertRaisesRegex(GitActionError, "target is fixed"):
                self.git_action("push", expectedHead=rebased, target="main", forceWithLease=True)
            with self.assertRaisesRegex(GitActionError, "Not a fast-forward"):
                self.git_action("push", expectedHead=rebased)
            result = self.git_action("push", expectedHead=rebased, forceWithLease=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.sha(remote, "refs/heads/feature/source"), rebased)
        self.assertEqual(self.sha(remote, "refs/heads/main"), base_on_remote)
        self.assertEqual(self.scope["head"], pin)

    def test_fetching_an_updated_remote_tip_does_not_widen_a_force_push_lease(self):
        remote, pin = self.push_fixture()
        self.commit(self.root, "upstream.ts", "upstream\n")
        self.assertTrue(self.git_action("rebase", target="main")["ok"])
        rebased = self.sha(self.worktree)
        colleague = self.root.parent / "peer"
        review.git(self.root, "worktree", "add", "-b", "peer", colleague, pin)
        newer = self.commit(colleague, "peer.ts", "someone else's commit\n")
        review.git(colleague, "push", "origin", "HEAD:refs/heads/feature/source")
        review.git(self.worktree, "fetch", "origin")
        self.assertEqual(self.sha(self.worktree, "refs/remotes/origin/feature/source"), newer)
        with self.loopback_push():
            result = self.git_action("push", expectedHead=rebased, forceWithLease=True)
        self.assertFalse(result["ok"], result)
        self.assertIn("source moved since this review was pinned", result["gitMessage"])
        self.assertEqual(self.sha(remote, "refs/heads/feature/source"), newer)

    def test_push_without_force_advances_a_branch_without_rewriting_the_pin(self):
        remote, pin = self.push_fixture()
        head = self.commit(self.worktree, "extra.ts", "fast-forward\n")
        with self.loopback_push():
            result = self.git_action("push", expectedHead=head)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.sha(remote, "refs/heads/feature/source"), head)
        self.assertEqual(self.sha(remote, "refs/heads/feature/source^"), pin)

    def test_push_refuses_wrong_upstream_and_nonstandard_tracking_mappings(self):
        self.push_fixture()
        head = self.commit(self.worktree, "extra.ts", "ordinary fast-forward\n")
        review.git(self.root, "config", "branch.pr.merge", "refs/heads/main")
        with self.assertRaisesRegex(GitActionError, "does not track the PR source"):
            self.git_action("push", expectedHead=head, forceWithLease=True)
        review.git(self.root, "config", "branch.pr.merge", "refs/heads/feature/source")
        with self.assertRaisesRegex(GitActionError, "PR's Bitbucket origin"):
            self.git_action("push", expectedHead=head)
        review.git(self.root, "config", "remote.origin.fetch", "+refs/heads/*:refs/heads/*")
        with self.loopback_push(), self.assertRaisesRegex(GitActionError, "nonstandard ref mapping"):
            self.git_action("push", expectedHead=head)

    def test_push_checks_the_effective_push_url_not_the_fetch_url(self):
        self.push_fixture()
        tool = WorktreeGit(self.repo, checked_path, permitted)
        review.git(self.root, "remote", "set-url", "origin", "https://bitbucket.org/workspace/repo.git")
        tool.approved_origin()
        for url in ("https://bitbucket.org/other/repo.git", "https://unrelated.example?@bitbucket.org/workspace/repo.git"):
            review.git(self.root, "remote", "set-url", "--push", "origin", url)
            with self.assertRaisesRegex(GitActionError, "PR's Bitbucket origin"):
                tool.approved_origin(push=True)
        review.git(self.root, "remote", "set-url", "--push", "origin", "ssh://git@ssh.bitbucket.org:443/workspace/repo.git")
        tool.approved_origin(push=True)

    def branch_update_fixture(self):
        remote, first = self.push_fixture()
        review.git(self.worktree, "branch", "-m", "feature/source")
        author = self.root.parent / "author"
        review.git(self.root, "worktree", "add", "-b", "author", author, first)
        published = self.commit(author, "published.ts", "published\n")
        review.git(author, "push", "origin", "HEAD:refs/heads/feature/source")
        target = self.sha(remote, "refs/heads/main")
        s = {**self.scope, "root": str(self.root), "worktree": str(self.worktree), "number": 3695,
             "head": published, "remote_head": published[:12], "remote_target": target[:12]}
        repo = {"full_name": s["repo"]}
        pr = {"state": "OPEN", "source": {"repository": repo, "branch": {"name": s["source_branch"]}, "commit": {"hash": published[:12]}},
              "destination": {"repository": repo, "branch": {"name": "main"}, "commit": {"hash": target[:12]}}}
        state = self.root.parent / "review-state"
        state.mkdir()
        return SimpleNamespace(pr=lambda *_: pr), s, remote, first, author, state

    def test_pr_update_fast_forwards_the_original_branch_without_changing_the_review_pin(self):
        api, s, remote, first, _, state = self.branch_update_fixture()
        pinned_ref = "refs/herdr-review/example/head"
        review.git(self.root, "update-ref", pinned_ref, first)
        published = s["head"]
        s.update(head=first, remote_head=first[:12])
        with self.loopback_push(), patch.object(review, "STATE", state):
            plan = review.plan_branch_update(api, s)
            self.assertEqual((plan["ahead"], plan["behind"], plan["dirty"]), (0, 1, False))
            self.assertEqual(self.sha(self.worktree), first)
            result = review.apply_branch_update(api, s, "fast-forward", plan["local"], plan["remote"])
        self.assertIsNone(result["backup"])
        self.assertTrue(result["reviewUpdated"])
        self.assertEqual(self.sha(self.worktree), published)
        self.assertEqual(self.sha(remote, "refs/heads/feature/source"), published)
        self.assertEqual(self.sha(self.worktree, "refs/remotes/origin/feature/source"), published)
        self.assertEqual(review.checked_out_branch(self.worktree), "feature/source")
        self.assertEqual(review.upstream(self.worktree, "feature/source"), (b"origin\n", b"refs/heads/feature/source\n"))
        self.assertEqual(self.sha(self.worktree, pinned_ref), first)
        self.assertFalse(review.checkout_info(s)["pinned"])

    def test_diverged_pr_can_match_bitbucket_only_after_preserving_the_original_tip(self):
        api, s, remote, _, _, state = self.branch_update_fixture()
        local = self.commit(self.worktree, "unpublished.ts", "keep me\n")
        with self.loopback_push(), patch.object(review, "STATE", state):
            plan = review.plan_branch_update(api, s)
            self.assertEqual((plan["ahead"], plan["behind"]), (1, 1))
            with self.assertRaisesRegex(review.ReviewError, "cannot fast-forward"):
                review.apply_branch_update(api, s, "fast-forward", plan["local"], plan["remote"])
            self.assertEqual(self.sha(self.worktree), local)
            result = review.apply_branch_update(api, s, "match-with-backup", plan["local"], plan["remote"])
        self.assertFalse(result["reviewUpdated"])
        self.assertEqual(self.sha(self.worktree), s["head"])
        self.assertTrue(review.checkout_info(s)["pinned"])
        self.assertEqual(self.sha(self.root, f"refs/heads/{result['backup']}"), local)
        self.assertEqual(self.sha(remote, "refs/heads/feature/source"), s["head"])
        self.assertEqual(review.checked_out_branch(self.worktree), "feature/source")

    def test_pr_update_rechecks_dirty_worktree_and_origin_after_confirmation(self):
        api, s, _, first, author, state = self.branch_update_fixture()
        scratch = self.worktree / "shared.txt"
        with self.loopback_push(), patch.object(review, "STATE", state):
            plan = review.plan_branch_update(api, s)
            scratch.write_text("uncommitted\n")
            with self.assertRaisesRegex(review.ReviewError, "worktree and index must be clean"):
                review.apply_branch_update(api, s, "fast-forward", plan["local"], plan["remote"])
            self.assertEqual(scratch.read_text(), "uncommitted\n")
            scratch.write_text("base\n")
            self.commit(author, "race.ts", "origin moved while API still shows the old tip\n")
            review.git(author, "push", "origin", "HEAD:refs/heads/feature/source")
            with self.assertRaisesRegex(review.ReviewError, "origin and Bitbucket disagree"):
                review.apply_branch_update(api, s, "fast-forward", plan["local"], plan["remote"])
        self.assertEqual(self.sha(self.worktree), first)

    def test_pr_update_preserves_ignored_collision_and_refuses_symbolic_tracking_ref(self):
        api, s, _, first, _, state = self.branch_update_fixture()
        local_file = self.worktree / "published.ts"
        (self.root / ".git/info/exclude").write_text("published.ts\n")
        local_file.write_text("ignored local file\n")
        with self.loopback_push(), patch.object(review, "STATE", state):
            plan = review.plan_branch_update(api, s)
            self.assertFalse(plan["dirty"])
            with self.assertRaisesRegex(GitActionError, "replace a local path"):
                review.apply_branch_update(api, s, "fast-forward", plan["local"], plan["remote"])
            self.assertEqual(local_file.read_text(), "ignored local file\n")
            local_file.unlink()
            review.git(self.worktree, "symbolic-ref", "refs/remotes/origin/feature/source", "refs/heads/feature/source")
            with self.assertRaisesRegex(review.ReviewError, "remote-tracking ref is symbolic"):
                review.apply_branch_update(api, s, "fast-forward", plan["local"], plan["remote"])
        self.assertEqual(self.sha(self.worktree), first)

    def test_pr_update_preview_can_download_a_new_commit_without_moving_any_refs(self):
        api, s, remote, first, _, state = self.branch_update_fixture()
        peer = self.root.parent / "peer"
        review.git(self.root, "clone", "-qb", "feature/source", remote, peer)
        unpublished = self.commit(peer, "new.ts", "only in peer clone\n")
        review.git(peer, "push", "origin", "HEAD:refs/heads/feature/source")
        api.pr()["source"]["commit"]["hash"] = unpublished[:12]
        refs = review.git(self.root, "show-ref")
        self.assertIsNone(review.git(self.root, "cat-file", "-t", unpublished, check=False))
        with self.loopback_push(), patch.object(review, "STATE", state):
            plan = review.plan_branch_update(api, s)
            self.assertEqual(plan["remote"], unpublished)
            self.assertTrue(plan["reviewUpdated"])
            self.assertEqual(review.git(self.root, "show-ref"), refs)
            self.assertEqual(self.sha(self.worktree), first)

    def test_git_operations_do_not_run_external_filters_or_merge_drivers(self):
        review.git(self.root, "config", "filter.local.clean", "some-command")
        with self.assertRaisesRegex(GitActionError, "external Git filters"):
            self.git_action("stage", paths=["shared.txt"])
