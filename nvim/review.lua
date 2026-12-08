-- Loaded only by the Herdr review terminal; normal Neovim sessions are unchanged.
local api = vim.api
local sid = assert(vim.env.HERDR_REVIEW_SESSION)
local python = assert(vim.env.HERDR_REVIEW_PYTHON)
local helper_path = assert(vim.env.HERDR_REVIEW_HELPER)
local function notify(message, level)
  vim.notify(message, level or vim.log.levels.INFO, { title = "PR review" })
end

local function argv(command, args)
  return vim.list_extend({ python, helper_path, command, sid }, args or {})
end

local function decode(result, quiet)
  if result.code == 0 then
    local ok, value = pcall(vim.json.decode, result.stdout, { luanil = { object = true } })
    if ok then
      return value
    end
  end
  if not quiet then
    local stderr = vim.trim(result.stderr or "")
    notify(stderr ~= "" and stderr or "Review helper failed.", vim.log.levels.ERROR)
  end
end

local function helper(command, args, stdin)
  return decode(vim.system(argv(command, args), { stdin = stdin, text = true }):wait(15000))
end

local function request(command, callback, quiet)
  local ok = pcall(vim.system, argv(command), { text = true, timeout = 60000 }, function(result)
    vim.schedule(function()
      callback(decode(result, quiet))
    end)
  end)
  if not ok then
    if not quiet then
      notify("Could not start the review helper.", vim.log.levels.ERROR)
    end
    callback(nil)
  end
end

vim.opt.exrc = false
vim.opt.modeline = false
local session = helper("inspect")
if not session then
  return
end

local review = { index = 1, head_paths = {} }
for i, file in ipairs(session.files) do
  if file.new then
    review.head_paths[session.worktree .. "/" .. file.new] = i
  end
end
local plugin_dir = vim.fn.fnamemodify(debug.getinfo(1, "S").source:sub(2), ":h")
local annotations = dofile(plugin_dir .. "/annotations.lua").start(request, notify, vim.env.HERDR_REVIEW_DATABASE)
local function git_blob(revision, path)
  local args = { "git", "-C", session.worktree, "cat-file" }
  local object = revision .. ":" .. path
  local size = vim.system(vim.list_extend(vim.deepcopy(args), { "-s", object })):wait(5000)
  if size.code ~= 0 or (tonumber(size.stdout) or math.huge) > 2 * 1024 * 1024 then
    return nil
  end
  local result = vim.system(vim.list_extend(args, { "blob", object })):wait(5000)
  if result.code ~= 0 or result.stdout:find("\0", 1, true) then
    return nil
  end
  return vim.split(result.stdout:gsub("\r\n", "\n"):gsub("\n$", ""), "\n", { plain = true })
end

local function matches_blob(buf, pinned)
  if not pinned or api.nvim_buf_line_count(buf) ~= #pinned then
    return false
  end
  for i, line in ipairs(api.nvim_buf_get_lines(buf, 0, -1, false)) do
    if line:gsub("\r$", "") ~= pinned[i]:gsub("\r$", "") then
      return false
    end
  end
  return true
end

local function tag_review_file(buf, number)
  vim.b[buf].herdr_review_file = { number = number, tick = api.nvim_buf_get_changedtick(buf) }
end

local function mark(buf, side, path, number)
  vim.b[buf].herdr_review_anchor = { side = side, path = path, tick = api.nvim_buf_get_changedtick(buf) }
  tag_review_file(buf, number)
  annotations.draw(buf)
end

api.nvim_create_autocmd("BufEnter", { callback = function(event)
  local buf = event.buf
  local full_path = api.nvim_buf_get_name(buf)
  local number = review.head_paths[full_path]
  local file = number and session.files[number] or nil
  local location = vim.b[buf].herdr_review_anchor
  if not file or vim.bo[buf].modified or (location and location.tick == api.nvim_buf_get_changedtick(buf)) then
    return
  end
  local resolved = vim.uv.fs_realpath(full_path)
  if resolved and vim.startswith(resolved, session.worktree .. "/") and matches_blob(buf, git_blob(session.head, file.new)) then
    mark(buf, "new", file.new, number)
  end
end })

local function scratch(lines, path)
  local buf = api.nvim_create_buf(false, true)
  vim.bo[buf].bufhidden = "wipe"
  api.nvim_buf_set_lines(buf, 0, -1, false, lines or {})
  if path then
    vim.bo[buf].filetype = vim.filetype.match({ filename = path }) or ""
  end
  vim.bo[buf].modified = false
  vim.bo[buf].modifiable = false
  return buf
end

local function save_comment()
  local buf = api.nvim_get_current_buf()
  local location = vim.b[buf].herdr_review_anchor
  if not location or vim.bo[buf].modified or location.tick ~= api.nvim_buf_get_changedtick(buf) then
    notify("Use :PRComment on an added or removed line in the pinned diff.", vim.log.levels.WARN)
    return
  end
  local line = api.nvim_win_get_cursor(0)[1]
  local visible = api.nvim_get_current_line():gsub("\r$", "")
  local compose = api.nvim_create_buf(false, true)
  vim.bo[compose].buftype = "acwrite"
  vim.bo[compose].bufhidden = "wipe"
  vim.bo[compose].filetype = "markdown"
  api.nvim_buf_set_name(compose, ("Draft %s:%d (%d)"):format(location.path, line, compose))
  vim.api.nvim_open_win(compose, true, { split = "below", height = 8, win = 0 })
  api.nvim_create_autocmd("BufWriteCmd", {
    buffer = compose,
    callback = function()
      local content = table.concat(api.nvim_buf_get_lines(compose, 0, -1, false), "\n")
      local input = vim.json.encode({ content = content, visible = visible, worktree = session.worktree })
      if helper("draft", { location.side, tostring(line), location.path }, input) then
        vim.bo[compose].modified = false
        api.nvim_buf_delete(compose, { force = true })
        annotations.refresh(true)
        notify("Private draft saved. Preview and submit it in Herdr.")
      end
    end,
  })
  vim.keymap.set({ "n", "i" }, "<C-s>", "<Cmd>write<CR>", { buffer = compose, desc = "Save private review draft" })
  notify("Write the draft, then :w to save it privately or :q! to cancel.")
end

local function label(file)
  if file.old and file.new and file.old ~= file.new then
    return file.old .. " → " .. file.new
  end
  return file.new or file.old or "?"
end

local function diff_winbar(path, other_path, side, commit)
  -- Truncate from the left so the filename survives a narrow split. Escape statusline syntax in Git paths.
  local name = vim.fn.strtrans(path or other_path or "?"):gsub("%%", "%%%%")
  local revision = path and commit:sub(1, 8) or "absent"
  return (" %%<%s %%= %s · %s "):format(name, side, revision)
end

local function open_file(number, side, line)
  local file = session.files[number]
  if not file then
    return 0
  end
  annotations.close()
  review.index = number
  if not (review.left and review.right and api.nvim_win_is_valid(review.left) and api.nvim_win_is_valid(review.right)
      and api.nvim_win_get_tabpage(review.left) == api.nvim_win_get_tabpage(review.right)) then
    if api.nvim_buf_get_name(0) ~= "" or vim.bo.modified or #api.nvim_tabpage_list_wins(0) > 1 then
      vim.cmd.tabnew()
    end
    review.left = api.nvim_get_current_win()
    vim.cmd("rightbelow vsplit")
    review.right = api.nvim_get_current_win()
  end
  local old_lines = file.old and git_blob(session.base, file.old) or nil
  local old_buf = scratch(old_lines or (file.old and { "[No text diff available]" } or {}), file.old)
  local pinned_head = file.new and git_blob(session.head, file.new) or nil
  -- Review buffers use pinned blobs. The real file stays available as a normal editable buffer.
  local right = scratch(pinned_head or (file.new and { "[No text diff available]" } or {}), file.new)
  api.nvim_win_set_buf(review.left, old_buf)
  api.nvim_win_set_buf(review.right, right)
  tag_review_file(old_buf, number)
  tag_review_file(right, number)
  if old_lines then
    mark(old_buf, "old", file.old, number)
  end
  if pinned_head then
    mark(right, "new", file.new, number)
  end
  for _, buf in ipairs({ old_buf, right }) do
    vim.keymap.set("n", "gd", "<Cmd>PRDefinition<CR>", { buffer = buf, desc = "Go to definition from PR diff" })
    vim.keymap.set("n", "gI", "<Cmd>PRImplementation<CR>", { buffer = buf, desc = "Go to implementation from PR diff" })
  end
  for _, win in ipairs({ review.left, review.right }) do
    api.nvim_win_call(win, function()
      vim.cmd.diffthis()
      vim.wo.foldenable = false
    end)
  end
  vim.wo[review.left].winbar = diff_winbar(file.old, file.new, "Base", session.base)
  vim.wo[review.right].winbar = diff_winbar(file.new, file.old, "PR head", session.head)
  local win = (side == "old" or (side ~= "new" and not pinned_head)) and review.left or review.right
  api.nvim_set_current_win(win)
  if line and line > 0 then
    local buf = api.nvim_win_get_buf(win)
    if vim.b[buf].herdr_review_anchor and line <= api.nvim_buf_line_count(buf) then
      api.nvim_win_set_cursor(win, { line, 0 })
      vim.cmd.normal({ "zz", bang = true })
    end
  end
  annotations.refresh()
  notify(("%d/%d  %s · :PRFiles · :PRComment"):format(number, #session.files, label(file)))
  return 1
end

_G.HerdrReviewOpen = open_file

local function open_comment(number, side, line, kind, id)
  if open_file(number, side, line) ~= 1 then return 0 end
  local buf = api.nvim_get_current_buf()
  local loc = vim.b[buf].herdr_review_anchor
  if not loc or loc.side ~= side or api.nvim_win_get_cursor(0)[1] ~= line then return 0 end
  local data = helper("annotations")
  if not data then return 0 end
  local comments = vim.tbl_filter(function(item)
    return item.side == side and item.path == loc.path and item.line == line
  end, data.comments)
  return annotations.show(comments, line, kind, id) and 1 or 0
end

_G.HerdrReviewComment = open_comment

local function cursor_context()
  local buf = api.nvim_get_current_buf()
  local anchor = vim.b[buf].herdr_review_anchor
  local file = vim.b[buf].herdr_review_file
  local tick = api.nvim_buf_get_changedtick(buf)
  if not anchor or not file or vim.bo[buf].modified or anchor.tick ~= tick or file.tick ~= tick then
    return nil
  end
  return { file = file.number, side = anchor.side, line = api.nvim_win_get_cursor(0)[1] }
end

_G.HerdrReviewCursor = function() return vim.json.encode(cursor_context() or {}) end

api.nvim_create_user_command("PRDiscuss", function()
  local app, endpoint = vim.env.HERDR_REVIEW_APP, vim.env.HERDR_REVIEW_ENDPOINT
  if not app or not endpoint then
    notify("Open this file from the Herdr review sidebar to enable discussions here.", vim.log.levels.WARN)
    return
  end
  if not cursor_context() then
    notify("Place the cursor on a line in the pinned diff first.", vim.log.levels.WARN)
    return
  end
  vim.system({ app, "do", "bitbucket-review.discuss-line" }, { text = true }, function(result)
    if result.code ~= 0 then
      vim.schedule(function() notify("Couldn’t open the Herdr discussion chooser.", vim.log.levels.ERROR) end)
    end
  end)
end, {})

local function reviewed_ids()
  local data = helper("reviewed-files")
  if not data then
    return nil
  end
  local checked = {}
  for _, id in ipairs(data.reviewed) do
    checked[id] = true
  end
  return checked
end

api.nvim_create_user_command("PRReviewed", function()
  local buf = api.nvim_get_current_buf()
  local tag = vim.b[buf].herdr_review_file
  local file = tag and session.files[tag.number]
  if not file or not file.review_id or vim.bo[buf].modified or tag.tick ~= api.nvim_buf_get_changedtick(buf) then
    notify("Open the pinned file diff before marking it reviewed.", vim.log.levels.WARN)
    return
  end
  local checked = reviewed_ids()
  if checked then
    local was_reviewed = checked[file.review_id]
    if helper("set-file-reviewed", { file.review_id, was_reviewed and "no" or "yes" }) then
      notify((was_reviewed and "Marked unreviewed: " or "Marked reviewed: ") .. label(file))
    end
  end
end, {})

api.nvim_create_user_command("PRFiles", function()
  local choices = {}
  local checked = reviewed_ids() or {}
  for i, file in ipairs(session.files) do
    local icon = checked[file.review_id] and "✓" or "○"
    choices[#choices + 1] = { index = i, title = ("%s  %s  %s"):format(icon, file.status, label(file)) }
  end
  vim.ui.select(choices, { prompt = ("PR #%s — %d/%d files reviewed"):format(session.number, vim.tbl_count(checked), #choices), format_item = function(item)
    return item.title
  end }, function(choice)
    if choice then
      open_file(choice.index)
    end
  end)
end, {})
api.nvim_create_user_command("PRNextFile", function()
  if #session.files > 0 then
    open_file(review.index % #session.files + 1)
  end
end, {})
api.nvim_create_user_command("PRPreviousFile", function()
  if #session.files > 0 then
    open_file((review.index - 2) % #session.files + 1)
  end
end, {})
local function choose_finding(as_draft)
  local result = helper("findings")
  if not result then
    return
  end
  if result.status ~= "complete" or #result.findings == 0 then
    notify(result.status == "running" and "AI review is running." or "No AI findings to show for this revision.")
    return
  end
  vim.ui.select(result.findings, { prompt = as_draft and "Turn AI finding into a private draft" or "AI findings · pinned PR",
    format_item = function(item)
      return ("%s · %s:%d · %s"):format(item.severity, item.path, item.line, item.title)
    end }, function(choice)
    if not choice then
      return
    end
    if as_draft and not helper("draft-finding", { tostring(choice.id), result.token }) then
      return
    end
    open_file(choice.file, choice.side, choice.line)
    if as_draft then
      notify("Finding saved as a private draft. Review it before submitting.")
    else
      notify(choice.title .. "\n" .. choice.body)
    end
  end)
end

local function worktree_file(file)
  local path = file and file.new and (session.worktree .. "/" .. file.new)
  local root = vim.uv.fs_realpath(session.worktree)
  local resolved = path and vim.uv.fs_realpath(path)
  local stat = path and vim.uv.fs_lstat(path)
  if root and resolved and stat and stat.type == "file" and vim.startswith(resolved, root .. "/") then
    return path, stat.size
  end
end

local function matching_line(snapshot, live, line)
  if vim.deep_equal(snapshot, live) then return line end
  local differ = vim.text and vim.text.diff or vim.diff
  local hunks = differ(table.concat(snapshot, "\n") .. "\n", table.concat(live, "\n") .. "\n", { result_type = "indices" })
  local offset = 0
  for _, hunk in ipairs(hunks) do
    -- Zero-length old ranges insert after that line (0 means before line 1).
    local before = hunk[1] + (hunk[2] == 0 and 1 or 0)
    if line < before then break end
    if line < before + hunk[2] then return nil end
    offset = offset + hunk[4] - hunk[2]
  end
  local mapped = line + offset
  return live[mapped] == snapshot[line] and mapped or nil
end

local function jump_from_diff(request_kind)
  local context = cursor_context()
  local path, size = worktree_file(context and session.files[context.file])
  if not path or size > 2 * 1024 * 1024 then
    notify("No matching text file in the live worktree for this diff.", vim.log.levels.WARN)
    return
  end
  local snapshot = api.nvim_buf_get_lines(0, 0, -1, false)
  local column = api.nvim_win_get_cursor(0)[2]
  local buf = vim.fn.bufadd(path)
  local settle = not api.nvim_buf_is_loaded(buf)
  local loaded = pcall(vim.fn.bufload, buf)
  if not loaded or not api.nvim_buf_is_loaded(buf) or vim.bo[buf].binary
      or api.nvim_buf_get_offset(buf, api.nvim_buf_line_count(buf)) > 2 * 1024 * 1024 then
    notify("Couldn’t open the matching worktree file.", vim.log.levels.WARN)
    return
  end
  local line = matching_line(snapshot, api.nvim_buf_get_lines(buf, 0, -1, false), context.line)
  if not line then
    notify("This line differs from the live worktree. Use :PREdit to navigate from the live file.", vim.log.levels.WARN)
    return
  end
  vim.cmd.tabnew()
  local win = api.nvim_get_current_win()
  api.nvim_win_set_buf(win, buf)
  api.nvim_win_set_cursor(win, { line, column })
  local tick = api.nvim_buf_get_changedtick(buf)
  local method = "textDocument/" .. request_kind
  -- A language server may start only after the real file opens. Cancel if the reader moves on.
  local function jump(tries)
    if api.nvim_get_current_win() ~= win or api.nvim_get_current_buf() ~= buf
        or api.nvim_buf_get_changedtick(buf) ~= tick then return end
    local cursor = api.nvim_win_get_cursor(win)
    if cursor[1] ~= line or cursor[2] ~= column then return end
    if #vim.lsp.get_clients({ bufnr = buf, method = method }) > 0 then
      if settle then
        -- Give a newly opened document time to enter the project's index (notably vtsls).
        settle = false
        vim.defer_fn(function() jump(tries) end, 650)
      else
        vim.lsp.buf[request_kind]()
      end
    elseif tries > 0 then
      settle = true
      vim.defer_fn(function() jump(tries - 1) end, 100)
    else
      notify("No language server provides " .. request_kind .. " for this file. Check :LspInfo.", vim.log.levels.WARN)
    end
  end
  jump(50)
end

api.nvim_create_user_command("PRDefinition", function() jump_from_diff("definition") end, {})
api.nvim_create_user_command("PRImplementation", function() jump_from_diff("implementation") end, {})
api.nvim_create_user_command("PREdit", function()
  local tag = vim.b.herdr_review_file
  local path = worktree_file(tag and session.files[tag.number])
  if not path then
    notify("This diff has no editable file in the worktree.", vim.log.levels.WARN)
    return
  end
  local location = vim.b.herdr_review_anchor
  local line = location and location.side == "new" and api.nvim_win_get_cursor(0)[1] or 1
  vim.cmd.tabedit({ args = { path } })
  vim.api.nvim_win_set_cursor(0, { math.min(line, vim.api.nvim_buf_line_count(0)), 0 })
end, {})
api.nvim_create_user_command("PRFindings", function() choose_finding(false) end, {})
api.nvim_create_user_command("PRDraftFinding", function() choose_finding(true) end, {})
api.nvim_create_user_command("PRComment", save_comment, {})
vim.keymap.set("n", "<leader>re", "<Cmd>PREdit<CR>", { desc = "Edit live PR worktree file" })
vim.keymap.set("n", "<leader>rf", "<Cmd>PRFiles<CR>", { desc = "PR changed files" })
vim.keymap.set("n", "<leader>rv", "<Cmd>PRReviewed<CR>", { desc = "Toggle reviewed file" })
vim.keymap.set("n", "<leader>rc", "<Cmd>PRComment<CR>", { desc = "Draft inline PR comment" })
vim.keymap.set("n", "<leader>rt", "<Cmd>PRThread<CR>", { desc = "Read inline PR thread" })
vim.keymap.set("n", "<leader>rd", "<Cmd>PRDiscuss<CR>", { desc = "Discuss pinned PR line" })
vim.keymap.set("n", "<leader>ra", "<Cmd>PRFindings<CR>", { desc = "AI review findings" })
if #session.files > 0 then
  local initial = tonumber(vim.env.HERDR_REVIEW_INITIAL_FILE) or 0
  local id = tonumber(vim.env.HERDR_REVIEW_INITIAL_COMMENT_ID) or 0
  local side, line = vim.env.HERDR_REVIEW_INITIAL_SIDE, tonumber(vim.env.HERDR_REVIEW_INITIAL_LINE)
  if id > 0 and line and line > 0 then
    open_comment(initial, side, line, vim.env.HERDR_REVIEW_INITIAL_COMMENT_KIND, id)
  else
    open_file(initial > 0 and initial or 1, side, line)
  end
else
  notify("No changed files in this PR.")
end

_G.HerdrReviewReady = function() return sid end
