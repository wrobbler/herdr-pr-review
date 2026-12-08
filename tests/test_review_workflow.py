import copy
import json
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import review
from review_files import identify_files, set_reviewed, visible_reviewed_ids

DIFF = '''--- a/code.ts
+++ b/code.ts
@@ -0,0 +1,2 @@
+first
+second
'''
VIEWER = {"uuid": "{self}"}


def current():
    return {"state": "OPEN", "source": {"commit": {"hash": "a" * 12}},
            "destination": {"commit": {"hash": "b" * 12}}, "participants": []}


class FakeBitbucket:
    def __init__(self):
        self.item = current()
        self.writes = []
        self.fail_comment: int | None = None
        self.move_after_comment = False
        self.concurrent: Callable[[], None] | None = None
        self.diff_reads = 0

    def pr(self, *_):
        return copy.deepcopy(self.item)

    def request(self, url, *, text=False, body=None, method=None):
        if url == "/user":
            return VIEWER
        root = "/repositories/workspace/repo/pullrequests/7"
        if url == root + "/diff" and text:
            self.diff_reads += 1
            return DIFF
        if url == root + "/comments" and body is not None:
            if self.fail_comment == len(self.writes) + 1:
                raise review.ResponseError(400, "Rejected comment")
            self.writes.append(("comment", body["inline"]["to"]))
            if self.move_after_comment:
                self.item["source"]["commit"]["hash"] = "c" * 12
            if self.concurrent:
                self.concurrent()
            return {"id": 80 + len(self.writes)}
        if method == "POST" and url in {root + "/approve", root + "/request-changes"} and body is None:
            self.writes.append((url.removeprefix(root + "/"), None))
            return {}
        raise AssertionError((url, text, body, method))


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = patch.object(review, "STATE", Path(tmp.name))
        state.start()
        self.addCleanup(state.stop)
        checkout = patch.object(review, "verify_checkout")
        checkout.start()
        self.addCleanup(checkout.stop)
        git = patch.object(review, "git", return_value=b"first\nsecond\n")
        git.start()
        self.addCleanup(git.stop)
        context = review.database()
        self.db = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.api = FakeBitbucket()
        self.s = {"id": "1" * 24, "repo": "workspace/repo", "number": 7, "head": "a" * 40, "base": "b" * 40,
                  "remote_head": "a" * 12, "remote_target": "b" * 12, "worktree": tmp.name,
                  "files": [{"new": "code.ts", "old": "code.ts"}], "index": review.changed_lines(DIFF)}

    def add(self, line, text):
        self.db.execute("INSERT INTO drafts(session,side,path,line,content) VALUES (?,?,?,?,?)",
                        (self.s["id"], "new", "code.ts", line, text))
        self.db.commit()

    def snapshot(self):
        return review.review_snapshot(review.pending_drafts(self.db, self.s["id"]))

    def submit(self, verdict, snapshot=None, expected="none"):
        return review.submit_review(self.db, self.api, self.s, verdict, snapshot or self.snapshot(), expected)

    def test_submit_posts_all_reviewed_drafts_before_verdict(self):
        self.add(1, "First comment")
        self.add(2, "Second comment")
        result = self.submit("approve")
        self.assertEqual(self.api.writes, [("comment", 1), ("comment", 2), ("approve", None)])
        self.assertEqual(result, {"comments": [81, 82], "verdict": "approve", "warning": None})
        self.assertEqual(self.api.diff_reads, 1)

    def test_comment_only_and_request_changes_are_separate_actions(self):
        with self.assertRaisesRegex(review.ReviewError, "no private drafts"):
            self.submit("comment-only")
        self.add(1, "Comment only")
        self.assertIsNone(self.submit("comment-only")["verdict"])
        self.assertEqual(self.submit("request-changes")["verdict"], "request-changes")
        self.assertEqual(self.api.writes, [("comment", 1), ("request-changes", None)])

    def test_stale_preview_and_changed_verdict_write_nothing(self):
        preview = self.snapshot()
        self.add(1, "Added after preview")
        with self.assertRaisesRegex(review.ReviewError, "Drafts changed"):
            self.submit("approve", preview)
        self.api.item["participants"] = [{"user": VIEWER, "state": "changes_requested", "approved": False}]
        with self.assertRaisesRegex(review.ReviewError, "verdict changed"):
            self.submit("approve")
        self.api.item["destination"]["commit"]["hash"] = "d" * 12
        with self.assertRaisesRegex(review.ReviewError, "PR changed"):
            self.submit("comment-only")
        self.assertEqual(self.api.writes, [])

    def test_committed_comment_is_not_reposted_after_a_partial_failure(self):
        self.add(1, "First comment")
        self.add(2, "Second comment")
        self.api.fail_comment = 2
        result = self.submit("approve")
        self.assertEqual(result["comments"], [81])
        self.assertIsNone(result["verdict"])
        self.assertIn("Rejected comment", result["warning"])
        self.assertEqual([row["line"] for row in review.pending_drafts(self.db, self.s["id"])], [2])
        self.api.fail_comment = None
        self.assertEqual(self.submit("approve")["comments"], [82])
        self.assertEqual(self.api.writes, [("comment", 1), ("comment", 2), ("approve", None)])

    def test_never_sends_verdict_when_revision_moves_after_a_comment(self):
        self.add(1, "First comment")
        self.api.move_after_comment = True
        result = self.submit("approve")
        self.assertEqual(result["comments"], [81])
        self.assertIsNone(result["verdict"])
        self.assertIn("moved", result["warning"])
        self.assertEqual(self.api.writes, [("comment", 1)])

    def test_new_drafts_during_submission_are_not_posted_or_skipped_without_notice(self):
        self.add(1, "First comment")
        self.api.concurrent = lambda: self.add(2, "New comment")
        result = self.submit("approve")
        self.assertEqual(result["comments"], [81])
        self.assertIn("New drafts", result["warning"])
        self.assertEqual(self.api.writes, [("comment", 1)])


class FileReviewTests(unittest.TestCase):
    def test_path_rename_and_mode_are_part_of_the_diff_identity(self):
        files = [{"old": "old.ts", "new": "new.ts", "status": "renamed"}]
        a, b = b"100644 blob ab\told.ts\0", b"100644 blob cd\tnew.ts\0"
        key = identify_files(files, a, b)[0]["review_id"]
        self.assertIsNotNone(key)
        self.assertNotEqual(identify_files(files, a, b.replace(b"100644", b"100755"))[0]["review_id"], key)
        self.assertNotEqual(identify_files(files, a, b.replace(b"cd", b"ef"))[0]["review_id"], key)
        self.assertIsNone(identify_files(files, a, b.replace(b"new.ts", b"unrelated.ts"))[0]["review_id"])

    def test_prepare_carries_only_exact_file_checks_and_never_resurrects_unchecked_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            root = parent / "checkout"
            root.mkdir()
            review.git(root, "init", "-q")
            review.git(root, "remote", "add", "origin", "git@bitbucket.org:workspace/repo.git")

            def commit(a, b):
                (root / "a.ts").write_text(a + "\n")
                (root / "b.ts").write_text(b + "\n")
                review.git(root, "add", ".")
                review.git(root, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "fixture")
                return review.git(root, "rev-parse", "HEAD").decode().strip()

            base = commit("base a", "base b")
            head1 = commit("head a", "head b")
            head2 = commit("head a", "new b")
            branch = {"repository": {"full_name": "workspace/repo"}, "branch": {"name": "feature/pr"}}

            class API:
                head = head1

                def pr(self, *_):
                    return {"state": "OPEN", "title": "Review", "source": {**branch, "commit": {"hash": self.head}},
                            "destination": {**branch, "commit": {"hash": base}}}

                def pages(self, _):
                    return iter([{"old": {"path": file}, "new": {"path": file}, "status": "modified"}
                                 for file in ("a.ts", "b.ts")])

                def request(self, _, *, text):
                    assert text
                    return review.git(root, "diff", base, self.head, "--").decode()

            api = API()
            with patch.object(review, "STATE", parent / "state"), review.database() as db:
                prior = review.prepare(db, api, root, 7, parent)
                original = {file["new"]: file["review_id"] for file in prior["files"]}
                for key in original.values():
                    set_reviewed(db, prior["id"], key, True)
                (Path(prior["worktree"]) / "local.txt").write_text("leave this edit alone\n")
                api.head = head2
                latest = review.prepare(db, api, root, 7, parent, prior["id"])
                self.assertNotEqual(prior["id"], latest["id"])
                self.assertEqual(prior["worktree"], latest["worktree"])
                self.assertEqual(review.checked_out_branch(latest["worktree"]), "feature/pr")
                self.assertEqual(review.worktree_head(latest), head1)
                self.assertEqual((Path(latest["worktree"]) / "local.txt").read_text(), "leave this edit alone\n")
                self.assertFalse(review.checkout_info(latest)["pinned"])
                self.assertEqual(visible_reviewed_ids(db, latest), [original["a.ts"]])
                self.assertNotEqual(latest["files"][1]["review_id"], original["b.ts"])
                self.assertCountEqual(visible_reviewed_ids(db, prior), original.values())
                set_reviewed(db, latest["id"], original["a.ts"], False)
                reopened = review.prepare(db, api, root, 7, parent, prior["id"])
                self.assertEqual(visible_reviewed_ids(db, reopened), [])
                self.assertEqual(json.loads(db.execute("SELECT payload FROM sessions WHERE id=?", (latest["id"],)).fetchone()[0])["head"], head2)


if __name__ == "__main__":
    unittest.main()
