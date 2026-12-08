import { View, div, svg } from "gpui-kit";
import { v_flex, h_flex, Input, InputState, Scrollbar, ScrollHandle, Textarea, TextareaState, TextView } from "gpui-base";
import { appHome, checking, exec, focused, layout, nextCommand, notify, panes, props, run, setShared, shared, spaces, terminals, theme, window, writeTextFile } from "herdr";
import { Discussion } from "./discussion.js";
import { guide } from "./guide.js";
import { paths } from "./paths.js";
import { findReviewSpace, originSpace, reviewSpace, SPACE_KEY } from "./review-spaces.js";

const MOD = "bitbucket-review";
const filters = [["all", "All open"], ["mine", "Authored by me"], ["review", "To review"]];
const PR_ROW = 42, PR_PADDING = 6, CI_BATCH = 12;
const ci = { failed: ["✗", "Build failed", "ansi1"], stopped: ["■", "Build stopped", "dim"],
  running: ["◌", "Build running", "accent"], passed: ["✓", "Build passed", "ansi2"],
  loading: ["·", "Loading build status", "dim"], none: ["–", "No build status", "dim"], unavailable: ["?", "Build status unavailable", "dim"] };
const verdicts = [["comment-only", "Comment only"], ["approve", "Approve"], ["request-changes", "Request changes"]];
const verdictLabels = { approve: "Approved", "request-changes": "Changes requested", none: "No verdict", unknown: "Not verified" };

async function command(program, args, timeout = 30000) {
  const r = await exec(program, args, { timeout });
  if (r.code !== 0) throw new Error((r.stderr || r.stdout || "Command failed").trim());
  let result;
  try { result = JSON.parse(r.stdout); }
  catch { throw new Error("Review helper did not return valid JSON."); }
  if (result?.error) throw new Error(result.error);
  return result;
}
const helper = (args, timeout) => command(paths.python, [paths.helper, ...args.map(String)], timeout);
const app = (name, args) => command(paths.app, ["do", name, JSON.stringify(args)]);
const active = () => spaces().find(s => s.active);
function layoutNode(node, id) {
  if (node?.id === id) return node;
  for (const child of node?.children ?? []) {
    const found = layoutNode(child, id);
    if (found) return found;
  }
  return null;
}
function prPanelShown() {
  const panel = layoutNode(layout(), "panel");
  const body = layoutNode(panel, "panel-body");
  return panel && !panel.hidden && body?.active === "bitbucket-prs";
}
function location() {
  const s = active();
  if (!s || s.machine) return { space: s, folders: [] };
  const pinned = reviewSpace(s, shared(SPACE_KEY));
  if (pinned) return { space: s, folders: [pinned.root] };
  // In tab order, not focused-pane order. Ignore review terminals when choosing a project's checkout.
  const allPanes = panes();
  const folders = [...new Set([...s.tabs.flatMap(tab => allPanes.filter(p => p.tab === tab.id).map(p => p.cwd)), s.folder])]
    .filter(p => p && !p.startsWith(`${paths.worktrees}/`) && !/\/pr-\d+-[a-f0-9]{12}(?:\/|$)/.test(p));
  return { space: s, folders };
}
const locationKey = ({ space, folders }) => JSON.stringify([space?.id, folders]);
const nameOf = s => `PR #${s.number}`;
const reviewTabName = s => `Review · ${s.head.slice(0, 7)}/${s.remote_target.slice(0, 7)}`;
function editorTab(space, sid) {
  const editors = new Set(terminals().filter(t => t.state === "live" && t.foreground?.name === "nvim"
    && t.argv?.includes(paths.helper) && t.argv?.includes(sid)).map(t => t.address));
  const allPanes = panes();
  const tabs = new Set(allPanes.filter(p => editors.has(p.terminal)).map(p => p.tab));
  return space?.tabs.findLast(t => tabs.has(t.id) && allPanes.some(p => p.mod === MOD && p.tab === t.id));
}
const aiName = sid => `pr-ai-${sid.slice(0, 16)}`;
const spinner = t => svg("mods/workspace-chrome/spinner.svg").size(12).flex_none().text_color(t.working).spin(900);
const within = (cwd, root) => cwd === root || cwd?.startsWith(`${root}/`);
const errorText = e => String(e.message || e);

function button(t, id, label, action, selected = false, enabled = true) {
  const b = div().id(id).px(7).py(4).text_size(11).rounded(5).bg(selected ? t.selected : t.raised)
    .text_color(enabled ? t.foreground : t.dim).child(label);
  return enabled ? b.cursor_pointer().hover(s => s.bg(t.hover)).on_click((_e, cx) => action(cx)) : b;
}
const subtitle = (t, text) => div().text_size(11).text_color(t.muted).child(text);
const notice = (t, text) => div().p(7).bg(t.raised).rounded(5).text_size(12).child(text);
const panelButton = (t, ...args) => button(t, ...args).border_1().border_color(t.border);
const ciKey = (repo, row) => `${repo}/${row.id}/${row.head ?? ""}`;
const plural = (count, singular, multiple = `${singular}s`) => `${count} ${count === 1 ? singular : multiple}`;

function reviewBadge(t, review) {
  const state = review?.state ?? "unknown";
  const [label, tint] = {
    "request-changes": ["Changes requested", t.ansi1],
    approve: [plural(review?.approvals ?? 0, "approval"), t.ansi2],
    waiting: ["Awaiting review", t.muted],
    unassigned: ["No reviewers", t.dim],
    unknown: ["Review unknown", t.dim],
  }[state];
  const mine = review?.mine && review.mine !== "unknown" ? ` Your verdict: ${verdictLabels[review.mine]}.` : "";
  const details = state === "unknown" ? "Bitbucket did not return review status."
    : `${plural(review.approvals, "approval")}, ${plural(review.changes, "change request")}, ${plural(review.assigned, "assigned reviewer")}.${mine}`;
  return div().flex_none().px(4).rounded(4).border_1().border_color(t.border).text_color(tint).text_size(10)
    .accessibility_label(details).tooltip(details).child(label);
}

export default class BitbucketReview extends View {
  init(_props, cx) {
    const config = props();
    this.sid = config?.session;
    this.tabId = config?.tab;
    this.endpoint = config?.endpoint;
    this.editorTerminal = config?.editorTerminal;
    this.mode = "all";
    this.showGuide = false;
    this.page = 1;
    this.rows = [];
    this.drafts = [];
    this.older = [];
    this.comments = null;
    this.reviewed = new Set();
    this.ai = { status: "ready" };
    this.verdict = "unknown";
    this.status = "checking";
    this.numberInput = InputState.new({ placeholder: "PR #" });
    this.numberInput.on("submit", (_e, cx) => this.openNumber(this.numberInput.value(), cx));
    if (!this.sid) {
      this.prScroll = ScrollHandle.new();
      this.ciCache = new Map();
    }
    if (checking()) return;
    if (this.sid) {
      this.discussion = new Discussion(this, { paths, helper, app, command, active, panes, button, subtitle, notice });
      this.commentInput = TextareaState.new({ rows: 5, placeholder: "Comment text" });
      this.refreshReview(cx, true);
      cx.spawn(async cx => {
        for (;;) {
          const action = await nextCommand();
          const match = /^file-(\d+)$/.exec(action);
          const remote = /^comment-(\d+)$/.exec(action);
          if (action === "guide") this.openGuide(cx);
          else if (action === "run-terminal") this.openRunTerminal(cx);
          else if (action === "discuss-line") this.discussion.activateLine(cx);
          else if (match) this.openFile(Number(match[1]), cx);
          else if (remote) this.openComment("remote", { id: Number(remote[1]) }, cx);
        }
      });
      cx.timer.every(3000, cx => {
        if (window()?.visible !== false && active()?.tabs.some(t => t.active && t.id === this.tabId)) {
          this.refreshReview(cx, Date.now() >= (this.nextCheck || 0));
        }
      });
    } else {
      cx.timer.every(30000, cx => {
        if (!this.showGuide && !this.waiting && window()?.visible !== false && prPanelShown()) this.loadList(cx);
      });
      cx.timer.every(300, cx => {
        if (!this.showGuide && window()?.visible !== false && prPanelShown()) this.loadVisibleCi(cx);
      });
      // A command-palette/keybinding-friendly entry point for a known PR number.
      cx.spawn(async cx => {
        for (;;) {
          const c = await nextCommand();
          const match = /^open-(\d+)$/.exec(c);
          if (c === "guide") this.openGuide(cx);
          else if (c === "refresh") this.refreshPrList(cx);
          else if (match) this.openNumber(match[1], cx);
        }
      });
    }
  }

  loadList(cx, loc = location()) {
    const key = locationKey(loc);
    if (key !== this.key) {
      this.page = 1;
      this.key = key;
      this.rows = [];
      this.context = null;
      this.more = false;
      this.error = this.openError = null;
      this.resetScroll = true;
    }
    const request = (this.request || 0) + 1;
    this.request = request;
    this.listFetchedAt = Date.now();
    this.waiting = loc.folders.length > 0;
    if (!this.waiting) return;
    cx.spawn(async cx => {
      try {
        const data = await helper(["list", "--mode", this.mode, "--page", this.page, "--", ...loc.folders], 65000);
        if (request === this.request) {
          if (!data.problem || !this.rows.length) {
            this.rows = data.rows;
            this.more = Boolean(data.next);
          }
          this.context = data.context;
          this.error = data.problem ?? null;
          if (this.resetScroll && this.rows.length) {
            this.prScroll.scroll_to_item(0);
            this.resetScroll = false;
          }
        }
      } catch (e) {
        if (request === this.request) this.error = errorText(e);
      } finally {
        if (request === this.request) { this.waiting = false; cx.notify(); }
      }
    });
  }

  refreshPrList(cx) {
    this.ciCache.clear();
    this.ciRefresh = (this.ciRefresh ?? 0) + 1;
    this.loadList(cx);
    cx.notify();
  }

  listPage(mode, page, cx) {
    this.mode = mode;
    this.page = page;
    this.rows = [];
    this.more = false;
    this.resetScroll = true;
    this.loadList(cx);
    cx.notify();
  }

  loadVisibleCi(cx) {
    if (this.loadingCi || !this.context?.repo || !this.rows.length) return;
    const height = this.prScroll.viewport_size().height;
    if (!height) return;
    const now = Date.now(), repo = this.context.repo, refresh = this.ciRefresh;
    for (const [key, value] of this.ciCache) {
      if (value.expires <= now) this.ciCache.delete(key);
    }
    const start = Math.max(0, Math.floor((this.prScroll.offset().y - PR_PADDING) / PR_ROW));
    const batch = this.rows.slice(start, start + Math.ceil(height / PR_ROW) + 3)
      .filter(row => !this.ciCache.has(ciKey(repo, row))).slice(0, CI_BATCH);
    if (!batch.length) return;
    this.loadingCi = true;
    cx.spawn(async cx => {
      let statuses = {};
      try {
        const data = await helper(["ci", repo, ...batch.map(row => row.id)], 50000);
        statuses = data.statuses;
      } catch { /* The PR list stays available when build status cannot be fetched. */ }
      finally {
        if (refresh === this.ciRefresh) {
          for (const row of batch) {
            const status = statuses[row.id] ?? "unavailable";
            this.ciCache.set(ciKey(repo, row), { status, expires: Date.now() + (status === "unavailable" ? 25000 : 60000) });
          }
        }
        this.loadingCi = false;
        cx.notify();
      }
    });
  }

  openNumber(text, cx) {
    const number = Number(text.trim().replace(/^#/, ""));
    const loc = location();
    if (!/^#?\d+$/.test(text.trim()) || !Number.isSafeInteger(number) || number < 1) {
      this.openError = "Enter a valid PR number."; cx.notify(); return;
    }
    if (!this.context?.root || this.key !== locationKey(loc)) {
      this.openError = "Wait for the space’s Bitbucket repository to load."; cx.notify(); return;
    }
    this.openReview(loc.space.id, this.context.root, number, cx);
  }

  openReview(space, root, number, cx, previous) {
    if (this.opening) return;
    this.openError = null;
    this.opening = number;
    this.openingStep = "Preparing review checkout…";
    cx.spawn(async cx => {
      try {
        const all = spaces(), records = shared(SPACE_KEY), source = all.find(w => w.id === space);
        if (!source) return;
        const origin = originSpace(source, records, all).id;
        const match = row => row.root === root && row.number === number;
        const own = reviewSpace(source, records);
        const pinned = own && match(own) ? source : findReviewSpace(all, records, origin, match);
        const pin = !previous && pinned ? records[pinned.id] : null;
        if (pin) {
          try { await helper(["checkout-branch", pin.sid], 180000); }
          catch (e) { notify({ title: `PR #${number} branch not attached`, body: errorText(e) }); }
          if (active()?.id !== space) return;
          const existing = editorTab(pinned, pin.sid);
          if (existing) { await app("tab.select", { id: existing.id }); return; }
        }
        const prep = ["prepare", root, number, "--app-home", appHome()];
        if (previous) prep.push("--from-session", previous);
        const s = await helper(pin ? ["inspect", pin.sid] : prep, 360000);
        if (active()?.id !== space) {
          notify({ title: `PR #${number} ready`, body: "Return to its space and open it to continue." });
          return;
        }
        this.openingStep = "Opening Neovim…";
        cx.notify();
        await this.launchReview(s, space, cx, { reuse: true });
      } catch (e) {
        this.openError = errorText(e);
        notify({ title: `Couldn’t open PR #${number}`, body: this.openError, level: "error" });
      } finally {
        this.opening = this.openingStep = null;
        cx.notify();
      }
    });
    cx.notify();
  }

  rememberReviewSpace(id, parent, s) {
    const live = new Set(spaces().map(w => w.id));
    const kept = Object.fromEntries(Object.entries(shared(SPACE_KEY) ?? {}).filter(([space]) => live.has(space)));
    setShared(SPACE_KEY, { ...kept, [id]: {
      parent, worktree: s.worktree, root: s.root, sid: s.id, number: s.number, createdAt: Date.now(),
    } });
  }

  async launchReview(s, space, cx, { number = 0, side = "auto", line = 0, kind = "none", commentId = 0, reuse = false } = {}) {
    const all = spaces(), records = shared(SPACE_KEY), source = all.find(w => w.id === space);
    if (!source) throw new Error("The space that opened this review has closed.");
    const parent = originSpace(source, records, all).id;
    const child = reviewSpace(source, records)?.worktree === s.worktree ? source
      : findReviewSpace(all, records, parent, row => row.worktree === s.worktree);
    const updatePin = reuse && child && records[child.id]?.sid !== s.id;
    const existing = reuse && editorTab(child, s.id);
    if (existing) {
      if (updatePin) this.rememberReviewSpace(child.id, parent, s);
      await app("tab.select", { id: existing.id });
      return;
    }
    const token = `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 14)}`.padEnd(16, "0");
    const argv = [paths.python, paths.helper, "editor", s.id, paths.nvim, "--endpoint", token,
      "--file", String(number), "--side", side, "--line", String(line), "--comment-kind", kind, "--comment-id", String(commentId),
      "--app-bin", paths.app];
    const args = { folder: s.worktree, argv, focus: false };
    const opened = child ? await app("tab.new", { ...args, name: reviewTabName(s), space: child.id })
      : await app("space.new", { ...args, name: nameOf(s), tab: reviewTabName(s), machine: "" });
    if (!child) this.rememberReviewSpace(opened.space, parent, s);
    let pane;
    for (let i = 0; i < 30 && !pane; i++) {
      pane = panes().find(p => p.tab === opened.tab && p.terminal);
      if (!pane) await cx.sleep(50);
    }
    if (!pane) throw new Error("Review editor opened, but its terminal pane could not be found.");
    const split = await app("pane.split", { pane: pane.pane, direction: "right", mod: MOD,
      props: { session: s.id, tab: opened.tab, endpoint: token, editorTerminal: pane.terminal } });
    if (split.pane) await app("pane.resize", { pane: pane.pane, direction: "right", px: 350 }).catch(() => {});
    await helper(["wait-editor", s.id, paths.nvim, "--endpoint", token], 25000);
    if (updatePin) {
      this.rememberReviewSpace(child.id, parent, s);
      if (/^PR #\d+ · [a-f0-9]{7}\/[a-f0-9]{7}$/.test(child.name)) {
        await app("space.rename", { id: child.id, name: nameOf(s) }).catch(() => {});
      }
    }
    if ([space, opened.space].includes(active()?.id)) {
      await app("tab.select", { id: opened.tab });
      await app("pane.focus", { pane: pane.pane });
    }
  }

  reopenEditor(cx) {
    const s = this.session;
    const space = active();
    if (!s || this.openingFile || !space?.tabs.some(tab => tab.active && tab.id === this.tabId)) return;
    this.openingFile = true;
    this.fileError = null;
    cx.spawn(async cx => {
      try { await this.launchReview(s, space.id, cx); }
      catch (e) { this.fileError = errorText(e); }
      finally { this.openingFile = null; cx.notify(); }
    });
    cx.notify();
  }

  openFile(number, cx, side = "auto", line = 0) {
    if (!this.session?.files[number - 1]) return;
    this.navigate(() => ({ session: this.session, file: number, side, line }), cx);
  }

  openComment(kind, comment, cx) {
    this.navigate(() => helper(["comment-target", this.sid, kind === "remote" ? "remote" : "draft", comment.id,
      ...(comment.session ? ["--revision", comment.session] : [])]), cx, kind === "remote" ? comment.id : null);
  }

  navigate(resolve, cx, remoteId = null) {
    if (!this.tabId || this.openingFile) return;
    const space = active();
    if (!space?.tabs.some(t => t.active && t.id === this.tabId)) return;
    this.openingFile = true;
    this.fileError = null;
    cx.spawn(async cx => {
      try {
        const target = await resolve();
        if (!active()?.tabs.some(t => t.active && t.id === this.tabId)) return;
        if (target.url && remoteId) { await helper(["open-comment-link", this.sid, remoteId]); return; }
        const { session: s, file, side, line, kind = "none", id = 0 } = target;
        const editor = this.editorTerminal && panes().find(p => p.terminal === this.editorTerminal && p.tab === this.tabId);
        if (!this.endpoint || !editor || s.id !== this.sid) {
          await this.launchReview(s, space.id, cx, { number: file, side, line, kind, commentId: id });
          return;
        }
        try {
          await helper(["open-file", s.id, paths.nvim, "--endpoint", this.endpoint, "--file", file, "--side", side,
            "--line", line, "--comment-kind", kind, "--comment-id", id]);
        } catch (e) {
          if (!active()?.tabs.some(t => t.active && t.id === this.tabId)) throw e;
          if (/not listening|Could not connect|needs to be reopened/.test(errorText(e))) {
            await this.launchReview(s, space.id, cx, { number: file, side, line, kind, commentId: id });
            return;
          }
          if (remoteId) { await helper(["open-comment-link", this.sid, remoteId]); return; }
          throw e;
        }
        if (active()?.tabs.some(t => t.active && t.id === this.tabId)) await app("pane.focus", { pane: editor.pane });
      } catch (e) {
        this.fileError = errorText(e);
      } finally {
        this.openingFile = null;
        cx.notify();
      }
    });
    cx.notify();
  }

  async preview() {
    const data = await helper(["preview", this.sid]);
    this.session = data.session;
    this.checkout = data.checkout;
    this.drafts = data.drafts.filter(draft => draft.state !== "posted");
    this.older = data.older;
    this.comments = data.comments;
    this.reviewed = new Set(data.reviewed);
    this.ai = data.ai;
    this.discussion.data = data.discussion;
    this.submitSnapshot = data.submit_snapshot;
  }

  refreshReview(cx, network = false, force = false) {
    if (this.loadingReview) {
      if (force) this.refreshAfterWrite = true;
      return;
    }
    if (this.writing) return;
    this.loadingReview = true;
    if (network) this.nextCheck = Date.now() + 25000;
    cx.spawn(async cx => {
      try {
        await this.preview();
        if (network) {
          cx.notify();
          const synced = await helper(["sync-comments", this.sid], 65000);
          this.status = synced.status;
          this.verdict = synced.verdict ?? "unknown";
          this.reviewError = synced.comment_error ?? null;
          await this.preview();
        }
      } catch (e) {
        if (network) { this.status = "unavailable"; this.verdict = "unknown"; }
        this.reviewError = errorText(e);
      } finally {
        this.loadingReview = false;
        if (this.refreshAfterWrite) {
          this.refreshAfterWrite = false;
          this.refreshReview(cx, true);
        }
        cx.notify();
      }
    });
  }

  needsSourceBranch() {
    return this.session && this.checkout && !this.checkout.missing
      && (!this.checkout.branch || (this.session.source_branch && this.checkout.branch !== this.session.source_branch));
  }

  attachBranch(cx) {
    if (this.attachingBranch || !this.needsSourceBranch()) return;
    this.attachingBranch = true;
    this.runError = null;
    cx.spawn(async cx => {
      try { this.checkout = await helper(["checkout-branch", this.sid], 180000); }
      catch (e) { this.runError = errorText(e); }
      finally { this.attachingBranch = false; this.refreshReview(cx, false, true); cx.notify(); }
    });
    cx.notify();
  }

  canUpdateBranch() {
    return Boolean(this.session?.source_branch && this.checkout?.branch === this.session.source_branch
      && this.status !== "closed");
  }

  previewBranchUpdate(cx) {
    if (!this.canUpdateBranch() || this.branchUpdateBusy) return;
    this.branchUpdateBusy = "Checking Bitbucket…";
    this.branchUpdatePlan = this.branchUpdateNotice = null;
    cx.spawn(async cx => {
      try { this.branchUpdatePlan = await helper(["branch-update-plan", this.sid], 120000); }
      catch (e) { this.branchUpdateNotice = errorText(e); }
      finally { this.branchUpdateBusy = null; cx.notify(); }
    });
    cx.notify();
  }

  updateBranch(cx) {
    const plan = this.branchUpdatePlan;
    if (!plan || plan.dirty || plan.local === plan.remote || !this.canUpdateBranch() || this.branchUpdateBusy || this.writing) return;
    this.branchUpdateBusy = "Updating local branch…";
    this.branchUpdatePlan = this.branchUpdateNotice = null;
    cx.spawn(async cx => {
      try {
        const result = await helper(["apply-branch-update", this.sid, plan.ahead ? "match-with-backup" : "fast-forward", plan.local, plan.remote], 240000);
        this.checkout = { ...this.checkout, head: result.head, pinned: result.head === this.session.head };
        if (result.reviewUpdated) this.status = "updated";
        this.branchUpdateNotice = `Local branch now matches Bitbucket at ${result.head.slice(0, 12)}.`
          + (result.backup ? ` Previous tip saved on ${result.backup}.` : "")
          + (result.reviewUpdated ? " Use Open newer revision for the updated diff." : " The pinned diff is unchanged.");
      } catch (e) {
        this.branchUpdateNotice = errorText(e);
      } finally {
        this.branchUpdateBusy = null;
        this.refreshReview(cx, true, true);
        cx.notify();
      }
    });
    cx.notify();
  }

  branchUpdatePanel(t) {
    if (this.branchUpdateBusy || this.branchUpdateNotice) return notice(t, this.branchUpdateBusy ?? this.branchUpdateNotice);
    const plan = this.branchUpdatePlan;
    if (!plan) return null;
    const changed = plan.local !== plan.remote;
    const canApply = changed && !plan.dirty && this.canUpdateBranch() && !this.writing;
    const box = v_flex().p(7).gap(6).min_w(0).rounded(5).border_1().border_color(t.border);
    box.child(subtitle(t, changed ? `${plan.branch}: ${plan.local.slice(0, 12)} → ${plan.remote.slice(0, 12)} · ${plan.ahead} ahead, ${plan.behind} behind`
      : `Your local branch already matches Bitbucket at ${plan.remote.slice(0, 12)}.`));
    if (changed) {
      if (plan.dirty) box.child(subtitle(t, "Commit, stash, or move uncommitted changes before updating."));
      if (plan.ahead) box.child(subtitle(t, "Your current tip will be saved on a local backup branch before this branch is moved to the Bitbucket commit."));
      box.child(subtitle(t, "Save any open editor buffers first. The pinned diff and drafts stay the same. Nothing is pushed."));
    }
    box.child(h_flex().gap(5).flex_wrap()
      .when(canApply, e => e.child(button(t, "pr-branch-update-apply", plan.ahead ? "Back up and match Bitbucket" : "Fast-forward branch", cx => this.updateBranch(cx), true)))
      .child(button(t, "pr-branch-update-close", changed ? "Cancel" : "Close", cx => { this.branchUpdatePlan = null; cx.notify(); })));
    return box;
  }

  canSubmit() {
    return this.status === "current" && this.checkout?.pinned === true && !this.branchUpdateBusy;
  }

  canRunPnpm(action) {
    return Boolean(paths.pnpm && this.checkout?.packageJson && !this.branchUpdateBusy && !this.attachingBranch
      && (action === "start" || action === "install"));
  }

  openRunTerminal(cx, action = null) {
    if (this.openingTerminal || focused()?.tab !== this.tabId || !this.session || (action !== null && !this.canRunPnpm(action))) return;
    const s = this.session;
    const name = action ? `pnpm ${action}` : `Run #${s.number}`;
    const argv = action ? [paths.python, paths.helper, "run-pnpm", this.sid, paths.pnpm, action,
      ...(paths.nodeBin ? ["--node-bin", paths.nodeBin] : [])] : null;
    this.openingTerminal = true;
    this.runError = null;
    cx.spawn(async cx => {
      try {
        const panesNow = panes();
        const matching = panesNow.filter(p => p.tab === this.tabId && p.terminal && within(p.cwd, s.worktree));
        const running = action && new Set(terminals().filter(t => t.state === "live" && t.argv?.[1] === paths.helper
          && t.argv[2] === "run-pnpm" && t.argv[5] === action).map(t => t.address));
        const existing = running ? panesNow.find(p => p.cwd === s.worktree && running.has(p.terminal))
          : matching.find(p => p.name === name);
        if (existing) {
          if (existing.tab !== this.tabId) await app("tab.select", { id: existing.tab });
          await app("pane.focus", { pane: existing.pane });
          return;
        }
        if (!matching.length) return;
        await app("pane.focus", { pane: matching[0].pane });
        if (focused()?.tab !== this.tabId) return;
        const opened = await app("terminal.open", { place: "down", folder: s.worktree, ...(argv ? { argv } : {}) });
        let pane = opened.pane;
        for (let i = 0; i < 30 && !pane && opened.terminal; i++) {
          pane = panes().find(p => p.terminal === opened.terminal)?.pane;
          if (!pane) await cx.sleep(50);
        }
        if (pane) await app("pane.rename", { pane, name });
      } catch (e) {
        this.runError = errorText(e);
      } finally {
        this.openingTerminal = false;
        cx.notify();
      }
    });
    cx.notify();
  }

  startAI(cx, draftFindings = false) {
    const space = active();
    if (!this.aiAvailable() || (draftFindings && !this.canSubmit()) || !space?.tabs.some(tab => tab.active && tab.id === this.tabId)) return;
    this.aiStarting = true;
    this.aiConfirm = false;
    this.showFindings = true;
    this.message = null;
    cx.spawn(async cx => {
      try {
        const job = await command(paths.hc, ["run", "--bg", "--rm", "--json", "--no-parent", "--name", aiName(this.sid),
          "--cwd", this.session.worktree, "--label", `herdr.space=${space.id}`, "--label", `herdr.tab=${this.tabId}`,
          "--label", `pr-review.ai=${this.sid}`, "--", paths.python, paths.helper, "ai-review", this.sid, paths.pi,
          "--app-home", appHome(), "--herdr-agent", ...(draftFindings ? ["--draft-findings"] : [])]);
        this.aiTerminal = job.address;
        this.message = draftFindings ? "AI review started. Eligible findings will become private drafts." : "AI review started.";
      } catch (e) {
        this.message = errorText(e);
      } finally {
        this.aiStarting = false;
        this.refreshReview(cx);
        cx.notify();
      }
    });
    cx.notify();
  }

  aiAllowed() {
    return this.session && this.status === "current" && !this.writing;
  }

  draftFinding(finding, cx) {
    if (this.draftingFinding || this.ai.status !== "complete" || !this.canSubmit() || this.writing) return;
    this.draftingFinding = finding.id;
    const token = this.ai.token;
    this.message = null;
    cx.spawn(async cx => {
      try {
        await helper(["draft-finding", this.sid, finding.id, token]);
        this.message = "Finding saved as a private draft. Review it before submitting.";
      } catch (e) {
        this.message = errorText(e);
      } finally {
        this.draftingFinding = null;
        this.refreshReview(cx);
        cx.notify();
      }
    });
    cx.notify();
  }

  runningAgent() {
    if (!this.sid) return null;
    return terminals().find(item => item.state === "live"
      && (item.address === this.aiTerminal || item.labels?.["pr-review.ai"] === this.sid));
  }

  peekAgent(agent, cx) {
    cx.spawn(async cx => {
      try { await app("terminal.peek", { terminal: agent.address }); }
      catch (e) { this.message = errorText(e); cx.notify(); }
    });
  }

  aiAvailable() {
    return Boolean(paths.pi && paths.hc && this.aiAllowed() && this.ai.status !== "running" && !this.aiStarting && !this.runningAgent());
  }

  aiRunButton(t) {
    const running = this.aiStarting || this.ai.status === "running" || this.runningAgent();
    const hint = !paths.pi || !paths.hc ? "Install Pi and hc and rerun the installer."
      : running ? "The pinned diff is being reviewed in the background."
      : this.status === "updated" ? "Open the newer revision first."
      : "Run the independent AI review on the pinned diff.";
    return button(t, "pr-ai-start", running ? "AI review running…" : "Run AI review…", cx => {
      this.aiConfirm = true;
      if (this.discussion) this.discussion.visible = false;
      cx.notify();
    }, true, this.aiAvailable()).tooltip(hint);
  }

  aiConsent(t) {
    const available = this.aiAvailable();
    return v_flex().p(7).gap(6).min_w(0).rounded(5).border_1().border_color(t.accent)
      .child(subtitle(t, "Send the pinned diff and relevant tracked files to the configured Pi model? The reviewer can search the pinned repo, but cannot edit files or post to Bitbucket. Use an approved model."))
      .child(h_flex().gap(5).flex_wrap()
        .child(button(t, "pr-ai-confirm", "Findings only", cx => this.startAI(cx), false, available))
        .child(button(t, "pr-ai-confirm-drafts", "Findings + private drafts", cx => this.startAI(cx, true), true, available && this.canSubmit()))
        .child(button(t, "pr-ai-cancel", "Cancel", cx => { this.aiConfirm = false; cx.notify(); })));
  }

  aiPanel(t) {
    const result = this.ai;
    const findings = result.findings ?? [];
    const box = v_flex().p(7).gap(6).min_w(0).rounded(5).border_1().border_color(t.border);
    box.child(h_flex().gap(6).items_center().flex_wrap()
      .child(div().font_semibold().child(result.status === "complete" ? `AI findings (${findings.length})` : "AI findings"))
      .when(result.status === "complete", e => e.child(button(t, "pr-ai-list", this.showFindings ? "Hide findings" : "Show findings",
        cx => { this.showFindings = !this.showFindings; cx.notify(); }))));
    if (result.status === "ready" && !this.aiStarting) box.child(subtitle(t, "No AI review for this revision yet."));
    if (this.aiStarting || result.status === "running") box.child(subtitle(t, result.draft_findings
      ? "Reviewing the pinned diff, then saving eligible drafts…" : "Reviewing the pinned diff in the background…"));
    if (result.status === "failed") box.child(notice(t, result.error));
    if (result.drafts) {
      const { created, existing, unavailable } = result.drafts;
      box.child(subtitle(t, `${created} private ${created === 1 ? "draft" : "drafts"} saved under Private drafts.`
        + (existing ? ` ${existing} existing ${existing === 1 ? "comment left" : "comments left"} unchanged.` : "")
        + (unavailable ? ` ${unavailable} could not be drafted.` : "")));
    }
    if (result.status !== "complete" || !this.showFindings) return box;
    if (result.summary) box.child(div().child(result.summary));
    if (!findings.length) box.child(subtitle(t, "No actionable findings on changed lines."));
    if (result.omitted || result.discarded) box.child(subtitle(t, `${result.omitted} sensitive-looking files skipped; ${result.discarded} findings discarded.`));
    box.children(findings.map(finding => v_flex().id(`pr-finding-${finding.id}`).gap(5).p(7).rounded(5).bg(t.raised)
      .child(subtitle(t, `${finding.severity} · ${finding.path}:${finding.line} · ${finding.side === "old" ? "base" : "PR head"}`))
      .child(div().font_semibold().child(finding.title))
      .child(div().child(finding.body))
      .child(h_flex().gap(5).flex_wrap()
        .child(button(t, `pr-finding-open-${finding.id}`, "Open line", cx => this.openFile(finding.file, cx, finding.side, finding.line), false, !this.openingFile))
        .child(button(t, `pr-finding-draft-${finding.id}`, "Turn into draft", cx => this.draftFinding(finding, cx), false,
          this.canSubmit() && !this.writing && !this.draftingFinding)))));
    return box;
  }

  toggleReviewed(file, cx) {
    if (this.fileSaving || !file.review_id) return;
    const id = file.review_id;
    const checked = !this.reviewed.has(id);
    this.fileSaving = id;
    cx.spawn(async cx => {
      try {
        const result = await helper(["set-file-reviewed", this.sid, id, checked ? "yes" : "no"]);
        this.reviewed = new Set(result.reviewed);
      } catch (e) {
        this.message = errorText(e);
      } finally {
        this.fileSaving = null;
        cx.notify();
      }
    });
    cx.notify();
  }

  chooseVerdict(verdict, count, cx) {
    this.reviewPlan = { verdict, count, snapshot: this.submitSnapshot, previous: this.verdict };
    this.message = null;
    cx.notify();
  }

  submitReview(cx) {
    const plan = this.reviewPlan;
    if (!plan || this.writing || !this.canSubmit() || plan.snapshot !== this.submitSnapshot
      || (plan.verdict !== "comment-only" && (plan.previous !== this.verdict || this.verdict === "unknown"))) return;
    this.writing = this.submittingReview = true;
    this.reviewPlan = null;
    this.choosingVerdict = false;
    this.message = null;
    cx.spawn(async cx => {
      try {
        const result = await helper(["submit-review", this.sid, plan.verdict, plan.snapshot, plan.previous], 360000);
        const count = result.comments.length;
        if (result.verdict) run("bitbucket-review.refresh");
        const parts = [count ? `${count} ${count === 1 ? "comment" : "comments"} posted.` : null,
          result.verdict ? `${verdictLabels[result.verdict]}.` : null, result.warning];
        this.message = parts.filter(Boolean).join(" ") || "No changes submitted.";
      } catch (e) {
        this.message = errorText(e);
      } finally {
        this.submittingReview = this.writing = false;
        this.refreshReview(cx, true, true);
        cx.notify();
      }
    });
    cx.notify();
  }

  reviewActions(t) {
    const count = this.drafts.filter(draft => draft.state === "draft").length;
    const unresolved = this.drafts.length - count;
    const available = this.canSubmit() && this.submitSnapshot && !this.writing && !this.editing;
    const box = v_flex().gap(6).p(7).bg(t.raised).rounded(5);
    box.child(subtitle(t, `Your Bitbucket verdict: ${verdictLabels[this.verdict]}`));
    if (this.submittingReview) return box.child(div().child("Submitting review…"));
    if (!this.choosingVerdict) return box.child(button(t, "pr-start-submit", "Submit review…", cx => {
      this.choosingVerdict = true; this.confirming = null; cx.notify();
    }, true, Boolean(available) && (this.verdict !== "unknown" || count > 0)));
    box.child(subtitle(t, count ? `${count} ${count === 1 ? "private draft will" : "private drafts will"} be published first.` : "No private drafts to publish."));
    if (unresolved) box.child(subtitle(t, "Unconfirmed comments won’t be retried."));
    const plan = this.reviewPlan;
    const changed = plan && (plan.snapshot !== this.submitSnapshot || (plan.verdict !== "comment-only" && plan.previous !== this.verdict));
    box.child(h_flex().gap(5).flex_wrap().children(verdicts.map(([id, name]) =>
      button(t, `pr-verdict-${id}`, name, cx => this.chooseVerdict(id, count, cx), plan?.verdict === id,
        Boolean(available) && (id === "comment-only" ? count > 0 : this.verdict !== "unknown")))));
    if (changed) box.child(subtitle(t, "Drafts or verdict changed. Choose a verdict again to confirm the new preview."));
    box.child(h_flex().gap(5).flex_wrap()
      .child(button(t, "pr-confirm-submit", plan ? `Confirm: ${verdicts.find(([id]) => id === plan.verdict)[1]}` : "Confirm submission",
        cx => this.submitReview(cx), true, Boolean(available && plan && !changed)))
      .child(button(t, "pr-cancel-submit", "Cancel", cx => { this.choosingVerdict = false; this.reviewPlan = null; cx.notify(); })));
    return box;
  }

  openEdit(kind, comment, cx) {
    if (this.writing) return;
    this.confirming = null;
    this.editing = { kind, comment };
    this.message = null;
    this.commentInput.set_value(comment.content);
    cx.notify();
    cx.timer.after(40, () => { if (this.editing) this.commentInput.focus(); });
  }

  closeEditor(cx) {
    this.editing = null;
    this.commentInput.blur();
    this.commentInput.set_value("");
    cx.notify();
  }

  write(action, comment, cx, text) {
    if (this.writing || (action === "submit" && !this.canSubmit())) return;
    if (text !== undefined && (!text.trim() || Array.from(text).length > 10000)) {
      this.message = "Enter a comment of 1–10,000 characters.";
      cx.notify();
      return;
    }
    this.writing = true;
    this.message = this.confirming = null;
    const args = [action, comment.session || this.sid, comment.id, comment.fingerprint];
    cx.spawn(async cx => {
      let ticket;
      try {
        if (text !== undefined) {
          ticket = await helper(["stage-edit"]);
          await writeTextFile(ticket.path, text, "");
          args.push(ticket.key);
        }
        const result = await helper(args, 90000);
        if (text !== undefined) this.closeEditor(cx);
        this.message = result.warning || (result.posted ? `Posted Bitbucket comment #${result.posted}.`
          : result.edited ? `Saved Bitbucket comment #${result.edited}.`
          : result.deleted ? `Deleted Bitbucket comment #${result.deleted}.`
          : result.edited_draft ? "Private draft saved." : "Private draft deleted.");
      } catch (e) {
        this.message = errorText(e);
      } finally {
        if (ticket) await helper(["clear-edit", ticket.key]).catch(() => {});
        this.writing = false;
        this.refreshReview(cx, true, true);
        cx.notify();
      }
    });
    cx.notify();
  }

  commentCard(t, kind, comment, missing = false) {
    const remote = kind === "remote";
    const older = kind === "older";
    const key = `${kind}-${comment.id}`;
    const editable = remote ? comment.own && !["checking", "unavailable"].includes(this.status) : comment.state === "draft";
    const editing = this.editing?.kind === kind && this.editing.comment.id === comment.id;
    const card = v_flex().id(`comment-${key}`).p(8).gap(5).min_w(0).rounded(6).border_1().border_color(t.border);
    if (remote && comment.reply_to) card.ml(12);
    const heading = remote ? `${comment.pending ? "Bitbucket draft" : comment.author}${comment.own ? " · you" : ""}`
      : comment.origin === "ai" ? "AI draft · private" : "Private draft";
    const location = comment.path ? `${comment.path}${comment.line == null ? "" : `:${comment.line}`} · ${comment.side === "new" ? "PR head" : "base"}` : "General comment";
    const labels = [location, remote ? `#${comment.id}` : null, comment.reply_to && `reply to #${comment.reply_to}`,
      comment.outdated && "outdated", comment.resolved && "resolved", older && `${comment.head.slice(0, 7)}/${comment.target.slice(0, 7)}`];
    const header = v_flex().id(`go-comment-${key}`).gap(3).rounded(4).min_w(0)
      .child(div().font_semibold().child(heading)).child(subtitle(t, labels.filter(Boolean).join(" · ")))
      .when(!editing, e => e.child(div().child(comment.content || "(No text)")))
      .when(!editing && !this.openingFile, e => e.cursor_pointer().hover(x => x.bg(t.hover))
        .tooltip("Go to comment").on_click((_e, cx) => this.openComment(kind, comment, cx)));
    card.child(header);
    if (editing) {
      const changed = missing || this.editing.comment.fingerprint !== comment.fingerprint;
      card.child(div().w_full().h(115).p(6).rounded(5).border_1().border_color(t.accent).bg(t.background)
        .on_mouse_down("left", (_e, cx) => cx.stop_propagation())
        .child(Textarea.new(this.commentInput).w_full().h_full().text_size(12).text_color(t.foreground)))
        .when(changed, e => e.child(subtitle(t, missing ? "This comment no longer appears in the list. Copy your edits if needed."
          : "This comment changed elsewhere. Copy your edits if needed, then cancel and reopen.")))
        .child(h_flex().gap(6).flex_wrap()
          .child(button(t, `save-${key}`, remote ? "Save to Bitbucket" : "Save draft", cx =>
            this.write(remote ? "edit-comment" : "edit-draft", this.editing.comment, cx, this.commentInput.value()), true, !this.writing && !changed && editable))
          .child(button(t, `cancel-edit-${key}`, "Cancel", cx => this.closeEditor(cx), false, !this.writing)));
      return card;
    }
    if (this.confirming?.key === key && editable) {
      const original = this.confirming.comment;
      const changed = original.fingerprint !== comment.fingerprint;
      return card.child(subtitle(t, changed ? "This comment changed. Cancel and review it again before deleting."
        : remote ? "Delete this comment on Bitbucket? This cannot be undone." : "Delete this private draft?"))
        .child(h_flex().gap(6).flex_wrap()
          .child(button(t, `confirm-delete-${key}`, "Confirm delete", cx => this.write(remote ? "delete-comment" : "discard", original, cx), true, !this.writing && !changed))
          .child(button(t, `cancel-delete-${key}`, "Cancel", cx => { this.confirming = null; cx.notify(); }, false, !this.writing)));
    }
    const discuss = remote && !comment.pending && comment.content?.trim();
    const buttons = h_flex().gap(6).flex_wrap();
    if (discuss) {
      const action = this.discussion.commentAction(t, comment);
      if (this.discussion.comment?.id === comment.id) card.child(action);
      else buttons.child(action);
    }
    if (editable) {
      return card.child(buttons
        .when(kind === "draft", e => e.child(button(t, `submit-${key}`, "Submit comment", cx => this.write("submit", comment, cx), true, !this.writing && this.canSubmit())))
        .child(button(t, `edit-${key}`, "Edit", cx => this.openEdit(kind, comment, cx), false, !this.writing && !this.editing))
        .child(button(t, `delete-${key}`, "Delete", cx => { this.confirming = { key, comment }; cx.notify(); }, false, !this.writing && !this.editing))
        .when(older, e => e.child(button(t, `copy-${key}`, "Copy to recheck", cx => cx.write_to_clipboard(comment.content)))));
    }
    if (!remote) card.child(subtitle(t, "Posting unconfirmed — check Bitbucket. Don’t resend."));
    if (discuss && this.discussion.comment?.id !== comment.id) card.child(buttons);
    return card;
  }

  renderPrRow(t, row) {
    const build = this.ciCache.get(ciKey(this.context.repo, row))?.status ?? "loading";
    const [mark, meaning, tint] = ci[build] || ci.unavailable;
    const opening = this.opening === row.id;
    return h_flex().id(`pr-${row.id}`).h(PR_ROW).flex_none().px(8).gap(7).rounded(7).items_center()
      .when(opening, e => e.bg(t.selected))
      .when(!this.opening, e => e.hover(x => x.bg(t.hover)).cursor_pointer().on_click((_event, cx) => this.openNumber(String(row.id), cx)))
      .child(div().w(14).flex_none().text_color(t[tint]).accessibility_label(opening ? "Opening PR" : meaning)
        .tooltip(opening ? "Opening PR" : meaning).child(opening ? spinner(t) : mark))
      .child(v_flex().flex_1().min_w(0).child(div().truncate().child(row.title))
        .child(h_flex().gap(5).items_center().min_w(0)
          .child(div().flex_1().min_w(0).truncate().text_size(11).text_color(t.muted)
            .child(`#${row.id} · ${row.draft ? "Draft · " : ""}${row.author}`))
          .child(reviewBadge(t, row.review))));
  }

  openGuide(cx) {
    this.showGuide = true;
    cx.notify();
  }

  renderGuide(t) {
    return v_flex().id("pr-guide").size_full().min_h(0).rounded(10).overflow_hidden()
      .bg(t.background).border_1().border_color(t.border).text_color(t.foreground).text_size(13)
      .child(h_flex().h(42).flex_none().px(14).gap(8).items_center().border_b(1).border_color(t.border)
        .child(panelButton(t, "pr-guide-back", "← Back", cx => { this.showGuide = false; cx.notify(); }).flex_none())
        .child(div().min_w(0).truncate().font_semibold().child("PR review guide")))
      .child(div().flex_1().min_h(0).relative()
        .child(v_flex().id("pr-guide-scroll").absolute().inset_0().overflow_y_scroll().px(14).py(10)
          .child(TextView.markdown("pr-guide-text", guide.replace(/^# PR review guide\s*/, ""))
            .raw_html(false).selectable(true).w_full().flex_none()))
        .child(Scrollbar.vertical("pr-guide-scroll").absolute().inset_0()));
  }

  renderSidebar(t, cx) {
    const loc = location();
    if (!checking() && prPanelShown() && (this.key !== locationKey(loc)
      || !this.waiting && Date.now() - (this.listFetchedAt || 0) > 30000)) this.loadList(cx, loc);
    const base = v_flex().id("pr-sidebar").size_full().min_h(0).rounded(10).overflow_hidden()
      .bg(t.background).border_1().border_color(t.border).text_color(t.foreground).text_size(13);
    base.child(h_flex().h(42).flex_none().px(14).gap(8).items_center().border_b(1).border_color(t.border)
      .child(div().flex_none().font_semibold().child("Pull requests"))
      .child(div().flex_1().min_w(0).truncate().text_right().text_size(12).text_color(t.dim).child(this.context?.repo ?? ""))
      .child(panelButton(t, "pr-refresh", "Refresh", cx => this.refreshPrList(cx), false, !this.waiting).flex_none())
      .child(panelButton(t, "pr-guide-open", "Guide", cx => this.openGuide(cx)).flex_none().tooltip("PR commands, shortcuts, and workflows")));
    const controls = v_flex().flex_none().px(14).py(8).gap(7).border_b(1).border_color(t.border);
    if (loc.space?.machine) return base.child(controls.child(subtitle(t, "Local spaces only for now.")));
    if (!loc.folders.length) return base.child(controls.child(subtitle(t, "No repository in this space.")));
    if (this.error) controls.child(notice(t, this.error));
    if (this.openError) controls.child(notice(t, this.openError));
    if (this.opening) controls.child(h_flex().gap(6).items_center().text_color(t.working)
      .child(spinner(t)).child(div().child(`PR #${this.opening} · ${this.openingStep}`)));
    if (!this.context) {
      return base.child(controls.child(subtitle(t, this.waiting ? "Finding this space’s repo…" : "No Bitbucket Cloud origin")));
    }
    controls.child(h_flex().gap(4).flex_wrap().children(filters.map(([mode, label]) =>
      panelButton(t, `pr-filter-${mode}`, label, cx => this.listPage(mode, 1, cx), mode === this.mode))));
    controls.child(h_flex().gap(6).items_center()
      .child(div().flex_1().min_w(0).h(30).px(8).rounded(7).border_1().border_color(t.border).bg(t.background)
        .child(Input.new(this.numberInput).h_full().text_size(12).text_color(t.foreground)))
      .child(panelButton(t, "pr-open-number", "Open #", cx => this.openNumber(this.numberInput.value(), cx), false, !this.opening)));
    base.child(controls);
    base.child(div().flex_1().min_h(0).relative()
      .child(v_flex().id("pr-rows").absolute().inset_0().overflow_y_scroll().track_scroll(this.prScroll).p(PR_PADDING).pr(10)
        .when(!this.rows.length, e => e.child(div().p(8).text_size(12).text_color(t.dim)
          .child(this.waiting ? "Loading pull requests…" : "No matching open PRs.")))
        .children(this.rows.map(row => this.renderPrRow(t, row))))
      .child(Scrollbar.vertical("pr-rows").absolute().inset_0()));
    if (this.page > 1 || this.more) base.child(h_flex().flex_none().px(14).py(8).gap(6).items_center().border_t(1).border_color(t.border)
      .child(panelButton(t, "pr-page-prev", "Previous", cx => this.listPage(this.mode, this.page - 1, cx), false, !this.waiting && this.page > 1))
      .child(div().flex_1().text_size(11).text_color(t.dim).text_center().child(`Page ${this.page}`))
      .child(panelButton(t, "pr-page-next", "Next", cx => this.listPage(this.mode, this.page + 1, cx), false, !this.waiting && this.more)));
    return base;
  }

  renderReview(t) {
    const s = this.session;
    const root = v_flex().id("pr-review").size_full().min_h(0).gap(8).p(10).text_size(13).text_color(t.foreground);
    const job = this.runningAgent();
    root.child(h_flex().items_center().gap(6).flex_wrap()
      .child(div().font_semibold().child(s ? `Review #${s.number}` : "PR review"))
      .child(this.aiRunButton(t))
      .when(Boolean(job), e => e.child(button(t, "pr-ai-view-agent", "View AI agent", cx => this.peekAgent(job, cx))))
      .when(Boolean(this.discussion), e => e.child(this.discussion.hubButton(t)).child(this.discussion.toggleButton(t)))
      .child(panelButton(t, "pr-guide-open", "Guide", cx => this.openGuide(cx)).tooltip("PR commands, shortcuts, and workflows")));
    if (this.aiConfirm) root.child(this.aiConsent(t));
    if (this.discussion?.visible) root.child(this.discussion.actions(t));
    if (s) root.child(div().child(s.title)).child(subtitle(t, `Pinned at ${s.head.slice(0, 12)} · ${s.files.length} changed files`));
    root.child(subtitle(t, "Neovim: :PREdit opens the live worktree file; the diff stays pinned."));
    root.child(subtitle(t, "Review commands: :PRFiles, :PRReviewed, :PRThread, :PRComment."));
    const managedHere = s && panes().some(p => p.tab === this.tabId && p.terminal && within(p.cwd, s.worktree));
    if (s && managedHere) {
      root.child(subtitle(t, s.worktree));
      const checkout = this.checkout;
      if (checkout?.branch) root.child(subtitle(t, `Local branch: ${checkout.branch}`
        + (s.source_branch && checkout.branch !== s.source_branch ? ` · PR source: ${s.source_branch}` : "")));
      if (checkout?.missing) root.child(notice(t, "Can’t verify the local worktree; drafting and submission are disabled."));
      if (checkout && !checkout.pinned && !checkout.missing) {
        root.child(notice(t, "Local HEAD differs from the pinned review. Drafting and submission are disabled here; your branch and edits are untouched."));
      }
    }
    root.child(h_flex().gap(6).items_center().flex_wrap()
      .child(button(t, "pr-preview", "Refresh comments", cx => this.refreshReview(cx, true)))
      .when(Boolean(managedHere), e => e.child(button(t, "pr-terminal", "Open worktree terminal", cx => this.openRunTerminal(cx), false, !this.openingTerminal)))
      .when(Boolean(managedHere && this.checkout?.packageJson), e => e.children(["install", "start"].map(action =>
        button(t, `pr-pnpm-${action}`, `pnpm ${action}`, cx => this.openRunTerminal(cx, action), false, !this.openingTerminal && this.canRunPnpm(action))
          .tooltip(!paths.pnpm ? "pnpm was not found. Install it and rerun the PR review mod installer."
            : `Run pnpm ${action} in the live PR worktree.`))))
      .when(Boolean(this.checkout?.push), e => e.child(button(t, "pr-copy-push", "Copy Git push command", cx => cx.write_to_clipboard(this.checkout.push))
        .tooltip("Copies a non-force push to the PR’s source branch. Nothing is pushed automatically.")))
      .when(Boolean(this.needsSourceBranch()), e => e.child(button(t, "pr-attach-branch",
        this.attachingBranch ? "Checking out branch…" : "Check out PR branch", cx => this.attachBranch(cx), false, !this.attachingBranch && !this.branchUpdateBusy)))
      .when(this.canUpdateBranch(), e => e.child(button(t, "pr-branch-update", "Update local branch…", cx => this.previewBranchUpdate(cx),
        false, !this.branchUpdateBusy).tooltip("Match the PR source on Bitbucket without changing the pinned review.")))
      .when(Boolean(s && (this.status === "updated" || !managedHere)), e => e.child(button(t, "pr-update",
        this.opening ? "Opening…" : this.status === "updated" ? "Open newer revision" : "Reopen review checkout",
        cx => this.status === "updated" ? this.openReview(active()?.id, s.root, s.number, cx, this.sid) : this.reopenEditor(cx),
        false, !this.opening && !this.openingFile && !this.branchUpdateBusy))));
    const status = { checking: "Checking Bitbucket revision…", updated: "Update available. This tab stays pinned; its drafts remain here and cannot be submitted.",
      closed: "PR closed. Local drafts are kept; posting is disabled.", unavailable: "Can’t verify the current revision; posting is disabled." }[this.status];
    if (status) root.child(notice(t, status));
    const note = this.openError || this.runError || this.fileError || this.reviewError || this.message;
    if (note) root.child(notice(t, note));
    const branchUpdate = this.branchUpdatePanel(t);
    if (branchUpdate) root.child(branchUpdate);
    const sections = [["draft", "Private drafts", this.drafts], ["remote", "Bitbucket comments", this.comments ?? []],
      ["older", "Drafts from other revisions", this.older]];
    const list = v_flex().id("pr-comments").absolute().inset_0().overflow_y_scroll().gap(8);
    if (s) {
      if (this.discussion.visible) list.child(this.discussion.render(t));
      list.child(h_flex().gap(6).flex_wrap().items_center()
        .child(div().font_semibold().child(`${this.reviewed.size}/${s.files.length} files reviewed`))
        .child(button(t, "pr-toggle-files", this.showFiles ? "Hide files" : "Show files", cx => { this.showFiles = !this.showFiles; cx.notify(); })));
      if (this.showFiles) list.children(s.files.map((file, i) => {
        const marked = this.reviewed.has(file.review_id);
        const name = file.old && file.new && file.old !== file.new ? `${file.old} → ${file.new}` : file.new || file.old;
        return h_flex().gap(7).items_center().min_w(0)
          .child(button(t, `pr-file-${i}`, marked ? "✓" : "○", cx => this.toggleReviewed(file, cx), marked,
            Boolean(file.review_id) && !this.fileSaving).tooltip(marked ? "Unmark reviewed" : "Mark reviewed"))
          .child(div().id(`pr-open-file-${i}`).flex_1().min_w(0).px(4).py(3).rounded(5).text_size(11)
            .child(name || "Unknown file").tooltip("Open diff in Neovim")
            .when(!this.openingFile, e => e.cursor_pointer().hover(x => x.bg(t.hover))
              .on_click((_event, cx) => this.openFile(i + 1, cx))));
      }));
      list.child(this.reviewActions(t));
      list.child(this.aiPanel(t));
    }
    if (this.editing && !sections.some(([kind, , rows]) => kind === this.editing.kind && rows.some(row => row.id === this.editing.comment.id))) {
      list.child(this.commentCard(t, this.editing.kind, this.editing.comment, true));
    }
    for (const [kind, title, rows] of sections) {
      if (!rows.length && kind !== "remote") continue;
      list.child(div().font_semibold().child(this.comments === null && kind === "remote" ? title : `${title} (${rows.length})`));
      if (kind === "remote" && !rows.length) {
        list.child(subtitle(t, this.comments === null ? this.loadingReview ? "Loading discussion…" : "Discussion not loaded." : "No comments on Bitbucket yet."));
      }
      list.children(rows.map(row => this.commentCard(t, kind, row)));
    }
    root.child(div().flex_1().min_h(0).relative().child(list));
    return root;
  }

  render(cx) {
    const t = theme();
    if (this.showGuide) return this.renderGuide(t);
    return this.sid ? this.renderReview(t) : this.renderSidebar(t, cx);
  }
}
