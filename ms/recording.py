# -*- coding: utf-8 -*-
"""录音与设备访问。

- 音频输入：录音到内存（可选依赖 sounddevice）；
- MIDI 输入：接收外部键盘/控制器的实时演奏并记成音符（依赖 mido + python-rtmidi）。

这些依赖都是可选的：装了就启用，没装只给出可读提示，
其余功能（编曲、编辑、导出）完全不受影响。
"""

import threading
import time

import numpy as np

from .model import Note


class RecordError(Exception):
    """录音相关的可读错误。"""


# ----------------------------------------------------------------------------
# 设备枚举
# ----------------------------------------------------------------------------
def list_audio_inputs():
    """返回 (设备列表, 说明)。设备项含 index / name / channels / samplerate / default。"""
    try:
        import sounddevice as sd
    except Exception as exc:
        return [], ("音频输入需要 sounddevice 及其自带的 PortAudio 库：\n"
                    "  python -m pip install sounddevice\n（%s）" % exc)
    try:
        devs = sd.query_devices()
        default_in = sd.default.device[0]
    except Exception as exc:
        return [], "无法枚举音频设备：%s" % exc
    out = []
    for i, d in enumerate(devs):
        try:
            ch = int(d.get("max_input_channels", 0))
        except Exception:
            ch = 0
        if ch <= 0:
            continue
        out.append({
            "index": i,
            "name": str(d.get("name", "设备 %d" % i)),
            "channels": ch,
            "samplerate": int(d.get("default_samplerate", 44100) or 44100),
            "default": (i == default_in),
        })
    return out, ""


def list_audio_outputs():
    try:
        import sounddevice as sd
        devs = sd.query_devices()
        return [{"index": i, "name": str(d.get("name", i))}
                for i, d in enumerate(devs)
                if int(d.get("max_output_channels", 0)) > 0], ""
    except Exception as exc:
        return [], ("音频输出需要 sounddevice 及其自带的 PortAudio 库：\n"
                    "  python -m pip install sounddevice\n（%s）" % exc)
    except Exception as exc:
        return [], "无法枚举音频设备：%s" % exc


def list_midi_inputs():
    """返回 (设备名列表, 说明)。"""
    try:
        import mido
    except ImportError:
        return [], "MIDI 输入需要 mido：python -m pip install mido python-rtmidi"
    try:
        return list(mido.get_input_names()), ""
    except Exception as exc:
        return [], ("无法枚举 MIDI 输入设备（通常缺少 python-rtmidi）：\n"
                    "  python -m pip install python-rtmidi\n（%s）" % exc)


def midi_input_ready():
    try:
        import mido
    except ImportError:
        return False, "缺少 mido 库：python -m pip install mido"
    try:
        names = mido.get_input_names()
    except Exception as exc:
        return False, "MIDI 输入不可用：%s" % exc
    if not names:
        return False, "系统里没有找到 MIDI 输入设备（接上键盘后点“刷新设备”再试）"
    return True, "可用 MIDI 输入：%s" % "、".join(names)


# ----------------------------------------------------------------------------
# 音频录音
# ----------------------------------------------------------------------------
class AudioRecorder(object):
    """把麦克风/线路输入录进内存，停止时返回 float32 (帧, 声道) 与采样率。"""

    def __init__(self, device=None, channels=2, samplerate=44100):
        self.device = device
        self.channels = max(1, int(channels))
        self.samplerate = int(samplerate)
        self.error = ""
        self._sd = None
        self._stream = None
        self._chunks = []
        self._lock = threading.Lock()
        self._recording = False
        try:
            import sounddevice as sd
            self._sd = sd
        except Exception as exc:
            self.error = ("音频录音需要 sounddevice 及其自带的 PortAudio 库：\n"
                          "  python -m pip install sounddevice\n（%s）" % exc)

    @property
    def available(self):
        return self._sd is not None

    @property
    def recording(self):
        return self._recording

    def start(self):
        if self._sd is None:
            raise RecordError(self.error or "音频录音不可用")
        with self._lock:
            self._chunks = []
        self._recording = True
        try:
            self._stream = self._sd.InputStream(
                device=self.device, channels=self.channels,
                samplerate=self.samplerate, callback=self._callback)
            self._stream.start()
        except Exception as exc:
            self._recording = False
            self._stream = None
            raise RecordError("无法开始音频录音：%s" % exc)
        return True

    def _callback(self, indata, frames, time_info, status):
        with self._lock:
            self._chunks.append(np.array(indata, dtype=np.float32))

    def stop(self):
        """停止并返回 (float32 (帧, 声道), 采样率)。"""
        self._recording = False
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        with self._lock:
            chunks = list(self._chunks)
            self._chunks = []
        if not chunks:
            return np.zeros((0, self.channels), dtype=np.float32), self.samplerate
        data = np.concatenate([c for c in chunks if c.size], axis=0)
        return np.ascontiguousarray(data, dtype=np.float32), self.samplerate

    @property
    def elapsed(self):
        if not self._recording:
            return 0.0
        with self._lock:
            frames = sum(c.shape[0] for c in self._chunks)
        return float(frames) / float(self.samplerate)


# ----------------------------------------------------------------------------
# 电脑键盘（QWERTY）当琴键
# ----------------------------------------------------------------------------
# 键位摆放照着钢琴来：下排白键、上排黑键，A 键就是基准音区的 C。
KBD_KEY_OFFSETS = {
    "a": 0, "w": 1, "s": 2, "e": 3, "d": 4,
    "f": 5, "t": 6, "g": 7, "y": 8, "h": 9, "u": 10, "j": 11,
    "k": 12, "o": 13, "l": 14, "p": 15,
}
KBD_OCTAVE_DOWN = "z"      # 降一个音区
KBD_OCTAVE_UP = "x"        # 升一个音区
KBD_OCTAVE_MIN = 0
KBD_OCTAVE_MAX = 8
KBD_OCTAVE_DEFAULT = 4     # 基准音区：A 键 = C4
KBD_VELOCITY_DEFAULT = 100

# 提示文案里用的键位表
KBD_WHITE_KEYS = "A S D F G H J K L"
KBD_BLACK_KEYS = "W E  T Y U  O P"


def kbd_note(keysym, octave=KBD_OCTAVE_DEFAULT):
    """把电脑键盘按键换成 MIDI 音高；不是琴键或超出音域时返回 None。"""
    key = (keysym or "").strip().lower()
    off = KBD_KEY_OFFSETS.get(key)
    if off is None:
        return None
    try:
        oct_num = int(octave)
    except Exception:
        oct_num = KBD_OCTAVE_DEFAULT
    note = (oct_num + 1) * 12 + off
    if not (0 <= note <= 127):
        return None
    return int(note)


class KeyMessage(object):
    """电脑键盘合成出来的 MIDI 消息：字段跟 mido 的消息一致，够录音器用。"""

    __slots__ = ("type", "channel", "note", "velocity")

    def __init__(self, type_, note=0, velocity=0, channel=0):
        self.type = str(type_)
        self.channel = int(channel)
        self.note = int(note)
        self.velocity = int(velocity)

    def __repr__(self):
        return "KeyMessage(%s, note=%d, velocity=%d)" % (
            self.type, self.note, self.velocity)


# ----------------------------------------------------------------------------
# MIDI 实时演奏录制
# ----------------------------------------------------------------------------
class MidiRecorder(object):
    """接收 MIDI 输入端的消息，按外部时钟记成音符。

    clock 是一个返回"当前绝对秒"的可调用对象（通常传走带的 position），
    音符时间以开始录制的那一刻为原点，因此录出来的片段从 0 秒起算。
    调用方把片段起点设为录制开始时的走带位置即可对齐。
    """

    def __init__(self, device=None, channel=None, clock=None, on_message=None):
        self.device = device
        self.channel_filter = channel
        self.clock = clock or time.perf_counter
        # 每收到一条输入消息就回调一次（调用方用来实时监听发声）
        self.on_message = on_message
        self.origin = 0.0
        self.notes = []
        self.error = ""
        self._port = None
        self._active = {}
        self._recording = False
        self._lock = threading.Lock()

    @property
    def recording(self):
        return self._recording

    def start(self, clock=None, device=None, on_message=None, open_port=True):
        if device is not None:
            self.device = device
        if on_message is not None:
            self.on_message = on_message
        if clock is not None:
            self.clock = clock
        if not open_port:
            # 纯电脑键盘弹奏：一个硬件端口都不开，音符全靠 feed_message 送进来
            with self._lock:
                self.notes = []
                self._active = {}
            self.origin = float(self.clock())
            self._recording = True
            return True
        try:
            import mido
        except ImportError:
            raise RecordError("MIDI 录制需要 mido：python -m pip install mido python-rtmidi")
        try:
            names = mido.get_input_names()
        except Exception as exc:
            raise RecordError(
                "无法枚举 MIDI 输入设备（通常缺少 python-rtmidi）：\n"
                "  python -m pip install python-rtmidi\n（%s）" % exc)
        if not names:
            raise RecordError("系统里没有找到 MIDI 输入设备，请接上键盘后刷新设备。")
        target = self.device if self.device in names else names[0]

        with self._lock:
            self.notes = []
            self._active = {}
        self.origin = float(self.clock())
        self._port = mido.open_input(target, callback=self._on_message)
        self._recording = True
        return True

    def _on_message(self, msg):
        if not self._recording:
            return
        cb = self.on_message
        if cb is not None:
            try:
                cb(msg)
            except Exception:
                pass
        tp = getattr(msg, "type", "")
        if tp not in ("note_on", "note_off"):
            return
        ch = int(getattr(msg, "channel", 0))
        if self.channel_filter is not None and ch != int(self.channel_filter):
            return
        t = float(self.clock()) - self.origin
        note = int(msg.note)
        vel = int(getattr(msg, "velocity", 0))
        key = (ch, note)
        with self._lock:
            if tp == "note_on" and vel > 0:
                self._active[key] = (t, vel)
            else:
                if key in self._active:
                    st, v = self._active.pop(key)
                    self.notes.append(Note(note, st, max(0.01, t - st), v))
                else:
                    self.notes.append(Note(note, max(0.0, t - 0.05), 0.05, 80))

    def stop(self):
        """停止录制并返回 (音符列表, 录制时长)。"""
        self._recording = False
        if self._port is not None:
            try:
                self._port.close()
            except Exception:
                pass
            self._port = None
        end = float(self.clock()) - self.origin
        with self._lock:
            for (ch, note), (st, vel) in self._active.items():
                self.notes.append(Note(note, st, max(0.01, end - st), vel))
            self._active = {}
            notes = list(self.notes)
        notes.sort(key=lambda n: (n.start, n.pitch))
        return notes, max(0.0, end)

    def feed_message(self, msg):
        """把一条 MIDI 消息当成本机键盘输入处理（自测 / 脚本喂数据用）。"""
        self._on_message(msg)

    def cancel(self):
        self._recording = False
        if self._port is not None:
            try:
                self._port.close()
            except Exception:
                pass
            self._port = None
        with self._lock:
            self.notes = []
            self._active = {}
