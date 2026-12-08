import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import review
from review_comments import map_comments

FILES = [{"old": "old.ts", "new": "new.ts"}, {"old": "deleted.ts", "new": None},
         {"old": None, "new": "added.ts"}]
BASE = "b" * 40


def comment(number, inline=None, parent=None, **extra):
    return {"id": number, "inline": inline, "parent": {"id": parent} if parent is not None else None,
            "user": {"display_name": "Test reviewer"}, "content": {"raw": f"Comment {number}"}, **extra}


class InlineTests(unittest.TestCase):
    def test_map_sides_renames_and_replies_without_moving_outdated_comments(self):
        data = [comment(1, {"path": "new.ts", "to": 7, "from": None}),
                comment(2, {"path": "new.ts", "from": 12, "base_rev": BASE[:12]}, resolution={"type": "resolution"}),
                comment(3, None, parent=2), comment(4, {"path": "deleted.ts", "from": 3}),
                comment(5, {"path": "added.ts", "to": 9, "outdated": True}), comment(6, None, parent=5),
                comment(7, {"path": "added.ts", "to": 9}, pending=True),
                comment(8, {"path": "deleted.ts", "from": 3, "base_rev": "c" * 12}),
                comment(9, {"path": "unrelated.ts", "to": 10}), comment(10, None, parent=10),
                comment(11, {"path": "new.ts", "from": 10, "to": 9}),
                comment(12, None, parent=1000)]
        actual = map_comments(data, FILES, BASE)
        self.assertEqual([(a["id"], a["side"], a["path"], a["line"]) for a in actual],
                         [(1, "new", "new.ts", 7), (2, "old", "old.ts", 12), (3, "old", "old.ts", 12),
                          (4, "old", "deleted.ts", 3), (11, "new", "new.ts", 9)])
        self.assertTrue(actual[2]["reply"] and actual[2]["resolved"])
        self.assertEqual(actual[2]["thread"], 2)

    def test_sync_updates_sidebar_but_does_not_move_inline_comments_across_revisions(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "STATE", Path(tmp)), review.database() as db:
            repo, n, sid = "workspace/repo", 1, "0" * 24
            head, dst = "a" * 12, "b" * 12
            s = {"id": sid, "repo": repo, "number": n, "remote_head": head, "remote_target": dst,
                 "files": FILES, "base": BASE}

            def current(source):
                return {"state": "OPEN", "source": {"commit": {"hash": source}},
                        "destination": {"commit": {"hash": dst}}}

            class API:
                rows = [comment(1, {"path": "new.ts", "to": 7})]
                versions = iter([current(head), current(head)])

                def pr(self, *_):
                    return next(self.versions)

                def pages(self, _):
                    return iter(self.rows)

                def request(self, _):
                    return {"uuid": "{viewer}"}

            api = API()
            self.assertEqual(review.sync_comments(db, api, s), {"status": "current", "verdict": "none"})
            db.execute("INSERT INTO drafts(session,side,path,line,content) VALUES (?,?,?,?,?)",
                       (sid, "old", "deleted.ts", 11, "Saved locally"))
            api.rows = [comment(1, {"path": "new.ts", "to": 24}), comment(2)]
            api.versions = iter([current(head), current("c" * 12)])
            self.assertEqual(review.sync_comments(db, api, s), {"status": "updated", "verdict": "none"})
            latest = review.cached_pr_comments(db, s)
            self.assertEqual([(row["id"], row["line"]) for row in (latest or [])], [(1, 24), (2, None)])
            cached = review.annotations(db, s)["comments"]
            self.assertEqual([(x["state"], x["path"], x["line"]) for x in cached],
                             [("bitbucket", "new.ts", 7), ("draft", "deleted.ts", 11)])


class WorktreeTests(unittest.TestCase):
    def test_resolve_primary_checkout_when_started_from_another_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve() / "test-repo"
            repo.mkdir()
            review.git(repo, "init", "-q")
            review.git(repo, "remote", "add", "origin", "git@bitbucket.org:workspace/repo.git")
            review.git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "init", "--allow-empty")
            linked = repo.with_name("linked")
            review.git(repo, "worktree", "add", "--detach", linked, "HEAD")
            ctx = review.repo_at([str(linked)])
            self.assertEqual(ctx, {"root": str(repo), "repo": "workspace/repo", "common": str(repo / ".git")})
            self.assertIsNotNone(ctx)
            if ctx is None:
                return
            self.assertEqual(review.review_path(ctx, 22, "a" * 24, Path(tmp)),
                             repo.with_name("test-repo-wt") / "pr-22-aaaaaaaaaaaa")

    def test_reopening_legacy_review_preserves_drafts_and_leaves_old_checkout_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root, legacy = base / "repo", base / "legacy-checkout"
            root.mkdir()
            review.git(root, "init", "-q")
            review.git(root, "remote", "add", "origin", "git@bitbucket.org:workspace/repo.git")
            review.git(root, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "init", "--allow-empty")
            head = review.git(root, "rev-parse", "HEAD").decode().strip()
            review.git(root, "worktree", "add", "--detach", legacy, head)
            (legacy / "local.txt").write_text("leave this here")
            common, repo, number = str(root / ".git"), "workspace/repo", 42
            sid = hashlib.sha256(json.dumps([common, repo, number, head, head]).encode()).hexdigest()[:24]
            old = {"id": sid, "worktree": str(legacy), "head": head, "files": []}
            ref = {"commit": {"hash": head}, "repository": {"full_name": repo}, "branch": {"name": "feature/pr"}}

            class API:
                def pr(self, *_):
                    return {"state": "OPEN", "title": "Review", "source": ref, "destination": ref}

            with patch.object(review, "STATE", base / "state"), review.database() as db:
                db.execute("INSERT INTO sessions VALUES (?, ?)", (sid, json.dumps(old)))
                db.execute("INSERT INTO drafts(session,side,path,line,content) VALUES (?,?,?,?,?)",
                           (sid, "new", "file.ts", 3, "keep this draft"))
                db.commit()
                new = review.prepare(db, API(), legacy, number, base)
                self.assertEqual(new["id"], sid)
                self.assertEqual(Path(new["worktree"]), base / "repo-wt" / f"pr-42-{sid[:12]}")
                self.assertEqual(review.checked_out_branch(new["worktree"]), "feature/pr")
                self.assertIsNone(review.checked_out_branch(legacy))
                self.assertEqual((legacy / "local.txt").read_text(), "leave this here")
                self.assertEqual(review.list_drafts(db, sid)[0]["content"], "keep this draft")

    def test_review_path_prefers_repository_override_and_then_existing_convention(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            main = root / "checkout"
            main.mkdir()
            ctx = {"repo": "workspace/slug", "root": str(main)}
            app_home = root / "herdr"
            app_home.mkdir()
            (app_home / "settings.json").write_text(json.dumps({"worktrees": {"directory": str(root / "herdr-worktrees")}}))
            def path():
                return review.review_path(ctx, 11, "f" * 24, app_home)

            name = "pr-11-ffffffffffff"
            self.assertEqual(path(), root / "herdr-worktrees" / "slug" / name)
            sibling = root / "checkout-wt"
            sibling.mkdir()
            self.assertEqual(path(), sibling / name)
            settings = app_home / "bitbucket-review.json"
            custom = {"repositories": {ctx["repo"]: {"worktreesDirectory": str(root / "custom")}}}
            settings.write_text(json.dumps(custom))
            self.assertEqual(path(), root / "custom" / name)
            custom["repositories"][ctx["repo"]]["worktreesDirectory"] = str(main / "nested")
            settings.write_text(json.dumps(custom))
            with self.assertRaisesRegex(review.ReviewError, "outside the main"):
                path()


if __name__ == "__main__":
    unittest.main()
