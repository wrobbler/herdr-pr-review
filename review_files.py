"""Track reviewed diffs by the exact Git inputs, not merely by path."""

import hashlib
import json
from os import fsdecode


def tree_entries(tree):
    entries = {}
    for record in tree.split(b"\0"):
        if record:
            entry, _, path = record.partition(b"\t")
            entries[fsdecode(path)] = entry.decode()  # Includes mode, object type and object ID.
    return entries


def identify_files(files, base_tree, head_tree):
    base, head = tree_entries(base_tree), tree_entries(head_tree)
    result = []
    for file in files:
        old, new = file["old"], file["new"]
        review_id = None
        if (old or new) and (old is None or old in base) and (new is None or new in head):
            key = [file["status"], old, base.get(old), new, head.get(new)]
            review_id = hashlib.sha256(json.dumps(key).encode()).hexdigest()
        result.append({**file, "review_id": review_id})
    return result


def reviewed_ids(db, session):
    return {row[0] for row in db.execute("SELECT file FROM reviewed_files WHERE session = ?", (session,))}


def visible_reviewed_ids(db, s):
    identified = {file.get("review_id") for file in s["files"]}
    return sorted(identified.intersection(reviewed_ids(db, s["id"])))


def carry_reviewed_files(db, s, previous):
    unchanged = reviewed_ids(db, previous) & {file.get("review_id") for file in s["files"]}
    db.executemany("INSERT OR IGNORE INTO reviewed_files VALUES (?, ?)",
                   [(s["id"], file_id) for file_id in unchanged])


def set_reviewed(db, session, file_id, reviewed):
    with db:
        if reviewed:
            db.execute("INSERT OR IGNORE INTO reviewed_files VALUES (?, ?)", (session, file_id))
        else:
            db.execute("DELETE FROM reviewed_files WHERE session = ? AND file = ?", (session, file_id))
