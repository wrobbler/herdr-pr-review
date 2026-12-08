-- Extmarks render thread previews without inserting lines into the reviewed buffer.
local api = vim.api
local M = {}
local ns = api.nvim_create_namespace("HerdrPRComments")

local function anchor(buf)
  if not api.nvim_buf_is_loaded(buf) or vim.bo[buf].modified then
    return nil
  end
  local location = vim.b[buf].herdr_review_anchor
  if location and location.tick == api.nvim_buf_get_changedtick(buf) then
    return location
  end
end

local function plain(s)
  return (s:gsub("[%z\1-\8\11-\31\127]", " "):gsub("\t", "  "))
end

local function heading(comment)
  if comment.state == "draft" then
    return comment.origin == "ai" and "AI draft · private" or "Draft · private"
  elseif comment.state ~= "bitbucket" then
    return "Posting unconfirmed"
  end
  local prefix = comment.reply and "↳ " or "Bitbucket · "
  return prefix .. plain(comment.author or "Unknown") .. (comment.resolved and " · resolved" or "")
end

function M.start(request, notify, database)
  local grouped, active, rendered = {}, {}, {}
  local serial, pending, hidden = 0, false, false
  local stamp, thread_win
  local function close_thread()
    if thread_win and api.nvim_win_is_valid(thread_win) then
      api.nvim_win_close(thread_win, true)
    end
    thread_win = nil
  end

  local function database_stamp()
    local info = database and vim.uv.fs_stat(database) or nil
    return info and ("%s:%s:%s"):format(info.mtime.sec, info.mtime.nsec, info.size) or nil
  end
  local function rows_for(buf)
    local loc = anchor(buf)
    return loc and grouped[loc.side] and grouped[loc.side][loc.path] or {}
  end

  local function draw(buf)
    if not api.nvim_buf_is_loaded(buf) then
      return
    end
    local tick = api.nvim_buf_get_changedtick(buf)
    local valid = not hidden and anchor(buf) ~= nil
    local key = ("%d:%d:%s"):format(serial, tick, tostring(valid))
    if rendered[buf] == key then
      return
    end
    rendered[buf] = key
    api.nvim_buf_clear_namespace(buf, ns, 0, -1)
    if not valid then
      return
    end
    local count = api.nvim_buf_line_count(buf)
    for number, comments in pairs(rows_for(buf)) do
      if number > 0 and number <= count then
        local lines = {}
        for i, comment in ipairs(comments) do
          if i > 2 then
            break
          end
          local hl = comment.state == "draft" and "DiagnosticHint" or "DiagnosticInfo"
          lines[#lines + 1] = { { "  💬 " .. heading(comment), hl } }
          local body = vim.split(comment.content, "\n", { plain = true })
          for j = 1, math.min(3, #body) do
            lines[#lines + 1] = { { "     " .. plain(body[j]), "Comment" } }
          end
          if #body > 3 or #comments > 2 then
            lines[#lines + 1] = { { "     … :PRThread for full text", "Comment" } }
          end
        end
        api.nvim_buf_set_extmark(buf, ns, number - 1, 0, {
          sign_text = "▎", sign_hl_group = "DiagnosticInfo", virt_lines = lines, priority = 75,
        })
      end
    end
  end

  local function refresh(force)
    local latest = database_stamp()
    if pending or (not force and latest and stamp == latest) then
      return
    end
    pending = true
    request("annotations", function(data)
      pending = false
      if not data or not data.comments then
        return
      end
      stamp = latest
      if not vim.deep_equal(active, data.comments) then
        active = data.comments
        grouped = { old = {}, new = {} }
        for _, comment in ipairs(active) do
          local by_path = grouped[comment.side]
          if by_path then
            by_path[comment.path] = by_path[comment.path] or {}
            local by_line = by_path[comment.path]
            by_line[comment.line] = by_line[comment.line] or {}
            table.insert(by_line[comment.line], comment)
          end
        end
        serial = serial + 1
      end
      for _, buf in ipairs(api.nvim_list_bufs()) do
        if vim.b[buf].herdr_review_anchor then
          draw(buf)
        end
      end
    end, true)
  end

  local function matches(comment, kind, id)
    return comment.id == id and (comment.state == "bitbucket") == (kind == "remote")
  end

  local function show(comments, line, kind, id)
    if not comments or #comments == 0 then
      notify("No inline comments or drafts on this line.")
      return false
    end
    local target
    if kind then
      for _, row in ipairs(comments) do
        if matches(row, kind, id) then target = row; break end
      end
      if not target then return false end
    end
    local lines, cursor = {}, 1
    for _, comment in ipairs(comments) do
      if target then
        local match = matches(comment, kind, id)
        if not match and (not target.thread or comment.thread ~= target.thread) then
          goto continue
        end
        if match then cursor = #lines + 1 end
      end
      vim.list_extend(lines, { heading(comment), "" })
      for _, text in ipairs(vim.split(comment.content, "\n", { plain = true })) do
        lines[#lines + 1] = plain(text)
      end
      lines[#lines + 1] = ""
      ::continue::
    end
    close_thread()
    local buf = api.nvim_create_buf(false, true)
    api.nvim_buf_set_lines(buf, 0, -1, false, lines)
    vim.bo[buf].modifiable = false
    vim.bo[buf].bufhidden = "wipe"
    local width = math.max(15, math.min(vim.o.columns - 6, 90))
    local height = math.max(3, math.min(vim.o.lines - 6, #lines + 3, 25))
    local win = api.nvim_open_win(buf, true, { relative = "editor", width = width, height = height,
      row = math.floor((vim.o.lines - height) / 2) - 1, col = math.floor((vim.o.columns - width) / 2),
      title = " PR thread · line " .. line .. " ", border = "rounded", style = "minimal" })
    thread_win = win
    vim.wo[win].wrap = true
    api.nvim_win_set_cursor(win, { cursor, 0 })
    vim.keymap.set("n", "q", "<Cmd>close<CR>", { buffer = buf })
    vim.keymap.set("n", "<Esc>", "<Cmd>close<CR>", { buffer = buf })
    return true
  end

  api.nvim_create_user_command("PRThread", function()
    local line = api.nvim_win_get_cursor(0)[1]
    show(rows_for(api.nvim_get_current_buf())[line], line)
  end, {})
  api.nvim_create_user_command("PRRefreshComments", function()
    request("sync-comments", function(data)
      if data then
        if data.comment_error then
          notify(data.comment_error, vim.log.levels.WARN)
        elseif data.status == "current" then
          notify("Inline comments refreshed.")
        else
          notify("PR changed or closed. Only cached comments for this revision are shown.", vim.log.levels.WARN)
        end
      end
      refresh(true)
    end)
  end, {})
  api.nvim_create_user_command("PRToggleComments", function()
    hidden = not hidden
    for _, buf in ipairs(api.nvim_list_bufs()) do
      if vim.b[buf].herdr_review_anchor then
        draw(buf)
      end
    end
  end, {})
  local timer = vim.uv.new_timer()
  if timer then
    timer:start(1800, 1800, vim.schedule_wrap(refresh))
    api.nvim_create_autocmd("VimLeavePre", { once = true, callback = function()
      timer:stop()
      timer:close()
    end })
  end
  api.nvim_create_autocmd({ "BufReadPost", "TextChanged", "TextChangedI" }, { callback = function(event)
    if vim.b[event.buf].herdr_review_anchor then
      draw(event.buf)
    end
  end })
  return { refresh = refresh, draw = draw, show = show, close = close_thread }
end

return M
