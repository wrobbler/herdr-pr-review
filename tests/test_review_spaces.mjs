import assert from "node:assert/strict";
import test from "node:test";
import { findReviewSpace, orderReviewSpaces, originSpace } from "../mod/review-spaces.js";

const space = (id, folder = `/${id}`) => ({ id, folder, machine: null });
const git = (repo, linked = false) => ({ repo, linked });
const rows = (...pairs) => pairs.map(([w, g], i) => ({ w, i, g }));
const placement = out => out.map(({ w, tree }) => [w.id, tree]);

const first = space("first", "/repo"), other = space("other", "/repo"), work = space("work");
const a = space("old"), b = space("new");
const rec = (w, parent, createdAt) => ({ worktree: w.folder, parent, root: "/repo", sid: w.id, number: 7, createdAt });

test("PR worktree nests under the project space that opened it, not the first matching checkout", () => {
  const state = { old: rec(a, other.id, 0) };
  const inputs = rows([first, git("repo")], [other, git("repo")], [a, git("repo", true)], [work, git("repo", true)]);
  assert.deepEqual(placement(orderReviewSpaces(inputs, state)), [["first", 0], ["work", 1], ["other", 0], ["old", 1]]);
  assert.deepEqual(placement(orderReviewSpaces(inputs, {})), [["first", 0], ["old", 1], ["work", 1], ["other", 0]]);
});

test("opening from a non-PR worktree nests under that worktree, even before Git resolves the PR cwd", () => {
  const state = { old: rec(a, work.id, 0) };
  const inputs = rows([a, null], [work, git("repo", true)], [first, git("repo")]);
  assert.deepEqual(placement(orderReviewSpaces(inputs, state)), [["first", 0], ["work", 1], ["old", 2]]);
});

test("legacy sibling worktrees remain visible and the latest review can be found", () => {
  const records = { old: rec(a, other.id, 1), new: rec(b, other.id, 2) }, all = [a, b, first, other];
  assert.equal(originSpace(a, records, all), other);
  assert.equal(findReviewSpace(all, records, other.id, row => row.number === 7), b);
  assert.equal(findReviewSpace(all, records, other.id, row => row.worktree === a.folder), a);
  assert.equal(findReviewSpace(all, records, first.id, row => row.number === 7), undefined);
  assert.deepEqual(placement(orderReviewSpaces(rows([a, null], [b, null], [other, null]), records)),
    [["other", 0], ["old", 1], ["new", 1]]);
});
