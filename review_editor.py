"""Private Neovim RPC endpoint scoped to one Herdr review editor."""

import hashlib
import json
import os
import re
import stat
import subprocess
import time


class EditorError(Exception):
    pass


def socket_path(state, session, token):
    if not re.fullmatch(r"[a-z0-9]{12,30}", token):
        raise EditorError("Invalid Neovim review endpoint.")
    directory = (state / "editor").absolute()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    status = directory.lstat()
    if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid() or status.st_mode & 0o077:
        raise EditorError("The review editor socket directory must be private.")
    name = hashlib.sha256(f"{session}/{token}".encode()).hexdigest()[:20]
    path = directory / f"{name}.sock"
    if len(os.fsencode(path)) >= 104:
        raise EditorError("The review state path is too long for a Neovim socket.")
    return path


def remote_expr(nvim, socket, expr, *, timeout: float = 15):
    try:
        if not stat.S_ISSOCK(socket.lstat().st_mode):
            raise EditorError("The Neovim review editor is not listening.")
        result = subprocess.run([nvim, "--server", str(socket), "--remote-expr", expr],
                                capture_output=True, timeout=timeout, text=True)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise EditorError("Could not connect to the Neovim review editor.") from e
    return result.returncode, (result.stdout + result.stderr).strip()


def open_file(nvim, socket, number, side, line, kind="none", comment_id=0):
    if (number < 1 or side not in {"auto", "old", "new"} or line < 0 or kind not in {"none", "draft", "remote"}
            or (kind != "none" and (comment_id < 1 or line < 1))):
        raise EditorError("Invalid review file location.")
    expr = (f"v:lua.HerdrReviewOpen({number}, '{side}', {line})" if kind == "none" else
            f"v:lua.HerdrReviewComment({number}, '{side}', {line}, '{kind}', {comment_id})")
    code, answer = remote_expr(nvim, socket, expr)
    if kind != "none" and ("HerdrReviewComment" in answer or "attempt to call a nil value" in answer):
        raise EditorError("The review editor needs to be reopened for comment navigation.")
    if code or answer != "1":
        raise EditorError("Neovim could not open this pinned diff. Check that the review editor is still running.")
    return {"opened": True}


def wait_ready(nvim, socket, session, timeout: float = 20):
    deadline = time.monotonic() + timeout
    while (left := deadline - time.monotonic()) > 0:
        try:
            code, answer = remote_expr(nvim, socket, "v:lua.HerdrReviewReady()", timeout=min(0.8, left))
            if code == 0 and answer == session:
                return {"ready": True}
        except EditorError:
            # The socket is expected to be missing until Neovim starts.
            pass
        time.sleep(min(0.25, max(0, deadline - time.monotonic())))
    raise EditorError("Neovim did not finish opening the PR. Check the review terminal for startup errors.")


def pinned_cursor(nvim, socket):
    code, raw = remote_expr(nvim, socket, "v:lua.HerdrReviewCursor()")
    if code:
        raise EditorError("Open a file in the updated Neovim review editor first.")
    try:
        value = json.loads(raw)
    except ValueError as e:
        raise EditorError("Open a file in the updated Neovim review editor first.") from e
    if not isinstance(value, dict) or type(value.get("file")) is not int or type(value.get("line")) is not int:
        raise EditorError("Place the Neovim cursor on a line in the pinned diff first.")
    return value
