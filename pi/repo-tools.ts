import { execFile } from "node:child_process";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type, type TProperties } from "typebox";

const readTools = ["pr_list_files", "pr_search", "pr_read_file", "pr_git_inspect"];
const writeTools = ["pr_edit_file", "pr_create_file", "pr_delete_file", "pr_git_worktree"];
const gitRefChanges = ["fetch", "rebase", "rebase-continue", "rebase-abort", "rebase-skip", "merge", "merge-continue", "merge-abort",
  "cherry-pick", "cherry-pick-continue", "cherry-pick-abort", "commit", "create-branch", "move-branch", "push"];
const gitActions = ["stage", "unstage", ...gitRefChanges];
const object = <T extends TProperties>(properties: T) => Type.Object(properties, { additionalProperties: false });

interface RepoConfig {
  python: string;
  helper: string;
  scope: { kind: "pinned" | "worktree"; root: string; writable: boolean; head?: string; repo?: string; source_branch?: string };
}

function loadConfig(): RepoConfig {
  const raw = process.env.HERDR_PR_REPO_SCOPE;
  try {
    const cfg = raw ? JSON.parse(raw) as Partial<RepoConfig> : null;
    if (cfg?.python && cfg.helper && cfg.scope?.root && ["pinned", "worktree"].includes(cfg.scope.kind)) return cfg as RepoConfig;
  } catch { /* Fail closed on malformed host data. */ }
  throw new Error("PR repository scope is missing or invalid.");
}

export default function repoTools(pi: ExtensionAPI) {
  const config = loadConfig();
  const live = config.scope.kind === "worktree";
  const writable = live && config.scope.writable === true;
  const source = live ? "the live worktree" : "the pinned, tracked Git tree (head by default; base is optional)";
  let pending: string | null = null;
  let editing = false;

  function run(action: string, args: Record<string, unknown>, signal?: AbortSignal, authorized = false): Promise<string> {
    return new Promise((resolve, reject) => {
      const request = JSON.stringify({ action, args, authorized });
      if (request.length >= 100_000) { reject(new Error("Tool request too large; split this change.")); return; }
      const timeout = action === "git" ? 70_000 : action === "git-inspect" ? 25_000 : 12_000;
      const child = execFile(config.python, [config.helper], { signal, timeout, maxBuffer: 128_000, env: process.env }, (err, stdout) => {
        if (err) { reject(new Error("The repository operation failed or timed out.")); return; }
        try {
          const parsed = JSON.parse(stdout);
          if (parsed.error) { reject(new Error(parsed.error)); return; }
          resolve(JSON.stringify(parsed));
        } catch { reject(new Error("The repository helper returned invalid data.")); }
      });
      child.stdin?.on("error", () => {});
      child.stdin?.end(request);
    });
  }

  const revision = live ? {} : { revision: Type.Optional(Type.Unsafe<string>({ type: "string", enum: ["head", "base"] })) };
  const prefix = Type.Optional(Type.String({ description: "Repository-relative directory, e.g. packages/ui" }));
  const path = Type.String({ description: "Repository-relative file path" });
  const sha256 = Type.String({ description: "The sha256 returned by pr_read_file for the current file contents" });
  const result = (text: string) => ({ content: [{ type: "text" as const, text }], details: undefined });
  pi.registerTool({
    name: readTools[0], label: "List PR files in repository",
    description: `List files anywhere in ${source}, including files outside the diff. Use offset to read further pages.`,
    parameters: object({ ...revision, prefix, contains: Type.Optional(Type.String()), offset: Type.Optional(Type.Integer({ minimum: 0 })) }),
    async execute(_id, args, signal) { return result(await run("list", args, signal)); },
  });
  pi.registerTool({
    name: readTools[1], label: "Search PR repository",
    description: `Find a literal identifier, import, or other text in ${source}. Narrow by directory if limited.`,
    parameters: object({ ...revision, prefix, query: Type.String() }),
    async execute(_id, args, signal) { return result(await run("search", args, signal)); },
  });
  pi.registerTool({
    name: readTools[2], label: "Read PR repository file",
    description: `Read a text file from ${source}. Follow imports/callers/tests outside the diff. Use nextLine to page through a file.`,
    parameters: object({ ...revision, path, start: Type.Optional(Type.Integer({ minimum: 1 })) }),
    async execute(_id, args, signal) { return result(await run("read", args, signal)); },
  });
  pi.registerTool({
    name: readTools[3], label: "Inspect Git history and changes",
    description: live
      ? "Read-only Git, available in normal discussion. Use log or show for history on any already available local or remote-tracking ref, refs to discover branch names, status or diff for local changes. Log can filter by paths or commit message or show commits not in against. For a committed diff supply target and against; for worktree diffs omit both. No fetch, checkout, or other writes."
      : "Read-only Git history for the selected pinned revision (head by default; base is optional). Log lists commits and can filter by paths or commit message. Show inspects a commit in that history and shows a patch only for exact paths you list. No live branch or worktree state.",
    parameters: object({
      operation: Type.Unsafe<string>({ type: "string", enum: live ? ["status", "log", "refs", "diff", "show"] : ["log", "show"] }),
      ...revision,
      target: Type.Optional(Type.String({ description: live ? "A local or remote-tracking ref or commit ID; defaults to HEAD" : "A commit ID reachable from the selected pin; defaults to the pin" })),
      against: Type.Optional(Type.String({ description: "For log, exclude commits reachable from this ref. For a committed diff, compare against this ref or commit." })),
      paths: Type.Optional(Type.Array(path, { minItems: 1, maxItems: 40 })),
      staged: Type.Optional(Type.Boolean({ description: "For a worktree diff, show the index instead of unstaged changes" })),
      query: Type.Optional(Type.String({ description: "Literal case-insensitive match for log messages or ref names" })),
      offset: Type.Optional(Type.Integer({ minimum: 0, maximum: 100_000, description: "For log or refs, use nextOffset for another page" })),
      limit: Type.Optional(Type.Integer({ minimum: 1, maximum: 60 })),
    }),
    async execute(_id, args, signal) { return result(await run("git-inspect", args, signal)); },
  });
  pi.on("session_start", () => { pi.setActiveTools(readTools); });
  pi.on("tool_call", (event) => {
    if (!readTools.includes(event.toolName) && !(editing && writeTools.includes(event.toolName))) {
      return { block: true, reason: "This tool is not authorized in the current PR turn." };
    }
  });
  if (!writable) return;

  function checkEditing() {
    if (!editing) throw new Error("The worktree is read-only. Only the reviewer can authorize an edit turn with /edit-worktree.");
  }
  pi.registerTool({
    name: writeTools[0], label: "Edit worktree file", defaultActive: false, executionMode: "sequential",
    description: "Replace one uniquely matching exact text span in a live file. Read it first, and use its sha256 to avoid overwriting newer edits.",
    parameters: object({ path, sha256, oldText: Type.String(), newText: Type.String() }),
    async execute(_id, args, signal) { checkEditing(); return result(await run("edit", args, signal, true)); },
  });
  pi.registerTool({
    name: writeTools[1], label: "Create worktree file", defaultActive: false, executionMode: "sequential",
    description: "Create a text file in the live worktree. Refuses to overwrite any existing path.",
    parameters: object({ path, content: Type.String() }),
    async execute(_id, args, signal) { checkEditing(); return result(await run("create", args, signal, true)); },
  });
  pi.registerTool({
    name: writeTools[2], label: "Delete worktree file", defaultActive: false, executionMode: "sequential",
    description: "Delete a text file in the live worktree only if explicitly requested. Read it first and use its sha256. Never removes a directory.",
    parameters: object({ path, sha256 }),
    async execute(_id, args, signal, _update, ctx) {
      checkEditing();
      if (ctx.mode !== "tui" || !await ctx.ui.confirm("Delete worktree file?", args.path)) {
        throw new Error("The reviewer did not confirm the deletion.");
      }
      checkEditing();
      return result(await run("delete", args, signal, true));
    },
  });

  pi.registerTool({
    name: writeTools[3], label: "Git in PR worktree", defaultActive: false, executionMode: "sequential",
    description: "Run an allowlisted Git operation in this worktree only. Inspect status and refs with pr_git_inspect first. Rebase target is the upstream; onto is optional. Merge or cherry-pick takes one target. For conflicts, edit and stage exact paths, then use the continue action. Commit requires exactly the staged paths. Move-branch only updates the checked-out branch. Fetch only updates origin tracking refs. Push requires an explicit user request, expectedHead from status, and a separate confirmation; it only targets this PR's source on Bitbucket and leases the pinned remote commit. For a requested force-push after rebase, pass forceWithLease: true. Never widen a rejected lease. No arbitrary flags, shell, or edits to review pins.",
    parameters: object({
      operation: Type.Unsafe<string>({ type: "string", enum: gitActions }),
      target: Type.Optional(Type.String({ description: "Local ref (e.g. origin/develop) or commit ID" })),
      onto: Type.Optional(Type.String({ description: "For rebase only: replay commits onto this ref" })),
      paths: Type.Optional(Type.Array(path, { minItems: 1, maxItems: 40 })),
      message: Type.Optional(Type.String({ description: "The commit message for commit" })),
      branch: Type.Optional(Type.String({ description: "The new branch name for create-branch" })),
      expectedHead: Type.Optional(Type.String({ pattern: "^(?:[0-9a-f]{40}|[0-9a-f]{64})$", description: "The current full HEAD from status, required for move-branch and push" })),
      forceWithLease: Type.Optional(Type.Boolean({ description: "For push only: explicitly allow non-fast-forward if the PR source is still at the pinned commit. Default false." })),
    }),
    async execute(_id, args, signal, _update, ctx) {
      checkEditing();
      if (gitRefChanges.includes(args.operation)) {
        const push = args.operation === "push";
        const title = push ? (args.forceWithLease ? "Force-push PR branch with lease?" : "Push PR branch?") : `Allow Git ${args.operation}?`;
        const details = push
          ? `${config.scope.repo} · origin/${config.scope.source_branch ?? "(source branch unknown)"}\n\nExpected remote commit (pinned review): ${config.scope.head ?? "unknown"}\nPush this local commit: ${args.expectedHead ?? "unknown"}`
          : `${config.scope.root}\n\n${JSON.stringify(args, null, 2).slice(0, 3000)}`;
        if (ctx.mode !== "tui" || !await ctx.ui.confirm(title, details)) {
          throw new Error("The reviewer did not confirm the Git operation.");
        }
        checkEditing();
      }
      return result(await run("git", args, signal, true));
    },
  });

  pi.registerCommand("edit-worktree", {
    description: "Authorize one turn of file edits and Git operations: /edit-worktree <what to change>",
    handler: async (args, ctx) => {
      if (ctx.mode !== "tui") return;
      if (!args.trim() || !ctx.isIdle() || ctx.hasPendingMessages() || editing || pending) {
        ctx.ui.notify("Wait for the hub to finish, then use /edit-worktree <what to change>.", "warning");
        return;
      }
      if (!await ctx.ui.confirm("Allow worktree edits for this turn?", `Only this request can edit files or use scoped Git actions in ${config.scope.root}.\n\n${args.trim()}`)) return;
      if (!ctx.isIdle() || ctx.hasPendingMessages() || editing || pending) return;
      pending = `Explicit worktree edit request (only this turn):\n${args.trim()}`;
      pi.sendUserMessage(pending);
    },
  });
  pi.on("input", (event, ctx) => {
    if ((editing || pending) && !(event.source === "extension" && event.text === pending)) {
      ctx.ui.notify("Wait for the authorized edit turn to finish before sending another prompt.", "warning");
      return { action: "handled" };
    }
  });
  pi.on("before_agent_start", (event, ctx) => {
    editing = pending !== null && event.messageType === "user" && event.prompt === pending;
    pending = null;
    pi.setActiveTools(editing ? [...readTools, ...writeTools] : readTools);
    if (editing) ctx.ui.setStatus("pr-worktree", "Worktree edits authorized for this turn");
  });
  pi.on("agent_end", (_event, ctx) => {
    if (!editing) return;
    editing = false;
    pi.setActiveTools(readTools);
    ctx.ui.setStatus("pr-worktree", undefined);
  });
}
