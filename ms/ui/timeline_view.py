# -*- coding: utf-8 -*-
"""多轨时间线视图：画轨道头、片段（含循环份）、播放头与时间标尺。

交互：
- 点标尺或时间线空白处 → 定位播放头；
- 点片段 → 选中；拖动片段本体 → 平移；拖片段右侧边缘 → 改长度；
- 轨道头上的 M / S / ● 三个小方块 → 静音 / 独奏 / 录音待命；
- 轨头音色下拉 → 给这条轨道换音色（系统预设 + 已追加的自定义音色库）；
- 右键轨头 → 菜单（音色 / 整体升降调 / 静音 / 独奏 / 录音待命 / 属性 / 复制 / 删除）；
- 右键片段 → 菜单（删除 / 复制 / 循环份数 / 静音 / 打开钢琴卷帘 / 重命名 / 移调）；
- 滚轮上下滚动，Shift+滚轮左右滚动，Ctrl+滚轮缩放时间刻度。
"""

import math

import tkinter as tk
from tkinter import ttk, messagebox

from ..model import MidiClip, AudioClip, DRUM_CHANNEL
from .theme import COLORS, FONTS

HEADER_W = 176        # 左侧轨道头宽度
RULER_H = 36          # 顶部标尺高度（放大以显示清晰的时间刻度）
LANE_PAD = 3          # 轨道行内边距
EDGE_GRAB = 7         # 片段右边缘命中宽度


def _fmt_time(t):
    """把秒数写成 m:ss.s，用在标尺与拖动条上的时间刻度。"""
    t = max(0.0, float(t))
    m = int(t // 60)
    sec = t - m * 60
    if sec >= 59.95:
        m += 1
        sec = 0.0
    return "%d:%04.1f" % (m, sec)


class TimelineView(ttk.Frame):
    """上半部分主视图。"""

    def __init__(self, master, app):
        ttk.Frame.__init__(self, master)
        self.app = app
        self.px_per_second = 64.0
        self.offset_x = 0.0
        self.offset_y = 0.0
        self._drag = None
        self._prog_boxes = {}
        self._build()

    # ---------------------------------------------------------------- 建立
    def _build(self):
        c = COLORS
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(self, background=c["roll_bg"], highlightthickness=0,
                                bd=0, takefocus=1)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.vbar = ttk.Scrollbar(self, orient="vertical", command=self._on_vbar)
        self.vbar.grid(row=0, column=1, sticky="ns")
        self.hbar = ttk.Scrollbar(self, orient="horizontal", command=self._on_hbar)
        self.hbar.grid(row=1, column=0, sticky="ew")

        self.canvas.bind("<Configure>", lambda e: self.redraw())
        self.canvas.bind("<Button-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Button-3>", self._on_right)
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Shift-MouseWheel>", self._on_wheel_h)
        self.canvas.bind("<Button-4>", lambda e: self._scroll_v(-1))
        self.canvas.bind("<Button-5>", lambda e: self._scroll_v(1))

    # ---------------------------------------------------------------- 尺寸
    def _width(self):
        try:
            return max(1, self.canvas.winfo_width())
        except Exception:
            return 900

    def _height(self):
        try:
            return max(1, self.canvas.winfo_height())
        except Exception:
            return 500

    def total_track_height(self):
        return sum(t.height for t in self.app.project.tracks)

    # ---------------------------------------------------------------- 坐标
    def time_to_x(self, t):
        return HEADER_W + (float(t) - self.offset_x) * self.px_per_second

    def x_to_time(self, x):
        return self.offset_x + (float(x) - HEADER_W) / self.px_per_second

    def track_top(self, index):
        y = RULER_H - self.offset_y
        for i, tr in enumerate(self.app.project.tracks):
            if i == index:
                return y
            y += tr.height
        return None

    def track_at_y(self, y):
        yy = RULER_H - self.offset_y
        for idx, tr in enumerate(self.app.project.tracks):
            if yy <= y < yy + tr.height:
                return idx
            yy += tr.height
        return None

    def clip_at(self, x, y):
        """返回 (轨道序号, 片段, 是否命中右边缘)。"""
        idx = self.track_at_y(y)
        if idx is None:
            return None, None, False
        tr = self.app.project.tracks[idx]
        t = self.x_to_time(x)
        for clip in tr.sorted_clips():
            for base, _rep in clip.repeats():
                if base <= t <= base + clip.length:
                    on_edge = (self.time_to_x(base + clip.length) - x) <= EDGE_GRAB
                    return idx, clip, on_edge
        return idx, None, False

    def snap_value(self, value):
        """按网格吸附一个"时长/增量"值（从 0 起算的绝对值）。"""
        p = self.app.project
        step = p.grid_step() if self.app.snap_on else None
        if not step:
            return max(0.0, float(value))
        return max(0.0, round(float(value) / step) * step)

    # ---------------------------------------------------------------- 绘制
    def redraw(self):
        cv = self.canvas
        try:
            cv.delete("all")
        except Exception:
            return
        self._draw_ruler()
        self._draw_tracks()
        self._draw_loop_region()
        self._draw_playhead()
        self._update_scrollbars()
        self._sync_instrument_widgets()

    def _draw_ruler(self):
        """顶部时间标尺：小节线 + 小节号 + 秒数刻度，让上方时间轴刻度一眼可读。"""
        cv = self.canvas
        c = COLORS
        w = self._width()
        cv.create_rectangle(0, 0, w, RULER_H, fill=c["ruler_bg"], outline="")
        cv.create_line(0, RULER_H - 1, w, RULER_H - 1, fill=c["line2"])
        cv.create_text(8, 5, text="小节/时间", anchor="nw",
                       fill=c["ruler_text"], font=FONTS["ruler"])
        p = self.app.project
        beat = p.seconds_per_beat()
        bpb = p.beats_per_bar()
        bar = beat * bpb
        # 拍刻度太密时退回只画小节；小节也太密时按 2/4/8 小节一根
        step = beat
        if self.px_per_second * beat < 12:
            step = bar
        if self.px_per_second * bar < 42:
            mult = 1
            while self.px_per_second * bar * mult < 42:
                mult *= 2
            step = bar * mult
        t_end = self.x_to_time(w) + 1.0
        n0 = int(math.floor(self.offset_x / step)) - 1
        n1 = int(math.ceil(t_end / step)) + 1
        for i in range(n0, n1 + 1):
            t = i * step
            if t < -1e-9:
                continue
            x = self.time_to_x(max(0.0, t))
            if x < HEADER_W or x > w:
                continue
            beat_index = int(round(t / beat))
            is_bar = (beat_index % bpb == 0)
            if step == bar:
                is_bar = True
            if is_bar:
                cv.create_line(x, 15, x, RULER_H, fill=c["ruler_tick_strong"])
                cv.create_text(x + 3, 3, text="%d 小节" % (beat_index // bpb + 1),
                               anchor="nw", fill=c["ruler_text"], font=FONTS["ruler"])
                cv.create_text(x + 3, RULER_H - 4, text=_fmt_time(t), anchor="sw",
                               fill=c["ruler_sec"], font=FONTS["ruler"])
            else:
                cv.create_line(x, RULER_H - 10, x, RULER_H, fill=c["ruler_tick"])

    def _draw_tracks(self):
        cv = self.canvas
        c = COLORS
        w = self._width()
        p = self.app.project
        for idx, tr in enumerate(p.tracks):
            y = self.track_top(idx)
            if y is None:
                continue
            h = tr.height
            if y + h < RULER_H or y > self._height():
                continue
            row_bg = c["panel"] if idx == self.app.selected_track_index else c["bg"]
            cv.create_rectangle(0, y, w, y + h, fill=row_bg, outline="")
            self._draw_gridlines(y, h)
            self._draw_clips(tr, idx, y, h)
            cv.create_line(0, y + h, w, y + h, fill=c["line"])
            self._draw_track_header(tr, idx, y, h)
        # 轨道头上方的空白
        cv.create_rectangle(0, 0, HEADER_W, RULER_H, fill=c["panel"], outline="")

    def _draw_gridlines(self, y, h):
        cv = self.canvas
        c = COLORS
        w = self._width()
        p = self.app.project
        beat = p.seconds_per_beat()
        bar = beat * p.beats_per_bar()
        t_end = self.x_to_time(w) + 1.0
        n0 = int(math.floor(self.offset_x / beat))
        n1 = int(math.ceil(t_end / beat)) + 1
        for i in range(n0, n1 + 1):
            t = i * beat
            x = self.time_to_x(t)
            if x < HEADER_W or x > w:
                continue
            is_bar = (abs(t / bar - round(t / bar)) < 1e-6)
            cv.create_line(x, max(y, RULER_H), x, y + h,
                           fill=c["bar"] if is_bar else c["grid"])
        cv.create_line(HEADER_W, max(y, RULER_H), HEADER_W, y + h, fill=c["line2"])

    def _draw_clips(self, tr, idx, y, h):
        cv = self.canvas
        c = COLORS
        w = self._width()
        for clip in tr.sorted_clips():
            for base, rep in clip.repeats():
                x0 = self.time_to_x(base)
                x1 = self.time_to_x(base + clip.length)
                if x1 < HEADER_W or x0 > w:
                    continue
                x0 = max(x0, HEADER_W)
                x1 = max(x1, HEADER_W + 2)
                top = y + LANE_PAD
                bottom = y + h - LANE_PAD
                selected = (clip is self.app.selected_clip)
                if clip.muted:
                    color = c["line"]
                elif selected:
                    color = c["clip_sel"]
                elif clip.kind == "audio":
                    color = c["clip_audio"]
                else:
                    color = c["clip"]
                cv.create_rectangle(x0, top, x1, bottom, fill=color,
                                    outline=c["line2"], width=1)
                if selected:
                    cv.create_rectangle(x0 + 1, top + 1, x1 - 1, bottom - 1,
                                        outline="#ffffff")
                cv.create_text(x0 + 4, top + 3, text=clip.name, anchor="nw",
                               fill="#ffffff", font=FONTS["tiny"])
                if clip.loop_count > 1:
                    cv.create_text(x1 - 4, top + 3, text="x%d" % clip.loop_count,
                                   anchor="ne", fill="#ffffff", font=FONTS["tiny"])
                if isinstance(clip, MidiClip):
                    self._draw_mini_notes(clip, x0, x1, top + 15, bottom - 2)
                elif isinstance(clip, AudioClip):
                    self._draw_audio_wave(clip, x0, x1, top + 15, bottom - 2)

    def _draw_mini_notes(self, clip, x0, x1, top, bottom):
        cv = self.canvas
        if not clip.notes or x1 - x0 < 3:
            return
        span = max(1e-6, clip.length)
        width = max(1.0, x1 - x0)
        lo, hi = clip.pitch_range()
        rng = max(1, hi - lo)
        area = max(1.0, bottom - top)
        for n in clip.notes:
            nx0 = x0 + (n.start / span) * width
            nx1 = x0 + ((n.start + n.duration) / span) * width
            if nx1 - nx0 < 1.5:
                nx1 = nx0 + 1.5
            ny = bottom - ((n.pitch - lo) / float(rng)) * area
            color = COLORS["note"] if n.enabled else COLORS["note_disabled"]
            cv.create_rectangle(nx0, ny - 1, nx1, ny + 1, fill=color, outline="")

    def _draw_audio_wave(self, clip, x0, x1, top, bottom):
        cv = self.canvas
        mid = (top + bottom) / 2.0
        cv.create_line(x0 + 2, mid, x1 - 2, mid, fill="#d9ffe9")

    def _draw_track_header(self, tr, idx, y, h):
        cv = self.canvas
        c = COLORS
        cv.create_rectangle(0, y, HEADER_W, y + h, fill=c["track_head"], outline="")
        cv.create_rectangle(0, y, 4, y + h, fill=tr.color or c["accent"], outline="")
        cv.create_text(10, y + 5, text=tr.name, anchor="nw", fill=c["text"],
                       font=FONTS["ui_bold"])
        if tr.kind == "midi":
            info = ""            # MIDI 轨的音色改由轨头上的下拉显示
        else:
            info = "音频轨%s" % ("（录音待命）" if tr.armed else "")
        if info:
            cv.create_text(10, y + 23, text=info, anchor="nw",
                           fill=c["text_dim"], font=FONTS["tiny"])

        bx = HEADER_W - 66
        for i, (label, active, color) in enumerate([
            ("M", tr.mute, c["danger"]),
            ("S", tr.solo, c["warn"]),
            ("●", tr.armed, c["accent2"]),
        ]):
            x0 = bx + i * 22
            cv.create_rectangle(x0, y + 5, x0 + 18, y + 17,
                                fill=color if active else c["panel2"],
                                outline=c["line2"])
            cv.create_text(x0 + 9, y + 11, text=label,
                           fill="#ffffff" if active else c["text_dim"],
                           font=FONTS["tiny"])
        cv.create_text(HEADER_W - 6, y + h - 9,
                       text="%d 个片段" % len(tr.clips), anchor="se",
                       fill=c["text_dim"], font=FONTS["tiny"])

    def _draw_loop_region(self):
        p = self.app.project
        if not p.loop_enabled:
            return
        x0 = max(HEADER_W, self.time_to_x(p.loop_start))
        x1 = max(HEADER_W, self.time_to_x(p.loop_end))
        self.canvas.create_rectangle(x0, RULER_H - 6, x1, RULER_H - 1,
                                     fill=COLORS["loop"], outline="")

    def _draw_playhead(self):
        x = self.time_to_x(self.app.transport.position)
        if HEADER_W <= x <= self._width():
            self.canvas.create_line(x, 0, x, self._height(),
                                    fill=COLORS["playhead"], width=2, tags="playhead")

    def redraw_playhead(self):
        """只更新播放头，不重建画布条目、更不动视图偏移。

        播放期间画布上的条目数量保持不变，既不会闪烁、也不会让内容
        看起来"跟着时间往后拖动"。
        """
        x = self.time_to_x(self.app.transport.position)
        inside = HEADER_W <= x <= self._width()
        try:
            items = self.canvas.find_withtag("playhead")
        except Exception:
            items = []
        if items:
            if inside:
                try:
                    self.canvas.coords(items[0], x, 0, x, self._height())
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
        """播放跟随：让播放头固定在可视区约 1/3 处，视图随时间实时向左滚动。"""
        vis = self._visible_seconds()
        target = float(t) - vis * 0.33
        if target < 0.0:
            target = 0.0
        if abs(target - self.offset_x) * self.px_per_second < 1.0:
            return
        self.offset_x = target
        self.redraw()

    def pan_to_time(self, t, center=True):
        """把时间轴平移到某个时刻（center=True 时该时刻落在视图中间）。"""
        vis = self._visible_seconds()
        span = max(1e-6, self._hspan())
        off = float(t) - (vis * 0.5 if center else 0.0)
        self.offset_x = max(0.0, min(max(0.0, span - vis), off))
        self.redraw()

    # ---------------------------------------------------------------- 滚动
    def _hspan(self):
        """横向滚动条的总跨度（秒）：内容时长加一点裕量，保证滑块始终可拖。"""
        vis = self._visible_seconds()
        return max(1.0, float(self.app.project.duration) + 4.0, vis * 1.2)

    def _update_scrollbars(self):
        try:
            total = max(1.0, self.total_track_height())
            self.vbar.set(min(1.0, self.offset_y / total),
                          min(1.0, (self.offset_y + self._height()) / total))
            span = self._hspan()
            self.hbar.set(min(1.0, self.offset_x / span),
                          min(1.0, (self.offset_x + self._visible_seconds()) / span))
        except Exception:
            pass

    def _visible_seconds(self):
        return max(1.0, (self._width() - HEADER_W) / self.px_per_second)

    def _on_vbar(self, *args):
        if args[0] == "moveto":
            self.offset_y = float(args[1]) * max(1.0, self.total_track_height())
        elif args[0] == "scroll":
            self._scroll_v(1 if args[2] == "units" else 10)
        self.redraw()

    def _on_hbar(self, *args):
        span = self._hspan()
        if args[0] == "moveto":
            self.offset_x = float(args[1]) * span
        elif args[0] == "scroll":
            n = 1 if args[2] == "units" else 10
            self.offset_x += (n if args[1] == "scroll" else -n) * 0.1 * self._visible_seconds()
        self.offset_x = max(0.0, self.offset_x)
        self.redraw()

    def _scroll_v(self, direction):
        self.offset_y = max(0.0, min(max(0.0, self.total_track_height() - 40),
                                     self.offset_y + direction * 40))
        self.redraw()

    def _on_wheel(self, event):
        if event.state & 0x0004:
            self.zoom(event.delta)
            return
        self.offset_y = max(0.0, min(max(0.0, self.total_track_height() - 40),
                                     self.offset_y - event.delta / 3.0))
        self.redraw()

    def _on_wheel_h(self, event):
        self.offset_x = max(0.0, self.offset_x - event.delta / (2.0 * self.px_per_second))
        self.redraw()

    def zoom(self, delta):
        factor = 1.15 if delta > 0 else 0.87
        new_scale = max(8.0, min(600.0, self.px_per_second * factor))
        anchor_x = self.app.pointer_time if self.app.pointer_time is not None else None
        if anchor_x is not None:
            before = self.x_to_time(HEADER_W + 200)
            self.px_per_second = new_scale
            after = self.x_to_time(HEADER_W + 200)
            self.offset_x += (before - after)
            self.offset_x = max(0.0, self.offset_x)
        else:
            self.px_per_second = new_scale
        self.redraw()

    def set_zoom(self, scale):
        self.px_per_second = max(8.0, min(600.0, float(scale)))
        self.redraw()

    # ---------------------------------------------------------------- 交互
    def _on_motion(self, event):
        try:
            self.app.pointer_time = self.x_to_time(event.x)
        except Exception:
            pass
        try:
            x, y = event.x, event.y
            if x > HEADER_W and y > RULER_H:
                _idx, _clip, edge = self.clip_at(x, y)
                self.canvas.configure(cursor="sb_h_double_arrow" if edge else "")
            else:
                self.canvas.configure(cursor="")
        except Exception:
            pass

    def _on_press(self, event):
        try:
            self.canvas.focus_set()
        except Exception:
            pass
        x, y = event.x, event.y
        if y < RULER_H and x > HEADER_W:
            self._drag = {"mode": "ruler"}
            self.app.set_playhead(max(0.0, self.x_to_time(x)))
            return
        if x < HEADER_W:
            idx = self.track_at_y(y)
            if idx is not None:
                self._header_click(idx, x, y)
            return
        idx, clip, edge = self.clip_at(x, y)
        if idx is None:
            # 点到所有音轨下方的大片空白：取消片段选中
            self._deselect_clip()
            return
        self.app.select_track(idx)
        if clip is None:
            # 点到轨道的空白处（片段之外）：定位播放头，同时取消片段选中
            self._drag = {"mode": "empty", "track": idx}
            self.app.set_playhead(max(0.0, self.x_to_time(x)))
            self._deselect_clip()
            return
        self.app.select_clip(clip)
        self._drag = {
            "mode": "resize" if edge else "move",
            "clip": clip, "index": idx, "track": idx,
            "start_x": x, "orig_start": clip.start, "orig_len": clip.length,
            "moved": False, "undo": False,
        }
        self.redraw()

    def _deselect_clip(self):
        """点到片段之外的空白：清掉片段选中状态。

        以前点空白只定位播放头，选中过的片段摘不掉；现在点一下空白就取消选中。
        """
        if getattr(self.app, "selected_clip", None) is None:
            self.redraw()
            return
        self.app.select_clip(None)
        try:
            self.app._set_status("已取消片段选中（点片段可重新选中）")
        except Exception:
            pass
        self.redraw()

    def _on_drag(self, event):
        d = self._drag
        if not d:
            return
        mode = d.get("mode")
        if mode == "ruler":
            self.app.set_playhead(max(0.0, self.x_to_time(event.x)))
            return
        if mode == "move":
            dt = (event.x - d["start_x"]) / self.px_per_second
            clip = d["clip"]
            new_start = max(0.0, d["orig_start"] + dt)
            if self.app.snap_on:
                new_start = self.app.project.snap_time(new_start)
            target = self.track_at_y(event.y)
            target = d["track"] if target is None else target
            if target != d["track"]:
                # 拖到了别的轨道：连同位置一起换轨；类型不符就留在原轨
                if self.app.move_clip_to_track(clip, target, new_start=new_start,
                                               push_undo=not d.get("undo")):
                    d["track"] = target
                    d["index"] = target
                    d["undo"] = True
                else:
                    clip.start = new_start
            else:
                clip.start = new_start
            d["moved"] = True
            self.redraw()
            return
        if mode == "resize":
            dt = (event.x - d["start_x"]) / self.px_per_second
            new_len = max(0.1, d["orig_len"] + dt)
            if self.app.snap_on:
                new_len = max(0.1, self.snap_value(new_len))
            d["clip"].length = new_len
            d["moved"] = True
            self.redraw()
            return

    def _on_release(self, event):
        d = self._drag
        self._drag = None
        if not d:
            return
        if d.get("mode") in ("move", "resize") and d.get("moved"):
            self.app.on_project_changed("片段位置/长度已修改")

    def _header_click(self, idx, x, y):
        p = self.app.project
        if idx >= len(p.tracks):
            return
        tr = p.tracks[idx]
        top = self.track_top(idx)
        if top is not None and y <= top + 20:
            bx = HEADER_W - 66
            if x >= bx:
                which = int((x - bx) // 22)
                if which == 0:
                    tr.mute = not tr.mute
                elif which == 1:
                    tr.solo = not tr.solo
                else:
                    tr.armed = not tr.armed
                self.app.on_project_changed("已切换 %s" % tr.name)
                return
        self.app.select_track(idx)

        # ---------------------------------------------------------------- 右键
    def _popup(self, menu, event):
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass

    def _toggle_flag(self, idx, name):
        p = self.app.project
        if not (0 <= idx < len(p.tracks)):
            return
        tr = p.tracks[idx]
        setattr(tr, name, not bool(getattr(tr, name, False)))
        self.app.on_project_changed("已切换 %s" % tr.name)

    def _paste_mode_menu(self, menu):
        """把「粘贴方式」放进右键菜单，和顶部编辑菜单共用同一个状态。"""
        paste_menu = tk.Menu(menu, tearoff=0)
        paste_menu.add_radiobutton(
            label="同时存在（叠加写入，不删原有内容）", value="overlay",
            variable=self.app.paste_mode_var, command=self.app.set_paste_mode)
        paste_menu.add_radiobutton(
            label="覆盖（先把目标时间段清空再写入）", value="replace",
            variable=self.app.paste_mode_var, command=self.app.set_paste_mode)
        menu.add_cascade(label="粘贴方式", menu=paste_menu)

    def _clipboard_menu(self, menu, at=None, track_index=None,
                        include_track=False, include_clip_shortcut=True):
        """右键菜单里的剪贴板入口：片段、时间段与音轨剪贴板。"""
        clip_menu = tk.Menu(menu, tearoff=0)
        if include_track:
            clip_menu.add_command(label="复制这条音轨（Ctrl+Shift+C）",
                                  command=self.app.copy_current_track)
            clip_menu.add_command(label="剪切这条音轨（Ctrl+Shift+X）",
                                  command=self.app.cut_current_track)
            clip_menu.add_command(
                label="粘贴音轨到下方（Ctrl+Shift+V）",
                command=lambda: self.app.paste_track(
                    None if track_index is None else int(track_index) + 1))
            clip_menu.add_separator()
        if include_clip_shortcut:
            clip_menu.add_command(label="粘贴片段到当前轨道（Ctrl+V）",
                                  command=self.app.paste_clip_shortcut)
        clip_menu.add_command(
            label="粘贴片段…（选目标轨与位置）",
            command=lambda: self.app.paste_clip_dialog(
                at=at, track_index=track_index))
        clip_menu.add_command(
            label="读取系统剪贴板里的片段（跨窗口 / 跨进程）",
            command=self.app.pull_shared_clipboard)
        clip_menu.add_separator()
        clip_menu.add_command(
            label="读取系统剪贴板里的时间段内容（跨窗口 / 跨进程）",
            command=self.app.pull_shared_range_clipboard)
        self._paste_mode_menu(clip_menu)
        menu.add_cascade(label="剪贴板", menu=clip_menu)

    def _add_time_actions(self, menu, at_time, track_index=None):
        """把与“时间”有关的编辑命令收进一个子菜单，默认值取右键位置。"""
        at = max(0.0, float(at_time))
        if track_index is not None:
            menu.add_command(label="在此处新建 MIDI 片段",
                             command=lambda: self.app.add_clip_at(track_index, at))
            menu.add_command(label="粘贴片段到这条轨道（Ctrl+V）",
                             command=lambda: self.app.paste_clip(track_index, at))
        menu.add_command(label="把播放头移到这里",
                         command=lambda: self.app.set_playhead(at))
        menu.add_separator()

        time_menu = tk.Menu(menu, tearoff=0)
        time_menu.add_command(
            label="在此处插入空白时间段…（Ctrl+Alt+I）",
            command=lambda: self.app.insert_gap_dialog(at))
        time_menu.add_command(
            label="删除这里之后一段时长…",
            command=lambda: self.app.delete_time_dialog(at))
        time_menu.add_command(
            label="删除时间段内容…",
            command=lambda: self.app.delete_range_dialog(t0=at))
        time_menu.add_command(
            label="复制时间段内容…（Ctrl+Alt+C）",
            command=lambda: self.app.copy_range_dialog(t0=at))
        time_menu.add_command(
            label="粘贴时间段内容…（Ctrl+Alt+V）",
            command=lambda: self.app.paste_range_dialog(at=at))
        if track_index is not None:
            time_menu.add_separator()
            time_menu.add_command(
                label="合并这条轨在这段时间里的片段…",
                command=lambda: self.app.merge_clips_dialog(track_index, t0=at))
        menu.add_cascade(label="时间操作", menu=time_menu)

        self._clipboard_menu(
            menu, at=at, track_index=track_index,
            include_track=track_index is not None,
            include_clip_shortcut=track_index is None)

    def _time_menu(self, event, at_time, track_index=None):
        """标尺 / 时间线空白处的右键菜单。"""
        menu = tk.Menu(self, tearoff=0)
        self._add_time_actions(menu, at_time, track_index)
        self._popup(menu, event)

    def _track_menu(self, idx, event, at_time=None):
        """轨头右键菜单：换音色、整条轨升降调、静音/独奏/录音待命、属性、复制、删除。

        在轨道空白处右键时，会先给出以点击位置为默认值的时间操作。
        """
        p = self.app.project
        if not (0 <= idx < len(p.tracks)):
            return
        tr = p.tracks[idx]
        self.app.select_track(idx)
        menu = tk.Menu(self, tearoff=0)
        if at_time is not None:
            self._add_time_actions(menu, at_time, idx)
            menu.add_separator()
        if tr.kind == "midi":
            label = self.app.track_instrument_label(tr) or "未设置"
            inst = tk.Menu(menu, tearoff=0)
            for key, text in self.app.instrument_choice_rows():
                inst.add_command(
                    label=text,
                    command=lambda k=key: self.app.set_track_instrument(idx, k))
            menu.add_cascade(label="音色（%s）" % label, menu=inst)
            menu.add_command(label="本轨改用系统预设音色",
                             command=self.app.use_system_preset)
        else:
            menu.add_command(label="音色（音频轨不支持音色）", state="disabled")
        menu.add_separator()
        menu.add_command(label="整条轨降 1 个半音",
                         command=lambda: self.app.transpose_scope("track", -1, idx))
        menu.add_command(label="整条轨升 1 个半音",
                         command=lambda: self.app.transpose_scope("track", 1, idx))
        menu.add_command(label="整条轨降 12 个半音",
                         command=lambda: self.app.transpose_scope("track", -12, idx))
        menu.add_command(label="整条轨升 12 个半音",
                         command=lambda: self.app.transpose_scope("track", 12, idx))
        menu.add_command(label="整条音轨移调…",
                         command=lambda: self.app.transpose_dialog("track"))
        menu.add_command(label="调整整条音轨力度…",
                         command=lambda: self.app.velocity_dialog("track"))
        menu.add_command(label="合并这条轨上的片段…",
                         command=lambda: self.app.merge_clips_dialog(idx))
        menu.add_separator()
        menu.add_command(label=("取消静音" if tr.mute else "静音"),
                         command=lambda: self._toggle_flag(idx, "mute"))
        menu.add_command(label=("取消独奏" if tr.solo else "独奏（单独播放这条轨）"),
                         command=lambda: self._toggle_flag(idx, "solo"))
        menu.add_command(label=("取消录音待命" if tr.armed else "录音待命"),
                         command=lambda: self._toggle_flag(idx, "armed"))
        menu.add_separator()
        menu.add_command(label="轨道属性…",
                         command=lambda: self.app.track_props_dialog(idx))
        if at_time is None:
            self._clipboard_menu(menu, track_index=idx, include_track=True)
        menu.add_command(label="复制这条轨道到下方（Ctrl+D）",
                         command=lambda: self.app.duplicate_track(idx))
        menu.add_command(label="删除这条轨道",
                         command=lambda: self.app.delete_track(idx))
        menu.add_command(label="新增轨道…", command=self.app.add_track_dialog)
        self._popup(menu, event)

    def _on_right(self, event):
        x, y = event.x, event.y
        if y < RULER_H and x > HEADER_W:
            self._time_menu(event, max(0.0, self.x_to_time(x)))
            return
        idx = self.track_at_y(y)
        if idx is None:
            menu = tk.Menu(self, tearoff=0)
            menu.add_command(label="新增轨道…",
                             command=self.app.add_track_dialog)
            self._popup(menu, event)
            return
        if x < HEADER_W:
            self._track_menu(idx, event)
            return
        _i, clip, _edge = self.clip_at(x, y)
        if clip is None:
            self._track_menu(idx, event, at_time=self.x_to_time(x))
            return
        self.app.select_track(idx)
        self.app.select_clip(clip)
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="打开钢琴卷帘编辑",
                         command=lambda: self.app.show_roll(clip))
        menu.add_command(label="修改时间…（Ctrl+T）",
                         command=self.app.edit_time_dialog)
        menu.add_command(label="合并这条轨上的片段…",
                         command=lambda: self.app.merge_clips_dialog(idx))
        menu.add_separator()
        menu.add_command(label="升 1 个半音（这个片段）",
                         command=lambda: self.app.transpose_clip(1))
        menu.add_command(label="降 1 个半音（这个片段）",
                         command=lambda: self.app.transpose_clip(-1))
        menu.add_command(label="移调这个片段…",
                         command=lambda: self.app.transpose_dialog("clip"))
        menu.add_command(label="调整这个片段的力度…",
                         command=lambda: self.app.velocity_dialog("clip"))
        if getattr(clip, "kind", "midi") == "midi":
            menu.add_command(label="把这个片段的音符对齐到网格",
                             command=self.app.quantize_clip)
            menu.add_command(label="把这个片段的音符时长填满所在格子",
                             command=self.app.align_note_lengths)
            drag_menu = tk.Menu(menu, tearoff=0)
            drag_menu.add_radiobutton(
                label="跟随网格（每步走一格）", value="grid",
                variable=self.app.drag_precision_var,
                command=lambda: self.app.set_drag_precision("grid"))
            drag_menu.add_radiobutton(
                label="自由微调（按 1 毫秒移动）", value="free",
                variable=self.app.drag_precision_var,
                command=lambda: self.app.set_drag_precision("free"))
            menu.add_cascade(label="拖动精度", menu=drag_menu)
            menu.add_checkbutton(
                label="改音符时长时后续音符跟着平移（涟漪编辑）",
                variable=self.app.ripple_var,
                command=self.app.toggle_ripple_notes)
        menu.add_command(label="单独播放这个片段（Ctrl+E）",
                         command=lambda: self.app.play_selected_clip())
        menu.add_command(label="循环播放这个片段",
                         command=lambda: self.app.play_selected_clip(loop=True))
        menu.add_separator()
        loop_menu = tk.Menu(menu, tearoff=0)
        for n in (1, 2, 3, 4, 8, 16):
            loop_menu.add_command(label="重复 %d 次" % n,
                                  command=lambda n=n: self.app.set_clip_loop(clip, n))
        menu.add_cascade(label="循环份数", menu=loop_menu)
        menu.add_command(label="静音/取消静音",
                         command=lambda: self.app.toggle_clip_mute(clip))
        menu.add_command(label="重命名…",
                         command=lambda: self.app.rename_clip(clip))
        menu.add_command(label="复制片段（Ctrl+C）",
                         command=self.app.copy_selected_clip)
        menu.add_command(label="剪切片段（Ctrl+X）",
                         command=self.app.cut_selected_clip)
        menu.add_command(label="就地再复制一份",
                         command=lambda: self.app.duplicate_clip(idx, clip))
        self._clipboard_menu(menu, at=clip.start, track_index=idx,
                             include_clip_shortcut=False)
        others = [(i2, other) for i2, other in enumerate(self.app.project.tracks)
                  if i2 != idx and other.kind == clip.kind]
        if others:
            move_menu = tk.Menu(menu, tearoff=0)
            for i2, other in others:
                move_menu.add_command(
                    label="移到“%s”" % other.name,
                    command=lambda i2=i2: self.app.move_clip_to_track(
                        clip, i2, new_start=clip.start))
            menu.add_cascade(label="移动到其他轨道", menu=move_menu)
        menu.add_separator()
        menu.add_command(label="删除片段（Delete）",
                         command=lambda: self.app.delete_clip(idx, clip))
        self._popup(menu, event)

    # ------------------------------------------------------------ 轨头音色下拉
    def _make_prog_box(self, tr):
        """给一条轨道做一个音色下拉（readonly）：系统预设 + 已追加的自定义音色库。"""
        box = ttk.Combobox(self, state="readonly", width=16)
        box["values"] = self.app.instrument_choice_labels()
        box._ms_track = tr
        box.bind("<<ComboboxSelected>>", self._on_prog_select)
        return box

    def _refresh_prog_box(self, box, tr):
        try:
            labels = self.app.instrument_choice_labels()
            if list(box["values"]) != labels:
                box["values"] = labels
        except Exception:
            pass
        label = self.app.track_instrument_label(tr) or "—"
        try:
            if box.get() != label:
                box.set(label)
        except Exception:
            pass

    def _on_prog_select(self, event=None):
        box = getattr(event, "widget", None) if event is not None else None
        if box is None:
            return
        tr = getattr(box, "_ms_track", None)
        if tr is None:
            return
        key = self.app.instrument_key_for_label(box.get())
        idx = self.app.project.track_index(tr)
        if key is None or idx < 0:
            self._refresh_prog_box(box, tr)
            return
        self.app.set_track_instrument(idx, key)

    def _sync_instrument_widgets(self):
        """把轨头上的音色下拉摆到对应位置：随滚动移动，轨道没了就销毁。"""
        p = self.app.project
        alive = []
        for idx, tr in enumerate(p.tracks):
            alive.append(tr)
            if getattr(tr, "kind", "midi") != "midi":
                continue
            y = self.track_top(idx)
            if y is None:
                continue
            if (y + int(getattr(tr, "height", 62))) < RULER_H or y > self._height():
                continue
            box = self._prog_boxes.get(tr)
            if box is None:
                try:
                    box = self._make_prog_box(tr)
                except Exception:
                    continue
                self._prog_boxes[tr] = box
            self._refresh_prog_box(box, tr)
            try:
                self.canvas.create_window(8, y + 22, window=box, anchor="nw",
                                          width=HEADER_W - 16, height=22,
                                          tags="progwin")
            except Exception:
                pass
        for tr in list(self._prog_boxes.keys()):
            if tr not in alive:
                box = self._prog_boxes.pop(tr, None)
                try:
                    box.destroy()
                except Exception:
                    pass


