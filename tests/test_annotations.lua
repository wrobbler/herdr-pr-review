-- nvim --headless -u NONE -l tests/test_annotations.lua
local api = vim.api
local left = api.nvim_get_current_buf()
local right = api.nvim_create_buf(false, true)
api.nvim_buf_set_lines(left, 0, -1, false, { "unchanged", "from the old file", "last" })
api.nvim_buf_set_lines(right, 0, -1, false, { "unchanged", "added line", "last" })
for _, buffer in ipairs({ left, right }) do
  vim.bo[buffer].modified = false
  vim.b[buffer].herdr_review_anchor = { side = buffer == left and "old" or "new",
    path = "example.txt", tick = api.nvim_buf_get_changedtick(buffer) }
end
local comments = {
  { side = "old", path = "example.txt", line = 2, state = "bitbucket", author = "Test", content = "Old-side review" },
  { side = "new", path = "example.txt", line = 2, state = "draft", content = "Private note\nLine two" },
  { side = "new", path = "example.txt", line = 9, state = "draft", content = "Outside the file" },
  { side = "new", path = "other.txt", line = 1, state = "bitbucket", content = "Different file" },
}
local annotations = dofile("nvim/annotations.lua").start(function(command, callback)
  assert(command == "annotations")
  callback({ comments = comments })
end, function(message) error(message) end)
annotations.refresh()
local ns = api.nvim_get_namespaces().HerdrPRComments
local function inspect(buf, expected)
  local marks = api.nvim_buf_get_extmarks(buf, ns, 0, -1, { details = true })
  assert(#marks == 1 and marks[1][2] == 1)
  assert(vim.inspect(marks[1][4].virt_lines):find(expected, 1, true))
  assert(api.nvim_buf_line_count(buf) == 3)
end
inspect(left, "Old-side review")
inspect(right, "Draft · private")
api.nvim_win_set_buf(0, right)
api.nvim_win_set_cursor(0, { 2, 0 })
vim.cmd.PRThread()
assert(api.nvim_buf_get_lines(0, 0, -1, false)[4] == "Line two")
vim.cmd.close()
assert(annotations.show({
  { id = 4, thread = 4, state = "bitbucket", author = "Root", content = "Thread root" },
  { id = 5, thread = 5, state = "bitbucket", author = "Unrelated", content = "Other thread on same line" },
  { id = 6, thread = 4, state = "bitbucket", reply = true, author = "Reply", content = "Exact reply" },
  { id = 6, state = "draft", content = "Private draft with the same numeric ID" },
}, 2, "remote", 6))
local popup = api.nvim_buf_get_lines(0, 0, -1, false)
assert(popup[api.nvim_win_get_cursor(0)[1] + 2] == "Exact reply")
assert(not table.concat(popup, "\n"):find("Other thread on same line", 1, true))
assert(not table.concat(popup, "\n"):find("same numeric ID", 1, true))
annotations.close()
vim.cmd.PRToggleComments()
assert(#api.nvim_buf_get_extmarks(right, ns, 0, -1, {}) == 0)
vim.cmd.PRToggleComments()
inspect(right, "Private note")
api.nvim_buf_set_lines(right, 0, 0, false, { "unsaved edit" })
annotations.draw(right)
assert(#api.nvim_buf_get_extmarks(right, ns, 0, -1, {}) == 0)
print("Inline annotations, full thread, and stale-buffer protection passed.")
