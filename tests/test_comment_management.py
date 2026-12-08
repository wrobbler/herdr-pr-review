import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import review
from review_comments import comment_fingerprint, sidebar_comments

ME = {"uuid": "{self}", "account_id": "same-account", "display_name": "Reviewer"}
OTHER = {"uuid": "{other}", "display_name": "Reviewer"}


def comment(number, user=ME, **extra):
    return {"id": number, "user": user, "content": {"raw": f"Comment {number}"}, "updated_on": "initial", **extra}


class FakeBitbucket:
    def __init__(self):
        self.item = comment(1, inline={"path": "test.ts", "to": 7})
        self.writes = []

    def request(self, url, *, method=None, body=None):
        if url == "/user":
            return ME
        if url != "/repositories/workspace/repo/pullrequests/7/comments/1":
            raise AssertionError(url)
        if method is None:
            return copy.deepcopy(self.item)
        self.writes.append((method, body))
        if method == "PUT":
            assert body is not None
            self.item.update(content=body["content"], updated_on="after edit")
            return copy.deepcopy(self.item)
        if method == "DELETE":
            self.item["deleted"] = True
            return None
        raise AssertionError(method)


class CommentManagementTests(unittest.TestCase):
    def test_sidebar_lists_general_inline_outdated_and_nested_replies(self):
        published = [comment(1), comment(2, OTHER, inline={"path": "test.ts", "from": 5, "outdated": True}),
                     comment(3), comment(4, parent={"id": 2}), comment(5, OTHER, pending=True),
                     comment(6, pending=True), comment(7, deleted=True),
                     comment(8, parent={"id": 7}), comment(9, {"account_id": "same-account"}, parent={"id": 4})]
        entries = sidebar_comments(published, ME)
        self.assertEqual([x["id"] for x in entries], [1, 2, 4, 9, 3, 6, 8])
        general, old, reply, child = entries[:4]
        self.assertIsNone(general["path"])
        self.assertFalse(old["own"])
        self.assertEqual((reply["path"], reply["line"], reply["side"], reply["outdated"]), ("test.ts", 5, "old", True))
        self.assertTrue(child["own"])
        self.assertEqual(child["reply_to"], 4)

    def test_edit_and_delete_use_actual_author_and_match_the_last_read_version(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "STATE", Path(tmp)), review.database() as db:
            s = {"id": "1" * 24, "repo": "workspace/repo", "number": 7}
            api = FakeBitbucket()
            expected = comment_fingerprint(api.item)
            api.item["user"] = OTHER
            with self.assertRaisesRegex(review.ReviewError, "Only the author"):
                review.change_remote_comment(db, api, s, 1, expected, edit="Do not overwrite")
            api.item["user"] = ME
            api.item["updated_on"] = "external edit"
            with self.assertRaisesRegex(review.ReviewError, "changed in Bitbucket"):
                review.change_remote_comment(db, api, s, 1, expected)
            self.assertEqual(api.writes, [])

            db.execute("INSERT INTO pr_comments VALUES (?,?,?,?)",
                       (s["repo"], s["number"], 0, json.dumps(sidebar_comments([api.item], ME))))
            db.execute("INSERT INTO inline_comments VALUES (?,?)", (s["id"], json.dumps([
                {"id": 1, "side": "new", "path": "test.ts", "line": 7, "state": "bitbucket", "content": "Original"},
            ])))
            db.commit()
            updated = "Use this wording.\n\n- Markdown stays intact."
            result = review.change_remote_comment(db, api, s, 1, comment_fingerprint(api.item), edit=updated)
            self.assertEqual(result, {"edited": 1})
            self.assertEqual(api.writes, [("PUT", {"content": {"raw": updated}})])
            self.assertEqual(api.item["inline"], {"path": "test.ts", "to": 7})
            annotations = review.annotations(db, s)["comments"]
            self.assertEqual([(x["line"], x["content"]) for x in annotations], [(7, updated)])

            result = review.change_remote_comment(db, api, s, 1, comment_fingerprint(api.item))
            self.assertEqual(result, {"deleted": 1})
            self.assertEqual(api.writes[-1], ("DELETE", None))
            self.assertEqual(review.cached_pr_comments(db, s), [])
            self.assertEqual(review.annotations(db, s)["comments"], [])

    def test_editing_a_bitbucket_draft_does_not_publish_it(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "STATE", Path(tmp)), review.database() as db:
            s = {"id": "1" * 24, "repo": "workspace/repo", "number": 7}
            api = FakeBitbucket()
            api.item["pending"] = True
            review.change_remote_comment(db, api, s, 1, comment_fingerprint(api.item), edit="Still pending.")
            self.assertEqual(api.writes, [("PUT", {"content": {"raw": "Still pending."}, "pending": True})])

    def test_local_edit_ticket_is_private_and_draft_anchor_is_retained(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "STATE", Path(tmp)), review.database() as db:
            s = {"id": "1" * 24, "repo": "workspace/repo", "number": 7}
            db.execute("INSERT INTO drafts(session,side,path,line,content) VALUES (?,?,?,?,?)",
                       (s["id"], "old", "test.ts", 3, "First text"))
            db.commit()
            row = review.list_drafts(db, s["id"])[0]
            expected = review.fingerprint(row)
            ticket = review.stage_edit()
            path = Path(ticket["path"])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.write_text("updated\n\n    indented Markdown")
            edit = review.read_edit(ticket["key"])
            self.assertFalse(path.exists())
            review.change_draft(db, s, row["id"], expected, edit=edit)
            revised = review.list_drafts(db, s["id"])[0]
            self.assertEqual((revised["side"], revised["path"], revised["line"]), ("old", "test.ts", 3))
            self.assertEqual(revised["content"], edit)
            with self.assertRaisesRegex(review.ReviewError, "draft changed"):
                review.change_draft(db, s, row["id"], expected, delete=True)
            review.change_draft(db, s, revised["id"], review.fingerprint(revised), delete=True)
            self.assertEqual(review.list_drafts(db, s["id"]), [])


if __name__ == "__main__":
    unittest.main()
