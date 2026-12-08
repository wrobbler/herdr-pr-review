import base64
import io
import re
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import install
import review_ai
import review_editor


def layout(old=False, panel_visible=False):
    lists: list[dict] = [{"id": "spaces", "content": {"mod": "spaces"}}, {"id": "agents"}]
    if old:
        lists.append({"id": install.PANEL, "content": {"mod": install.MOD}})
    return {"id": "root", "children": [
        {"id": "sidebar", "size": {"px": 300 if old else 268}, "children": [{"id": "sidebar-lists", "children": lists}]},
        {"id": "work", "children": [{"id": "tabs", "content": {"mod": "tabs"}},
                                   {"id": "panel", "hidden": not panel_visible, "children": [
                                       {"id": "panel-body", "active": "changes", "children": [{"id": "files"}, {"id": "changes"}]}
                                   ]}]},
    ]}


class WorkspaceTests(unittest.TestCase):
    def test_move_left_list_to_native_right_stack_without_duplicates(self):
        tree = install.place_pr_panel(layout(old=True))
        self.assertEqual(install.find_node(tree, "sidebar-lists"), {"id": "sidebar-lists", "children": [
            {"id": "spaces", "content": {"mod": install.SPACES_MOD}}, {"id": "agents"},
        ]})
        self.assertEqual(install.find_node(tree, "tabs"), {"id": "tabs", "content": {"mod": install.TABS_MOD}})
        panel = install.find_node(tree, "panel")
        self.assertIsNotNone(panel)
        if panel:
            self.assertFalse(panel["hidden"])
            self.assertEqual(panel["children"][0]["active"], install.PANEL)
        install.place_pr_panel(tree)
        stack = install.find_node(tree, "panel-body")
        self.assertIsNotNone(stack)
        if stack:
            self.assertEqual([x["id"] for x in stack["children"]], ["files", "changes", install.PANEL])

    def test_migration_preserves_open_changes_panel(self):
        tree = install.place_pr_panel(layout(old=True, panel_visible=True))
        stack = install.find_node(tree, "panel-body")
        self.assertIsNotNone(stack)
        if stack:
            self.assertEqual(stack["active"], "changes")

    def test_tab_clone_uses_same_panel_switcher_without_replacing_files_or_changes(self):
        source = '''    const enabled = shared("workspace.panels") ?? ["files", "changes"];
      .when(enabled.includes("changes"), el => el.child(panelButton("changes", "Changes", "mods/changes/changes.svg")))'''
        script = install.extend_tabs(source)
        self.assertIn('find(body, "bitbucket-prs")', script)
        self.assertIn('panelButton("changes", "Changes"', script)
        self.assertIn('panelButton("bitbucket-prs", "Pull requests"', script)
        with self.assertRaisesRegex(ValueError, "changed its tab bar"):
            install.extend_tabs("an unsupported version")

    def test_spaces_clone_uses_explicit_parent_ordering_without_losing_native_moves(self):
        source = '''    const mains = new Set(list.filter((r) => r.g && !r.g.linked).map((r) => r.g.repo));
    const out = [];
    // Simulate the batch so later indexes include earlier moves.
    run("space.move", {id, index});
    .when(Boolean(tree), el => el.pl(22).child(icon))'''
        script = install.extend_spaces(source)
        self.assertIn('orderReviewSpaces(list, shared(SPACE_KEY))', script)
        self.assertIn('run("space.move", {id, index})', script)
        self.assertNotIn('const mains', script)
        with self.assertRaisesRegex(ValueError, "changed its Spaces list"):
            install.extend_spaces("an unsupported version")

    def test_guide_documents_neovim_commands_and_their_shortcuts(self):
        guide = (install.HERE / "docs" / "pr-panel.md").read_text(encoding="utf-8")
        nvim = install.HERE / "nvim"
        lua = "\n".join((nvim / file).read_text() for file in ("review.lua", "annotations.lua"))
        commands = set(re.findall(r'nvim_create_user_command\("(PR\w+)"', lua))
        self.assertTrue(commands)
        self.assertEqual(set(re.findall(r'`:(PR\w+)`', guide)), commands)
        for shortcut, command in re.findall(r'vim\.keymap\.set\("n", "(<leader>\w+)", "<Cmd>(PR\w+)<CR>"', lua):
            self.assertIn(f"`:{command}` · `{shortcut}`", guide)

    def test_editor_readiness_waits_for_the_pinned_session_not_just_any_socket(self):
        editor = Path("/private/fixture.sock")
        statuses = [review_editor.EditorError("socket not created"), (0, "different-review"), (0, "correct-review")]
        with patch.object(review_editor, "remote_expr", side_effect=statuses) as rpc, patch.object(review_editor.time, "sleep"):
            self.assertEqual(review_editor.wait_ready("nvim", editor, "correct-review", timeout=0.25), {"ready": True})
            self.assertEqual(rpc.call_count, 3)
            self.assertEqual(rpc.call_args.args[2], "v:lua.HerdrReviewReady()")
        with (patch.object(review_editor, "remote_expr", return_value=(0, "wrong-review")),
              self.assertRaisesRegex(review_editor.EditorError, "did not finish opening")):
            review_editor.wait_ready("nvim", editor, "correct-review", timeout=0.01)

    def test_herdr_status_is_a_7501_report_not_shell_text(self):
        frame = io.StringIO()
        with redirect_stdout(frame):
            review_ai.agent_status("working", "AI review #42", "Preparing diff…")
        self.assertTrue(frame.getvalue().startswith("\x1b]7501;"))
        raw, text = frame.getvalue().split("\x1b\\", 1)
        fields = dict(item.split("=", 1) for item in raw.split(";", 1)[1].split(":"))
        self.assertEqual(fields["state"], "working")
        self.assertEqual(fields["app"], "pi")
        self.assertEqual(base64.b64decode(fields["title"]).decode(), "AI review #42")
        self.assertEqual(base64.b64decode(fields["msg"]).decode(), "Preparing diff…")
        self.assertEqual(text, "Preparing diff…\n")


if __name__ == "__main__":
    unittest.main()
