// Local layout metadata: a pinned worktree belongs to the project space that opened it.
export const SPACE_KEY = "bitbucket-review.spaces";

export function reviewSpace(space, records) {
  if (!space || space.machine) return null;
  const row = records?.[space.id];
  return row && row.worktree === space.folder ? row : null;
}

export function originSpace(space, records, spaces) {
  const parent = reviewSpace(space, records)?.parent;
  return spaces.find(candidate => !candidate.machine && candidate.id === parent) ?? space;
}

export function findReviewSpace(spaces, records, parent, match) {
  return spaces.filter(space => {
    const row = reviewSpace(space, records);
    return row?.parent === parent && match(row);
  }).sort((a, b) => records[b.id].createdAt - records[a.id].createdAt)[0];
}

export function orderReviewSpaces(list, records) {
  const byId = new Map(list.map(row => [row.w.id, row]));
  const mains = new Map();
  for (const { w, g } of list) {
    if (g && !g.linked && !reviewSpace(w, records) && !mains.has(g.repo)) mains.set(g.repo, w.id);
  }
  const roots = [], children = new Map();
  for (const row of list) {
    const { w, g } = row;
    const explicit = reviewSpace(w, records)?.parent;
    const owner = byId.get(explicit);
    const nativeParent = g?.linked ? mains.get(g.repo) : null;
    const parent = owner && !owner.w.machine && !reviewSpace(owner.w, records) ? explicit : nativeParent;
    if (!parent || parent === w.id) roots.push(row);
    else {
      if (!children.has(parent)) children.set(parent, []);
      children.get(parent).push(row);
    }
  }
  const out = [], seen = new Set();
  function visit(row, depth) {
    if (seen.has(row.w.id)) return;
    seen.add(row.w.id);
    const g = row.g?.branch === "(detached)" && reviewSpace(row.w, records) ? { ...row.g, branch: "" } : row.g;
    out.push({ ...row, g, tree: depth });
    for (const child of children.get(row.w.id) ?? []) visit(child, depth + 1);
  }
  for (const row of roots) visit(row, 0);
  for (const row of list) visit(row, 0);
  return out;
}
