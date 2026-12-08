import os
import tempfile
import unittest
from pathlib import Path

import review
import review_ai
from review_repo import RepoError, Repository


class RepoAccessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name).resolve()
        self.root = folder / "main"
        self.live = folder / "worktree"
        self.root.mkdir()
        self.outside = folder / "unrelated.txt"
        self.outside.write_text("scope-fixture OUTSIDE\n")
        review.git(self.root, "init", "-qb", "main")
        (self.root / "module").mkdir()
        (self.root / "module" / "helper.ts").write_text("scope-fixture BASE\n")
        (self.root / ".env.local").write_text("scope-fixture SENSITIVE\n")
        (self.root / "link.ts").symlink_to(self.outside)
        (self.root / ".gitignore").write_text("ignored.ts\n")
        self.base = self.commit()
        (self.root / "module" / "helper.ts").write_text("scope-fixture HEAD\n")
        self.head = self.commit()
        review.git(self.root, "worktree", "add", "--detach", self.live, self.head)
        (self.live / "module" / "helper.ts").write_text("scope-fixture LIVE\n")
        (self.live / "module" / "draft.ts").write_text("scope-fixture NEW\n")
        (self.live / "ignored.ts").write_text("scope-fixture IGNORED\n")
        (self.live / "escape").symlink_to(folder)
        self.session = {"root": str(self.root), "worktree": str(self.live), "common": str(self.root / ".git"),
                        "head": self.head, "base": self.base}

    def commit(self):
        review.git(self.root, "add", ".")
        review.git(self.root, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "fixture")
        return review.git(self.root, "rev-parse", "HEAD").decode().strip()

    def test_pinned_review_reads_files_outside_the_diff_without_seeing_local_files(self):
        repo = Repository(review_ai.repo_scope(self.session))
        self.assertIn("module/helper.ts", repo.run("list", {"contains": "helper"})["files"])
        self.assertEqual(repo.run("read", {"path": "module/helper.ts"})["lines"][0], "scope-fixture HEAD")
        self.assertEqual(repo.run("read", {"revision": "base", "path": "module/helper.ts"})["lines"][0], "scope-fixture BASE")
        matches = repo.run("search", {"query": "scope-fixture", "prefix": "module"})["matches"]
        self.assertEqual(matches, [{"line": 1, "path": "module/helper.ts", "text": "scope-fixture HEAD"}])
        self.assertEqual(len(repo.run("search", {"query": "scope-fixture"})["matches"]), 1)
        for path in (".env.local", "../unrelated.txt", "link.ts", "module/draft.ts"):
            with self.assertRaises(RepoError):
                repo.run("read", {"path": path})
        with self.assertRaisesRegex(RepoError, "read-only"):
            repo.run("create", {"path": "unauthorized.ts", "content": "no"}, authorized=True)

    def test_hub_sees_live_edits_and_untracked_source_but_not_secrets_or_external_links(self):
        repo = Repository(review_ai.repo_scope(self.session, live=True, writable=True))
        self.assertEqual(repo.run("list", {"prefix": "module"})["files"], ["module/draft.ts", "module/helper.ts"])
        self.assertEqual(repo.run("read", {"path": "module/helper.ts"})["lines"][0], "scope-fixture LIVE")
        self.assertCountEqual([row["text"] for row in repo.run("search", {"query": "scope-fixture"})["matches"]],
                              ["scope-fixture LIVE", "scope-fixture NEW"])
        for path in (".env.local", ".git", "../unrelated.txt"):
            with self.assertRaises(RepoError):
                repo.run("read", {"path": path})
        for path in ("link.ts", "escape/unrelated.txt", str(self.outside)):
            with self.assertRaises((RepoError, OSError)):
                repo.run("read", {"path": path})
        os.link(self.outside, self.live / "hard-link.ts")
        with self.assertRaises(RepoError):
            repo.run("read", {"path": "hard-link.ts"})

    def test_edits_require_authorization_and_an_unchanged_file(self):
        repo = Repository(review_ai.repo_scope(self.session, live=True, writable=True))
        path = "module/helper.ts"
        args = {"path": path, "oldText": "LIVE", "newText": "EDITED", "sha256": repo.run("read", {"path": path})["sha256"]}
        with self.assertRaisesRegex(RepoError, "read-only"):
            repo.run("edit", args)
        threads = Repository(review_ai.repo_scope(self.session, live=True))
        with self.assertRaisesRegex(RepoError, "read-only"):
            threads.run("edit", args, authorized=True)
        repo.run("edit", args, authorized=True)
        self.assertEqual((self.live / path).read_text(), "scope-fixture EDITED\n")
        with self.assertRaisesRegex(RepoError, "File changed"):
            repo.run("edit", args, authorized=True)
        repo.run("create", {"path": "new/file.ts", "content": "example\n"}, authorized=True)
        with self.assertRaises(FileExistsError):
            repo.run("create", {"path": "new/file.ts", "content": "overwrite\n"}, authorized=True)
        with self.assertRaises((RepoError, OSError)):
            repo.run("create", {"path": "escape/unsafe.ts", "content": "no"}, authorized=True)
        created = repo.run("read", {"path": "new/file.ts"})
        repo.run("delete", {"path": "new/file.ts", "sha256": created["sha256"]}, authorized=True)
        self.assertFalse((self.live / "new/file.ts").exists())
        self.assertFalse((self.outside.parent / "unsafe.ts").exists())
        self.assertEqual((self.root / path).read_text(), "scope-fixture HEAD\n")
