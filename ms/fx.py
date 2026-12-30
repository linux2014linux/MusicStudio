# -*- coding: utf-8 -*-
"""演奏效果：混响（余韵）——离线整段卷积与实时分块卷积共用同一套参数与算法。

为什么要自己做，而不是直接用合成器自带的混响：
- 自带混响在不同平台、不同编译的 FluidSynth 上表现差别很大，有的构建里几乎听不出来；
- 更关键的是它的离线取样接口根本不经过效果器，导出的音频一点混响都拿不到，
  于是「听着干、导出更干」。
自己实现可以做到「听到的就是导出的」，参数可调、可回放、可验证。

算法：按参数生成一段脉冲响应（IR：早期反射 + 噪声云 + 指数衰减 + 频域整形，含阻尼低通
与湿声低切），再做卷积混响。早期反射的早晚与疏密随房间大小变化——大房间听上去「远、开阔」，
主要靠的就是这一批离散反射，而不是单把尾巴拉长。
- 离线（导出）：一次整段 FFT 卷积，精确、快。
- 实时（播放）：均匀分段重叠保留法（uniform partitioned overlap-save），
  逐块增量卷积，零延迟，音质与整段卷积一致。

本模块只依赖 numpy，不碰界面，也不碰声音设备。
"""

import numpy as np

BLOCK = 1024                 # 实时分块大小（采样帧）
MIN_ROOM_SECONDS = 0.35      # 房间大小 0 时的混响衰减长度（秒）
MAX_ROOM_SECONDS = 4.20      # 房间大小 1 时的混响衰减长度（秒）
PRE_DELAY_MIN_SECONDS = 0.006   # 房间最小时的预延迟（秒）
PRE_DELAY_MAX_SECONDS = 0.048   # 房间最大时的预延迟（秒）
IR_MARGIN_SECONDS = 0.10        # IR 尾部余量

# 早期反射：房间越大，第一批反射来得越晚、铺得越开、条数越多。
ER_FIRST_MIN = 0.003         # 第一束早期反射的起点（秒，房间最小时）
ER_FIRST_MAX = 0.015         # 第一束早期反射的起点（秒，房间最大时）
ER_SPAN_MIN = 0.030          # 早期反射铺开的跨度（秒，房间最小时）
ER_SPAN_MAX = 0.170          # 早期反射铺开的跨度（秒，房间最大时）
DECAY_60 = 6.9               # 声能衰减 60dB 的换算倍数 ln(1000)
BRIGHT_HZ = 12000.0          # 阻尼 0 时的低通拐点（亮）
DARK_HZ = 1500.0             # 阻尼 1 时的低通拐点（暗）

DEFAULT_ROOM = 0.70
DEFAULT_DAMP = 0.40
DEFAULT_WET = 0.46
DEFAULT_WIDTH = 0.70
DEFAULT_HPF = 120.0

# 界面里直接可用的几个预设：房间大小/阻尼/混响量/宽度/湿声低切。
# 「洞箫·气声余韵」是给吹管类音色用的：房间开到最大附近、混响量给足，
# 收键之后才拖得住一条长余韵。
PRESETS = {
    "关闭": (0.0, 0.0, 0.0, 0.5, 100.0),
    # 小房间：空间近、吸声多（阻尼大所以闷）、混响量适中，尾巴约 1 秒。
    "小房间": (0.18, 0.55, 0.34, 0.55, 140.0),
    # 厅堂：空间大、反射亮（阻尼小）、混响量给足，尾巴约 3.7 秒。
    "厅堂": (0.88, 0.22, 0.66, 1.00, 110.0),
    # 洞箫：房间开到最大、混响量最狠，收键后拖得住一条长余韵。
    "洞箫·气声余韵": (0.96, 0.20, 0.84, 1.00, 180.0),
}


def _clamp(value, lo, hi, default):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return float(default)
    if value != value:            # NaN
        return float(default)
    return min(hi, max(lo, value))


def room_decay(room):
    """房间大小 0~1 → 混响衰减长度（秒）。"""
    room = _clamp(room, 0.0, 1.0, DEFAULT_ROOM)
    return MIN_ROOM_SECONDS + room * (MAX_ROOM_SECONDS - MIN_ROOM_SECONDS)


def pre_delay_seconds(room):
    """房间大小 0~1 → 预延迟（秒）。房间越大，干声与混响之间隔得越远。"""
    room = _clamp(room, 0.0, 1.0, DEFAULT_ROOM)
    return (PRE_DELAY_MIN_SECONDS
            + room * (PRE_DELAY_MAX_SECONDS - PRE_DELAY_MIN_SECONDS))


def ir_frames(room, sr=44100):
    """该房间大小对应的 IR 帧数。"""
    sr = int(sr)
    return max(64, int(round((room_decay(room) + pre_delay_seconds(room)
                              + IR_MARGIN_SECONDS) * sr)))


def build_ir(room=DEFAULT_ROOM, damp=DEFAULT_DAMP, width=DEFAULT_WIDTH,
             hpf=DEFAULT_HPF, sr=44100, seed=20240601):
    """按参数造一段脉冲响应，返回 (帧, 2) 的 float32，左右声道总能量归一到 1。

    总能量归一意味着「混响量」这个旋钮与房间大小无关：房间越大，尾巴铺得越长、
    单点能量越低，整体响度不变。
    """
    sr = int(sr)
    room = _clamp(room, 0.0, 1.0, DEFAULT_ROOM)
    damp = _clamp(damp, 0.0, 1.0, DEFAULT_DAMP)
    width = _clamp(width, 0.0, 1.0, DEFAULT_WIDTH)
    hpf = _clamp(hpf, 20.0, 4000.0, DEFAULT_HPF)

    n = ir_frames(room, sr)
    pre = max(0, min(n - 8, int(round(pre_delay_seconds(room) * sr))))
    m = n - pre
    if m <= 0:
        return np.zeros((n, 2), dtype=np.float32)

    tau = max(1e-3, room_decay(room) / DECAY_60)
    env = np.exp(-np.arange(m, dtype=np.float64) / (tau * sr))
    rng = np.random.default_rng(int(seed) & 0x7FFFFFFF)
    nl = rng.standard_normal(m)
    nr = rng.standard_normal(m)

    # 早期反射：一束束离散脉冲，房间越大来得越晚、铺得越开、条数越多。
    # 幅度压得比后期混响低一档，并给每条的位置加一点抖动，听感上才像「空间」，
    # 而不是一串规律的回声。每束再带两个小抽头，避免听起来像「咔」的一声。
    er = np.zeros(m, dtype=np.float64)
    count = 8 + int(round(room * 10))                      # 8 ~ 18 束
    first = int(round((ER_FIRST_MIN + room * (ER_FIRST_MAX - ER_FIRST_MIN)) * sr))
    span = int(round((ER_SPAN_MIN + room * (ER_SPAN_MAX - ER_SPAN_MIN)) * sr))
    amp = 0.20 + 0.30 * room                               # 大厅堂反射更足
    jit = max(1, span // max(2, count * 2))
    for k in range(count):
        frac = (k / float(max(1, count - 1))) ** 0.8
        pos = int(first + span * frac) + int(rng.integers(-jit, jit + 1))
        if pos < 0 or pos >= m:
            continue
        a = amp * (0.88 ** k) * (-1.0 if k % 2 else 1.0)
        er[pos] += a
        if pos + 1 < m:
            er[pos + 1] += a * 0.5
        if pos + 3 < m:
            er[pos + 3] += a * 0.25

    left = np.zeros(n, dtype=np.float64)
    right = np.zeros(n, dtype=np.float64)
    left[pre:] = env * nl + er
    # 宽度 0 → 左右一样（像单声道混响）；宽度 1 → 左右完全去相关
    right[pre:] = env * (width * nr + (1.0 - width) * nl) + er

    # 频域整形：阻尼低通 + 湿声低切。两者都是线性时不变，写在 IR 上等价于过滤湿信号。
    freq = np.fft.rfftfreq(n, d=1.0 / sr)
    fc = DARK_HZ + (1.0 - damp) * (BRIGHT_HZ - DARK_HZ)
    lowpass = 1.0 / np.sqrt(1.0 + (freq / fc) ** 2)
    highpass = (freq / hpf) / np.sqrt(1.0 + (freq / hpf) ** 2)
    shape = lowpass * highpass
    left = np.fft.irfft(np.fft.rfft(left) * shape, n)
    right = np.fft.irfft(np.fft.rfft(right) * shape, n)

    ir = np.stack([left, right], axis=1).astype(np.float64)
    energy = float(np.sqrt(np.sum(ir ** 2)))
    if energy > 1e-9:
        ir /= energy
    return ir.astype(np.float32)


def convolve_full(signal, ir, block=BLOCK):
    """整段卷积，返回 (len(signal)+len(ir)-1, 通道数) 的 float32。

    用和实时播放同一套分块重叠保留算法：一块一块往前推，块与块之间共享历史，
    这样长曲子的内存只跟一块有关，不随整首长度膨胀；也因此离线结果与实时听到的
    严格一致（只差浮点误差）。
    """
    signal = np.asarray(signal, dtype=np.float32)
    if signal.ndim == 1:
        signal = signal[:, None]
    conv = StreamConvolver(ir, block)
    channels = conv.channels
    if signal.shape[1] != channels:
        if signal.shape[1] == 1:
            signal = np.repeat(signal, channels, axis=1)
        elif signal.shape[1] > channels:
            signal = signal[:, :channels]
        else:
            pad = np.zeros((signal.shape[0], channels - signal.shape[1]),
                           dtype=np.float32)
            signal = np.concatenate([signal, pad], axis=1)

    ir_frames = int(np.asarray(ir).shape[0])
    total = int(signal.shape[0])
    n = total + ir_frames - 1
    out = np.zeros((max(0, n), channels), dtype=np.float32)
    if n <= 0:
        return out

    head_blocks = int(np.ceil(total / float(block))) if total else 0
    tail_blocks = int(np.ceil(ir_frames / float(block)))
    silence = np.zeros((block, channels), dtype=np.float32)
    for b in range(head_blocks + tail_blocks):
        if b < head_blocks:
            piece = signal[b * block:(b + 1) * block]
            if piece.shape[0] < block:
                piece = np.pad(piece, ((0, block - piece.shape[0]), (0, 0)))
        else:
            piece = silence
        y = conv.process_block(piece)
        start = b * block
        if start >= n:
            break
        take = min(block, n - start)
        out[start:start + take] = y[:take]
    return out


class Reverb(object):
    """离线混响：整段卷积，用于导出音频。"""

    def __init__(self, room=DEFAULT_ROOM, damp=DEFAULT_DAMP,
                 width=DEFAULT_WIDTH, wet=DEFAULT_WET, hpf=DEFAULT_HPF,
                 sr=44100):
        self.sr = int(sr)
        self.room = _clamp(room, 0.0, 1.0, DEFAULT_ROOM)
        self.damp = _clamp(damp, 0.0, 1.0, DEFAULT_DAMP)
        self.width = _clamp(width, 0.0, 1.0, DEFAULT_WIDTH)
        self.wet = _clamp(wet, 0.0, 1.0, DEFAULT_WET)
        self.hpf = _clamp(hpf, 20.0, 4000.0, DEFAULT_HPF)
        self.ir = build_ir(self.room, self.damp, self.width, self.hpf, self.sr)

    @property
    def tail_frames(self):
        """混响尾巴比干信号多出来的帧数。"""
        return max(0, self.ir.shape[0] - 1)

    def tail_seconds(self):
        return self.ir.shape[0] / float(self.sr)

    def apply(self, mix, wet=None):
        """干信号 + 湿信号；输出比输入长 tail_frames 帧。"""
        mix = np.asarray(mix, dtype=np.float32)
        if mix.ndim == 1:
            mix = mix[:, None]
        wet = self.wet if wet is None else _clamp(wet, 0.0, 1.0, self.wet)
        extra = self.tail_frames
        out = np.zeros((mix.shape[0] + extra, mix.shape[1]), dtype=np.float32)
        out[:mix.shape[0]] += mix
        if wet > 0.0:
            conv = convolve_full(mix, self.ir)
            out += (conv * float(wet)).astype(np.float32)
        return out


class StreamConvolver(object):
    """实时分块卷积：均匀分段重叠保留法，逐块增量、零延迟。

    process_block(x) 的输入输出等长（都是 block 帧），输出与输入时间对齐。
    """

    def __init__(self, ir, block=BLOCK):
        self.block = int(block)
        if self.block <= 0:
            raise ValueError("分块大小必须为正")
        self.fft_n = 2 * self.block
        ir = np.asarray(ir, dtype=np.float64)
        if ir.ndim == 1:
            ir = ir[:, None]
        self.channels = int(ir.shape[1])
        self.parts = max(1, int(np.ceil(ir.shape[0] / float(self.block))))
        self.h = np.zeros((self.parts, self.channels, self.block + 1),
                          dtype=np.complex64)
        for p in range(self.parts):
            seg = ir[p * self.block:(p + 1) * self.block]
            if seg.shape[0] < self.block:
                seg = np.pad(seg, ((0, self.block - seg.shape[0]), (0, 0)))
            self.h[p] = np.fft.rfft(seg, n=self.fft_n, axis=0).T.astype(np.complex64)
        self.reset()

    def reset(self):
        self.hist = np.zeros((self.parts, self.channels, self.block + 1),
                             dtype=np.complex64)
        self.pos = 0
        self.prev = np.zeros((self.block, self.channels), dtype=np.float32)

    def process_block(self, x):
        """x: (block, 通道) → (block, 通道)。"""
        x = np.asarray(x, dtype=np.float32)
        if x.ndim == 1:
            x = x[:, None]
        if x.shape[0] != self.block:
            raise ValueError("分块卷积要求每块恰好 %d 帧，收到 %d 帧"
                             % (self.block, x.shape[0]))
        frame = np.concatenate([self.prev, x], axis=0)
        spec = np.fft.rfft(frame, n=self.fft_n, axis=0).T.astype(np.complex64)
        self.hist[self.pos] = spec
        # 当前块是第 0 段，往前依次对应更早的分段
        idx = (self.pos - np.arange(self.parts)) % self.parts
        acc = (self.hist[idx] * self.h).sum(axis=0)
        self.pos = (self.pos + 1) % self.parts
        self.prev = x
        y = np.fft.irfft(acc, n=self.fft_n, axis=1)
        return np.ascontiguousarray(y[:, self.block:].T, dtype=np.float32)


class StreamReverb(object):
    """实时混响：干信号叠加湿信号，输入输出等长，跨块保持状态。

    不足一整块时先攒着，攒满一块再卷积；因此当调用长度一直是整块时（播放就是这样），
    湿信号与干信号严格对齐。调用长度不是整块时，只会在开头多出不到一块的错位。
    """

    def __init__(self, room=DEFAULT_ROOM, damp=DEFAULT_DAMP,
                 width=DEFAULT_WIDTH, wet=DEFAULT_WET, hpf=DEFAULT_HPF,
                 sr=44100, block=BLOCK):
        self.sr = int(sr)
        self.block = int(block)
        self.room = _clamp(room, 0.0, 1.0, DEFAULT_ROOM)
        self.damp = _clamp(damp, 0.0, 1.0, DEFAULT_DAMP)
        self.width = _clamp(width, 0.0, 1.0, DEFAULT_WIDTH)
        self.wet = _clamp(wet, 0.0, 1.0, DEFAULT_WET)
        self.hpf = _clamp(hpf, 20.0, 4000.0, DEFAULT_HPF)
        self.ir = build_ir(self.room, self.damp, self.width, self.hpf, self.sr)
        self.conv = StreamConvolver(self.ir, self.block)
        self.channels = self.conv.channels
        self.reset()

    def reset(self):
        self.conv.reset()
        self._pending = np.zeros((0, self.conv.channels), dtype=np.float32)
        self._ready = np.zeros((0, self.conv.channels), dtype=np.float32)

    def tail_seconds(self):
        return self.ir.shape[0] / float(self.sr)

    def process(self, x):
        """x: (帧, 通道) → 等长输出（干 + 湿）。"""
        x = np.asarray(x, dtype=np.float32)
        if x.ndim == 1:
            x = x[:, None]
        n, ch = x.shape
        if ch != self.conv.channels:
            if ch == 1:
                x = np.repeat(x, self.conv.channels, axis=1)
            else:
                x = x[:, :self.conv.channels]
            ch = self.conv.channels
        if n == 0:
            return x.copy()

        if self._pending.shape[0]:
            self._pending = np.concatenate([self._pending, x], axis=0)
        else:
            self._pending = np.ascontiguousarray(x)
        while self._pending.shape[0] >= self.block:
            piece = self._pending[:self.block]
            self._pending = self._pending[self.block:]
            wet = self.conv.process_block(piece)
            if self._ready.shape[0]:
                self._ready = np.concatenate([self._ready, wet], axis=0)
            else:
                self._ready = wet

        wet = np.zeros((n, ch), dtype=np.float32)
        if self._ready.shape[0]:
            k = min(n, self._ready.shape[0])
            wet[:k] = self._ready[:k]
            self._ready = self._ready[k:]
        if self.wet > 0.0:
            return x + float(self.wet) * wet
        return x


class SilenceFiller(object):
    """混响尾巴的补零：让最后一块之后继续多跑几块，把尾巴放完。"""

    def __init__(self, reverb, seconds=2.5, sr=44100, block=BLOCK):
        self.reverb = reverb
        self.frames = int(round(max(0.0, float(seconds)) * int(sr)))
        self.block = int(block)

    def blocks(self):
        return int(np.ceil(self.frames / float(self.block))) if self.frames else 0

    def run(self):
        """补零并返回尾巴音频（(帧, 通道)）。"""
        out = []
        n = self.blocks()
        for _ in range(n):
            piece = np.zeros((self.block, self.reverb.conv.channels), dtype=np.float32)
            out.append(self.reverb.process(piece))
        if self.frames and n:
            tail = np.concatenate(out, axis=0)[:self.frames]
        else:
            tail = np.zeros((0, 2), dtype=np.float32)
        return tail


# ---------------------------------------------------------------------------
# 气声：吹管类音色的气流噪声
# ---------------------------------------------------------------------------
BREATH_RMS = 0.13            # 发送量 127、力度 127 时气流噪声的有效值
BREATH_ATTACK_SECONDS = 0.030
BREATH_DECAY_SECONDS = 0.14
BREATH_SUSTAIN = 0.28        # 持续段相对起音峰值的比例
BREATH_RELEASE_SECONDS = 0.13
BREATH_BAND_LOW = 1400.0     # 气流噪声带通下限（Hz）
BREATH_BAND_HIGH = 7000.0    # 气流噪声带通上限（Hz）


def breath_band_shape(freqs, low=BREATH_BAND_LOW, high=BREATH_BAND_HIGH):
    """带通成形曲线：一阶高通 × 一阶低通，与混响 IR 的整形是同一套写法。"""
    hp = (freqs / low) / np.sqrt(1.0 + (freqs / low) ** 2)
    lp = 1.0 / np.sqrt(1.0 + (freqs / high) ** 2)
    return hp * lp


class BreathVoice(object):
    """一个音的气声：带通噪声 + 起音/持续/释放三段包络。

    噪声是流式生成的（每次要多少给多少），离线渲染与实时播放都调用同一个类，
    因此两条通路出来的气声一致。
    """

    def __init__(self, pitch=60, velocity=100, amount=55, sr=44100, seed=1):
        self.sr = int(sr)
        self.pitch = int(pitch)
        self.amount = _clamp(float(amount) / 127.0, 0.0, 1.0, 0.0)
        vel = _clamp(float(velocity) / 127.0, 0.0, 1.0, 0.8)
        self.level = BREATH_RMS * self.amount * vel
        self.n = 0
        self.release_at = None
        self.attack_frames = max(1, int(BREATH_ATTACK_SECONDS * self.sr))
        self.decay_frames = max(1, int(BREATH_DECAY_SECONDS * self.sr))
        self.release_frames = max(1, int(BREATH_RELEASE_SECONDS * self.sr))
        self.rng = np.random.default_rng(int(seed) & 0x7FFFFFFF)
        # 音越高，气流噪声越亮一点
        shift = 2.0 ** ((self.pitch - 60) / 24.0)
        freqs = np.fft.rfftfreq(BLOCK, d=1.0 / self.sr)
        self.band = breath_band_shape(freqs, BREATH_BAND_LOW * shift,
                                      BREATH_BAND_HIGH * shift)
        self._ready = np.zeros(0, dtype=np.float32)

    def release(self):
        """松键：进入释放段。"""
        if self.release_at is None:
            self.release_at = self.n

    def finished(self):
        """释放段走完，可以丢掉了。"""
        if self.release_at is None:
            return False
        return (self.n - self.release_at) > int(self.release_frames * 1.2)

    def _envelope(self, idx):
        u = np.clip(idx / float(self.attack_frames), 0.0, 1.0)
        k = np.clip((idx - self.attack_frames) / float(self.decay_frames), 0.0, 1.0)
        env = u * (BREATH_SUSTAIN + (1.0 - BREATH_SUSTAIN) * np.exp(-3.0 * k))
        if self.release_at is not None:
            rel = idx - float(self.release_at)
            tail = np.exp(-5.0 * np.clip(rel, 0.0, None) / float(self.release_frames))
            env = np.where(rel > 0.0, env * tail, env)
        return env

    def _chunk(self):
        n = BLOCK
        idx = self.n + np.arange(n, dtype=np.float64)
        env = self._envelope(idx)
        noise = self.rng.standard_normal(n)
        chunk = np.fft.irfft(np.fft.rfft(noise) * self.band, n)
        rms = float(np.sqrt(np.mean(chunk ** 2)))
        if rms > 1e-12:
            chunk = chunk / rms
        self.n += n
        return (chunk * env * self.level).astype(np.float32)

    def render(self, frames):
        """取 frames 帧（内部按整块生成，不足一块的攒着）。"""
        frames = int(frames)
        if frames <= 0:
            return np.zeros(0, dtype=np.float32)
        out = np.empty(frames, dtype=np.float32)
        filled = 0
        while filled < frames:
            if self._ready.shape[0] == 0:
                self._ready = self._chunk()
            k = min(frames - filled, self._ready.shape[0])
            out[filled:filled + k] = self._ready[:k]
            self._ready = self._ready[k:]
            filled += k
        return out


class BreathLayer(object):
    """一条音频流上的所有气声：按通道记发送量，按音的起止管理各个气声。"""

    def __init__(self, sr=44100):
        self.sr = int(sr)
        self.amounts = {}
        self.voices = []
        self.counters = {}

    def set_amount(self, channel, value):
        """设定某通道的气息发送量（0~127），与轨道上的“气息发送量”同一个数。"""
        try:
            self.amounts[int(channel)] = int(value)
        except (TypeError, ValueError):
            pass

    def amount_of(self, channel):
        try:
            return int(self.amounts.get(int(channel), 0) or 0)
        except (TypeError, ValueError):
            return 0

    def note_on(self, channel, pitch, velocity=100):
        ch = int(channel)
        amount = self.amount_of(ch)
        if amount <= 0:
            return None
        idx = int(self.counters.get(ch, 0))
        self.counters[ch] = idx + 1
        # 种子只跟通道、音高、是这个通道的第几个音有关：离线与实时对同一个音
        # 生成的噪声一样
        seed = ((ch + 1) * 2654435761 + (int(pitch) + 1) * 40503
                + (idx + 1) * 2246822519) % 0x7FFFFFFF
        voice = BreathVoice(pitch=pitch, velocity=velocity, amount=amount,
                            sr=self.sr, seed=seed)
        self.voices.append(voice)
        return voice

    def note_off(self, channel, pitch):
        for voice in self.voices:
            if voice.pitch == int(pitch) and voice.release_at is None:
                voice.release()
                return True
        return False

    def all_notes_off(self):
        for voice in self.voices:
            voice.release()

    def render(self, frames):
        """把当前所有气声加起来，返回 frames 帧单声道。"""
        frames = int(frames)
        if frames <= 0:
            return np.zeros(0, dtype=np.float32)
        out = np.zeros(frames, dtype=np.float32)
        alive = []
        for voice in self.voices:
            out += voice.render(frames)
            if not voice.finished():
                alive.append(voice)
        self.voices = alive
        return out
