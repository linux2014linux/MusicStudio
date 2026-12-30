# -*- coding: utf-8 -*-
"""实时发声：程序内渲染 + 系统音频输出，中间串上演奏效果的混响。

思路：不让合成器自己驱动声卡，而是把它建为离线渲染（offline=True），
在一个音频回调里逐块向它要音频，过了混响再交给系统声卡。
这样实时播放和导出音频走的是同一套效果器与同一套参数——「听到的就是导出的」。

声卡输出用 sounddevice（与音频轨实时播放是同一个可选依赖）。拿不到它，
或者声卡打不开时，调用方退回合成器自带的音频输出，并把原因照实告诉用户。
"""

import numpy as np

from . import fx
from .synth import SoundFontSynth


class LiveError(Exception):
    """实时发声起不来（多半是音频输出组件缺失或声卡打不开）。"""


def available():
    """系统音频输出（sounddevice）是否可用。"""
    try:
        import sounddevice  # noqa: F401
    except Exception:
        return False
    return True


def _sounddevice():
    import sounddevice
    return sounddevice


class LiveSynth(object):
    """一块实时发声的音频流：合成器渲染 → 演奏效果 → 声卡。"""

    def __init__(self, soundfonts=None, sample_rate=44100, gain=1.0,
                 drum_preset=None, reverb=None, block=fx.BLOCK, latency="low",
                 device=None):
        self.sample_rate = int(sample_rate)
        self.block = int(block) if int(block) > 0 else fx.BLOCK
        self.latency = latency
        self.device = device
        self.reverb = reverb
        self.breath = fx.BreathLayer(self.sample_rate)
        self.stream = None
        self.audio_driver = "程序内渲染 + 系统音频输出"
        self.synth = SoundFontSynth(
            soundfonts, sample_rate=self.sample_rate, gain=float(gain),
            offline=True, preset=None, drum_preset=drum_preset)

    # ---- 开关 ----
    def open(self):
        if not available():
            raise LiveError("系统音频输出组件不可用（未安装 sounddevice）")
        sd = _sounddevice()
        try:
            self.stream = sd.OutputStream(
                samplerate=float(self.sample_rate), channels=2, dtype="float32",
                blocksize=self.block, latency=self.latency, device=self.device,
                callback=self._callback)
            self.stream.start()
        except Exception as exc:
            try:
                if self.stream is not None:
                    self.stream.close()
            except Exception:
                pass
            self.stream = None
            raise LiveError("系统音频输出打不开：%s" % exc)
        return True

    def close(self):
        stream = self.stream
        self.stream = None
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass
        try:
            self.synth.close()
        except Exception:
            pass

    @property
    def opened(self):
        return self.stream is not None

    def set_reverb(self, reverb):
        """换一套混响参数（播放中改设置也能立即生效）。"""
        self.reverb = reverb
        if self.reverb is not None:
            self.reverb.reset()

    # ---- 取音频 ----
    def render(self, frames):
        """拉取 frames 帧音频（干信号已经过混响）；不依赖声卡，便于自测。"""
        audio = self.synth.render(int(frames))
        air = self.breath.render(int(frames))
        if air.shape[0]:
            # 气流噪声先叠上，再一起进混响：导出也是这个次序
            audio = audio + air[:, None]
        if self.reverb is not None:
            audio = self.reverb.process(audio)
        return np.ascontiguousarray(audio, dtype=np.float32)

    def _callback(self, outdata, frames, time_info, status):
        try:
            audio = self.render(frames)
        except Exception:
            audio = np.zeros((frames, 2), dtype=np.float32)
        np.clip(audio, -1.0, 1.0, out=audio)
        try:
            outdata[:] = audio
        except Exception:
            outdata[:] = audio.reshape(outdata.shape)

    # ---- 事件（转发给合成器） ----
    def note_on(self, channel, pitch, velocity=100):
        self.synth.note_on(channel, pitch, velocity)
        self.breath.note_on(channel, pitch, velocity)

    def note_off(self, channel, pitch):
        self.synth.note_off(channel, pitch)
        self.breath.note_off(channel, pitch)

    def control_change(self, channel, control, value):
        self.synth.control_change(channel, control, value)
        if int(control) == 2:
            self.breath.set_amount(channel, value)

    def program_select(self, channel, bank, program, index=0):
        self.synth.program_select(channel, bank, program, index)

    def all_notes_off(self):
        self.synth.all_notes_off()
        self.breath.all_notes_off()


def reverb_from_project(project, sample_rate=None, block=fx.BLOCK):
    """按工程设置造一个实时混响；混响关掉或混响量为 0 时返回 None。"""
    if project is None or not bool(getattr(project, "reverb_on", True)):
        return None
    if float(getattr(project, "reverb_wet", 0.0) or 0.0) <= 0.0:
        return None
    sr = int(sample_rate or getattr(project, "sample_rate", 44100) or 44100)
    return fx.StreamReverb(
        room=getattr(project, "reverb_room", fx.DEFAULT_ROOM),
        damp=getattr(project, "reverb_damp", fx.DEFAULT_DAMP),
        width=getattr(project, "reverb_width", fx.DEFAULT_WIDTH),
        wet=getattr(project, "reverb_wet", fx.DEFAULT_WET),
        hpf=getattr(project, "reverb_hpf", fx.DEFAULT_HPF),
        sr=sr, block=block)


def describe(project):
    """给界面用的一句话说明当前演奏效果。"""
    if project is None:
        return "演奏效果：未设置"
    if not bool(getattr(project, "reverb_on", True)):
        return "演奏效果：混响已关闭"
    room = float(getattr(project, "reverb_room", fx.DEFAULT_ROOM))
    wet = float(getattr(project, "reverb_wet", fx.DEFAULT_WET))
    tail = float(getattr(project, "tail_seconds", 1.5))
    return ("演奏效果：混响开（房间 %.0f%%、混响量 %.0f%%、余韵 %.1f 秒）"
            % (room * 100.0, wet * 100.0, tail))
