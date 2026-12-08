import { div } from "gpui-kit";
import { v_flex, h_flex, Input, InputState, Textarea, TextareaState } from "gpui-base";
import { appHome, notify, writeTextFile } from "herdr";

const TOOLS_VERSION = "4";

export class Discussion {
  constructor(view, api) {
    this.view = view;
    this.api = api;
    this.data = null;
    this.title = InputState.new({ placeholder: "Thread title (optional)" });
    this.takeaway = TextareaState.new({ rows: 4, placeholder: "Takeaway for the PR hub" });
  }

  activateLine(cx) {
    const { paths, helper, active } = this.api;
    if (!paths.pi || !paths.hc || !this.view.endpoint || this.loadingLine
      || !active()?.tabs.some(tab => tab.active && tab.id === this.view.tabId)) return;
    this.loadingLine = true;
    this.visible = true;
    this.view.aiConfirm = false;
    this.error = null;
    this.needsEditor = false;
    cx.spawn(async cx => {
      try {
        this.anchor = await helper(["review-cursor", this.view.sid, paths.nvim, "--endpoint", this.view.endpoint]);
        this.title.set_value("");
        this.choosing = true;
      } catch (e) {
        this.error = String(e.message || e);
        this.needsEditor = /updated Neovim|not listening|Could not connect/.test(this.error);
      } finally {
        this.loadingLine = false;
        cx.notify();
      }
    });
    cx.notify();
  }

  pointArgs(anchor = null) {
    return anchor ? ["--file", anchor.number, "--side", anchor.side, "--line", anchor.line] : [];
  }

  async withText(text, callback) {
    const { helper } = this.api;
    const ticket = await helper(["stage-edit"]);
    try {
      await writeTextFile(ticket.path, text, "");
      return await callback(ticket.key);
    } finally {
      await helper(["clear-edit", ticket.key]).catch(() => {});
    }
  }

  async ensure(name, thread, space, parent, anchor, commentArgs = []) {
    const { command, paths } = this.api;
    const checkout = this.view.session.worktree;
    const list = await command(paths.hc, ["ls", "--json"]);
    const live = list.terminals.find(row => row.name === name && row.state === "live");
    if (live) {
      const info = await command(paths.hc, ["get", live.address, "--json"]);
      if (info.labels?.["pr-discussion.chat"] !== name) throw new Error("This discussion name is already in use by another terminal.");
      const needsRestart = info.labels["pr-discussion.worktree"] !== checkout || info.labels["pr-discussion.tools"] !== TOOLS_VERSION
        || info.labels["pr-discussion.session"] !== this.view.sid;
      return { address: live.address, reused: true, needsRestart };
    }
    const placement = parent ? ["--parent", parent, "--no-notify"] :
      ["--no-parent", "--label", `herdr.space=${space}`, "--label", `herdr.tab=${this.view.tabId}`];
    const params = this.pointArgs(anchor).map(String);
    const launched = await command(paths.hc, ["run", "--bg", "--rm", "--json", "--name", name, "--label", `pr-discussion.chat=${name}`, ...placement,
      "--label", `pr-discussion.worktree=${checkout}`, "--label", `pr-discussion.tools=${TOOLS_VERSION}`,
      "--label", `pr-discussion.session=${this.view.sid}`,
      "--cwd", checkout, "--", paths.python, paths.helper, "launch-chat", this.view.sid, paths.pi, thread,
      "--app-home", appHome(), ...params, ...commentArgs]);
    return { address: launched.address, reused: false };
  }

  async showTerminal(address, cx, space, keepHub) {
    const { app, active, panes } = this.api;
    for (let i = 0; i < 10; i++) {
      const current = active();
      if (current?.id !== space || !current.tabs.some(t => t.active && t.id === this.view.tabId)) return;
      let opened;
      try {
        const attached = panes().find(p => p.terminal === address);
        if (attached && current.tabs.some(t => t.id === attached.tab)) {
          await app("tab.select", { id: attached.tab });
          await app("pane.focus", { pane: attached.pane });
          return;
        }
        if (keepHub && !attached) opened = await app("terminal.keep", { terminal: address, place: "tab" });
        else { await app("terminal.peek", { terminal: address }); return; }
      } catch (e) {
        if (i === 9) throw e;
        await cx.sleep(150);
        continue;
      }
      // terminal.keep returns a pane ID, not the ID of the new tab.
      for (let j = 0; j < 10; j++) {
        const tab = panes().find(p => p.pane === opened.pane)?.tab;
        if (tab) { await app("tab.rename", { id: tab, name: "PR discussion" }); return; }
        await cx.sleep(50);
      }
      throw new Error("PR hub opened, but its tab could not be named.");
    }
  }

  get ready() {
    const { paths } = this.api;
    return Boolean(this.view.session && this.data && paths.pi && paths.hc && !this.launching);
  }

  open(choice, cx, attachLine = false, shareNotes = false, comment = null) {
    const { active, command, helper, paths } = this.api;
    const space = active();
    if (!this.ready || !space?.tabs.some(tab => tab.active && tab.id === this.view.tabId)) return;
    const anchor = attachLine ? this.anchor : null;
    if (attachLine && !anchor) return;
    const newThread = choice === "new";
    const name = this.title.value().trim();
    this.error = null;
    this.launching = true;
    cx.spawn(async cx => {
      try {
        const commentArgs = comment ? ["--published-comment", String(comment.id), comment.fingerprint] : [];
        const hub = await this.ensure(this.data.hub, "hub", space.id, null, null, commentArgs);
        if (await this.checkCheckout(hub, space.id, cx)) return;
        let thread = choice;
        if (newThread) {
          const args = ["new-thread", this.view.sid, ...this.pointArgs(anchor)];
          thread = name ? await this.withText(name, key => helper([...args, "--title-ticket", key])) : await helper(args);
        }
        const chat = thread === "hub" ? hub : await this.ensure(thread.terminal_name, thread.id, space.id, hub.address, anchor);
        if (thread !== "hub" && await this.checkCheckout(chat, space.id, cx)) return;
        if ((anchor || shareNotes || comment) && chat.reused) {
          const payload = await helper(["discussion-context", this.view.sid, ...this.pointArgs(anchor), ...commentArgs]);
          await command(paths.hc, ["send", "--json", chat.address, payload.message], 45000);
          if (anchor) await helper(["record-context", this.view.sid, thread.id, ...this.pointArgs(anchor)]);
        }
        if (attachLine || newThread) { this.choosing = false; this.anchor = null; }
        this.comment = null;
        await this.showTerminal(chat.address, cx, space.id, thread === "hub");
      } catch (e) {
        this.visible = true;
        this.error = String(e.message || e);
      } finally {
        this.launching = false;
        this.view.refreshReview(cx);
        cx.notify();
      }
    });
    cx.notify();
  }

  async checkCheckout(chat, space, cx) {
    if (!chat.needsRestart) return false;
    this.error = "This discussion terminal is bound to another review revision or an older toolset. Exit Pi there and reopen it here to resume with the current review.";
    this.visible = true;
    notify({ title: "Reopen PR discussion for this worktree", body: this.error });
    await this.showTerminal(chat.address, cx, space, false);
    return true;
  }

  suggest(thread, cx) {
    if (this.suggesting || this.proposal) return;
    const { helper, paths } = this.api;
    this.error = null;
    this.suggesting = thread.id;
    cx.spawn(async cx => {
      try {
        const value = await helper(["suggest-note", this.view.sid, paths.pi, thread.id, "--app-home", appHome()], 460000);
        this.takeaway.set_value(value.note);
        this.proposal = { thread: thread.id, revision: value.revision };
      } catch (e) {
        this.error = String(e.message || e);
      } finally {
        this.suggesting = null;
        cx.notify();
      }
    });
    cx.notify();
  }

  approve(cx) {
    if (!this.proposal || this.approving) return;
    const proposal = this.proposal;
    const text = this.takeaway.value().trim();
    if (!text || Array.from(text).length > 2200) {
      this.error = "Enter a takeaway of 1–2,200 characters.";
      cx.notify();
      return;
    }
    this.error = null;
    this.approving = true;
    cx.spawn(async cx => {
      try {
        await this.withText(text, key => this.api.helper(["approve-note", this.view.sid, proposal.thread, proposal.revision, key]));
        this.proposal = null;
      } catch (e) {
        this.error = String(e.message || e);
      } finally {
        this.approving = false;
        this.view.refreshReview(cx);
        cx.notify();
      }
    });
    cx.notify();
  }

  toggleButton(t) {
    return this.api.button(t, "pr-chat-toggle", this.visible ? "Hide discussion" : "Discuss with AI…", cx => {
      this.visible = !this.visible;
      if (this.visible) this.view.aiConfirm = false;
      cx.notify();
    }, this.visible);
  }

  hubButton(t) {
    return this.api.button(t, "pr-hub", this.launching ? "Opening discussion…" : "Open PR hub",
      cx => this.open("hub", cx), false, this.ready).tooltip("Start or resume the private Pi discussion");
  }

  commentAction(t, comment) {
    const { button, subtitle } = this.api;
    if (!this.comment || this.comment.id !== comment.id) {
      return button(t, `discuss-comment-${comment.id}`, "Discuss with AI…", cx => { this.comment = comment; cx.notify(); }, false, this.ready);
    }
    const original = this.comment;
    const unchanged = original.fingerprint === comment.fingerprint;
    return v_flex().gap(4)
      .child(subtitle(t, unchanged ? "Share this published comment with the PR hub’s AI model?" : "Comment changed. Cancel and review it before sharing."))
      .child(h_flex().gap(5).flex_wrap()
        .child(button(t, `share-comment-${comment.id}`, "Share with PR hub", cx => this.open("hub", cx, false, false, original), true, this.ready && unchanged))
        .child(button(t, `cancel-discuss-${comment.id}`, "Cancel", cx => { this.comment = null; cx.notify(); }, false, !this.launching)));
  }

  actions(t) {
    const { button, subtitle, notice, paths } = this.api;
    const enabled = this.ready;
    const box = v_flex().p(7).gap(6).min_w(0).rounded(5).border_1().border_color(t.border);
    box.child(subtitle(t, "Ask for Git history, refs, or diffs directly in Pi. To allow a turn that edits files, fetches, or changes refs, type /edit-worktree followed by your request. Use the approved model."));
    box.child(subtitle(t, "For a line discussion, use Discuss this line… or :PRDiscuss from the pinned diff."));
    if (!paths.pi || !paths.hc) box.child(subtitle(t, "Install Pi and hc, then rerun the installer to enable AI chats."));
    if (this.error) box.child(notice(t, this.error));
    box.child(h_flex().gap(5).flex_wrap()
      .child(button(t, "pr-discuss-line", this.loadingLine ? "Reading line…" : "Discuss this line…", cx => this.activateLine(cx), false,
        enabled && Boolean(this.view.endpoint) && !this.loadingLine))
      .child(button(t, "pr-thread-create", "New thread…", cx => {
        this.anchor = null; this.title.set_value(""); this.choosing = true; cx.notify();
      }, false, enabled)));
    if (!this.view.endpoint || this.needsEditor) box.child(button(t, "pr-discuss-reopen", "Open updated Neovim editor", cx => this.view.reopenEditor(cx)));
    if (this.choosing) {
      box.child(subtitle(t, this.anchor ? `${this.anchor.path}:${this.anchor.line} · choose a thread or make a new one` : "Start a parallel thread without a line anchor."));
      box.child(div().h(28).px(6).rounded(5).bg(t.background).child(Input.new(this.title).h_full().text_size(11)));
      box.child(h_flex().gap(5).flex_wrap()
        .child(button(t, "pr-thread-start", "Start new thread", cx => this.open("new", cx, Boolean(this.anchor)), true, enabled))
        .child(button(t, "pr-thread-cancel", "Cancel", cx => { this.choosing = false; this.anchor = null; cx.notify(); })));
    }
    return box;
  }

  render(t) {
    const { button, subtitle } = this.api;
    const threads = this.data?.threads ?? [];
    const enabled = this.ready;
    const box = v_flex().p(7).gap(6).min_w(0).rounded(5).border_1().border_color(t.border)
      .child(div().font_semibold().child(`PR threads (${threads.length})`));
    if (!threads.length) box.child(subtitle(t, "No threads yet. Open the PR hub or start a thread above."));
    const notes = threads.filter(thread => thread.note);
    if (notes.length) box.child(h_flex().gap(5).flex_wrap()
      .child(button(t, "pr-copy-hub-notes", "Copy approved notes", cx => cx.write_to_clipboard(
        notes.map(thread => `${thread.title} (${(thread.note_head || thread.note_sid).slice(0, 7)}): ${thread.note}`).join("\n\n"))))
      .child(button(t, "pr-send-hub-notes", "Send notes to hub", cx => this.open("hub", cx, false, true), false, enabled)));
    for (const thread of threads) {
      const revision = (thread.active_head || thread.active_sid).slice(0, 7);
      const card = v_flex().id(`pr-chat-${thread.id}`).gap(5).p(7).bg(t.raised).rounded(5);
      card.child(div().font_semibold().child(thread.title));
      card.child(subtitle(t, `${revision} · ${thread.note ? "resolved" : "open"}${thread.path ? ` · ${thread.path}:${thread.line}` : ""}`));
      if (thread.note) card.child(subtitle(t, `Approved takeaway · ${(thread.note_head || thread.note_sid).slice(0, 7)}`))
        .child(div().child(thread.note));
      card.child(h_flex().gap(5).flex_wrap()
        .child(button(t, `pr-thread-open-${thread.id}`, "Open chat", cx => this.open(thread, cx), false, enabled))
        .when(this.choosing && Boolean(this.anchor), e => e.child(button(t, `pr-thread-line-${thread.id}`, "Send line to this thread",
          cx => this.open(thread, cx, true), true, enabled)))
        .child(button(t, `pr-thread-resolve-${thread.id}`, this.suggesting === thread.id ? "Suggesting…" : thread.note ? "Update takeaway…" : "Resolve: suggest takeaway…",
          cx => this.suggest(thread, cx), false, enabled && !this.suggesting && !this.proposal)
          .tooltip("Send recent messages from this thread to the model to propose a takeaway")));
      if (this.proposal?.thread === thread.id) {
        card.child(subtitle(t, "Proposed takeaway · edit it or approve it into the PR hub"))
          .child(div().h(105).px(5).py(3).bg(t.background).rounded(5).child(Textarea.new(this.takeaway).h_full().w_full().text_size(12)))
          .child(h_flex().gap(5).flex_wrap()
            .child(button(t, "pr-takeaway-approve", "Approve into hub", cx => this.approve(cx), true, !this.approving))
            .child(button(t, "pr-takeaway-cancel", "Discard suggestion", cx => { this.proposal = null; cx.notify(); }, false, !this.approving)));
      }
      box.child(card);
    }
    return box;
  }
}
