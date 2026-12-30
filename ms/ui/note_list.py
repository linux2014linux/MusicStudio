# -*- coding: utf-8 -*-
"""音符列表：把当前片段里的音符排成一张表，支持多选后批量修改音符数据。

与钢琴卷帘共用同一份选中集合（app.selected_notes）：在列表里选中的音符，
卷帘上同时点亮；反过来在卷帘里点音符，列表里对应的行也会选中。
播放时正在发声的行用黄底标出来（与卷帘里的黄色高亮是同一批音符）。

交互：
- 单击某行 → 选中该音符；Ctrl+单击 → 加选；Shift+单击 → 连选；
- 双击某行 → 打开“音符数据…（精确修改）”；
- 选中音符后 ← → 改起点、↑ ↓ 改音高（与卷帘同一套键盘移动），
  Shift+← → 走一拍、Shift+↑ ↓ 走一个八度，按住 Alt 临时按 1 毫秒走；
  列表里的方向键不再换行，换行请用鼠标、滚轮或 PgUp / PgDn；
- 右键 → 与钢琴卷帘完全同一套菜单（音符数据 / 删除 / 禁用启用 / 力度 /
  移调 / 量化 / 时长对齐 / 试听 / 播放头定位 / 单独播放片段）。

列表本身不放任何操作按钮，操作一律走右键菜单（与卷帘保持一致）。
"""

import time

import tkinter as tk
from tkinter import ttk

from ..model import MidiClip, sounding_notes
from .. import gm
from .theme import COLORS, FONTS

# 列定义：(标识, 表头, 宽度, 对齐)
LIST_COLUMNS = (
    ("idx", "#", 44, "center"),
    ("pitch", "音高", 104, "w"),
    ("start", "起点（秒）", 96, "e"),
    ("dur", "时长（秒）", 88, "e"),
    ("vel", "力度", 60, "e"),
    ("state", "发声", 56, "center"),
)


class NoteListView(ttk.Frame):
    """下半部分右侧的音符列表。"""

    def __init__(self, master, app):
        ttk.Frame.__init__(self, master, style="Panel.TFrame")
        self.app = app
        self._rows = {}          # iid -> 音符对象
        self._by_note = {}       # id(音符) -> iid
        self._syncing = False    # 程序在改选中时不回灌，避免来回触发
        self._playing = set()    # 当前正在发声的音符
        self._auto_hold = 0.0    # 用户自己滚过列表后，这段时间内别再自动跟
        self._build()

    # ---------------------------------------------------------------- 建立
    def _build(self):
        bar = ttk.Frame(self, style="Panel.TFrame")
        bar.grid(row=0, column=0, columnspan=2, sticky="ew")

        self.title_var = tk.StringVar(value="音符列表：未选中片段")
        ttk.Label(bar, textvariable=self.title_var, style="Panel.TLabel").pack(
            side="left", padx=(6, 10), pady=3)
        self.info_var = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.info_var, style="Panel.TLabel").pack(
            side="right", padx=8)

        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)

        # style="Notes.Treeview"：白底黑字（默认文字黑色）
        self.tree = ttk.Treeview(self, columns=[c[0] for c in LIST_COLUMNS],
                                 show="headings", selectmode="extended",
                                 style="Notes.Treeview")
        for key, title, width, anchor in LIST_COLUMNS:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, minwidth=40, anchor=anchor,
                             stretch=(key == "pitch"))
        self.tree.grid(row=1, column=0, sticky="nsew")
        self.vbar = ttk.Scrollbar(self, orient="vertical", command=self.tree.yview)
        self.vbar.grid(row=1, column=1, sticky="ns")
        try:
            self.tree.configure(yscrollcommand=self.vbar.set)
        except Exception:
            pass
        try:
            self.tree.tag_configure("playing", background=COLORS["note_playing"],
                                    foreground=COLORS["list_fg"])
        except Exception:
            pass
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        # 用户自己滚过列表 → 先别自动跟，过一会儿再恢复
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            try:
                self.tree.bind(seq, self._on_user_scroll, add="+")
            except Exception:
                pass
        self.tree.bind("<Button-3>", self._on_right)
        self.tree.bind("<Double-Button-1>", self._on_double)
        # 与钢琴卷帘完全同一套键盘移动：← → 改起点、↑ ↓ 改音高；
        # Shift 走一拍 / 一个八度，按住 Alt 临时按 1 毫秒走。
        self.tree.bind("<Left>", lambda e: self._key_nudge(e, -1, 0))
        self.tree.bind("<Right>", lambda e: self._key_nudge(e, 1, 0))
        self.tree.bind("<Up>", lambda e: self._key_nudge(e, 0, 1))
        self.tree.bind("<Down>", lambda e: self._key_nudge(e, 0, -1))
        self.tree.bind("<Shift-Left>", lambda e: self._key_nudge(e, -1, 0, beats=1))
        self.tree.bind("<Shift-Right>", lambda e: self._key_nudge(e, 1, 0, beats=1))
        self.tree.bind("<Shift-Up>", lambda e: self._key_nudge(e, 0, 12))
        self.tree.bind("<Shift-Down>", lambda e: self._key_nudge(e, 0, -12))

    # ---------------------------------------------------------------- 查询
    def clip(self):
        c = self.app.selected_clip
        return c if isinstance(c, MidiClip) else None

    def row_notes(self):
        """列表里当前所有的音符（按行顺序）。"""
        try:
            iids = list(self.tree.get_children())
        except Exception:
            iids = []
        return [self._rows[i] for i in iids if i in self._rows]

    def selected_notes(self):
        """列表里选中的音符。"""
        try:
            iids = self.tree.selection()
        except Exception:
            iids = ()
        if isinstance(iids, str):
            iids = (iids,)
        return [self._rows[i] for i in (iids or ()) if i in self._rows]

    def playing_notes(self):
        """列表里正在发声的音符（黄底那几行）。"""
        return [n for n in self.row_notes() if n in self._playing]

    def is_playing_row(self, note):
        return note in self._playing

    def playing_allowed(self):
        """现在是不是真的在播放（停止/暂停时不标黄）。"""
        try:
            return bool(self.app.transport.playing)
        except Exception:
            return False

    # ---------------------------------------------------------------- 刷新
    def refresh(self):
        """按当前片段重建全部行，并恢复选中与播放高亮。"""
        clip = self.clip()
        self._syncing = True
        try:
            for iid in list(self.tree.get_children()):
                self.tree.delete(iid)
        except Exception:
            pass
        self._rows = {}
        self._by_note = {}
        self._playing = set()
        if clip is None:
            self.title_var.set("音符列表：未选中片段（请在上方时间线里点一个 MIDI 片段）")
            self.info_var.set("")
            self._syncing = False
            return
        notes = sorted(list(clip.notes), key=lambda n: (float(n.start), -int(n.pitch)))
        for i, n in enumerate(notes, 1):
            iid = "n%04d" % i
            try:
                self.tree.insert("", "end", iid=iid,
                                 values=(i, self._pitch_text(n), "%.3f" % n.start,
                                         "%.3f" % n.duration, "%d" % n.velocity,
                                         "开" if n.enabled else "关"))
            except Exception:
                continue
            self._rows[iid] = n
            self._by_note[id(n)] = iid
        self.title_var.set("音符列表：%s（%d 个音符）"
                           % (getattr(clip, "name", "片段"), len(self._rows)))
        # 只有真的在播放时才标黄；停止/暂停时即使播放头停在音符上也保持原色
        if self.playing_allowed():
            self._playing = set(sounding_notes(clip, self.app.transport.position))
        else:
            self._playing = set()
        self._apply_playing_tags()
        self._syncing = False
        self.refresh_selection()
        self._update_info()

    def refresh_selection(self, scroll=False):
        """按 app.selected_notes 把列表里的选中状态刷一遍。

        scroll=True 时，把最后点中的那一行滚进可见区——在卷帘里点音符后，
        列表不但要选中它，还要让人一眼看见它（点哪儿、列表就跟到哪儿）。
        """
        iids = [self._by_note[id(n)] for n in self.app.selected_notes
                if id(n) in self._by_note]
        prev = self._syncing
        self._syncing = True
        try:
            cur = list(self.tree.selection() or ())
            if cur:
                self.tree.selection_remove(*cur)
            if iids:
                self.tree.selection_set(*iids)
        except Exception:
            pass
        self._syncing = prev
        if scroll and iids:
            self.scroll_to_row(iids[-1])
        self._update_info()
        return iids

    def scroll_to_row(self, iid):
        """把某一行滚进可见区（滚动条随之移动）。"""
        if not iid:
            return
        try:
            self.tree.see(iid)
        except Exception:
            pass

    def scroll_to_note(self, note):
        """把某个音符所在的行滚进可见区。"""
        self.scroll_to_row(self._by_note.get(id(note)))

    def update_note_rows(self, notes):
        """不重建整张表，只把给定音符所在行的数值重写一遍。

        卷帘里拖动 / 改时长时用它做实时跟随，省去整表重建与滚动位置丢失。
        """
        for n in list(notes or ()):
            iid = self._by_note.get(id(n))
            if not iid:
                continue
            try:
                rec = self.tree.item(iid) or {}
                idx = (rec.get("values") or ("",))[0]
            except Exception:
                idx = ""
            try:
                self.tree.item(iid, values=(idx, self._pitch_text(n),
                                            "%.3f" % n.start, "%.3f" % n.duration,
                                            "%d" % n.velocity,
                                            "开" if n.enabled else "关"))
            except Exception:
                pass
        self._update_info()

    def set_play_position(self, pos):
        """播放位置变化：只把“正在发声”的行加上黄底，其余恢复，不重建整张表。"""
        clip = self.clip()
        now = set(sounding_notes(clip, pos)) if clip is not None else set()
        prev = self._playing
        self._playing = now
        changed = now ^ prev
        for n in changed:
            iid = self._by_note.get(id(n))
            if not iid:
                continue
            try:
                self.tree.item(iid, tags=("playing",) if n in now else ())
            except Exception:
                pass
        if changed:
            self._update_info()
        # 播放时滚动条跟着发声的那几行实时走
        self._auto_scroll(pos)

    def _auto_scroll(self, pos):
        """播放中把发声行滚进可见区，滚动条随之实时移动。

        有音符在响 → 跟到最后一个发声音符；音符之间的空隙 → 停在
        "最后一个已经开始的音符"那一行，让视线一直贴着音乐走。
        用户刚自己滚过列表的 2 秒内不抢滚动条。
        """
        if time.monotonic() < self._auto_hold:
            return
        clip = self.clip()
        if clip is None:
            return
        rows = self.row_notes()
        target = None
        playing = [n for n in rows if n in self._playing]
        if playing:
            target = max(playing, key=lambda n: (float(n.start), int(n.pitch)))
        else:
            rel = float(pos) - float(clip.start)
            for n in rows:
                if float(n.start) <= rel:
                    target = n
                else:
                    break
        if target is None:
            return
        iid = self._by_note.get(id(target))
        if not iid:
            return
        try:
            self.tree.see(iid)
        except Exception:
            pass

    def _on_user_scroll(self, event=None):
        """用户自己在列表里滚过：短时间内别再自动跟，免得刚滚开就被拽回去。"""
        self._auto_hold = time.monotonic() + 2.0
        return None

    def clear_playing(self):
        """停止/暂停后清掉黄底（音符已经不再发声了）。"""
        if not self._playing:
            return
        prev = self._playing
        self._playing = set()
        for n in prev:
            iid = self._by_note.get(id(n))
            if not iid:
                continue
            try:
                self.tree.item(iid, tags=())
            except Exception:
                pass
        self._update_info()

    def _apply_playing_tags(self):
        for iid, n in self._rows.items():
            try:
                self.tree.item(iid, tags=("playing",) if n in self._playing else ())
            except Exception:
                pass

    def _pitch_text(self, note):
        name = gm.pitch_to_name(note.pitch)
        if self.app.current_track_is_drum():
            drum = gm.drum_note_label(note.pitch)
            if drum:
                return "%s（%d）" % (drum, note.pitch)
        return "%s（%d）" % (name, note.pitch)

    def _update_info(self):
        if self.clip() is None:
            self.info_var.set("")
            return
        sel = len(self.selected_notes())
        text = "共 %d 行" % len(self._rows)
        if sel:
            text += "，选中 %d 行" % sel
        if self._playing:
            text += " · 正在发声 %d" % len(self._playing)
        self.info_var.set(text)

    # ---------------------------------------------------------------- 事件
    def _on_select(self, event=None):
        if self._syncing:
            return
        notes = self.selected_notes()
        same = (set(id(n) for n in notes)
                == set(id(n) for n in self.app.selected_notes))
        self.app.selected_notes = list(notes)
        try:
            self.app.roll.redraw()
        except Exception:
            pass
        # 只有用户自己真的在列表里改了选中（而非程序同步选中）才让卷帘跟着定位，
        # 否则卷帘点音符后列表的程序性选中会把卷帘又拽着滚一次。
        if not same and notes:
            try:
                self.app.focus_note_in_roll(notes)
            except Exception:
                pass
        self._update_info()

    def _on_double(self, event):
        notes = self.selected_notes()
        if not notes:
            return
        self.app.note_data_dialog(notes[0] if len(notes) == 1 else None)

    def _key_nudge(self, event, dt_sign=0, dp=0, beats=0):
        """方向键移动选中音符（与钢琴卷帘走同一段实现）。"""
        return self.app.nudge_from_key(event, dt_sign, dp, beats)

    def _on_right(self, event):
        clip = self.clip()
        if clip is None:
            return
        iid = None
        try:
            iid = self.tree.identify_row(event.y)
        except Exception:
            iid = None
        cur = list(self.tree.selection() or ())
        if iid and iid not in cur:
            self._syncing = True
            try:
                self.tree.selection_set(iid)
            except Exception:
                pass
            self._syncing = False
            self.app.selected_notes = list(self.selected_notes())
            try:
                self.app.roll.redraw()
            except Exception:
                pass
            self._update_info()

        # 与钢琴卷帘共用同一套菜单（app.build_note_menu），项与顺序完全一致
        self._popup(self.app.build_note_menu(), event)

    def _seek_to_first_selected(self):
        """兼容旧调用：把播放头移到第一个选中音符（与卷帘共用同一段实现）。"""
        self.app.seek_to_first_selected_note()

    def _popup(self, menu, event):
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass


# 保留一个可被界面层引用的字体/配色入口，方便将来统一调整
def list_fonts():
    return FONTS, COLORS
