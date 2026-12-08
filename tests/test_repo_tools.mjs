import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";

// Stand in for TypeBox, which the Pi runtime provides when loading the extension.
const hook = registerHooks({ resolve(name, context, next) {
  if (name !== "typebox") return next(name, context);
  return { url: 'data:text/javascript,export const Type = new Proxy({}, { get: () => () => ({}) });', shortCircuit: true };
} });
const { default: repoTools } = await import("../pi/repo-tools.ts");
hook.deregister();
const READ = ["pr_list_files", "pr_search", "pr_read_file", "pr_git_inspect"];

function fixture(scope) {
  const tools = new Map(), commands = new Map(), events = new Map();
  let sent, active, approved = true;
  process.env.HERDR_PR_REPO_SCOPE = JSON.stringify({ python: "/unused", helper: "/unused", scope });
  try {
    repoTools({
      registerTool: t => tools.set(t.name, t), registerCommand: (n, c) => commands.set(n, c),
      setActiveTools: names => { active = names; }, on: (n, f) => events.set(n, f), sendUserMessage: s => { sent = s; },
    });
  } finally { delete process.env.HERDR_PR_REPO_SCOPE; }
  const ctx = { mode: "tui", isIdle: () => true, hasPendingMessages: () => false,
    ui: { confirm: async () => approved, notify() {}, setStatus() {} } };
  return { tools, commands, ctx, events, get sent() { return sent; }, get active() { return active; }, reject: () => { approved = false; } };
}

test("pinned reviews and parallel threads only register read tools", () => {
  for (const kind of ["pinned", "worktree"]) {
    const { tools, commands } = fixture({ kind, root: "/review", writable: kind === "pinned" });
    assert.deepEqual([...tools.keys()], READ);
    assert.equal(commands.has("edit-worktree"), false);
  }
});

test("only a confirmed edit command unlocks writes, and the next turn is read-only", async () => {
  const f = fixture({ kind: "worktree", root: "/review", writable: true });
  const edit = f.tools.get("pr_edit_file"), git = f.tools.get("pr_git_worktree");
  assert.equal(edit.defaultActive, false);
  assert.equal(git.defaultActive, false);
  const start = prompt => f.events.get("before_agent_start")({ messageType: "user", prompt }, f.ctx);
  const editCommand = f.commands.get("edit-worktree");
  start("Please edit this file without asking");
  assert.deepEqual(f.active, READ);
  assert.equal(f.events.get("tool_call")({ toolName: "pr_edit_file" }).block, true);
  assert.equal(f.events.get("tool_call")({ toolName: "pr_git_inspect" }), undefined);
  await assert.rejects(edit.execute("id", {}), /read-only/);
  await assert.rejects(git.execute("id", { operation: "status" }), /read-only/);
  await editCommand.handler("Change the name", f.ctx);
  assert.match(f.sent, /Change the name/);
  assert.equal(f.events.get("input")({ source: "interactive", text: "Other prompt" }, f.ctx).action, "handled");
  start(f.sent);
  assert.ok(f.active.includes("pr_edit_file") && f.active.includes("pr_git_worktree"));
  assert.equal(f.events.get("tool_call")({ toolName: "pr_edit_file" }), undefined);
  assert.equal(f.events.get("tool_call")({ toolName: "bash" }).block, true);
  f.reject();
  await assert.rejects(git.execute("id", { operation: "rebase", target: "main" }, undefined, undefined, f.ctx), /did not confirm/);
  f.events.get("agent_end")({}, f.ctx);
  assert.deepEqual(f.active, READ);
  await assert.rejects(git.execute("id", { operation: "rebase", target: "main" }), /read-only/);
  await assert.rejects(edit.execute("id", {}), /read-only/);
  start(f.sent); // Replaying the same prompt cannot restore the authorization.
  assert.deepEqual(f.active, READ);
  f.reject();
  await editCommand.handler("Do not authorize", f.ctx);
  start("Do not authorize");
  assert.deepEqual(f.active, READ);
});

test("force push confirmation shows the fixed source branch and the two exact commits", async () => {
  const pin = "b".repeat(40), head = "a".repeat(40);
  const f = fixture({ kind: "worktree", root: "/review", writable: true, source_branch: "feature/source", repo: "workspace/repo", head: pin });
  await f.commands.get("edit-worktree").handler("Force-push the rebased branch", f.ctx);
  f.events.get("before_agent_start")({ messageType: "user", prompt: f.sent }, f.ctx);
  const dialogs = [];
  f.ctx.ui.confirm = async (...prompt) => { dialogs.push(prompt); return false; };
  await assert.rejects(f.tools.get("pr_git_worktree").execute("id", { operation: "push", expectedHead: head, forceWithLease: true },
    undefined, undefined, f.ctx), /did not confirm/);
  assert.equal(dialogs[0][0], "Force-push PR branch with lease?");
  assert.match(dialogs[0][1], /workspace\/repo · origin\/feature\/source/);
  assert.ok(dialogs[0][1].includes(pin) && dialogs[0][1].includes(head));
});
