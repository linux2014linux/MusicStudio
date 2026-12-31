# -*- coding: utf-8 -*-
"""音乐工坊主窗口：把走带、时间线、钢琴卷帘组装成一页界面。

负责工程管理（新建 / 打开 / 保存）、MIDI 与音频导入、音频导出、
SF2 音色库加载、录音，以及走带控制。

控制条上的三处“手动输入数字”：

- 播放速度：输入 0.25–4.0 之间的倍数，回车或点走即生效；
- 播放音量：输入 0–200 之间的百分比，即时改变总输出；
- 位置：输入时间码（12.5 / 1:02.5 / 1:02:03.500 三种写法都认）即可定位。

时间也支持增删改：“编辑”菜单里的“修改时间…”对选中片段或音符精确改起止，
“插入空白时间段…”在指定位置插入一段空白（插入点之后的内容整体后移），
“删除时长…”删掉一段并把后面内容前移。
"""

import math
import os
import queue
import threading
import time

import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog

from .. import (model, gm, midi_io, synth, render, audio_io, transport,
                recording, realtime, fx, clipboard, jianpu)
from ..model import (
    Project, Track, MidiClip, AudioClip, Note, DRUM_CHANNEL, TRACK_COLORS,
    GRID_DIVISIONS, COMMON_TIME_SIGNATURES, create_demo_project, clamp,
    parse_time_signature, format_time_signature,
)
from .theme import COLORS, FONTS, init_style, init_fonts
from .timeline_view import TimelineView
from .roll_view import RollView, gm_program_values, FINE_STEP, _alt_down
from .note_list import NoteListView


APP_TITLE = "音乐工坊 MusicStudio"
UNDO_LIMIT = 50

# 简谱对话框里的写法提示与默认拍号
JP_HINT = ("简谱写法：数字 1~7 是音，0 是休止；1^ 高八度、3v 低八度；"
           "5// 是十六分音符（每多一条 / 时值减半）；4. 是附点；"
           "5 - 表示这个音再拖一拍；| 是小节线；~ 表示延音。音符之间用空格分开。")
JP_DEFAULT_BARS = 4

# 弹奏录入（从指定位置起录）
LIVE_COUNT_IN = ("关闭", "1 拍", "2 拍", "1 小节")
LIVE_QUANT = ("不量化", "1/4", "1/8", "1/16", "1/32")
LIVE_HINT = ("用法：选好乐器轨与起录位置后点“开始弹奏录入”，接着弹 MIDI 键盘，"
             "音符会从起点开始依次落下；“预备拍”期间不录音，只是数拍子。"
             "收工再按一次 Ctrl+Shift+R（或点工具栏的“■ 结束弹奏录入”）即可落地。"
             "勾了“并入已有片段”时，起点所在片段里被覆盖的那段原有音符会先清掉。")
KBD_LIVE_HINT = ("没接 MIDI 硬件也能弹：勾上下面这个开关，电脑键盘就是一台小键盘——"
                 "白键 A S D F G H J K L、黑键 W E T Y U O P，Z 降一个音区、X 升一个音区；"
                 "录入中随时按 Z / X 换音区，每次换音区会先把还按着的音放开，不留长音。"
                 "要点：先点下面的“开始弹奏录入”，之后在【主窗口】上按 A S D F… 才会出声、"
                 "才会录进音轨；在这个对话框里按键不算数。Windows 上程序会直接读物理按键，"
                 "输入法停在中文、焦点一时不在窗口上也能弹；万一还是没反应，就用"
                 "「走带 → 电脑键盘自检…」（Ctrl+Shift+K）看一眼按键到底有没有进来。")
KBD_OCTAVE_MIN = 0
KBD_OCTAVE_MAX = 8
KBD_OCTAVE_DEFAULT = 4
KBD_VELOCITY_DEFAULT = 100
SPEED_MIN = 0.25
SPEED_MAX = 4.0
MASTER_MIN = 0.0
MASTER_MAX = 2.0
UI_TICK_MS = 40

# 电脑键盘底层捕获：直接读物理按键状态，绕开窗口焦点与输入法。
# Windows 上用 user32.GetAsyncKeyState；其它平台自动退回 Tk 键盘事件那条路。
KBD_VK_MAP = dict((chr(ord("a") + i), 65 + i) for i in range(26))   # 'a' -> VK 65
KBD_VK_CONTROL = 0x11
KBD_VK_MENU = 0x12          # Alt
KBD_VK_LWIN = 0x5B
KBD_VK_RWIN = 0x5C
KBD_POLL_MS = 20


# ----------------------------------------------------------------------------
# 时间码小工具
# ----------------------------------------------------------------------------
def parse_timecode(text):
    """把 12.5 / 1:02.5 / 1:02:03.500 三种写法解析成秒；辨认不出返回 None。"""
    text = (text or "").strip().replace("：", ":").replace("，", ".")
    if not text:
        return None
    parts = text.split(":")
    try:
        if len(parts) == 1:
            return max(0.0, float(parts[0]))
        if len(parts) == 2:
            return max(0.0, int(parts[0]) * 60.0 + float(parts[1]))
        if len(parts) == 3:
            return max(0.0, int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2]))
    except ValueError:
        return None
    return None


def format_timecode(t):
    """秒转 mm:ss.mmm 文本。"""
    t = max(0.0, float(t))
    minutes = int(t // 60.0)
    seconds = t - minutes * 60.0
    return "%02d:%06.3f" % (minutes, seconds)


def format_seconds(t):
    return "%.3f 秒" % max(0.0, float(t))


def parse_pitch_input(text):
    """把用户输入解析成 0-127 的 MIDI 音高。

    '60'、'C4'、'F#3'、'Bb5'、'c4' 都认；无法识别返回 None。
    """
    s = str(text if text is not None else "").strip()
    if not s:
        return None
    try:
        return int(clamp(int(round(float(s))), 0, 127))
    except (TypeError, ValueError):
        pass
    try:
        return int(clamp(int(gm.name_to_pitch(s)), 0, 127))
    except (TypeError, ValueError):
        return None


# ----------------------------------------------------------------------------
# 主窗口
# ----------------------------------------------------------------------------
class App(tk.Tk):
    """音乐工坊主窗口。"""

    def __init__(self, midi_path=None, sf2_path=None, sf2_preset=None):
        tk.Tk.__init__(self)
        self.title(APP_TITLE)
        self.geometry("1320x860")
        self.minsize(980, 660)
        try:
            init_fonts(self)
            init_style(self)
        except Exception:
            pass

        # ---- 工程与编辑状态 ----
        self.project = create_demo_project()
        self.selected_track_index = 0
        self.selected_clip = None
        self.selected_notes = []
        self.pointer_time = None
        self.snap_on = True
        self.speed = 1.0
        self._undo = []
        self._redo = []
        self._presets = None
        self._lib_presets = {}        # 音色库序号 -> 预设清单（系统预设不在其中）
        self._dirty = False
        self._pos_editing = False
        self.follow_playhead = tk.BooleanVar(value=True)    # 播放时视图实时跟随播放头（默认开启）
        self.show_roll_pane = tk.BooleanVar(value=True)      # 下方左侧：音符栏（钢琴卷帘）
        self.show_note_list_pane = tk.BooleanVar(value=True)  # 下方右侧：音符列表
        self.note_list = None
        self._exporting = False
        self._busy_note = 0
        self._ui = queue.Queue()
        self._recorder = None
        self._live = None             # 弹奏录入上下文（None 表示当前没在录入）
        self._live_job = None         # 预备拍倒计时的 after 句柄
        self._kbd_down = {}           # 电脑键盘当前按下的键（keysym -> 音高）
        self._kbd_probe = None        # 电脑键盘自检上下文（不在录入时也能验键盘）
        self._kbd_probe_win = None    # 电脑键盘自检面板
        self._kbd_poll_job = None     # 底层物理按键轮询的定时器
        self._kbd_phys = {}           # 上一次轮询里各键的物理按下状态
        self._kbd_watch_job = None    # 键盘看护（起录后检查焦点、按键是否送达）
        self._kbd_watch_rounds = 0
        self._project_path = None
        self._last_seek = 0.0
        self._pending_seek = None
        self._pending_job = None
        self._clip_clipboard = []      # 片段剪贴板（存片段的深拷贝）
        self._clip_origin = ""        # 片段剪贴板来源：""=本窗口 / 系统剪贴板 / 共享剪贴板
        self._track_clipboard = None   # 音轨剪贴板（存整条轨道的深拷贝）
        self._range_clipboard = None   # 时间段剪贴板（存若干条轨上一段时间的内容）
        self._range_origin = ""       # 时间段剪贴板来源：""=本窗口 / 系统剪贴板 / 共享剪贴板
        self.paste_mode = "overlay"    # 粘贴方式：overlay 同时存在（默认）/ replace 覆盖
        self.paste_mode_var = tk.StringVar(value="overlay")
        # 拖动音符的精度：grid 跟随网格（默认）/ free 自由微调（1 毫秒，不吸附）
        self.drag_precision = "grid"
        self.drag_precision_var = tk.StringVar(value="grid")
        self.ripple_var = tk.BooleanVar(
            value=bool(getattr(self.project, "ripple_notes", True)))
        self._merge_seq = 0            # 合并音频文件名的自增号
        self._backend_note = ""        # 后端退回系统音源的原因（没退回则为空）
        self._system_note = ""         # 系统预设轨听不到混响、或系统音源没起来时的说明
        self._warned_notes = set()     # 已弹过窗的音色提示，同一条不重复弹

        # ---- 发声后端与走带 ----
        self.audio_player = transport.AudioPlayer()
        self.transport = transport.Transport(
            self._make_backend(), notify=self._on_transport,
            audio_player=self.audio_player)

        # ---- 界面 ----
        self._build_menu()
        self._build_ui()
        self._bind_keys()

        self._rebuild_events(keep_position=False)
        self._refresh_all()
        self._update_transport_buttons()
        self.after(UI_TICK_MS, self._poll)

        if midi_path:
            self.after(120, lambda: self._load_midi(midi_path))
        if sf2_path:
            self.after(160, lambda: self.load_sf2(sf2_path, sf2_preset))

    # ---------------------------------------------------------------- 后端
    def _drum_preset(self):
        if self._presets:
            return synth.find_drum_preset(self._presets)
        return None

    def _backend_routes(self):
        """每条 MIDI 通道走哪条后端：('system', 0) 或 ('sf2', 库位置)。"""
        routes = {}
        slots = render.project_soundfont_slots(self.project)
        position = {orig: i for i, (orig, _p) in enumerate(slots)}
        chmap = self.project.channel_map()
        for i, tr in enumerate(self.project.tracks):
            if tr.kind != "midi":
                continue
            ch = chmap.get(i, 0)
            src = getattr(tr, "sound_source", "system")
            if src != "sf2":
                routes[ch] = ("system", 0)
            else:
                orig = int(getattr(tr, "sf2_index", 0) or 0)
                routes[ch] = ("sf2", position.get(orig, 0))
        return routes

    def _preset_route_note(self, want_fx):
        """系统预设轨这一路的说明：听不到混响与气声。

        这里只看“工程要不要效果”：后端还没启动时看不出系统音源是否可用，
        起了就误报。系统音源真起不来时，HybridBackend 会把原因记进 problems，
        由「音色库状态…」与帮助面板照实列出，不在这儿重复。
        """
        if not want_fx:
            return ""
        return ("系统预设音色的轨由系统音源直接发声，接不上混响与气声；"
                "要让这些轨也带效果，把它们的音色换成自定义音色库里的音色")

    def _make_backend(self):
        """系统预设音色走系统音源，自定义音色库走内置合成器，两者可以同时在线。

        自定义音色库起不来时（组件没装、库文件丢了、库文件坏了），退回系统音源，
        并把原因记进 self._backend_note，由界面照实告诉用户：选了自定义音色却听到
        系统音色，得让人知道是为什么。
        """
        p = self.project
        self._backend_note = ""
        self._system_note = ""
        slots = render.project_soundfont_slots(p)
        paths = [path for _i, path in slots]
        routes = self._backend_routes()
        need_sf2 = any(src == "sf2" for src, _i in routes.values())
        need_sys = (any(src == "system" for src, _i in routes.values())
                    or not routes)
        ok, msg = synth.engine_status()
        want_fx = render.project_wants_effects(p)
        has_sys = need_sys             # 工程里还有系统预设音色的轨
        if ok and paths and want_fx and not need_sys:
            # 工程里的 MIDI 轨全是自定义音色库的音色：让它们都过内置合成器，
            # 混响与气声才听得到（系统波表音源的输出截不到音频）。
            # 只要还有系统预设轨，就不能为了效果把它塞进音色库——那样“系统预设钢琴”
            # 会被追加的音色库顶掉，换了几次音色也听不到钢琴。
            need_sf2 = True
        if paths and ok and (need_sf2 or not need_sys):
            try:
                backend = transport.HybridBackend(
                    paths, gain=float(p.sf2_gain), sample_rate=int(p.sample_rate),
                    drum_preset=self._drum_preset(), routes=routes,
                    need_system=need_sys, need_sf2=(need_sf2 or not need_sys),
                    reverb=realtime.reverb_from_project(p))
                note = getattr(backend, "effect_note", "")
                if note and not self._backend_note:
                    # 后端能出声，但实时效果没接上：照样要讲清楚为什么听不到
                    self._backend_note = note
                if has_sys:
                    self._system_note = self._preset_route_note(want_fx)
                return backend
            except Exception as exc:
                self._backend_note = "内置合成器启动失败：%s" % exc
        if need_sf2 and not self._backend_note:
            if not (getattr(p, "soundfonts", None) or []) and not getattr(p, "sf2_path", None):
                self._backend_note = ("还没追加 .sf2 音色库，混响与气声暂时出不来，"
                                      "先用系统预设音色发声")
            elif not paths:
                self._backend_note = ("自定义音色库的文件找不到了（可能被移动或删除），"
                                      "指向它的轨会退回系统预设音色发声")
            else:
                self._backend_note = ("内置合成器不可用（%s），自定义音色库暂时发不出声，"
                                      "指向它的轨会退回系统预设音色发声" % msg)
        if want_fx and not self._backend_note:
            if paths and ok and has_sys:
                # 音色库有、组件也在，可这个工程里的 MIDI 轨全是系统预设音色：
                # 系统音源加不了效果，得由用户决定要不要换成库里的音色
                self._system_note = ("这个工程里的音色都是系统预设，混响与气声出不来；"
                                     "把这些轨的音色换成自定义音色库里的音色就能听到效果")
            else:
                self._backend_note = ("混响与气声要交给程序内渲染，先追加一个 .sf2 音色库就能听到；"
                                      "导出音频不受影响，导出时照样带混响与气声")
        return transport.SystemMidiBackend()

    def _swap_backend(self):
        """换后端：先收干净旧后端，再开新的。"""
        old = self.transport.backend
        was_playing = self.transport.playing
        self.transport.stop(keep_position=True)
        try:
            old.close()
        except Exception:
            pass
        self.transport.backend = self._make_backend()
        if was_playing:
            self._on_play()

    # ---------------------------------------------------------------- 菜单
    def _build_menu(self):
        m = tk.Menu(self)

        f = tk.Menu(m, tearoff=0)
        f.add_command(label="新建工程", accelerator="Ctrl+N", command=self.new_project)
        f.add_command(label="打开工程…", accelerator="Ctrl+O", command=self.open_project)
        f.add_command(label="保存工程", accelerator="Ctrl+S", command=self.save_project)
        f.add_command(label="工程另存为…", command=self.save_project_as)
        f.add_separator()
        f.add_command(label="导入 MIDI 文件…", accelerator="Ctrl+I", command=self.import_midi)
        f.add_command(label="导入音频到时间线…", command=self.import_audio)
        f.add_command(label="导入简谱图片 → MIDI…", accelerator="Ctrl+Shift+J",
                      command=self.import_jianpu_dialog)
        f.add_separator()
        f.add_command(label="导出 MIDI…", command=self.export_midi)
        f.add_command(label="导出音频（WAV / MP3）…", command=self.export_audio_dialog)
        f.add_separator()
        f.add_command(label="退出", command=self.on_close)
        m.add_cascade(label="文件", menu=f)

        e = tk.Menu(m, tearoff=0)
        self.edit_menu = e
        e.add_command(label="撤销", accelerator="Ctrl+Z", command=self.undo)
        e.add_command(label="重做", accelerator="Ctrl+Y", command=self.redo)
        e.add_separator()
        e.add_command(label="修改时间…", accelerator="Ctrl+T", command=self.edit_time_dialog)
        e.add_command(label="插入空白时间段…（指定位置与长度）", accelerator="Ctrl+Alt+I",
                      command=self.insert_gap_dialog)
        e.add_command(label="删除播放头后一段时长…", command=self.delete_time_dialog)
        e.add_command(label="删除时间段内容…", command=self.delete_range_dialog)
        e.add_command(label="复制时间段内容…", accelerator="Ctrl+Alt+C",
                      command=self.copy_range_dialog)
        e.add_command(label="粘贴时间段内容…", accelerator="Ctrl+Alt+V",
                      command=self.paste_range_dialog)
        e.add_command(label="读取系统剪贴板里的时间段内容（跨窗口 / 跨进程）",
                      command=self.pull_shared_range_clipboard)
        e.add_command(label="粘贴片段…（选目标轨与位置）",
                      command=self.paste_clip_dialog)
        e.add_command(label="读取系统剪贴板里的片段（跨窗口 / 跨进程）",
                      command=self.pull_shared_clipboard)
        paste_mode_menu = tk.Menu(e, tearoff=0)
        paste_mode_menu.add_radiobutton(
            label="同时存在（叠加写入，不删原有内容；默认）", value="overlay",
            variable=self.paste_mode_var, command=self.set_paste_mode)
        paste_mode_menu.add_radiobutton(
            label="覆盖（先把目标时间段清空再写入）", value="replace",
            variable=self.paste_mode_var, command=self.set_paste_mode)
        e.add_cascade(label="粘贴方式", menu=paste_mode_menu)
        e.add_command(label="合并片段…（同一轨合成一个）", accelerator="Ctrl+Alt+M",
                      command=self.merge_clips_dialog)
        e.add_command(label="音符时长对齐到网格（填满所在格子）",
                      command=self.align_note_lengths)
        e.add_command(label="选中音符后：← → 移时间、↑ ↓ 移音高（Shift 走一拍 / 八度）",
                      state="disabled")
        drag_prec_menu = tk.Menu(e, tearoff=0)
        drag_prec_menu.add_radiobutton(
            label="跟随网格（默认；每步走一格）", value="grid",
            variable=self.drag_precision_var, command=self.set_drag_precision)
        drag_prec_menu.add_radiobutton(
            label="自由微调（不吸附，按 1 毫秒移动）", value="free",
            variable=self.drag_precision_var, command=self.set_drag_precision)
        e.add_cascade(label="拖动精度（拖音符时每步走多少）", menu=drag_prec_menu)
        e.add_checkbutton(
            label="改音符时长时后续音符实时跟着平移（涟漪编辑）",
            variable=self.ripple_var, command=self.toggle_ripple_notes)

        e.add_separator()
        e.add_command(label="移调（升调 / 降调）…", accelerator="Ctrl+Shift+T",
                      command=self.transpose_dialog)
        e.add_command(label="调整力度（整轨 / 整片段）…", accelerator="Ctrl+Alt+L",
                      command=self.velocity_dialog)
        e.add_separator()
        e.add_command(label="复制片段", accelerator="Ctrl+C", command=self.copy_selected_clip)
        e.add_command(label="剪切片段", accelerator="Ctrl+X", command=self.cut_selected_clip)
        e.add_command(label="粘贴片段到当前轨道", accelerator="Ctrl+V",
                      command=self.paste_clip_shortcut)
        e.add_command(label="删除选中片段", accelerator="Delete", command=self.delete_selected_clip)
        e.add_separator()
        e.add_command(label="复制音轨", accelerator="Ctrl+Shift+C", command=self.copy_current_track)
        e.add_command(label="剪切音轨", accelerator="Ctrl+Shift+X", command=self.cut_current_track)
        e.add_command(label="粘贴音轨到下方", accelerator="Ctrl+Shift+V", command=self.paste_track)
        e.add_command(label="复制音轨到下方", accelerator="Ctrl+D", command=self.duplicate_track)
        e.add_command(label="删除当前音轨", command=self.delete_current_track)
        e.add_separator()
        e.add_command(label="轨道属性…", command=self.track_props_dialog)
        e.add_command(label="新增轨道…", accelerator="Ctrl+Shift+N",
                      command=self.add_track_dialog)
        e.add_separator()
        e.add_command(label="把选中片段的音符对齐到网格", command=self.quantize_clip)
        e.add_separator()
        e.add_command(label="工程设置…", command=self.project_settings_dialog)
        m.add_cascade(label="编辑", menu=e)

        t = tk.Menu(m, tearoff=0)
        t.add_command(label="播放 / 暂停", accelerator="空格", command=self.toggle_play)
        t.add_command(label="停止", command=self.on_stop)
        t.add_command(label="回到开头", accelerator="Home", command=lambda: self.set_playhead(0.0))
        t.add_separator()
        t.add_command(label="切换循环", command=self.toggle_loop)
        t.add_command(label="切换节拍器", command=self.toggle_metronome)
        t.add_separator()
        t.add_command(label="速度与拍号…（BPM / 几几拍）", command=self.project_settings_dialog)
        t.add_separator()
        t.add_command(label="单独播放当前片段", accelerator="Ctrl+E",
                      command=self.play_selected_clip)
        t.add_command(label="循环播放当前片段", accelerator="Ctrl+Shift+E",
                      command=lambda: self.play_selected_clip(loop=True))
        t.add_command(label="试听卷帘里选中的音符", command=self.audition_selected_notes)
        t.add_separator()
        t.add_checkbutton(label="播放时视图跟随播放头（实时滚动，默认开启）",
                          variable=self.follow_playhead,
                          command=self.toggle_follow_playhead)
        t.add_separator()
        t.add_command(label="开始 / 停止录音", command=self.toggle_record)
        t.add_command(label="弹奏录入…（从指定位置起录）", accelerator="Ctrl+Shift+R",
                      command=self.live_record_dialog)
        t.add_command(label="结束弹奏录入并落地", command=self.stop_live_record)
        t.add_command(label="电脑键盘自检…（先验键盘能不能进来）",
                      accelerator="Ctrl+Shift+K", command=self.kbd_probe_dialog)
        m.add_cascade(label="走带", menu=t)

        v = tk.Menu(m, tearoff=0)
        v.add_checkbutton(label="显示音符栏（钢琴卷帘）", variable=self.show_roll_pane,
                          command=self.toggle_roll_pane)
        v.add_checkbutton(label="显示音符列表", variable=self.show_note_list_pane,
                          command=self.toggle_note_list_pane)
        v.add_separator()
        v.add_command(label="音符栏与列表并排显示", command=self.show_both_panes)
        v.add_separator()
        v.add_command(label="卷帘放大", command=lambda: self.roll.zoom(1))
        v.add_command(label="卷帘缩小", command=lambda: self.roll.zoom(-1))
        v.add_command(label="卷帘缩放到适合当前片段",
                      command=lambda: self.roll.fit_clip_zoom())
        v.add_separator()
        v.add_command(label="时间线放大", command=lambda: self.timeline.zoom(1))
        v.add_command(label="时间线缩小", command=lambda: self.timeline.zoom(-1))
        m.add_cascade(label="视图", menu=v)

        s = tk.Menu(m, tearoff=0)
        s.add_command(label="追加 SF2 音色库…", accelerator="Ctrl+L", command=self.load_sf2_dialog)
        s.add_command(label="音色清单（系统预设 + 自定义库）…", command=self.show_instrument_catalog)
        s.add_command(label="本轨改用系统预设音色", command=self.use_system_preset)
        s.add_separator()
        s.add_command(label="移除音色库…", command=self.remove_sf2_dialog)
        s.add_command(label="音色库状态…", command=self.show_sf2_status)
        m.add_cascade(label="音色库（系统预设 + 自定义）", menu=s)

        fx_menu = tk.Menu(m, tearoff=0)
        fx_menu.add_command(label="混响与余韵（演奏效果）…", accelerator="Ctrl+Alt+P",
                            command=self.reverb_dialog)
        fx_menu.add_separator()
        for _name in ("洞箫·气声余韵", "厅堂", "小房间", "关闭"):
            fx_menu.add_command(
                label="预设：%s" % _name,
                command=lambda n=_name: self.apply_reverb_preset(n))
        m.add_cascade(label="演奏效果", menu=fx_menu)

        h = tk.Menu(m, tearoff=0)
        h.add_command(label="环境自检…", command=self.show_environment)
        h.add_command(label="关于本程序", command=self.show_about)
        m.add_cascade(label="帮助", menu=h)

        self.config(menu=m)

    # ---------------------------------------------------------------- 界面
    def _build_ui(self):
        self._build_transport_bar()

        main = ttk.Frame(self)
        main.pack(side="top", fill="both", expand=True)

        self.paned = ttk.PanedWindow(main, orient="vertical")
        self.paned.pack(side="top", fill="both", expand=True)
        self.timeline = TimelineView(self.paned, self)
        self.paned.add(self.timeline, weight=3)

        # 下半部分：左边音符栏（钢琴卷帘）、右边音符列表，两个都可单独隐藏
        self.lower_paned = ttk.PanedWindow(self.paned, orient="horizontal")
        self.paned.add(self.lower_paned, weight=2)
        self.roll = RollView(self.lower_paned, self)
        self.lower_paned.add(self.roll, weight=3)
        self.note_list = NoteListView(self.lower_paned, self)
        self.lower_paned.add(self.note_list, weight=2)

        status = ttk.Frame(self, style="Panel.TFrame")
        status.pack(side="bottom", fill="x")
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(status, textvariable=self.status_var, style="Panel.TLabel").pack(
            side="left", padx=8, pady=3)
        self.info_var = tk.StringVar(value="")
        ttk.Label(status, textvariable=self.info_var, style="Panel.TLabel").pack(
            side="right", padx=8, pady=3)

    def _build_transport_bar(self):
        bar = ttk.Frame(self, style="Panel.TFrame")
        bar.pack(side="top", fill="x")

        self.new_track_btn = ttk.Button(bar, text="＋ 新轨", width=8,
                                        command=self.add_track_dialog)
        self.new_track_btn.pack(side="left", padx=(6, 2), pady=4)
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=4, pady=4)

        self.play_btn = ttk.Button(bar, text="▶ 播放", width=8, command=self.toggle_play)
        self.play_btn.pack(side="left", padx=(2, 2), pady=4)
        ttk.Button(bar, text="■ 停止", width=7, command=self.on_stop).pack(
            side="left", padx=2, pady=4)
        ttk.Button(bar, text="⏮ 开头", width=7, command=lambda: self.set_playhead(0.0)).pack(
            side="left", padx=2, pady=4)

        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=6, pady=4)

        # ---- 位置：可手动输入时间码定位 ----
        ttk.Label(bar, text="位置", style="Panel.TLabel").pack(side="left")
        self.pos_var = tk.StringVar(value=format_timecode(0.0))
        self.pos_entry = ttk.Entry(bar, textvariable=self.pos_var, width=11)
        self.pos_entry.pack(side="left", padx=(2, 1), pady=4)
        self.pos_entry.bind("<Return>", self.on_position_entry)
        self.pos_entry.bind("<KP_Enter>", self.on_position_entry)
        self.pos_entry.bind("<FocusIn>", self._on_pos_focus_in)
        self.pos_entry.bind("<FocusOut>", self._on_pos_focus_out)
        ttk.Label(bar, text="秒", style="Panel.TLabel").pack(side="left", padx=(4, 8))

        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=6, pady=4)

        # ---- 速度：可手动输入数字 ----
        ttk.Label(bar, text="速度", style="Panel.TLabel").pack(side="left")
        self.speed_var = tk.StringVar(value="1.00")
        self.speed_entry = ttk.Entry(bar, textvariable=self.speed_var, width=6)
        self.speed_entry.pack(side="left", padx=(2, 1), pady=4)
        self.speed_entry.bind("<Return>", self.on_speed_entry)
        self.speed_entry.bind("<KP_Enter>", self.on_speed_entry)
        self.speed_entry.bind("<FocusOut>", self.on_speed_entry)
        ttk.Label(bar, text="倍", style="Panel.TLabel").pack(side="left", padx=(4, 2))
        for label, value in (("×1", 1.0), ("×0.5", 0.5), ("×2", 2.0)):
            ttk.Button(bar, text=label, width=5, style="Tool.TButton",
                       command=lambda v=value: self.set_speed(v, sync_entry=True)).pack(
                side="left", padx=1, pady=4)

        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=6, pady=4)

        # ---- 音量：可手动输入数字 ----
        ttk.Label(bar, text="音量", style="Panel.TLabel").pack(side="left")
        self.master_var = tk.StringVar(value="100")
        self.master_entry = ttk.Entry(bar, textvariable=self.master_var, width=6)
        self.master_entry.pack(side="left", padx=(2, 1), pady=4)
        self.master_entry.bind("<Return>", self.on_master_entry)
        self.master_entry.bind("<KP_Enter>", self.on_master_entry)
        self.master_entry.bind("<FocusOut>", self.on_master_entry)
        ttk.Label(bar, text="%", style="Panel.TLabel").pack(side="left", padx=(4, 8))

        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=6, pady=4)

        # ---- 循环 / 节拍器 / 网格 ----
        self.loop_var = tk.BooleanVar(value=bool(self.project.loop_enabled))
        ttk.Checkbutton(bar, text="循环", variable=self.loop_var,
                        command=self.toggle_loop).pack(side="left", padx=2, pady=4)
        self.metro_var = tk.BooleanVar(value=bool(self.project.metronome))
        ttk.Checkbutton(bar, text="节拍器", variable=self.metro_var,
                        command=self.toggle_metronome).pack(side="left", padx=2, pady=4)

        ttk.Label(bar, text="网格", style="Panel.TLabel").pack(side="left", padx=(8, 2))
        self.snap_var = tk.StringVar(value=self.project.snap if self.project.snap in GRID_DIVISIONS else "1/4")
        self.snap_box = ttk.Combobox(bar, textvariable=self.snap_var, width=5, state="readonly",
                                     values=list(GRID_DIVISIONS.keys()))
        self.snap_box.pack(side="left", pady=4)
        self.snap_box.bind("<<ComboboxSelected>>", self.on_snap_change)

        # ---- 速度 BPM / 拍号（几几拍）：改完网格、小节与位置换算跟着变 ----
        ttk.Label(bar, text="速度BPM", style="Panel.TLabel").pack(side="left", padx=(8, 2))
        self.tempo_var = tk.StringVar(value="%.2f" % self.project.tempo)
        self.tempo_entry = ttk.Entry(bar, textvariable=self.tempo_var, width=6)
        self.tempo_entry.pack(side="left", pady=4)
        self.tempo_entry.bind("<Return>", self.on_tempo_entry)
        self.tempo_entry.bind("<KP_Enter>", self.on_tempo_entry)
        self.tempo_entry.bind("<FocusOut>", self.on_tempo_entry)

        ttk.Label(bar, text="拍号", style="Panel.TLabel").pack(side="left", padx=(8, 2))
        self.ts_var = tk.StringVar(value=format_time_signature(self.project.time_signature))
        self.ts_box = ttk.Combobox(bar, textvariable=self.ts_var, width=6,
                                   values=list(COMMON_TIME_SIGNATURES))
        self.ts_box.pack(side="left", pady=4)
        self.ts_box.bind("<<ComboboxSelected>>", self.on_ts_entry)
        self.ts_box.bind("<Return>", self.on_ts_entry)
        self.ts_box.bind("<FocusOut>", self.on_ts_entry)

        ttk.Label(bar, text="缩放", style="Panel.TLabel").pack(side="left", padx=(8, 2))
        ttk.Button(bar, text="－", width=3, style="Tool.TButton",
                   command=lambda: self.timeline.zoom(-1)).pack(side="left", pady=4)
        ttk.Button(bar, text="＋", width=3, style="Tool.TButton",
                   command=lambda: self.timeline.zoom(1)).pack(side="left", pady=4)

        ttk.Button(bar, text="导出音频…", command=self.export_audio_dialog).pack(
            side="right", padx=6, pady=4)
        self.record_btn = ttk.Button(bar, text="● 录音", width=8, command=self.toggle_record)
        self.record_btn.pack(side="right", padx=4, pady=4)
        self.live_btn = ttk.Button(bar, text="🎹 弹奏录入", width=12,
                                   command=self.live_record_dialog)
        self.live_btn.pack(side="right", padx=4, pady=4)

    def _bind_keys(self):
        self.bind("<Control-n>", lambda e: self.new_project())
        self.bind("<Control-Shift-N>", lambda e: self.add_track_dialog())
        self.bind("<Control-o>", lambda e: self.open_project())
        self.bind("<Control-s>", lambda e: self.save_project())
        self.bind("<Control-i>", lambda e: self.import_midi())
        self.bind("<Control-l>", lambda e: self.load_sf2_dialog())
        self.bind("<Control-z>", lambda e: self.undo())
        self.bind("<Control-y>", lambda e: self.redo())
        self.bind("<Control-t>", lambda e: self.edit_time_dialog())
        self.bind("<Control-Shift-T>", lambda e: self.transpose_dialog())
        self.bind("<Control-Alt-l>", lambda e: self.velocity_dialog())
        self.bind("<Control-Alt-i>", lambda e: self.insert_gap_dialog())
        self.bind("<Control-Shift-J>", lambda e: self.import_jianpu_dialog())
        self.bind("<Control-Shift-R>", lambda e: self.live_record_dialog())
        self.bind("<Control-Alt-p>", lambda e: self.reverb_dialog())
        self.bind("<Home>", lambda e: self.set_playhead(0.0))
        self.bind("<space>", lambda e: self._space_pressed(e))
        # 片段剪贴板
        self.bind("<Control-c>", self._key_clip_copy)
        self.bind("<Control-x>", self._key_clip_cut)
        self.bind("<Control-v>", self._key_clip_paste)
        self.bind("<Delete>", self._key_delete)
        # 音轨剪贴板
        self.bind("<Control-Shift-C>", self._key_track_copy)
        self.bind("<Control-Shift-X>", self._key_track_cut)
        self.bind("<Control-Shift-V>", self._key_track_paste)
        self.bind("<Control-d>", self._key_track_dup)
        # 时间段剪贴板（跨轨）
        self.bind("<Control-Alt-c>", self._key_range_copy)
        self.bind("<Control-Alt-v>", self._key_range_paste)
        self.bind("<Control-Alt-m>", self._key_merge_clips)
        # 单独播放片段
        self.bind("<Control-e>", lambda e: self.play_selected_clip())
        self.bind("<Control-Shift-E>", lambda e: self.play_selected_clip(loop=True))
        self.bind("<Control-Shift-k>", lambda e: self.kbd_probe_dialog())
        # 电脑键盘弹奏：绑到全局（bindtags 里的 all），不管焦点落在本窗口哪个
        # 控件上都能收到；录入中或自检中且开了电脑键盘时才真正接管按键
        self.bind_all("<KeyPress>", self._kbd_key_press)
        self.bind_all("<KeyRelease>", self._kbd_key_release)
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    def _space_pressed(self, event):
        live = self._live
        if live is not None and live.get("kbd"):
            return "break"          # 录入中空格是琴键之外的东西，不切播放
        widget = self.focus_get()
        if widget is not None and isinstance(widget, (ttk.Entry, tk.Entry)):
            return None
        self.toggle_play()
        return "break"

    # ---------------------------------------------------------------- 状态
    def _set_status(self, text):
        try:
            self.status_var.set(text)
        except Exception:
            pass

    def _refresh_info(self):
        p = self.project
        notes = midi_io.count_notes(p)
        duration = p.duration
        text = "%d 条轨 · %d 个音符 · 时长 %s" % (len(p.tracks), notes, format_timecode(duration))
        fonts = getattr(p, "soundfonts", None) or []
        if fonts:
            text += " · 系统预设音色 + %d 个自定义音色库" % len(fonts)
        else:
            text += " · 系统预设音色（GM 128）"
        if (bool(getattr(p, "reverb_on", True))
                and float(getattr(p, "reverb_wet", 0.0) or 0.0) > 0.0):
            text += " · 混响开（余韵 %.1f 秒）" % float(
                getattr(p, "tail_seconds", 1.5) or 0.0)
        else:
            text += " · 混响关"
        air = [t for t in p.tracks if t.kind == "midi" and render.track_breath(t) > 0]
        if air:
            text += " · 气声 %d 条轨" % len(air)
        if render.project_wants_effects(p) and not realtime.available():
            text += " · 实时效果缺音频输出组件（导出的文件不受影响）"
        try:
            self.info_var.set(text)
        except Exception:
            pass

    def _refresh_note_list(self):
        """刷新下方右侧的音符列表（还没建列表时静默跳过）。"""
        nl = self.note_list
        if nl is None:
            return
        try:
            nl.refresh()
        except Exception:
            pass

    def sync_note_selection(self, from_roll=True):
        """选中的音符变了：让音符列表跟着点亮同一批音符。

        from_roll=True 表示是在卷帘里点的音符：列表除了选中，还要把那一行
        滚到可见处，实现"点哪儿、列表就跟到哪儿"的实时联动。
        """
        nl = self.note_list
        if nl is None:
            return
        try:
            nl.refresh_selection(scroll=bool(from_roll))
        except Exception:
            pass

    def sync_note_data(self, notes):
        """音符的数据在卷帘里被改动：列表对应行的数值实时跟随。"""
        nl = self.note_list
        if nl is None or not notes:
            return
        try:
            nl.update_note_rows(notes)
        except Exception:
            pass

    def focus_note_in_roll(self, notes):
        """在列表里点了音符：卷帘跟着把该音符滚进可见区并高亮。"""
        roll = getattr(self, "roll", None)
        if roll is None or not notes:
            return
        if isinstance(notes, (list, tuple)):
            target = notes[-1] if notes else None
        else:
            target = notes
        try:
            roll.ensure_note_visible(target)
        except Exception:
            pass

    def _clear_playing_highlight(self):
        """停止/暂停后清掉音符栏与列表里的黄色高亮。"""
        try:
            self.roll.clear_playing()
        except Exception:
            pass
        if self.note_list is not None:
            try:
                self.note_list.clear_playing()
            except Exception:
                pass

    def _apply_pane_visibility(self):
        """按“视图”菜单的勾选，显示或隐藏下半部分的两个窗口。"""
        show_roll = bool(self.show_roll_pane.get())
        show_list = bool(self.show_note_list_pane.get())
        try:
            self.paned.forget(self.lower_paned)
        except Exception:
            pass
        for pane in (self.roll, self.note_list):
            try:
                self.lower_paned.forget(pane)
            except Exception:
                pass
        if not (show_roll or show_list):
            return
        try:
            if show_roll:
                self.lower_paned.add(self.roll, weight=3)
            if show_list:
                self.lower_paned.add(self.note_list, weight=2)
            self.paned.add(self.lower_paned, weight=2)
        except Exception:
            pass
        try:
            self._refresh_note_list()
        except Exception:
            pass

    def toggle_roll_pane(self):
        self._apply_pane_visibility()
        self._set_status("音符栏（钢琴卷帘）已%s"
                         % ("显示" if self.show_roll_pane.get() else "隐藏"))

    def toggle_note_list_pane(self):
        self._apply_pane_visibility()
        self._set_status("音符列表已%s"
                         % ("显示" if self.show_note_list_pane.get() else "隐藏"))

    def show_both_panes(self):
        self.show_roll_pane.set(True)
        self.show_note_list_pane.set(True)
        self._apply_pane_visibility()
        self._set_status("音符栏与音符列表都已显示")

    def _refresh_all(self, keep_notes=True):
        if not keep_notes:
            self.selected_notes = []
        self._refresh_tempo_ts()
        self.timeline.redraw()
        self.roll.redraw()
        self._refresh_note_list()
        self._refresh_info()
        self._update_transport_buttons()

    def _update_transport_buttons(self):
        playing = self.transport.playing
        try:
            self.play_btn.configure(text="⏸ 暂停" if playing else "▶ 播放")
        except Exception:
            pass

    def toggle_follow_playhead(self):
        on = bool(self.follow_playhead.get())
        self._set_status("播放时视图%s跟随播放头" % ("会实时滚动" if on else "不再自动滚动"))

    def _follow_playhead(self, pos):
        """可选：播放时把视图滚到播放头附近；关闭时视图保持静止。"""
        self.timeline.follow_playhead(pos)
        clip = self.roll.clip()
        if clip is not None:
            # 卷帘已统一为工程绝对时间轴，跟随也按绝对位置算
            self.roll.follow_playhead(float(pos))

    def _mark_dirty(self, changed=True):
        self._dirty = changed

    def on_project_changed(self, message=""):
        """任何编辑之后统一走这里：重建事件表并刷新视图。"""
        self._mark_dirty()
        self._rebuild_events(keep_position=True)
        self._refresh_all()
        if message:
            self._set_status(message)

    # ------------------------------------------------- 速度 BPM / 拍号
    def _refresh_tempo_ts(self):
        """把工具栏上的 BPM / 拍号显示同步成工程当前值。"""
        try:
            self.tempo_var.set("%.2f" % self.project.tempo)
        except Exception:
            pass
        try:
            self.ts_var.set(format_time_signature(self.project.time_signature))
        except Exception:
            pass

    def on_tempo_entry(self, event=None):
        """工具栏的“速度 BPM”输入框：填错只提示不改，改动进撤销栈。"""
        try:
            value = float((self.tempo_var.get() or "").strip())
        except ValueError:
            self._set_status("速度要填数字（20~400 BPM），这次没改")
            self._refresh_tempo_ts()
            return
        value = max(20.0, min(400.0, value))
        if abs(value - float(self.project.tempo)) < 1e-9:
            self._refresh_tempo_ts()
            return
        self._push_undo()
        self.project.tempo = value
        self._refresh_tempo_ts()
        self.on_project_changed("速度已改成 %.2f BPM（网格、小节与位置换算跟着变）" % value)

    def on_ts_entry(self, event=None):
        """工具栏的“拍号”下拉：可挑常用拍号，也可自己写 6/8 这种。"""
        ts = parse_time_signature(self.ts_var.get())
        if ts is None:
            self._set_status("拍号写成 4/4、3/4、6/8 这样；分子 1~32，分母 1/2/4/8/16/32")
            self._refresh_tempo_ts()
            return
        if ts == tuple(self.project.time_signature):
            self._refresh_tempo_ts()
            return
        self._push_undo()
        self.project.set_time_signature(*ts)
        self._refresh_tempo_ts()
        self.on_project_changed("拍号已改成 %d/%d（小节线、网格与“第几小节”定位跟着变）"
                                % tuple(self.project.time_signature))

    # ---------------------------------------------------------------- 撤销
    def _push_undo(self):
        try:
            self._undo.append(self.project.snapshot())
            if len(self._undo) > UNDO_LIMIT:
                self._undo.pop(0)
            self._redo = []
        except Exception:
            pass

    def _push_undo_state(self, state):
        """把一份已经拍好的快照写进撤销栈（用于拖动这类"开始时记、结束时写"的操作）。"""
        if state is None:
            return
        try:
            self._undo.append(state)
            if len(self._undo) > UNDO_LIMIT:
                self._undo.pop(0)
            self._redo = []
        except Exception:
            pass

    def commit_note_drag(self, state):
        """卷帘里拖完音符：把拖动前的快照写进撤销栈，Ctrl+Z 可以整体还原。"""
        self._push_undo_state(state)

    def undo(self):
        if not self._undo:
            self._set_status("没有可撤销的操作")
            return
        try:
            self._redo.append(self.project.snapshot())
            self.project.restore(self._undo.pop())
        except Exception as exc:
            self._set_status("撤销失败：%s" % exc)
            return
        self.selected_clip = None
        self.selected_notes = []
        self.on_project_changed("已撤销")

    def redo(self):
        if not self._redo:
            self._set_status("没有可重做的操作")
            return
        try:
            self._undo.append(self.project.snapshot())
            self.project.restore(self._redo.pop())
        except Exception as exc:
            self._set_status("重做失败：%s" % exc)
            return
        self.selected_clip = None
        self.selected_notes = []
        self.on_project_changed("已重做")

    # ---------------------------------------------------------------- 事件
    def _fold_master_volume(self, events):
        """系统音源后端下把总音量折进音量控制器；后端自己能调增益时原样返回。"""
        backend = self.transport.backend
        if hasattr(backend, "set_gain") or abs(self.project.master_volume - 1.0) <= 1e-6:
            return events
        master = float(self.project.master_volume)
        for e in events:
            if e[3] == "cc" and e[5] == 7:
                e[6] = int(clamp(round(e[6] * master), 0, 127))
        return events

    def _realtime_tail(self):
        """播完后额外留给余韵的真实秒数：工程设置 + 混响尾巴，与导出口径一致。"""
        p = self.project
        tail = max(0.0, float(getattr(p, "tail_seconds", 1.5) or 0.0))
        if (bool(getattr(p, "reverb_on", True))
                and float(getattr(p, "reverb_wet", 0.0) or 0.0) > 0.0):
            sr = int(getattr(p, "sample_rate", 44100) or 44100)
            room = float(getattr(p, "reverb_room", fx.DEFAULT_ROOM))
            tail += float(fx.ir_frames(room, sr)) / float(sr)
        return tail

    def _rebuild_events(self, keep_position=True):
        """按当前工程重建走带事件表。系统音源后端下把总音量折进音量控制器。"""
        try:
            events = render.build_playback_events(self.project,
                                                  presets=self._lib_presets or self._presets,
                                                  apply_mix=True)
        except Exception as exc:
            self._set_status("事件表构建失败：%s" % exc)
            return
        self._fold_master_volume(events)
        end_time = float(self.project.duration)
        tail = self._realtime_tail()
        if self.transport.playing:
            self.transport.replace_events(events, end_time=end_time,
                                          position=self.transport.position,
                                          tail=tail)
        else:
            self.transport.set_events(events, end_time=end_time, tail=tail)

    # ---------------------------------------------------------------- 走带
    _FORWARD_MSG = ("position", "state", "loop", "finished")

    def _on_transport(self, msg):
        if msg.get("type") not in self._FORWARD_MSG:
            return
        try:
            self._ui.put(msg)
        except Exception:
            pass

    def _poll(self):
        try:
            while True:
                msg = self._ui.get_nowait()
                self._handle_message(msg)
        except queue.Empty:
            pass
        except Exception:
            pass
        try:
            self.after(UI_TICK_MS, self._poll)
        except Exception:
            pass

    def _handle_message(self, msg):
        kind = msg.get("type")
        if kind == "position":
            pos = float(msg.get("position", 0.0))
            if self.follow_playhead.get():
                self._follow_playhead(pos)
            self.timeline.redraw_playhead()
            self.roll.redraw_playhead()
            self.roll.set_play_position(pos)
            if self.note_list is not None:
                self.note_list.set_play_position(pos)
            if not self._pos_editing:
                try:
                    self.pos_var.set(format_timecode(pos))
                except Exception:
                    pass
        elif kind in ("state", "loop"):
            self._update_transport_buttons()
        elif kind == "finished":
            # 播完自动暂停：播放头停在末尾，不再跳回开头
            self._update_transport_buttons()
            pos = float(msg.get("position", self.transport.position))
            if not self._pos_editing:
                try:
                    self.pos_var.set(format_timecode(pos))
                except Exception:
                    pass
            self.timeline.redraw()
            self.roll.redraw()
        elif kind == "export_progress":
            self._set_status("渲染中 %5.1f%% %s" % (float(msg.get("ratio", 0.0)) * 100.0,
                                                  msg.get("text", "")))
        elif kind == "export_done":
            self._exporting = False
            info = msg.get("info", {})
            self._set_status("已导出 %s（%s）" % (info.get("path", ""),
                                               render.describe_export(info)))
            try:
                messagebox.showinfo("导出完成",
                                    "已导出 %s\n%s" % (info.get("path", ""),
                                                       render.describe_export(info)))
            except Exception:
                pass
        elif kind == "export_error":
            self._exporting = False
            self._set_status("导出失败：%s" % msg.get("error", ""))
            try:
                messagebox.showerror("导出失败", str(msg.get("error", "")))
            except Exception:
                pass

    def toggle_play(self):
        if self.transport.playing:
            self.transport.pause()
            self._clear_playing_highlight()
            self._set_status("已暂停（停在当前位置）")
        else:
            self._on_play()
        self._update_transport_buttons()

    def _on_play(self):
        self._rebuild_events()
        loop = None
        if self.project.loop_enabled and self.project.loop_end > self.project.loop_start:
            loop = (self.project.loop_start, self.project.loop_end)
        start = None
        end_now = float(self.project.duration)
        # 播完自动暂停后停在末尾：再按播放就从开头重新开始
        if end_now > 0.05 and self.transport.position >= end_now - 1e-3:
            start = 0.0
        try:
            self.transport.play(start=start, speed=self.speed, loop=loop,
                                end_time=end_now, tail=self._realtime_tail())
        except Exception as exc:
            self._set_status("无法播放：%s" % exc)
            try:
                messagebox.showwarning("无法播放", str(exc))
            except Exception:
                pass
            return
        self._update_transport_buttons()

    def on_stop(self):
        self.transport.stop(keep_position=True)
        self._clear_playing_highlight()
        self._update_transport_buttons()
        self._set_status("已停止（停在当前位置）")

    def set_playhead(self, position, seek=True):
        position = max(0.0, float(position))
        if seek:
            now = time.monotonic()
            if not self.transport.playing:
                self._last_seek = now
                self._seek_now(position)
            elif now - self._last_seek >= 0.15:
                # 播放中拖动播放头时限制重启频率，避免卡顿
                self._last_seek = now
                self._pending_seek = None
                self._seek_now(position)
            else:
                self._pending_seek = position
                if self._pending_job is None:
                    self._pending_job = self.after(150, self._flush_seek)
        if not self._pos_editing:
            try:
                self.pos_var.set(format_timecode(position))
            except Exception:
                pass
        self.timeline.redraw_playhead()
        self.roll.redraw_playhead()
        if self.transport.playing:
            self.roll.set_play_position(position)
            if self.note_list is not None:
                self.note_list.set_play_position(position)
        else:
            self._clear_playing_highlight()
        self._update_transport_buttons()

    def _seek_now(self, position):
        was_playing = self.transport.playing
        try:
            self.transport.seek(position, resume=False)
        except Exception:
            return
        if was_playing:
            # 重新起播，循环等设置一并带上
            self._on_play()

    def _flush_seek(self):
        self._pending_job = None
        if self._pending_seek is not None:
            position = self._pending_seek
            self._pending_seek = None
            self._last_seek = time.monotonic()
            self._seek_now(position)

    # ---- 速度：手动输入数字 ----
    def on_speed_entry(self, event=None):
        text = self.speed_var.get().strip()
        value = None
        try:
            value = float(text)
        except ValueError:
            value = None
        if value is None:
            self._set_status("速度请填数字，例如 1、0.5、1.25（范围 %.2f–%.2f）"
                             % (SPEED_MIN, SPEED_MAX))
            self.sync_speed_entry()
            return
        if value < SPEED_MIN or value > SPEED_MAX:
            self._set_status("速度超出范围，已限制在 %.2f–%.2f" % (SPEED_MIN, SPEED_MAX))
        self.set_speed(value, sync_entry=True)

    def set_speed(self, value, sync_entry=False):
        value = float(clamp(value, SPEED_MIN, SPEED_MAX))
        self.speed = value
        try:
            self.transport.set_speed(value)
        except Exception:
            pass
        if sync_entry:
            self.sync_speed_entry()
        self._set_status("播放速度：%.2f 倍%s" % (value, "（播放中即时生效）"
                       if self.transport.playing else ""))

    def sync_speed_entry(self):
        try:
            self.speed_var.set("%.2f" % self.speed)
        except Exception:
            pass

    # ---- 音量：手动输入数字 ----
    def on_master_entry(self, event=None):
        text = self.master_var.get().strip().rstrip("%")
        try:
            percent = float(text)
        except ValueError:
            self._set_status("音量请填数字，例如 100、80、120（范围 %d–%d）"
                             % (int(MASTER_MIN * 100), int(MASTER_MAX * 100)))
            self.sync_master_entry()
            return
        if percent < MASTER_MIN * 100 or percent > MASTER_MAX * 100:
            self._set_status("音量超出范围，已限制在 %d–%d"
                             % (int(MASTER_MIN * 100), int(MASTER_MAX * 100)))
        self.set_master_volume(percent / 100.0)

    def set_master_volume(self, value):
        value = float(clamp(value, MASTER_MIN, MASTER_MAX))
        self.project.master_volume = value
        backend = self.transport.backend
        if hasattr(backend, "set_gain"):
            try:
                backend.set_gain(float(self.project.sf2_gain) * value)
            except Exception:
                pass
        else:
            self._rebuild_events(keep_position=True)
        self.sync_master_entry()
        self._refresh_info()
        self._set_status("播放音量：%d%%%s" % (int(round(value * 100)),
                       "（已即时应用）" if self.transport.playing else ""))

    def sync_master_entry(self):
        try:
            self.master_var.set("%d" % int(round(self.project.master_volume * 100)))
        except Exception:
            pass

    # ---- 位置：手动输入时间码 ----
    def _on_pos_focus_in(self, event=None):
        self._pos_editing = True

    def _on_pos_focus_out(self, event=None):
        self._pos_editing = False
        self._sync_pos_entry()

    def on_position_entry(self, event=None):
        text = self.pos_var.get()
        value = parse_timecode(text)
        if value is None:
            self._set_status("位置请填时间，写法如 12.5、1:02.5、1:02:03.500")
            self._sync_pos_entry()
            return
        if value > self.project.duration:
            self._set_status("位置超出曲子长度（%s），已停在末尾"
                             % format_timecode(self.project.duration))
            value = float(self.project.duration)
        self.set_playhead(value)
        self._set_status("播放位置：%s" % format_timecode(value))

    def _sync_pos_entry(self):
        try:
            self.pos_var.set(format_timecode(self.transport.position))
        except Exception:
            pass

    # ---------------------------------------------------------------- 循环
    def toggle_loop(self):
        self.project.loop_enabled = bool(self.loop_var.get())
        if self.project.loop_enabled:
            end = float(self.project.loop_end)
            if end <= self.project.loop_start:
                self.project.loop_end = self.project.loop_start + 4.0
            self._set_status("循环开启：%s → %s"
                             % (format_timecode(self.project.loop_start),
                                format_timecode(self.project.loop_end)))
        else:
            self._set_status("循环关闭")
        self.timeline.redraw()
        if self.transport.playing:
            self._on_play()

    def toggle_metronome(self):
        self.project.metronome = bool(self.metro_var.get())
        self._set_status("节拍器%s" % ("开启" if self.project.metronome else "关闭"))

    def on_snap_change(self, event=None):
        self.project.snap = self.snap_var.get()
        self.snap_on = self.project.snap != "关闭"
        self._set_status("网格：%s%s" % (self.project.snap, "" if self.snap_on else "（不吸附）"))
        self.timeline.redraw()
        self.roll.redraw()

    # ---------------------------------------------------------------- 选择
    def select_track(self, index):
        self.selected_track_index = int(index)
        self.timeline.redraw()

    def select_clip(self, clip):
        self.selected_clip = clip
        self.selected_notes = []
        if isinstance(clip, MidiClip):
            # 点到 MIDI 片段就把卷帘移到它的第一个音符处，不要停在空白
            self.roll.focus_first_note()
        else:
            self.roll.redraw()
        if clip is not None:
            name = getattr(clip, "name", "片段")
            self._set_status("已选中片段：%s" % name)
        self._refresh_note_list()

    def show_roll(self, clip):
        if clip is None:
            return
        self.selected_clip = clip
        self.selected_notes = []
        self.roll.scroll_to_clip()
        self.roll.redraw()
        self._set_status("已打开钢琴卷帘：%s" % getattr(clip, "name", "片段"))
        self._refresh_note_list()

    def current_track_index(self):
        index = int(self.selected_track_index)
        if 0 <= index < len(self.project.tracks):
            return index
        return 0 if self.project.tracks else -1

    def current_track_is_drum(self):
        index = self.current_track_index()
        if index < 0:
            return False
        return bool(self.project.tracks[index].is_drum)

    def _selected_track(self):
        index = self.current_track_index()
        if index < 0:
            return None
        return self.project.tracks[index]

    # ---------------------------------------------------------------- 轨道
    def add_track_dialog(self):
        self._push_undo()
        default = "音轨 %d" % (len(self.project.tracks) + 1)
        name = simpledialog.askstring("新增轨道", "轨道名称：", initialvalue=default, parent=self)
        if name is None:
            return
        kind = simpledialog.askstring("新增轨道", "类型：填 midi（乐器）或 audio（音频）",
                                      initialvalue="midi", parent=self)
        kind = "audio" if str(kind).strip().lower().startswith("a") else "midi"
        track = self.project.add_track(Track(name or default, kind))
        self.selected_track_index = len(self.project.tracks) - 1
        self.on_project_changed("已新增%s轨：%s" % ("音频" if kind == "audio" else "乐器", name or default))

    def delete_track(self, index):
        if not (0 <= int(index) < len(self.project.tracks)):
            return
        track = self.project.tracks[int(index)]
        if messagebox.askyesno("删除轨道", "确定删除“%s”这条轨道吗？" % track.name):
            self._push_undo()
            self.project.remove_track(track)
            self.selected_track_index = max(0, min(self.selected_track_index,
                                                   len(self.project.tracks) - 1))
            if self.selected_clip is not None and self.selected_clip not in [
                    c for t in self.project.tracks for c in t.clips]:
                self.selected_clip = None
            self.on_project_changed("已删除轨道：%s" % track.name)

    def set_track_volume(self, index, value):
        if not (0 <= int(index) < len(self.project.tracks)):
            return
        self.project.tracks[int(index)].volume = float(clamp(value, 0.0, 2.0))
        self._rebuild_events(keep_position=True)
        self._mark_dirty()

    def set_track_pan(self, index, value):
        if not (0 <= int(index) < len(self.project.tracks)):
            return
        self.project.tracks[int(index)].pan = float(clamp(value, -1.0, 1.0))
        self._rebuild_events(keep_position=True)
        self._mark_dirty()

    def choose_track_instrument(self, index):
        if not (0 <= int(index) < len(self.project.tracks)):
            return
        track = self.project.tracks[int(index)]
        if track.kind != "midi":
            self._set_status("音频轨不需要选乐器")
            return
        self.track_props_dialog(track_index=int(index))

    def apply_track_props(self, track, values):
        """把轨道属性对话框里填的一整套值写到轨上并立即生效。

        “音色库预设名”与“乐器编号”两个框都可能被改，以这一轮真正改过的那个为准：
        发声时预设名优先，若让旧名字压住新编号，用户就会觉得“换了音色却没变化”。
        """
        def as_float(text, default):
            try:
                return float(str(text).strip())
            except (TypeError, ValueError):
                return default

        track.name = (values.get("名称", track.name) or track.name)
        track.volume = clamp(as_float(values.get("音量 %"), track.volume * 100) / 100.0,
                             0.0, 2.0)
        track.pan = clamp(as_float(values.get("声像 -100~100"), track.pan * 100) / 100.0,
                          -1.0, 1.0)
        if track.kind == "midi":
            before_program = int(track.program)
            before_name = track.preset_name or ""
            program = int(clamp(as_float(values.get("乐器编号 0-127"), before_program),
                                0, 127))
            src_text = (values.get("音色来源 system/sf2", "") or "").strip().lower()
            track.sound_source = ("sf2" if ("sf2" in src_text or "自定" in src_text)
                                  else "system")
            lib_no = as_float(values.get("自定义库序号 从1", 1), 1)
            track.sf2_index = max(0, int(lib_no) - 1)
            preset = (values.get("音色库预设名", "") or "").strip()
            track.program = program
            if preset != before_name:
                track.preset_name = preset or None
            elif program != before_program:
                track.preset_name = None
            else:
                track.preset_name = preset or None
            if preset and not self._lib_presets:
                self._set_status("还没有追加自定义音色库，预设名先记下来，加了库就能用")
            # 气息：填数字就按数字发（MIDI CC2 + 一层气声），留空就按音色自动
            raw_breath = (values.get("气息 0-127 空=自动", "") or "").strip()
            if raw_breath == "":
                track.breath = None
            else:
                track.breath = int(clamp(as_float(raw_breath, 55.0), 0, 127))
            track.mod = int(clamp(as_float(values.get("颤音 0-127", 0), 0), 0, 127))
        self._normalize_instrument(track)
        self._mirror_instrument_to_clips(track)
        self._push_undo()
        self._swap_backend()
        self._announce_instrument(track, prefix="已更新轨道")

    def track_props_dialog(self, track_index=None):
        index = self.current_track_index() if track_index is None else int(track_index)
        if index < 0 or index >= len(self.project.tracks):
            self._set_status("请先选中一条轨道")
            return
        track = self.project.tracks[index]
        dialog = self._make_dialog("轨道属性：%s" % track.name, "360x330")
        rows = [("名称", tk.StringVar(value=track.name)),
                ("音量 %", tk.StringVar(value="%d" % int(round(track.volume * 100)))),]
        if track.kind == "midi":
            rows += [("声像 -100~100",
                      tk.StringVar(value="%d" % int(round(track.pan * 100)))),
                     ("乐器编号 0-127", tk.StringVar(value="%d" % track.program)),
                     ("音色库预设名", tk.StringVar(value=track.preset_name or "")),
                     ("音色来源 system/sf2",
                      tk.StringVar(value=getattr(track, "sound_source", "system"))),
                     ("自定义库序号 从1",
                      tk.StringVar(value="%d" % (int(getattr(track, "sf2_index", 0)) + 1))),
                     ("气息 0-127 空=自动",
                      tk.StringVar(value="" if getattr(track, "breath", None) is None
                                    else "%d" % int(track.breath))),
                     ("颤音 0-127",
                      tk.StringVar(value="%d" % int(getattr(track, "mod", 0) or 0)))]
        else:
            rows += [("声像 -100~100",
                      tk.StringVar(value="%d" % int(round(track.pan * 100))),
                      )]
        vars_ = []
        for i, row in enumerate(rows):
            label, var = row[0], row[1]
            ttk.Label(dialog.work, text=label).grid(row=i, column=0, sticky="w", padx=6, pady=3)
            ttk.Entry(dialog.work, textvariable=var, width=18).grid(row=i, column=1, padx=6, pady=3)
            vars_.append((label, var))

        def apply():
            values = {label: var.get() for label, var in vars_}
            self.apply_track_props(track, values)
            dialog.destroy()


        self._finish_dialog(dialog, apply)

    # ---------------------------------------------------------------- 演奏效果
    def reverb_dialog(self):
        """混响 / 余韵设置：洞箫这类吹管音色最缺的就是它。"""
        p = self.project
        on_var = tk.StringVar(value="是" if getattr(p, "reverb_on", True) else "否")
        room_var = tk.StringVar(
            value="%.2f" % float(getattr(p, "reverb_room", fx.DEFAULT_ROOM)))
        damp_var = tk.StringVar(
            value="%.2f" % float(getattr(p, "reverb_damp", fx.DEFAULT_DAMP)))
        wet_var = tk.StringVar(
            value="%.2f" % float(getattr(p, "reverb_wet", fx.DEFAULT_WET)))
        width_var = tk.StringVar(
            value="%.2f" % float(getattr(p, "reverb_width", fx.DEFAULT_WIDTH)))
        hpf_var = tk.StringVar(
            value="%.0f" % float(getattr(p, "reverb_hpf", fx.DEFAULT_HPF)))
        tail_var = tk.StringVar(
            value="%.1f" % float(getattr(p, "tail_seconds", 1.5)))
        rows = [("混响 是/否", on_var),
                ("房间大小 0~1", room_var),
                ("阻尼 0~1（大=闷）", damp_var),
                ("混响量 0~1", wet_var),
                ("立体声宽度 0~1", width_var),
                ("湿声低切 Hz 20~4000", hpf_var),
                ("尾巴保留 秒 0~8", tail_var)]
        dialog = self._make_dialog("演奏效果：混响与余韵", "560x660",
                                   resizable=True, min_size=(480, 360))
        body = self._scrollable_body(dialog)
        ttk.Label(body,
                  text="这个窗口可以拉大；内容比窗口高时，用右侧滚动条或鼠标滚轮往下看。",
                  style="Panel.TLabel",
                  wraplength=520).grid(row=0, column=0, columnspan=2, sticky="w",
                                       padx=8, pady=(6, 2))
        for i, (label, var) in enumerate(rows):
            ttk.Label(body, text=label).grid(row=i + 1, column=0, sticky="w",
                                             padx=8, pady=3)
            ttk.Entry(body, textvariable=var, width=12).grid(
                row=i + 1, column=1, padx=8, pady=3)
        ttk.Label(body,
                  text="混响量大于 0 才有余韵；播放与导出用的是同一套参数，听到的就是导出的。",
                  style="Panel.TLabel",
                  wraplength=520).grid(row=len(rows) + 1, column=0, columnspan=2,
                                       sticky="w", padx=8, pady=(6, 2))
        ttk.Label(body,
                  text="四档预设的差别：小房间近而闷、尾巴短；厅堂远而亮、尾巴长；"
                       "洞箫最湿。嫌不够就用下面的预设，或直接把混响量往上填。",
                  style="Panel.TLabel",
                  wraplength=520).grid(row=len(rows) + 2, column=0,
                                       columnspan=2, sticky="w", padx=8, pady=(0, 2))
        bar = ttk.Frame(body)
        bar.grid(row=len(rows) + 3, column=0, columnspan=2, sticky="w",
                 padx=8, pady=4)
        ttk.Label(bar, text="预设：").pack(side="left")

        def fill(room, damp, wet, width, hpf):
            on_var.set("是" if wet > 0.0 else "否")
            room_var.set("%.2f" % room)
            damp_var.set("%.2f" % damp)
            wet_var.set("%.2f" % wet)
            width_var.set("%.2f" % width)
            hpf_var.set("%.0f" % hpf)

        for name in ("洞箫·气声余韵", "厅堂", "小房间", "关闭"):
            values = fx.PRESETS.get(name)
            if not values:
                continue
            ttk.Button(bar, text=name, width=14,
                       command=lambda v=values: fill(*v)).pack(side="left", padx=3)

        def parse(text, lo, hi):
            try:
                value = float(str(text).strip())
            except (TypeError, ValueError):
                return None
            if value != value or value < lo or value > hi:
                return None
            return value

        def apply():
            room = parse(room_var.get(), 0.0, 1.0)
            damp = parse(damp_var.get(), 0.0, 1.0)
            wet = parse(wet_var.get(), 0.0, 1.0)
            width = parse(width_var.get(), 0.0, 1.0)
            hpf = parse(hpf_var.get(), 20.0, 4000.0)
            tail = parse(tail_var.get(), 0.0, 8.0)
            values = (("房间大小", room), ("阻尼", damp), ("混响量", wet),
                      ("立体声宽度", width), ("湿声低切", hpf), ("余韵延续", tail))
            bad = [name for name, value in values if value is None]
            if bad:
                messagebox.showwarning(
                    "演奏效果", "这几项填得不对：%s" % "、".join(bad), parent=dialog)
                return
            self._push_undo()
            p.reverb_on = str(on_var.get()).strip() in ("是", "1", "true", "True",
                                                        "on", "ON")
            p.reverb_room = room
            p.reverb_damp = damp
            p.reverb_wet = wet
            p.reverb_width = width
            p.reverb_hpf = hpf
            p.tail_seconds = tail
            dialog.destroy()
            self._swap_backend()
            self.on_project_changed("演奏效果已更新：%s" % realtime.describe(p))

        self._finish_dialog(dialog, apply)

    def apply_reverb_preset(self, name):
        """一键套用一个混响预设。"""
        values = fx.PRESETS.get(name)
        if not values:
            self._set_status("没有这个预设：%s" % name)
            return
        room, damp, wet, width, hpf = values
        p = self.project
        self._push_undo()
        p.reverb_on = wet > 0.0
        p.reverb_room = room
        p.reverb_damp = damp
        p.reverb_wet = wet
        p.reverb_width = width
        p.reverb_hpf = hpf
        self._swap_backend()
        self.on_project_changed("演奏效果预设：%s（%s）"
                                % (name, realtime.describe(p)))

    # ---------------------------------------------------------------- 片段
    def add_clip_at(self, index, t):
        if not (0 <= int(index) < len(self.project.tracks)):
            return
        track = self.project.tracks[int(index)]
        start = max(0.0, float(t))
        if track.kind == "midi":
            clip = MidiClip("新片段", start, 2.0,
                            channel=track.channel if track.channel is not None else 0,
                            program=track.program)
        else:
            clip = AudioClip("新片段", start, 2.0)
        self._push_undo()
        track.add_clip(clip)
        self.selected_track_index = int(index)
        self.selected_clip = clip
        self.on_project_changed("在 %s 处新增片段" % format_timecode(start))

    def delete_clip(self, index, clip):
        if clip is None:
            return
        track = self._track_of_clip(clip)
        if track is None:
            return
        self._push_undo()
        track.remove_clip(clip)
        if self.selected_clip is clip:
            self.selected_clip = None
            self.selected_notes = []
        self.roll.redraw()
        self.on_project_changed("已删除片段：%s" % getattr(clip, "name", "片段"))

    def duplicate_clip(self, index, clip):
        if clip is None:
            return
        track = self._track_of_clip(clip)
        if track is None:
            return
        self._push_undo()
        if isinstance(clip, MidiClip):
            copy = MidiClip(clip.name + " 副本", clip.end, clip.length,
                            [n.clone() for n in clip.notes], clip.channel,
                            clip.program, clip.bank_msb, clip.bank_lsb, clip.color)
            copy.loop_count = clip.loop_count
            copy.preset_name = clip.preset_name
        else:
            copy = AudioClip(clip.name + " 副本", clip.end, clip.length,
                             clip.source_path, clip.source_offset, clip.gain, clip.color)
        track.add_clip(copy)
        self.selected_clip = copy
        self.selected_notes = []
        self.roll.focus_first_note()
        self.on_project_changed("已复制片段：%s" % copy.name)

    def rename_clip(self, clip):
        if clip is None:
            return
        name = simpledialog.askstring("重命名片段", "新的名称：",
                                      initialvalue=getattr(clip, "name", "片段"), parent=self)
        if not name:
            return
        self._push_undo()
        clip.name = name
        self.on_project_changed("片段已重命名为：%s" % name)

    def set_clip_loop(self, clip, count):
        if clip is None:
            return
        self._push_undo()
        clip.set_loop(count)
        self.on_project_changed("片段“%s”循环 %d 次" % (getattr(clip, "name", "片段"), int(count)))

    def toggle_clip_mute(self, clip):
        if clip is None:
            return
        self._push_undo()
        clip.muted = not clip.muted
        self.on_project_changed("片段“%s”%s" % (getattr(clip, "name", "片段"),
                               "已静音" if clip.muted else "已取消静音"))

    def _track_of_clip(self, clip):
        for track in self.project.tracks:
            if clip in track.clips:
                return track
        return None

    def _first_midi_clip(self, track):
        """一条轨道里时间最早的 MIDI 片段；复制音轨后用它让卷帘跟着显示音符。"""
        if track is None:
            return None
        try:
            for clip in track.sorted_clips():
                if isinstance(clip, MidiClip):
                    return clip
        except Exception:
            for clip in getattr(track, "clips", []):
                if isinstance(clip, MidiClip):
                    return clip
        return None

    def _clip_ref(self):
        """当前编辑目标：返回 (所属轨道, 片段)；没有则 (None, None)。"""
        clip = self.selected_clip
        if clip is None:
            return None, None
        return self._track_of_clip(clip), clip

    # ------------------------------------------------------- 跨进程片段剪贴板
    def _sync_clipboard_from_external(self):
        """粘贴前先看看系统剪贴板 / 共享文件里有没有别的窗口复制过来的片段。

        只有「另一个音乐工坊窗口（别的进程）复制过来的」才换成本窗口的片段剪贴板，
        返回来源文字（"系统剪贴板" / "共享剪贴板"）；没有别的窗口的数据、
        或那只是本窗口自己刚复制的那份，就返回 ""，照旧用内存里的。
        """
        clips, where, sender = clipboard.fetch(self)
        if not clips or clipboard.is_own(sender):
            return ""
        self._clip_clipboard = clips
        self._clip_origin = {"system": "系统剪贴板",
                             "file": "共享剪贴板"}.get(where, "剪贴板")
        return self._clip_origin

    def _origin_suffix(self, origin):
        """粘贴提示里用的来源后缀（本窗口复制的就不加）。"""
        if not origin:
            return ""
        return "，来自另一个「音乐工坊」窗口的%s" % origin

    def pull_shared_clipboard(self):
        """菜单命令：把别的窗口复制过来的片段取过来，之后 Ctrl+V 就能粘贴。"""
        origin = self._sync_clipboard_from_external()
        if origin:
            self._set_status("剪贴板里已有 %s（%s），Ctrl+V 可粘贴到当前轨道"
                             % (clipboard.describe(self._clip_clipboard), origin))
        elif self._clip_clipboard:
            self._set_status("剪贴板里是本窗口复制的 %s，Ctrl+V 可粘贴"
                             % clipboard.describe(self._clip_clipboard))
        else:
            self._set_status("系统剪贴板与共享文件里都没有片段"
                             "（在另一个窗口 Ctrl+C 复制片段后再试）")
        return origin

    # ------------------------------------------------------- 跨进程时间段剪贴板
    def _sync_range_clipboard_from_external(self):
        """粘贴时间段前，先看看别的窗口有没有从它的时间段剪贴板复制过来的内容。

        只有「另一个音乐工坊窗口（别的进程）复制过来的」才换成本窗口的时间段剪贴板，
        返回来源文字（"系统剪贴板" / "共享剪贴板"）；没有别的窗口的数据、
        或那只是本窗口自己刚复制的那份，就返回 ""，照旧用内存里的。
        """
        cb, where, sender = clipboard.fetch_range(self)
        if not cb or clipboard.is_own(sender):
            return ""
        self._range_clipboard = cb
        self._range_origin = {"system": "系统剪贴板",
                              "file": "共享剪贴板"}.get(where, "剪贴板")
        return self._range_origin

    def pull_shared_range_clipboard(self):
        """菜单命令：把别的窗口复制过来的时间段内容取过来，之后就能粘贴到别处。"""
        origin = self._sync_range_clipboard_from_external()
        if origin:
            self._set_status("时间段剪贴板里已有 %s（%s），"
                             "用“编辑 → 粘贴时间段内容…”放到别处"
                             % (clipboard.describe_range(self._range_clipboard), origin))
        elif self._range_clipboard:
            self._set_status("时间段剪贴板里是本窗口复制的 %s"
                             % clipboard.describe_range(self._range_clipboard))
        else:
            self._set_status("系统剪贴板与共享文件里都没有时间段内容"
                             "（在另一个窗口“复制时间段内容…”后再试）")
        return origin

    # ------------------------------------------------------- 片段剪贴板（跨轨）
    def copy_selected_clip(self):
        _track, clip = self._clip_ref()
        if clip is None:
            self._set_status("先在时间线里选中一个片段（Ctrl+C 复制片段）")
            return False
        self._clip_clipboard = [clip.clone()]
        ok_sys, ok_file = clipboard.publish(self, self._clip_clipboard)
        self._clip_origin = ""
        self._set_status("已复制片段“%s”（Ctrl+V 可粘贴到任意同类轨道%s）"
                         % (getattr(clip, "name", "片段"),
                            clipboard.publish_hint(ok_sys, ok_file)))
        return True

    def cut_selected_clip(self):
        track, clip = self._clip_ref()
        if clip is None:
            self._set_status("先在时间线里选中一个片段（Ctrl+X 剪切片段）")
            return False
        self._clip_clipboard = [clip.clone()]
        ok_sys, ok_file = clipboard.publish(self, self._clip_clipboard)
        self._clip_origin = ""
        self._push_undo()
        track.remove_clip(clip)
        if self.selected_clip is clip:
            self.selected_clip = None
            self.selected_notes = []
        self.roll.redraw()
        self.on_project_changed("已剪切片段“%s”（可粘贴到别的轨道%s）"
                                % (getattr(clip, "name", "片段"),
                                   clipboard.publish_hint(ok_sys, ok_file)))
        return True

    def paste_clip(self, index=None, at=None, mode=None, origin=""):
        """把剪贴板里的片段粘贴到目标轨道的指定时间（默认播放头处）。

        mode：None 用当前「粘贴方式」；"replace" 先把目标时间段清空再写入（覆盖），
        "overlay" 叠加写入（不删原有内容）。
        origin：内容来自别的窗口时传来源文字，只在状态提示里说明。
        """
        if not self._clip_clipboard:
            self._set_status("剪贴板里还没有片段（先用 Ctrl+C 复制一个片段）")
            return None
        mode = self.paste_mode if mode is None else str(mode)
        if index is None:
            index = self.current_track_index()
        if not (0 <= int(index) < len(self.project.tracks)):
            self._set_status("请先选中一条目标轨道")
            return None
        track = self.project.tracks[int(index)]
        where = self.transport.position if at is None else max(0.0, float(at))
        # 只有同类型的片段能落到这条轨上
        usable = [s for s in self._clip_clipboard if track.kind == s.kind]
        if not usable:
            self._set_status("“%s”是%s轨，装不了这段%s"
                             % (track.name,
                                "音频" if track.kind == "audio" else "乐器",
                                "音频" if self._clip_clipboard[0].kind == "audio" else "MIDI"))
            return None
        base = min(float(s.start) for s in usable)
        made = []
        for src in usable:
            copy = src.clone()
            copy.start = max(0.0, where + (float(src.start) - base))
            made.append(copy)
        span0 = min(float(c.start) for c in made)
        span1 = max(float(c.end) for c in made)
        self._push_undo()
        if mode == "replace" and span1 > span0:
            # 覆盖：先把目标时间段里的原有内容清掉（与「删除时间段内容」同一套处理）
            model.track_remove_range(track, span0, span1, ripple=False)
        for copy in made:
            track.add_clip(copy)
        track.clips.sort(key=lambda c: float(c.start))
        self.selected_track_index = int(index)
        self.selected_clip = made[-1]
        self.selected_notes = []
        self.roll.focus_first_note()
        missing = 0
        for copy in made:
            if getattr(copy, "kind", "") == "audio":
                src = getattr(copy, "source_path", None)
                if not (src and os.path.isfile(src)):
                    missing += 1
        extra = self._origin_suffix(origin)
        if missing:
            extra += "，另有 %d 个音频片段引用的音频文件在本机找不到" % missing
        self.on_project_changed("已粘贴 %d 个片段到“%s”的 %s（%s%s）"
                                % (len(made), track.name, format_timecode(where),
                                   self.paste_mode_label(mode), extra))
        return made[-1]

    def paste_clip_shortcut(self):
        """Ctrl+V 与菜单「粘贴片段到当前轨道」的入口：先跟系统剪贴板同步再粘贴。"""
        origin = self._sync_clipboard_from_external()
        return self.paste_clip(origin=origin)

    def delete_selected_clip(self):
        track, clip = self._clip_ref()
        if clip is None:
            self._set_status("先在时间线里选中一个片段（Delete 删除片段）")
            return False
        self._push_undo()
        track.remove_clip(clip)
        self.selected_clip = None
        self.selected_notes = []
        self.roll.redraw()
        self.on_project_changed("已删除片段“%s”" % getattr(clip, "name", "片段"))
        return True

    def move_clip_to_track(self, clip, target_index, new_start=None, push_undo=True):
        """把片段换到别的轨道（拖到别的轨道上时用）。类型不同则不换。"""
        if clip is None:
            return False
        index = int(target_index)
        if not (0 <= index < len(self.project.tracks)):
            return False
        src = self._track_of_clip(clip)
        if src is None:
            return False
        target = self.project.tracks[index]
        if src is target:
            if new_start is not None:
                clip.start = max(0.0, float(new_start))
            return False
        if target.kind != src.kind:
            self._set_status("“%s”是%s轨，装不了这段%s"
                             % (target.name,
                                "音频" if target.kind == "audio" else "乐器",
                                "音频" if clip.kind == "audio" else "MIDI"))
            return False
        if push_undo:
            self._push_undo()
        src.remove_clip(clip)
        if new_start is not None:
            clip.start = max(0.0, float(new_start))
        target.add_clip(clip)
        self.selected_track_index = index
        return True

    # ------------------------------------------------------- 音轨剪贴板
    def _unique_track_name(self, base):
        names = [t.name for t in self.project.tracks]
        if base not in names:
            return base
        i = 2
        while ("%s %d" % (base, i)) in names:
            i += 1
        return "%s %d" % (base, i)

    def _remove_track_at(self, index, note=""):
        if not (0 <= int(index) < len(self.project.tracks)):
            return False
        track = self.project.tracks[int(index)]
        self._push_undo()
        self.project.remove_track(track)
        self.selected_track_index = max(0, min(int(index), len(self.project.tracks) - 1))
        if self.selected_clip is not None and self._track_of_clip(self.selected_clip) is None:
            self.selected_clip = None
            self.selected_notes = []
        self.on_project_changed(note or ("已删除轨道“%s”" % track.name))
        return True

    def copy_current_track(self):
        index = self.current_track_index()
        if index < 0:
            self._set_status("请先选中一条轨道")
            return False
        self._track_clipboard = self.project.tracks[index].clone()
        self._set_status("已复制音轨“%s”（Ctrl+Shift+V 粘贴到当前轨下方）"
                         % self._track_clipboard.name)
        return True

    def cut_current_track(self):
        index = self.current_track_index()
        if index < 0:
            self._set_status("请先选中一条轨道")
            return False
        track = self.project.tracks[index]
        self._track_clipboard = track.clone()
        if not messagebox.askyesno("剪切音轨",
                                   "把“%s”从工程里剪掉吗？（已存进剪贴板，可撤销）"
                                   % track.name):
            self._track_clipboard = None
            return False
        return self._remove_track_at(index, "已剪切音轨“%s”" % track.name)

    def paste_track(self, at_index=None):
        if self._track_clipboard is None:
            self._set_status("音轨剪贴板是空的（先用 Ctrl+Shift+C 复制一条音轨）")
            return None
        if at_index is None:
            at_index = self.current_track_index() + 1
        copy = self._track_clipboard.clone()
        copy.name = self._unique_track_name(copy.name)
        self._push_undo()
        idx = self.project.insert_track(at_index, copy)
        self.selected_track_index = idx
        self.selected_clip = self._first_midi_clip(copy)
        self.selected_notes = []
        if self.selected_clip is not None:
            self.roll.focus_first_note()
        else:
            self.roll.redraw()
        self.on_project_changed("已粘贴音轨“%s”到第 %d 条" % (copy.name, idx + 1))
        return copy

    def duplicate_track(self, index=None):
        if index is None:
            index = self.current_track_index()
        if not (0 <= int(index) < len(self.project.tracks)):
            self._set_status("请先选中一条轨道")
            return None
        track = self.project.tracks[int(index)]
        copy = track.clone()
        copy.name = self._unique_track_name(track.name)
        self._push_undo()
        idx = self.project.insert_track(int(index) + 1, copy)
        self.selected_track_index = idx
        self.selected_clip = self._first_midi_clip(copy)
        self.selected_notes = []
        if self.selected_clip is not None:
            self.roll.focus_first_note()
        else:
            self.roll.redraw()
        self.on_project_changed("已复制音轨“%s”到下方" % copy.name)
        return copy

    def delete_current_track(self):
        index = self.current_track_index()
        if index < 0:
            self._set_status("请先选中一条轨道")
            return False
        track = self.project.tracks[index]
        if not messagebox.askyesno("删除轨道", "确定删除“%s”这条轨道吗？" % track.name):
            return False
        return self._remove_track_at(index, "已删除轨道“%s”" % track.name)

    def delete_selected(self):
        """Delete 键：有选中音符就删音符，否则删选中的片段。"""
        clip = self.selected_clip
        if isinstance(clip, MidiClip) and self.selected_notes:
            self.delete_selected_notes()
            return True
        if clip is not None:
            return self.delete_selected_clip()
        self._set_status("先选中要删除的音符或片段")
        return False

    # ------------------------------------------------------- 快捷键处理
    def _entry_focused(self):
        widget = self.focus_get()
        return isinstance(widget, (ttk.Entry, tk.Entry))

    def _key_clip_copy(self, event=None):
        if self._entry_focused():
            return None
        self.copy_selected_clip()
        return "break"

    def _key_clip_cut(self, event=None):
        if self._entry_focused():
            return None
        self.cut_selected_clip()
        return "break"

    def _key_clip_paste(self, event=None):
        if self._entry_focused():
            return None
        self.paste_clip_shortcut()
        return "break"

    def _key_track_copy(self, event=None):
        if self._entry_focused():
            return None
        self.copy_current_track()
        return "break"

    def _key_track_cut(self, event=None):
        if self._entry_focused():
            return None
        self.cut_current_track()
        return "break"

    def _key_track_paste(self, event=None):
        if self._entry_focused():
            return None
        self.paste_track()
        return "break"

    def _key_track_dup(self, event=None):
        if self._entry_focused():
            return None
        self.duplicate_track()
        return "break"

    def _key_range_copy(self, event=None):
        if self._entry_focused():
            return None
        self.copy_range_dialog()
        return "break"

    def _key_range_paste(self, event=None):
        if self._entry_focused():
            return None
        self.paste_range_dialog()
        return "break"

    def _key_delete(self, event=None):
        if self._entry_focused():
            return None
        self.delete_selected()
        return "break"

    # ------------------------------------------------- 音符：键盘移动 / 统一菜单
    def nudge_time_step(self):
        """键盘移动一步走多少秒：跟随网格时走一格，自由微调时走 1 毫秒。"""
        if self.drag_free():
            return FINE_STEP
        try:
            step = self.project.grid_step()
        except Exception:
            step = None
        if step:
            return float(step)
        try:
            return float(self.project.quant_step())      # 网格关闭时按 1/4 拍走
        except Exception:
            return 0.25

    def nudge_selected_notes(self, dt=0.0, dp=0):
        """把选中的音符整体平移 dt 秒、移调 dp 个半音（一步撤销）。

        起点不会小于 0 秒，音高钳在 0~127；真的到边界不动时不占撤销步。
        返回实际被移动的音符数。
        """
        clip = self.selected_clip
        if clip is None or not isinstance(clip, MidiClip):
            self._set_status("先在时间线里点一个 MIDI 片段")
            return 0
        targets = [n for n in self.selected_notes if n in clip.notes]
        if not targets:
            self._set_status("先选中音符（Ctrl 加选、Shift 连选），再移动")
            return 0
        dt = float(dt)
        dp = int(dp)
        if not dt and not dp:
            return 0
        moved = False
        for n in targets:
            if abs(max(0.0, float(n.start) + dt) - float(n.start)) > 1e-9:
                moved = True
                break
            if int(clamp(int(n.pitch) + dp, 0, 127)) != int(n.pitch):
                moved = True
                break
        if not moved:
            self._set_status("已经到边界了，这一步没有改动")
            return 0
        self._push_undo()
        for n in targets:
            n.start = max(0.0, float(n.start) + dt)
            n.pitch = int(clamp(int(n.pitch) + dp, 0, 127))
        self.fit_clip_to_notes(clip)
        if dp and not dt:
            what = "上移 %d 个半音" % dp if dp > 0 else "下移 %d 个半音" % (-dp)
        elif dt and not dp:
            what = "右移 %.3f 秒" % dt if dt > 0 else "左移 %.3f 秒" % (-dt)
        else:
            what = "移动（%.3f 秒 / %+d 半音）" % (dt, dp)
        self.on_project_changed("已把 %d 个音符%s" % (len(targets), what))
        return len(targets)

    def nudge_from_key(self, event, dt_sign=0, dp=0, beats=0):
        """方向键移动选中音符的统一入口（钢琴卷帘与音符列表共用）。

        dt_sign 给的是方向（-1 / 0 / 1），实际步长按“拖动精度”取：跟随网格
        时走一格、自由微调时走 1 毫秒；按住 Alt 临时按 1 毫秒走；beats 不为 0
        时按“拍”走（一拍 = 工程 current 拍号的拍长）。
        """
        clip = self.selected_clip
        if not isinstance(clip, MidiClip):
            self._set_status("先在时间线里点一个 MIDI 片段")
            return "break"
        if not [n for n in self.selected_notes if n in clip.notes]:
            self._set_status("先选中音符（Ctrl 加选、Shift 连选），再按 ← → ↑ ↓ 移动")
            return "break"
        dt = 0.0
        if dt_sign:
            if beats:
                dt = float(dt_sign) * float(self.project.seconds_per_beat()) * float(beats)
            else:
                step = (FINE_STEP if _alt_down(getattr(event, "state", 0))
                        else self.nudge_time_step())
                dt = float(dt_sign) * float(step)
        self.nudge_selected_notes(dt, dp)
        return "break"

    def seek_to_first_selected_note(self):
        """把播放头移到第一个选中的音符处（卷帘与音符列表共用）。"""
        clip = self.selected_clip
        if not isinstance(clip, MidiClip):
            self._set_status("先在时间线里点一个 MIDI 片段")
            return
        notes = [n for n in self.selected_notes if n in clip.notes]
        if not notes:
            self._set_status("先在音符栏或音符列表里选中音符")
            return
        first = min(notes, key=lambda n: (float(n.start), -int(n.pitch)))
        self.set_playhead(float(clip.start) + float(first.start))
        self._set_status("播放头已移到选中音符：%s" % gm.pitch_to_name(first.pitch))

    def build_note_menu(self, menu=None):
        """音符编辑菜单：钢琴卷帘与音符列表共用同一套项与顺序。

        两边右键出来的东西完全一样，避免"卷帘里能改、列表里不能改"的不一致。
        """
        if menu is None:
            menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="音符数据…（精确修改）",
                         command=self.note_data_dialog)
        menu.add_command(label="删除选中音符", command=self.delete_selected_notes)
        menu.add_command(label="禁用/启用选中音符", command=self.toggle_note_enabled)
        menu.add_separator()
        menu.add_command(label="力度 +10", command=lambda: self.velocity_step(10))
        menu.add_command(label="力度 -10", command=lambda: self.velocity_step(-10))
        menu.add_command(label="移调 +1（↑）", command=lambda: self.transpose_notes(1))
        menu.add_command(label="移调 -1（↓）", command=lambda: self.transpose_notes(-1))
        menu.add_command(label="移调 +12（Shift+↑）", command=lambda: self.transpose_notes(12))
        menu.add_command(label="移调 -12（Shift+↓）", command=lambda: self.transpose_notes(-12))
        menu.add_separator()
        menu.add_command(label="量化到网格", command=self.quantize_clip)
        menu.add_command(label="时长对齐到网格", command=self.align_note_lengths)
        menu.add_separator()
        menu.add_command(label="单独播放选中的音符",
                         command=self.audition_selected_notes)
        menu.add_command(label="把播放头移到第一个选中音符",
                         command=self.seek_to_first_selected_note)
        menu.add_separator()
        menu.add_command(label="从头单独播放这个片段", command=self.play_selected_clip)
        menu.add_command(label="循环播放这个片段",
                         command=lambda: self.play_selected_clip(loop=True))
        return menu

    # ------------------------------------------------------- 音符数据 / 试听
    def note_data_dialog(self, note=None):
        """精确调整音符数据：一个音符逐项填，多个音符就批量改。"""
        clip = self.selected_clip
        if clip is None or not isinstance(clip, MidiClip):
            self._set_status("先在钢琴卷帘里选中一个 MIDI 片段")
            return
        if note is not None:
            targets = [note]
        else:
            targets = [n for n in self.selected_notes if n in clip.notes]
        if not targets:
            self._set_status("先在音符栏或音符列表里选中音符（右键 → 音符数据…）")
            return
        if len(targets) > 1:
            self._bulk_note_dialog(clip, targets)
            return
        target = targets[0]
        if target not in clip.notes:
            self._set_status("这个音符不在当前片段里")
            return
        dialog = self._make_dialog("音符数据：%s" % gm.pitch_to_name(target.pitch),
                                   "360x275")
        pitch_var = tk.StringVar(value="%d" % target.pitch)
        start_var = tk.StringVar(value="%.3f" % target.start)
        dur_var = tk.StringVar(value="%.3f" % target.duration)
        vel_var = tk.StringVar(value="%d" % target.velocity)
        rows = [("音高（0-127 或 C4）", pitch_var), ("起点（秒）", start_var),
                ("时长（秒）", dur_var), ("力度 0-127", vel_var)]
        for i, (label, var) in enumerate(rows):
            ttk.Label(dialog.work, text=label).grid(row=i, column=0, sticky="w", padx=6, pady=3)
            ttk.Entry(dialog.work, textvariable=var, width=14).grid(row=i, column=1,
                                                                    padx=6, pady=3)
        pitch_hint = ttk.Label(dialog.work, text="", style="Panel.TLabel")
        pitch_hint.grid(row=4, column=0, columnspan=2, sticky="w", padx=6)

        def refresh_pitch_hint(*_a):
            p = parse_pitch_input(pitch_var.get())
            if p is None:
                pitch_hint.config(text="音高填 0-127 的数字，或 C4 / F#3 / Bb5 这样的音名")
            else:
                pitch_hint.config(text="= %s（第 %d 号音）" % (gm.pitch_to_name(p), p))

        pitch_var.trace_add("write", refresh_pitch_hint)
        refresh_pitch_hint()

        enabled_var = tk.BooleanVar(value=bool(target.enabled))
        ttk.Checkbutton(dialog.work, text="发声（取消勾选＝禁用）",
                        variable=enabled_var).grid(row=5, column=0, columnspan=2,
                                                  sticky="w", padx=6, pady=4)

        def apply():
            values = self.apply_note_data(target, pitch_var.get(), start_var.get(),
                                          dur_var.get(), vel_var.get(),
                                          enabled_var.get())
            if values is None:
                self._set_status("请检查数字：音高填 0-127 或音名（C4 / F#3），"
                                 "力度 0-127，时间填秒数")
                return
            dialog.destroy()

        self._finish_dialog(dialog, apply)
        return dialog

    def _bulk_note_dialog(self, clip, targets):
        """一次改多个音符：留空的项保持原样。"""
        dialog = self._make_dialog("音符数据（批量修改 %d 个音符）" % len(targets),
                                   "450x330")
        pitch_var = tk.StringVar(value="")
        start_var = tk.StringVar(value="")
        dur_var = tk.StringVar(value="")
        vel_var = tk.StringVar(value="")
        mode_var = tk.StringVar(value="逐个设定")
        sound_var = tk.StringVar(value="不改")
        rows = [("音高（0-127 或 C4，留空不改）", pitch_var),
                ("起点（秒，留空不改）", start_var),
                ("时长（秒，留空不改）", dur_var),
                ("力度 0-127（留空不改）", vel_var)]
        for i, (label, var) in enumerate(rows):
            ttk.Label(dialog.work, text=label).grid(row=i, column=0, sticky="w",
                                                    padx=6, pady=3)
            ttk.Entry(dialog.work, textvariable=var, width=14).grid(row=i, column=1,
                                                                    padx=6, pady=3)
        ttk.Label(dialog.work, text="时间处理方式").grid(row=4, column=0, sticky="w",
                                                       padx=6, pady=3)
        ttk.Combobox(dialog.work, textvariable=mode_var, width=12, state="readonly",
                     values=["逐个设定", "整体平移", "整体缩放"]).grid(row=4, column=1,
                                                                      padx=6, pady=3)
        ttk.Label(dialog.work, text="发声").grid(row=5, column=0, sticky="w",
                                               padx=6, pady=3)
        ttk.Combobox(dialog.work, textvariable=sound_var, width=12, state="readonly",
                     values=["不改", "全部启用", "全部禁用"]).grid(row=5, column=1,
                                                                  padx=6, pady=3)
        ttk.Label(dialog.work, style="Panel.TLabel", wraplength=410, justify="left",
                  text="留空的项保持原样；音高可填数字（如 60），也可填音名（如 C4、F#3）。"
                  ).grid(row=6, column=0, columnspan=2, sticky="w", padx=6, pady=(2, 4))

        def apply():
            enabled = {"不改": None, "全部启用": True, "全部禁用": False}[sound_var.get()]
            count, err = self.apply_note_data_batch(
                clip, targets, pitch_var.get(), start_var.get(), dur_var.get(),
                vel_var.get(), mode_var.get(), enabled)
            if err:
                self._set_status(err)
                return
            dialog.destroy()

        self._finish_dialog(dialog, apply)
        return dialog

    def apply_note_data_batch(self, clip, notes, pitch="", start="", duration="",
                              velocity="", mode="逐个设定", enabled=None):
        """批量改音符数据：留空的项目保持原样。返回 (已改音符数, 错误文本)。"""
        notes = [n for n in (notes or []) if n in getattr(clip, "notes", [])]
        if not notes:
            return 0, "选中的音符不在当前片段里"
        txt = lambda s: str(s).strip()  # noqa: E731
        new_pitch = None
        new_vel = None
        new_start = None
        new_dur = None
        if txt(pitch):
            new_pitch = parse_pitch_input(txt(pitch))
            if new_pitch is None:
                return 0, "音高请填 0-127 的数字，或 C4 / F#3 这样的音名"
        if txt(velocity):
            try:
                new_vel = int(clamp(int(round(float(txt(velocity)))), 0, 127))
            except (TypeError, ValueError):
                return 0, "力度请填 0-127 的整数"
        if txt(start):
            try:
                new_start = max(0.0, float(txt(start)))
            except (TypeError, ValueError):
                return 0, "起点请填秒数"
        if txt(duration):
            try:
                raw_dur = float(txt(duration))
            except (TypeError, ValueError):
                return 0, "时长请填秒数"
            if raw_dur <= 0:
                return 0, "时长请填大于 0 的秒数"
            new_dur = raw_dur
        if (new_start is None and new_dur is None and new_pitch is None
                and new_vel is None and enabled is None):
            return 0, "先填一项再应用（留空的项不会改）"
        ripple = self.ripple_enabled()
        self._push_undo()
        for note in notes:
            if new_pitch is not None:
                note.pitch = new_pitch
            if new_vel is not None:
                note.velocity = new_vel
            if enabled is not None:
                note.enabled = bool(enabled)
        if new_start is not None or new_dur is not None:
            s = notes[0].start if new_start is None else new_start
            d = notes[0].duration if new_dur is None else new_dur
            if len(notes) == 1 or mode == "逐个设定":
                for note in notes:
                    old_end = float(note.start) + float(note.duration)
                    old_dur = float(note.duration)
                    note.start = max(0.0, s)
                    note.duration = max(model.MIN_NOTE_DURATION, d)
                    if (len(notes) == 1 and ripple
                            and abs(note.duration - old_dur) > 1e-9):
                        self.ripple_note_length(clip, note, old_end,
                                                note.duration - old_dur)
            elif mode == "整体平移":
                delta = s - notes[0].start
                for note in notes:
                    note.start = max(0.0, note.start + delta)
                    if new_dur is not None:
                        note.duration = max(model.MIN_NOTE_DURATION, d)
            else:
                first = notes[0]
                if first.duration <= 0 or d <= 0:
                    return 0, "缩放需要一个大于 0 的时长"
                factor = d / first.duration
                origin = first.start
                for note in notes:
                    note.start = origin + (note.start - origin) * factor
                    note.duration = max(model.MIN_NOTE_DURATION,
                                        note.duration * factor)
                delta = s - origin
                if abs(delta) > 1e-9:
                    for note in notes:
                        note.start = max(0.0, note.start + delta)
        note_fit(clip)
        self.on_project_changed("已批量修改 %d 个音符的数据" % len(notes))
        return len(notes), ""

    def apply_note_data(self, note, pitch, start, duration, velocity, enabled=True):
        """把对话框里的文本写回音符；非法输入返回 None（便于单测）。"""
        if note is None:
            return None
        new_pitch = parse_pitch_input(pitch)
        if new_pitch is None:
            return None
        try:
            new_start = max(0.0, float(str(start).strip()))
            new_dur = max(model.MIN_NOTE_DURATION, float(str(duration).strip()))
            new_vel = int(round(float(str(velocity).strip())))
        except (TypeError, ValueError):
            return None
        clip = self.selected_clip
        old_dur = float(note.duration)
        old_end = float(note.start) + old_dur
        ripple = self.ripple_enabled()
        self._push_undo()
        note.pitch = int(clamp(new_pitch, 0, 127))
        note.start = new_start
        note.duration = new_dur
        note.velocity = int(clamp(new_vel, 0, 127))
        note.enabled = bool(enabled)
        if ripple and abs(new_dur - old_dur) > 1e-9:
            # 涟漪编辑：这个音符变长 / 变短多少，排在它后面的音符就整体平移多少
            self.ripple_note_length(clip, note, old_end, new_dur - old_dur)
        if isinstance(clip, MidiClip) and note in clip.notes:
            clip.fit_length(minimum=clip.length)
            if clip.content_length() > clip.length:
                clip.fit_length()
        self.on_project_changed("音符数据已更新：%s 起 %.3f 秒、长 %.3f 秒、力度 %d%s"
                                % (gm.pitch_to_name(note.pitch), note.start,
                                   note.duration, note.velocity,
                                   "" if note.enabled else "（已禁用）"))
        return (note.pitch, note.start, note.duration, note.velocity, note.enabled)

    def play_selected_clip(self, loop=False):
        """只播当前选中的那一个片段：别的音轨、同轨别的片段都不发声。"""
        track, clip = self._clip_ref()
        if clip is None:
            self._set_status("先在时间线里选中一个片段（Ctrl+E 单独播放）")
            return False
        if not isinstance(clip, MidiClip):
            self._set_status("音频片段暂时只能整首试听：请选一个 MIDI 片段，"
                             "或用「导出音频」听效果")
            return False
        try:
            index = self.project.tracks.index(track)
        except (ValueError, AttributeError):
            self._set_status("这个片段所属的轨道已经不在工程里了")
            return False
        # 只为这一个片段建事件表：听到的只有它自己的音符
        events = render.build_clip_playback_events(
            self.project, index, clip,
            presets=self._lib_presets or self._presets)
        if not any(e[3] == "on" for e in events):
            self._set_status("片段“%s”里没有可播放的音符（音符被禁用或片段已静音）"
                             % getattr(clip, "name", "片段"))
            return False
        self._fold_master_volume(events)
        start = max(0.0, float(clip.start))
        end = max(start + 0.05, float(clip.end))
        lp = (start, end) if loop else None
        try:
            tail = self._realtime_tail()
            self.transport.set_events(events, end_time=end, tail=tail)
            self.transport.play(start=start, speed=self.speed, loop=lp,
                                end_time=end, tail=tail)
        except Exception as exc:
            self._set_status("无法播放片段：%s" % exc)
            return False
        self._update_transport_buttons()
        tail = ("（这条轨当前是静音的，想听到声音请先在轨头取消静音）"
                if getattr(track, "mute", False) else "")
        self._set_status("%s播放片段“%s”（%s → %s）%s"
                         % ("循环" if loop else "只",
                            getattr(clip, "name", "片段"),
                            format_timecode(start), format_timecode(end), tail))
        return True

    def audition_selected_notes(self):
        clip = self.selected_clip
        if clip is None or not isinstance(clip, MidiClip) or not self.selected_notes:
            self._set_status("先在钢琴卷帘里选中要试听的音符")
            return False
        notes = list(self.selected_notes)
        for i, note in enumerate(notes):
            self.after(int(1000 * i * 0.28), lambda n=note: self.audition_note(n))
        self._set_status("试听卷帘里的 %d 个音符" % len(notes))
        return True

    # ---------------------------------------------------------------- 音符
    def add_note(self, clip, pitch, start, duration):
        if clip is None:
            return None
        self._push_undo()
        note = clip.add_note(int(pitch), max(0.0, float(start)),
                             max(model.MIN_NOTE_DURATION, float(duration)),
                             model.DEFAULT_VELOCITY)
        clip.fit_length(minimum=clip.length)
        self.selected_clip = clip
        self.selected_notes = [note]
        self.roll.redraw()
        self.on_project_changed("新增音符：%s" % gm.pitch_to_name(note.pitch))
        return note

    def delete_selected_notes(self):
        clip = self.selected_clip
        if clip is None or not isinstance(clip, MidiClip) or not self.selected_notes:
            self._set_status("先选中要删除的音符")
            return
        self._push_undo()
        removed = clip.remove_notes(self.selected_notes)
        self.selected_notes = []
        self.clip_fit(clip)
        self.on_project_changed("已删除 %d 个音符" % removed)

    def toggle_note_enabled(self):
        if not self.selected_notes:
            self._set_status("先选中音符")
            return
        self._push_undo()
        any_enabled = any(n.enabled for n in self.selected_notes)
        for note in self.selected_notes:
            note.enabled = not any_enabled
        self.on_project_changed("已%s选中的音符" % ("启用" if not any_enabled else "禁用"))

    def velocity_step(self, delta):
        if not self.selected_notes:
            self._set_status("先选中音符")
            return
        self._push_undo()
        for note in self.selected_notes:
            note.velocity = int(clamp(note.velocity + int(delta), 0, 127))
        self.on_project_changed("力度已调整 %+d" % int(delta))

    def transpose_notes(self, delta):
        clip = self.selected_clip
        if clip is None or not isinstance(clip, MidiClip) or not self.selected_notes:
            self._set_status("先选中要移调的音符")
            return
        self._push_undo()
        for note in self.selected_notes:
            note.pitch = int(clamp(note.pitch + int(delta), 0, 127))
        self.on_project_changed("已移调 %+d 个半音" % int(delta))

    @staticmethod
    def parse_transpose_amount(text, direction="up"):
        """把输入框文本转成带符号半音数；非法（非整数或超出 1-24）返回 None。"""
        try:
            n = int(round(float(str(text).strip())))
        except (TypeError, ValueError):
            return None
        n = abs(int(n))
        if n <= 0 or n > 24:
            return None
        return n if str(direction) != "down" else -n

    @staticmethod
    def _transpose_limit(pitches, semitones):
        """一组音符整体移调时，按最远那个音符限制位移，保持音程不变。
        pitches 是音高列表；返回实际生效的半音数（0 表示已被音域顶住）。"""
        if not pitches:
            return 0
        want = int(semitones)
        up = 127 - max(pitches)
        down = min(pitches)
        if want > up:
            want = up
        elif want < -down:
            want = -down
        return int(want)

    def _scope_clips(self, scope, track_index=None):
        """按范围取出要处理的 MIDI 片段；范围不可用时返回 (None, None, None)。"""
        scope = "clip" if str(scope).lower().startswith("clip") else "track"
        track = None
        clips = []
        if scope == "clip":
            _t, clip = self._clip_ref()
            if clip is None or not isinstance(clip, MidiClip):
                self._set_status("先在时间线里选中一个 MIDI 片段")
                return None, None, None
            clips = [clip]
            track = _t
        else:
            if track_index is None:
                track = self._selected_track()
            else:
                index = int(track_index)
                if 0 <= index < len(self.project.tracks):
                    track = self.project.tracks[index]
            if track is None:
                self._set_status("先选中一条音轨")
                return None, None, None
            clips = [c for c in track.clips if isinstance(c, MidiClip)]
        return scope, track, clips

    def transpose_scope(self, scope, semitones, track_index=None):
        """整条音轨或选中片段整体升降调，保持音程不变。
        返回 (实际半音, 音符数, 片段数)；范围不可用时返回 None。"""
        scope, track, clips = self._scope_clips(scope, track_index)
        if clips is None:
            return None
        if not clips:
            self._set_status("这个范围里没有音符片段（音频片段不支持升降调）")
            return None
        pitches = [n.pitch for c in clips for n in c.notes]
        if not pitches:
            self._set_status("这个范围里没有任何音符")
            return None
        want = self._transpose_limit(pitches, semitones)
        count = len(pitches)
        if want == 0:
            self._set_status("音符已经在音域边缘（0-127），无法再%s调"
                             % ("升" if int(semitones) > 0 else "降"))
            return (0, count, len(clips))
        self._push_undo()
        for clip in clips:
            clip.transpose(want)
        audio_skipped = 0
        if track is not None:
            audio_skipped = sum(1 for c in track.clips if isinstance(c, AudioClip))
        text = "整条音轨已%s%d 个半音" % ("升" if want > 0 else "降", abs(want)) \
            if scope == "track" else "整个片段已%s%d 个半音" % ("升" if want > 0 else "降", abs(want))
        detail = "%d 个片段、%d 个音符" % (len(clips), count)
        if want != int(semitones):
            detail += "（原定 %d 个半音，受音域 0-127 限制到此）" % abs(int(semitones))
        if audio_skipped:
            detail += "；另有 %d 个音频片段不支持升降调，已跳过" % audio_skipped
        self.on_project_changed("%s：%s" % (text, detail))
        return (want, count, len(clips))

    def transpose_clip(self, delta):
        """整片段整体升降调（保持音程）；片段右键与卷帘右键都走这里。"""
        return self.transpose_scope("clip", int(delta))

    def transpose_dialog(self, default_scope=None):
        """升调 / 降调对话框：范围可选整条当前音轨或时间线里选中的片段。"""
        track = self._selected_track()
        clip = self.selected_clip if isinstance(self.selected_clip, MidiClip) else None
        if clip is None and track is None:
            self._set_status("先在时间线里选中一条音轨或一个 MIDI 片段")
            return
        if str(default_scope or "").lower().startswith("track"):
            default_scope = "track"
        else:
            default_scope = "clip" if clip is not None else "track"
        clip_notes = len(clip.notes) if clip is not None else 0
        track_notes = 0
        if track is not None:
            track_notes = sum(len(c.notes) for c in track.clips if isinstance(c, MidiClip))
        dialog = self._make_dialog("移调（升调 / 降调）", "400x262")
        work = dialog.work
        scope_var = tk.StringVar(value=default_scope)
        direction = tk.StringVar(value="up")
        amount_var = tk.StringVar(value="1")

        ttk.Label(work, text="移调范围", style="Panel.TLabel").grid(
            row=0, column=0, sticky="w", padx=8, pady=(10, 2))
        radio_clip = ttk.Radiobutton(work, text="时间线里选中的片段（%d 个音符）" % clip_notes,
                                     value="clip", variable=scope_var)
        radio_clip.grid(row=0, column=1, columnspan=2, sticky="w", padx=6, pady=(10, 2))
        if clip is None:
            try:
                radio_clip.state(["disabled"])
            except Exception:
                pass
        ttk.Radiobutton(work, text="整条当前音轨（%s，%d 个音符）"
                        % (track.name if track is not None else "无", track_notes),
                        value="track", variable=scope_var).grid(
            row=1, column=1, columnspan=2, sticky="w", padx=6, pady=2)

        ttk.Label(work, text="方向", style="Panel.TLabel").grid(
            row=2, column=0, sticky="w", padx=8, pady=(8, 2))
        ttk.Radiobutton(work, text="升调（音变高）", value="up",
                        variable=direction).grid(row=2, column=1, sticky="w", padx=6, pady=(8, 2))
        ttk.Radiobutton(work, text="降调（音变低）", value="down",
                        variable=direction).grid(row=3, column=1, sticky="w", padx=6, pady=2)

        ttk.Label(work, text="半音数 1-24", style="Panel.TLabel").grid(
            row=4, column=0, sticky="w", padx=8, pady=(8, 2))
        ttk.Entry(work, textvariable=amount_var, width=8).grid(
            row=4, column=1, sticky="w", padx=6, pady=(8, 2))
        ttk.Label(work, text="整体移调会保持音符之间的音程；\n接近音域边缘时会自动收住。",
                  style="Panel.TLabel", justify="left").grid(
            row=5, column=0, columnspan=3, sticky="w", padx=8, pady=(8, 2))

        def apply():
            amount = self.parse_transpose_amount(amount_var.get(), direction.get())
            if amount is None:
                self._set_status("半音数请填 1 到 24 之间的整数")
                return
            scope = scope_var.get()
            if scope == "clip" and clip is None:
                self._set_status("先在时间线里选中一个 MIDI 片段")
                return
            result = self.transpose_scope(scope, amount)
            if result is None:
                return
            dialog.destroy()

        self._finish_dialog(dialog, apply)

    @staticmethod
    def parse_velocity_amount(text, mode):
        """按方式把输入框文本转成数值；非法返回 None。
        set：0-127 的整数；offset：-127~127 的整数；scale：1-400 的百分比。"""
        try:
            v = float(str(text).strip())
        except (TypeError, ValueError):
            return None
        if str(mode) == "set":
            n = int(round(v))
            return n if 0 <= n <= 127 else None
        if str(mode) == "scale":
            return v if 1.0 <= v <= 400.0 else None
        n = int(round(v))
        return n if -127 <= n <= 127 else None

    def velocity_scope(self, scope, mode, value, track_index=None):
        """整条音轨或选中片段整体调整力度。
        mode：'set' 统一设为 value；'offset' 整体加减 value；'scale' 按百分比缩放 value。
        返回 (模式, 音符数, 片段数)；范围不可用时返回 None。"""
        scope, track, clips = self._scope_clips(scope, track_index)
        if clips is None:
            return None
        if not clips:
            self._set_status("这个范围里没有 MIDI 音符片段（音频片段没有力度）")
            return None
        targets = [n for c in clips for n in c.notes]
        if not targets:
            self._set_status("这个范围里没有任何音符")
            return None
        count = len(targets)
        mode = str(mode)
        self._push_undo()
        if mode == "set":
            val = int(clamp(int(value), 0, 127))
            for c in clips:
                c.set_velocity(val)
            desc = "力度统一设为 %d" % val
        elif mode == "scale":
            factor = float(value) / 100.0
            for c in clips:
                c.scale_velocity(factor)
            desc = "力度按 %d%% 缩放" % int(round(float(value)))
        else:
            delta = int(round(float(value)))
            for c in clips:
                c.offset_velocity(delta)
            desc = "力度整体 %+d" % delta
        where = "整条音轨" if scope == "track" else "整个片段"
        audio_skipped = 0
        if track is not None:
            audio_skipped = sum(1 for c in track.clips if isinstance(c, AudioClip))
        detail = "%d 个片段、%d 个音符" % (len(clips), count)
        if audio_skipped:
            detail += "；另有 %d 个音频片段没有力度，已跳过" % audio_skipped
        self.on_project_changed("%s：%s（%s）" % (where, desc, detail))
        return (mode, count, len(clips))

    def velocity_dialog(self, default_scope=None):
        """调整力度对话框：范围可选整条当前音轨或时间线里选中的片段。"""
        track = self._selected_track()
        clip = self.selected_clip if isinstance(self.selected_clip, MidiClip) else None
        if clip is None and track is None:
            self._set_status("先在时间线里选中一条音轨或一个 MIDI 片段")
            return
        if str(default_scope or "").lower().startswith("track"):
            default_scope = "track"
        else:
            default_scope = "clip" if clip is not None else "track"

        def range_text(clips):
            vals = [n.velocity for c in clips for n in c.notes]
            if not vals:
                return "无音符"
            return "现有 %d ~ %d" % (min(vals), max(vals))

        clip_notes = len(clip.notes) if clip is not None else 0
        track_clips = ([c for c in track.clips if isinstance(c, MidiClip)]
                       if track is not None else [])
        track_notes = sum(len(c.notes) for c in track_clips)
        dialog = self._make_dialog("调整力度（整轨 / 整片段）", "440x322")
        work = dialog.work
        scope_var = tk.StringVar(value=default_scope)
        mode_var = tk.StringVar(value="offset")
        amount_var = tk.StringVar(value="10")

        ttk.Label(work, text="力度范围", style="Panel.TLabel").grid(
            row=0, column=0, sticky="w", padx=8, pady=(10, 2))
        radio_clip = ttk.Radiobutton(
            work, text="时间线里选中的片段（%d 个音符，%s）"
                       % (clip_notes, range_text([clip] if clip is not None else [])),
            value="clip", variable=scope_var)
        radio_clip.grid(row=0, column=1, columnspan=2, sticky="w", padx=6, pady=(10, 2))
        if clip is None:
            try:
                radio_clip.state(["disabled"])
            except Exception:
                pass
        ttk.Radiobutton(
            work, text="整条当前音轨（%s，%d 个音符，%s）"
                       % (track.name if track is not None else "无",
                          track_notes, range_text(track_clips)),
            value="track", variable=scope_var).grid(
            row=1, column=1, columnspan=2, sticky="w", padx=6, pady=2)

        ttk.Label(work, text="调整方式", style="Panel.TLabel").grid(
            row=2, column=0, sticky="w", padx=8, pady=(8, 2))
        ttk.Radiobutton(work, text="整体加减（把现有力度统一加减）", value="offset",
                        variable=mode_var).grid(row=2, column=1, columnspan=2,
                                                sticky="w", padx=6, pady=(8, 2))
        ttk.Radiobutton(work, text="统一设为固定值（所有音符力度一样）", value="set",
                        variable=mode_var).grid(row=3, column=1, columnspan=2,
                                                sticky="w", padx=6, pady=2)
        ttk.Radiobutton(work, text="按百分比缩放（保留强弱起伏）", value="scale",
                        variable=mode_var).grid(row=4, column=1, columnspan=2,
                                                sticky="w", padx=6, pady=2)

        ttk.Label(work, text="数值", style="Panel.TLabel").grid(
            row=5, column=0, sticky="w", padx=8, pady=(8, 2))
        ttk.Entry(work, textvariable=amount_var, width=10).grid(
            row=5, column=1, sticky="w", padx=6, pady=(8, 2))
        ttk.Label(work, text="整体加减填 -127 ~ 127（如 +10 / -15）；\n"
                            "统一设值填 0 ~ 127；按百分比填 1 ~ 400（如 80 表示 80%）。\n"
                            "只改力度，音符的音高与位置都不动。",
                  style="Panel.TLabel", justify="left").grid(
            row=6, column=0, columnspan=3, sticky="w", padx=8, pady=(8, 2))

        def apply():
            mode = mode_var.get()
            amount = self.parse_velocity_amount(amount_var.get(), mode)
            if amount is None:
                if mode == "set":
                    self._set_status("统一设值时请填 0 到 127 之间的整数")
                elif mode == "scale":
                    self._set_status("按百分比调整时请填 1 到 400 之间的数值")
                else:
                    self._set_status("整体加减时请填 -127 到 127 之间的整数")
                return
            scope = scope_var.get()
            if scope == "clip" and clip is None:
                self._set_status("先在时间线里选中一个 MIDI 片段")
                return
            result = self.velocity_scope(scope, mode, amount)
            if result is None:
                return
            dialog.destroy()

        self._finish_dialog(dialog, apply)

    def quantize_clip(self):
        clip = self.selected_clip
        if clip is None or not isinstance(clip, MidiClip):
            self._set_status("先在时间线里选中一个 MIDI 片段")
            return
        step = self.project.quant_step()
        self._push_undo()
        count = clip.quantize_step(step)
        self.on_project_changed("已把 %d 个音符对齐到 %s 网格" % (count, self.project.snap))

    def align_note_lengths(self, notes=None):
        """把音符的时长对齐到当前网格：起点不动，长度吸到网格上。

        常用于“音符比一拍短一点”（示例里旋律是 0.45 秒、一拍 0.5 秒）这种情况，
        对齐后正好填满一拍，“把音符的时长加在一起”就和标尺上的拍长对上了。
        网格选成「1/1」时，时长会直接对齐到整拍。
        """
        clip = self.selected_clip
        if clip is None or not isinstance(clip, MidiClip):
            self._set_status("先在时间线里选中一个 MIDI 片段")
            return
        step = self.project.grid_step()
        if not step:
            self._set_status("当前网格是「关闭」，先把网格选成 1/1 或 1/4 再对齐")
            return
        targets = list(notes) if notes else (list(self.selected_notes) or list(clip.notes))
        if not targets:
            self._set_status("这个片段里没有音符")
            return
        self._push_undo()
        count = clip.align_lengths(step, targets)
        self.selected_notes = list(targets)
        if not count and self._undo:
            self._undo.pop()                     # 没有真改动就不占一步撤销
        if count:
            msg = "已把 %d 个音符的时长对齐到 %s 网格" % (count, self.project.snap)
        else:
            msg = "这些音符的时长本来就在 %s 网格上，不需要对齐" % self.project.snap
        self.on_project_changed(msg)

    def clip_fit(self, clip):
        if isinstance(clip, MidiClip):
            clip.fit_length(minimum=min(clip.length, max(0.1, clip.content_length())))
            if clip.content_length() > clip.length:
                clip.fit_length()

    def audition_note(self, note):
        if note is None:
            return
        backend = self.transport.backend
        if not backend.opened:
            try:
                backend.open()
            except Exception as exc:
                self._set_status("试听失败（发声后端未就绪）：%s" % exc)
                return
        channel = 0
        index = self.current_track_index()
        if index >= 0:
            channel = self.project.channel_map().get(index, 0)
        try:
            backend.note_on(channel, note.pitch, note.velocity)
        except Exception as exc:
            self._set_status("试听失败：%s" % exc)
            return
        self.after(260, lambda: self._audition_off(channel, note.pitch))

    def _audition_off(self, channel, pitch):
        try:
            self.transport.backend.note_off(channel, pitch)
        except Exception:
            pass

    # ---------------------------------------------------------------- 时间
    def edit_time_dialog(self):
        """对选中的音符或片段精确修改时间（增删改都走数字输入）。"""
        clip = self.selected_clip
        if clip is None:
            self._set_status("先在时间线里选中一个片段，或在钢琴卷帘里选中音符")
            return
        if self.selected_notes and isinstance(clip, MidiClip):
            self._note_time_dialog(clip)
        else:
            self._clip_time_dialog(clip)

    def _clip_time_dialog(self, clip):
        dialog = self._make_dialog("修改片段时间：%s" % getattr(clip, "name", "片段"), "320x170")
        start_var = tk.StringVar(value="%.3f" % clip.start)
        length_var = tk.StringVar(value="%.3f" % clip.length)
        rows = [("起点（秒）", start_var), ("单份长度（秒）", length_var)]
        for i, (label, var) in enumerate(rows):
            ttk.Label(dialog.work, text=label).grid(row=i, column=0, sticky="w", padx=6, pady=4)
            ttk.Entry(dialog.work, textvariable=var, width=14).grid(row=i, column=1, padx=6, pady=4)

        def apply():
            try:
                new_start = max(0.0, float(start_var.get()))
                new_length = max(0.05, float(length_var.get()))
            except ValueError:
                self._set_status("请输入数字")
                return
            self.apply_clip_time(clip, new_start, new_length)
            dialog.destroy()

        self._finish_dialog(dialog, apply)

    def _note_time_dialog(self, clip):
        notes = [n for n in self.selected_notes if n in clip.notes]
        if not notes:
            self._set_status("选中的音符不在当前片段里")
            return
        dialog = self._make_dialog("修改音符时间（%d 个音符）" % len(notes), "330x190")
        start_var = tk.StringVar(value="%.3f" % notes[0].start)
        dur_var = tk.StringVar(value="%.3f" % notes[0].duration)
        mode_var = tk.StringVar(value="逐个设定")
        rows = [("起点（秒）", start_var), ("时长（秒）", dur_var)]
        for i, (label, var) in enumerate(rows):
            ttk.Label(dialog.work, text=label).grid(row=i, column=0, sticky="w", padx=6, pady=4)
            ttk.Entry(dialog.work, textvariable=var, width=14).grid(row=i, column=1, padx=6, pady=4)
        ttk.Label(dialog.work, text="多选时的处理").grid(row=2, column=0, sticky="w", padx=6, pady=4)
        box = ttk.Combobox(dialog.work, textvariable=mode_var, width=12, state="readonly",
                           values=["逐个设定", "整体平移", "整体缩放"])
        box.grid(row=2, column=1, padx=6, pady=4)

        def apply():
            try:
                new_start = float(start_var.get())
                new_dur = float(dur_var.get())
            except ValueError:
                self._set_status("请输入数字")
                return
            if self.apply_note_time(clip, notes, new_start, new_dur, mode_var.get()):
                dialog.destroy()

        self._finish_dialog(dialog, apply)

    def apply_clip_time(self, clip, start, length):
        """把片段的起点与单份长度改成给定秒数。返回 True 表示已应用。"""
        if clip is None:
            return False
        self._push_undo()
        clip.start = max(0.0, float(start))
        clip.length = max(0.05, float(length))
        self.on_project_changed("片段时间已修改：起点 %s，长度 %s"
                                % (format_seconds(clip.start), format_seconds(clip.length)))
        return True

    def apply_note_time(self, clip, notes, start, duration, mode="逐个设定"):
        """改一组音符的时间。mode 可取 逐个设定 / 整体平移 / 整体缩放。返回 True 表示已应用。"""
        notes = [n for n in (notes or []) if n in getattr(clip, "notes", [])]
        if not notes:
            self._set_status("选中的音符不在当前片段里")
            return False
        start = float(start)
        duration = float(duration)
        ripple = self.ripple_enabled()
        self._push_undo()
        if len(notes) == 1 or mode == "逐个设定":
            for note in notes:
                old_end = float(note.start) + float(note.duration)
                old_dur = float(note.duration)
                note.start = max(0.0, start)
                note.duration = max(model.MIN_NOTE_DURATION, duration)
                if (len(notes) == 1 and ripple
                        and abs(note.duration - old_dur) > 1e-9):
                    self.ripple_note_length(clip, note, old_end,
                                            note.duration - old_dur)
        elif mode == "整体平移":
            delta = start - notes[0].start
            for note in notes:
                note.start = max(0.0, note.start + delta)
        else:
            first = notes[0]
            if first.duration <= 0 or duration <= 0:
                self._set_status("缩放需要一个大于 0 的时长")
                return False
            # 以首个音符为原点按倍数缩放，再整体平移，让它落到输入的新起点
            factor = duration / first.duration
            origin = first.start
            for note in notes:
                note.start = origin + (note.start - origin) * factor
                note.duration = max(model.MIN_NOTE_DURATION, note.duration * factor)
            delta = start - origin
            if abs(delta) > 1e-9:
                for note in notes:
                    note.start = max(0.0, note.start + delta)
        note_fit(clip)
        self.on_project_changed("音符时间已修改（%s，%d 个音符）" % (mode, len(notes)))
        return True

    def insert_gap_dialog(self, at=None):
        """在指定位置插入一段空白：位置与长度都能填，可勾选作用到哪些音轨。"""
        tracks = self.project.tracks
        if not tracks:
            self._set_status("工程里还没有音轨，无法插入空白时间段")
            return None
        head = max(0.0, float(self.transport.position))
        start_at = head if at is None else max(0.0, float(at))
        dialog = self._make_dialog("插入空白时间段", "500x470")
        pos_var = tk.StringVar(value="%.3f" % start_at)
        dur_var = tk.StringVar(value="2.000")

        grid = ttk.Frame(dialog.work)
        grid.pack(fill="x", padx=10, pady=(8, 4))
        ttk.Label(grid, text="插入位置（秒，也可写 1:02.5）").grid(
            row=0, column=0, sticky="w", padx=4, pady=3)
        ttk.Entry(grid, textvariable=pos_var, width=16).grid(
            row=0, column=1, sticky="w", padx=4, pady=3)
        ttk.Label(grid, text="空白长度（秒，例如 2 或 0:02）").grid(
            row=1, column=0, sticky="w", padx=4, pady=3)
        ttk.Entry(grid, textvariable=dur_var, width=16).grid(
            row=1, column=1, sticky="w", padx=4, pady=3)

        def use_playhead():
            pos_var.set("%.3f" % max(0.0, float(self.transport.position)))

        def use_clip_start():
            _t, clip = self._clip_ref()
            if clip is None:
                self._set_status("先在时间线里选中一个片段，才能取它的起点")
                return
            pos_var.set("%.3f" % max(0.0, float(clip.start)))

        qrow = ttk.Frame(dialog.work)
        qrow.pack(fill="x", padx=14, pady=(0, 4))
        ttk.Button(qrow, text="用播放头", width=10,
                   command=use_playhead).pack(side="left", padx=3)
        ttk.Button(qrow, text="用选中片段起点", width=16,
                   command=use_clip_start).pack(side="left", padx=3)

        ttk.Label(dialog.work, text="作用的音轨（勾选，默认全部）").pack(
            anchor="w", padx=14, pady=(6, 0))
        box = ttk.Frame(dialog.work)
        box.pack(fill="both", expand=True, padx=14, pady=4)
        track_vars = []
        for i, tr in enumerate(tracks):
            var = tk.BooleanVar(value=True)
            track_vars.append(var)
            label = "%d. %s（%s）" % (i + 1, tr.name,
                                      "音频" if tr.kind == "audio" else "乐器")
            ttk.Checkbutton(box, text=label, variable=var).pack(anchor="w")
        dialog.track_vars = track_vars

        row = ttk.Frame(dialog.work)
        row.pack(fill="x", padx=14)

        def set_all(value):
            for v in track_vars:
                v.set(bool(value))

        def only_current():
            cur = self.current_track_index()
            for i, v in enumerate(track_vars):
                v.set(i == cur)

        ttk.Button(row, text="全选", width=8, command=lambda: set_all(True)).pack(
            side="left", padx=3)
        ttk.Button(row, text="全不选", width=8, command=lambda: set_all(False)).pack(
            side="left", padx=3)
        ttk.Button(row, text="仅当前轨", width=10, command=only_current).pack(
            side="left", padx=3)

        ttk.Label(dialog.work, foreground="#888", justify="left", wraplength=460,
                  text="插入点之后的内容整体右移这段长度；正好横跨插入点的片段会被切成"
                       "两段，左半留在原位、右半随之后移（音频按原偏移对齐）。"
                  ).pack(anchor="w", padx=14, pady=(8, 0))

        def apply():
            pos = parse_timecode(pos_var.get())
            dur = parse_timecode(dur_var.get())
            if pos is None or dur is None:
                self._set_status("位置/长度不是合法时间（例如 12.5 或 1:02.5）")
                return
            if dur <= 0:
                self._set_status("插入的空白长度要大于 0")
                return
            picked = [i for i, v in enumerate(track_vars) if bool(v.get())]
            if not picked:
                self._set_status("请至少勾选一条音轨")
                return
            if self.insert_gap(pos, dur, picked) is not None:
                dialog.destroy()

        dialog.pos_var = pos_var
        dialog.dur_var = dur_var
        dialog.apply = apply
        dialog.use_playhead = use_playhead
        dialog.use_clip_start = use_clip_start

        self._finish_dialog(dialog, apply)
        return dialog


    def delete_time_dialog(self, at=None):
        """从 at（默认播放头）起删除一段时长，后面的内容整体前移。"""
        head = (self.transport.position if at is None
                else max(0.0, float(at)))
        seconds = simpledialog.askfloat(
            "删除时长", "从 %s 起删除多少秒？（后面的内容整体前移）" % format_timecode(head),
            initialvalue=2.0, minvalue=0.01, maxvalue=600.0, parent=self)
        if seconds is None:
            return
        self.delete_gap(head, seconds)

    def insert_gap(self, t0, seconds, indices=None, push_undo=True):
        """在 t0 处插入 seconds 长的空白：指定音轨上 t0 之后的内容整体右移。

        indices 为要作用的音轨序号（默认全部音轨）；横跨插入点的片段被切开，
        右半随之后移。返回 (右移的片段份数, 被切开的片段份数)；参数不合法返回 None。
        """
        t0 = max(0.0, float(t0))
        seconds = max(0.0, float(seconds))
        if seconds <= 0.0:
            self._set_status("插入的空白长度要大于 0")
            return None
        tracks = self.project.tracks
        if indices is None:
            indices = list(range(len(tracks)))
        picked = [int(i) for i in indices if 0 <= int(i) < len(tracks)]
        if not picked:
            self._set_status("请至少选择一条音轨")
            return None
        if push_undo:
            self._push_undo()
        shifted = 0
        split = 0
        for i in picked:
            a, b = model.track_insert_range(tracks[i], t0, seconds)
            shifted += a
            split += b
        loop0 = float(getattr(self.project, "loop_start", 0.0) or 0.0)
        loop1 = float(getattr(self.project, "loop_end", 0.0) or 0.0)
        if loop1 > loop0:
            if t0 <= loop0 + 1e-9:
                self.project.loop_start = loop0 + seconds
                self.project.loop_end = loop1 + seconds
            elif t0 < loop1 - 1e-9:
                self.project.loop_end = loop1 + seconds
        self.on_project_changed(
            "已在 %s 处插入 %s 的空白（%d 条音轨：%d 个片段右移、%d 个片段被切开）"
            % (format_timecode(t0), format_seconds(seconds), len(picked),
               shifted, split))
        return shifted, split

    def delete_gap(self, t0, seconds):
        t0 = max(0.0, float(t0))
        t1 = t0 + max(0.0, float(seconds))
        self._push_undo()
        changed = 0
        for track in self.project.tracks:
            keep = []
            for clip in track.clips:
                changed += 1
                if clip.start >= t1:
                    clip.start -= (t1 - t0)
                    keep.append(clip)
                elif clip.end <= t0:
                    keep.append(clip)
                elif clip.start >= t0 and clip.end <= t1:
                    continue
                elif clip.start < t0 and clip.end > t1:
                    clip.length = max(0.05, clip.length - (t1 - t0))
                    keep.append(clip)
                elif clip.start < t0:
                    clip.length = max(0.05, t0 - clip.start)
                    keep.append(clip)
                else:
                    clip.start = t0
                    clip.length = max(0.05, clip.end - t1)
                    keep.append(clip)
            track.clips = keep
        self.on_project_changed("已删除 %s 起的 %s，后续内容整体前移"
                                % (format_timecode(t0), format_seconds(seconds)))

    # ---------------------------------------------------------------- 工程
    # ------------------------------------------------------- 时间段剪贴板（跨轨）
    def copy_range_dialog(self, t0=None, t1=None):
        """选定一条或多条音轨的某个时间段，把区间里的内容复制下来。

        t0/t1 供右键菜单传入点击位置：打开时直接以该处为默认起点。
        """
        tracks = self.project.tracks
        if not tracks:
            self._set_status("工程里还没有音轨，无法复制时间段内容")
            return None
        head = max(0.0, float(self.transport.position))
        start = head if t0 is None else max(0.0, float(t0))
        end = start + 2.0 if t1 is None else max(0.0, float(t1))
        dialog = self._make_dialog("复制时间段内容", "480x420")
        start_var = tk.StringVar(value="%.3f" % start)
        end_var = tk.StringVar(value="%.3f" % end)

        grid = ttk.Frame(dialog.work)
        grid.pack(fill="x", padx=10, pady=(8, 4))
        ttk.Label(grid, text="起点（秒，也可写 1:02.5）").grid(
            row=0, column=0, sticky="w", padx=4, pady=3)
        ttk.Entry(grid, textvariable=start_var, width=16).grid(
            row=0, column=1, sticky="w", padx=4, pady=3)
        ttk.Label(grid, text="终点（秒）").grid(row=1, column=0, sticky="w", padx=4, pady=3)
        ttk.Entry(grid, textvariable=end_var, width=16).grid(
            row=1, column=1, sticky="w", padx=4, pady=3)

        ttk.Label(dialog.work, text="要复制的音轨（勾选，默认全部）").pack(
            anchor="w", padx=14, pady=(6, 0))
        box = ttk.Frame(dialog.work)
        box.pack(fill="both", expand=True, padx=14, pady=4)
        track_vars = []
        for i, tr in enumerate(tracks):
            var = tk.BooleanVar(value=True)
            track_vars.append(var)
            label = "%d. %s（%s）" % (i + 1, tr.name,
                                      "音频" if tr.kind == "audio" else "乐器")
            ttk.Checkbutton(box, text=label, variable=var).pack(anchor="w")
        dialog.track_vars = track_vars

        row = ttk.Frame(dialog.work)
        row.pack(fill="x", padx=14)

        def set_all(value):
            for v in track_vars:
                v.set(bool(value))

        def only_current():
            cur = self.current_track_index()
            for i, v in enumerate(track_vars):
                v.set(i == cur)

        ttk.Button(row, text="全选", width=8, command=lambda: set_all(True)).pack(
            side="left", padx=3)
        ttk.Button(row, text="全不选", width=8, command=lambda: set_all(False)).pack(
            side="left", padx=3)
        ttk.Button(row, text="仅当前轨", width=10, command=only_current).pack(
            side="left", padx=3)

        ttk.Label(dialog.work, foreground="#888", justify="left", wraplength=430,
                  text="区间里的音符与片段会被完整取走，跨界的内容按边界截断；"
                       "复制不会改动工程。之后用“编辑 → 粘贴时间段内容…”选目标轨与位置。"
                  ).pack(anchor="w", padx=14, pady=(8, 0))

        def apply():
            t0 = parse_timecode(start_var.get())
            t1 = parse_timecode(end_var.get())
            if t0 is None or t1 is None:
                self._set_status("起点/终点不是合法时间（例如 12.5 或 1:02.5）")
                return
            if t1 <= t0:
                self._set_status("终点要大于起点")
                return
            picked = [i for i, v in enumerate(track_vars) if bool(v.get())]
            if not picked:
                self._set_status("请至少勾选一条音轨")
                return
            if self.copy_tracks_range(t0, t1, picked):
                dialog.destroy()

        self._finish_dialog(dialog, apply)
        return dialog

    def copy_tracks_range(self, t0, t1, indices=None):
        """把 [t0,t1) 内、指定音轨上的内容存进时间段剪贴板（不动工程）。"""
        tracks = self.project.tracks
        if not tracks:
            self._set_status("工程里还没有音轨，无法复制时间段内容")
            return False
        t0 = max(0.0, float(t0))
        t1 = max(t0, float(t1))
        if t1 - t0 <= 1e-9:
            self._set_status("要复制的时间段长度必须大于 0")
            return False
        if indices is None:
            targets = list(range(len(tracks)))
        else:
            targets = [int(i) for i in indices if 0 <= int(i) < len(tracks)]
        if not targets:
            self._set_status("请至少勾选一条音轨")
            return False
        items = []
        total = 0
        for i in targets:
            pieces = model.track_extract_range(tracks[i], t0, t1)
            items.append((i, pieces))
            total += len(pieces)
        if total == 0:
            self._set_status("%s ~ %s 里没有可复制的内容"
                             % (format_timecode(t0), format_timecode(t1)))
            return False
        self._range_clipboard = {"t0": t0, "t1": t1, "span": t1 - t0,
                                 "items": items, "count": total}
        self._range_origin = ""
        ok_sys, ok_file = clipboard.publish_range(self, self._range_clipboard)
        self._set_status("已复制 %s ~ %s 的内容（%d 条轨，共 %d 个片段），"
                         "用“粘贴时间段内容…”放到别处%s"
                         % (format_timecode(t0), format_timecode(t1),
                            len(items), total,
                            clipboard.publish_hint(ok_sys, ok_file)))
        return True

    def paste_range_dialog(self, at=None):
        """把时间段剪贴板里的内容粘到指定起点、指定音轨上。

        at 供右键菜单传入点击位置，作为对话框里的默认粘贴起点。
        """
        origin = self._sync_range_clipboard_from_external()
        cb = self._range_clipboard
        if not cb:
            self._set_status("时间段剪贴板是空的（先用“编辑 → 复制时间段内容…”）")
            return None
        tracks = self.project.tracks
        if not tracks:
            self._set_status("工程里还没有音轨")
            return None
        head = (self.transport.position if at is None
                else max(0.0, float(at)))
        src_list = [int(i) for i, _p in cb["items"]]
        dialog = self._make_dialog("粘贴时间段内容", "480x480")

        grid = ttk.Frame(dialog.work)
        grid.pack(fill="x", padx=10, pady=(8, 4))
        ttk.Label(grid, text="粘贴到（秒，起点）").grid(
            row=0, column=0, sticky="w", padx=4, pady=3)
        at_var = tk.StringVar(value="%.3f" % head)
        ttk.Entry(grid, textvariable=at_var, width=16).grid(
            row=0, column=1, sticky="w", padx=4, pady=3)
        ttk.Label(dialog.work, justify="left", wraplength=430,
                  style="Panel.TLabel",
                  text="剪贴板内容：%s 长，来自 %d 条轨、共 %d 个片段%s。"
                       % (format_seconds(cb["span"]), len(cb["items"]), cb["count"],
                          self._origin_suffix(origin))
                  ).pack(anchor="w", padx=14, pady=(2, 0))

        ttk.Label(dialog.work, text="目标音轨（按顺序对应，默认勾原轨）").pack(
            anchor="w", padx=14, pady=(6, 0))
        box = ttk.Frame(dialog.work)
        box.pack(fill="both", expand=True, padx=14, pady=4)
        track_vars = []
        any_default = False
        for i, tr in enumerate(tracks):
            default = i in src_list
            any_default = any_default or default
            var = tk.BooleanVar(value=default)
            track_vars.append(var)
            label = "%d. %s（%s）%s" % (i + 1, tr.name,
                                       "音频" if tr.kind == "audio" else "乐器",
                                       "  ← 原轨" if default else "")
            ttk.Checkbutton(box, text=label, variable=var).pack(anchor="w")
        if not any_default and tracks:
            # 原轨已被删掉时，退而默认勾当前轨
            cur = max(0, min(self.current_track_index(), len(tracks) - 1))
            track_vars[cur].set(True)
        dialog.track_vars = track_vars

        row = ttk.Frame(dialog.work)
        row.pack(fill="x", padx=14)

        def set_all(value):
            for v in track_vars:
                v.set(bool(value))

        def only_current():
            cur = self.current_track_index()
            for i, v in enumerate(track_vars):
                v.set(i == cur)

        ttk.Button(row, text="全选", width=8, command=lambda: set_all(True)).pack(
            side="left", padx=3)
        ttk.Button(row, text="全不选", width=8, command=lambda: set_all(False)).pack(
            side="left", padx=3)
        ttk.Button(row, text="仅当前轨", width=10, command=only_current).pack(
            side="left", padx=3)

        ttk.Label(dialog.work, foreground="#888", justify="left", wraplength=430,
                  text="音轨类型对不上的片段会被跳过；写入方式见下面的「粘贴方式」。"
                  ).pack(anchor="w", padx=14, pady=(8, 0))
        mode_var = self._make_paste_mode_radio(dialog.work)

        def apply():
            at = parse_timecode(at_var.get())
            if at is None:
                self._set_status("粘贴位置不是合法时间（例如 12.5 或 1:02.5）")
                return
            picked = [i for i, v in enumerate(track_vars) if bool(v.get())]
            if not picked:
                self._set_status("请至少勾选一条目标音轨")
                return
            if self.paste_tracks_range(at, picked,
                                       mode=mode_var.get(),
                                       origin=origin) is not None:
                dialog.destroy()

        self._finish_dialog(dialog, apply)
        return dialog

    def paste_tracks_range(self, at=None, target_indices=None, mode=None, origin=""):
        """把时间段剪贴板里的内容粘到 at 处；按顺序落到勾选的音轨上。

        mode：None 用当前「粘贴方式」；"replace" 先把目标时间段清空再写入（覆盖），
        "overlay" 叠加写入（不删原有内容）。
        origin：内容来自别的窗口时传来源文字，只在状态提示里说明。
        """
        cb = self._range_clipboard
        if not cb:
            self._set_status("时间段剪贴板是空的（先用“编辑 → 复制时间段内容…”）")
            return None
        tracks = self.project.tracks
        if not tracks:
            self._set_status("工程里还没有音轨")
            return None
        mode = self.paste_mode if mode is None else str(mode)
        where = self.transport.position if at is None else at
        where = max(0.0, float(where))
        if target_indices is None:
            dst = [int(i) for i, _p in cb["items"] if 0 <= int(i) < len(tracks)]
        else:
            dst = [int(i) for i in target_indices if 0 <= int(i) < len(tracks)]
        if not dst:
            self._set_status("请至少勾选一条目标音轨")
            return None
        plans = []
        skipped = 0
        for n, (_src_idx, pieces) in enumerate(cb["items"]):
            if n >= len(dst):
                skipped += len(pieces)
                continue
            tgt = tracks[dst[n]]
            for piece in pieces:
                if piece.kind != tgt.kind:
                    skipped += 1
                    continue
                plans.append((tgt, piece))
        if not plans:
            self._set_status("目标音轨装不下这段内容（%d 个片段类型不匹配）" % skipped)
            return None
        self._push_undo()
        span = max(0.0, float(cb.get("span", 0.0) or 0.0))
        if mode == "replace" and span > 0:
            # 覆盖：目标时间段里的原有内容先清掉（跨界片段按边界截断）
            for i in sorted(set(dst)):
                model.track_remove_range(tracks[i], where, where + span, ripple=False)
        made = []
        for tgt, piece in plans:
            copy = piece.clone()
            copy.start = max(0.0, where + float(piece.start))
            tgt.add_clip(copy)
            made.append(copy)
        for tgt in tracks:
            tgt.clips.sort(key=lambda c: float(c.start))
        self.selected_track_index = dst[0]
        self.selected_clip = made[-1]
        self.selected_notes = []
        self.roll.focus_first_note()
        msg = "已粘贴 %d 个片段到 %s（%s%s）" % (len(made), format_timecode(where),
                                       self.paste_mode_label(mode),
                                       self._origin_suffix(origin))
        if skipped:
            msg += "（%d 个片段因类型不符被跳过）" % skipped
        self.on_project_changed(msg)
        return made

    # ------------------------------------------------------- 粘贴方式
    def set_paste_mode(self):
        """切换粘贴方式：同时存在（叠加）或覆盖（先清空目标时间段）。"""
        mode = str(self.paste_mode_var.get() or "overlay")
        if mode not in ("overlay", "replace"):
            mode = "overlay"
        self.paste_mode = mode
        self._set_status("粘贴方式已切换为：%s" % self.paste_mode_label(mode))
        return mode

    # ------------------------------------------------- 拖动精度 / 涟漪编辑
    def set_drag_precision(self, mode=None):
        """拖动音符的精度：grid 跟随网格（每步一格）/ free 自由微调（1 毫秒）。"""
        mode = str(self.drag_precision_var.get() if mode is None else mode)
        if mode not in ("grid", "free"):
            mode = "grid"
        self.drag_precision = mode
        try:
            self.drag_precision_var.set(mode)
        except Exception:
            pass
        self._set_status("拖动精度：%s" % (
            "自由微调（不吸附，按 1 毫秒移动）" if mode == "free"
            else "跟随网格（每步一格）"))
        return mode

    def drag_free(self):
        """拖音符时是不是“不吸附网格”的自由微调。"""
        return str(getattr(self, "drag_precision", "grid")) == "free"

    def ripple_enabled(self):
        """改音符时长时，后续音符要不要跟着整体平移。"""
        try:
            return bool(self.ripple_var.get())
        except Exception:
            return bool(getattr(self.project, "ripple_notes", False))

    def toggle_ripple_notes(self):
        on = self.ripple_enabled()
        try:
            self.project.ripple_notes = on
        except Exception:
            pass
        self._mark_dirty()
        self._set_status("改音符时长时，后续音符%s（涟漪编辑）"
                         % ("跟着平移" if on else "不动"))
        return on

    def fit_clip_to_notes(self, clip):
        """音符被推长 / 推后以后，让片段长度只增不减地跟上内容。"""
        if isinstance(clip, MidiClip):
            content = clip.content_length()
            if content > clip.length:
                clip.length = max(0.1, content)
        return clip

    def ripple_note_length(self, clip, note, orig_end, delta):
        """涟漪编辑：把起点不早于 orig_end 的后续音符整体平移 delta 秒。

        只动同一个片段里的音符（卷帘一次编辑的就是一个片段），也越不过 0 秒；
        返回真被平移的音符数。
        """
        if not isinstance(clip, MidiClip) or not delta:
            return 0
        after = clip.notes_after(note, start=orig_end, duration=0.0)
        moved = clip.shift_starts(after, float(delta))
        if moved:
            self.fit_clip_to_notes(clip)
        return moved

    def paste_mode_label(self, mode=None):
        mode = self.paste_mode if mode is None else str(mode)
        return "覆盖（先清空目标时间段）" if mode == "replace" else "同时存在（叠加写入）"

    def _make_paste_mode_radio(self, parent):
        """对话框里的「粘贴方式」单选组，返回取值为 overlay / replace 的变量。"""
        var = tk.StringVar(value=str(self.paste_mode_var.get() or "overlay"))
        frame = ttk.Frame(parent)
        frame.pack(fill="x", padx=14, pady=(6, 0))
        ttk.Label(frame, text="粘贴方式").pack(anchor="w")
        ttk.Radiobutton(frame, text="同时存在（叠加写入，不删原有内容）", value="overlay",
                        variable=var).pack(anchor="w")
        ttk.Radiobutton(frame, text="覆盖（先把目标时间段清空再写入）", value="replace",
                        variable=var).pack(anchor="w")
        return var

    def paste_clip_dialog(self, at=None, track_index=None):
        """粘贴片段对话框：选目标轨、粘贴起点与粘贴方式。

        at / track_index 供右键菜单传入点击位置与目标轨，作为默认值。
        """
        origin = self._sync_clipboard_from_external()
        if not self._clip_clipboard:
            self._set_status("剪贴板里还没有片段（先用 Ctrl+C 复制一个片段）")
            return None
        tracks = self.project.tracks
        if not tracks:
            self._set_status("工程里还没有音轨")
            return None
        kind = self._clip_clipboard[0].kind
        head = (self.transport.position if at is None
                else max(0.0, float(at)))
        dialog = self._make_dialog("粘贴片段", "480x470")

        grid = ttk.Frame(dialog.work)
        grid.pack(fill="x", padx=10, pady=(8, 4))
        ttk.Label(grid, text="粘贴到（秒，也可写 1:02.5）").grid(
            row=0, column=0, sticky="w", padx=4, pady=3)
        at_var = tk.StringVar(value="%.3f" % head)
        ttk.Entry(grid, textvariable=at_var, width=16).grid(
            row=0, column=1, sticky="w", padx=4, pady=3)

        ttk.Label(dialog.work, justify="left", wraplength=430, style="Panel.TLabel",
                  text="剪贴板里：%d 个%s片段%s"
                       % (len(self._clip_clipboard),
                          "音频" if kind == "audio" else "MIDI",
                          self._origin_suffix(origin))).pack(
            anchor="w", padx=14, pady=(2, 0))

        ttk.Label(dialog.work, text="目标音轨（只列出能装下这段内容的轨道）").pack(
            anchor="w", padx=14, pady=(6, 0))
        box = ttk.Frame(dialog.work)
        box.pack(fill="both", expand=True, padx=14, pady=4)
        default = (self.current_track_index() if track_index is None
                   else int(track_index))
        if not (0 <= default < len(tracks) and tracks[default].kind == kind):
            default = -1
            for i, tr in enumerate(tracks):
                if tr.kind == kind:
                    default = i
                    break
        avars = []
        for i, tr in enumerate(tracks):
            if tr.kind != kind:
                avars.append(None)
                continue
            var = tk.BooleanVar(value=(i == default))
            avars.append(var)
            ttk.Checkbutton(box, text="%d. %s（%s）"
                            % (i + 1, tr.name,
                               "音频" if tr.kind == "audio" else "乐器"),
                            variable=var).pack(anchor="w")

        mode_var = self._make_paste_mode_radio(dialog.work)

        def apply():
            at = parse_timecode(at_var.get())
            if at is None:
                self._set_status("粘贴位置不是合法时间（例如 12.5 或 1:02.5）")
                return
            picked = [i for i, v in enumerate(avars) if v is not None and bool(v.get())]
            if not picked:
                self._set_status("请至少勾选一条能装下这段内容的音轨")
                return
            if self.paste_clip(picked[0], at, mode=mode_var.get(),
                               origin=origin) is not None:
                dialog.destroy()

        self._finish_dialog(dialog, apply)
        return dialog

    # ------------------------------------------------------- 片段合并
    def _merge_output_dir(self):
        """合并出来的音频放在工程同目录（工程没保存过就放用户主目录下）。"""
        if self._project_path:
            base = os.path.dirname(os.path.abspath(self._project_path))
        else:
            base = os.path.join(os.path.expanduser("~"), "MusicStudio")
        path = os.path.join(base, "合并音频")
        try:
            if not os.path.isdir(path):
                os.makedirs(path, exist_ok=True)
        except Exception:
            pass
        return path

    def _safe_file_name(self, name):
        bad = "\\/:*?\"<>|"
        out = "".join(("_" if ch in bad else ch) for ch in str(name or "合并片段"))
        out = out.strip().strip(".") or "合并片段"
        return out[:60]

    def _merge_audio_pieces(self, pieces, name):
        """把若干音频片段拼成一个新 WAV，返回新的 AudioClip（失败返回 None）。"""
        layout = model.merged_audio_layout(pieces)
        if layout is None:
            self._set_status("这段内容里没有音频片段")
            return None
        try:
            import numpy as np
        except ImportError:
            self._set_status("合并音频需要 numpy：请执行 python -m pip install numpy")
            return None
        base, span, items = layout
        sr = int(getattr(self.project, "sample_rate", 44100) or 44100)
        total = max(1, int(round(float(span) * sr)))
        buf = np.zeros((total, 2), dtype=np.float32)
        cache = {}
        for piece, off in items:
            src = render.clip_source_samples(piece, sr, cache)
            if src is None:
                self._set_status("片段“%s”的音频文件找不到了，没法合并"
                                 % getattr(piece, "name", "音频片段"))
                return None
            data, srate = src
            data = render.to_stereo_audio(data)
            srate = int(srate) or sr
            s0 = max(0, int(round(float(piece.source_offset) * srate)))
            s1 = int(round((float(piece.source_offset) + float(piece.length)) * srate))
            seg = data[s0:min(int(data.shape[0]), max(s0, s1))]
            if seg.shape[0] <= 0:
                continue
            if srate != sr:
                seg = render.resample_audio(seg, srate, sr)
            start_f = max(0, int(round(float(off) * sr)))
            n = min(int(seg.shape[0]), total - start_f)
            if n <= 0:
                continue
            buf[start_f:start_f + n] += seg[:n] * float(getattr(piece, "gain", 1.0) or 1.0)
        np.clip(buf, -1.0, 1.0, out=buf)
        out_dir = self._merge_output_dir()
        self._merge_seq += 1
        path = os.path.join(out_dir, "%s_%d.wav"
                            % (self._safe_file_name(name), self._merge_seq))
        try:
            audio_io.write_wav(path, buf, sr)
        except Exception as exc:
            self._set_status("合并音频写文件失败：%s" % exc)
            return None
        return AudioClip(name, 0.0, float(span), source_path=path,
                         source_offset=0.0, gain=1.0)

    def merge_clips_dialog(self, track_index=None, t0=None, t1=None):
        """片段合并对话框：选一条轨（可再限时间段），把里面的片段合成一个。"""
        tracks = self.project.tracks
        if not tracks:
            self._set_status("工程里还没有音轨，无法合并片段")
            return None
        if track_index is None:
            track_index = self.current_track_index()
        if not (0 <= int(track_index) < len(tracks)):
            track_index = 0
        track_index = int(track_index)
        head = max(0.0, float(self.transport.position))
        base = head if t0 is None else max(0.0, float(t0))
        dialog = self._make_dialog("合并片段", "500x470")

        grid = ttk.Frame(dialog.work)
        grid.pack(fill="x", padx=10, pady=(8, 4))
        ttk.Label(grid, text="要合并的音轨").grid(row=0, column=0, sticky="w",
                                              padx=4, pady=3)
        labels = ["%d. %s（%s）"
                  % (i + 1, tr.name, "音频" if tr.kind == "audio" else "乐器")
                  for i, tr in enumerate(tracks)]
        track_box = ttk.Combobox(grid, values=labels, state="readonly", width=24)
        track_box.grid(row=0, column=1, sticky="w", padx=4, pady=3)
        track_box.current(track_index)

        scope = tk.StringVar(value="range" if (t0 is not None or t1 is not None)
                             else "track")
        srow = ttk.Frame(dialog.work)
        srow.pack(fill="x", padx=14, pady=(4, 0))
        ttk.Radiobutton(srow, text="整条轨道（该轨全部片段合成一个）", value="track",
                        variable=scope).pack(anchor="w")
        ttk.Radiobutton(srow, text="指定时间段（只合并这段里的内容）", value="range",
                        variable=scope).pack(anchor="w")

        rgrid = ttk.Frame(dialog.work)
        rgrid.pack(fill="x", padx=14, pady=(6, 2))
        ttk.Label(rgrid, text="起点（秒，也可写 1:02.5）").grid(
            row=0, column=0, sticky="w", padx=4, pady=3)
        start_var = tk.StringVar(value="%.3f" % base)
        ttk.Entry(rgrid, textvariable=start_var, width=16).grid(
            row=0, column=1, sticky="w", padx=4, pady=3)
        ttk.Label(rgrid, text="终点（秒）").grid(row=1, column=0, sticky="w",
                                             padx=4, pady=3)
        end_var = tk.StringVar(
            value="%.3f" % ((base + 2.0) if t1 is None else float(t1)))
        ttk.Entry(rgrid, textvariable=end_var, width=16).grid(
            row=1, column=1, sticky="w", padx=4, pady=3)

        ttk.Label(dialog.work, foreground="#888", justify="left", wraplength=450,
                  text="合并后成为一个片段：MIDI 的音符按原来的先后位置并到一起；"
                       "音频片段会拼成一个新的 WAV 文件；带循环份的片段逐份算进来。"
                       "与「删除时间段内容」一样，指定时间段之外的片段不受影响。"
                  ).pack(anchor="w", padx=14, pady=(8, 0))

        def apply():
            index = int(track_box.current())
            if not (0 <= index < len(tracks)):
                self._set_status("请先选一条要合并的音轨")
                return
            if str(scope.get()) == "range":
                a = parse_timecode(start_var.get())
                b = parse_timecode(end_var.get())
                if a is None or b is None:
                    self._set_status("起点/终点不是合法时间（例如 12.5 或 1:02.5）")
                    return
                if b <= a:
                    self._set_status("终点要大于起点")
                    return
                if self.merge_track_clips(index, a, b) is not None:
                    dialog.destroy()
                return
            if self.merge_track_clips(index) is not None:
                dialog.destroy()

        self._finish_dialog(dialog, apply)
        return dialog

    def merge_track_clips(self, index, t0=None, t1=None):
        """把一条轨（或它在某个时间段内）的片段合并成一个片段。"""
        tracks = self.project.tracks
        if not (0 <= int(index) < len(tracks)):
            self._set_status("请先选一条要合并的音轨")
            return None
        track = tracks[int(index)]
        used_range = (t0 is not None or t1 is not None)
        pieces, base = model.prepare_merge(track, t0, t1)
        if not pieces:
            self._set_status("这条轨上（指定范围里）没有片段，没法合并")
            return None
        if len(pieces) < 2:
            self._set_status("至少要两个片段才能合并（这条轨上只找到 %d 个）"
                             % len(pieces))
            return None
        kind = model.merge_kind(pieces)
        if kind is None:
            self._set_status("这条轨上同时有 MIDI 与音频片段，没法合并")
            return None
        name = model.merge_display_name(pieces)
        if kind == "midi":
            merged = model.merged_midi_clip(pieces, name)
            if merged is None or not merged.notes:
                self._set_status("这段内容里没有音符，合并后会是个空片段，已取消")
                return None
        else:
            merged = self._merge_audio_pieces(pieces, name)
            if merged is None:
                return None
        merged.start = max(0.0, float(base))
        self._push_undo()
        if used_range:
            # 指定时间段：先把这段里原有内容清掉，再放合并出来的片段
            model.track_remove_range(track, float(base),
                                     float(base) + float(merged.length),
                                     ripple=False)
        else:
            track.clips = []
        track.add_clip(merged)
        track.clips.sort(key=lambda c: float(c.start))
        self.selected_track_index = int(index)
        self.selected_clip = merged
        self.selected_notes = []
        self.roll.focus_first_note()
        self.on_project_changed(
            "已把 %d 个片段合并成一个（%s ~ %s，长度 %s）"
            % (len(pieces), format_timecode(merged.start),
               format_timecode(merged.end), format_seconds(merged.length)))
        return merged

    def _key_merge_clips(self, event=None):
        if self._entry_focused():
            return None
        self.merge_clips_dialog()
        return "break"

    def delete_range_dialog(self, t0=None, t1=None):
        """删除一段时间内、指定音轨或全部音轨上的内容。

        t0/t1 供右键菜单传入点击位置，作为默认起止时间。
        """
        tracks = self.project.tracks
        if not tracks:
            self._set_status("工程里还没有音轨，无法删除时间段内容")
            return
        head = max(0.0, float(self.transport.position))
        start = head if t0 is None else max(0.0, float(t0))
        end = start + 2.0 if t1 is None else max(0.0, float(t1))
        dialog = self._make_dialog("删除时间段内容", "470x410")
        start_var = tk.StringVar(value="%.3f" % start)
        end_var = tk.StringVar(value="%.3f" % end)
        ripple_var = tk.BooleanVar(value=False)

        grid = ttk.Frame(dialog.work)
        grid.pack(fill="x", padx=10, pady=(8, 4))
        ttk.Label(grid, text="起点（秒，也可写 1:02.5）").grid(
            row=0, column=0, sticky="w", padx=4, pady=3)
        ttk.Entry(grid, textvariable=start_var, width=16).grid(
            row=0, column=1, sticky="w", padx=4, pady=3)
        ttk.Label(grid, text="终点（秒）").grid(row=1, column=0, sticky="w", padx=4, pady=3)
        ttk.Entry(grid, textvariable=end_var, width=16).grid(
            row=1, column=1, sticky="w", padx=4, pady=3)

        ttk.Label(dialog.work, text="作用的音轨（勾选，默认全部）").pack(
            anchor="w", padx=14, pady=(6, 0))
        box = ttk.Frame(dialog.work)
        box.pack(fill="both", expand=True, padx=14, pady=4)
        track_vars = []
        for i, tr in enumerate(tracks):
            var = tk.BooleanVar(value=True)
            track_vars.append(var)
            label = "%d. %s（%s）" % (i + 1, tr.name,
                                      "音频" if tr.kind == "audio" else "乐器")
            ttk.Checkbutton(box, text=label, variable=var).pack(anchor="w")
        dialog.track_vars = track_vars

        row = ttk.Frame(dialog.work)
        row.pack(fill="x", padx=14)

        def set_all(value):
            for v in track_vars:
                v.set(bool(value))

        def only_current():
            cur = self.current_track_index()
            for i, v in enumerate(track_vars):
                v.set(i == cur)

        ttk.Button(row, text="全选", width=8, command=lambda: set_all(True)).pack(
            side="left", padx=3)
        ttk.Button(row, text="全不选", width=8, command=lambda: set_all(False)).pack(
            side="left", padx=3)
        ttk.Button(row, text="仅当前轨", width=10, command=only_current).pack(
            side="left", padx=3)

        ttk.Checkbutton(dialog.work, text="删掉这段后，把后面的内容整体前移（波纹删除）",
                        variable=ripple_var).pack(anchor="w", padx=14, pady=(8, 0))
        ttk.Label(dialog.work, foreground="#888",
                  text="区间内的音符与片段会被清除；跨界的片段/音符会被截断或切成两段。"
                  ).pack(anchor="w", padx=14, pady=(2, 0))

        def apply():
            t0 = parse_timecode(start_var.get())
            t1 = parse_timecode(end_var.get())
            if t0 is None or t1 is None:
                self._set_status("起点/终点不是合法时间（例如 12.5 或 1:02.5）")
                return
            if t1 <= t0:
                self._set_status("终点要大于起点")
                return
            picked = [i for i, v in enumerate(track_vars) if bool(v.get())]
            if not picked:
                self._set_status("请至少勾选一条音轨")
                return
            self.remove_track_range(t0, t1, picked, ripple=bool(ripple_var.get()))
            dialog.destroy()

        self._finish_dialog(dialog, apply)
        return dialog

    def remove_track_range(self, t0, t1, indices=None, ripple=False):
        """删除 [t0,t1) 内、指定音轨（indices 为 None 表示全部）上的内容。"""
        t0 = max(0.0, float(t0))
        t1 = max(t0, float(t1))
        if t1 - t0 <= 1e-9:
            self._set_status("要删除的时间段长度必须大于 0")
            return False
        tracks = self.project.tracks
        if indices is None:
            targets = list(range(len(tracks)))
        else:
            targets = [int(i) for i in indices if 0 <= int(i) < len(tracks)]
        if not targets:
            self._set_status("没有可删除的音轨")
            return False
        self._push_undo()
        rm_clips = 0
        ch_clips = 0
        for i in targets:
            a, b = model.track_remove_range(tracks[i], t0, t1, ripple=bool(ripple))
            rm_clips += a
            ch_clips += b
        if self.selected_clip is not None and self._track_of_clip(self.selected_clip) is None:
            self.selected_clip = None
            self.selected_notes = []
        mode = "且后续内容前移" if ripple else "位置不动"
        self.on_project_changed(
            "已删除 %s ~ %s 的内容（%d 条轨，%s）：移除 %d 个片段、改动 %d 个片段"
            % (format_timecode(t0), format_timecode(t1), len(targets), mode,
               rm_clips, ch_clips))
        return True

    def new_project(self):
        if not self._confirm_discard():
            return
        self.project = create_demo_project()
        self._presets = None
        self._lib_presets = {}
        self.selected_track_index = 0
        self.selected_clip = None
        self.selected_notes = []
        self._undo = []
        self._redo = []
        self._project_path = None
        self.speed = 1.0
        self.sync_speed_entry()
        self.sync_master_entry()
        self.loop_var.set(False)
        try:
            self.ripple_var.set(bool(self.project.ripple_notes))
        except Exception:
            pass
        self._swap_backend()
        self.on_project_changed("已新建工程")

    def _confirm_discard(self):
        if not self._dirty:
            return True
        return messagebox.askyesno("确认", "当前工程尚未保存，确定放弃修改吗？")

    def open_project(self):
        if not self._confirm_discard():
            return
        path = filedialog.askopenfilename(
            title="打开工程", filetypes=[("音乐工坊工程", "*.json"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            self.project = Project.load(path)
            self._project_path = path
        except Exception as exc:
            messagebox.showerror("打开失败", str(exc))
            return
        self._after_open_project()
        self._set_status("已打开工程：%s" % os.path.basename(path))

    def _after_open_project(self):
        self.selected_track_index = 0
        self.selected_clip = None
        self.selected_notes = []
        self._undo = []
        self._redo = []
        self._load_presets(silent=True)
        self.speed = 1.0
        self.sync_speed_entry()
        self.sync_master_entry()
        self.loop_var.set(bool(self.project.loop_enabled))
        self.metro_var.set(bool(self.project.metronome))
        self.snap_var.set(self.project.snap if self.project.snap in GRID_DIVISIONS else "1/4")
        self.snap_on = self.project.snap != "关闭"
        try:
            self.ripple_var.set(bool(self.project.ripple_notes))
        except Exception:
            pass
        self._refresh_tempo_ts()
        self._swap_backend()
        self.on_project_changed("")
        self._mark_dirty(False)

    def save_project(self):
        if not self._project_path:
            return self.save_project_as()
        try:
            self.project.save(self._project_path)
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc))
            return
        self._mark_dirty(False)
        self._set_status("已保存工程：%s" % os.path.basename(self._project_path))

    def save_project_as(self):
        path = filedialog.asksaveasfilename(
            title="工程另存为", defaultextension=".json",
            initialfile="%s.json" % self.project.name,
            filetypes=[("音乐工坊工程", "*.json")])
        if not path:
            return
        try:
            self.project.save(path)
            self._project_path = path
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc))
            return
        self._mark_dirty(False)
        self._set_status("已保存工程：%s" % os.path.basename(path))

    def project_settings_dialog(self):
        dialog = self._make_dialog("工程设置", "380x290")
        name_var = tk.StringVar(value=self.project.name)
        tempo_var = tk.StringVar(value="%.2f" % self.project.tempo)
        ts_var = tk.StringVar(value=format_time_signature(self.project.time_signature))
        rate_var = tk.StringVar(value="%d" % self.project.sample_rate)
        ttk.Label(dialog.work, text="工程名").grid(row=0, column=0, sticky="w", padx=6, pady=4)
        ttk.Entry(dialog.work, textvariable=name_var, width=16).grid(row=0, column=1, padx=6, pady=4)
        ttk.Label(dialog.work, text="速度 BPM").grid(row=1, column=0, sticky="w", padx=6, pady=4)
        ttk.Entry(dialog.work, textvariable=tempo_var, width=16).grid(row=1, column=1, padx=6, pady=4)
        ttk.Label(dialog.work, text="拍号（几几拍）").grid(row=2, column=0, sticky="w", padx=6, pady=4)
        ttk.Combobox(dialog.work, textvariable=ts_var, width=14,
                     values=list(COMMON_TIME_SIGNATURES)).grid(row=2, column=1, padx=6, pady=4, sticky="w")
        ttk.Label(dialog.work, text="采样率").grid(row=3, column=0, sticky="w", padx=6, pady=4)
        ttk.Entry(dialog.work, textvariable=rate_var, width=16).grid(row=3, column=1, padx=6, pady=4)
        ttk.Label(dialog.work, text="BPM 指四分音符速度；拍号可写 4/4、3/4、6/8、2/2 等",
                  style="Panel.TLabel").grid(row=4, column=0, columnspan=2, sticky="w", padx=6, pady=(2, 2))
        ttk.Label(dialog.work, text="分子 1~32，分母限 1/2/4/8/16/32",
                  style="Panel.TLabel").grid(row=5, column=0, columnspan=2, sticky="w", padx=6, pady=(0, 6))

        def apply():
            ts = parse_time_signature(ts_var.get())
            if ts is None:
                messagebox.showinfo("拍号看不懂",
                                    "拍号写成 4/4、3/4、6/8 这样；分子 1~32，分母用 1/2/4/8/16/32。")
                return
            try:
                tempo = float((tempo_var.get() or "").strip())
            except ValueError:
                messagebox.showinfo("速度看不懂", "速度 BPM 要填 20~400 之间的数字。")
                return
            tempo = max(20.0, min(400.0, tempo))
            try:
                rate = max(8000, min(192000, int(float(rate_var.get()))))
            except ValueError:
                rate = self.project.sample_rate
            self._push_undo()
            self.project.name = name_var.get().strip() or self.project.name
            self.project.tempo = tempo
            self.project.set_time_signature(*ts)
            self.project.sample_rate = rate
            self._refresh_tempo_ts()
            self.on_project_changed("工程设置已更新（BPM %.2f，拍号 %d/%d，采样率 %d）"
                                    % (self.project.tempo, self.project.time_signature[0],
                                       self.project.time_signature[1], self.project.sample_rate))
            dialog.destroy()

        self._finish_dialog(dialog, apply)

    # ---------------------------------------------------------------- 导入
    # ------------------------------------------------------------ 简谱图片转 MIDI
    def import_jianpu_dialog(self, image_path=None):
        """简谱图片 → MIDI：识别成简谱文本，校对后导入音轨或导出 MIDI 文件。"""
        ok, msg = jianpu.engine_status()
        dlg = self._make_dialog("简谱图片转 MIDI", "860x640")
        work = dlg.work
        work.columnconfigure(0, weight=1)
        dlg.result = None
        dlg.recognized_text = ""

        r0 = ttk.Frame(work)
        r0.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 2))
        ttk.Label(r0, text="简谱图片").pack(side="left")
        dlg.path_var = tk.StringVar(value=image_path or "")
        ttk.Entry(r0, textvariable=dlg.path_var).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(r0, text="选择图片…", command=lambda: self._jianpu_pick(dlg)).pack(side="left")

        r1 = ttk.Frame(work)
        r1.grid(row=1, column=0, sticky="ew", padx=8, pady=2)
        ttk.Label(r1, text="调号 1=").pack(side="left")
        dlg.key_var = tk.StringVar(value="C")
        ttk.Combobox(r1, textvariable=dlg.key_var, width=5,
                     values=list(jianpu.KEY_CHOICES)).pack(side="left", padx=(2, 10))
        ttk.Label(r1, text="拍号").pack(side="left")
        dlg.bars_var = tk.StringVar(value="%d/4" % JP_DEFAULT_BARS)
        ttk.Entry(r1, textvariable=dlg.bars_var, width=6).pack(side="left", padx=(2, 10))
        ttk.Label(r1, text="速度 BPM").pack(side="left")
        dlg.tempo_var = tk.StringVar(value="120")
        ttk.Entry(r1, textvariable=dlg.tempo_var, width=7).pack(side="left", padx=(2, 10))
        ttk.Label(r1, text="识别引擎").pack(side="left")
        dlg.engine_var = tk.StringVar(value="自动")
        ttk.Combobox(r1, textvariable=dlg.engine_var, width=12, state="readonly",
                     values=["自动", "Tesseract", "内置字形比对"]).pack(side="left", padx=(2, 10))

        r2 = ttk.Frame(work)
        r2.grid(row=2, column=0, sticky="ew", padx=8, pady=2)
        ttk.Button(r2, text="开始识别",
                   command=lambda: self._jianpu_recognize(dlg)).pack(side="left")
        ttk.Button(r2, text="另存标注预览图…",
                   command=lambda: self._jianpu_save_annotation(dlg)).pack(side="left", padx=6)
        dlg.status_var = tk.StringVar(value=msg)
        ttk.Label(r2, textvariable=dlg.status_var).pack(side="left", padx=8)

        ttk.Label(work, text="识别出的简谱文本（可以直接在上面改，改完再转换）：").grid(
            row=3, column=0, sticky="w", padx=8, pady=(6, 0))
        work.rowconfigure(4, weight=1)
        holder = ttk.Frame(work)
        holder.grid(row=4, column=0, sticky="nsew", padx=8, pady=2)
        dlg.text = tk.Text(holder, height=10, wrap="word")
        sb = ttk.Scrollbar(holder, command=dlg.text.yview)
        dlg.text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        dlg.text.pack(side="left", fill="both", expand=True)

        dlg.hint_var = tk.StringVar(value=JP_HINT)
        ttk.Label(work, textvariable=dlg.hint_var, wraplength=800,
                  justify="left").grid(row=5, column=0, sticky="ew", padx=8, pady=(4, 0))

        rb = ttk.Frame(work)
        rb.grid(row=6, column=0, sticky="ew", padx=8, pady=8)
        ttk.Button(rb, text="关闭", width=10, command=dlg.destroy).pack(side="right", padx=6)
        ttk.Button(rb, text="导出 MIDI 文件…",
                   command=lambda: self._jianpu_export_midi(dlg)).pack(side="right", padx=6)
        ttk.Button(rb, text="导入到新音轨",
                   command=lambda: self._jianpu_import_track(dlg)).pack(side="right", padx=6)
        if image_path:
            try:
                self.after(60, lambda: self._jianpu_recognize(dlg))
            except Exception:
                pass
        return dlg

    def _jianpu_pick(self, dlg):
        path = filedialog.askopenfilename(
            title="选择简谱图片",
            filetypes=[("图片文件", "*.png *.jpg *.jpeg *.bmp *.webp *.tif *.tiff"),
                       ("所有文件", "*.*")])
        if path:
            dlg.path_var.set(path)

    def _jianpu_engine_key(self, dlg):
        name = (dlg.engine_var.get() or "自动").strip()
        if name.startswith("Tess"):
            return "tesseract"
        if name.startswith("内置"):
            return "template"
        return "auto"

    def _jianpu_recognize(self, dlg):
        path = (dlg.path_var.get() or "").strip().strip('"')
        if not path:
            messagebox.showinfo("还没有选图片", "请先点“选择图片…”挑一张简谱图片。")
            return None
        self._set_status("正在识别简谱图片…")
        try:
            res = jianpu.recognize_image(path, key=None, tempo=None, beats_per_bar=0,
                                         engine=self._jianpu_engine_key(dlg), annotate=True)
        except jianpu.JianpuError as exc:
            dlg.status_var.set("识别失败")
            messagebox.showerror("识别失败", str(exc))
            self._set_status("简谱识别失败：%s" % exc)
            return None
        except Exception as exc:
            dlg.status_var.set("识别失败")
            messagebox.showerror("识别失败", "识别过程出错：%s" % exc)
            self._set_status("简谱识别出错：%s" % exc)
            return None
        dlg.result = res
        dlg.recognized_text = res.text
        try:
            dlg.text.delete("1.0", "end")
            dlg.text.insert("1.0", res.text)
        except Exception:
            pass
        if res.key_guess:
            dlg.key_var.set(res.key_guess)
        dlg.bars_var.set("%d/4" % res.beats_per_bar)
        dlg.status_var.set(res.summary())
        if res.warnings:
            extra = "（共 %d 条）" % len(res.warnings) if len(res.warnings) > 3 else ""
            dlg.hint_var.set("提示：" + "；".join(res.warnings[:3]) + extra)
        else:
            dlg.hint_var.set("没有发现问题。文本可以直接改，改完按下面的按钮转换。")
        self._set_status("简谱识别完成：%s" % res.summary())
        return res

    def _jianpu_save_annotation(self, dlg):
        res = getattr(dlg, "result", None)
        if res is None or res.annotation is None:
            messagebox.showinfo("还没有识别结果", "请先点“开始识别”。")
            return
        src = (dlg.path_var.get() or "").strip()
        base = os.path.splitext(os.path.basename(src))[0] if src else "简谱"
        path = filedialog.asksaveasfilename(
            title="另存标注预览图", defaultextension=".png",
            initialfile="%s_标注.png" % base,
            filetypes=[("PNG 图片", "*.png"), ("JPEG 图片", "*.jpg")])
        if not path:
            return
        try:
            jianpu.write_image(path, res.annotation)
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc))
            return
        self._set_status("已保存标注预览图：%s（绿框=数字，橙框=减时线/增时线，黄框=点，红框=小节线）"
                         % os.path.basename(path))

    def _jianpu_read_params(self, dlg):
        key = jianpu.norm_key((dlg.key_var.get() or "C").strip() or "C")
        raw_bars = (dlg.bars_var.get() or "").strip()
        beats = jianpu.parse_beats(raw_bars, JP_DEFAULT_BARS)
        if beats is None:
            messagebox.showinfo("拍号不对",
                                "拍号请写成 4/4、3/4 这样（斜杠后是 2/4/8/16），也可以只填 4；"
                                "分子请填 1~12。")
            return None
        try:
            tempo = float((dlg.tempo_var.get() or "").strip())
        except Exception:
            messagebox.showinfo("速度不对", "速度请输入数字（每分钟多少拍），例如 120。")
            return None
        if tempo < 20 or tempo > 400:
            messagebox.showinfo("速度超出范围", "速度请填 20~400 之间的数字。")
            return None
        return key, beats, tempo

    def _jianpu_read_text(self, dlg):
        raw = None
        try:
            raw = dlg.text.get("1.0", "end")
        except Exception:
            raw = None
        if not isinstance(raw, str):
            raw = getattr(dlg, "recognized_text", "") or ""
        return raw

    def _jianpu_make_score(self, dlg):
        params = self._jianpu_read_params(dlg)
        if params is None:
            return None
        key, beats, tempo = params
        text = self._jianpu_read_text(dlg)
        if not text.strip():
            messagebox.showinfo("还没有内容", "请先点“开始识别”，或者直接把简谱写进上面的文本框。")
            return None
        return jianpu.parse_text(text, key=key, tempo=tempo, beats_per_bar=beats)

    def _jianpu_import_track(self, dlg):
        score = self._jianpu_make_score(dlg)
        if score is None:
            return
        notes = jianpu.score_to_notes(score)
        if not notes:
            messagebox.showinfo("没有发声音符", "现在的简谱文本里一个发声音符都没有。")
            return
        self._push_undo()
        start = max(0.0, float(getattr(self.transport, "position", 0.0) or 0.0))
        track = self.project.add_track(model.Track("简谱轨", "midi"))
        clip = model.MidiClip(
            "简谱片段", start, 2.0,
            channel=track.channel if track.channel is not None else 0,
            program=track.program)
        for (pitch, t, dur) in notes:
            clip.add_note(pitch, start + t, dur, 96)
        clip.fit_length(0.1)
        track.add_clip(clip)
        self.selected_track_index = len(self.project.tracks) - 1
        self.selected_clip = clip
        self.on_project_changed("已从简谱导入 %d 个音符到新音轨（%s，起点 %s，按 %g BPM 换算）"
                                % (len(notes), jianpu.key_label(score.key),
                                   format_timecode(start), score.tempo))
        if score.warnings:
            self._set_status(score.warnings[0])

    def _jianpu_export_midi(self, dlg):
        score = self._jianpu_make_score(dlg)
        if score is None:
            return
        src = (dlg.path_var.get() or "").strip()
        base = os.path.splitext(os.path.basename(src))[0] if src else "简谱"
        path = filedialog.asksaveasfilename(
            title="从简谱导出 MIDI", defaultextension=".mid",
            initialfile="%s.mid" % base,
            filetypes=[("MIDI 文件", "*.mid"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            jianpu.export_score_midi(score, path)
        except Exception as exc:
            messagebox.showerror("导出失败", str(exc))
            return
        self._set_status("已从简谱导出 MIDI：%s（%s）"
                         % (os.path.basename(path), score.describe()))

    def import_midi(self):
        path = filedialog.askopenfilename(
            title="导入 MIDI", filetypes=[("MIDI 文件", "*.mid *.midi"), ("所有文件", "*.*")])
        if path:
            self._load_midi(path)

    def _load_midi(self, path):
        if not self._confirm_discard():
            return
        try:
            project, report = midi_io.load_midi(path)
        except Exception as exc:
            messagebox.showerror("导入失败", str(exc))
            return
        old = self.project
        # 沿用当前追加的自定义音色库与总音量；系统预设音色本来就按轨上的 GM 编号走
        project.soundfonts = [dict(x) for x in getattr(old, "soundfonts", [])]
        project.sf2_gain = float(getattr(old, "sf2_gain", 1.0))
        project.master_volume = float(getattr(old, "master_volume", 1.0))
        project.sync_primary()
        self.project = project
        self._project_path = None
        self._after_open_project()
        self._set_status("已导入 MIDI：%s" % midi_io.describe_report(report))

    def import_audio(self):
        index = self.current_track_index()
        if index < 0 or self.project.tracks[index].kind != "audio":
            self._set_status("请先选中一条音频轨（没有的话用“编辑 → 新增轨道…”建一条）")
            return
        path = filedialog.askopenfilename(
            title="导入音频", filetypes=[("音频文件", "*.wav *.mp3 *.flac *.ogg *.aiff"),
                                       ("所有文件", "*.*")])
        if not path:
            return
        try:
            samples, rate = audio_io.read_audio(path)
        except Exception as exc:
            messagebox.showerror("导入失败", str(exc))
            return
        duration = audio_io.duration_of(samples, rate)
        head = self.transport.position
        clip = AudioClip(os.path.basename(path), head, max(0.1, duration), path)
        clip.set_samples(samples, rate)
        self._push_undo()
        self.project.tracks[index].add_clip(clip)
        self.selected_clip = clip
        self.on_project_changed("已导入音频：%s（%.1f 秒）" % (os.path.basename(path), duration))

    # ---------------------------------------------------------------- 导出
    def export_midi(self):
        if not render.project_has_notes(self.project):
            self._set_status("工程里还没有 MIDI 音符")
            return
        path = filedialog.asksaveasfilename(
            title="导出 MIDI", defaultextension=".mid",
            initialfile="%s.mid" % self.project.name,
            filetypes=[("MIDI 文件", "*.mid")])
        if not path:
            return
        try:
            midi_io.export_midi(self.project, path)
        except Exception as exc:
            messagebox.showerror("导出失败", str(exc))
            return
        self._set_status("已导出 MIDI：%s" % os.path.basename(path))

    def export_audio_dialog(self):
        if self._exporting:
            self._set_status("正在导出，请稍候…")
            return
        if (render.project_has_notes(self.project)
                and not render.project_soundfont_paths(self.project)):
            messagebox.showwarning(
                "需要音色库",
                "导出音频走内置合成器离线渲染，需要先有一个 .sf2 音色库。\n"
                "请用“音色库 → 追加 SF2 音色库…”加一个 sf2 文件后再导出；\n"
                "系统预设音色（GM）只能实时发声，不能离线渲染。")
            return
        if not render.project_has_notes(self.project) and not self.project.audio_tracks():
            self._set_status("工程里没有任何可导出的内容")
            return
        path = filedialog.asksaveasfilename(
            title="导出音频", defaultextension=".wav",
            initialfile="%s.wav" % self.project.name,
            filetypes=[("WAV 音频", "*.wav"), ("MP3 音频", "*.mp3")])
        if not path:
            return
        ext = os.path.splitext(path)[1].lower()
        mp3_ok, _mp3_how = audio_io.mp3_available()
        if ext == ".mp3" and not mp3_ok:
            messagebox.showwarning("缺少 MP3 编码器",
                                   "没找到可用的 MP3 编码器（lameenc 或系统 ffmpeg），"
                                   "只能先导出 WAV。\n可以改文件名成 .wav，或安装 lameenc。")
            return
        self._exporting = True
        self._set_status("开始导出：%s（离线渲染，不占声卡）" % os.path.basename(path))
        thread = threading.Thread(target=self._export_worker, args=(path,), daemon=True)
        thread.start()

    def _export_worker(self, path):
        def progress(ratio, text=""):
            self._ui.put({"type": "export_progress", "ratio": ratio, "text": text})
        try:
            info = render.export_audio(
                self.project, path, sample_rate=int(self.project.sample_rate),
                sf2_path=self.project.sf2_path, drum_preset=self._drum_preset(),
                bitrate=192, on_progress=progress)
            self._ui.put({"type": "export_done", "info": info})
        except Exception as exc:
            self._ui.put({"type": "export_error", "error": str(exc)})

    # ---------------------------------------------------------------- 音色库
    def load_sf2_dialog(self):
        path = filedialog.askopenfilename(
            title="追加 SF2 音色库",
            filetypes=[("SoundFont", "*.sf2 *.sf3"), ("所有文件", "*.*")])
        if path:
            self.load_sf2(path)

    def load_sf2(self, path, preset=None):
        """把一个本地 SF2 追加进音色清单：系统预设照旧可用，已有轨道不受影响。"""
        if not path:
            return False
        try:
            presets = synth.read_sf2_presets(path)
        except synth.SF2Error as exc:
            messagebox.showerror("加载失败", str(exc))
            return False
        if preset is None:
            bank, program, name = synth.pick_default_preset(presets)
        else:
            try:
                bank, program, name = synth.resolve_preset(presets, preset)
            except synth.SF2Error:
                bank, program, name = synth.pick_default_preset(presets)
        self._push_undo()
        index = self.project.add_soundfont(path, name=name, bank=bank, program=program)
        self._load_presets(silent=True)
        self._swap_backend()
        self.on_project_changed(
            "已追加自定义音色库 %d：%s（%d 个预设，默认 %s）"
            % (index + 1, os.path.basename(path), len(presets),
               synth.preset_label(bank, program, name)))
        ok, _msg = synth.engine_status()
        if not ok:
            self._set_status("音色库已记入清单，但发声组件不可用，自定义音色暂时出不了声")
        else:
            text = "系统预设音色仍可用；要让某条轨改用它，请用“音色库 → 音色清单…”"
            if self._system_note:
                text += "（%s）" % self._system_note
            self._set_status(text)
        return True

    def _load_presets(self, silent=False):
        """读出所有自定义音色库的预设，键是它在工程里的序号（与 project.soundfonts 对齐）。"""
        self._lib_presets = {}
        for i, item in enumerate(self.project.soundfonts):
            path = item.get("path")
            if not path or not os.path.isfile(path):
                continue
            try:
                self._lib_presets[i] = synth.read_sf2_presets(path)
            except synth.SF2Error as exc:
                if not silent:
                    self._set_status("读取音色库失败：%s" % exc)
        self._presets = self._lib_presets.get(0)
        return self._lib_presets

    def choose_sf2_preset(self, track_index=None):
        """选音色：系统预设与自定义音色库放在同一张清单里选。"""
        self.show_instrument_catalog(track_index=track_index)

    # ---- 音色清单：系统预设音色 + 自定义音色库 ----
    def instrument_choice_rows(self):
        """下拉框用的音色清单：128 个系统预设 + 各自定义音色库的全部预设。"""
        return self._catalog_rows()

    def instrument_choice_labels(self):
        """下拉框用的显示文案，与清单键一一对应。"""
        return [label for _key, label in self.instrument_choice_rows()]

    def instrument_key_for_label(self, label):
        """把下拉里选中那行的文案换回清单键；对不上就返回 None。"""
        for key, text in self.instrument_choice_rows():
            if text == label:
                return key
        return None

    def track_instrument_label(self, track):
        """某条轨当前实际在用的音色，写法与音色清单里的一行一致。"""
        if track is None or getattr(track, "kind", "midi") != "midi":
            return ""
        if getattr(track, "sound_source", "system") == "sf2":
            li = int(getattr(track, "sf2_index", 0) or 0)
            bank = int(getattr(track, "bank_msb", 0) or 0)
            program = int(getattr(track, "program", 0) or 0)
            if track.preset_name:
                return synth.catalog_label(li, bank, program, track.preset_name)
            return "库%d · %s" % (li + 1, synth.preset_label(bank, program))
        return "系统预设 · %s" % gm.program_label(track.program)

    def _mirror_instrument_to_clips(self, track):
        """把轨道音色同步到它的片段上，导出的 MIDI 与听到的一致。"""
        for clip in track.clips:
            if isinstance(clip, MidiClip):
                clip.program = track.program
                clip.bank_msb = track.bank_msb
                clip.bank_lsb = track.bank_lsb
                clip.preset_name = track.preset_name

    def _normalize_instrument(self, track):
        """把轨上的音色字段理成一份自洽的设定，不许“预设名”和“编号”互相打架。

        一条轨上同时存着预设名、库序号与编号，改了其中一个很容易留下过期的另一个：
        发声时预设名优先，于是“改了编号却听不出变化”。这里统一收口——系统来源清掉
        全部库信息；自定义来源按名字或编号查出唯一那份预设，把三个字段一起写回。
        """
        if getattr(track, "sound_source", "system") != "sf2":
            track.sound_source = "system"
            track.preset_name = None
            track.bank_msb = 0
            track.bank_lsb = 0
            return "system"
        lib = self._lib_presets.get(int(getattr(track, "sf2_index", 0) or 0)) or []
        if not lib:                     # 预设还没读出来，不动名字，避免误清
            track.bank_lsb = 0
            return "sf2"
        name = getattr(track, "preset_name", None)
        if name:
            for b, p, n in lib:
                if n == name:
                    track.bank_msb = int(b)
                    track.bank_lsb = 0
                    track.program = int(p)
                    return "sf2"
            track.preset_name = None    # 名字在本库里查无此项，不能让它左右发声
        track.bank_lsb = 0
        for b, p, n in lib:
            if (int(b) == int(getattr(track, "bank_msb", 0) or 0)
                    and int(p) == int(getattr(track, "program", 0) or 0)):
                track.preset_name = n
                break
        return "sf2"

    def _instrument_note(self, track):
        """换完音色后需要提醒的原因：自定义库发不出声、鼓轨换音色不生效等。"""
        notes = []
        if getattr(track, "sound_source", "system") == "sf2" and self._backend_note:
            notes.append(self._backend_note)
        try:
            channel = self.project.channel_of(track)
        except Exception:
            channel = None
        if (getattr(track, "sound_source", "system") != "sf2"
                and channel == DRUM_CHANNEL):
            notes.append("系统音源第 10 通道固定为打击乐组，换音色不会改变发声；"
                         "要换鼓组请改用自定义音色库")
        return "；".join(notes)

    def _warn_instrument_once(self, note):
        """同样的提醒只弹一次窗，免得每次换音色都打断操作。"""
        if not note:
            return
        try:
            if note in self._warned_notes:
                return
            self._warned_notes.add(note)
        except Exception:
            pass
        try:
            messagebox.showwarning("音色可能听不出变化", note)
        except Exception:
            pass

    def _announce_instrument(self, track, prefix="已改音色"):
        """换完音色统一报一遍结果，并把“为什么可能听不出变化”一起说清楚。"""
        note = self._instrument_note(track)
        text = "%s：%s → %s" % (prefix, track.name,
                                self.track_instrument_label(track))
        if note:
            text += "（%s）" % note
            self._warn_instrument_once(note)
        self.on_project_changed(text)

    def set_track_instrument(self, index, key):
        """把音色清单里的一项写到某条轨上并立即生效（卷帘下拉与音色清单共用）。"""
        index = int(index)
        if not (0 <= index < len(self.project.tracks)):
            return False
        track = self.project.tracks[index]
        if track.kind != "midi":
            self._set_status("音频轨不换音色")
            return False
        key = key or ""
        self._push_undo()
        self._apply_instrument(track, key)
        self._normalize_instrument(track)
        self._mirror_instrument_to_clips(track)
        self._swap_backend()
        self._announce_instrument(track)
        return True

    def _catalog_rows(self):
        """返回 [(键, 显示文案), ...]：系统预设 128 个 + 各自定义音色库的预设。"""
        if not self._lib_presets:
            self._load_presets(silent=True)
        rows = []
        for i in range(128):
            rows.append(("gm:%d" % i, "系统预设 · %s" % gm.program_label(i)))
        for li in sorted(self._lib_presets.keys()):
            for b, p, n in (self._lib_presets.get(li) or []):
                rows.append(("sf2:%d:%d:%d" % (li, int(b), int(p)),
                             synth.catalog_label(li, int(b), int(p), n)))
        return rows

    def _apply_instrument(self, track, key):
        """把清单里的一项写到轨上：系统预设改 GM 编号，自定义库改库序号与预设。"""
        if key.startswith("gm:"):
            track.sound_source = "system"
            track.program = int(clamp(int(key.split(":")[1]), 0, 127))
            track.preset_name = None
            track.bank_msb = 0
            track.bank_lsb = 0
            return
        parts = key.split(":")
        li, bank, program = int(parts[1]), int(parts[2]), int(parts[3])
        track.sound_source = "sf2"
        track.sf2_index = li
        track.bank_msb = bank
        track.bank_lsb = 0
        track.program = program
        track.preset_name = None
        for b, p, n in (self._lib_presets.get(li) or []):
            if int(b) == bank and int(p) == program:
                track.preset_name = n
                break
        return

    def show_instrument_catalog(self, track_index=None):
        rows = self._catalog_rows()
        dialog = self._make_dialog("音色清单：系统预设 + 自定义音色库", "580x300")
        extra = ("，自定义音色库 %d 个" % len(self.project.soundfonts)
                 if self.project.soundfonts else "（还没有追加自定义音色库）")
        ttk.Label(dialog.work, text="共 %d 项（系统预设 128 个%s）"
                  % (len(rows), extra)).pack(anchor="w", padx=8, pady=6)
        var = tk.StringVar(value=rows[0][1] if rows else "")
        ttk.Combobox(dialog.work, textvariable=var,
                     values=[label for _k, label in rows],
                     width=62, state="readonly").pack(anchor="w", padx=8)
        scope = tk.StringVar(value="cur")
        line = ttk.Frame(dialog.work)
        line.pack(anchor="w", padx=8, pady=6)
        ttk.Radiobutton(line, text="只改当前轨", value="cur",
                        variable=scope).pack(side="left")
        ttk.Radiobutton(line, text="全部 MIDI 轨", value="all",
                        variable=scope).pack(side="left", padx=8)

        def apply():
            chosen = None
            for key, label in rows:
                if label == var.get():
                    chosen = key
                    break
            if chosen is None:
                dialog.destroy()
                return
            if scope.get() == "all":
                targets = [i for i, t in enumerate(self.project.tracks)
                           if t.kind == "midi"]
                if not targets:
                    self._set_status("工程里没有 MIDI 轨")
                    dialog.destroy()
                    return
            else:
                cur = (self.current_track_index() if track_index is None
                       else int(track_index))
                if cur < 0 or self.project.tracks[cur].kind != "midi":
                    self._set_status("请先选中一条 MIDI 轨")
                    dialog.destroy()
                    return
                targets = [cur]
            self._push_undo()
            for i in targets:
                self._apply_instrument(self.project.tracks[i], chosen)
                self._normalize_instrument(self.project.tracks[i])
                self._mirror_instrument_to_clips(self.project.tracks[i])
            self._swap_backend()
            note = self._instrument_note(self.project.tracks[targets[0]])
            text = "已为 %d 条轨设置音色：%s" % (len(targets), var.get())
            if note:
                text += "（%s）" % note
                self._warn_instrument_once(note)
            self.on_project_changed(text)
            dialog.destroy()

        self._finish_dialog(dialog, apply)

    def use_system_preset(self):
        index = self.current_track_index()
        if index < 0 or self.project.tracks[index].kind != "midi":
            self._set_status("请先选中一条 MIDI 轨")
            return
        self._push_undo()
        track = self.project.tracks[index]
        track.sound_source = "system"
        track.preset_name = None
        track.bank_msb = 0
        track.bank_lsb = 0
        self._mirror_instrument_to_clips(track)
        self._swap_backend()
        self._announce_instrument(track, prefix="本轨已改用系统预设音色")

    def remove_sf2_dialog(self):
        fonts = self.project.soundfonts
        if not fonts:
            self._set_status("还没有追加过自定义音色库")
            return
        dialog = self._make_dialog("移除音色库", "500x150")
        labels = ["%d. %s" % (i + 1, os.path.basename(str(it.get("path") or "")))
                  for i, it in enumerate(fonts)]
        var = tk.StringVar(value=labels[0])
        ttk.Label(dialog.work, text="移除后系统预设音色照旧可用").pack(anchor="w", padx=8, pady=6)
        ttk.Combobox(dialog.work, textvariable=var, values=labels, width=54,
                     state="readonly").pack(anchor="w", padx=8)

        def apply():
            try:
                picked = labels.index(var.get())
            except ValueError:
                dialog.destroy()
                return
            name = os.path.basename(str(fonts[picked].get("path") or ""))
            self._push_undo()
            self.project.remove_soundfont(picked)
            # 轨上的库序号跟着前移；指向被移除库的轨退回系统预设
            for track in self.project.midi_tracks():
                idx = int(getattr(track, "sf2_index", 0) or 0)
                if idx == picked:
                    track.sound_source = "system"
                    track.sf2_index = 0
                    track.preset_name = None
                elif idx > picked:
                    track.sf2_index = idx - 1
            self._load_presets(silent=True)
            self._swap_backend()
            self.on_project_changed("已移除音色库：%s（系统预设不受影响）" % name)
            dialog.destroy()

        self._finish_dialog(dialog, apply)

    def show_sf2_status(self):
        ok, msg = synth.engine_status()
        text = "发声组件：%s\n%s" % ("可用" if ok else "不可用", msg)
        text += "\n\n系统预设音色：General MIDI 128 种（始终可用）"
        fonts = self.project.soundfonts
        if fonts:
            self._load_presets(silent=True)
            text += "\n\n自定义音色库 %d 个：" % len(fonts)
            for i, item in enumerate(fonts):
                path = str(item.get("path") or "")
                n = len(self._lib_presets.get(i) or [])
                ok_file = "存在" if os.path.isfile(path) else "文件已不在"
                text += "\n  %d. %s（%s，%d 个预设，默认 %s）" % (
                    i + 1, os.path.basename(path), ok_file, n,
                    item.get("name") or "未指定")
        else:
            text += "\n\n还没有追加自定义音色库（菜单：音色库 → 追加 SF2 音色库…）"
        backend = getattr(self.transport, "backend", None)
        if hasattr(backend, "describe"):
            try:
                text += "\n\n当前发声：%s" % backend.describe()
            except Exception:
                pass
        mp3_ok, mp3_how = audio_io.mp3_available()
        text += "\nMP3 编码器：%s" % ("可用（%s）" % mp3_how if mp3_ok else mp3_how)
        messagebox.showinfo("音色库状态", text)

    # ------------------------------------------------------------ 弹奏录入
    # 从指定位置直接弹奏录入：定好音轨与起点，弹键盘就落到那儿。

    def _live_midi_tracks(self):
        return [i for i, tr in enumerate(self.project.tracks) if tr.kind == "midi"]

    def _live_device_names(self):
        names, _note = recording.list_midi_inputs()
        return list(names or [])

    def live_record_dialog(self):
        """弹奏录入：选音轨、定起点；正在录入时再按一次就是收工落地。"""
        if self._live is not None:
            self.stop_live_record()
            return None
        midi_tracks = self._live_midi_tracks()
        if not midi_tracks:
            messagebox.showinfo("没有乐器轨",
                                "弹奏录入只对 MIDI 乐器轨有效，请先新增一条乐器轨。")
            return None
        dlg = self._make_dialog("弹奏录入（从指定位置起录）", "700x620")
        dlg.track_ids = midi_tracks
        work = dlg.work

        r0 = ttk.Frame(work)
        r0.pack(fill="x", padx=12, pady=(10, 4))
        ttk.Label(r0, text="录入到哪条乐器轨", width=17, anchor="w").pack(side="left")
        dlg.track_var = tk.StringVar(value="")
        names = ["%d. %s" % (i + 1, self.project.tracks[i].name) for i in midi_tracks]
        dlg.track_combo = ttk.Combobox(r0, textvariable=dlg.track_var, width=30,
                                       state="readonly", values=names)
        dlg.track_combo.pack(side="left")
        cur = self.current_track_index()
        try:
            dlg.track_combo.current(midi_tracks.index(cur) if cur in midi_tracks else 0)
        except Exception:
            pass

        r1 = ttk.Frame(work)
        r1.pack(fill="x", padx=12, pady=4)
        ttk.Label(r1, text="MIDI 输入设备", width=17, anchor="w").pack(side="left")
        dlg.device_var = tk.StringVar(value="")
        devs = self._live_device_names()
        dlg.device_combo = ttk.Combobox(r1, textvariable=dlg.device_var, width=30,
                                        values=(devs or ["（默认设备）"]))
        dlg.device_combo.pack(side="left")
        if devs:
            try:
                dlg.device_combo.current(0)
            except Exception:
                pass
        else:
            try:
                dlg.device_combo.set("（默认设备）")
            except Exception:
                pass

        r2 = ttk.Frame(work)
        r2.pack(fill="x", padx=12, pady=4)
        ttk.Label(r2, text="起录位置（秒 / 1:02.5）", width=17, anchor="w").pack(side="left")
        dlg.pos_var = tk.StringVar(value="%.3f" % max(0.0, float(self.transport.position)))
        ttk.Entry(r2, textvariable=dlg.pos_var, width=14).pack(side="left")
        dlg.bar_var = tk.StringVar(value="")
        ttk.Label(r2, text="或第几小节").pack(side="left", padx=(12, 2))
        ttk.Entry(r2, textvariable=dlg.bar_var, width=6).pack(side="left")
        ttk.Label(r2, text="（填了就按小节算）").pack(side="left", padx=(2, 0))

        r3 = ttk.Frame(work)
        r3.pack(fill="x", padx=14, pady=(0, 4))
        ttk.Button(r3, text="用播放头", width=10,
                   command=lambda: dlg.pos_var.set(
                       "%.3f" % max(0.0, float(self.transport.position)))).pack(
            side="left", padx=3)
        ttk.Button(r3, text="用选中片段起点", width=16,
                   command=lambda: self._live_use_clip_start(dlg)).pack(side="left", padx=3)
        ttk.Button(r3, text="回到开头", width=10,
                   command=lambda: dlg.pos_var.set("0.000")).pack(side="left", padx=3)

        r4 = ttk.Frame(work)
        r4.pack(fill="x", padx=12, pady=4)
        ttk.Label(r4, text="预备拍", width=17, anchor="w").pack(side="left")
        dlg.count_var = tk.StringVar(value="关闭")
        ttk.Combobox(r4, textvariable=dlg.count_var, width=8, state="readonly",
                     values=list(LIVE_COUNT_IN)).pack(side="left")
        ttk.Label(r4, text="录完对齐网格").pack(side="left", padx=(16, 2))
        dlg.quant_var = tk.StringVar(value="不量化")
        ttk.Combobox(r4, textvariable=dlg.quant_var, width=8, state="readonly",
                     values=list(LIVE_QUANT)).pack(side="left")

        r5 = ttk.Frame(work)
        r5.pack(fill="x", padx=12, pady=4)
        dlg.backup_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(r5, text="同时播放工程里的已有内容当伴奏（跟着弹）",
                        variable=dlg.backup_var).pack(anchor="w")
        dlg.monitor_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(r5, text="边弹边响（实时监听，需发声组件就绪）",
                        variable=dlg.monitor_var).pack(anchor="w")
        dlg.merge_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(r5, text="并入起点处已有的片段（该段落原有音符先清掉）",
                        variable=dlg.merge_var).pack(anchor="w")

        r6 = ttk.Frame(work)
        r6.pack(fill="x", padx=12, pady=(8, 4))
        dlg.kbd_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(r6, text="用电脑键盘弹奏（QWERTY 当琴键）",
                        variable=dlg.kbd_var).pack(side="left")
        ttk.Label(r6, text="力度").pack(side="left", padx=(16, 2))
        dlg.kbd_vel_var = tk.StringVar(value=str(KBD_VELOCITY_DEFAULT))
        ttk.Entry(r6, textvariable=dlg.kbd_vel_var, width=6).pack(side="left")
        ttk.Label(r6, text="基准音区").pack(side="left", padx=(12, 2))
        dlg.kbd_oct_var = tk.StringVar(value=str(KBD_OCTAVE_DEFAULT))
        ttk.Entry(r6, textvariable=dlg.kbd_oct_var, width=5).pack(side="left")
        ttk.Label(r6, text="（A 键 = 基准音区的 C；录制中 Z 降 / X 升）",
                  foreground="#777777").pack(side="left", padx=(6, 0))

        ttk.Label(work, text=LIVE_HINT, wraplength=660, justify="left",
                  foreground="#555555").pack(anchor="w", padx=12, pady=(8, 0))
        ttk.Label(work, text=KBD_LIVE_HINT, wraplength=660, justify="left",
                  foreground="#555555").pack(anchor="w", padx=12, pady=(4, 0))

        rb = ttk.Frame(work)
        rb.pack(fill="x", padx=12, pady=10)
        ttk.Button(rb, text="取消", width=10, command=dlg.destroy).pack(side="right", padx=6)
        ttk.Button(rb, text="开始弹奏录入", width=14,
                   command=lambda: self.start_live_record(dlg)).pack(side="right", padx=6)
        return dlg

    def _live_use_clip_start(self, dlg):
        _track, clip = self._clip_ref()
        if clip is None:
            self._set_status("先在时间线里选中一个片段，才能取它的起点")
            return
        dlg.pos_var.set("%.3f" % max(0.0, float(clip.start)))

    def _read_live_config(self, dlg):
        """把对话框里的内容读成一份配置；填得不对就提示并返回 None。"""
        ids = list(getattr(dlg, "track_ids", []) or [])
        if not ids:
            return None
        pos = dlg.track_combo.current()
        if not isinstance(pos, int) or not (0 <= pos < len(ids)):
            pos = 0
        index = ids[pos]
        at = None
        bar_text = (dlg.bar_var.get() or "").strip()
        if bar_text:
            bar = None
            try:
                bar = int(float(bar_text))
            except ValueError:
                bar = None
            if bar is None or bar < 1:
                messagebox.showinfo("小节号不对", "“第几小节”要从 1 起，填整数。")
                return None
            at = (bar - 1) * self.project.bar_seconds()
        else:
            at = parse_timecode(dlg.pos_var.get())
            if at is None:
                messagebox.showinfo("位置看不懂",
                                    "起录位置可以写 12.5、1:02.5 或 1:02:03.5。")
                return None
        label = (dlg.count_var.get() or "关闭").strip()
        beats_per_bar = self.project.beats_per_bar()
        count_in = 0
        if label == "1 小节":
            count_in = beats_per_bar
        elif label.endswith("拍"):
            try:
                count_in = int(label.replace("拍", "").strip())
            except ValueError:
                count_in = 0
        quant = (dlg.quant_var.get() or "不量化").strip()
        if quant not in GRID_DIVISIONS:
            quant = "不量化"
        device = (dlg.device_var.get() or "").strip()
        if device in ("（默认设备）", "默认设备"):
            device = ""
        kbd, kbd_vel, kbd_oct = self._read_kbd_config(dlg)
        if kbd is None:
            return None
        return {
            "track": int(index),
            "at": float(at),
            "count_in": max(0, int(count_in)),
            "quant": quant,
            "device": device,
            "backup": bool(dlg.backup_var.get()),
            "monitor": bool(dlg.monitor_var.get()),
            "merge": bool(dlg.merge_var.get()),
            "kbd": bool(kbd),
            "kbd_velocity": int(kbd_vel),
            "kbd_octave": int(kbd_oct),
        }

    def _read_kbd_config(self, dlg):
        """读电脑键盘弹奏的三项设置；填得不对就提示并返回 (None, 0, 0)。"""
        kbd = True
        var = getattr(dlg, "kbd_var", None)
        if var is not None:
            try:
                kbd = bool(var.get())
            except Exception:
                kbd = True
        velocity = KBD_VELOCITY_DEFAULT
        octave = KBD_OCTAVE_DEFAULT
        if not kbd:
            return False, velocity, octave
        raw = ""
        vv = getattr(dlg, "kbd_vel_var", None)
        if vv is not None:
            try:
                raw = (vv.get() or "").strip()
            except Exception:
                raw = ""
        if raw:
            vel = None
            try:
                vel = int(float(raw))
            except ValueError:
                vel = None
            if vel is None or not (1 <= vel <= 127):
                messagebox.showinfo("力度不对", "电脑键盘力度要填 1 ~ 127 的整数。")
                return None, velocity, octave
            velocity = vel
        raw = ""
        oo = getattr(dlg, "kbd_oct_var", None)
        if oo is not None:
            try:
                raw = (oo.get() or "").strip()
            except Exception:
                raw = ""
        if raw:
            octv = None
            try:
                octv = int(float(raw))
            except ValueError:
                octv = None
            if octv is None or not (KBD_OCTAVE_MIN <= octv <= KBD_OCTAVE_MAX):
                messagebox.showinfo("基准音区不对",
                                    "电脑键盘基准音区要填 %d ~ %d 的整数。"
                                    % (KBD_OCTAVE_MIN, KBD_OCTAVE_MAX))
                return None, velocity, octave
            octave = octv
        return True, velocity, octave

    def start_live_record(self, dlg):
        """开始弹奏录入：校验 → 定位播放头 → （可选预备拍）→ 开录。"""
        cfg = self._read_live_config(dlg)
        if cfg is None:
            return None
        use_kbd = bool(cfg.get("kbd"))
        try:
            midi_ok, midi_msg = recording.midi_input_ready()
        except Exception as exc:
            midi_ok, midi_msg = False, "检查失败：%s" % exc
        if not use_kbd and not midi_ok:
            messagebox.showwarning(
                "MIDI 输入不可用",
                "%s\n（也可以勾上“用电脑键盘弹奏”，不接 MIDI 硬件照样能录。）" % midi_msg)
            self._set_status("弹奏录入没法开始：%s" % midi_msg)
            return None
        cfg["midi_ok"] = bool(midi_ok)
        cfg["open_port"] = bool(midi_ok and (bool(cfg.get("device")) or not use_kbd))
        try:
            dlg.destroy()
        except Exception:
            pass
        self.set_playhead(cfg["at"])
        if cfg["count_in"] > 0:
            self._live_count_in(cfg)
        else:
            self._live_begin(cfg)
        return cfg

    def _live_count_in(self, cfg):
        beat = self.project.seconds_per_beat()

        def step(left):
            if left <= 0:
                self._live_job = None
                self._live_begin(cfg)
                return
            self._set_status("预备拍…还剩 %d 拍（%s 起录）"
                             % (left, format_timecode(cfg["at"])))
            self._live_job = self.after(max(50, int(beat * 1000)),
                                        lambda: step(left - 1))
        step(int(cfg["count_in"]))

    def _make_live_recorder(self, cfg, channel):
        """建一个录音器；监听发声通过 on_message 回调挂上去。"""
        hook = None
        if cfg.get("monitor"):
            hook = lambda msg: self._live_input(msg, channel)  # noqa: E731
        return recording.MidiRecorder(device=cfg.get("device") or None,
                                      channel=None, clock=time.perf_counter,
                                      on_message=hook)

    def _live_begin(self, cfg):
        """真正打开输入端口开始录音（预备拍走完或没勾预备拍时调用）。"""
        index = int(cfg.get("track", -1))
        if not (0 <= index < len(self.project.tracks)):
            self._set_status("目标音轨不在了，弹奏录入没开始")
            return None
        track = self.project.tracks[index]
        try:
            channel = int(self.project.channel_map().get(index, 0))
        except Exception:
            channel = 0
        rec = self._make_live_recorder(cfg, channel)
        opened = False
        if cfg.get("open_port"):
            try:
                rec.start(open_port=True)
                opened = True
            except Exception as exc:
                if not cfg.get("kbd"):
                    messagebox.showerror("无法开始弹奏录入", str(exc))
                    self._set_status("弹奏录入启动失败：%s" % exc)
                    return None
        if not opened:
            try:
                rec.start(open_port=False)
            except Exception as exc:
                messagebox.showerror("无法开始弹奏录入", str(exc))
                self._set_status("弹奏录入启动失败：%s" % exc)
                return None
        live = dict(cfg)
        live["recorder"] = rec
        live["channel"] = channel
        live["track_name"] = track.name
        live["monitor_ready"] = False
        live["kbd"] = bool(cfg.get("kbd"))
        octv = cfg.get("kbd_octave")
        live["kbd_octave"] = int(octv if octv is not None else KBD_OCTAVE_DEFAULT)
        live["kbd_velocity"] = int(cfg.get("kbd_velocity") or KBD_VELOCITY_DEFAULT)
        live["kbd_hits"] = 0
        live["ime_saved"] = None
        self._kbd_down = {}
        if live.get("kbd"):
            # 键盘得真的送到本窗口，才谈得上弹琴；再开一层底层物理键捕获兜底
            self._kbd_grab_keyboard(live)
            self._kbd_poll_start(live)
        if cfg.get("monitor"):
            # 发声后端在主线程里先打开，键盘消息线程里只管送音
            backend = getattr(self.transport, "backend", None)
            if backend is not None:
                try:
                    if not getattr(backend, "opened", False):
                        backend.open()
                    live["monitor_ready"] = bool(getattr(backend, "opened", False))
                except Exception:
                    live["monitor_ready"] = False
        if cfg.get("backup"):
            live["saved_speed"] = float(self.speed)
            self.speed = 1.0
            try:
                self.sync_speed_entry()
            except Exception:
                pass
            self._rebuild_events()
            try:
                self.transport.play(start=cfg["at"], speed=1.0,
                                    end_time=float(self.project.duration))
            except Exception:
                pass
            self._update_transport_buttons()
        self._live = live
        try:
            self.live_btn.configure(text="■ 结束弹奏录入")
        except Exception:
            pass
        if live.get("kbd"):
            try:
                key_name = gm.pitch_to_name((live["kbd_octave"] + 1) * 12)
            except Exception:
                key_name = "C%d" % live["kbd_octave"]
            how = ("电脑键盘弹奏：白键 %s、黑键 %s，Z / X 换音区（现在 A 键 = %s）"
                   % (recording.KBD_WHITE_KEYS, recording.KBD_BLACK_KEYS, key_name))
        else:
            how = "接上的 MIDI 键盘弹就行"
        self._set_status("弹奏录入中…从 %s 起落到「%s」；%s；再按 Ctrl+Shift+R 结束"
                         "（按键没反应就先点一下本窗口，并把输入法切到英文）"
                         % (format_timecode(cfg["at"]), track.name, how))
        return live

    def _live_input(self, msg, channel):
        """把键盘上弹的音实时送进发声后端（边弹边响）。"""
        live = self._live
        if live is None or not live.get("monitor"):
            return
        tp = getattr(msg, "type", "")
        if tp not in ("note_on", "note_off"):
            return
        backend = getattr(self.transport, "backend", None)
        if backend is None or not getattr(backend, "opened", False):
            return
        pitch = int(getattr(msg, "note", 0))
        vel = int(getattr(msg, "velocity", 0))
        try:
            if tp == "note_on" and vel > 0:
                backend.note_on(int(channel), pitch, max(1, vel))
            else:
                backend.note_off(int(channel), pitch)
        except Exception:
            pass

    # -------------------------------------------------------- 电脑键盘弹奏
    # 把 QWERTY 键盘当琴键：不接 MIDI 硬件也能直接弹奏录入。

    def _kbd_hwnd(self):
        """取本窗口真正的顶层句柄（Windows 上要拿它跟输入法打交道）。"""
        try:
            import ctypes
            windll = getattr(ctypes, "windll", None)
            if windll is None:
                return 0
            wid = int(self.winfo_id())
            user32 = windll.user32
            user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            user32.GetAncestor.restype = ctypes.c_void_p
            root = user32.GetAncestor(ctypes.c_void_p(wid), 2)   # GA_ROOT = 2
            return int(root) if root else wid
        except Exception:
            return 0

    def _kbd_ime_off(self):
        """临时断开本窗口的输入法关联，返回原来的输入法上下文句柄（拿不到就 None）。

        中文输入法开着的时候，A S D F 这些字母会被输入法拿去拼字，程序根本
        收不到这些按键；断开关联后，键盘消息才会原样送到窗口。
        """
        try:
            import ctypes
            windll = getattr(ctypes, "windll", None)
            if windll is None:
                return None
            hwnd = self._kbd_hwnd()
            if not hwnd:
                return None
            imm32 = windll.imm32
            imm32.ImmAssociateContext.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            imm32.ImmAssociateContext.restype = ctypes.c_void_p
            old = imm32.ImmAssociateContext(ctypes.c_void_p(hwnd), None)
            return int(old) if old else 0
        except Exception:
            return None

    def _kbd_ime_on(self, live):
        """把输入法关联恢复回去（录入结束、退出程序时都靠它）。"""
        saved = None
        if isinstance(live, dict):
            saved = live.get("ime_saved")
        else:
            saved = live
        if not saved:
            return None
        try:
            import ctypes
            hwnd = self._kbd_hwnd()
            if not hwnd:
                return None
            imm32 = ctypes.windll.imm32
            imm32.ImmAssociateContext.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            imm32.ImmAssociateContext.restype = ctypes.c_void_p
            imm32.ImmAssociateContext(ctypes.c_void_p(hwnd), ctypes.c_void_p(int(saved)))
        except Exception:
            pass
        return None

    def _kbd_grab_keyboard(self, live):
        """录入开始：把键盘焦点抓回本窗口，并临时断开输入法。

        少了这一步，焦点落在输入框或别的窗口上、或者中文输入法开着时，
        键盘上的按键根本送不到这里，表现出来的就是“钢琴模式没反应”。
        """
        try:
            # 短暂置顶再抢焦点：Windows 对前台窗口有限制，只抢一次偶尔拉不回来
            self.attributes("-topmost", True)
            self.lift()
            self.deiconify()
            self.focus_force()
            self.after(150, lambda: self._kbd_topmost_off())
        except Exception:
            pass
        try:
            widget = self.focus_get()
        except Exception:
            widget = None
        if widget is not None and self._kbd_text_widget(widget):
            # 焦点还在输入框里的话再抢一次，免得按键被当成打字
            try:
                self.focus_force()
            except Exception:
                pass
        try:
            live["ime_saved"] = self._kbd_ime_off()
        except Exception:
            live["ime_saved"] = None
        self._kbd_watch_start(live)
        return live.get("ime_saved")

    def _kbd_topmost_off(self):
        try:
            self.attributes("-topmost", False)
        except Exception:
            pass

    def _kbd_watch_start(self, live):
        self._kbd_watch_stop()
        self._kbd_watch_rounds = 0
        self._kbd_watch_after(live, 1500)

    def _kbd_watch_stop(self):
        job = getattr(self, "_kbd_watch_job", None)
        if job is not None:
            try:
                self.after_cancel(job)
            except Exception:
                pass
        self._kbd_watch_job = None

    def _kbd_watch_after(self, live, delay):
        try:
            self._kbd_watch_job = self.after(int(delay), lambda: self._kbd_watch(live))
        except Exception:
            self._kbd_watch_job = None

    def _kbd_watch(self, live):
        """起录后盯着点：焦点丢了就拉回来；老收不到按键就把原因说清楚。"""
        self._kbd_watch_job = None
        if self._live is not live or not live.get("kbd"):
            return None
        self._kbd_watch_rounds = int(getattr(self, "_kbd_watch_rounds", 0)) + 1
        if int(live.get("kbd_hits") or 0) > 0:
            return None
        try:
            if self.focus_get() is None:
                self.focus_force()
        except Exception:
            pass
        if self._kbd_watch_rounds >= 3:
            self._set_status("电脑键盘一直没收到按键：点一下本窗口让它拿到键盘焦点，"
                             "并把输入法切到英文（Ctrl+Space）；"
                             "也可以开「走带 → 电脑键盘自检…」（Ctrl+Shift+K）边按边看")
            return None
        self._kbd_watch_after(live, 1200)
        return None

    def _kbd_text_widget(self, widget):
        """焦点落在输入框里时，键盘该用来打字，不算弹琴。"""
        if widget is None:
            return False
        try:
            names = [c.__name__ for c in type(widget).__mro__]
        except Exception:
            names = []
        return any(n in ("Entry", "Text", "Combobox", "Spinbox") for n in names)

    def _kbd_keysym(self, event):
        return (getattr(event, "keysym", "") or "").strip().lower()

    def _kbd_key_press(self, event):
        if self._kbd_ctx() is None:
            return None
        if self._kbd_text_widget(getattr(event, "widget", None)):
            return None
        try:
            state = int(getattr(event, "state", 0) or 0)
        except Exception:
            state = 0
        if state & 0x0004 or state & 0x0008:
            return None          # 带着 Ctrl / Alt 的是快捷键，不当琴键
        return self._kbd_apply_press(self._kbd_keysym(event), "键盘事件")

    def _kbd_key_release(self, event):
        if self._kbd_ctx() is None:
            return None
        return self._kbd_apply_release(self._kbd_keysym(event))

    def _kbd_emit(self, live, kind, note, velocity=0):
        """键盘上的一下送进录音器；边弹边响也走同一条路。"""
        rec = live.get("recorder")
        if rec is None:
            return None
        msg = recording.KeyMessage(kind, note, velocity, live.get("channel", 0))
        try:
            rec.feed_message(msg)
        except Exception:
            pass
        return msg

    def _kbd_shift_octave(self, delta):
        live = self._live
        if live is None:
            return None
        cur = live.get("kbd_octave")
        octave = int(cur if cur is not None else KBD_OCTAVE_DEFAULT)
        new = octave + int(delta)
        if new < KBD_OCTAVE_MIN or new > KBD_OCTAVE_MAX:
            self._set_status("电脑键盘音区到边了（%d ~ %d）"
                             % (KBD_OCTAVE_MIN, KBD_OCTAVE_MAX))
            return None
        self._kbd_release_all(live)
        live["kbd_octave"] = new
        try:
            name = gm.pitch_to_name((new + 1) * 12)
        except Exception:
            name = "C%d" % new
        self._set_status("电脑键盘音区：A 键 = %s（Z 降 / X 升）" % name)
        return new

    def _kbd_release_all(self, live=None):
        """把还按着的琴键全部放开（切音区、结束录入、关窗时都靠它）。"""
        live = live if live is not None else self._live
        if live is not None and live.get("kbd"):
            for note in list(self._kbd_down.values()):
                self._kbd_emit(live, "note_off", note, 0)
        self._kbd_down = {}

    # 电脑键盘弹奏：不管按键从哪条路来（Tk 键盘事件 / Windows 底层物理键），
    # 都汇到 _kbd_apply_press / _kbd_apply_release 里；按下的键表 _kbd_down 负责
    # 去重，两条路同时来一下也只会发一次音。

    def _kbd_focus_widget(self):
        try:
            return self.focus_get()
        except Exception:
            return None

    def _kbd_ctx(self):
        """现在该由谁接管电脑键盘：录入上下文优先，其次是自检上下文。"""
        live = self._live
        if live is not None and live.get("kbd"):
            return live
        return self._kbd_probe

    def _kbd_apply_press(self, key, src=""):
        ctx = self._kbd_ctx()
        if ctx is None or not key:
            return None
        if self._kbd_text_widget(self._kbd_focus_widget()):
            return None          # 焦点在输入框里，键盘该用来打字
        if key in self._kbd_down:
            return "break"       # 按住不放的重复按键，忽略
        is_probe = ctx is self._kbd_probe
        if key == recording.KBD_OCTAVE_DOWN:
            self._kbd_hit(ctx, key, src)
            if not is_probe:
                self._kbd_shift_octave(-1)
            return "break"
        if key == recording.KBD_OCTAVE_UP:
            self._kbd_hit(ctx, key, src)
            if not is_probe:
                self._kbd_shift_octave(1)
            return "break"
        note = recording.kbd_note(key, ctx.get("kbd_octave"))
        if note is None:
            return "break"       # 不是琴键也吞掉，免得顺手触发别的快捷键
        self._kbd_down[key] = note
        self._kbd_hit(ctx, key, src, note)
        if not is_probe:
            self._kbd_emit(ctx, "note_on", note,
                           int(ctx.get("kbd_velocity") or KBD_VELOCITY_DEFAULT))
        return "break"

    def _kbd_apply_release(self, key):
        ctx = self._kbd_ctx()
        note = self._kbd_down.pop(key, None)
        if note is None:
            return None
        if ctx is not None and ctx is not self._kbd_probe:
            self._kbd_emit(ctx, "note_off", note, 0)
        return "break"

    def _kbd_hit(self, ctx, key, src="", note=None):
        """记一下收到哪一下按键；自检面板和“有没有接管”的状态提示都靠它。"""
        if ctx is None:
            return None
        hits = int(ctx.get("kbd_hits") or 0) + 1
        ctx["kbd_hits"] = hits
        ctx["kbd_last"] = str(key)
        ctx["kbd_src"] = str(src or "")
        ctx["kbd_last_note"] = note
        if ctx is self._kbd_probe:
            self._kbd_probe_refresh()
            return hits
        if hits == 1:
            self._set_status(
                "电脑键盘已接管（%s）：正在从 %s 起录入到「%s」…（再按 Ctrl+Shift+R 结束）"
                % (src or "键盘事件", format_timecode(ctx.get("at", 0.0)),
                   ctx.get("track_name", "")))
        return hits

    # ---- Windows 底层物理按键：绕开输入法与窗口焦点 ----

    def _kbd_user32(self):
        """拿 Windows 的 user32；拿不到就是非 Windows，退回键盘事件那条路。"""
        try:
            import ctypes
            windll = getattr(ctypes, "windll", None)
            if windll is None:
                return None
            return windll.user32
        except Exception:
            return None

    def _kbd_poll_available(self):
        """能不能直接读物理按键状态（Windows 上可以）。"""
        user32 = self._kbd_user32()
        return user32 is not None and hasattr(user32, "GetAsyncKeyState")

    def _kbd_poll_start(self, ctx):
        self._kbd_poll_stop()
        if ctx is None or not self._kbd_poll_available():
            return None
        self._kbd_phys = {}
        self._kbd_poll_job = self.after(KBD_POLL_MS, lambda: self._kbd_poll_tick())
        return True

    def _kbd_poll_stop(self):
        job = self._kbd_poll_job
        if job is not None:
            try:
                self.after_cancel(job)
            except Exception:
                pass
        self._kbd_poll_job = None
        self._kbd_phys = {}
        return None

    def _kbd_poll_tick(self):
        """每 20 毫秒问一次系统：哪些琴键现在是按下的。"""
        self._kbd_poll_job = None
        ctx = self._kbd_ctx()
        if ctx is None:
            return None
        user32 = self._kbd_user32()
        if user32 is None:
            return None
        mod = False
        for vk in (KBD_VK_CONTROL, KBD_VK_MENU, KBD_VK_LWIN, KBD_VK_RWIN):
            try:
                if int(user32.GetAsyncKeyState(vk)) & 0x8000:
                    mod = True
                    break
            except Exception:
                pass
        for key in sorted(KBD_VK_MAP):
            try:
                down = bool(int(user32.GetAsyncKeyState(KBD_VK_MAP[key])) & 0x8000)
            except Exception:
                continue
            was = bool(self._kbd_phys.get(key))
            if down and not was:
                if not mod:
                    self._kbd_apply_press(key, "底层物理键盘")
            elif was and not down:
                self._kbd_apply_release(key)
            self._kbd_phys[key] = down
        self._kbd_poll_job = self.after(KBD_POLL_MS, lambda: self._kbd_poll_tick())
        return None

    # ---- 电脑键盘自检：先看看按键到底能不能进到程序里 ----

    def kbd_probe_dialog(self):
        """电脑键盘自检面板：按几下键，看看程序收不收得到。"""
        if self._kbd_probe_win is not None:
            try:
                self._kbd_probe_win.lift()
            except Exception:
                pass
            return self._kbd_probe_win
        dlg = self._make_dialog("电脑键盘自检", "640x460")
        self._kbd_probe_win = dlg
        work = dlg.work
        ttk.Label(work, anchor="w", text="按下 A S D F… 或 Z / X，看看本程序收不收得到这些按键。"
                  ).pack(fill="x", padx=12, pady=(12, 4))
        ttk.Label(work, anchor="w", justify="left", wraplength=600,
                  text="一下都没收到就是按键压根没送进程序：多半是输入法拦着，"
                       "或窗口没拿到键盘焦点。点“开始自检”后按几下 A S D F 试试；"
                       "Windows 上程序还会直接读物理按键兜底。"
                  ).pack(fill="x", padx=12, pady=(0, 8))
        dlg.probe_var = tk.StringVar(value="（还没开始自检）")
        ttk.Label(work, textvariable=dlg.probe_var, anchor="w", justify="left",
                  wraplength=600).pack(fill="x", padx=12, pady=6)
        dlg.line_var = tk.StringVar(value="")
        ttk.Label(work, textvariable=dlg.line_var, anchor="w", justify="left",
                  wraplength=600).pack(fill="x", padx=12, pady=6)
        row = ttk.Frame(work)
        row.pack(fill="x", padx=12, pady=12)
        ttk.Button(row, text="开始自检", width=12,
                   command=lambda: self._kbd_probe_start(dlg)).pack(side="left", padx=4)
        ttk.Button(row, text="停止并给结论", width=14,
                   command=self._kbd_probe_stop).pack(side="left", padx=4)
        ttk.Button(row, text="关闭", width=8,
                   command=lambda: self._kbd_probe_close(dlg)).pack(side="right", padx=4)
        try:
            dlg.protocol("WM_DELETE_WINDOW", lambda: self._kbd_probe_close(dlg))
        except Exception:
            pass
        return dlg

    def _kbd_probe_start(self, dlg=None):
        self._kbd_probe_stop()
        if dlg is None:
            dlg = self._kbd_probe_win
        self._kbd_down = {}
        ctx = {
            "kbd": True, "kbd_octave": KBD_OCTAVE_DEFAULT,
            "kbd_velocity": KBD_VELOCITY_DEFAULT, "kbd_hits": 0,
            "kbd_last": "", "kbd_src": "", "kbd_last_note": None,
            "ime_saved": None, "dlg": dlg, "at": 0.0, "track_name": "（自检）",
        }
        self._kbd_probe = ctx
        self._kbd_poll_start(ctx)
        if dlg is not None:
            try:
                dlg.lift()
                dlg.focus_force()
            except Exception:
                pass
        try:
            ctx["ime_saved"] = self._kbd_ime_off()
        except Exception:
            ctx["ime_saved"] = None
        self._kbd_probe_refresh()
        return ctx

    def _kbd_probe_refresh(self):
        dlg = self._kbd_probe_win
        ctx = self._kbd_probe
        if dlg is None or ctx is None:
            return None
        hits = int(ctx.get("kbd_hits") or 0)
        key = str(ctx.get("kbd_last") or "")
        note = ctx.get("kbd_last_note")
        name = ""
        if note is not None:
            try:
                name = gm.pitch_to_name(int(note))
            except Exception:
                name = ""
        src = str(ctx.get("kbd_src") or "")
        if hits <= 0:
            probe_text = "已收到 0 下按键：还没收到任何按键。"
            line_text = ("先点一下本程序窗口拿到键盘焦点，再把输入法切成英文（Ctrl+Space），"
                         "然后按 A S D F。")
        else:
            probe_text = "已收到 %d 下按键；最近一下 %s%s（来源：%s）" % (
                hits, key.upper(), (" = %s" % name) if name else "", src or "未知")
            line_text = "键盘已经通到程序里了，可以去试“弹奏录入”。"
        try:
            dlg.probe_var.set(probe_text)
            dlg.line_var.set(line_text)
        except Exception:
            pass
        return hits

    def _kbd_probe_stop(self, *a):
        ctx = self._kbd_probe
        self._kbd_probe = None
        self._kbd_poll_stop()
        self._kbd_down = {}
        if ctx is not None:
            try:
                self._kbd_ime_on(ctx)
            except Exception:
                pass
        dlg = self._kbd_probe_win
        if dlg is not None and ctx is not None:
            hits = int(ctx.get("kbd_hits") or 0)
            try:
                if hits <= 0:
                    dlg.probe_var.set("自检结束：一下都没收到。")
                    dlg.line_var.set("按键没有进到程序里，先试这两条：点一下本程序窗口；"
                                     "按 Ctrl+Space 把输入法切成英文。")
                else:
                    dlg.probe_var.set("自检结束：共收到 %d 下按键。" % hits)
                    dlg.line_var.set("键盘已经通到程序里了，可以去试“弹奏录入”。")
            except Exception:
                pass
        return None

    def _kbd_probe_close(self, dlg=None):
        self._kbd_probe_stop()
        if dlg is None:
            dlg = self._kbd_probe_win
        self._kbd_probe_win = None
        try:
            dlg.destroy()
        except Exception:
            pass
        return None

    def stop_live_record(self):
        """结束弹奏录入：收链条、把这一遍弹的音符落到目标音轨上。"""
        live = self._live
        if live is None:
            self._set_status("现在没有在弹奏录入")
            return None
        if live.get("kbd"):
            # 收工前把还按着的琴键都放开，别留长音
            self._kbd_release_all(live)
            self._kbd_watch_stop()
            self._kbd_poll_stop()
            self._kbd_ime_on(live)
        self._live = None
        if self._live_job is not None:
            try:
                self.after_cancel(self._live_job)
            except Exception:
                pass
            self._live_job = None
        try:
            self.live_btn.configure(text="🎹 弹奏录入")
        except Exception:
            pass
        notes = []
        rec = live.get("recorder")
        if rec is not None:
            try:
                got = rec.stop()
                notes = got[0] if isinstance(got, tuple) else got
            except Exception as exc:
                self._set_status("录入结束，但取音符时出错：%s" % exc)
        if live.get("backup"):
            saved = live.get("saved_speed", 1.0)
            try:
                self.transport.stop(keep_position=True)
            except Exception:
                pass
            self._update_transport_buttons()
            try:
                self.set_speed(saved, sync_entry=True)
            except Exception:
                self.speed = float(saved)
        try:
            self.transport.backend.all_notes_off()
        except Exception:
            pass
        return self._deliver_live_notes(live, notes)

    def _midi_clip_covering(self, track, t):
        """取这条轨上盖住时刻 t 的 MIDI 片段（没有就 None）。"""
        for clip in track.sorted_clips():
            if isinstance(clip, MidiClip) and clip.contains(t, include_end=False):
                return clip
        return None

    def _deliver_live_notes(self, live, notes):
        """把刚录到的音符落到目标音轨：默认新建片段，勾了并入就写进已有片段。"""
        try:
            index = int(live.get("track", -1))
        except Exception:
            index = -1
        if not (0 <= index < len(self.project.tracks)):
            self._set_status("弹奏录入结束：目标音轨已经不在了，音符没落下")
            return None
        track = self.project.tracks[index]
        notes = [n for n in (notes or []) if n is not None]
        if not notes:
            self._set_status("弹奏录入结束：这遍没收到音符")
            return None
        at = max(0.0, float(live.get("at", 0.0)))
        quant_name = live.get("quant") or ""
        quant_on = bool(GRID_DIVISIONS.get(quant_name, 0))
        quant_step = self.project.quant_step(quant_name) if quant_on else 0.0
        local = [Note(n.pitch, max(0.0, n.start), max(0.01, n.duration),
                      int(n.velocity), True) for n in notes]
        self._push_undo()
        target = None
        merged = None
        if live.get("merge"):
            merged = self._midi_clip_covering(track, at)
        if merged is not None:
            off = at - float(merged.start)
            tail = max([n.end for n in local], default=0.0)
            merged.remove_range(off, off + tail)
            added = []
            for n in local:
                added.append(merged.add_note(n.pitch, off + n.start,
                                             n.duration, n.velocity))
            if quant_on:
                merged.quantize_step(quant_step, notes=added)
            merged.fit_length()
            clip = merged
            what = "并入片段「%s」" % getattr(merged, "name", "片段")
        else:
            length = max(0.5, max([n.end for n in local], default=0.0))
            clip = MidiClip("弹奏录入", at, length,
                            [n.clone() for n in local],
                            channel=int(live.get("channel", 0)),
                            program=int(getattr(track, "program", 0)))
            clip.preset_name = getattr(track, "preset_name", None)
            if quant_on:
                clip.quantize_step(quant_step)
            clip.fit_length()
            track.add_clip(clip)
            what = "新建片段「%s」" % clip.name
        self.selected_track_index = index
        self.selected_clip = clip
        self.selected_notes = []
        span = "%.3f ~ %.3f 秒" % (at, at + max([n.end for n in local], default=0.0))
        self.on_project_changed(
            "弹奏录入结束：%d 个音符已%s，落在「%s」的 %s（可 Ctrl+Z 撤销）"
            % (len(local), what, track.name, span))
        return clip

    # ---------------------------------------------------------------- 录音
    def toggle_record(self):
        if self._recorder is not None:
            self._recorder = None
            self.record_btn.configure(text="● 录音")
            self._set_status("已结束录音")
            return
        index = self.current_track_index()
        if index < 0:
            self._set_status("请先选中一条轨道再录音")
            return
        track = self.project.tracks[index]
        if track.kind == "audio":
            recorder = recording.AudioRecorder(channels=max(1, track.input_channels))
            if not recorder.available:
                self._set_status("音频录音需要 sounddevice 及输入设备（未就绪）")
                return
        else:
            recorder = recording.MidiRecorder(channel=track.channel)
            ok, msg = recording.midi_input_ready()
            if not ok:
                self._set_status("MIDI 录制不可用：%s" % msg)
                return
        try:
            recorder.start()
        except Exception as exc:
            self._set_status("录音启动失败：%s" % exc)
            return
        self._recorder = recorder
        self.record_btn.configure(text="■ 停止录音")
        self._set_status("录音中…再点一次结束")

    # ---------------------------------------------------------------- 帮助
    def show_environment(self):
        lines = []
        ok, msg = synth.engine_status()
        lines.append("发声组件：%s" % msg)
        mp3_ok, mp3_how = audio_io.mp3_available()
        lines.append("MP3 编码器：%s" % ("可用（%s）" % mp3_how if mp3_ok else mp3_how))
        try:
            import tkinter
            lines.append("图形界面：Tk %s" % tkinter.TkVersion)
        except Exception as exc:
            lines.append("图形界面不可用：%s" % exc)
        if self._backend_note:
            lines.append("后端提示：%s" % self._backend_note)
        if self._system_note:
            lines.append("音色与效果提示：%s" % self._system_note)
        lines.append("音频轨实时播放：%s" % ("可用" if self.audio_player.available
                                          else self.audio_player.error))
        lines.append("演奏效果实时发声：%s" % (
            "可用" if realtime.available()
            else "不可用（缺 sounddevice：python -m pip install sounddevice）"))
        try:
            midi_ok, midi_msg = recording.midi_input_ready()
        except Exception as exc:
            midi_ok, midi_msg = False, "检查失败：%s" % exc
        lines.append("MIDI 键盘（弹奏录入）：%s" % ("可用（%s）" % midi_msg if midi_ok
                                                  else midi_msg))
        lines.append("电脑键盘弹奏：可用（白键 %s、黑键 %s，Z / X 换音区；不需要 MIDI 硬件）"
                     % (recording.KBD_WHITE_KEYS, recording.KBD_BLACK_KEYS))
        try:
            lines.append("底层物理键捕获（绕开输入法与窗口焦点）：%s"
                         % ("可用" if self._kbd_poll_available()
                            else "不可用（仅 Windows 可用）"))
        except Exception:
            pass
        messagebox.showinfo("环境自检", "\n".join(lines))

    def show_about(self):
        messagebox.showinfo(
            "关于",
            "音乐工坊 MusicStudio\n多轨编曲 · 钢琴卷帘 · SF2 音色库 · 导出 WAV / MP3 / MIDI\n\n"
            "控制条上的速度、音量、位置都可以直接输入数字，"
            "“编辑 → 修改时间…”可精确改片段与音符的起止时间。\n\n"
            "换音色用上方时间线每条轨轨头的下拉（右键轨头也行）；"
            "单独播放、禁用、删除、整体升降调都在右键菜单里。")

    # ---------------------------------------------------------------- 对话框
    def _make_dialog(self, title, geometry, resizable=False, min_size=None):
        dialog = tk.Toplevel(self)
        dialog.title(title)
        dialog.transient(self)
        dialog.resizable(bool(resizable), bool(resizable))
        dialog.dialog_geometry = geometry
        dialog.dialog_resizable = bool(resizable)
        dialog.dialog_min_size = min_size
        try:
            dialog.geometry(geometry)
        except Exception:
            pass
        if resizable and min_size:
            try:
                dialog.minsize(int(min_size[0]), int(min_size[1]))
            except Exception:
                pass
        dialog.work = ttk.Frame(dialog)
        dialog.work.pack(fill="both", expand=True)
        self._last_dialog = dialog
        return dialog

    def _scrollable_body(self, dialog):
        """把对话框内容放进可纵向滚动的区域：窗口再小也看得到全部输入框。"""
        outer = getattr(dialog, "work", dialog)
        canvas = tk.Canvas(outer, highlightthickness=0, borderwidth=0)
        bar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        try:
            canvas.configure(yscrollcommand=bar.set)
        except Exception:
            pass
        bar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        body = ttk.Frame(canvas)
        window = canvas.create_window((0, 0), window=body, anchor="nw")

        def _sync_scrollregion(event=None):
            try:
                canvas.configure(scrollregion=canvas.bbox("all"))
            except Exception:
                pass

        def _sync_width(event=None):
            try:
                width = canvas.winfo_width()
                if isinstance(width, int) and width > 1:
                    canvas.itemconfigure(window, width=width)
            except Exception:
                pass

        def _wheel(event):
            step = 0
            try:
                delta = int(getattr(event, "delta", 0) or 0)
            except (TypeError, ValueError):
                delta = 0
            if delta:
                step = -1 if delta > 0 else 1
            elif getattr(event, "num", None) == 4:
                step = -1
            elif getattr(event, "num", None) == 5:
                step = 1
            if step:
                try:
                    canvas.yview_scroll(step, "units")
                except Exception:
                    pass

        body.bind("<Configure>", _sync_scrollregion)
        canvas.bind("<Configure>", _sync_width)
        canvas.bind("<MouseWheel>", _wheel)
        canvas.bind("<Button-4>", _wheel)
        canvas.bind("<Button-5>", _wheel)
        dialog.scroll_canvas = canvas
        dialog.scroll_bar = bar
        dialog.scroll_body = body
        dialog.scroll_window = window
        return body

    def _finish_dialog(self, dialog, apply):
        def cancel():
            dialog.destroy()
        buttons = ttk.Frame(dialog)
        buttons.pack(fill="x", pady=6)
        ttk.Button(buttons, text="确定", width=10, command=apply).pack(side="right", padx=6)
        ttk.Button(buttons, text="取消", width=10, command=cancel).pack(side="right", padx=6)
        try:
            dialog.wait_visibility()
        except Exception:
            pass

    # ---------------------------------------------------------------- 关闭
    def on_close(self):
        if not self._confirm_discard():
            return
        try:
            self._kbd_poll_stop()
            self._kbd_probe_stop()
        except Exception:
            pass
        if self._live is not None:
            try:
                self.stop_live_record()
            except Exception:
                pass
        try:
            self.transport.stop(keep_position=True)
            self.transport.close()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass


def note_fit(clip):
    """音符改动后让片段长度跟上内容。"""
    if isinstance(clip, MidiClip):
        content = clip.content_length()
        if content > clip.length:
            clip.length = max(0.1, content)
        elif content < clip.length:
            clip.length = max(0.1, content)


# ----------------------------------------------------------------------------
# 入口
# ----------------------------------------------------------------------------
def run_app(midi_path=None, sf2_path=None, sf2_preset=None, jianpu_path=None):
    app = App(midi_path, sf2_path, sf2_preset)
    try:
        if jianpu_path:
            app.after(200, lambda: app.import_jianpu_dialog(jianpu_path))
    except Exception:
        pass
    try:
        app.mainloop()
    finally:
        try:
            app.on_close()
        except Exception:
            pass
    return 0
