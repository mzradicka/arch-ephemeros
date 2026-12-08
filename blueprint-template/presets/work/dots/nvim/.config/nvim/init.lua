-- ~/.config/nvim/init.lua -- work focus sessions (nordic-frost)
-- Clean defaults, no plugin manager required to boot.

vim.g.mapleader = " "

vim.opt.number = true
vim.opt.relativenumber = true
vim.opt.mouse = "a"
vim.opt.signcolumn = "yes"
vim.opt.cursorline = true
vim.opt.wrap = false
vim.opt.tabstop = 4
vim.opt.shiftwidth = 4
vim.opt.expandtab = true
vim.opt.smartindent = true
vim.opt.ignorecase = true
vim.opt.smartcase = true
vim.opt.splitright = true
vim.opt.splitbelow = true
vim.opt.undofile = true
vim.opt.updatetime = 300
vim.opt.timeoutlen = 500
vim.opt.clipboard = "unnamedplus"
vim.opt.termguicolors = true
vim.opt.completeopt = { "menu", "menuone", "noselect" }

-- nordic-frost tint without a full colourscheme.
local frost = {
    bg = "#161b22",
    fg = "#e5ecf4",
    muted = "#93a4b8",
    accent = "#6cc4e8",
    secondary = "#8fa8d6",
    line = "#27303d",
}
vim.api.nvim_set_hl(0, "Normal", { bg = frost.bg, fg = frost.fg })
vim.api.nvim_set_hl(0, "NormalFloat", { bg = "#1f2630", fg = frost.fg })
vim.api.nvim_set_hl(0, "NonText", { fg = frost.muted })
vim.api.nvim_set_hl(0, "CursorLine", { bg = frost.line })
vim.api.nvim_set_hl(0, "Visual", { bg = frost.accent, fg = "#0b1117" })
vim.api.nvim_set_hl(0, "LineNr", { fg = frost.muted })
vim.api.nvim_set_hl(0, "StatusLine", { bg = "#1f2630", fg = frost.accent })

vim.keymap.set("n", "<leader>w", ":write<CR>", { desc = "save" })
vim.keymap.set("n", "<leader>q", ":quit<CR>", { desc = "quit" })
