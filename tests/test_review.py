import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import review

PATCH = '''diff --git a/old.md b/new.md
--- a/old.md
+++ b/new.md
@@ -5,2 +5,2 @@
 unchanged
-old
+new
'''


def pr(head="a" * 12, target="b" * 12, state="OPEN"):
    return {"state": state, "source": {"commit": {"hash": head}}, "destination": {"commit": {"hash": target}}}


class FakeBitbucket:
    def __init__(self):
        self.versions = [pr()]
        self.patch = PATCH
        self.comments = []
        self.failure: review.ReviewError | None = None

    def pr(self, *_):
        return self.versions.pop(0) if len(self.versions) > 1 else self.versions[0]

    def request(self, url, *, text=False, body=None):
        if text:
            if not url.endswith("/diff"):
                raise AssertionError(url)
            return self.patch
        if not url.endswith("/comments") or body is None:
            raise AssertionError(url)
        self.comments.append(body)
        if self.failure:
            raise self.failure
        return {"id": 88}


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = Path(tmp.name)
        state_patch = patch.object(review, "STATE", state)
        state_patch.start()
        self.addCleanup(state_patch.stop)
        self.api = FakeBitbucket()
        self.s = {"id": "1" * 24, "repo": "workspace/repo", "number": 1,
                  "worktree": str(state), "head": "head", "base": "base", "remote_head": "a" * 12,
                  "remote_target": "b" * 12, "files": [{"new": "new.md", "old": "old.md"}],
                  "index": review.changed_lines(PATCH)}
        self.content = "Comment on the added line."
        self.file = state / "new.md"
        self.blob = b"1\n2\n3\n4\nunchanged\nnew\n"
        self.file.write_bytes(self.blob)
        fake_git = patch.object(review, "git", return_value=self.blob)
        fake_git.start()
        self.addCleanup(fake_git.stop)
        verify = patch.object(review, "verify_checkout")
        verify.start()
        self.addCleanup(verify.stop)
        self.database = review.database()
        self.db = self.database.__enter__()
        self.addCleanup(self.database.__exit__, None, None, None)

    def save(self):
        review.draft(self.db, self.s, "new", "new.md", 6, self.content, "new")
        row = review.list_drafts(self.db, self.s["id"])[0]
        return row["id"], review.fingerprint(row)

    def state(self):
        return review.list_drafts(self.db, self.s["id"])[0]["state"]

    def test_patch_anchors_rename_and_quoted_unicode_only_for_changed_lines(self):
        self.assertEqual(self.s["index"], {"old": {"old.md": {"6": ["old", "new.md"]}},
                                          "new": {"new.md": {"6": ["new", "new.md"]}}})
        self.assertEqual(review.parse_path(r'"a/\303\251 space.md"', "a/"), "é space.md")
        self.assertEqual(review.changed_lines(PATCH.removesuffix("+new\n")), {"old": {}, "new": {}})
        added = '--- /dev/null\n+++ b/new.md\n@@ -0,0 +1 @@\n+++not a path\n'
        self.assertEqual(review.changed_lines(added)["new"], {"new.md": {"1": ["++not a path", "new.md"]}})

    def test_bitbucket_credentials_from_environment(self):
        with patch.dict("os.environ", {"BITBUCKET_EMAIL": "test@example.com", "BITBUCKET_API_TOKEN": "fixture"}, clear=True):
            self.assertEqual(review.credentials(), b"test@example.com:fixture")

    def test_scope_and_hosts(self):
        self.assertEqual(review.remote_slug("git@ssh.bitbucket.org:workspace/repo.git"), "workspace/repo")
        self.assertIsNone(review.remote_slug("git@other.example:workspace/repo.git"))
        with self.assertRaises(review.ReviewError):
            review.api_url("https://api.bitbucket.org@other.example/2.0/user")

    def test_draft_rejects_context_or_dirty_checkout(self):
        with self.assertRaisesRegex(review.ReviewError, "Only added or removed"):
            review.draft(self.db, self.s, "new", "new.md", 5, self.content, "unchanged")
        self.file.write_bytes(self.blob + b"locally modified")
        with self.assertRaisesRegex(review.ReviewError, "modified"):
            self.save()
        self.assertEqual(review.list_drafts(self.db, self.s["id"]), [])

    def test_only_matching_preview_posts_and_cannot_repost(self):
        draft_id, old = self.save()
        self.content = "Edits after preview."
        self.save()
        with self.assertRaisesRegex(review.ReviewError, "preview"):
            review.submit(self.db, self.api, self.s, draft_id, old)
        args = self.save()
        self.assertEqual(review.submit(self.db, self.api, self.s, *args)["posted"], 88)
        with self.assertRaises(review.ReviewError):
            review.submit(self.db, self.api, self.s, *args)
        self.assertEqual(self.api.comments, [{"content": {"raw": self.content}, "inline": {"path": "new.md", "to": 6}}])

    def test_source_target_or_closed_change_leaves_draft_untouched(self):
        args = self.save()
        for changed in (pr(head="c" * 12), pr(target="c" * 12), pr(state="DECLINED")):
            self.api.versions = [pr(), changed]
            with self.assertRaisesRegex(review.ReviewError, "Draft kept"):
                review.submit(self.db, self.api, self.s, *args)
        self.assertEqual(self.state(), "draft")
        self.assertEqual(self.api.comments, [])

    def test_live_diff_mismatch_blocks_post_even_for_same_hashes(self):
        args = self.save()
        self.api.patch = PATCH.replace("+new\n", "+different\n")
        with self.assertRaisesRegex(review.ReviewError, "diff changed"):
            review.submit(self.db, self.api, self.s, *args)
        self.assertEqual(self.state(), "draft")
        self.assertEqual(self.api.comments, [])

    def test_unknown_post_outcome_never_retries(self):
        args = self.save()
        self.api.failure = review.ReviewError("connection lost after sending")
        with self.assertRaisesRegex(review.ReviewError, "outcome unknown"):
            review.submit(self.db, self.api, self.s, *args)
        self.assertEqual(self.state(), "uncertain")
        with self.assertRaises(review.ReviewError):
            review.submit(self.db, self.api, self.s, *args)
        self.assertEqual(len(self.api.comments), 1)

    def test_warns_when_pr_moves_during_write(self):
        args = self.save()
        self.api.versions = [pr(), pr(), pr(target="d" * 12)]
        self.assertIn("moved", review.submit(self.db, self.api, self.s, *args)["warning"])
        self.assertEqual(self.state(), "posted")


if __name__ == "__main__":
    unittest.main()
