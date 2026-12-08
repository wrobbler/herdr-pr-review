"""Project Bitbucket comments into the PR sidebar and pinned diff buffers."""

import hashlib
import json


def author_of(comment):
    return comment.get("user") or {}


def body_of(comment):
    return (comment.get("content") or {}).get("raw") or ""


def owns(comment, viewer):
    author = author_of(comment)
    return any(author.get(key) and author[key] == viewer.get(key) for key in ("uuid", "account_id"))


def comment_fingerprint(comment):
    payload = [body_of(comment), comment.get("updated_on"), bool(comment.get("pending"))]
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()


def by_id_for(comments):
    return {c["id"]: c for c in comments if type(c.get("id")) is int}


def parent_id(comment):
    parent = comment.get("parent")
    return parent.get("id") if isinstance(parent, dict) else None


def thread_root(comment, by_id):
    root = comment
    ancestors = {root["id"]}
    while (parent := parent_id(root)) is not None:
        if type(parent) is not int or parent not in by_id or parent in ancestors:
            return None
        ancestors.add(parent)
        root = by_id[parent]
    return root


def sidebar_comments(comments, viewer):
    by_id = by_id_for(comments)
    threads = {}
    for key, comment in by_id.items():
        if comment.get("deleted") or (comment.get("pending") and not owns(comment, viewer)):
            continue
        root = thread_root(comment, by_id) or comment
        inline = root.get("inline") or {}
        side = "new" if inline.get("to") is not None else "old"
        reply = parent_id(comment)
        group = root["id"] if root is not comment or reply is None else reply
        threads.setdefault(group, []).append({
            "id": key, "reply_to": reply, "content": body_of(comment),
            "author": author_of(comment).get("display_name") or "Bitbucket user",
            "pending": bool(comment.get("pending")), "own": owns(comment, viewer),
            "path": inline.get("path"), "line": inline.get("to" if side == "new" else "from"), "side": side,
            "outdated": bool(inline.get("outdated")), "resolved": bool(root.get("resolution")),
            "fingerprint": comment_fingerprint(comment), "url": (comment.get("links") or {}).get("html", {}).get("href"),
        })
    return [c for group in threads.values() for c in sorted(group, key=lambda e: e["id"])]


def inline_location(inline, files, base):
    if not isinstance(inline, dict) or inline.get("outdated"):
        return None
    path = inline.get("path")
    if not isinstance(path, str) or not path:
        return None
    to, from_ = inline.get("to"), inline.get("from")
    if type(to) is int and to > 0:
        return ("new", path, to) if any(f["new"] == path for f in files) else None
    if type(from_) is int and from_ > 0:
        revision = inline.get("base_rev")
        if revision is not None and (not isinstance(revision, str) or len(revision) < 12 or not base.startswith(revision)):
            return None
        # Bitbucket can name a deleted line in a rename with the new file path.
        paths = {f["old"] for f in files if f["old"] and path in (f["old"], f["new"])}
        if len(paths) == 1:
            return "old", paths.pop(), from_
    return None


def map_comments(comments, files, base):
    by_id = by_id_for(comments)
    mapped = []
    for key, comment in by_id.items():
        if comment.get("deleted") or comment.get("pending"):
            continue
        root = thread_root(comment, by_id)
        if not root or root.get("pending") or (comment.get("inline") or {}).get("outdated"):
            continue
        location = inline_location(root.get("inline"), files, base)
        content = body_of(comment)
        if not location or not isinstance(content, str) or not content.strip():
            continue
        side, path, line = location
        mapped.append({"id": key, "thread": root["id"], "reply": key != root["id"],
                       "side": side, "path": path, "line": line, "state": "bitbucket",
                       "author": author_of(comment).get("display_name") or "Bitbucket user",
                       "content": content, "resolved": bool(root.get("resolution"))})
    return mapped
