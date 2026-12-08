import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import review
import review_discussion as discussions


def fixture(sid="a" * 24, repo="workspace/repo", head="review-head"):
    return {"id": sid, "repo": repo, "number": 7, "head": head, "base": "base", "root": "/mock",
            "files": [{"old": "old.ts", "new": "new.ts"}, {"old": ".env.local", "new": "renamed"}]}


def git_line(_cwd, _command, action, _object):
    return b"18" if action == "-s" else b"first\nold\nlast\n"


class DiscussionTests(unittest.TestCase):
    def test_persistent_pr_hub_and_distinct_threads_across_review_revisions(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "STATE", Path(tmp)), review.database() as db:
            first = fixture()
            second = fixture(sid="b" * 24, head="new-review-head")
            foreign = fixture(repo="different/repo")
            anchor = discussions.selection(first, 1, "old", 2, git_line)
            self.assertIsNotNone(anchor)
            thread1 = discussions.create_thread(db, first, anchor, "Check old behavior")
            thread2 = discussions.create_thread(db, first, None, "Another concern")
            self.assertEqual(discussions.discussion(db, first)["hub"], discussions.discussion(db, second)["hub"])
            self.assertNotEqual(discussions.scoped_id(first, thread1["id"]), discussions.scoped_id(first, thread2["id"]))
            self.assertEqual(discussions.scoped_id(first, thread1["id"]), discussions.scoped_id(second, thread1["id"]))
            self.assertEqual(len(discussions.discussion(db, second)["threads"]), 2)
            self.assertEqual(discussions.discussion(db, foreign)["threads"], [])
            self.assertNotIn("excerpt", json.dumps(discussions.discussion(db, first)))
            with self.assertRaisesRegex(discussions.DiscussionError, "does not belong"):
                discussions.get_thread(db, foreign, thread1["id"])

    def test_line_excerpt_is_pinned_and_sensitive_file_or_rename_is_not_attached(self):
        s = fixture()
        calls = []

        def tracked(*args):
            calls.append(args)
            return git_line(*args)

        old = discussions.selection(s, 1, "old", 2, tracked)
        self.assertIn("2 > old", old["excerpt"] if old else "")
        self.assertEqual(calls[-1][-1], "base:old.ts")
        with self.assertRaisesRegex(discussions.DiscussionError, "cannot be shared"):
            discussions.selection(s, 2, "new", 1, tracked)
        with self.assertRaisesRegex(discussions.DiscussionError, "no text"):
            discussions.selection(s, 1, "new", 40, tracked)

    def test_only_the_confirmed_published_comment_is_shared(self):
        rows = [
            {"id": 4, "pending": False, "fingerprint": "before", "content": "Does this handle retries?", "author": "Reviewer",
             "path": "new.ts", "line": 12, "outdated": True},
            {"id": 5, "pending": True, "fingerprint": "draft", "content": "private"},
        ]
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "STATE", Path(tmp)), review.database() as db:
            evidence = discussions.selected_comment(rows, "4", "before")
            prompt = discussions.context_message(db, fixture(), None, evidence)["message"]
            self.assertIn("Does this handle retries?", prompt)
            self.assertIn("new.ts:12 (outdated)", prompt)
            self.assertNotIn("private", prompt)
        for number, token in [("4", "edited"), ("5", "draft"), ("6", "deleted")]:
            with self.assertRaisesRegex(discussions.DiscussionError, "changed or is no longer available"):
                discussions.selected_comment(rows, number, token)

    def test_takeaway_uses_one_threads_active_branch_and_requires_explicit_approval(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "STATE", Path(tmp)), review.database() as db:
            state = Path(tmp)
            s = fixture()
            thread = discussions.create_thread(db, s, None)["id"]
            folder = discussions.chat_directory(state, s, thread)
            folder.mkdir(parents=True)
            path = folder / f"2026-01-01_{discussions.scoped_id(s, thread)}.jsonl"
            entries = [
                {"type": "message", "id": "1", "parentId": None, "message": {"role": "user", "content": "Removed context"}},
                {"type": "message", "id": "2", "parentId": "1", "message": {"role": "assistant", "content": "Abandoned branch"}},
                {"type": "context_edit", "id": "3", "parentId": "1", "targetId": "1", "replacement": None},
                {"type": "message", "id": "4", "parentId": "3", "message": {"role": "user", "content": "What happens with zero items?"}},
                {"type": "message", "id": "5", "parentId": "4", "message": {"role": "assistant", "content": [
                    {"type": "thinking", "text": "Ignore this block"}, {"type": "text", "text": "The empty state handles zero items."},
                ]}},
            ]
            path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")
            with patch.object(discussions, "invoke_pi", return_value="The empty state handles zero items.") as agent:
                proposal = discussions.suggest_note(db, state, s, thread, "/fake/pi", "test/model")
                prompt = agent.call_args.args[2]
            self.assertIn("What happens with zero items?", prompt)
            for private in ("Removed context", "Abandoned branch", "Ignore this block"):
                self.assertNotIn(private, prompt)
            self.assertEqual(discussions.shared_notes(db, s), "")
            revised = fixture(sid="b" * 24, head="retry-head")
            discussions.mark_context(db, revised, thread, None)
            with self.assertRaisesRegex(discussions.DiscussionError, "another revision"):
                discussions.approve_note(db, revised, thread, proposal["revision"], proposal["note"])
            discussions.approve_note(db, revised, thread, revised["id"], "Manually verified the empty state.")
            self.assertIn("Manually verified", discussions.shared_notes(db, s))
            self.assertIn(revised["id"], discussions.shared_notes(db, s))


class NavigationTests(unittest.TestCase):
    def test_exact_remote_reply_general_fallback_and_local_draft_on_its_own_revision(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "STATE", Path(tmp)), review.database() as db:
            s, old = fixture(), fixture(sid="b" * 24, head="previous")
            db.execute("INSERT INTO sessions VALUES (?, ?)", (old["id"], json.dumps(old)))
            url = "https://bitbucket.org/workspace/repo/pull-requests/7/overview#comment-5"
            db.execute("INSERT INTO pr_comments VALUES (?,?,?,?)", (s["repo"], s["number"], 0, json.dumps([
                {"id": 4, "pending": False, "resolved": False, "content": "A reply", "path": "old.ts"},
                {"id": 5, "pending": False, "url": url},
                {"id": 6, "pending": False, "outdated": True, "path": "new.ts", "url": "https://elsewhere.test/"},
            ])))
            db.execute("INSERT INTO inline_comments VALUES (?,?)", (s["id"], json.dumps([
                {"id": 4, "thread": 3, "state": "bitbucket", "side": "old", "line": 4, "path": "old.ts"},
            ])))
            draft = db.execute("INSERT INTO drafts(session,side,path,line,content) VALUES (?,?,?,?,?)",
                               (old["id"], "new", "new.ts", 3, "Private text"))
            self.assertEqual(review.comment_target(db, s, "remote", 4),
                             {"file": 1, "side": "old", "line": 4, "kind": "remote", "id": 4, "session": s})
            self.assertEqual(review.comment_target(db, s, "remote", 5), {"url": url})
            target = review.comment_target(db, s, "remote", 6)
            self.assertEqual(target["url"], "https://bitbucket.org/workspace/repo/pull-requests/7/_/diff#comment-6")
            self.assertEqual(review.comment_target(db, s, "draft", draft.lastrowid, old["id"]),
                             {"file": 1, "side": "new", "line": 3, "kind": "draft", "id": draft.lastrowid, "session": old})


if __name__ == "__main__":
    unittest.main()
