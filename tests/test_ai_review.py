import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import review
import review_ai


def export_finding(path="code.ts", side="new", line=1, **overrides):
    return {"path": path, "side": side, "line": line, "severity": "important",
            "title": "Check for empty input", "body": "On empty input the function returns undefined.", **overrides}


def session(root):
    return {"id": "1" * 24, "repo": "workspace/repo", "number": 7, "root": str(root), "worktree": str(root),
            "base": "base", "head": "head",
            "files": [{"old": "code.ts", "new": "code.ts"}, {"old": ".env.local", "new": "renamed-config"}],
            "index": {"old": {"code.ts": {"4": ["old", "code.ts"]}},
                      "new": {"code.ts": {"1": ["new", "code.ts"]}, "renamed-config": {"1": ["secrets", "renamed-config"]}}}}


class AIReviewTests(unittest.TestCase):
    def test_only_pinned_eligible_paths_are_given_to_diff_and_size_is_bounded(self):
        s = session("/example/project")
        calls = []

        def git(*args, **kwargs):
            calls.append((args, kwargs))
            return b"diff patch"

        prompt, omitted = review_ai.review_prompt(s, git)
        self.assertIn("at head against base", prompt)
        self.assertEqual(omitted, 1)
        args, _ = calls[0]
        self.assertEqual(args[-4:], ("base", "head", "--", "code.ts"))
        self.assertIn("--no-textconv", args)
        with self.assertRaisesRegex(review_ai.AIReviewError, "too large"):
            review_ai.review_prompt(s, lambda *_args, **_kwargs: b"a" * (review_ai.MAX_PATCH + 1))

    def test_ai_output_requires_an_exact_non_sensitive_changed_line(self):
        values = [export_finding(), export_finding(), export_finding(line=60), export_finding("renamed-config"),
                  export_finding(side="old", line=4), export_finding(side="new", line=True),
                  export_finding(severity={"unexpected": True}), {"path": "missing"}]
        output = "```json\n" + json.dumps({"summary": "Test", "findings": values}) + "\n```"
        result = review_ai.decode_findings(output, session("/example/project"))
        self.assertEqual([(x["id"], x["file"], x["side"], x["line"]) for x in result["findings"]],
                         [(1, 1, "new", 1), (2, 1, "old", 4)])
        self.assertEqual(result["discarded"], 6)
        with self.assertRaisesRegex(review_ai.AIReviewError, "structured"):
            review_ai.decode_findings("looks good", session("/example/project"))

    def test_fake_pi_worker_saves_findings_and_never_touches_bitbucket(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            s = session(state)
            (state / "code.ts").write_text("new\n")
            pi = state / "fake-pi"
            pi.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
assert all(flag in sys.argv for flag in ('--no-builtin-tools', '--no-extensions', '--no-mcp', '--no-session'))
assert sys.argv[sys.argv.index('--tools') + 1] == 'pr_list_files,pr_search,pr_read_file,pr_git_inspect'
assert Path(sys.argv[sys.argv.index('--extension') + 1]).is_file()
assert sys.argv[sys.argv.index('--model') + 1] == 'approved/fixture'
config = json.loads(os.environ['HERDR_PR_REPO_SCOPE'])
assert config['scope']['kind'] == 'pinned' and not config['scope']['writable']
assert config['scope']['head'] == 'head' and config['scope']['base'] == 'base'
assert all(name not in os.environ for name in ('BITBUCKET_API_TOKEN', 'BITBUCKET_EMAIL', 'LOCAL_BITBUCKET_API_TOKEN'))
prompt = Path(next(arg[1:] for arg in sys.argv if arg.startswith('@'))).read_text()
assert 'fixture patch' in prompt and 'at head against base' in prompt
print(json.dumps({'summary': 'Tested', 'findings': [
    {'path':'code.ts','side':'new','line':1,'severity':'important','title':'Finding','body':'Behavior to verify.'}
]}))
''')
            pi.chmod(0o700)
            env = {"BITBUCKET_API_TOKEN": "fixture", "BITBUCKET_EMAIL": "test@example.com", "LOCAL_BITBUCKET_API_TOKEN": "fixture"}
            with patch.object(review, "STATE", state), patch.dict("os.environ", env), review.database() as db:
                result = review_ai.run_ai_review(db, state, s, lambda *_args, **_kwargs: b"fixture patch", str(pi), "approved/fixture")
                self.assertEqual(result, {"findings": 1})
                saved = review_ai.ai_state(db, state, s["id"])
                self.assertEqual(saved["status"], "complete")
                self.assertEqual(saved["summary"], "Tested")
                self.assertFalse(review.list_drafts(db, s["id"]))
                with patch.object(review, "git", return_value=b"new\n"), patch.object(review, "verify_checkout"):
                    with self.assertRaisesRegex(review.ReviewError, "findings changed"):
                        review.promote_finding(db, s, 1, "old-result")
                    review.promote_finding(db, s, 1, saved["token"])
                    with self.assertRaisesRegex(review.ReviewError, "already has"):
                        review.promote_finding(db, s, 1, saved["token"])
                drafts = review.list_drafts(db, s["id"])
                self.assertEqual([(row["line"], row["state"], row["content"]) for row in drafts],
                                 [(1, "draft", "Finding\n\nBehavior to verify.")])

    def test_opt_in_creates_editable_drafts_without_overwriting_existing_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            s = session(state)
            s["files"].append({"old": None, "new": "dirty.ts"})
            s["index"]["new"]["dirty.ts"] = {"1": ["new", "dirty.ts"]}
            (state / "code.ts").write_text("new\n")
            (state / "dirty.ts").write_text("locally edited\n")
            data = {"findings": [export_finding(), export_finding(side="old", line=4), export_finding("dirty.ts")]}

            def git(*args, **_kwargs):
                return b"a\nb\nc\nold\n" if args[-1] == "base:code.ts" else b"new\n"

            with (patch.object(review, "STATE", state), patch.object(review, "git", side_effect=git),
                  patch.object(review, "verify_checkout"), patch.object(review, "Bitbucket", side_effect=AssertionError("no Bitbucket access")),
                  patch.object(review_ai, "invoke_pi", return_value=json.dumps(data)), review.database() as db):
                review.draft(db, s, "old", "code.ts", 4, "Existing human draft", "old")
                result = review_ai.run_ai_review(db, state, s, lambda *_args, **_kwargs: b"patch", "/fake/pi", None,
                                                save_drafts=lambda findings: review.draft_findings(db, s, findings))
                self.assertEqual(result, {"findings": 3, "drafts": {"created": 1, "existing": 1, "unavailable": 1}})
                self.assertEqual(review_ai.ai_state(db, state, s["id"])["drafts"], result["drafts"])
                human, ai = review.list_drafts(db, s["id"])
                self.assertEqual((human["origin"], human["content"]), ("manual", "Existing human draft"))
                self.assertEqual((ai["path"], ai["state"], ai["origin"]), ("code.ts", "draft", "ai"))
                self.assertIn("Check for empty input", ai["content"])
                review.change_draft(db, s, ai["id"], review.fingerprint(ai), edit="Reviewed wording")
                edited = review.list_drafts(db, s["id"])[1]
                self.assertEqual((edited["content"], edited["origin"]), ("Reviewed wording", "ai"))
                review.change_draft(db, s, edited["id"], review.fingerprint(edited), delete=True)
                self.assertEqual(review.list_drafts(db, s["id"]), [human])

    def test_migration_preserves_existing_drafts(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "STATE", Path(tmp)):
            legacy = sqlite3.connect(Path(tmp) / "reviews.sqlite3")
            try:
                legacy.executescript("""
                    CREATE TABLE drafts (id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT NOT NULL,
                                         side TEXT NOT NULL, path TEXT NOT NULL, line INTEGER NOT NULL,
                                         content TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'draft',
                                         remote_id INTEGER, UNIQUE(session, side, path, line));
                    INSERT INTO drafts(session,side,path,line,content) VALUES ('old','new','code.ts',3,'Keep this');
                """)
            finally:
                legacy.close()
            with review.database() as db:
                item = review.list_drafts(db, "old")[0]
                self.assertEqual((item["content"], item["state"], item["origin"]), ("Keep this", "draft", "manual"))

    def test_interrupted_worker_can_be_run_again(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "STATE", Path(tmp)), review.database() as db:
            s = session(tmp)
            review_ai.save_ai_state(db, s["id"], {"status": "running"})
            self.assertEqual(review_ai.ai_state(db, Path(tmp), s["id"])["status"], "failed")
            with review_ai.job_lock(Path(tmp), s["id"]):
                self.assertEqual(review_ai.ai_state(db, Path(tmp), s["id"])["status"], "running")


if __name__ == "__main__":
    unittest.main()
