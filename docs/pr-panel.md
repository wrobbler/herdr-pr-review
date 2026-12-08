# PR review guide

## Open a pull request

1. Select the project in **Spaces**, then click **Pull requests** next to **Files** and **Changes**. Click it again to hide the panel. The repo follows the space, not the focused terminal.
2. Choose **All open**, **Authored by me**, or **To review**. *To review* means you are assigned as a reviewer, even if you have already voted. The list scrolls, with up to 100 PRs per page. Use **Previous** or **Next** for more.
3. Click a PR, or type the number in **PR #** and press **Enter** or **Open #**. The spinner tracks checkout and editor startup. Herdr opens a **PR #…** child under the project with a **Review** tab. Select that child to return later.

Hover over the build icon and review badge for details. Approvals do not mean the PR is ready to merge. Use **Refresh** to reload the list and build status.

## Review files and comments

- **Show files:** click a filename to open its diff; click its separate circle or checkmark to toggle whether you reviewed it. Checkmarks are private and do not cast a vote.
- **Read comments:** click a comment to jump to the inline discussion. General or outdated Bitbucket comments open in the browser. Use **Refresh comments** if needed.
- **Draft a comment:** on an added or removed line in the pinned diff, run `:PRComment`. Write your draft, then use `:w` or `Ctrl+s` to save it privately; `:q!` cancels. Drafting again on the same line replaces the pending draft.
- **Edit or delete:** use the buttons on your private drafts or your own published comments. Deletion asks for confirmation.
- **Publish:** **Submit comment** posts one draft. For a batch, choose **Submit review…**, select **Comment only**, **Approve**, or **Request changes**, then confirm. Drafts are sent before the verdict. If submission stops halfway, check the result before retrying; successful posts are not resent.

## Neovim commands and shortcuts

Each diff split shows its repository-relative path in the top bar. For a rename, the base split shows the old path and the PR head split shows the new one.

Use the shortcuts in Normal mode in the review editor. `<leader>` is your configured Neovim leader key. A command without a shortcut can be typed directly in Command-line mode.

- `:PRFiles` · `<leader>rf` — pick a changed file.
- `:PRNextFile` / `:PRPreviousFile` — move to the next / previous changed file.
- `]c` / `[c` — jump to the next / previous diff hunk.
- `:PRDefinition` · `gd` — jump to a function, symbol, or import definition.
- `:PRImplementation` · `gI` — jump to an implementation, if the language server provides one.
- `:PRReviewed` · `<leader>rv` — toggle the current file's reviewed checkmark.
- `:PRThread` · `<leader>rt` — open the thread or drafts at the cursor. Press `q` or `Esc` to close it.
- `:PRToggleComments` — hide or show inline comment previews.
- `:PRRefreshComments` — fetch comments and refresh the inline view.
- `:PRComment` · `<leader>rc` — draft an inline comment.
- `:PREdit` · `<leader>re` — open the live worktree file in an editable Neovim tab. The review diff itself stays read-only.
- `:PRDiscuss` · `<leader>rd` — choose an AI discussion for the pinned line under the cursor.
- `:PRFindings` · `<leader>ra` — browse AI findings and jump to a finding's line.
- `:PRDraftFinding` — turn an eligible AI finding into a private draft.

Definition and implementation jumps use the matching line in the live worktree and leave the pinned diff open. Press `gT` to return to the diff tab. If the line was deleted or changed, use `:PREdit` to navigate from the live file instead. These jumps require your usual Neovim language server (`:LspInfo`).

Already have an editor open from before an update? Reopen the review editor to load new commands.

## Edit, run, or update the PR

**Open worktree terminal** opens a shell at the checkout. Use `:PREdit` or your normal editor to make changes, then commit and push yourself. Herdr uses the exact source branch name. If that branch is in an unrelated worktree, Herdr gives you its path instead of creating an alias. **Copy Git push command** never pushes on its own. On an older detached or aliased checkout, use **Check out PR branch** to restore the source name without resetting your work.

**pnpm install** and **pnpm start** run on click in a terminal in the live PR worktree. The terminal keeps the output visible until you press Enter after the command exits. Nothing runs automatically. These commands can execute code from the PR with access to your environment, so only run them in checkouts you trust.

**Update local branch…** compares your editable branch with Bitbucket without moving it. If it’s only behind, confirm **Fast-forward branch**. If it has local-only commits, **Back up and match Bitbucket** saves the old tip on a local `herdr-backup/pr-…` branch before moving the original branch. The index and worktree must be clean. Save open buffers and pause other Git operations before confirming. Nothing is pushed; the pinned review and drafts stay unchanged.

The review pins both source and target commits. If the PR changes, choose **Open newer revision** for another pinned review tab. Herdr reuses the source-branch worktree without pulling or resetting it. The old review and its drafts remain in place; only checkmarks on unchanged diffs carry over. Submission is disabled for stale reviews or when local HEAD no longer matches the pinned commit.

## AI review and discussion

- **Run AI review…** starts a read-only review of the pinned PR after confirmation. The reviewer can inspect tracked files and commit history at the pinned head or base. Pick **Findings only** or **Findings + private drafts**. **View AI agent** opens its terminal while it is running. Nothing is published or voted automatically.
- **Open PR hub** starts or resumes one private Pi conversation. It can inspect the live worktree, including your local edits. Return to it from the **PR discussion** tab. If Pi is already running on another revision or was opened before this feature, exit it and reopen the hub from the intended review. The chat history is retained.
- **Inspect Git:** Ask normally, for example **Show the last 10 commits on `origin/develop`**. The hub and parallel threads can inspect commit history, refs, status, and diffs without edit permission. They use local and already-fetched refs and never fetch automatically.
- **Ask the hub to edit or change Git state:** type `/edit-worktree <request>` in Pi and confirm. Example: `/edit-worktree Fetch origin and rebase this branch onto origin/develop.` That turn can change files, stage/commit, fetch, rebase, merge, or cherry-pick. Branch/ref changes ask for confirmation. Other turns and parallel threads stay read-only. Arbitrary shell commands are not available.
- **Push a rebased PR:** type `/edit-worktree Force-push this rebased branch with lease.` Confirm the push. Only the PR source branch can be updated. If it moved since the pinned review, the push is rejected even if you fetched more recently.
- **Discuss with AI… → New thread…** starts a parallel chat. Use `:PRDiscuss` or **Discuss this line…** to attach a selected line to a new or existing thread.
- To share one published comment, use **Discuss with AI… → Share with PR hub** on that comment. Private drafts are not attached.
- **Resolve: suggest takeaway…** proposes a summary for a thread. Edit it and choose **Approve into hub** to save it as shared context. **Send notes to hub** shares approved notes with a running hub.

Use a model approved for the repo. Relevant files are sent on demand. Known sensitive paths such as `.env`, Git metadata, and symlinks are excluded; ordinary source is not scanned for secrets. Opening a PR by itself never starts AI or shares comments.

## Herdr commands

With **Pull requests** open in the project space, use **Refresh pull requests** or **Open PR review guide** in Herdr's command palette. You can also use these from a terminal; replace `123` with the PR number:

```sh
herdr-app do bitbucket-review.refresh
herdr-app do bitbucket-review.open-123
```

If the list shows no repo, select a local space with a Bitbucket Cloud `origin`. The panel supports same-repository PRs (not forks).
