# -*- coding: utf-8 -*-
"""钢琴卷帘：编辑当前选中片段的音符。

交互：
- 空白处单击 → 移动编辑光标；双击 → 新增音符；
- 单击音符 → 选中，Ctrl+单击 → 加选；
- 拖动音符 → 同时改音高与时间（按网格吸附）；拖右边缘 → 只改时长；
- 选中音符后 ← → 改起点（走一格）、↑ ↓ 改音高（半音），
  Shift+← → 走一拍、Shift+↑ ↓ 走一个八度，按住 Alt 临时按 1 毫秒走；
- 右键音符 → 与音符列表完全同一套菜单（音符数据 / 删除 / 禁用 / 力度 /
  移调 / 量化 / 时长对齐 / 试听 / 播放头定位 / 单独播放片段）；
- 滚轮 → 上下移动音域，Shift+滚轮 → 左右滚动，Ctrl+滚轮 → 缩放。

工具条上只留标题与状态显示：换音色改到上方时间线的轨头下拉，
整体升降调、禁用/删除、单独播放等操作一律走菜单（轨头右键或本视图右键）。
"""

import math

import tkinter as tk
from tkinter import ttk, messagebox

from ..model import MidiClip, Note, DRUM_CHANNEL, sounding_notes
from .. import gm
from .theme import COLORS, FONTS

KEY_W = 54           # 左侧钢琴键盘宽度
RULER_H = 32         # 顶部小节条高度（放大以显示清晰的时间刻度）
EDGE_GRAB = 6        # 音符右边缘命中宽度
BTN_STYLE = "TButton"
FINE_STEP = 0.001    # 自由微调的最小步长（1 毫秒）：精度选“自由”或按住 Alt 时用


def _alt_down(state):
    """事件里有没有按住 Alt。

    Windows 与 X11 报告的掩码不一样（0x20000 / 0x0008），两个都认；
    拿不准、或事件里没带 state 时按“没按”处理。
    """
    try:
        return bool(int(state) & (0x0008 | 0x20000))
    except (TypeError, ValueError):
        return False


def _fmt_time(t):
    """把秒数写成 m:ss.s，用在标尺与拖动条上的时间刻度。"""
    t = max(0.0, float(t))
    m = int(t // 60)
    sec = t - m * 60
    if sec >= 59.95:
        m += 1
        sec = 0.0
    return "%d:%04.1f" % (m, sec)


class RollView(ttk.Frame):
    """下半部分的音符编辑器。"""

    def __init__(self, master, app):
        ttk.Frame.__init__(self, master)
        self.app = app
        self.px_per_second = 132.0
        self.offset_t = 0.0
        self.row_h = 13
        self.high_pitch = 96          # 画布最上面一行对应的音高
        self.low_pitch = 96
        self.offset_y = 0.0
        self.cursor_t = 0.0
        self._drag = None
        self._note_items = {}      # 音符 -> 画布条目 id（播放高亮只改颜色，不重建）
        self._playing = set()      # 当前正在发声的音符
        self._build()

    # ---------------------------------------------------------------- 建立
    def _build(self):
        c = COLORS
        bar = ttk.Frame(self, style="Panel.TFrame")
        bar.grid(row=0, column=0, columnspan=2, sticky="ew")

        self.title_var = tk.StringVar(value="未选中片段（请在上方时间线里点一个 MIDI 片段）")
        ttk.Label(bar, textvariable=self.title_var, style="Panel.TLabel").pack(
            side="left", padx=(6, 10), pady=3)

        # 卷帘自己的横向缩放：放大后很短的音符也能点中；也可以按 Ctrl+滚轮缩放
        ttk.Button(bar, text="－", width=3, style="Tool.TButton",
                   command=lambda: self.zoom(-1)).pack(side="left", padx=(0, 2), pady=2)
        ttk.Button(bar, text="＋", width=3, style="Tool.TButton",
                   command=lambda: self.zoom(1)).pack(side="left", padx=(0, 2), pady=2)
        ttk.Button(bar, text="适合片段", width=9, style="Tool.TButton",
                   command=self.fit_clip_zoom).pack(side="left", padx=(0, 8), pady=2)

        self.info_var = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.info_var, style="Panel.TLabel").pack(
            side="right", padx=8)

        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.canvas = tk.Canvas(self, background=c["roll_bg"], highlightthickness=0,
                                bd=0, takefocus=1)
        self.canvas.grid(row=1, column=0, sticky="nsew")
        self.vbar = ttk.Scrollbar(self, orient="vertical", command=self._on_vbar)
        self.vbar.grid(row=1, column=1, sticky="ns")
        self.hbar = ttk.Scrollbar(self, orient="horizontal", command=self._on_hbar)
        self.hbar.grid(row=2, column=0, sticky="ew")

        self.canvas.bind("<Configure>", lambda e: self.redraw())
        self.canvas.bind("<Button-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Button-3>", self._on_right)
        self.canvas.bind("<Double-Button-1>", self._on_double)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Shift-MouseWheel>", self._on_wheel_h)
        self.canvas.bind("<Button-4>", lambda e: self._scroll_v(-1))
        self.canvas.bind("<Button-5>", lambda e: self._scroll_v(1))
        # 键盘移动选中音符：← → 改起点（一格）、↑ ↓ 改音高（半音）；
        # Shift 加重（左右走一拍、上下走八度）；按住 Alt 临时按 1 毫秒走。
        self.canvas.bind("<Left>", lambda e: self._key_nudge(e, -1, 0))
        self.canvas.bind("<Right>", lambda e: self._key_nudge(e, 1, 0))
        self.canvas.bind("<Up>", lambda e: self._key_nudge(e, 0, 1))
        self.canvas.bind("<Down>", lambda e: self._key_nudge(e, 0, -1))
        self.canvas.bind("<Shift-Left>", lambda e: self._key_nudge(e, -1, 0, beats=1))
        self.canvas.bind("<Shift-Right>", lambda e: self._key_nudge(e, 1, 0, beats=1))
        self.canvas.bind("<Shift-Up>", lambda e: self._key_nudge(e, 0, 12))
        self.canvas.bind("<Shift-Down>", lambda e: self._key_nudge(e, 0, -12))

    # ---------------------------------------------------------------- 尺寸
    def _width(self):
        try:
            return max(1, self.canvas.winfo_width())
        except Exception:
            return 800

    def _height(self):
        try:
            return max(1, self.canvas.winfo_height())
        except Exception:
            return 300

    def clip(self):
        c = self.app.selected_clip
        return c if isinstance(c, MidiClip) else None

    # ---------------------------------------------------------------- 坐标
    def time_to_x(self, t):
        return KEY_W + (float(t) - self.offset_t) * self.px_per_second

    def x_to_time(self, x):
        return self.offset_t + (float(x) - KEY_W) / self.px_per_second

    def pitch_to_y(self, pitch):
        return RULER_H + (self.high_pitch - int(pitch)) * self.row_h - self.offset_y

    def y_to_pitch(self, y):
        """屏幕 y → 音高。

        必须与 _draw_notes / _draw_keyboard 的画法一致：音高 p 的那一行画在
        pitch_to_y(p + 1) 到 pitch_to_y(p) 之间，所以 y 落在哪一行，
        返回的就是画在那一行的音高（原来偏下一格，导致点音符选不中）。
        """
        row = math.floor((y - RULER_H + self.offset_y) / self.row_h)
        pitch = int(self.high_pitch) - int(row) - 1
        return max(0, min(127, pitch))

    def snap_time(self, value):
        if self.app.snap_on:
            return self.app.project.snap_time(value) if hasattr(self.app.project, "snap_time") else value
        return max(0.0, float(value))

    # ---------------------------------------------------------------- 绘制
    def redraw(self):
        try:
            self.canvas.delete("all")
        except Exception:
            return
        self._draw_ruler()
        self._draw_grid()
        clip = self.clip()
        if clip is not None:
            # 只有真的在播放时才标黄；停止/暂停时即使播放头停在音符上也不标
            if bool(getattr(self.app.transport, "playing", False)):
                self._playing = set(self.playing_notes())
            else:
                self._playing = set()
            self._draw_notes(clip)
        else:
            self._playing = set()
        self._draw_keyboard()
        self._draw_playhead(clip)
        self._draw_loop_region()
        self._update_scrollbars()
        self._update_title(clip)

    def _ruler_ticks(self):
        """标尺刻度：返回 [(t, beat_index, is_bar, show_seconds)]。

        顶部标尺与音符区网格线都用这一份结果，两者永远同源，
        不会出现“刻度按一个比例画、网格线又按另一个比例画”的偏差。
        """
        p = self.app.project
        beat = p.seconds_per_beat()
        bpb = p.beats_per_bar()
        bar = beat * bpb
        step = beat
        if self.px_per_second * beat < 12:
            step = bar
        if self.px_per_second * bar < 42:
            mult = 1
            while self.px_per_second * bar * mult < 42:
                mult *= 2
            step = bar * mult
        w = self._width()
        t_end = self.x_to_time(w) + 0.5
        n0 = int(math.floor(self.offset_t / step)) - 1
        n1 = int(math.ceil(t_end / step)) + 1
        out = []
        for i in range(n0, n1 + 1):
            t = i * step
            if t < -1e-9:
                continue
            x = self.time_to_x(max(0.0, t))
            if x < KEY_W or x > w:
                continue
            beat_index = int(round(t / beat))
            is_bar = (beat_index % bpb == 0)
            if step == bar:
                is_bar = True
            out.append((t, beat_index, bool(is_bar), step == bar))
        return out

    def _draw_ruler(self):
        """音符栏顶部标尺：小节线 + 小节号 + 秒数，刻度清晰可读。"""
        cv = self.canvas
        c = COLORS
        w = self._width()
        bpb = self.app.project.beats_per_bar()
        cv.create_rectangle(0, 0, w, RULER_H, fill=c["ruler_bg"], outline="")
        cv.create_line(0, RULER_H - 1, w, RULER_H - 1, fill=c["line2"])
        for t, beat_index, is_bar, _sec in self._ruler_ticks():
            x = self.time_to_x(max(0.0, t))
            if is_bar:
                cv.create_line(x, 13, x, RULER_H, fill=c["ruler_tick_strong"])
                cv.create_text(x + 3, 3, text="%d 小节" % (beat_index // bpb + 1),
                               anchor="nw", fill=c["ruler_text"], font=FONTS["ruler"])
                cv.create_text(x + 3, RULER_H - 3, text=_fmt_time(t), anchor="sw",
                               fill=c["ruler_sec"], font=FONTS["ruler"])
            else:
                cv.create_line(x, RULER_H - 9, x, RULER_H, fill=c["ruler_tick"])

    def _draw_grid(self):
        cv = self.canvas
        c = COLORS
        w = self._width()
        top = RULER_H
        h = self._height()
        cv.create_rectangle(0, top, w, h, fill=c["roll_bg"], outline="")
        t_end = self.x_to_time(w)
        # 最细一层：当前量化网格（音符时长吸到哪一格，一眼可核；太密就不画）
        step = self.app.project.grid_step()
        if step and self.px_per_second * step >= 9.0:
            n0 = int(math.floor(self.offset_t / step)) - 1
            n1 = int(math.ceil(t_end / step)) + 1
            for i in range(n0, n1 + 1):
                t = i * step
                if t < -1e-9:
                    continue
                x = self.time_to_x(max(0.0, t))
                if x < KEY_W or x > w:
                    continue
                cv.create_line(x, top, x, h, fill=c["grid"])
        # 拍 / 小节线：与顶部标尺共用同一份刻度，刻度和网格线一一对齐
        for t, _idx, is_bar, _sec in self._ruler_ticks():
            x = self.time_to_x(max(0.0, t))
            cv.create_line(x, top, x, h, fill=c["bar"] if is_bar else c["beat"])

    def _draw_notes(self, clip):
        cv = self.canvas
        c = COLORS
        w = self._width()
        h = self._height()
        drum = self.app.current_track_is_drum()
        self._note_items = {}
        for n in clip.notes:
            y0 = self.pitch_to_y(n.pitch + 1)
            y1 = self.pitch_to_y(n.pitch)
            if y1 < RULER_H or y0 > h:
                continue
            # 卷帘统一用工程绝对时间轴：音符的时间 = 片段起点 + 片段内偏移
            x0 = self.time_to_x(clip.start + n.start)
            x1 = self.time_to_x(clip.start + n.start + n.duration)
            if x1 < KEY_W or x0 > w:
                continue
            x0 = max(x0, KEY_W)
            color = self.note_fill_color(n, drum)
            item = cv.create_rectangle(x0, y0 + 1, max(x0 + 2, x1), y1 - 1,
                                       fill=color,
                                       outline=self.note_outline_color(n))
            self._note_items[id(n)] = item
            if x1 - x0 > 26:
                text = gm.drum_note_label(n.pitch) if drum else ""
                if text:
                    cv.create_text(x0 + 4, (y0 + y1) / 2.0, text=text, anchor="w",
                                   fill="#101114", font=FONTS["tiny"])
        # 编辑光标
        xc = self.time_to_x(self.cursor_t)
        if KEY_W <= xc <= w:
            cv.create_line(xc, RULER_H, xc, h, fill=c["accent2"], dash=(3, 3))

    def note_fill_color(self, note, drum=None):
        """一个音符该填什么颜色：正在发声的音符优先显示黄色高亮。"""
        c = COLORS
        if not bool(getattr(note, "enabled", True)):
            return c["note_disabled"]
        if note in self._playing:
            return c["note_playing"]
        if note in self.app.selected_notes:
            return c["note_sel"]
        if drum is None:
            drum = self.app.current_track_is_drum()
        return c["note_drum"] if drum else c["note"]

    def note_outline_color(self, note):
        """正在发声的音符再描一圈白边，与“选中”的黄色分得开。"""
        if bool(getattr(note, "enabled", True)) and note in self._playing:
            return "#ffffff"
        return COLORS["line2"]

    def playing_notes(self, pos=None):
        """当前时刻正在发声的音符（禁用音符不算）。"""
        clip = self.clip()
        if clip is None:
            return []
        if pos is None:
            pos = self.app.transport.position
        return sounding_notes(clip, pos)

    def set_play_position(self, pos):
        """播放位置变化：只把“正在发声”的音符改成黄色，别的音符恢复原色。

        不重建画布条目、也不动视图偏移，所以画面不会闪、也不会跟着播放头平移。
        """
        clip = self.clip()
        now = set(self.playing_notes(pos)) if clip is not None else set()
        prev = self._playing
        self._playing = now
        for n in (now ^ prev):
            item = self._note_items.get(id(n))
            if item is None:
                continue
            try:
                self.canvas.itemconfigure(item, fill=self.note_fill_color(n),
                                          outline=self.note_outline_color(n))
            except Exception:
                pass

    def clear_playing(self):
        """停止/暂停后清掉黄色高亮（音符已经不再发声了）。"""
        if not self._playing:
            return
        prev = self._playing
        self._playing = set()
        for n in prev:
            item = self._note_items.get(id(n))
            if item is None:
                continue
            try:
                self.canvas.itemconfigure(item, fill=self.note_fill_color(n),
                                          outline=self.note_outline_color(n))
            except Exception:
                pass

    def _notify_selection(self):
        """把卷帘里的选中情况同步给音符列表（列表跟着选中并滚动到该行）。"""
        try:
            self.app.sync_note_selection(from_roll=True)
        except Exception:
            pass

    def _notify_note_data(self, notes):
        """把被改动的音符的数据实时同步给列表（拖动中列表数值随之变化）。"""
        try:
            self.app.sync_note_data(notes)
        except Exception:
            pass

    def ensure_note_visible(self, note, margin=0.35):
        """把某个音符滚进卷帘可见区（横向与纵向都照顾到）。"""
        clip = self.clip()
        if clip is None or note is None:
            return
        vis = self._visible_seconds()
        t = float(clip.start) + float(note.start)
        if t < self.offset_t or t > self.offset_t + vis:
            self.offset_t = max(0.0, t - vis * margin)
        top = RULER_H
        bottom = max(RULER_H + 1, self._height())
        y_for_low = self.pitch_to_y(int(note.pitch) + 1)
        y_for_high = self.pitch_to_y(int(note.pitch))
        if y_for_low < top or y_for_high > bottom:
            target = RULER_H + max(1.0, bottom - RULER_H) * 0.5
            offset_y = (RULER_H + (int(self.high_pitch) - int(note.pitch)) * self.row_h
                        - target)
            total = max(1.0, 128 * self.row_h)
            self.offset_y = max(0.0, min(max(0.0, total - self.row_h * 12), offset_y))
        self.redraw()

    def _draw_keyboard(self):
        cv = self.canvas
        c = COLORS
        h = self._height()
        first = self.y_to_pitch(h) - 1
        last = self.y_to_pitch(RULER_H) + 1
        for pitch in range(max(0, first), min(127, last) + 1):
            y0 = self.pitch_to_y(pitch + 1)
            y1 = self.pitch_to_y(pitch)
            if y1 < RULER_H or y0 > h:
                continue
            black = (pitch % 12) in (1, 3, 6, 8, 10)
            fill = c["piano_black"] if black else c["piano_white"]
            width = int(KEY_W * 0.58) if black else KEY_W
            cv.create_rectangle(0, y0, width, y1, fill=fill, outline=c["line"])
            if not black and pitch % 12 == 0:
                cv.create_text(KEY_W - 4, (y0 + y1) / 2.0,
                               text=gm.pitch_to_name(pitch), anchor="e",
                               fill=c["line2"], font=FONTS["tiny"])
        cv.create_rectangle(0, RULER_H, KEY_W, h, outline=c["line2"], fill="")

    def _draw_playhead(self, clip=None):
        if clip is None:
            clip = self.clip()
        if clip is None:
            return
        x = self.time_to_x(self.app.transport.position)
        if KEY_W <= x <= self._width():
            self.canvas.create_line(x, RULER_H, x, self._height(),
                                    fill=COLORS["playhead"], width=2, tags="playhead")

    def redraw_playhead(self):
        """只更新播放头，不重建画布条目、也不改视图偏移。"""
        clip = self.clip()
        if clip is None:
            try:
                self.canvas.delete("playhead")
            except Exception:
                pass
            return
        x = self.time_to_x(self.app.transport.position)
        inside = KEY_W <= x <= self._width()
        try:
            items = self.canvas.find_withtag("playhead")
        except Exception:
            items = []
        if items:
            if inside:
                try:
                    self.canvas.coords(items[0], x, RULER_H, x, self._height())
                except Exception:
                    self._draw_playhead()
            else:
                try:
                    self.canvas.delete("playhead")
                except Exception:
                    pass
            return
        if inside:
            self._draw_playhead()

    def follow_playhead(self, t):
        """播放跟随：卷帘视图随时间实时向左滚动，播放头固定在可视区约 1/3 处。"""
        vis = self._visible_seconds()
        target = float(t) - vis * 0.33
        if target < 0.0:
            target = 0.0
        if abs(target - self.offset_t) * self.px_per_second < 1.0:
            return
        self.offset_t = target
        self.redraw()

    def _draw_loop_region(self):
        p = self.app.project
        clip = self.clip()
        if not p.loop_enabled or clip is None:
            return
        x0 = max(KEY_W, self.time_to_x(p.loop_start))
        x1 = max(KEY_W, self.time_to_x(p.loop_end))
        self.canvas.create_rectangle(x0, RULER_H - 5, x1, RULER_H - 1,
                                     fill=COLORS["loop"], outline="")

    def _update_title(self, clip):
        if clip is None:
            self.title_var.set("未选中片段（请在上方时间线里点一个 MIDI 片段）")
            self.info_var.set("")
            return
        self.title_var.set("片段：%s（起点 %.2f 秒，长 %.2f 秒%s）" % (
            clip.name, clip.start, clip.length,
            "，循环 %d 份" % clip.loop_count if clip.loop_count > 1 else ""))
        self.info_var.set("音符 %d 个，选中 %d 个" % (len(clip.notes), len(self.app.selected_notes)))

    def _hspan(self):
        """横向滚动条的总跨度（秒）：内容时长加一点裕量，保证滑块始终可拖。"""
        vis = self._visible_seconds()
        return max(1.0, float(self.app.project.duration) + 4.0, vis * 1.2)

    def _update_scrollbars(self):
        try:
            span = self._hspan()
            self.hbar.set(min(1.0, self.offset_t / span),
                          min(1.0, (self.offset_t + self._visible_seconds()) / span))
            total = max(1.0, 128 * self.row_h)
            self.vbar.set(min(1.0, self.offset_y / total),
                          min(1.0, (self.offset_y + self._height()) / total))
        except Exception:
            pass

    def _visible_seconds(self):
        return max(0.5, (self._width() - KEY_W) / self.px_per_second)

    def pan_to_time(self, t, center=True):
        """把时间轴平移到某个时刻（center=True 时该时刻落在视图中间）。"""
        vis = self._visible_seconds()
        span = max(1e-6, self._hspan())
        off = float(t) - (vis * 0.5 if center else 0.0)
        self.offset_t = max(0.0, min(max(0.0, span - vis), off))
        self.redraw()

    # ---------------------------------------------------------------- 滚动
    def _on_vbar(self, *args):
        total = 128 * self.row_h
        if args[0] == "moveto":
            self.offset_y = float(args[1]) * total
        elif args[0] == "scroll":
            self._scroll_v(1 if args[2] == "units" else 10)
        self.offset_y = max(0.0, min(max(0.0, total - self.row_h * 12), self.offset_y))
        self.redraw()

    def _on_hbar(self, *args):
        span = self._hspan()
        if args[0] == "moveto":
            self.offset_t = float(args[1]) * span
        elif args[0] == "scroll":
            n = 1 if args[2] == "units" else 10
            self.offset_t += (n if args[1] == "scroll" else -n) * 0.1 * self._visible_seconds()
        self.offset_t = max(0.0, self.offset_t)
        self.redraw()

    def _scroll_v(self, direction):
        total = 128 * self.row_h
        self.offset_y = max(0.0, min(max(0.0, total - self.row_h * 12),
                                     self.offset_y + direction * self.row_h * 4))
        self.redraw()

    def _on_wheel(self, event):
        if event.state & 0x0004:
            self.zoom(event.delta, anchor_x=event.x)
            return
        self._scroll_v(-1 if event.delta > 0 else 1)

    def _on_wheel_h(self, event):
        self.offset_t = max(0.0, self.offset_t - event.delta / (2.0 * self.px_per_second))
        self.redraw()

    def zoom(self, delta, anchor_x=None):
        """横向缩放：anchor_x 给定时以该像素为锚点（鼠标指哪就缩在哪）。"""
        factor = 1.15 if delta > 0 else 0.87
        if anchor_x is None:
            anchor_x = KEY_W + 200
        before = self.x_to_time(anchor_x)
        self.px_per_second = max(8.0, min(1200.0, self.px_per_second * factor))
        after = self.x_to_time(anchor_x)
        self.offset_t = max(0.0, self.offset_t + (before - after))
        self.redraw()

    def set_zoom(self, scale):
        self.px_per_second = max(8.0, min(1200.0, float(scale)))
        self.redraw()

    def fit_clip_zoom(self):
        """把卷帘缩放调到刚好放下整个当前片段，便于看清/点选很短的音符。"""
        clip = self.clip()
        if clip is None:
            try:
                self.app._set_status("请先在上方时间线里选中一个 MIDI 片段")
            except Exception:
                pass
            return
        span = max(0.25, float(clip.length))
        usable = max(80.0, float(self._width()) - KEY_W)
        self.px_per_second = max(8.0, min(1200.0, usable / span))
        self.offset_t = max(0.0, float(clip.start))
        self.redraw()
        try:
            self.app._set_status("卷帘已缩放到适合当前片段（%d 像素/秒）"
                                 % int(round(self.px_per_second)))
        except Exception:
            pass

    def focus_first_note(self):
        """把视图移到片段的第一个音符处：横向对齐它的起点，纵向对齐它的音高。

        片段里没有音符时退回到片段起点，避免卷帘停在“一片空白”。
        """
        clip = self.clip()
        if clip is None:
            return
        notes = list(getattr(clip, "notes", []) or [])
        if not notes:
            self.offset_t = max(0.0, float(clip.start) - 0.4)
            self.redraw()
            return
        first = min(notes, key=lambda n: (float(n.start), -int(n.pitch)))
        self.offset_t = max(0.0, float(clip.start) + float(first.start) - 0.3)
        height = self._height()
        target = RULER_H + max(1.0, float(height - RULER_H)) * 0.45
        offset_y = (RULER_H + (int(self.high_pitch) - int(first.pitch)) * self.row_h
                    - target)
        total = max(1.0, 128 * self.row_h)
        self.offset_y = max(0.0, min(max(0.0, total - self.row_h * 12), offset_y))
        self.redraw()

    def scroll_to_clip(self):
        """兼容旧调用：把卷帘移到片段的第一个音符处。"""
        self.focus_first_note()

    # ---------------------------------------------------------------- 命中
    def note_at(self, t, pitch):
        clip = self.clip()
        if clip is None:
            return None
        for n in clip.notes:
            # t 是工程绝对时间；音符存的是片段内偏移，比较前折上片段起点
            if n.pitch == int(pitch) and (clip.start + n.start) <= t <= (
                    clip.start + n.start + n.duration):
                return n
        return None

    def note_at_xy(self, x, y):
        clip = self.clip()
        if clip is None or x < KEY_W:
            return None
        return self.note_at(self.x_to_time(x), self.y_to_pitch(y))

    def _key_nudge(self, event, dt_sign=0, dp=0, beats=0):
        """方向键移动选中的音符：← → 改起点、↑ ↓ 改音高。

        具体走 app.nudge_from_key（与音符列表用的是同一段实现），保证两个视图
        的手感、步长与撤销行为完全一致。
        """
        if self.clip() is None:
            self.app._set_status("先在时间线里点一个 MIDI 片段")
            return "break"
        return self.app.nudge_from_key(event, dt_sign, dp, beats)

    # ---------------------------------------------------------------- 交互
    def _on_press(self, event):
        try:
            self.canvas.focus_set()
        except Exception:
            pass
        x, y = event.x, event.y
        if x >= KEY_W and y < RULER_H:
            # 点/拖时间标尺 → 把播放头定位到该时刻，与上方音轨栏一致
            self._drag = {"mode": "ruler"}
            self.app.set_playhead(max(0.0, self.x_to_time(x)))
            return
        clip = self.clip()
        if clip is None:
            return
        if x < KEY_W:
            return
        n = self.note_at_xy(x, y)
        additive = bool(event.state & 0x0004)     # Ctrl
        if n is None:
            self.cursor_t = max(0.0, self.snap_time(self.x_to_time(x)))
            self._drag = {"mode": "cursor"}
            if not additive:
                self.app.selected_notes = []
            self._notify_selection()
            self.redraw()
            return
        if additive:
            if n in self.app.selected_notes:
                self.app.selected_notes.remove(n)
            else:
                self.app.selected_notes.append(n)
        else:
            if n not in self.app.selected_notes:
                self.app.selected_notes = [n]
        on_edge = ((self.time_to_x(clip.start + n.start + n.duration) - x) <= EDGE_GRAB
                   and n in self.app.selected_notes)
        mode = "resize" if on_edge else "move"
        drag = {
            "mode": mode,
            "note": n, "start_x": x, "start_y": y,
            "orig_start": n.start, "orig_dur": n.duration, "orig_pitch": n.pitch,
            "moved": False, "notes": list(self.app.selected_notes),
            "orig": [(m, m.start, m.duration, m.pitch) for m in self.app.selected_notes],
            # 拖动前先留一份快照：真的动了才在松手时写进撤销栈（Ctrl+Z 可还原）
            "snapshot": self._snapshot(),
        }
        if mode == "resize" and self.app.ripple_enabled():
            # 涟漪编辑：先把“排在这个音符后面”的其它音符按原起点记下来，
            # 改时长时它们跟着平移同样的差值（按原终点判断，边拖边算也不会越走越远）
            drag["after"] = [(m, float(m.start)) for m in clip.notes
                             if m is not n
                             and float(m.start) >= (n.start + n.duration) - 1e-9]
        self._drag = drag
        if _alt_down(getattr(event, "state", 0)):
            self.app._set_status("按住 Alt 拖动：自由微调（不吸附网格，按 1 毫秒移动）")
        self._notify_selection()
        self.redraw()

    def _on_drag(self, event):
        d = self._drag
        if not d:
            return
        if d.get("mode") == "ruler":
            # 标尺上按住拖动：连续定位播放头（与上方音轨栏一致），不平移时间轴
            self.app.set_playhead(max(0.0, self.x_to_time(event.x)))
            return
        clip = self.clip()
        if clip is None:
            return
        if d["mode"] == "cursor":
            self.cursor_t = max(0.0, self.snap_time(self.x_to_time(event.x)))
            self.redraw()
            return
        dx_t = (event.x - d["start_x"]) / self.px_per_second
        dy_p = -int(round((event.y - d["start_y"]) / self.row_h))
        fine = _alt_down(getattr(event, "state", 0)) or self.app.drag_free()
        if d["mode"] == "resize":
            n = d["note"]
            new_dur = max(0.02, d["orig_dur"] + dx_t)
            if fine:
                # 自由微调：只看鼠标，落点取到 1 毫秒
                new_dur = max(0.02, round(new_dur / FINE_STEP) * FINE_STEP)
            else:
                new_dur = max(0.02, self.snap_time(new_dur))
            n.duration = new_dur
            after = d.get("after")
            if after:
                # 涟漪编辑：后续音符实时跟着平移同样的差值（按按下时记下的原起点算）
                delta = new_dur - d["orig_dur"]
                for m, o_start in after:
                    m.start = max(0.0, o_start + delta)
                self.app.fit_clip_to_notes(clip)
                self._notify_note_data([n] + [m for m, _s in after])
                # 边拖边把“谁在让位、让了多少”写进状态栏，实时跟随看得见
                try:
                    self.app._set_status("涟漪：后面 %d 个音符跟着平移 %+.3f 秒"
                                         % (len(after), delta))
                except Exception:
                    pass
            else:
                self._notify_note_data([n])
            d["moved"] = True
            self.redraw()
            return
        # 整体拖动选中的音符
        dt = dx_t
        if fine:
            dt = round(dt / FINE_STEP) * FINE_STEP
        else:
            step = self.app.project.grid_step() if self.app.snap_on else None
            if step:
                dt = round(dt / step) * step
        for note, o_start, o_dur, o_pitch in d["orig"]:
            note.start = max(0.0, o_start + dt)
            note.pitch = max(0, min(127, o_pitch + dy_p))
        d["moved"] = True
        self._notify_note_data(list(d.get("notes") or []))
        self.redraw()

    def _on_release(self, event):
        d = self._drag
        self._drag = None
        if d and d.get("mode") in ("move", "resize") and d.get("moved"):
            try:
                self.app.commit_note_drag(d.get("snapshot"))
            except Exception:
                pass
            self.app.on_project_changed("音符已修改")

    def _snapshot(self):
        """拍一份工程快照，供拖动结束后写进撤销栈。"""
        try:
            return self.app.project.snapshot()
        except Exception:
            return None

    def _on_double(self, event):
        """双击音符 → 打开“音符数据…”（与音符列表一致）；双击空白 → 新增音符。"""
        clip = self.clip()
        if clip is None or event.x < KEY_W:
            return
        note = self.note_at_xy(event.x, event.y)
        if note is not None:
            if note not in self.app.selected_notes:
                self.app.selected_notes = [note]
                self._notify_selection()
            self.app.note_data_dialog(note)
            return
        t = max(0.0, self.snap_time(self.x_to_time(event.x)) - float(clip.start))
        pitch = max(0, min(127, self.y_to_pitch(event.y)))
        default_dur = self.app.project.grid_step() or 0.25
        self.app.add_note(clip, pitch, t, default_dur)

    def _on_right(self, event):
        clip = self.clip()
        if clip is None:
            return
        x, y = event.x, event.y
        n = self.note_at_xy(x, y)
        if n is None:
            self.cursor_t = max(0.0, self.snap_time(self.x_to_time(x)))
            menu = tk.Menu(self, tearoff=0)
            pitch = max(0, min(127, self.y_to_pitch(y)))
            menu.add_command(label="在此新增音符",
                             command=lambda: self.app.add_note(
                                 clip, pitch,
                                 max(0.0, self.cursor_t - float(clip.start)),
                                 self.app.project.grid_step() or 0.25))
            menu.add_separator()
            menu.add_command(label="把播放头移到这里",
                             command=lambda: self.app.set_playhead(self.cursor_t))
            menu.add_separator()
            menu.add_command(label="整个片段升 1 个半音",
                             command=lambda: self.app.transpose_clip(1))
            menu.add_command(label="整个片段降 1 个半音",
                             command=lambda: self.app.transpose_clip(-1))
            menu.add_command(label="整个片段移调…",
                             command=lambda: self.app.transpose_dialog("clip"))
            menu.add_separator()
            menu.add_command(label="从头单独播放这个片段",
                             command=self.app.play_selected_clip)
            menu.add_command(label="循环播放这个片段",
                             command=lambda: self.app.play_selected_clip(loop=True))
            self._popup(menu, event)
            return
        if n not in self.app.selected_notes:
            self.app.selected_notes = [n]
            self._notify_selection()
        # 与音符列表共用同一套菜单（app.build_note_menu），项与顺序完全一致
        self._popup(self.app.build_note_menu(), event)
        self.redraw()

    def _popup(self, menu, event):
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    _ = messagebox


def gm_program_values():
    """给下拉框用的 128 个音色文案。"""
    return [gm.program_label(i) for i in range(128)]


def _attach_tip(widget, text):
    """给按钮挂一个悬停提示。"""
    try:
        tip = _Tip(widget, text)
    except Exception:
        pass


class _Tip(object):
    def __init__(self, widget, text):
        self.widget = widget
        self.text = text
        self.tip = None
        widget.bind("<Enter>", self._show, add="+")
        widget.bind("<Leave>", self._hide, add="+")

    def _show(self, event=None):
        try:
            x = self.widget.winfo_rootx() + 10
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
            self.tip = tk.Toplevel(self.widget)
            self.tip.wm_overrideredirect(True)
            self.tip.wm_geometry("+%d+%d" % (x, y))
            tk.Label(self.tip, text=self.text, background=COLORS["panel2"],
                     foreground=COLORS["text"], font=FONTS["tiny"], padx=4, pady=2).pack()
        except Exception:
            self.tip = None

    def _hide(self, event=None):
        if self.tip is not None:
            try:
                self.tip.destroy()
            except Exception:
                pass
            self.tip = None
