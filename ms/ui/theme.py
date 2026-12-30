# -*- coding: utf-8 -*-
"""界面配色、字体与 ttk 样式。"""

import tkinter as tk
from tkinter import ttk

# 深色配色，贴近常见音乐制作软件
COLORS = {
    "bg": "#1e1f24",
    "panel": "#26272e",
    "panel2": "#2d2e36",
    "line": "#3a3c46",
    "line2": "#4a4d59",
    "text": "#e6e7ea",
    "text_dim": "#9aa0ad",
    "accent": "#4a9eff",
    "accent2": "#6bcB77",
    "warn": "#ffb454",
    "danger": "#ff6b6b",
    "grid": "#33353d",
    "grid_strong": "#454854",
    "beat": "#3d4049",
    "bar": "#4d515e",
    "note": "#5aa9ff",
    "note_sel": "#ffd93d",
    "note_playing": "#ffe600",    # 正在发声的音符（播放时黄色高亮）
    "note_drum": "#b57edc",
    "note_disabled": "#5a5d68",
    "playhead": "#ff5555",
    "loop": "#ffb454",
    "track_head": "#232429",
    "clip": "#3a6ea5",
    "clip_audio": "#3f8f6f",
    "clip_sel": "#4a9eff",
    "piano_white": "#e8e9ec",
    "piano_black": "#2b2c33",
    "roll_bg": "#202127",
    # 音符列表（Treeview）：白底黑字，长时间看谱面更清楚
    "list_bg": "#f4f5f7",
    "list_fg": "#111111",
    # 时间刻度（标尺）
    "ruler_bg": "#1b1c22",
    "ruler_tick": "#7b8296",
    "ruler_tick_strong": "#b9c1d1",
    "ruler_text": "#d5dae5",
    "ruler_sec": "#8b94a7",
}

FONTS = {
    "ui": ("Microsoft YaHei UI", 9),
    "ui_bold": ("Microsoft YaHei UI", 9, "bold"),
    "small": ("Microsoft YaHei UI", 8),
    "tiny": ("Microsoft YaHei UI", 7),
    "mono": ("Consolas", 9),
    "title": ("Microsoft YaHei UI", 11, "bold"),
    "ruler": ("Microsoft YaHei UI", 7),
}


def pick_font(root, preferred, fallback_size=9):
    """挑一个系统里存在的字体，避免中文显示成方框。"""
    try:
        families = set(root.tk.call("font", "families"))
    except Exception:
        return preferred
    for name in preferred:
        if name in families:
            return [name, fallback_size]
    for name in ("Microsoft YaHei UI", "Microsoft YaHei", "SimHei",
                 "Noto Sans CJK SC", "WenQuanYi Micro Hei", "Arial"):
        if name in families:
            return [name, fallback_size]
    return preferred[0]


def init_fonts(root):
    """按系统可用字体修正 FONTS，返回修正后的字典。"""
    out = {}
    for key, value in FONTS.items():
        name = value[0]
        size = value[1]
        style = value[2] if len(value) > 2 else ""
        out[key] = tuple([name, size] + ([style] if style else []))
    ui = pick_font(root, ["Microsoft YaHei UI", "Microsoft YaHei", "SimHei"])
    for key in ("ui", "ui_bold", "small", "tiny", "title"):
        v = list(out[key])
        v[0] = ui[0]
        out[key] = tuple(v)
    return out


def init_style(root, fonts=None):
    """设置 ttk 主题与控件配色。"""
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass
    fonts = fonts or FONTS
    c = COLORS

    style.configure(".", background=c["bg"], foreground=c["text"],
                    fieldbackground=c["panel2"], font=fonts["ui"])
    style.configure("TFrame", background=c["bg"])
    style.configure("Panel.TFrame", background=c["panel"])
    style.configure("Head.TFrame", background=c["track_head"])
    style.configure("TLabel", background=c["bg"], foreground=c["text"], font=fonts["ui"])
    style.configure("Dim.TLabel", background=c["bg"], foreground=c["text_dim"],
                    font=fonts["small"])
    style.configure("Panel.TLabel", background=c["panel"], foreground=c["text"],
                    font=fonts["ui"])
    style.configure("Title.TLabel", background=c["bg"], foreground=c["text"],
                    font=fonts["title"])
    style.configure("Status.TLabel", background=c["panel"], foreground=c["text_dim"],
                    font=fonts["small"])

    style.configure("TButton", background=c["panel2"], foreground=c["text"],
                    font=fonts["ui"], borderwidth=1, padding=(8, 3))
    style.map("TButton",
              background=[("active", c["line2"]), ("disabled", c["panel"])],
              foreground=[("disabled", c["text_dim"])])
    style.configure("Accent.TButton", background=c["accent"], foreground="#ffffff")
    style.map("Accent.TButton",
              background=[("active", "#5fb0ff"), ("disabled", c["line2"])],
              foreground=[("disabled", c["text_dim"])])
    style.configure("Transport.TButton", font=fonts["ui_bold"], padding=(10, 4))

    style.configure("TEntry", fieldbackground=c["panel2"], foreground=c["text"],
                    insertcolor=c["text"], font=fonts["ui"])
    style.configure("TCombobox", fieldbackground=c["panel2"], background=c["panel2"],
                    foreground=c["text"], arrowcolor=c["text"], font=fonts["small"])
    style.map("TCombobox",
              fieldbackground=[("readonly", c["panel2"])],
              foreground=[("readonly", c["text"])])
    root.option_add("*TCombobox*Listbox.background", c["panel2"])
    root.option_add("*TCombobox*Listbox.foreground", c["text"])
    root.option_add("*TCombobox*Listbox.selectBackground", c["accent"])
    root.option_add("*TCombobox*Listbox.font", fonts["small"])

    style.configure("TCheckbutton", background=c["bg"], foreground=c["text"],
                    font=fonts["small"])
    style.map("TCheckbutton", background=[("active", c["bg"])])
    style.configure("TRadiobutton", background=c["bg"], foreground=c["text"],
                    font=fonts["small"])
    style.map("TRadiobutton", background=[("active", c["bg"])])
    style.configure("TScale", background=c["bg"], troughcolor=c["panel2"],
                    bordercolor=c["line"])
    style.configure("Vertical.TScrollbar", background=c["panel2"],
                    troughcolor=c["bg"], bordercolor=c["bg"],
                    arrowcolor=c["text_dim"])
    style.configure("Horizontal.TScrollbar", background=c["panel2"],
                    troughcolor=c["bg"], bordercolor=c["bg"],
                    arrowcolor=c["text_dim"])
    style.configure("TNotebook", background=c["bg"], borderwidth=0)
    style.configure("TNotebook.Tab", background=c["panel2"], foreground=c["text_dim"],
                    font=fonts["small"], padding=(10, 4))
    style.map("TNotebook.Tab",
              background=[("selected", c["panel"])],
              foreground=[("selected", c["text"])])
    style.configure("TPanedwindow", background=c["bg"])
    style.configure("TSeparator", background=c["line"])
    style.configure("TProgressbar", background=c["accent"],
                    troughcolor=c["panel2"], bordercolor=c["line"])

    # 音符列表：白底黑字（默认文字就是黑色），选中行用蓝底白字
    style.configure("Notes.Treeview", background=c["list_bg"], foreground=c["list_fg"],
                    fieldbackground=c["list_bg"], font=fonts["ui"], rowheight=20,
                    borderwidth=0, relief="flat")
    style.map("Notes.Treeview",
              background=[("selected", c["accent"])],
              foreground=[("selected", "#ffffff")])
    style.configure("Notes.Treeview.Heading", background=c["panel2"],
                    foreground=c["text"], font=fonts["small"], relief="flat",
                    padding=(4, 2))
    style.map("Notes.Treeview.Heading",
              background=[("active", c["line2"])])
    return style
