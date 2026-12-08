import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";

// Stand in for Herdr's built-in modules; drive the actual tab-opening workflow.
const fakeModules = {
  "gpui-kit": "export const div = null;",
  "gpui-base": `export const v_flex = null, h_flex = null, Input = null, Textarea = null;
    export const InputState = {new: () => ({})}, TextareaState = InputState;`,
  herdr: 'export const appHome = () => "/app", writeTextFile = null, notify = () => {};',
};
const hook = registerHooks({ resolve(specifier, context, next) {
  if (!Object.hasOwn(fakeModules, specifier)) return next(specifier, context);
  return { url: `data:text/javascript,${encodeURIComponent(fakeModules[specifier])}`, shortCircuit: true };
} });
const { Discussion } = await import("../mod/discussion.js");
hook.deregister();
const cx = { async sleep() {} };

function fixture(initialPanes = [], tabs = [{ id: "review", active: true }]) {
  const calls = [];
  const view = { tabId: "review" };
  const current = { id: "pr-child", tabs };
  let paneList = initialPanes;
  const discussion = new Discussion(view, {
    active: () => current,
    panes: () => paneList,
    async app(name, args) {
      calls.push([name, args]);
      if (name === "terminal.keep") {
        paneList = [...paneList, { pane: "hub-pane", tab: "new-tab", terminal: args.terminal }];
        return { pane: "hub-pane" };
      }
      return { ok: true };
    },
  });
  return { discussion, calls, current };
}

test("the hub is kept as a named tab using the pane id returned by Herdr", async () => {
  const { discussion, calls } = fixture();
  await discussion.showTerminal("hub", cx, "pr-child", true);
  assert.deepEqual(calls, [
    ["terminal.keep", { terminal: "hub", place: "tab" }],
    ["tab.rename", { id: "new-tab", name: "PR discussion" }],
  ]);
});

test("reopen the existing local hub or peek at a hub hosted by another pinned revision", async () => {
  const { discussion, calls } = fixture([{ pane: "existing-pane", tab: "existing-tab", terminal: "hub" }],
    [{ id: "review", active: true }, { id: "existing-tab", active: false }]);
  await discussion.showTerminal("hub", cx, "pr-child", true);
  assert.deepEqual(calls, [
    ["tab.select", { id: "existing-tab" }],
    ["pane.focus", { pane: "existing-pane" }],
  ]);
  const foreign = fixture([{ pane: "foreign-pane", tab: "foreign-tab", terminal: "hub" }]);
  await foreign.discussion.showTerminal("hub", cx, "pr-child", true);
  assert.deepEqual(foreign.calls, [["terminal.peek", { terminal: "hub" }]]);
});

test("a live discussion with stale tools or a different checkout requires reopening", async () => {
  const view = { tabId: "review", sid: "new", session: { worktree: "/worktrees/new" } };
  const labels = { "pr-discussion.chat": "hub", "pr-discussion.worktree": "/worktrees/old", "pr-discussion.tools": "4", "pr-discussion.session": "new" };
  const discussion = new Discussion(view, {
    paths: {}, async command(_program, [action]) {
      if (action === "ls") return { terminals: [{ name: "hub", state: "live", address: "t1" }] };
      return { labels };
    },
  });
  assert.equal((await discussion.ensure("hub", "hub", "pr-child", null, null)).needsRestart, true);
  labels["pr-discussion.worktree"] = "/worktrees/new";
  assert.equal((await discussion.ensure("hub", "hub", "pr-child", null, null)).needsRestart, false);
  labels["pr-discussion.session"] = "old";
  assert.equal((await discussion.ensure("hub", "hub", "pr-child", null, null)).needsRestart, true);
  labels["pr-discussion.session"] = "new";
  delete labels["pr-discussion.tools"];
  assert.equal((await discussion.ensure("hub", "hub", "pr-child", null, null)).needsRestart, true);
});

test("parallel threads stay in peeks, and no UI is opened after switching away", async () => {
  const { discussion, calls, current } = fixture();
  await discussion.showTerminal("thread", cx, "pr-child", false);
  assert.deepEqual(calls, [["terminal.peek", { terminal: "thread" }]]);
  current.id = "another-space";
  await discussion.showTerminal("hub", cx, "pr-child", true);
  assert.equal(calls.length, 1);
});
