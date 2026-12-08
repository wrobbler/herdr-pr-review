# Bitbucket review for Herdr

Review Bitbucket Cloud PRs in Herdr and Neovim: pinned diffs, inline threads, private drafts, and an editable worktree. Supports local projects, same-repository PRs (no forks), and text diffs.

## Install

Requires the Herdr desktop app, Python 3.10+, Git, and Neovim 0.11+.

```sh
python3 install.py
herdr-app check ~/.config/herdr-app/mods/bitbucket-review
herdr-app check ~/.config/herdr-app/mods/bitbucket-review-tabs
herdr-app check ~/.config/herdr-app/mods/bitbucket-review-spaces
herdr-app do layout.switch --name pr-review
```

Keep this checkout: the installed mod runs its helper here. Rerun the installer after source changes or after installing Pi or `hc`. The installer leaves shipped layouts and Neovim config untouched; switching back to `main` keeps drafts and worktrees.

Export `BITBUCKET_EMAIL` and `BITBUCKET_API_TOKEN` with scopes for account, PR, and repository reads (including build status), plus PR writes for posting reviews. On macOS with zsh, the helper can read login-shell exports if the GUI doesn't inherit them. Git uses the existing `origin` credentials.

## Review a PR

1. In a project space with a Bitbucket Cloud `origin`, open **Pull requests** and select a PR or use **Open #**.
2. In the PR child's **Review** tab, use `:PRFiles` to pick a diff, `:PRThread` to read a thread, and `:PRComment` then `:w` to save a private draft.
3. Use **Submit review…** to post drafts and optionally approve or request changes. **Submit comment** posts one draft. File checkmarks stay local.

Use **Open worktree terminal** to run the project or `:PREdit` to edit the live file. The worktree uses the exact source branch name. **Update local branch…** updates that branch separately from the review. **Open newer revision** pins a new diff without moving the branch or deleting old drafts. To submit, the review must be current and local HEAD must match its pinned source commit.

See **Guide** in Herdr or the [PR review guide](docs/pr-panel.md) for all commands, shortcuts, and workflows.

## AI review and discussion

- **Run AI review…** inspects pinned files and history. Choose **Findings only** or **Findings + private drafts**. Neither publishes anything.
- **Open PR hub** starts or resumes a private Pi chat with access to the live worktree. Parallel threads are read-only. In the hub, use `/edit-worktree <request>` to approve edits or Git writes for one turn; pushes need confirmation. The hub cannot post comments or vote.

Use a model approved for the repo. Relevant source is sent on demand and may be saved in local chat history. Known sensitive paths such as `.env` are excluded, but ordinary source is not scanned for secrets. Opening a PR does not start AI.

## Configuration

Optional per-repo settings in `~/.config/herdr-app/bitbucket-review.json`:

```json
{
  "repositories": {
    "workspace/repository": {
      "worktreesDirectory": "~/worktrees/repository",
      "aiModel": "provider/model"
    }
  }
}
```

Without overrides, AI uses your Pi configuration. Worktrees go in an existing `<main-checkout>-wt` sibling, otherwise under Herdr's configured worktree base by repo slug, or in a new sibling if no base is configured. Local review state lives in `~/.local/state/herdr-bitbucket-review/`; pinned commits use `refs/herdr-review/`.

Run **pnpm install** or **pnpm start** only in trusted worktrees: both can execute PR code with access to your environment.

## Tests

```sh
python3 -m unittest discover -s tests -v
node --test tests/*.mjs # Node 22.15+
nvim --headless -u NONE -l tests/test_annotations.lua
```

Tests use fixtures and never post comments.
