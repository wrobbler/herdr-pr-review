import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";

const fakeModules = {
  "gpui-kit": "export class View {} export const div = null, svg = null;",
  "gpui-base": "export const v_flex = null, h_flex = null, Input = null, InputState = null, Scrollbar = null, ScrollHandle = null, Textarea = null, TextareaState = null, TextView = null;",
  herdr: `export const exec = (...args) => globalThis.reviewExec(...args);
    export const focused = () => globalThis.reviewFocused, panes = () => globalThis.reviewPanes, terminals = () => globalThis.reviewTerminals;
    export const appHome = null, checking = null, layout = null, nextCommand = null, notify = null,
      props = null, run = null, setShared = null, shared = null, spaces = null, theme = null, window = null, writeTextFile = null;`,
  "./paths.js": 'export const paths = { app: "herdr-app", python: "python", helper: "review.py", pnpm: "/bin/pnpm", nodeBin: "/node/bin" };',
  "./guide.js": 'export const guide = "";',
};
const hook = registerHooks({ resolve(specifier, context, next) {
  if (!Object.hasOwn(fakeModules, specifier)) return next(specifier, context);
  return { url: `data:text/javascript,${encodeURIComponent(fakeModules[specifier])}`, shortCircuit: true };
} });
const { default: BitbucketReview } = await import("../mod/main.js");
hook.deregister();

function fixture(ahead, { dirty = false, newer = false } = {}) {
  const view = Object.assign(new BitbucketReview(), {
    sid: "session", status: "current", session: { source_branch: "feature/pr", head: newer ? "old-pin" : "published" },
    checkout: { branch: "feature/pr", pinned: false, head: "local" }, refreshReview() {},
  });
  const calls = [];
  globalThis.reviewExec = async (_python, [, command, ...args]) => {
    calls.push([command, ...args]);
    const result = command === "branch-update-plan" ? { local: "local", remote: "published", ahead, behind: 1, dirty }
      : { head: "published", backup: ahead ? "herdr-backup/pr-1" : null, reviewUpdated: newer };
    return { code: 0, stdout: JSON.stringify(result) };
  };
  let pending;
  const cx = { spawn(fn) { pending = fn(cx); }, notify() {} };
  return { view, cx, calls, done: () => pending };
}

test("a current pinned review can preview a diverged local branch without updating it", async () => {
  const { view, cx, calls, done } = fixture(34);
  assert.equal(view.canUpdateBranch(), true);
  view.previewBranchUpdate(cx);
  await done();
  assert.deepEqual(calls, [["branch-update-plan", "session"]]);
  view.updateBranch(cx);
  await done();
  assert.deepEqual(calls[1], ["apply-branch-update", "session", "match-with-backup", "local", "published"]);
  assert.match(view.branchUpdateNotice, /Previous tip saved on herdr-backup\/pr-1/);
  assert.equal(view.canSubmit(), true);
});

test("dirty plans do not apply; a newer fast-forward leaves the pinned review stale", async () => {
  const dirty = fixture(0, { dirty: true });
  dirty.view.previewBranchUpdate(dirty.cx);
  await dirty.done();
  dirty.view.updateBranch(dirty.cx);
  assert.equal(dirty.calls.length, 1);
  const { view, cx, calls, done } = fixture(0, { newer: true });
  view.previewBranchUpdate(cx);
  await done();
  view.updateBranch(cx);
  await done();
  assert.deepEqual(calls[1], ["apply-branch-update", "session", "fast-forward", "local", "published"]);
  assert.equal(view.status, "updated");
  assert.equal(view.canSubmit(), false);
  assert.match(view.branchUpdateNotice, /Open newer revision/);
});

function runFixture() {
  const { view, cx, done } = fixture(0);
  view.tabId = "review";
  view.session.worktree = "/checkout with spaces";
  view.checkout.packageJson = true;
  globalThis.reviewFocused = { tab: view.tabId };
  globalThis.reviewPanes = [{ tab: view.tabId, cwd: view.session.worktree, pane: "editor", terminal: "t1" }];
  globalThis.reviewTerminals = [];
  const calls = [];
  globalThis.reviewExec = async (program, [, command, args]) => {
    assert.equal(program, "herdr-app");
    calls.push([command, JSON.parse(args)]);
    return { code: 0, stdout: JSON.stringify(command === "terminal.open" ? { pane: "command-pane" } : {}) };
  };
  return { view, cx, done, calls };
}

test("pnpm install runs under the live PR worktree", async () => {
  const { view, cx, done, calls } = runFixture();
  view.openRunTerminal(cx, "install");
  await done();
  assert.deepEqual(calls, [["pane.focus", { pane: "editor" }], ["terminal.open", {
    place: "down", folder: "/checkout with spaces",
    argv: ["python", "review.py", "run-pnpm", "session", "/bin/pnpm", "install", "--node-bin", "/node/bin"],
  }], ["pane.rename", { pane: "command-pane", name: "pnpm install" }]]);
});

test("pnpm start reuses an open start pane", async () => {
  const { view, cx, done, calls } = runFixture();
  globalThis.reviewPanes.push({ tab: "other-revision", cwd: view.session.worktree, pane: "start-pane", terminal: "t2" });
  globalThis.reviewTerminals.push({ state: "live", address: "t2", argv: ["python", "review.py", "run-pnpm", "old-session", "/bin/pnpm", "start"] });
  view.openRunTerminal(cx, "start");
  await done();
  assert.deepEqual(calls, [["tab.select", { id: "other-revision" }], ["pane.focus", { pane: "start-pane" }]]);
});
