# Bitbucket review for Herdr

Find an open PR, review its pinned diff and inline discussions in Neovim,
run the project from the review checkout, and submit private drafts from Herdr.

## Install

Requires the Herdr desktop app, Python 3.10+, Git, and Neovim 0.11+ on the local
machine. Keep this checkout in place after installation; the mod calls the helper
here. Run:

```sh
python3 install.py
herdr-app check ~/.config/herdr-app/mods/bitbucket-review
herdr-app check ~/.config/herdr-app/mods/bitbucket-review-tabs
herdr-app check ~/.config/herdr-app/mods/bitbucket-review-spaces
herdr-app do layout.switch --name pr-review
```

This installs the mod and copies of the native tab bar and Spaces list for
the personal `pr-review` layout. It never edits the shipped layout or your Neovim config.
Run the installer again to refresh the mod after changing its source. Switch
back to `main` without deleting drafts or worktrees.

API auth uses `BITBUCKET_EMAIL` and `BITBUCKET_API_TOKEN`. On macOS with zsh,
the helper can read those exports from your login shell if the GUI doesn't
inherit them. Use an Atlassian API token scoped for your Bitbucket account, pull requests
and repository reads (including build status). The helper never stores credentials
in the review state. Git uses the checkout's existing `origin` credentials.

## Review a PR

For the commands, shortcuts, and workflows, choose **Guide** in the **Pull
requests** panel or review pane. The same [PR review guide](docs/pr-panel.md)
is available in this repository.

1. Click **Pull requests** next to **Files** and **Changes** to toggle the
   right-hand panel. In a local space with a Bitbucket Cloud `origin`, select a
   PR or enter its number in **Open #**. Scroll within each page of up to
   100 PRs; **Previous** and **Next** switch pages when needed. Build badges
   load as their rows come into view. The selected row shows progress until
   its review editor opens. The panel follows the space, not the focused pane.
   **To review** means you're listed as a reviewer; it doesn't
   hide PRs that already have a verdict. The row icon shows CI; the separate
   review badge shows approvals, change requests, or whether reviewers are
   assigned. Hover for the counts (and your verdict in the personal filters).
   An approval count does not mean the branch meets its merge requirements.
2. Herdr opens a **PR #…** child under the project in **Spaces**. Its
   **Review** tab opens Neovim's side-by-side diff in the pinned worktree.
   Select the child to return to its tabs. Opening that PR again from the
   project reuses the child instead of updating the checkout. `:PRFiles`
   (`<leader>rf`) picks another changed file; `:PRNextFile` and `:PRPreviousFile`
   move between files. Use `]c` and `[c` to move between hunks or your usual
   Neovim tools to navigate the checkout. Current Bitbucket threads and local
   drafts appear below their anchored lines on the appropriate side. Use
   `:PRThread` (`<leader>rt`) for the full thread under the cursor,
   `:PRToggleComments` to hide or show previews, or `:PRRefreshComments` to
   fetch again. Outdated or unmappable threads are not placed on guessed lines.
   Under **Show files**, click the file name to open its diff in Neovim or
   click its separate checkmark to mark it reviewed. In Neovim, use
   `:PRReviewed` (`<leader>rv`); `:PRFiles` reflects the saved checkmarks.
   Clicking a file in a pre-existing tab without the editor bridge opens an
   updated tab on the same pinned revision without closing the old one.
3. On an added or removed line, run `:PRComment` (`<leader>rc`). Type the draft
   and save it with `:w` (or use `:q!` to cancel). Drafting the same line again
   replaces its pending draft. Nothing is sent to Bitbucket from Neovim.
4. The review pane lists private drafts and the full Bitbucket discussion:
   general comments, inline threads, replies, and outdated comments. **Edit**
   opens a multiline field. **Delete** requires confirmation. You can manage
   your own Bitbucket comments and local drafts; other reviewers’ comments are
   read-only. Click the comment text to jump to the exact inline thread in
   Neovim, including replies and older pinned drafts. General, outdated, or
   unmappable Bitbucket comments open at the comment in the browser instead.
   Click **Refresh comments** if needed.
5. Click **Submit review…**, choose **Comment only**, **Approve**, or
   **Request changes**, then confirm. The pane posts the current revision’s
   private drafts before applying the verdict. Approve and Request changes
   also work without drafts. You can still post an individual draft with
   **Submit comment**. Checkmarks are local progress, not a Bitbucket verdict.
6. Choose **Open worktree terminal** to run the project or use Git. From
   a diff, `:PREdit` (`<leader>re`) opens the live file in an editable Neovim
   tab. Reopen older review editors to load this command.

The worktree uses the **exact PR source branch name** and tracks `origin`, so
repo hooks can derive the ticket number from the branch. Herdr preserves an
existing local branch tip, including unpublished commits. If the branch is
already in another checkout for this PR, Herdr reuses it; if it is in an
unrelated worktree, Herdr reports its path instead of creating an alias.
Use **Copy Git push command** for an explicit, non-force push. On an older
detached or aliased checkout, reopen the PR or use **Check out PR branch**;
Herdr restores the source name only when it can keep the local changes and
branch tip intact.

Choose **Update local branch…** in the review pane to compare the editable
branch with Bitbucket, even when the pinned diff is already current. Confirm
**Fast-forward branch** if the local branch is only behind. If it has local-only
commits, **Back up and match Bitbucket** saves the previous tip on a local
`herdr-backup/pr-…` branch before moving the original branch. The index and
worktree must be clean. Save any open editor buffers and pause other Git
operations before confirming. Nothing is pushed, and the pinned diff and
private drafts stay where they are. Drafting and submission require local HEAD
to match the pinned commit.

If the source or target advances, use **Open newer revision** for another
pinned review tab in the same source-branch worktree. This does not pull or
reset the editable branch. Older pinned review tabs stay open, and only
checkmarks for identical file changes carry forward. Older drafts can be edited, deleted,
or copied into new drafts after checking their locations, but cannot be submitted
from a stale revision. The helper rechecks both commit hashes and exact Bitbucket
anchors before sending. Bitbucket processes comments and verdicts separately;
if submission stops partway, Herdr reports what was posted and does not resend
successful comments. If the result is unknown, verify it in Bitbucket before retrying.

## Independent AI review

Open a PR and choose **Run AI review…** next to its title at the top of the
right-hand review pane. Choose **Findings only** to keep suggestions separate,
or **Findings + private drafts** to also save eligible inline findings as drafts.
If the button is disabled because the PR changed, use **Open newer revision**.
The worker appears as **AI review #…** in Herdr’s **Agents** list while running.
Use **View AI agent** in the review header to see its terminal and progress.
The worker closes when it finishes; its findings stay in the review pane.

Use a model approved for this repository. By default this uses your Pi
configuration; add an `"aiModel": "provider/model"` setting under the repo in
`bitbucket-review.json` to select an approved model. Rerun the installer if Pi
or `hc` was installed after the mod.

The worker starts with a bounded pinned diff (at most 120 KB). It can list,
search, and read relevant tracked files anywhere at the pinned head or base,
so it can follow callers, imports, config, and tests outside the diff. It can
also inspect the commit history reachable from either pin. It does
not send the whole repository up front. It cannot see live edits or untracked
files, edit the checkout, execute shell commands, post to Bitbucket, or vote.
It does not send PR comments or draft text.

Findings stay in a separate list in both modes. **Open line** jumps to the
anchored diff side, and **Turn into draft** saves a single finding. Neither
mode replaces an existing comment or drafts from a dirty, unverified location.
Generated comments are labeled **AI draft · private** under **Private drafts**.
You can edit or delete them, submit an individual comment, or publish them with
**Submit review…**. Nothing is published automatically. In Neovim, use
`:PRFindings` (`<leader>ra`) or `:PRDraftFinding`.

## PR discussion hub

Click **Open PR hub** in the review header to start or resume one persistent
Pi conversation for the whole PR. It gets a **PR discussion** tab in the child
space and appears under **Agents** while live. The hub and its parallel
threads can inspect the live worktree, including uncommitted changes and
untracked source files. If a conversation is already running on another
checkout, Herdr points you at that terminal. Exit Pi there and reopen from
this review to bind the same history to this worktree. This also upgrades
already-running diff-only chats.

Ask for Git history, commit details, refs, status, or diffs in ordinary
conversation; no edit permission is needed. The hub and parallel threads can
inspect the current branch, other local branches, and already-fetched remote
branches. For example: **Show the last 10 commits on `origin/develop`**. Inspection
never fetches or writes to Git.

For file changes, fetch, or other Git writes, type `/edit-worktree <request>`
in **PR discussion** and confirm. This unlocks those actions for one turn.
For example:

```text
/edit-worktree Fetch origin and rebase this branch onto origin/develop. Stop if there are conflicts.
```

During an edit turn the hub can stage and unstage exact files; commit; fetch
the project's Bitbucket `origin`; and rebase, merge, or cherry-pick locally. For conflicts you can start another edit turn to resolve
files and continue or abort. Ref-changing actions ask for their own
confirmation. Fetch updates only `origin` tracking refs. Updating a local
branch tip explicitly requires a clean checkout and affects only the checked-out
branch; rebasing never updates other branches or the pinned review refs.

To publish a rebased branch, explicitly ask in the hub and confirm the push:

```text
/edit-worktree Force-push this rebased branch with lease.
```

The push targets only the PR's Bitbucket source branch. Instead of `git push
-f`, the hub uses `--force-with-lease` with the exact source commit pinned by
this review. It rejects the push if that remote branch has advanced or was
deleted. Fetching does not renew the lease. Inspect the new revision before
trying again. A push without an explicit force request must be a fast-forward.

The hub cannot run arbitrary shell or Git commands, publish comments, or vote.
Git hooks and signing do not run; use the worktree terminal when you need them.
Parallel threads stay read-only.

Under **Discuss with AI…**, **New thread…** starts a separate chat. Herdr runs
threads as child terminals, so several can run at once. Closing the hub ends
its live children, but **Open chat** resumes their history.

To discuss a published Bitbucket comment, choose **Discuss with AI…** on that
comment and confirm **Share with PR hub**. Only the selected comment is shared;
private drafts are never attached. Opening a PR alone does not start AI.

From a line in the pinned Neovim diff, use `:PRDiscuss` (`<leader>rd`), or click
**Discuss this line…** under **Discuss with AI…**. Start a named thread or attach
that line to an existing one. If prompted, use **Open updated Neovim editor**
to enable the cursor bridge without closing the existing tab. Reopening a stopped chat loads the selected revision
and approved notes; an already-running chat retains its earlier context unless
you explicitly send a new line or notes. Older conclusions stay revision-labeled.

When a thread reaches a conclusion, **Resolve: suggest takeaway…** asks Pi to
summarize the recent conversation. Edit the proposal and **Approve into hub**
to make it shared context. Approved notes are included when chats open or
resume; **Send notes to hub** shares them with an already-running hub. Each
note is listed on its source thread with the revision it covers.

These private Pi sessions use the same approved model setting as independent
review. Only the scoped repository tools are enabled; no built-in Pi tools,
MCP, or project extensions load. Known sensitive-looking paths (including
`.env`), Git metadata, dependencies, and symlinks are excluded. Ordinary
source files are not scanned for secrets; code read on demand goes to the
configured model and may be saved in the local discussion transcript.
Sending context to a live chat or requesting a takeaway also calls the model.
The hub never posts Bitbucket comments or review verdicts. Only a requested and
confirmed Git push updates the remote PR branch.

## Worktree placement and environment

The helper resolves the main Git checkout even if the space starts in another
worktree. It uses an explicit project override, otherwise the existing sibling
`<main-checkout>-wt` directory, otherwise Herdr’s configured worktree base plus
the repo slug. Without a configured base, it creates the sibling directory.
Each checkout is named `pr-<number>-<revision-id>`.

To override a repo, put this in `~/.config/herdr-app/bitbucket-review.json`:

```json
{
  "repositories": {
    "workspace/repository": {
      "worktreesDirectory": "~/worktrees/repository"
    }
  }
}
```

The review pane’s **pnpm install** and **pnpm start** buttons run in the live
PR worktree. These commands can execute code from the PR with access to your
environment, so only use them in checkouts you trust.

Local review state and cached comments are stored in
`~/.local/state/herdr-bitbucket-review/`. Git keeps pinned revisions under
local `refs/herdr-review/` refs so they survive branch updates. Older worktrees
and drafts are kept; there is no pruning UI yet.

Current limits: local Bitbucket Cloud spaces, same-repository PRs (not forks),
and text diffs. Editing or deleting a Bitbucket comment also updates its
inline display in Neovim.

## Verify locally

```sh
python3 -m unittest discover -s tests -v
node --test tests/*.mjs # Node 22.15+ for the Herdr module stubs
nvim --headless -u NONE -l tests/test_annotations.lua
```

Tests use fixtures and never post comments.
