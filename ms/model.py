# -*- coding: utf-8 -*-
"""工程数据模型：轨道、片段、音符、循环。

设计约定（供其它模块统一遵循）：
- 时间统一用"秒"；BPM 只在网格换算与 MIDI 导出时使用。
- 片段放在时间线上：start 是片段第一份的工程时间，length 是单份长度，
  loop_count 是重复份数，span = length * loop_count 是它占用的总时长。
- 音符时间一律是"相对所属片段起点"的秒数，与片段是否循环无关。
- 本层不依赖 Tkinter、不依赖音频库，可在无图形环境下单元测试。
"""

import json
import math
import os

DEFAULT_VELOCITY = 100
MIN_NOTE_DURATION = 0.01
MAX_SEMITONE = 127
DRUM_CHANNEL = 9

# 常用网格：文案 -> 每拍细分的份数（4 表示四分之一拍 = 十六分音符）
GRID_DIVISIONS = {
    "关闭": 0,
    "1/1": 1,
    "1/2": 2,
    "1/4": 4,
    "1/8": 8,
    "1/16": 16,
    "1/32": 32,
    "1/64": 64,
}

# 常用拍号（界面上可直接挑）与合法的分母集合
COMMON_TIME_SIGNATURES = (
    "4/4", "3/4", "2/4", "6/8", "2/2", "3/8", "5/4", "7/8", "12/8", "9/8",
)
TIME_SIGNATURE_DENOMINATORS = (1, 2, 4, 8, 16, 32)
MIN_BEATS_PER_BAR = 1
MAX_BEATS_PER_BAR = 32


def read_int(text):
    """把 "4"、"4.0"、"04" 读成整数；读不出来返回 None。"""
    if text is None:
        return None
    s = str(text).strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        pass
    try:
        v = float(s)
    except ValueError:
        return None
    if abs(v - round(v)) > 1e-9:
        return None
    return int(round(v))


def parse_time_signature(text):
    """把 "4/4"、"6 8"、"3-4"、"4：4" 这类写法解析成 (分子, 分母)。

    分子取 1~32 的整数，分母必须落在 1/2/4/8/16/32 里；解析不了返回 None。
    """
    if text is None:
        return None
    s = str(text).strip()
    if not s:
        return None
    for sep in (" ", "\u3000", "／", "：", ":", "-", "_"):
        s = s.replace(sep, "/")
    if "/" not in s:
        return None
    a, b = s.split("/", 1)
    num = read_int(a)
    den = read_int(b)
    if num is None or den is None:
        return None
    if num < MIN_BEATS_PER_BAR or num > MAX_BEATS_PER_BAR:
        return None
    if den not in TIME_SIGNATURE_DENOMINATORS:
        return None
    return (num, den)


def format_time_signature(ts):
    """(4, 4) -> "4/4"；拿不准时退回 "4/4"。"""
    try:
        num = int(ts[0])
        den = int(ts[1])
    except (TypeError, ValueError, IndexError):
        return "4/4"
    if num < MIN_BEATS_PER_BAR or num > MAX_BEATS_PER_BAR:
        return "4/4"
    if den not in TIME_SIGNATURE_DENOMINATORS:
        return "4/4"
    return "%d/%d" % (num, den)


def clamp(value, lo, hi):
    return lo if value < lo else (hi if value > hi else value)


class Note(object):
    """一个音符。时间相对片段起点。"""

    __slots__ = ("pitch", "start", "duration", "velocity", "enabled")

    def __init__(self, pitch=60, start=0.0, duration=0.5,
                 velocity=DEFAULT_VELOCITY, enabled=True):
        self.pitch = int(pitch)
        self.start = float(start)
        self.duration = float(duration)
        self.velocity = int(velocity)
        self.enabled = bool(enabled)
        self.clamp()

    def clamp(self):
        self.pitch = int(clamp(int(self.pitch), 0, 127))
        self.start = max(0.0, float(self.start))
        self.duration = max(MIN_NOTE_DURATION, float(self.duration))
        self.velocity = int(clamp(int(self.velocity), 0, 127))
        return self

    @property
    def end(self):
        return self.start + self.duration

    def clone(self):
        return Note(self.pitch, self.start, self.duration, self.velocity, self.enabled)

    def transpose(self, semitones):
        """移调，返回实际生效的半音数（受 0..127 边界限制）。"""
        before = self.pitch
        self.pitch = int(clamp(self.pitch + int(semitones), 0, 127))
        return self.pitch - before

    def to_dict(self):
        return {
            "pitch": self.pitch, "start": self.start,
            "duration": self.duration, "velocity": self.velocity,
            "enabled": self.enabled,
        }

    @staticmethod
    def from_dict(d):
        return Note(d.get("pitch", 60), d.get("start", 0.0),
                    d.get("duration", 0.5), d.get("velocity", DEFAULT_VELOCITY),
                    d.get("enabled", True))

    def __repr__(self):
        return "<Note p=%d t=%.3f d=%.3f v=%d%s>" % (
            self.pitch, self.start, self.duration, self.velocity,
            "" if self.enabled else " off")


class Clip(object):
    """片段基类。"""

    kind = "clip"

    def __init__(self, name="片段", start=0.0, length=1.0, color=None):
        self.name = name
        self.start = float(start)
        self.length = max(0.05, float(length))
        self.loop_count = 1
        self.muted = False
        self.color = color

    @property
    def span(self):
        return self.length * max(1, int(self.loop_count))

    @property
    def end(self):
        return self.start + self.span

    def repeats(self):
        """产出 (本份在工程时间上的起点, 第几份)。"""
        n = max(1, int(self.loop_count))
        for i in range(n):
            yield self.start + i * self.length, i

    def contains(self, t, include_end=True):
        if include_end:
            return self.start <= t <= self.end
        return self.start <= t < self.end

    def set_loop(self, count):
        self.loop_count = max(1, int(count))
        return self

    def clone(self, name=None):
        """复制一份片段（深拷贝）；子类会覆写以保留更多信息。"""
        c = Clip.from_dict(self.to_dict())
        if name is not None:
            c.name = name
        return c

    def base_dict(self):
        return {
            "kind": self.kind, "name": self.name, "start": self.start,
            "length": self.length, "loop_count": self.loop_count,
            "muted": self.muted, "color": self.color,
        }

    @classmethod
    def from_dict(cls, d):
        kind = d.get("kind", "midi")
        if kind == "audio":
            return AudioClip.from_dict(d)
        return MidiClip.from_dict(d)


class MidiClip(Clip):
    """MIDI 片段：一组音符 + 该片段使用的乐器。"""

    kind = "midi"

    def __init__(self, name="MIDI 片段", start=0.0, length=2.0, notes=None,
                 channel=0, program=0, bank_msb=0, bank_lsb=0, color=None):
        Clip.__init__(self, name, start, length, color)
        self.notes = [n if isinstance(n, Note) else Note(**n)
                      for n in (notes or [])]
        self.channel = int(channel)
        self.program = int(program)
        self.bank_msb = int(bank_msb)
        self.bank_lsb = int(bank_lsb)
        # 若指定了 SF2 预设名，则优先使用它（而不是上面的 GM 编号）
        self.preset_name = None

    # ---------- 查询 ----------
    def content_length(self):
        if not self.notes:
            return 0.0
        return max(n.end for n in self.notes)

    def pitch_range(self):
        if not self.notes:
            return (60, 72)
        return (min(n.pitch for n in self.notes), max(n.pitch for n in self.notes))

    def remove_range(self, t0, t1):
        """掏空片段本地时间区间 [t0,t1) 里的音符。

        完全落在区间内的音符被删除；跨界音符按区间切掉被删的那一截
        （同时跨越两端的音符会被切成两段）。返回 (删除数, 改动数)。
        """
        t0 = max(0.0, float(t0))
        t1 = max(t0, float(t1))
        removed = 0
        changed = 0
        out = []
        for n in self.notes:
            s0, e0 = n.start, n.end
            if e0 <= t0 + 1e-9 or s0 >= t1 - 1e-9:
                out.append(n)
                continue
            changed += 1
            if s0 < t0 - 1e-9 and e0 > t1 + 1e-9:
                left = n.clone()
                left.duration = max(MIN_NOTE_DURATION, t0 - s0)
                n.start = t1
                n.duration = max(MIN_NOTE_DURATION, e0 - t1)
                out.append(left)
                out.append(n)
            elif s0 < t0 - 1e-9:
                n.duration = max(MIN_NOTE_DURATION, t0 - s0)
                out.append(n)
            elif e0 > t1 + 1e-9:
                n.start = t1
                n.duration = max(MIN_NOTE_DURATION, e0 - t1)
                out.append(n)
            else:
                removed += 1
        self.notes = out
        return removed, changed

    def notes_in(self, t0, t1, include_tail=True):
        """返回与 [t0,t1] 相交的音符（片段本地时间）。"""
        out = []
        for n in self.notes:
            if include_tail and n.start < t1 and n.end > t0:
                out.append(n)
            elif not include_tail and n.start >= t0 and n.start < t1:
                out.append(n)
        return out

    def note_at(self, t, tol=0.0):
        """取某一时刻正在发声的音符（用于点选）。"""
        for n in self.notes:
            if n.start - tol <= t <= n.end + tol:
                return n
        return None

    def notes_after(self, note, start=None, duration=None, eps=1e-9):
        """取“排在这个音符后面”的音符：起点在其终点之后的那些，还是同一个片段里的。

        不传 start / duration 时用音符当前的起点与时长；涟漪编辑要从“改之前”的
        终点判断谁算后续，所以允许把原值传进来。
        """
        s = float(note.start) if start is None else float(start)
        d = float(note.duration) if duration is None else float(duration)
        end = s + d
        return [m for m in self.notes
                if m is not note and float(m.start) >= end - float(eps)]

    def shift_starts(self, notes, delta):
        """把一组音符整体平移 delta 秒（不越过 0）。返回平移数量。"""
        count = 0
        for m in notes:
            m.start = max(0.0, float(m.start) + float(delta))
            count += 1
        return count

    def fit_length(self, minimum=0.1):
        need = self.content_length()
        self.length = max(minimum, need)
        return self.length

    def clone(self, name=None):
        """复制一份 MIDI 片段（音符逐个深拷贝）。"""
        c = MidiClip(self.name if name is None else name, self.start,
                     self.length, [n.clone() for n in self.notes],
                     self.channel, self.program, self.bank_msb,
                     self.bank_lsb, self.color)
        c.loop_count = max(1, int(self.loop_count))
        c.muted = bool(self.muted)
        c.preset_name = self.preset_name
        return c

    # ---------- 编辑 ----------
    def add_note(self, pitch=60, start=0.0, duration=0.5,
                 velocity=DEFAULT_VELOCITY, enabled=True):
        n = Note(pitch, start, duration, velocity, enabled)
        self.notes.append(n)
        return n

    def remove_notes(self, notes):
        """按对象身份删除，返回删除数量。"""
        removed = 0
        ids = set(id(x) for x in notes)
        keep = []
        for n in self.notes:
            if id(n) in ids:
                removed += 1
            else:
                keep.append(n)
        self.notes = keep
        return removed

    def transpose(self, semitones, notes=None):
        """移调。notes 为空表示整片段。返回 (音符数, 生效半音合计)。"""
        targets = list(self.notes) if notes is None else list(notes)
        eff = 0
        for n in targets:
            eff += n.transpose(semitones)
        return len(targets), eff

    def scale_time(self, factor, notes=None, origin=0.0, min_dur=MIN_NOTE_DURATION):
        """时长与起点按倍数缩放；factor>1 表示变长（放慢）。"""
        factor = float(factor)
        if factor <= 0:
            raise ValueError("缩放倍数必须为正数")
        targets = list(self.notes) if notes is None else list(notes)
        for n in targets:
            n.start = max(0.0, origin + (n.start - origin) * factor)
            n.duration = max(min_dur, n.duration * factor)
        return len(targets)

    def shift_time(self, seconds, notes=None, min_start=0.0):
        """整体平移；底部不超过 min_start。返回实际平移量。"""
        targets = list(self.notes) if notes is None else list(notes)
        if not targets:
            return 0.0
        delta = float(seconds)
        low = min(n.start for n in targets)
        if low + delta < min_start:
            delta = min_start - low
        for n in targets:
            n.start = max(min_start, n.start + delta)
        return delta

    def scale_velocity(self, factor, notes=None):
        targets = list(self.notes) if notes is None else list(notes)
        for n in targets:
            n.velocity = int(clamp(round(n.velocity * float(factor)), 0, 127))
        return len(targets)

    def offset_velocity(self, delta, notes=None):
        targets = list(self.notes) if notes is None else list(notes)
        for n in targets:
            n.velocity = int(clamp(n.velocity + int(delta), 0, 127))
        return len(targets)

    def set_velocity(self, value, notes=None):
        """把音符力度统一设为某个值（0-127）；notes 为空表示整片段。"""
        targets = list(self.notes) if notes is None else list(notes)
        val = int(clamp(int(value), 0, 127))
        for n in targets:
            n.velocity = val
        return len(targets)

    def quantize(self, divisions, tempo, notes=None, strength=1.0):
        """按网格吸附起点。divisions 为每拍份数；strength 1.0 为完全吸附。"""
        if not divisions:
            return 0
        step = 60.0 / max(1e-6, float(tempo)) / float(divisions)
        return self.quantize_step(step, notes=notes, strength=strength)

    def quantize_step(self, step, notes=None, strength=1.0):
        """按一个明确的秒数步长吸附起点（与界面上的网格同一口径）。"""
        step = float(step or 0.0)
        if step <= 0:
            return 0
        targets = list(self.notes) if notes is None else list(notes)
        for n in targets:
            target = round(n.start / step) * step
            n.start = max(0.0, n.start + (target - n.start) * float(strength))
        return len(targets)

    def align_lengths(self, step, notes=None, min_dur=MIN_NOTE_DURATION):
        """把音符的“时长”吸到网格上：按 step 取最近的一格，最短保留一格。

        只动时长、不动起点，所以音符仍落在原来的拍上，只是长度与网格一致：
        例如 0.45 秒（比一拍 0.5 秒短一点）会变成 4 格 = 0.5 秒，正好填满一拍，
        “把音符的时长加在一起”就和标尺上同样的拍数等长了。
        返回真被改动的音符数。
        """
        step = float(step)
        if step <= 0:
            return 0
        targets = list(self.notes) if notes is None else list(notes)
        changed = 0
        for n in targets:
            grids = max(1, int(round(float(n.duration) / step)))
            new_dur = max(min_dur, step * grids)
            if abs(new_dur - float(n.duration)) > 1e-9:
                n.duration = new_dur
                changed += 1
        return changed

    def to_dict(self):
        d = self.base_dict()
        d.update({
            "notes": [n.to_dict() for n in self.notes],
            "channel": self.channel, "program": self.program,
            "bank_msb": self.bank_msb, "bank_lsb": self.bank_lsb,
            "preset_name": self.preset_name,
        })
        return d

    @staticmethod
    def from_dict(d):
        c = MidiClip(d.get("name", "MIDI 片段"), d.get("start", 0.0),
                     d.get("length", 2.0), None,
                     d.get("channel", 0), d.get("program", 0),
                     d.get("bank_msb", 0), d.get("bank_lsb", 0),
                     d.get("color"))
        c.loop_count = max(1, int(d.get("loop_count", 1)))
        c.muted = bool(d.get("muted", False))
        c.preset_name = d.get("preset_name")
        c.notes = [Note.from_dict(x) for x in d.get("notes", [])]
        return c


class AudioClip(Clip):
    """音频片段：引用一个音频文件，可按 offset 截取一段使用。"""

    kind = "audio"

    def __init__(self, name="音频片段", start=0.0, length=1.0, source_path=None,
                 source_offset=0.0, gain=1.0, color=None):
        Clip.__init__(self, name, start, length, color)
        self.source_path = source_path
        self.source_offset = float(source_offset)
        self.gain = float(gain)
        # 采样数据延迟加载：list[list[float]] 或 numpy 数组，形状 (帧, 声道)
        self._samples = None
        self._sample_rate = 0

    def set_samples(self, samples, sample_rate):
        self._samples = samples
        self._sample_rate = int(sample_rate)
        return self

    @property
    def loaded(self):
        return self._samples is not None

    def clone(self, name=None):
        """复制一份音频片段；采样数据共享引用，不重复占内存。"""
        c = AudioClip(self.name if name is None else name, self.start,
                      self.length, self.source_path, self.source_offset,
                      self.gain, self.color)
        c.loop_count = max(1, int(self.loop_count))
        c.muted = bool(self.muted)
        c._samples = self._samples
        c._sample_rate = self._sample_rate
        return c

    def to_dict(self):
        d = self.base_dict()
        d.update({
            "source_path": self.source_path,
            "source_offset": self.source_offset,
            "gain": self.gain,
        })
        return d

    @staticmethod
    def from_dict(d):
        c = AudioClip(d.get("name", "音频片段"), d.get("start", 0.0),
                      d.get("length", 1.0), d.get("source_path"),
                      d.get("source_offset", 0.0), d.get("gain", 1.0),
                      d.get("color"))
        c.loop_count = max(1, int(d.get("loop_count", 1)))
        c.muted = bool(d.get("muted", False))
        return c


class Track(object):
    """一条轨道。kind 为 'midi' 或 'audio'。"""

    def __init__(self, name="音轨", kind="midi", color=None):
        self.name = name
        self.kind = kind
        self.clips = []
        self.volume = 1.0            # 线性增益 0..2
        self.pan = 0.0               # -1(左) .. 1(右)
        self.mute = False
        self.solo = False
        self.color = color
        self.height = 62
        # MIDI 轨
        self.channel = None          # None 表示自动分配
        self.is_drum = False
        self.program = 0
        self.bank_msb = 0
        self.bank_lsb = 0
        self.preset_name = None      # SF2 预设名，设置后优先
        self.sound_source = "system"  # 音色来源：system=系统预设音色(GM)；sf2=自定义音色库
        self.sf2_index = 0            # 用第几个追加的音色库（从 0 起）
        self.breath = None            # 气息发送量（MIDI CC2）：None=自动（吹管类给一点）
        self.mod = 0                  # 颤音发送量（MIDI CC1）0~127，0 表示不发
        # 音频轨
        self.input_device = None
        self.input_channels = 1
        self.armed = False           # 录音待命
        self.monitor = False

    @property
    def end(self):
        return max([c.end for c in self.clips], default=0.0)

    def add_clip(self, clip):
        self.clips.append(clip)
        return clip

    def remove_clip(self, clip):
        if clip in self.clips:
            self.clips.remove(clip)
            return True
        return False

    def clips_in(self, t0, t1):
        return [c for c in self.clips if c.start < t1 and c.end > t0]

    def sorted_clips(self):
        return sorted(self.clips, key=lambda c: c.start)

    def clone(self, name=None):
        """复制这条轨道（连同它所有的片段）。"""
        t = Track(self.name if name is None else name, self.kind, self.color)
        t.volume = self.volume
        t.pan = self.pan
        t.mute = self.mute
        t.solo = self.solo
        t.height = self.height
        t.channel = self.channel
        t.is_drum = self.is_drum
        t.program = self.program
        t.bank_msb = self.bank_msb
        t.bank_lsb = self.bank_lsb
        t.preset_name = self.preset_name
        t.sound_source = self.sound_source
        t.sf2_index = self.sf2_index
        t.breath = self.breath
        t.mod = self.mod
        t.input_device = self.input_device
        t.input_channels = self.input_channels
        t.armed = self.armed
        t.monitor = self.monitor
        t.clips = [c.clone() for c in self.clips]
        return t

    def to_dict(self):
        return {
            "name": self.name, "kind": self.kind, "volume": self.volume,
            "pan": self.pan, "mute": self.mute, "solo": self.solo,
            "color": self.color, "height": self.height,
            "channel": self.channel, "is_drum": self.is_drum,
            "program": self.program, "bank_msb": self.bank_msb,
            "bank_lsb": self.bank_lsb, "preset_name": self.preset_name,
            "sound_source": self.sound_source, "sf2_index": self.sf2_index,
            "breath": self.breath, "mod": self.mod,
            "input_device": self.input_device,
            "input_channels": self.input_channels,
            "clips": [c.to_dict() for c in self.clips],
        }

    @staticmethod
    def from_dict(d):
        t = Track(d.get("name", "音轨"), d.get("kind", "midi"), d.get("color"))
        t.volume = float(d.get("volume", 1.0))
        t.pan = float(d.get("pan", 0.0))
        t.mute = bool(d.get("mute", False))
        t.solo = bool(d.get("solo", False))
        t.height = int(d.get("height", 62))
        t.channel = d.get("channel")
        t.is_drum = bool(d.get("is_drum", False))
        t.program = int(d.get("program", 0))
        t.bank_msb = int(d.get("bank_msb", 0))
        t.bank_lsb = int(d.get("bank_lsb", 0))
        t.preset_name = d.get("preset_name")
        t.sound_source = d.get("sound_source") or ("sf2" if t.preset_name else "system")
        t.sf2_index = int(d.get("sf2_index", 0) or 0)
        raw_breath = d.get("breath", None)
        t.breath = (None if raw_breath is None
                    else int(clamp(int(raw_breath), 0, 127)))
        t.mod = int(d.get("mod", 0) or 0)
        t.input_device = d.get("input_device")
        t.input_channels = int(d.get("input_channels", 1))
        t.clips = [Clip.from_dict(x) for x in d.get("clips", [])]
        return t


# 新工程的轨道配色
TRACK_COLORS = [
    "#4a9eff", "#ff6b6b", "#ffd93d", "#6bcB77", "#b57edc",
    "#ff9f43", "#4ecdc4", "#e26da8", "#7a8cff", "#9ad24a",
]

DEFAULT_TEMPO = 120.0
DEFAULT_SAMPLE_RATE = 44100


class Project(object):
    """一个工程：轨道集合 + 全局设置。"""

    def __init__(self, name="未命名工程"):
        self.name = name
        self.tempo = DEFAULT_TEMPO
        self.sample_rate = DEFAULT_SAMPLE_RATE
        self.time_signature = (4, 4)
        self.tracks = []
        self.master_volume = 1.0
        # SF2 音色库
        self.sf2_path = None
        self.sf2_preset = None       # (bank, program)
        self.sf2_preset_name = None
        self.sf2_gain = 1.0
        # 追加的本地自定义音色库（系统预设不受影响）：[{path,name,bank,program}, ...]
        self.soundfonts = []
        # 演奏效果（混响 / 余韵）：默认开着，吹管类音色才有气声与余韵
        self.reverb_on = True
        # 下面四项的默认值与 ms/fx.py 里的 DEFAULT_ROOM/DAMP/WET/WIDTH/HPF
        # 保持一致（本层不 import 音频库，靠自检比对两边不跑偏）
        self.reverb_room = 0.70      # 房间大小 0~1
        self.reverb_damp = 0.40      # 阻尼 0~1（越大越闷）
        self.reverb_wet = 0.46       # 混响量 0~1
        self.reverb_width = 0.70     # 立体声宽度 0~1
        self.reverb_hpf = 120.0      # 湿声低切（Hz）
        self.tail_seconds = 1.5      # 尾巴保留长度（秒）：导出时末尾多留这么长
        # 走带相关
        self.snap = "1/4"
        # 涟漪编辑：改音符时长时，把排在它后面的音符一起平移
        # 默认开启：改一个音符的长度，排在它后面的音符就实时向后让开（菜单里可关）
        self.ripple_notes = True
        self.loop_enabled = False
        self.loop_start = 0.0
        self.loop_end = 8.0
        self.metronome = False

    # ---------- 轨道管理 ----------
    def add_track(self, track=None, kind="midi"):
        if track is None:
            idx = len(self.tracks) + 1
            track = Track("音轨 %d" % idx, kind,
                          TRACK_COLORS[len(self.tracks) % len(TRACK_COLORS)])
            track.height = 62
        if track.color is None:
            track.color = TRACK_COLORS[len(self.tracks) % len(TRACK_COLORS)]
        self.tracks.append(track)
        return track

    def remove_track(self, track):
        if track in self.tracks:
            self.tracks.remove(track)
            return True
        return False

    def move_track(self, index, delta):
        new = int(clamp(index + int(delta), 0, len(self.tracks) - 1))
        if new != index:
            self.tracks.insert(new, self.tracks.pop(index))
        return new

    def insert_track(self, index, track):
        """把一条轨道插到指定位置（超出范围则贴到两端）。"""
        idx = int(clamp(int(index), 0, len(self.tracks)))
        if track.color is None:
            track.color = TRACK_COLORS[idx % len(TRACK_COLORS)]
        self.tracks.insert(idx, track)
        return idx

    def track_index(self, track):
        """取某条轨道的序号；找不到返回 -1。"""
        for i, t in enumerate(self.tracks):
            if t is track:
                return i
        return -1

    def midi_tracks(self):
        return [t for t in self.tracks if t.kind == "midi"]

    def audio_tracks(self):
        return [t for t in self.tracks if t.kind == "audio"]

    # ---------- 音色库（在系统预设之上追加） ----------
    def sync_primary(self):
        """把主音色库（第一个自定义库）镜像到 sf2_* 字段，兼容旧接口与渲染。"""
        if self.soundfonts:
            first = self.soundfonts[0]
            self.sf2_path = first.get("path")
            bank = first.get("bank")
            program = first.get("program")
            self.sf2_preset = ((int(bank), int(program))
                               if bank is not None and program is not None else None)
            self.sf2_preset_name = first.get("name")
        else:
            self.sf2_path = None
            self.sf2_preset = None
            self.sf2_preset_name = None

    def add_soundfont(self, path, name=None, bank=None, program=None):
        """把一个本地 SF2 追加到音色库列表：不动系统预设，也不改已有轨道。

        同一个文件重复添加只更新它的默认预设；返回它的序号。
        """
        if not path:
            raise ValueError("音色库路径不能为空")
        ap = os.path.abspath(path)
        for i, item in enumerate(self.soundfonts):
            if os.path.abspath(str(item.get("path") or "")) == ap:
                if name is not None:
                    item["name"] = name
                if bank is not None:
                    item["bank"] = int(bank)
                if program is not None:
                    item["program"] = int(program)
                self.sync_primary()
                return i
        self.soundfonts.append({"path": ap, "name": name,
                                "bank": None if bank is None else int(bank),
                                "program": None if program is None else int(program)})
        self.sync_primary()
        return len(self.soundfonts) - 1

    def set_primary_soundfont(self, index):
        """把第 index 个库提到最前，让它成为主音色库。"""
        i = int(index)
        if not (0 <= i < len(self.soundfonts)):
            return -1
        if i != 0:
            self.soundfonts.insert(0, self.soundfonts.pop(i))
        self.sync_primary()
        return 0

    def remove_soundfont(self, index):
        i = int(index)
        if not (0 <= i < len(self.soundfonts)):
            return False
        self.soundfonts.pop(i)
        self.sync_primary()
        return True

    def soundfont_paths(self):
        """已追加且文件确实存在的音色库路径（保持顺序）。"""
        out = []
        for item in self.soundfonts:
            p = item.get("path")
            if p and os.path.isfile(p):
                out.append(p)
        return out

    def soundfont_label(self, index=None):
        """给界面用的一行说明。"""
        n = len(self.soundfonts)
        if n <= 0:
            return "系统预设音色"
        if index is None or not (0 <= int(index) < n):
            return "系统预设音色 + %d 个自定义音色库" % n
        it = self.soundfonts[int(index)]
        return "自定义音色库 %d/%d：%s" % (int(index) + 1, n,
                                         os.path.basename(str(it.get("path") or "")))

    # ---------- 时间与通道 ----------
    @property
    def duration(self):
        d = max([t.end for t in self.tracks], default=0.0)
        return max(16.0, d)

    def has_solo(self):
        return any(t.solo for t in self.tracks)

    def audible_tracks(self):
        has_solo = self.has_solo()
        out = []
        for t in self.tracks:
            if t.mute:
                continue
            if has_solo and not t.solo:
                continue
            out.append(t)
        return out

    def channel_map(self):
        """给每条 MIDI 轨分配一个 MIDI 通道。鼓轨固定用第 10 通道(索引 9)。

        硬约束：**两条 MIDI 轨绝不能落到同一个通道**。换音色（program change）
        与音量(CC7)、声像(CC10) 都是按通道下发的，一旦两条轨共用通道，
        改一条轨的音色会连带改掉另一条，听上去就是"改了音色却没反应"。
        导入的 MIDI 轨会带着文件里的通道号，新建轨又要自动分配，两边容易撞车，
        所以分两步走：先把已写死的通道记下来占住（写重复的只留先出现的这一条，
        其余转自动分配），再把剩下的空通道依次分给需要自动分配的轨。
        """
        used = {}
        taken = set()
        pending = []           # 需要自动分配通道的轨
        has_drum = False
        for i, tr in enumerate(self.tracks):
            if tr.kind != "midi":
                continue
            if tr.is_drum and not has_drum:
                used[i] = DRUM_CHANNEL
                taken.add(DRUM_CHANNEL)
                has_drum = True
            elif tr.channel is not None:
                ch = int(tr.channel) % 16
                if ch in taken:
                    pending.append(i)      # 这个通道已被别的轨占了：改走自动分配
                else:
                    used[i] = ch
                    taken.add(ch)
            else:
                pending.append(i)
        free = [c for c in range(16) if c not in taken]
        for i in pending:
            if free:
                used[i] = free.pop(0)
            else:
                used[i] = i % 16           # 通道用满（16 条以上 MIDI 轨）时的兜底
        return used

    def channel_of(self, track):
        for i, tr in enumerate(self.tracks):
            if tr is track:
                return self.channel_map().get(i, 0) if tr.kind == "midi" else None
        return None

    def quarter_seconds(self):
        """四分音符的秒数：只由 BPM 决定（BPM 恒指四分音符每分钟数）。"""
        return 60.0 / max(1e-6, float(self.tempo))

    def beats_per_bar(self):
        """每小节几拍（拍号的分子），至少 1。"""
        ts = self.time_signature
        try:
            num = int(ts[0])
        except (TypeError, ValueError, IndexError):
            num = 4
        if num < MIN_BEATS_PER_BAR or num > MAX_BEATS_PER_BAR:
            num = 4
        return num

    def beat_ratio(self):
        """一拍相对于四分音符的时值比例：分母 4→1，8→0.5，2→2。"""
        ts = self.time_signature
        try:
            den = int(ts[1])
        except (TypeError, ValueError, IndexError):
            den = 4
        if den not in TIME_SIGNATURE_DENOMINATORS:
            den = 4
        return 4.0 / float(den)

    def seconds_per_beat(self):
        """一拍的秒数：4/4 里就是四分音符（60/BPM），6/8 里是八分音符（一半）。"""
        return self.quarter_seconds() * self.beat_ratio()

    def bar_seconds(self):
        """一小节的秒数。"""
        return self.seconds_per_beat() * float(self.beats_per_bar())

    def set_time_signature(self, num, den):
        """写入拍号并做钳制，返回是否真的变了。"""
        num = int(num)
        den = int(den)
        if num < MIN_BEATS_PER_BAR:
            num = MIN_BEATS_PER_BAR
        if num > MAX_BEATS_PER_BAR:
            num = MAX_BEATS_PER_BAR
        if den not in TIME_SIGNATURE_DENOMINATORS:
            den = 4
        new = (num, den)
        if new == tuple(self.time_signature):
            return False
        self.time_signature = new
        return True

    def grid_step_for(self, snap):
        """某个网格名对应的秒数：跟随拍号（6/8 里一格是八分音符的一半）。"""
        div = GRID_DIVISIONS.get(snap, 0)
        if not div:
            return None
        return self.seconds_per_beat() / float(div)

    def grid_step(self):
        return self.grid_step_for(self.snap)

    def quant_step(self, snap=None):
        """量化用的步长；网格是「关闭」或名字不认识时按 1/4 格。"""
        step = self.grid_step_for(self.snap if snap is None else snap)
        if step:
            return step
        return self.seconds_per_beat() / float(GRID_DIVISIONS.get("1/4", 4) or 4)

    def snap_time(self, t, enabled=True):
        step = self.grid_step()
        if not enabled or not step:
            return float(t)
        return max(0.0, round(float(t) / step) * step)

    # ---------- 快照（撤销） ----------
    def snapshot(self):
        return self.to_dict()

    def restore(self, snap):
        tmp = Project.from_dict(snap)
        self.__dict__.update(tmp.__dict__)

    # ---------- 序列化 ----------
    def to_dict(self):
        return {
            "app": "MusicStudio",
            "version": 1,
            "name": self.name,
            "tempo": self.tempo,
            "sample_rate": self.sample_rate,
            "time_signature": list(self.time_signature),
            "master_volume": self.master_volume,
            "sf2_path": self.sf2_path,
            "sf2_preset": list(self.sf2_preset) if self.sf2_preset else None,
            "sf2_preset_name": self.sf2_preset_name,
            "sf2_gain": self.sf2_gain,
            "soundfonts": [dict(x) for x in self.soundfonts],
            "reverb_on": self.reverb_on,
            "reverb_room": self.reverb_room,
            "reverb_damp": self.reverb_damp,
            "reverb_wet": self.reverb_wet,
            "reverb_width": self.reverb_width,
            "reverb_hpf": self.reverb_hpf,
            "tail_seconds": self.tail_seconds,
            "snap": self.snap,
            "ripple_notes": bool(self.ripple_notes),
            "loop_enabled": self.loop_enabled,
            "loop_start": self.loop_start,
            "loop_end": self.loop_end,
            "metronome": self.metronome,
            "tracks": [t.to_dict() for t in self.tracks],
        }

    @staticmethod
    def from_dict(d):
        p = Project(d.get("name", "未命名工程"))
        p.tempo = float(d.get("tempo", DEFAULT_TEMPO))
        p.sample_rate = int(d.get("sample_rate", DEFAULT_SAMPLE_RATE))
        try:
            ts = d.get("time_signature", [4, 4])
            p.time_signature = (int(ts[0]), int(ts[1]))
        except (TypeError, ValueError, IndexError):
            p.time_signature = (4, 4)
        if (p.time_signature[0] < MIN_BEATS_PER_BAR
                or p.time_signature[0] > MAX_BEATS_PER_BAR
                or p.time_signature[1] not in TIME_SIGNATURE_DENOMINATORS):
            p.time_signature = (4, 4)
        p.master_volume = float(d.get("master_volume", 1.0))
        p.sf2_gain = float(d.get("sf2_gain", 1.0))
        p.reverb_on = bool(d.get("reverb_on", True))
        p.reverb_room = float(d.get("reverb_room", 0.70))
        p.reverb_damp = float(d.get("reverb_damp", 0.40))
        p.reverb_wet = float(d.get("reverb_wet", 0.46))
        p.reverb_width = float(d.get("reverb_width", 0.70))
        p.reverb_hpf = float(d.get("reverb_hpf", 120.0))
        p.tail_seconds = float(d.get("tail_seconds", 1.5))
        fonts = []
        for item in (d.get("soundfonts") or []):
            if isinstance(item, dict) and item.get("path"):
                fonts.append(dict(item))
        if not fonts and d.get("sf2_path"):
            # 旧版工程：把单个音色库迁成"自定义库"，系统预设照旧可用
            sp = d.get("sf2_preset")
            fonts.append({"path": d.get("sf2_path"),
                          "name": d.get("sf2_preset_name"),
                          "bank": int(sp[0]) if sp else None,
                          "program": int(sp[1]) if sp else None})
        p.soundfonts = fonts
        p.sync_primary()
        p.snap = d.get("snap", "1/4")
        # 缺这个字段的旧工程也按“开启”处理：实时跟随本来就是默认行为
        p.ripple_notes = bool(d.get("ripple_notes", True))
        p.loop_enabled = bool(d.get("loop_enabled", False))
        p.loop_start = float(d.get("loop_start", 0.0))
        p.loop_end = float(d.get("loop_end", 8.0))
        p.metronome = bool(d.get("metronome", False))
        p.tracks = [Track.from_dict(x) for x in d.get("tracks", [])]
        return p

    def save(self, path):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, ensure_ascii=False, indent=2)

    @staticmethod
    def load(path):
        with open(path, "r", encoding="utf-8") as f:
            return Project.from_dict(json.load(f))


def create_demo_project():
    """新建工程时的示例内容：一条钢琴轨 + 一条贝司轨 + 一条鼓轨。"""
    p = Project("新建工程")
    p.tempo = 120.0

    piano = p.add_track(Track("钢琴", "midi", TRACK_COLORS[0]))
    piano.program = 0
    c1 = MidiClip("钢琴片段", 0.0, 4.0, channel=0)
    for i, pitch in enumerate([60, 64, 67, 72, 67, 64]):
        c1.add_note(pitch, i * 0.5, 0.45, 96)
    # 0.45 秒比一拍（0.5 秒）短一点，视觉上“不填满格子”；示例音符一律吸到拍与网格上，
    # 打开新建工程就是整齐的（旋律 / 贝司吸成一整拍，鼓组吸成 1/4 格）
    c1.align_lengths(p.seconds_per_beat())
    c1.fit_length()
    piano.add_clip(c1)

    bass = p.add_track(Track("贝司", "midi", TRACK_COLORS[3]))
    bass.program = 32
    c2 = MidiClip("贝司片段", 0.0, 4.0, channel=1)
    for i in range(8):
        c2.add_note(36 if i % 2 == 0 else 43, i * 0.5, 0.4, 88)
    c2.align_lengths(p.seconds_per_beat())
    c2.fit_length()
    bass.add_clip(c2)

    drum = p.add_track(Track("鼓", "midi", TRACK_COLORS[1]))
    drum.is_drum = True
    c3 = MidiClip("鼓片段", 0.0, 4.0, channel=DRUM_CHANNEL)
    for i in range(8):
        c3.add_note(36, i * 0.5, 0.1, 110)          # 底鼓
        if i % 2 == 1:
            c3.add_note(38, i * 0.5, 0.1, 100)      # 军鼓
    for i in range(16):
        c3.add_note(42, i * 0.25, 0.05, 70)         # 踩镲
    c3.align_lengths(p.grid_step())                 # 鼓组吸到 1/4 格，踩镲不会糊成一片
    c3.fit_length()
    drum.add_clip(c3)

    return p


# ---------------------------------------------------------------------------
# 按时间段删除内容（界面与自测共用）
# ---------------------------------------------------------------------------
def _flatten_loops(clip):
    """把带重复份的片段展开成若干单份片段（各自独立），便于逐份裁剪。"""
    n = max(1, int(getattr(clip, "loop_count", 1) or 1))
    if n == 1:
        clip.loop_count = 1
        return [clip]
    out = []
    for i in range(n):
        c = clip.clone()
        c.loop_count = 1
        c.start = clip.start + i * clip.length
        out.append(c)
    return out


def _trim_notes_to_length(clip):
    """MIDI 片段：把超出新长度 limit 的音符截短，起点已在界外的丢掉。"""
    if not isinstance(clip, MidiClip):
        return
    limit = float(clip.length)
    for n in clip.notes:
        if n.end > limit:
            n.duration = max(MIN_NOTE_DURATION, limit - n.start)
    clip.notes = [n for n in clip.notes if n.start < limit - 1e-9]


def _shift_notes_left(clip, shift):
    """MIDI 片段：音符本地起点整体左移 shift，落在 shift 之前的丢掉、跨界的截短。"""
    if not isinstance(clip, MidiClip):
        return
    shift = float(shift)
    kept = []
    for n in clip.notes:
        s0, e0 = n.start, n.end
        if e0 <= shift + 1e-9:
            continue
        if s0 < shift - 1e-9:
            n.duration = max(MIN_NOTE_DURATION, e0 - shift)
            n.start = 0.0
        else:
            n.start = s0 - shift
        kept.append(n)
    clip.notes = kept


def _split_clip_around(clip, seg0, seg1):
    """掏空 [seg0,seg1) 之后返回保留下来的片段（0~2 个）。

    seg0/seg1 已与片段跨度求过交集，且满足 seg0 < seg1。
    区间压在片段头部/尾部时片段被截短，落在片段中间时被切成左右两段；
    原本有音符的 MIDI 片段若被掏空，就不再留下空壳。
    """
    cs, ce = clip.start, clip.end
    had_notes = bool(getattr(clip, "notes", None))
    kept = []
    right = None
    if seg1 < ce - 1e-9:
        right = clip.clone()
        right.start = seg1
        right.length = max(0.05, ce - seg1)
        if isinstance(right, AudioClip):
            right.source_offset = clip.source_offset + (seg1 - cs)
        else:
            _shift_notes_left(right, seg1 - cs)
    if seg0 > cs + 1e-9:
        clip.length = max(0.05, seg0 - cs)
        _trim_notes_to_length(clip)
        kept.append(clip)
    if right is not None:
        kept.append(right)
    if had_notes:
        kept = [c for c in kept if not (isinstance(c, MidiClip) and not c.notes)]
    return kept


def _split_at_blank(piece, t0, seconds):
    """把一份片段在工程时间 t0 处切开，右半整体右移 seconds。

    返回切开的片段列表（左半留在原位、右半右移；某半被切空就不再留下空壳）。
    """
    cs, ce = piece.start, piece.end
    left = piece.clone()
    right = piece.clone()
    left.length = max(0.05, t0 - cs)
    right.start = t0 + max(0.0, float(seconds))
    right.length = max(0.05, ce - t0)
    if isinstance(piece, AudioClip):
        right.source_offset = float(piece.source_offset) + (t0 - cs)
    else:
        _trim_notes_to_length(left)
        _shift_notes_left(right, t0 - cs)
    if isinstance(piece, MidiClip):
        left = left if left.notes else None
        right = right if right.notes else None
    return [c for c in (left, right) if c is not None]


def track_insert_range(track, t0, seconds):
    """在一条轨的工程时间 t0 处插入 seconds 长的空白，后面的内容整体右移。

    片段正好横跨插入点时被切成两段：左半留在原位，右半（含音频源偏移、
    音符本地起点）整体右移 seconds；t0 之前的内容位置不变。
    返回 (右移的片段份数, 被切开的片段份数)。
    """
    t0 = max(0.0, float(t0))
    seconds = max(0.0, float(seconds))
    shifted = 0
    split = 0
    if seconds <= 0.0:
        return shifted, split
    out = []
    for clip in list(track.clips):
        cs0, ce0 = clip.start, clip.end
        if ce0 <= t0 + 1e-9:
            out.append(clip)
            continue
        if cs0 >= t0 - 1e-9:
            clip.start = cs0 + seconds
            shifted += 1
            out.append(clip)
            continue
        for piece in _flatten_loops(clip):
            cs, ce = piece.start, piece.end
            if ce <= t0 + 1e-9:
                out.append(piece)
                continue
            if cs >= t0 - 1e-9:
                piece.start = cs + seconds
                shifted += 1
                out.append(piece)
                continue
            out.extend(_split_at_blank(piece, t0, seconds))
            split += 1
    out.sort(key=lambda c: (round(float(c.start), 9),
                            getattr(c, "pitch_range", lambda: (0, 0))()[0]))
    track.clips = out
    return shifted, split


def track_remove_range(track, t0, t1, ripple=False):
    """删除一条轨在工程时间 [t0,t1) 里的内容。

    ripple=False：只清除区间里的内容，别处的片段位置不动
                  （片段横跨区间时被切成两段，跨界音符被截断）。
    ripple=True ：再把这个区间从时间轴上抠掉，后面的内容整体前移 (t1-t0)。

    返回 (移除的片段数, 改动的片段数)。
    """
    t0 = max(0.0, float(t0))
    t1 = max(t0, float(t1))
    span = t1 - t0
    removed = 0
    changed = 0
    out = []
    for clip in list(track.clips):
        for piece in _flatten_loops(clip):
            cs, ce = piece.start, piece.end
            if ce <= t0 + 1e-9 or cs >= t1 - 1e-9:
                out.append(piece)
                continue
            kept = _split_clip_around(piece, max(cs, t0), min(ce, t1))
            if not kept:
                removed += 1
            else:
                changed += 1
                out.extend(kept)
    if ripple and span > 0:
        for c in out:
            if c.start >= t1 - 1e-9:
                c.start = max(0.0, c.start - span)
    out.sort(key=lambda c: (round(float(c.start), 9),
                            getattr(c, "pitch_range", lambda: (0, 0))()[0]))
    track.clips = out
    return removed, changed


def clip_local_time(clip, pos):
    """工程时间 → 片段内部的本地时间。

    落在片段之外（起音之前、或整个片段末尾之后）返回 None；
    片段循环多份时把时间折回单份内部，这样每一遍都能对上同一批音符。
    """
    if clip is None:
        return None
    t = float(pos) - float(getattr(clip, "start", 0.0) or 0.0)
    if t < 0.0:
        return None
    span = float(getattr(clip, "span", 0.0) or 0.0)
    if span > 0.0 and t > span + 1e-9:
        return None
    length = float(getattr(clip, "length", 0.0) or 0.0)
    if length > 0.0 and t >= length:
        t = t - length * math.floor(t / length)
    return t


def sounding_notes(clip, pos):
    """pos（工程时间）这一刻，片段里正在发声的音符清单。

    含起点、不含终点；被禁用的音符不算（它本来就不发声）。
    """
    t = clip_local_time(clip, pos)
    if t is None:
        return []
    notes = getattr(clip, "notes", None) or []
    return [n for n in notes
            if bool(getattr(n, "enabled", True)) and n.start <= t < n.end]


# ---------------------------------------------------------------------------
# 按时间段复制内容（界面与自测共用）
# ---------------------------------------------------------------------------
def extract_clip_range(clip, t0, t1):
    """取片段在工程时间 [t0,t1) 内的部分，返回起点归零的副本列表。

    片段循环多份时逐份取；跨界的内容按边界截断（音符截短、音频改 offset、
    起点右移的部分把音符整体左移）。与区间没有交集时返回空列表。
    """
    t0 = max(0.0, float(t0))
    t1 = max(t0, float(t1))
    out = []
    for piece in _flatten_loops(clip):
        cs, ce = piece.start, piece.end
        seg0, seg1 = max(cs, t0), min(ce, t1)
        if seg1 - seg0 <= 1e-9:
            continue
        piece = piece.clone()
        if seg0 > cs + 1e-9 or seg1 < ce - 1e-9:
            if seg0 > cs + 1e-9:
                shift = seg0 - cs
                if isinstance(piece, AudioClip):
                    piece.source_offset = float(piece.source_offset) + shift
                else:
                    _shift_notes_left(piece, shift)
            piece.length = max(MIN_NOTE_DURATION, seg1 - seg0)
            if isinstance(piece, MidiClip):
                _trim_notes_to_length(piece)
        piece.loop_count = 1
        piece.start = seg0 - t0
        out.append(piece)
    return out


def track_extract_range(track, t0, t1):
    """取一条轨在工程时间 [t0,t1) 内的内容，返回起点归零的片段列表。"""
    out = []
    for clip in list(track.clips):
        out.extend(extract_clip_range(clip, t0, t1))
    out.sort(key=lambda c: (round(float(c.start), 9), c.kind))
    return out




# ---------------------------------------------------------------------------
# 片段合并（界面与自测共用）
# ---------------------------------------------------------------------------
def prepare_merge(track, t0=None, t1=None):
    """收集一条轨上要合并的片段（带循环份的片段会被展开成若干份）。

    两个时间都不给：整条轨道的全部片段；
    给了时间：取该区间与片段相交的部分（跨界内容按边界截断，与复制时间段一致）。
    返回 (片段列表, 这批内容的原始起点)；片段列表里的 start 已归零到原始起点。
    返回的是副本，原片段不受影响。
    """
    if t0 is None and t1 is None:
        raw = []
        for clip in list(track.clips):
            for piece in _flatten_loops(clip):
                copy = piece.clone()
                copy.loop_count = 1
                raw.append(copy)
        if not raw:
            return [], 0.0
        base = min(float(p.start) for p in raw)
        for p in raw:
            p.start = float(p.start) - base
        raw.sort(key=lambda c: float(c.start))
        return raw, base
    a = 0.0 if t0 is None else max(0.0, float(t0))
    b = float("inf") if t1 is None else max(a, float(t1))
    pieces = track_extract_range(track, a, b)
    return pieces, a


def merge_kind(pieces):
    """这批片段是不是同一种类型：都相同返回 "midi"/"audio"，混着返回 None。"""
    kinds = set()
    for p in pieces:
        kinds.add("audio" if isinstance(p, AudioClip) else "midi")
    if len(kinds) != 1:
        return None
    return kinds.pop()


def merge_display_name(pieces, fallback="合并片段"):
    """合并后的片段名：原本都同名就沿用，否则用通用名。"""
    names = [getattr(p, "name", "") for p in pieces]
    if names and all(n == names[0] and n for n in names):
        return names[0]
    return fallback


def merged_midi_clip(pieces, name="合并片段"):
    """把若干 MIDI 片段合成一个：音符按各自在批次里的位置对齐。

    返回新的 MidiClip（start 为批次起点、length 覆盖到最晚结束），没有 MIDI
    片段时返回 None。
    """
    midi = [p for p in pieces if isinstance(p, MidiClip)]
    if not midi:
        return None
    base = min(float(p.start) for p in midi)
    end = max(float(p.start) + float(p.length) for p in midi)
    span = max(MIN_NOTE_DURATION, end - base)
    notes = []
    for p in midi:
        off = float(p.start) - base
        for n in p.notes:
            copy = n.clone()
            copy.start = float(n.start) + off
            if copy.start >= span - 1e-9:
                continue
            if copy.end > span:
                copy.duration = max(MIN_NOTE_DURATION, span - copy.start)
            notes.append(copy)
    notes.sort(key=lambda n: (round(float(n.start), 9), int(n.pitch)))
    first = midi[0]
    merged = MidiClip(name, base, span, notes, first.channel, first.program,
                      first.bank_msb, first.bank_lsb, first.color)
    merged.preset_name = first.preset_name
    merged.loop_count = 1
    merged.muted = False
    return merged


def merged_audio_layout(pieces):
    """音频合并方案：返回 (批次起点, 总长, [(片段, 片段在批次里的相对偏移), ...])。

    没有音频片段时返回 None。真正的采样拼接由界面负责（要读源文件、写新 WAV）。
    """
    audio = [p for p in pieces if isinstance(p, AudioClip)]
    if not audio:
        return None
    base = min(float(p.start) for p in audio)
    end = max(float(p.start) + float(p.length) for p in audio)
    items = [(p, float(p.start) - base) for p in audio]
    items.sort(key=lambda it: it[1])
    return base, max(MIN_NOTE_DURATION, end - base), items
