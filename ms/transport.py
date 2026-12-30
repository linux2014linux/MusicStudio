# -*- coding: utf-8 -*-
"""走带引擎：实时播放、暂停、定位、循环，以及播放中替换事件表。

输出后端（OutputBackend）负责真正的发声，有两种：
- SoundFontBackend：用 SF2 音色库直接发声（不依赖系统 MIDI 音源）；
- SystemMidiBackend：把消息发给系统 MIDI 输出设备（Windows 上的 GS 波表音源）。

Transport 只管时间与事件调度，不依赖 Tkinter；通知通过 notify 回调抛出，
由界面层放进队列后轮询，保证线程安全。
"""

import threading
import time

from .model import MidiClip, AudioClip, DRUM_CHANNEL
from .synth import SoundFontSynth, SF2Error, find_drum_preset
from . import realtime


# ----------------------------------------------------------------------------
# 输出后端
# ----------------------------------------------------------------------------
class OutputBackend(object):
    name = "后端"
    kind = "generic"

    def open(self):
        raise NotImplementedError

    def close(self):
        pass

    def note_on(self, channel, pitch, velocity=100):
        pass

    def note_off(self, channel, pitch):
        pass

    def control_change(self, channel, control, value):
        pass

    def program_change(self, channel, program, bank_msb=0, bank_lsb=0):
        pass

    def all_notes_off(self):
        for ch in range(16):
            self.control_change(ch, 123, 0)

    @property
    def opened(self):
        return False


class SoundFontBackend(OutputBackend):
    """用内置合成器发声：能加载 .sf2，音色不受 GM 表限制。"""

    kind = "sf2"

    def __init__(self, sf2_path, gain=1.0, sample_rate=44100, driver="",
                 drum_preset=None, reverb=None, audio_device=None):
        # sf2_path 可以是单个路径，也可以是路径列表（并列多个音色库）
        self.sf2_path = sf2_path
        self.gain = float(gain)
        self.sample_rate = int(sample_rate)
        self.driver = driver or ""
        self.drum_preset = drum_preset
        self.reverb = reverb
        self.audio_device = audio_device
        self.synth = None
        self.live = None
        self.audio_driver = ""
        self.effect_error = ""      # 实时效果（混响/气声）起不来的原因，空=一切正常

    def open(self):
        if self.reverb is not None:
            # 要加混响就得自己取音频：合成器只出干声，混响叠在音频流上，
            # 再交给系统声卡，这样听到的和导出的走的是同一套效果
            try:
                self.live = realtime.LiveSynth(
                    self.sf2_path, sample_rate=self.sample_rate, gain=self.gain,
                    drum_preset=self.drum_preset, reverb=self.reverb,
                    device=self.audio_device).open()
                self.audio_driver = ("内置合成器 + 演奏效果（%s）"
                                     % self.live.audio_driver)
                return self
            except Exception as exc:
                # 系统音频输出起不来就退回合成器自带的音频驱动：
                # 听得到、没有混响，总比整条轨都不出声强；
                # 但要记下原因，由界面照实告诉用户「为什么听不到效果」
                self.effect_error = str(exc)
                try:
                    if self.live is not None:
                        self.live.close()
                except Exception:
                    pass
                self.live = None
        self.synth = SoundFontSynth(
            self.sf2_path, sample_rate=self.sample_rate, gain=self.gain,
            offline=False, driver=self.driver, drum_preset=self.drum_preset)
        self.audio_driver = self.synth.audio_driver
        return self

    @property
    def sink(self):
        """真正在发声的那个对象：带效果的内置合成器，或合成器本身。"""
        return self.live if self.live is not None else self.synth

    @property
    def opened(self):
        sink = self.sink
        return sink is not None and sink.opened

    @property
    def effect_note(self):
        """实时效果没接上时给用户看的一句话（正常时为空）。"""
        if not self.effect_error:
            return ""
        return ("演奏效果（混响与气声）没能接上，听到的是干声：%s。"
                "导出音频不受影响，照样带效果" % self.effect_error)

    def close(self):
        for obj in (self.live, self.synth):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
        self.live = None
        self.synth = None

    def set_effect(self, reverb):
        """换一套演奏效果参数（播放中也能立刻生效）。"""
        self.reverb = reverb
        if self.live is not None:
            self.live.set_reverb(reverb)

    def note_on(self, channel, pitch, velocity=100):
        sink = self.sink
        if sink is not None:
            sink.note_on(channel, pitch, velocity)

    def note_off(self, channel, pitch):
        sink = self.sink
        if sink is not None:
            sink.note_off(channel, pitch)

    def control_change(self, channel, control, value):
        sink = self.sink
        if sink is not None:
            sink.control_change(channel, control, value)

    @property
    def paths(self):
        if isinstance(self.sf2_path, (list, tuple)):
            return [p for p in self.sf2_path if p]
        return [self.sf2_path] if self.sf2_path else []

    def program_change(self, channel, program, bank_msb=0, bank_lsb=0):
        return self.program_change_index(channel, program, bank_msb, bank_lsb, 0)

    def program_change_index(self, channel, program, bank_msb=0, bank_lsb=0,
                             index=0):
        """按指定的音色库序号给通道换音色。"""
        sink = self.sink
        if sink is None:
            return
        try:
            sink.program_select(channel, int(bank_msb), int(program),
                                index=int(index))
        except SF2Error:
            try:
                sink.program_select(channel, 0, int(program), index=int(index))
            except SF2Error:
                pass

    def all_notes_off(self):
        sink = self.sink
        if sink is not None:
            sink.all_notes_off()

    def set_gain(self, gain):
        sink = self.sink
        if sink is not None and hasattr(sink, "set_gain"):
            sink.set_gain(gain)


class SystemMidiBackend(OutputBackend):
    """把消息交给系统 MIDI 输出设备（Windows 自带 GS 波表音源走这条路）。"""

    kind = "system"

    def __init__(self, device=None):
        self.device = device
        self.port = None
        self._mido = None

    @staticmethod
    def list_devices():
        try:
            import mido
        except ImportError:
            return []
        try:
            return list(mido.get_output_names())
        except Exception:
            return []

    def open(self):
        try:
            import mido
        except ImportError:
            raise SF2Error("缺少 mido 库，无法使用系统 MIDI 音源：\n"
                           "  python -m pip install mido python-rtmidi")
        self._mido = mido
        try:
            names = mido.get_output_names()
        except Exception as exc:
            raise SF2Error(
                "无法枚举系统 MIDI 输出设备（通常缺少 python-rtmidi）：\n"
                "  python -m pip install python-rtmidi\n（%s）" % exc)
        if not names:
            raise SF2Error("系统里没有找到 MIDI 输出设备（Windows 正常应有 GS 波表音源）。")
        target = self.device if self.device in names else names[0]
        self.port = mido.open_output(target)
        self.device = target
        return self

    @property
    def opened(self):
        return self.port is not None

    def close(self):
        if self.port is not None:
            try:
                self.port.close()
            except Exception:
                pass
            self.port = None

    def _send(self, **kwargs):
        if self.port is None:
            return
        try:
            self.port.send(self._mido.Message(**kwargs))
        except Exception:
            pass

    def note_on(self, channel, pitch, velocity=100):
        self._send(type="note_on", channel=int(channel), note=int(pitch),
                   velocity=max(1, min(127, int(velocity))))

    def note_off(self, channel, pitch):
        self._send(type="note_off", channel=int(channel), note=int(pitch), velocity=0)

    def control_change(self, channel, control, value):
        self._send(type="control_change", channel=int(channel), control=int(control),
                   value=max(0, min(127, int(value))))

    def program_change(self, channel, program, bank_msb=0, bank_lsb=0):
        if bank_msb or bank_lsb:
            self.control_change(channel, 0, bank_msb)
            self.control_change(channel, 32, bank_lsb)
        self._send(type="program_change", channel=int(channel),
                   program=max(0, min(127, int(program))))

    def all_notes_off(self):
        for ch in range(16):
            self.control_change(ch, 123, 0)


class HybridBackend(OutputBackend):
    """系统预设音色（系统 MIDI 音源）与自定义音色库（内置合成器）同时在线。

    每条通道由 routes 指定走哪条后端：("system", 0) 用系统 GM 音源，
    ("sf2", 库序号) 用第几个追加的音色库。某条后端起不来时自动只留能用的那条，
    两条都起不来才报错。
    """

    kind = "hybrid"

    def __init__(self, sf2_paths=None, gain=1.0, sample_rate=44100,
                 drum_preset=None, routes=None, driver="", system_device=None,
                 need_system=None, need_sf2=None, reverb=None):
        self.paths = [p for p in list(sf2_paths or []) if p]
        self.gain = float(gain)
        self.sample_rate = int(sample_rate)
        self.drum_preset = drum_preset
        self.driver = driver or ""
        self.system_device = system_device
        self.reverb = reverb
        self.routes = dict(routes or {})
        self.sys = None
        self.sf = None
        self.problems = []
        if need_system is None:
            need_system = (any(src == "system" for src, _i in self.routes.values())
                           or not self.routes)
        if need_sf2 is None:
            need_sf2 = (any(src == "sf2" for src, _i in self.routes.values())
                        or not self.routes)
        self.need_system = bool(need_system)
        self.need_sf2 = bool(need_sf2) and bool(self.paths)

    def set_routes(self, routes):
        self.routes = dict(routes or {})

    @property
    def effect_note(self):
        return getattr(self.sf, "effect_note", "") if self.sf is not None else ""

    def set_effect(self, reverb):
        """换演奏效果参数：只有内置合成器那条路吃得到（系统音源加不了效果）。"""
        self.reverb = reverb
        if self.sf is not None:
            self.sf.set_effect(reverb)

    @property
    def opened(self):
        return ((self.sf is not None and self.sf.opened)
                or (self.sys is not None and self.sys.opened))

    def open(self):
        self.problems = []
        if self.need_sf2:
            try:
                self.sf = SoundFontBackend(
                    self.paths, gain=self.gain, sample_rate=self.sample_rate,
                    driver=self.driver, drum_preset=self.drum_preset,
                    reverb=self.reverb).open()
            except Exception as exc:
                self.sf = None
                self.problems.append("自定义音色库起不来：%s" % exc)
        if self.need_system:
            try:
                self.sys = SystemMidiBackend(self.system_device).open()
            except Exception as exc:
                self.sys = None
                self.problems.append("系统音源起不来：%s" % exc)
        if self.sf is None and self.sys is None:
            raise SF2Error("系统音源与内置合成器都没能启动。\n%s"
                           % "；".join(self.problems))
        return self

    def close(self):
        for sub in (self.sf, self.sys):
            if sub is not None:
                try:
                    sub.close()
                except Exception:
                    pass
        self.sf = None
        self.sys = None

    def _target(self, channel):
        """返回 (子后端, 库序号)。"""
        ch = int(channel)
        src, idx = self.routes.get(ch, ("system", 0))
        if src == "sf2" and self.sf is not None:
            return self.sf, int(idx)
        if self.sys is not None:
            return self.sys, 0
        if self.sf is not None:
            return self.sf, int(idx)
        return None, 0

    def note_on(self, channel, pitch, velocity=100):
        sub, _i = self._target(channel)
        if sub is not None:
            sub.note_on(channel, pitch, velocity)

    def note_off(self, channel, pitch):
        sub, _i = self._target(channel)
        if sub is not None:
            sub.note_off(channel, pitch)

    def control_change(self, channel, control, value):
        sub, _i = self._target(channel)
        if sub is not None:
            sub.control_change(channel, control, value)

    def program_change(self, channel, program, bank_msb=0, bank_lsb=0):
        sub, idx = self._target(channel)
        if sub is None:
            return
        if sub is self.sf:
            sub.program_change_index(channel, program, bank_msb, bank_lsb, idx)
        else:
            sub.program_change(channel, program, bank_msb, bank_lsb)

    def all_notes_off(self):
        for sub in (self.sf, self.sys):
            if sub is not None:
                try:
                    sub.all_notes_off()
                except Exception:
                    pass

    def describe(self):
        parts = []
        if self.sf is not None:
            parts.append("自定义音色库 %d 个" % len(self.paths))
        if self.sys is not None:
            parts.append("系统 MIDI 音源（%s）"
                         % (getattr(self.sys, "device", None) or "默认设备"))
        if self.problems:
            parts.append("；".join(self.problems))
        return "、".join(parts) if parts else "未发声"


# ----------------------------------------------------------------------------
# 音频轨实时播放（可选依赖 sounddevice）
# ----------------------------------------------------------------------------
class AudioPlayer(object):
    """把预渲染好的音频轨混合缓冲从头播放，支持从任意位置开始。"""

    def __init__(self):
        self.available = False
        self.error = ""
        self._sd = None
        self._stream = None
        self._buffer = None
        self._rate = 0
        self._pos = 0
        self._lock = threading.Lock()
        try:
            import sounddevice as sd
            self._sd = sd
            self.available = True
        except Exception as exc:
            self.error = ("音频轨实时播放需要 sounddevice 及其自带的 PortAudio 库：\n"
                          "  python -m pip install sounddevice（导出文件不需要它）\n（%s）" % exc)

    def load(self, samples, sample_rate):
        with self._lock:
            if samples is None:
                self._buffer = None
                return
            self._buffer = samples
            self._rate = int(sample_rate)

    def start(self, position=0.0):
        if not self.available or self._buffer is None:
            return False
        with self._lock:
            self._pos = max(0, int(round(position * self._rate)))
        try:
            self._stream = self._sd.OutputStream(
                samplerate=self._rate, channels=min(2, self._buffer.shape[1]),
                blocksize=1024, callback=self._callback)
            self._stream.start()
            return True
        except Exception as exc:
            self.error = "音频轨输出失败：%s" % exc
            self._stream = None
            return False

    def _callback(self, outdata, frames, time_info, status):
        with self._lock:
            if self._buffer is None:
                outdata[:] = 0
                return
            start = self._pos
            end = start + frames
            chunk = self._buffer[start:end]
            got = chunk.shape[0]
            outdata[:got] = chunk
            if got < frames:
                outdata[got:] = 0
            self._pos = end

    def stop(self):
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None

    def seek(self, position):
        with self._lock:
            self._pos = max(0, int(round(position * self._rate)))


# ----------------------------------------------------------------------------
# 走带
# ----------------------------------------------------------------------------
class Transport(object):
    """播放线程 + 事件调度。

    notify 回调会收到形如 {"type": "position", "position": 1.23} 或
    {"type": "event", "kind": "on", "channel": 0, "pitch": 60} 的消息。
    """

    def __init__(self, backend, notify=None, audio_player=None):
        self.backend = backend
        self.audio_player = audio_player
        self._notify = notify or (lambda **kw: None)
        self._lock = threading.RLock()
        self._thread = None
        self._stop = threading.Event()
        self._events = []
        self._version = 0
        self._applied = -1
        self._position = 0.0
        self._speed = 1.0
        self._loop = None
        self._end_time = 16.0
        self._playing = False
        self._state = "stop"          # stop / play / pause
        self._generation = 0
        self._hold = 0.0
        self._has_notes = False      # 事件表里是否有真正要发声的音符
        self._tail = 0.0             # 播完后再留多久让余韵响完（真实秒，与速度无关）

    # ---- 状态 ----
    @property
    def state(self):
        return self._state

    @property
    def playing(self):
        return self._playing

    @property
    def position(self):
        with self._lock:
            return self._position

    @property
    def speed(self):
        return self._speed

    @property
    def tail(self):
        """播完后留给余韵的秒数。"""
        return self._tail

    def set_events(self, events, end_time=None, tail=None):
        """整体设置事件表（停止状态下用）。tail=播完后留给余韵的秒数。"""
        with self._lock:
            self._events = list(events or [])
            self._has_notes = any(e[3] == "on" for e in self._events)
            self._version += 1
            if end_time is not None:
                self._end_time = float(end_time)
            if tail is not None:
                self._tail = max(0.0, float(tail))

    def replace_events(self, events, end_time=None, position=None, tail=None):
        """播放中替换事件表：只影响当前位置之后，位置保持不变。"""
        with self._lock:
            self._events = list(events or [])
            self._has_notes = any(e[3] == "on" for e in self._events)
            self._version += 1
            if end_time is not None:
                self._end_time = float(end_time)
            if position is not None:
                self._position = float(position)
            if tail is not None:
                self._tail = max(0.0, float(tail))

    def set_audio_buffer(self, samples, sample_rate):
        if self.audio_player is not None:
            self.audio_player.load(samples, sample_rate)

    # ---- 播放控制 ----
    def play(self, start=None, speed=None, loop=None, end_time=None, tail=None):
        self._stop_thread()
        with self._lock:
            if start is not None:
                self._position = float(start)
            if speed is not None:
                self._speed = max(0.05, float(speed))
            self._loop = loop
            if end_time is not None:
                self._end_time = float(end_time)
            if tail is not None:
                self._tail = max(0.0, float(tail))
            pos = self._position
        self._open_backend()
        self.backend.all_notes_off()
        self._stop.clear()
        self._generation += 1
        self._playing = True
        self._state = "play"
        self._thread = threading.Thread(target=self._run, args=(self._generation,),
                                        daemon=True)
        self._thread.start()
        if self.audio_player is not None and self.audio_player.available:
            self.audio_player.start(pos)
        self._emit(type="state", state="play", position=pos)
        return True

    def _open_backend(self):
        if not self.backend.opened:
            self.backend.open()

    def _stop_thread(self, timeout=1.0):
        self._stop.set()
        th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout)
        self._thread = None

    def pause(self):
        """暂停：保留当前位置，声音干净收掉。"""
        pos = self.position
        self._stop_thread()
        self._playing = False
        self._state = "pause"
        self.backend.all_notes_off()
        if self.audio_player is not None:
            self.audio_player.stop()
        with self._lock:
            self._position = pos
        self._emit(type="state", state="pause", position=pos, keep_position=True)
        return pos

    def stop(self, keep_position=True):
        """停止：默认同样停在当前位置（只有整首播完才归零）。"""
        pos = self.position if keep_position else 0.0
        self._stop_thread()
        self._playing = False
        self._state = "stop"
        self.backend.all_notes_off()
        if self.audio_player is not None:
            self.audio_player.stop()
        with self._lock:
            self._position = pos
        self._emit(type="state", state="stop", position=pos, keep_position=keep_position)
        return pos

    def seek(self, position, resume=None):
        """定位；若当时在播放，则从新位置接着播。"""
        was_playing = self._playing
        pos = max(0.0, float(position))
        self._stop_thread()
        with self._lock:
            self._position = pos
        self.backend.all_notes_off()
        if self.audio_player is not None:
            self.audio_player.stop()
        if was_playing and (resume is None or resume):
            self.play(start=pos)
            return True
        self._playing = False
        self._state = "pause" if was_playing else "stop"
        self._emit(type="position", position=pos)
        return False

    def set_speed(self, speed):
        """变速：保持当前位置，继续播。"""
        was = self._playing
        pos = self.position
        self._stop_thread()
        with self._lock:
            self._speed = max(0.05, float(speed))
            self._position = pos
        if was:
            self.play(start=pos)
        return self._speed

    def close(self):
        self._stop_thread()
        try:
            self.backend.close()
        except Exception:
            pass
        if self.audio_player is not None:
            self.audio_player.stop()

    # ---- 线程主体 ----
    def _first_index(self, position):
        """二分找到第一个时间 >= position 的事件下标。"""
        lo, hi = 0, len(self._events)
        while lo < hi:
            mid = (lo + hi) // 2
            if self._events[mid][0] < position:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def _resume_sustained(self, position, idx):
        """把跨越当前位置、已经开始的长音补发出去，避免换表后断音。"""
        started = {}
        for j in range(idx):
            e = self._events[j]
            if e[3] == "on":
                started[(e[4], e[5])] = e
            elif e[3] == "off":
                started.pop((e[4], e[5]), None)
        for key, e in started.items():
            self._dispatch(e)

    def _resend_programs(self, position, idx):
        """补发当前位置之前最后一条换音色与音量/声像消息，避免换表或循环回跳后状态丢失。"""
        last = {}
        for j in range(idx):
            e = self._events[j]
            if e[3] == "prog":
                last[("prog", e[4])] = e
            elif e[3] == "cc":
                last[("cc", e[4], e[5])] = e
        for e in last.values():
            self._dispatch(e)

    def _dispatch(self, event):
        kind = event[3]
        if kind == "on":
            self.backend.note_on(event[4], event[5], event[6])
            self._emit(type="event", kind="on", channel=event[4], pitch=event[5])
        elif kind == "off":
            self.backend.note_off(event[4], event[5])
            self._emit(type="event", kind="off", channel=event[4], pitch=event[5])
        elif kind == "prog":
            self.backend.program_change(event[4], event[5], event[6], event[7])
        elif kind == "cc":
            self.backend.control_change(event[4], event[5], event[6])

    def _emit(self, **kw):
        try:
            self._notify(kw)
        except Exception:
            pass

    def _run(self, generation):
        backend = self.backend
        with self._lock:
            pos = self._position
            speed = self._speed
            loop = self._loop
            end_time = self._end_time
            applied = self._version
        start_wall = time.perf_counter()
        idx = self._first_index(pos)
        self._resume_sustained(pos, idx)
        self._resend_programs(pos, idx)
        last_notify = 0.0
        base_pos = pos
        tail_start = None            # 进入末尾余韵段的时刻（真实秒）

        while not self._stop.is_set():
            if generation != self._generation:
                return
            now = time.perf_counter()
            pos = base_pos + (now - start_wall) * speed

            if applied != self._version and self._playing:
                # 事件表被换掉了：收掉所有音、重新对齐、位置保持不变
                backend.all_notes_off()
                with self._lock:
                    applied = self._version
                    pos = self._position
                    speed = self._speed
                    end_time = self._end_time
                start_wall = time.perf_counter()
                base_pos = pos
                tail_start = None
                idx = self._first_index(pos)
                self._resume_sustained(pos, idx)
                self._resend_programs(pos, idx)
                continue

            while idx < len(self._events) and self._events[idx][0] <= pos:
                self._dispatch(self._events[idx])
                idx += 1

            if loop and loop[1] > loop[0] and pos >= loop[1]:
                backend.all_notes_off()
                with self._lock:
                    self._position = loop[0]
                start_wall = time.perf_counter()
                base_pos = loop[0]
                idx = self._first_index(loop[0])
                self._resume_sustained(loop[0], idx)
                self._resend_programs(loop[0], idx)
                self._emit(type="loop", position=loop[0])
                continue

            if pos < end_time:
                tail_start = None

            # 所有音轨放完、后面不再有新音符时：先让余韵自然响完，再自动暂停。
            # 播放头停在末尾（end_time），不再跳回 0——避免“播完突然回到最开头”。
            # 工程里连一条起音都没有时不判播完：一直走，等用户自己停止。
            if self._has_notes and pos >= end_time:
                # 到末尾先别收声：音色库的释放与演奏效果的尾巴还要响一小会儿。
                # 一到末尾就 All Notes Off 会把最后一个音的余韵当场掐掉，
                # 听起来就是“时长一结束立马断音”。这里按真实时间等够 _tail 秒。
                if tail_start is None:
                    tail_start = now
                if self._tail > 0.0 and (now - tail_start) < self._tail:
                    with self._lock:
                        self._position = float(end_time)
                    if now - last_notify >= 0.02:
                        last_notify = now
                        self._emit(type="position", position=float(end_time))
                    time.sleep(0.004)
                    continue
                backend.all_notes_off()
                with self._lock:
                    self._position = float(end_time)
                self._playing = False
                self._state = "pause"
                self._emit(type="position", position=float(end_time))
                self._emit(type="state", state="pause",
                           position=float(end_time), keep_position=True, auto=True)
                self._emit(type="finished", position=float(end_time), auto=True)
                return

            with self._lock:
                self._position = pos
            if now - last_notify >= 0.02:
                last_notify = now
                self._emit(type="position", position=pos)

            time.sleep(0.004)

        # 被主动停止：保留位置，声音收干净
        backend.all_notes_off()


def total_note_count(project):
    n = 0
    for tr in project.tracks:
        for c in tr.clips:
            if getattr(c, "muted", False):
                continue
            if isinstance(c, MidiClip):
                n += len([x for x in c.notes if x.enabled])
    return n
