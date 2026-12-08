-- ~/.config/hypr/hyprland.lua -- casual / lucid (Hyprland 0.57+)

hl.monitor({
    output   = "",
    mode     = "preferred",
    position = "auto",
    scale    = 1,
})

local mainMod = "SUPER"

hl.env("XCURSOR_SIZE", "24")
hl.env("HYPRCURSOR_SIZE", "24")

hl.on("hyprland.start", function ()
    hl.exec_cmd("waybar")
    hl.exec_cmd("swaync")
    hl.exec_cmd("if command -v awww-daemon >/dev/null 2>&1; then exec awww-daemon; elif command -v swww-daemon >/dev/null 2>&1; then exec swww-daemon; fi")
    hl.exec_cmd("wp=/usr/share/backgrounds/ephemeros-wallpaper.png; [ -f \"$wp\" ] || wp=/usr/share/backgrounds/ephemeros-wallpaper.jpg; wb=awww; command -v awww >/dev/null 2>&1 || wb=swww; if [ -f \"$wp\" ] && command -v \"$wb\" >/dev/null 2>&1; then for _ in 1 2 3 4 5; do \"$wb\" query >/dev/null 2>&1 && break; sleep 0.3; done; \"$wb\" img \"$wp\" --transition-type none; fi")
    hl.exec_cmd("dbus-update-activation-environment --systemd WAYLAND_DISPLAY XDG_CURRENT_DESKTOP")
    hl.exec_cmd("systemctl --user start hyprpolkitagent")
    hl.exec_cmd("/usr/local/bin/ephemeros-ui --tutorial-autostart")
end)

hl.config({
    general = {
        gaps_in          = 6,
        gaps_out         = 14,
        border_size      = 2,
        resize_on_border = true,
        layout           = "dwindle",
        col = {
            active_border   = { colors = {"rgba(89b4faff)", "rgba(cba6f7ff)"}, angle = 45 },
            inactive_border = "rgba(313244aa)",
        },
    },
    decoration = {
        rounding         = 14,
        active_opacity   = 0.98,
        inactive_opacity = 0.92,
        blur = {
            enabled  = true,
            size     = 8,
            passes   = 3,
            vibrancy = 0.1696,
        },
        shadow = {
            enabled      = true,
            range        = 24,
            render_power = 3,
            color        = 0xcc11131a,
        },
    },
    animations = { enabled = true },
    dwindle = {
        preserve_split = true,
    },
    misc = {
        disable_hyprland_logo   = true,
        force_default_wallpaper = 0,
    },
    input = {
        kb_layout    = "us",
        follow_mouse = 1,
        sensitivity  = 0,
        touchpad = {
            natural_scroll = true,
        },
    },
})

hl.bind(mainMod .. " + Return", hl.dsp.exec_cmd("kitty"))
hl.bind(mainMod .. " + P",      hl.dsp.exec_cmd("ephemeros-ui"))
hl.bind(mainMod .. " + D",      hl.dsp.exec_cmd("fuzzel"))
hl.bind(mainMod .. " + B",      hl.dsp.exec_cmd("firefox"))
hl.bind(mainMod .. " + E",      hl.dsp.exec_cmd("kitty -e yazi"))
hl.bind(mainMod .. " + Q",      hl.dsp.window.close())
hl.bind(mainMod .. " + M",      hl.dsp.exec_cmd("command -v hyprshutdown >/dev/null 2>&1 && hyprshutdown || hyprctl dispatch 'hl.dsp.exit()'"))
hl.bind(mainMod .. " + F",      hl.dsp.exec_cmd("hyprctl dispatch fullscreen 0"))
hl.bind(mainMod .. " + V",      hl.dsp.window.float({ action = "toggle" }))
hl.bind(mainMod .. " + J",      hl.dsp.layout("togglesplit"))

hl.bind(mainMod .. " + left",  hl.dsp.focus({ direction = "left" }))
hl.bind(mainMod .. " + right", hl.dsp.focus({ direction = "right" }))
hl.bind(mainMod .. " + up",    hl.dsp.focus({ direction = "up" }))
hl.bind(mainMod .. " + down",  hl.dsp.focus({ direction = "down" }))

for i = 1, 9 do
    hl.bind(mainMod .. " + " .. i,         hl.dsp.focus({ workspace = i }))
    hl.bind(mainMod .. " + SHIFT + " .. i, hl.dsp.window.move({ workspace = i }))
end

hl.bind(mainMod .. " + mouse:272", hl.dsp.window.drag(),   { mouse = true })
hl.bind(mainMod .. " + mouse:273", hl.dsp.window.resize(), { mouse = true })
