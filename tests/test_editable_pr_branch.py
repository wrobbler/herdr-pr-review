import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import review


class EditablePRTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name).resolve()
        self.root, self.path, self.remote = (folder / p for p in ("main", "review", "remote.git"))
        self.state = folder / "state"
        self.root.mkdir()
        self.remote.mkdir()
        review.git(self.root, "init", "-qb", "main")
        review.git(self.remote, "init", "--bare", "-q")
        review.git(self.root, "remote", "add", "origin", str(self.remote))
        self.base = self.commit(self.root, "base")
        self.head = self.commit(self.root, "pinned")
        self.source = "feature/pr-edit"
        review.git(self.root, "push", "origin", f"{self.head}:refs/heads/{self.source}")
        self.session = {"id": "b" * 24, "repo": "workspace/repo", "number": 7, "root": str(self.root),
                        "common": str(self.root / ".git"), "worktree": str(self.path), "head": self.head,
                        "source_branch": self.source, "base": self.base,
                        "files": [{"old": "file.txt", "new": "file.txt", "status": "modified"}]}

    def commit(self, path, text):
        (path / "file.txt").write_text(text + "\n")
        review.git(path, "add", "file.txt")
        review.git(path, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", text)
        return review.git(path, "rev-parse", "HEAD").decode().strip()

    def test_source_branch_accepts_a_normal_push_without_advancing_the_review_pin(self):
        review.attach_branch(self.session, create=True)
        self.assertEqual(review.checked_out_branch(self.path), self.source)
        self.assertEqual(review.upstream(self.path, self.source), (b"origin\n", f"refs/heads/{self.source}\n".encode()))
        tip = self.commit(self.path, "local edit")
        review.git(self.path, "-c", "push.default=simple", "push")
        self.assertEqual(review.git(self.remote, "rev-parse", f"refs/heads/{self.source}").decode().strip(), tip)
        self.assertEqual(review.git(self.root, "rev-parse", f"refs/herdr-review/{self.session['id']}/head").decode().strip(), self.head)
        with self.assertRaisesRegex(review.ReviewError, "not at the pinned commit"):
            review.verify_checkout(self.session)
        review.attach_branch(self.session, create=True)
        self.assertEqual(review.worktree_head(self.session), tip)
        self.assertFalse(review.checkout_info(self.session)["pinned"])

    def test_original_branch_tip_is_left_alone_even_when_it_differs_from_the_review_pin(self):
        review.git(self.root, "branch", "--no-track", self.source, self.base)
        review.git(self.root, "remote", "set-url", "--push", "origin", "git@bitbucket.org:workspace/repo.git")
        review.attach_branch(self.session, create=True)
        local = review.checked_out_branch(self.path)
        self.assertEqual(local, self.source)
        self.assertEqual(review.git(self.root, "rev-parse", f"refs/heads/{self.source}").decode().strip(), self.base)
        info = review.checkout_info(self.session)
        self.assertEqual(shlex.split(str(info["push"]))[-1], f"refs/heads/{local}:refs/heads/{self.source}")
        self.assertFalse(info["pinned"])
        review.git(self.root, "remote", "set-url", "--push", "origin", "git@bitbucket.org:another/repo.git")
        self.assertIsNone(review.checkout_info(self.session)["push"])

    def test_attaching_legacy_detached_worktree_keeps_index_and_uncommitted_files(self):
        review.git(self.root, "worktree", "add", "--detach", self.path, self.head)
        (self.path / "file.txt").write_text("staged\n")
        review.git(self.path, "add", "file.txt")
        (self.path / "file.txt").write_text("unstaged\n")
        (self.path / "untracked").write_text("keep\n")
        before = review.git(self.path, "status", "--porcelain=v1", "-z")
        review.attach_branch(self.session)
        self.assertEqual(review.git(self.path, "status", "--porcelain=v1", "-z"), before)
        self.assertEqual((self.path / "file.txt").read_text(), "unstaged\n")
        self.assertEqual(review.git(self.path, "show", ":file.txt"), b"staged\n")
        self.assertEqual(review.checked_out_branch(self.path), self.source)

    def test_existing_unmanaged_checkout_is_not_replaced_or_given_an_alias(self):
        occupied = self.path.with_name("other-worktree")
        review.git(self.root, "worktree", "add", "-b", self.source, occupied, self.head)
        with self.assertRaisesRegex(review.ReviewError, "already checked out at .*other-worktree"):
            review.attach_branch(self.session, create=True)
        self.assertFalse(self.path.exists())
        self.assertEqual(review.checked_out_branch(occupied), self.source)
        self.assertFalse(review.git(self.root, "branch", "--list", "herdr-pr-*"))

    def test_legacy_alias_can_be_renamed_without_touching_its_commits_or_dirty_files(self):
        name = f"herdr-pr-7-{self.session['id'][:12]}"
        review.git(self.root, "worktree", "add", "-b", name, self.path, self.head)
        review.git(self.root, "config", f"branch.{name}.remote", "origin")
        review.git(self.root, "config", f"branch.{name}.merge", f"refs/heads/{self.source}")
        tip = self.commit(self.path, "unpublished")
        (self.path / "file.txt").write_text("local work\n")
        before = review.git(self.path, "status", "--porcelain=v1", "-z")
        review.attach_branch(self.session)
        self.assertEqual(review.checked_out_branch(self.path), self.source)
        self.assertEqual(review.worktree_head(self.session), tip)
        self.assertEqual(review.git(self.path, "status", "--porcelain=v1", "-z"), before)
        self.assertEqual((self.path / "file.txt").read_text(), "local work\n")
        self.assertEqual(review.upstream(self.path, self.source), (b"origin\n", f"refs/heads/{self.source}\n".encode()))

    def test_pnpm_install_and_start_run_from_the_live_pr_worktree(self):
        review.attach_branch(self.session, create=True)
        self.assertFalse(review.checkout_info(self.session)["packageJson"])
        (self.path / "package.json").write_text("{}\n")
        self.assertTrue(review.checkout_info(self.session)["packageJson"])
        self.commit(self.path, "local tip differs from review")
        pnpm = self.root.parent / "fake pnpm"
        pnpm.write_text('#!/bin/sh\nprintf "%s:%s:%s\\n" "$1" "$PWD" "${PATH%%:*}"\n')
        pnpm.chmod(0o700)
        with patch.object(review, "STATE", self.state), review.database() as db, db:
            db.execute("INSERT INTO sessions VALUES (?, ?)", (self.session["id"], json.dumps(self.session)))

        def run(action):
            args = [sys.executable, review.HERE / "review.py", "run-pnpm", self.session["id"], pnpm, action, "--node-bin", "/fixture/node/bin"]
            return subprocess.run(args, cwd=self.root, capture_output=True, text=True, timeout=5,
                                  env={**os.environ, "HERDR_REVIEW_STATE": str(self.state)})

        for action in ("install", "start"):
            with self.subTest(action=action):
                result = run(action)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"{action}:{self.path}:/fixture/node/bin", result.stdout)

    def run_review_editor(self, lua):
        with patch.object(review, "STATE", self.state), review.database() as db, db:
            db.execute("INSERT INTO sessions VALUES (?, ?)", (self.session["id"], json.dumps(self.session)))
        args = ["nvim", "--headless", "-u", "NONE", "-c", f"luafile {review.HERE / 'nvim/review.lua'}", "-c", "luafile test.lua"]
        (self.path / "test.lua").write_text("local ok, err = pcall(function()\n" + lua + "\nend)\n"
                                           "if not ok then print(err); vim.cmd.cquit() end\nvim.cmd.qall({ bang = true })\n")
        result = subprocess.run(args, cwd=self.path, capture_output=True, text=True, timeout=12, env={**os.environ,
            "HERDR_REVIEW_SESSION": self.session["id"], "HERDR_REVIEW_PYTHON": sys.executable,
            "HERDR_REVIEW_HELPER": str(review.HERE / "review.py"), "HERDR_REVIEW_STATE": str(self.state),
            "HERDR_REVIEW_DATABASE": str(self.state / "reviews.sqlite3")})
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    @unittest.skipUnless(shutil.which("nvim"), "Neovim not installed")
    def test_pinned_editor_labels_both_sides_and_opens_live_file_after_local_commit(self):
        review.attach_branch(self.session, create=True)
        self.commit(self.path, "new branch tip")
        self.session["files"].append({"old": "old/file.txt", "new": "very/long/repo/path/rate%{1+1}.txt", "status": "renamed"})
        self.run_review_editor('''
  assert(vim.fn.getline('.') == 'pinned')
  assert(not vim.bo.modifiable)
  local head = vim.api.nvim_get_current_win()
  local base = vim.fn.win_getid(vim.fn.winnr('h'))
  local function winbar(win, width)
    return vim.api.nvim_eval_statusline(vim.wo[win].winbar, { winid = win, use_winbar = true, maxwidth = width or 80 }).str
  end
  assert(winbar(base):find('file.txt', 1, true) and winbar(base):find('Base', 1, true), winbar(base))
  assert(winbar(head):find('file.txt', 1, true) and winbar(head):find('PR head', 1, true), winbar(head))
  assert(_G.HerdrReviewOpen(2, 'new', 0) == 1)
  assert(winbar(base):find('old/file.txt', 1, true), winbar(base))
  assert(winbar(head):find('very/long/repo/path/rate%{1+1}.txt', 1, true), winbar(head))
  assert(winbar(head, 40):find('rate%{1+1}.txt', 1, true), winbar(head, 40))
  assert(_G.HerdrReviewOpen(1, 'new', 0) == 1)
  vim.cmd.PREdit()
  assert(vim.fn.getline('.') == 'new branch tip')
  assert(vim.bo.modifiable and not vim.bo.readonly)
  vim.api.nvim_set_current_line('local work in progress')
  vim.cmd.write()
''')
        self.assertEqual((self.path / "file.txt").read_text(), "local work in progress\n")

    @unittest.skipUnless(shutil.which("nvim"), "Neovim not installed")
    def test_code_navigation_uses_matching_live_lines_and_leaves_diff_pinned(self):
        self.session["base"] = self.commit(self.root, "import old_name\ncall(another)")
        self.session["head"] = self.commit(self.root, "import new_name\ncall(another)")
        review.attach_branch(self.session, create=True)
        (self.path / "file.txt").write_text("# inserted\nimport new_name\ncall(another)\n")
        self.run_review_editor('''
  local diff_tab = vim.api.nvim_get_current_tabpage()
  local asked, definitions_ready = {}, false
  vim.lsp.get_clients = function(filter)
    local buf = vim.api.nvim_get_current_buf()
    assert(filter.bufnr == buf)
    assert(vim.api.nvim_buf_get_name(buf) == vim.uv.cwd() .. '/file.txt')
    assert(vim.bo.buftype == '')
    if filter.method == 'textDocument/definition' and not definitions_ready then
      definitions_ready = true
      return {}
    end
    assert(filter.method == 'textDocument/definition' or filter.method == 'textDocument/implementation')
    return { {} }
  end
  vim.lsp.buf.definition = function() table.insert(asked, { 'definition', vim.fn.line('.'), vim.fn.col('.') }) end
  vim.lsp.buf.implementation = function() table.insert(asked, { 'implementation', vim.fn.line('.'), vim.fn.col('.') }) end
  assert(vim.fn.maparg('gd', 'n') == '<Cmd>PRDefinition<CR>')
  vim.api.nvim_win_set_cursor(0, { 1, 7 })
  vim.cmd.PRDefinition()
  assert(vim.wait(2000, function() return #asked == 1 end))
  assert(vim.deep_equal(asked[1], { 'definition', 2, 8 }), vim.inspect(asked))
  vim.api.nvim_set_current_tabpage(diff_tab)
  assert(vim.fn.getline('.') == 'import new_name')
  assert(_G.HerdrReviewOpen(1, 'old', 1) == 1)
  assert(vim.fn.maparg('gI', 'n') == '<Cmd>PRImplementation<CR>')
  local tabs = #vim.api.nvim_list_tabpages()
  vim.cmd.PRImplementation()
  assert(#asked == 1 and #vim.api.nvim_list_tabpages() == tabs)
  vim.api.nvim_win_set_cursor(0, { 2, 5 })
  vim.cmd.PRImplementation()
  assert(vim.deep_equal(asked[2], { 'implementation', 3, 6 }), vim.inspect(asked))
''')


if __name__ == "__main__":
    unittest.main()
