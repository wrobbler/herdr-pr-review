"""Install the mod and create a personal layout. Does not modify the shipped layout."""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from review import HERE, STATE

MOD = "bitbucket-review"
TABS_MOD = "bitbucket-review-tabs"
SPACES_MOD = "bitbucket-review-spaces"
PANEL = "bitbucket-prs"
LAYOUT = "pr-review"
APP_HOME = Path(os.environ.get("HERDR_APP_HOME", Path.home() / ".config/herdr-app"))
MARKER = ".herdr-bitbucket-review"


def find_node(tree, label):
    if tree.get("id") == label:
        return tree
    for child in tree.get("children", []):
        found = find_node(child, label)
        if found is not None:
            return found
    return None


def place_pr_panel(tree):
    sidebar = find_node(tree, "sidebar")
    left = find_node(tree, "sidebar-lists")
    tabs = find_node(tree, "tabs")
    panel = find_node(tree, "panel")
    stack = find_node(tree, "panel-body")
    if sidebar is None or left is None or tabs is None or panel is None or stack is None:
        raise ValueError("The review layout does not have the standard Herdr panels.")
    if tabs["content"]["mod"] not in {"tabs", TABS_MOD}:
        raise ValueError("The review layout has a custom tab bar. Refusing to replace it.")
    tabs["content"]["mod"] = TABS_MOD
    spaces = find_node(left, "spaces")
    if spaces is not None:
        if spaces["content"]["mod"] not in {"spaces", SPACES_MOD}:
            raise ValueError("The review layout has a custom spaces list. Refusing to replace it.")
        spaces["content"]["mod"] = SPACES_MOD
    migrated = any(child.get("id") == PANEL for child in left["children"])
    left["children"] = [child for child in left["children"] if child.get("id") != PANEL]
    if migrated and sidebar.get("size") == {"px": 300}:
        sidebar["size"] = {"px": 268}
    if not any(child.get("id") == PANEL for child in stack["children"]):
        stack["children"].append({"id": PANEL, "type": "block", "content": {"mod": MOD}})
        if migrated and panel.get("hidden"):
            panel["hidden"] = False
            stack["active"] = PANEL
    return tree


def extend_tabs(source):
    # Clone the installed tab bar so Files/Changes and its per-space panel behavior stay native.
    enabled = '    const enabled = shared("workspace.panels") ?? ["files", "changes"];'
    next_button = '      .when(enabled.includes("changes"), el => el.child(panelButton("changes", "Changes", "mods/changes/changes.svg")))'
    if source.count(enabled) != 1 or source.count(next_button) != 1:
        raise ValueError("This Herdr version changed its tab bar. The Pull requests toggle could not be installed safely.")
    return source.replace(enabled, '''    const builtIn = shared("workspace.panels") ?? ["files", "changes"];
    const enabled = [...builtIn, ...(find(body, "bitbucket-prs") ? ["bitbucket-prs"] : [])];''').replace(
        next_button, next_button + '\n      .when(enabled.includes("bitbucket-prs"), el => el.child(panelButton("bitbucket-prs", "Pull requests", "mods/bitbucket-review/pull-request.svg")))')


def extend_spaces(source):
    start = '    const mains = new Set(list.filter((r) => r.g && !r.g.linked).map((r) => r.g.repo));'
    end = '    // Simulate the batch so later indexes include earlier moves.'
    indent = '.when(Boolean(tree), el => el.pl(22).child('
    if any(source.count(marker) != 1 for marker in (start, end, indent)):
        raise ValueError("This Herdr version changed its Spaces list. The PR worktree grouping could not be installed safely.")
    return ('import { orderReviewSpaces, SPACE_KEY } from "./review-spaces.js";\n' + source[:source.index(start)]
            + '    const out = orderReviewSpaces(list, shared(SPACE_KEY));\n' + source[source.index(end):]).replace(
                indent, '.when(Boolean(tree), el => el.pl(22 * Math.min(tree, 2)).child(')


def write_changed(file, content):
    if file.exists() and file.read_text() == content:
        return
    with tempfile.NamedTemporaryFile(mode="w", dir=file.parent, prefix=".pr-review-", delete=False) as tmp:
        tmp.write(content)
    os.replace(tmp.name, file)


def install():
    app = shutil.which("herdr-app")
    nvim = shutil.which("nvim")
    if not app or not nvim:
        raise ValueError("Both herdr-app and nvim must be installed and on PATH.")
    mod = APP_HOME / "mods" / MOD
    layout = APP_HOME / "layouts" / f"{LAYOUT}.json"
    main = APP_HOME / "layouts" / "main.json"
    tabs_mod = APP_HOME / "mods" / TABS_MOD
    spaces_mod = APP_HOME / "mods" / SPACES_MOD
    builtin_tabs = APP_HOME / "mods" / "tabs" / "main.js"
    builtin_spaces = APP_HOME / "mods" / "spaces" / "main.js"
    for owned in (mod, tabs_mod, spaces_mod):
        if owned.exists() and not (owned / MARKER).is_file():
            raise ValueError(f"Won't overwrite unrelated mod: {owned}")
    source = layout if layout.exists() else main
    try:
        tree = place_pr_panel(json.loads(source.read_text()))
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid source layout: {source}") from e
    script = extend_tabs(builtin_tabs.read_text())
    spaces_script = extend_spaces(builtin_spaces.read_text())
    for owned in (mod, tabs_mod, spaces_mod):
        owned.mkdir(exist_ok=True)
        (owned / MARKER).touch()
    write_changed(tabs_mod / "main.js", script)
    write_changed(tabs_mod / "mod.json", '{"place":"none"}\n')
    write_changed(spaces_mod / "main.js", spaces_script)
    write_changed(spaces_mod / "mod.json", '{"place":"none","title":"Spaces"}\n')
    write_changed(spaces_mod / "review-spaces.js", (HERE / "mod" / "review-spaces.js").read_text())
    guide = (HERE / "docs" / "pr-panel.md").read_text(encoding="utf-8")
    write_changed(mod / "guide.js", f"export const guide = {json.dumps(guide)};\n")
    for file in ("mod.json", "discussion.js", "main.js", "pull-request.svg", "review-spaces.js"):
        write_changed(mod / file, (HERE / "mod" / file).read_text())
    node = shutil.which("node")
    settings = {"app": app, "python": sys.executable, "nvim": nvim, "helper": str(HERE / "review.py"),
                "pnpm": shutil.which("pnpm"), "nodeBin": str(Path(node).absolute().parent) if node else None,
                "pi": shutil.which("pi"), "hc": shutil.which("hc"), "worktrees": str((STATE / "worktrees").absolute())}
    write_changed(mod / "paths.js", f"export const paths = {json.dumps(settings)};\n")
    write_changed(layout, json.dumps(tree, indent=2) + "\n")
    print(f"Installed {mod}\nLayout: {layout}\nActivate: herdr-app do layout.switch --name {LAYOUT}")


if __name__ == "__main__":
    try:
        install()
    except (OSError, ValueError, StopIteration, KeyError) as e:
        sys.exit(f"Could not install: {e}")
