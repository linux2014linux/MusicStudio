# -*- coding: utf-8 -*-
"""工程离线渲染与音频导出。

渲染思路：逐轨渲染再在 Python 端精确混音。
- MIDI 轨：为它单独建一个 offline 合成器实例，按块推进时间轴发送事件，
  渲染出与工程等长的立体声缓冲，实例用完即释放（同一时刻只占用一份音色库）。
- 音频轨：读取音频文件（可循环、可按 offset 截取），线性重采样到工程采样率。
- 混音：逐轨应用音量与等功率声像后相加，最后乘总音量。

这样音量、声像、静音、独奏都完全可控，且对 MIDI 轨与音频轨一视同仁。
"""

import math
import os

import numpy as np

from . import audio_io, fx, gm
from .model import MidiClip, AudioClip, DRUM_CHANNEL
from .synth import (
    SoundFontSynth, SF2Error, resolve_preset, find_drum_preset,
    read_sf2_presets,
)

RENDER_BLOCK = 256          # 每次向合成器要的采样帧数
DEFAULT_TAIL = 1.5          # 尾音长度（秒），避免最后一个音符被切掉


# ----------------------------------------------------------------------------
# 事件构建（渲染与实时播放共用）
# ----------------------------------------------------------------------------
def track_breath(track):
    """该轨的气息发送量（MIDI CC2），0~127；0 表示不发。

    轨上填过就用填的数，留空（None）时按音色来：吹管类自动给一点，别的音色不给。
    """
    raw = getattr(track, "breath", None)
    if raw is None:
        return gm.auto_breath(getattr(track, "program", 0),
                              getattr(track, "preset_name", "") or "")
    try:
        return int(max(0, min(127, int(raw))))
    except (TypeError, ValueError):
        return 0


def track_mod(track):
    """该轨的颤音发送量（MIDI CC1），0~127；0 表示不发。"""
    try:
        return int(max(0, min(127, int(getattr(track, "mod", 0) or 0))))
    except (TypeError, ValueError):
        return 0


def track_events(track, channel, project=None, presets=None):
    """把一条 MIDI 轨的音符展开成事件列表。

    事件格式：[绝对秒, 次序(0=先/1=后), 序号, 种类, 通道, 参数...]

    同一时刻一律"先收音后起音"（off 的次序 0 在 on 之前），
    这样相邻同音高的两个音首尾相接时不会把后一个音吃掉。
    种类：'prog' 换音色、'on' 起音、'off' 收音、'cc' 控制器。
    """
    evs = []
    seq = 0
    clip_starts = []
    for clip in track.clips:
        if not isinstance(clip, MidiClip):
            continue
        if getattr(clip, "muted", False):
            continue  # 片段被静音：不产生任何发声事件
        clip_starts.append(clip.start)
        for base, _rep in clip.repeats():
            for n in clip.notes:
                if not n.enabled:
                    continue
                seq += 1
                evs.append([base + n.start, 1, seq, "on", channel, n.pitch, n.velocity])
                evs.append([base + n.start + n.duration, 0, seq, "off", channel, n.pitch, 0])
    if clip_starts:
        t_prog = max(0.0, min(clip_starts) - 0.001)
        bank, prog = track_instrument(track, project, presets)
        evs.append([t_prog, 0, 0, "prog", channel, prog, bank, track.bank_lsb])
        # 气息(CC2)与颤音(CC1)发送量：交给音色库去响应；库里没映射这两个控制器
        # 就没有效果，也不会出怪声
        for ctrl, value in ((2, track_breath(track)), (1, track_mod(track))):
            if value > 0:
                evs.append([t_prog, 0, 0, "cc", channel, ctrl, value])
    evs.sort(key=lambda e: (e[0], e[1], e[2]))
    return evs


def track_presets(track, presets=None):
    """取某条轨该用的那本音色库的预设清单。

    presets 允许两种写法：单本库的预设列表（旧写法），或
    “库序号 -> 预设列表”的字典（工程里挂多本库时界面传的就是这个）。
    """
    if isinstance(presets, dict):
        idx = int(getattr(track, "sf2_index", 0) or 0)
        return presets.get(idx) or []
    return presets or []


def track_instrument(track, project=None, presets=None):
    """决定一条轨用哪个预设，返回 (bank, program)。

    - 音色来源是自定义音色库（sound_source='sf2'）：先按预设名在该库里找，
      找不到就用这个库登记时的默认预设，再退回轨上的音库号 / 编号；
    - 音色来源是系统预设（默认）：按轨上的 GM 编号，导出时在音色库里按编号取。
    """
    name = getattr(track, "preset_name", None)
    source = getattr(track, "sound_source", "system")
    if source == "sf2":
        lib = track_presets(track, presets)
        if name and lib:
            try:
                bank, program, _n = resolve_preset(lib, name)
                return bank, program
            except SF2Error:
                pass
        fonts = getattr(project, "soundfonts", None) or [] if project is not None else []
        idx = int(getattr(track, "sf2_index", 0) or 0)
        if 0 <= idx < len(fonts):
            item = fonts[idx]
            if item.get("bank") is not None and item.get("program") is not None:
                return int(item["bank"]), int(item["program"])
        return int(track.bank_msb), int(track.program)
    return int(track.bank_msb), int(track.program)


def project_soundfont_slots(project, override=None):
    """返回 [(音色库序号, 路径)]，只含文件确实存在的库。

    序号与 project.soundfonts 的下标一致，未知或缺失的库直接不出现，不会让
    别的库跟着错位。工程没有自定义库时，才回落到传入的单个库或 project.sf2_path，
    这样命令行用法与旧工程照样能用。
    """
    slots = []
    for i, item in enumerate(getattr(project, "soundfonts", None) or []):
        if isinstance(item, dict):
            p = item.get("path")
            if p and os.path.isfile(p):
                slots.append((int(i), p))
    if not slots:
        legacy = override if override else getattr(project, "sf2_path", None)
        if isinstance(legacy, (list, tuple)):
            legacy_list = [p for p in legacy if p]
        elif legacy:
            legacy_list = [legacy]
        else:
            legacy_list = []
        slots = [(i, p) for i, p in enumerate(legacy_list) if os.path.isfile(p)]
    return slots


def project_soundfont_paths(project, override=None):
    """工程里可用的音色库路径（保持追加顺序）。"""
    return [p for _i, p in project_soundfont_slots(project, override)]


def track_soundfont_index(track, count):
    """取某轨该用第几个音色库；越界时回到第 0 个。"""
    if count <= 0:
        return 0
    idx = int(getattr(track, "sf2_index", 0) or 0)
    if idx < 0 or idx >= count:
        return 0
    return idx


def build_playback_events(project, channel_map=None, presets=None, apply_mix=True):
    """构建整个工程的播放事件表（只含 MIDI 事件）。

    apply_mix=True 时，为每条轨道补上音量(CC7)与声像(CC10)消息，
    这样实时播放也能反映各轨的音量与声像设置。
    """
    chmap = channel_map if channel_map is not None else project.channel_map()
    out = []
    for i, tr in enumerate(project.tracks):
        if tr.kind != "midi":
            continue
        ch = chmap.get(i, 0)
        evs = track_events(tr, ch, project, presets)
        if apply_mix and evs:
            t0 = max(0.0, min(e[0] for e in evs) - 0.003)
            volume = int(max(0, min(127, round(tr.volume * 100))))
            pan = int(max(0, min(127, round((tr.pan + 1.0) * 63.5))))
            if tr.mute:
                volume = 0
            evs.append([t0, 0, 0, "cc", ch, 7, volume])
            evs.append([t0, 0, 0, "cc", ch, 10, pan])
        out.extend(evs)
    out.sort(key=lambda e: (e[0], e[1], e[2]))
    return out


def clip_events(track, clip, channel, project=None, presets=None):
    """把单个 MIDI 片段展开成事件列表（含循环份），不含同轨的其它片段。

    事件格式与 track_events 一致：[绝对秒, 次序(0=先/1=后), 序号, 种类, 通道, 参数...]，
    同一种类写法也一样：'prog' 换音色、'on' 起音、'off' 收音、'cc' 控制器。
    片段被静音时不产生任何发声事件（与整曲播放、导出一致）。
    """
    evs = []
    if getattr(clip, "muted", False):
        return evs
    seq = 0
    bases = []
    for base, _rep in clip.repeats():
        bases.append(base)
        for n in clip.notes:
            if not n.enabled:
                continue
            seq += 1
            evs.append([base + n.start, 1, seq, "on", channel, n.pitch, n.velocity])
            evs.append([base + n.start + n.duration, 0, seq, "off", channel, n.pitch, 0])
    if bases:
        t_prog = max(0.0, min(bases) - 0.001)
        bank, prog = track_instrument(track, project, presets)
        evs.append([t_prog, 0, 0, "prog", channel, prog, bank, track.bank_lsb])
        for ctrl, value in ((2, track_breath(track)), (1, track_mod(track))):
            if value > 0:
                evs.append([t_prog, 0, 0, "cc", channel, ctrl, value])
    evs.sort(key=lambda e: (e[0], e[1], e[2]))
    return evs


def build_clip_playback_events(project, track_index, clip, presets=None,
                               apply_mix=True):
    """只为一个片段构建播放事件表：别的音轨、同轨别的片段都不参与。

    供「单独播放这个片段」使用——听到的就只有这一个片段自己的音符。
    轨道被静音时音量给 0（与整曲播放一致），片段被静音时不给任何发声事件。
    """
    tracks = list(getattr(project, "tracks", []) or [])
    try:
        index = int(track_index)
    except (TypeError, ValueError):
        return []
    if not (0 <= index < len(tracks)):
        return []
    track = tracks[index]
    if getattr(track, "kind", "midi") != "midi":
        return []
    ch = project.channel_map().get(index, 0)
    evs = clip_events(track, clip, ch, project, presets)
    if apply_mix and evs:
        t0 = max(0.0, min(e[0] for e in evs) - 0.003)
        volume = int(max(0, min(127, round(track.volume * 100))))
        pan = int(max(0, min(127, round((track.pan + 1.0) * 63.5))))
        if getattr(track, "mute", False):
            volume = 0
        evs.append([t0, 0, 0, "cc", ch, 7, volume])
        evs.append([t0, 0, 0, "cc", ch, 10, pan])
    evs.sort(key=lambda e: (e[0], e[1], e[2]))
    return evs


def project_has_notes(project):
    for tr in project.tracks:
        if tr.kind != "midi" or getattr(tr, "mute", False):
            continue
        for c in tr.clips:
            if getattr(c, "muted", False):
                continue
            if isinstance(c, MidiClip) and any(n.enabled for n in c.notes):
                return True
    return False


# ----------------------------------------------------------------------------
# 声像 / 重采样
# ----------------------------------------------------------------------------
def pan_gains(pan):
    """等功率声像：pan=-1 全左，0 居中，+1 全右。"""
    theta = (max(-1.0, min(1.0, float(pan)) + 1.0)) * math.pi / 4.0
    return math.cos(theta), math.sin(theta)


def _resample(data, sr_src, sr_dst):
    if sr_src == sr_dst or data.shape[0] == 0:
        return np.asarray(data, dtype=np.float32)
    n_src = data.shape[0]
    n_dst = max(1, int(round(n_src * float(sr_dst) / float(sr_src)))
                )
    x_old = np.arange(n_src, dtype=np.float64)
    x_new = np.linspace(0.0, float(n_src - 1), n_dst, dtype=np.float64)
    out = np.empty((n_dst, data.shape[1]), dtype=np.float32)
    for c in range(data.shape[1]):
        out[:, c] = np.interp(x_new, x_old, data[:, c])
    return out


def _to_stereo(data):
    arr = np.asarray(data, dtype=np.float32)
    if arr.ndim == 1:
        arr = arr[:, None]
    if arr.shape[1] == 1:
        arr = np.repeat(arr, 2, axis=1)
    elif arr.shape[1] > 2:
        arr = arr[:, :2]
    return np.ascontiguousarray(arr, dtype=np.float32)


# ----------------------------------------------------------------------------
# 逐轨渲染
# ----------------------------------------------------------------------------
def render_midi_track(track, channel, project, total_frames, sr, sf2_path,
                      presets=None, gain=1.0, progress=None, span=None):
    """渲染一条 MIDI 轨，返回 (帧数, 2) 的 float32 缓冲。"""
    buf = np.zeros((total_frames, 2), dtype=np.float32)
    breath = fx.BreathLayer(sr)
    synth = SoundFontSynth(
        sf2_path, sample_rate=sr, gain=gain, offline=True, preset=None,
        drum_preset=(find_drum_preset(track_presets(track, presets))
                     if (track.is_drum and presets) else None))
    try:
        bank, prog = track_instrument(track, project, presets)
        if track.is_drum and synth.drum_preset:
            bank, prog = int(synth.drum_preset[0]), int(synth.drum_preset[1])
        try:
            synth.program_select(channel, bank, prog)
        except SF2Error:
            synth.program_select(channel, 0, 0)
        evs = track_events(track, channel, project, presets)
        idx = 0
        pos = 0
        while pos < total_frames:
            n = min(RENDER_BLOCK, total_frames - pos)
            limit = pos + n
            while idx < len(evs) and evs[idx][0] * sr < limit:
                e = evs[idx]
                idx += 1
                if e[3] == "on":
                    synth.note_on(e[4], e[5], e[6])
                    breath.note_on(e[4], e[5], e[6])
                elif e[3] == "off":
                    synth.note_off(e[4], e[5])
                    breath.note_off(e[4], e[5])
                elif e[3] == "cc":
                    synth.control_change(e[4], e[5], e[6])
                    if e[5] == 2:
                        breath.set_amount(e[4], e[6])
            block = synth.render(n)
            air = breath.render(n)
            if air.shape[0]:
                block = block + air[:, None]
            buf[pos:pos + n] = block
            pos += n
            if progress:
                progress(_ratio(pos, total_frames))
    finally:
        synth.close()
    return buf


def _merge_source(clip, cache, sr):
    """取得音频片段的源数据 (float32 (帧,2), 采样率)。"""
    key = (clip.source_path, id(clip))
    if key in cache:
        return cache[key]
    if clip.loaded:
        data = _to_stereo(clip._samples)
        val = (data, clip._sample_rate or sr)
    elif clip.source_path and os.path.isfile(clip.source_path):
        data, srate = audio_io.read_audio(clip.source_path)
        val = (_to_stereo(data), srate)
    else:
        val = None
    cache[key] = val
    return val


def render_audio_track(track, project, total_frames, sr, cache=None, progress=None, span=None):
    """渲染一条音频轨。"""
    cache = cache if cache is not None else {}
    buf = np.zeros((total_frames, 2), dtype=np.float32)
    duration = float(total_frames) / float(sr)
    for clip in track.clips:
        if not isinstance(clip, AudioClip):
            continue
        if getattr(clip, "muted", False):
            continue  # 片段被静音：不写进渲染缓冲
        src = _merge_source(clip, cache, sr)
        if src is None:
            continue
        data, srate = src
        for base, _rep in clip.repeats():
            start_f = int(round(base * sr))
            if start_f >= total_frames:
                continue
            seg_len_s = min(clip.length, duration - base)
            if seg_len_s <= 0:
                continue
            s0 = max(0, int(round(clip.source_offset * srate)))
            s1 = min(data.shape[0], int(round((clip.source_offset + seg_len_s) * srate)))
            if s1 <= s0:
                continue
            seg = _resample(data[s0:s1], srate, sr)
            n = min(seg.shape[0], total_frames - start_f)
            if n <= 0:
                continue
            buf[start_f:start_f + n] += seg[:n] * float(clip.gain)
    if progress and span:
        span_note(total_frames, total_frames, span)
    return buf


def _ratio(done, total):
    if total <= 0:
        return 0.0
    return min(1.0, float(done) / float(total))


# ----------------------------------------------------------------------------
# 整工程渲染
# ----------------------------------------------------------------------------
def project_wants_effects(project):
    """这个工程要不要走“程序内渲染 + 演奏效果”这条通路（混响或气声）。

    系统波表音源的输出截不到音频，加不了混响与气声；导出时 MIDI 轨本来就走
    音色库渲染，所以这个判断也要用来决定实时播放要不要换成内置合成器。
    """
    if project is None:
        return False
    if (bool(getattr(project, "reverb_on", True))
            and float(getattr(project, "reverb_wet", 0.0) or 0.0) > 0.0):
        return True
    for tr in project.tracks:
        if tr.kind != "midi":
            continue
        if track_breath(tr) > 0:
            return True
    return False


def reverb_for_project(project, sr):
    """按工程设置造一个离线混响；混响关掉或混响量为 0 时返回 None。"""
    if project is None or not bool(getattr(project, "reverb_on", True)):
        return None
    if float(getattr(project, "reverb_wet", 0.0) or 0.0) <= 0.0:
        return None
    return fx.Reverb(
        room=getattr(project, "reverb_room", fx.DEFAULT_ROOM),
        damp=getattr(project, "reverb_damp", fx.DEFAULT_DAMP),
        width=getattr(project, "reverb_width", fx.DEFAULT_WIDTH),
        wet=getattr(project, "reverb_wet", fx.DEFAULT_WET),
        hpf=getattr(project, "reverb_hpf", fx.DEFAULT_HPF),
        sr=sr)


def render_project(project, sample_rate=None, sf2_path=None, preset=None,
                   drum_preset=None, on_progress=None, tail=None,
                   include_tails=True):
    """把整个工程渲染成 float32 (帧, 2) 数组。

    演奏效果与实时播放共用同一套参数、同一个算法：先把干声渲出来，再整段卷积
    叠上混响，输出比干声多出混响尾巴那一段——听到的就是导出的。
    """
    sr = int(sample_rate or project.sample_rate or 44100)
    duration = float(project.duration)
    frames = int(round(duration * sr))
    reverb = reverb_for_project(project, sr) if include_tails else None
    if tail is None:
        tail = float(getattr(project, "tail_seconds", DEFAULT_TAIL) or 0.0)
    tail_frames = int(round(float(tail) * sr)) if include_tails else 0
    if reverb is not None:
        # 混响本身会把信号拉长，再额外留出混响尾巴那一截
        tail_frames += int(round(reverb.tail_seconds() * sr))
    total = frames + tail_frames

    need_sf2 = project_has_notes(project)
    slots = project_soundfont_slots(project, sf2_path)
    slot_at = dict(slots)
    if need_sf2 and not slots:
        raise SF2Error(
            "导出音频需要先有 SF2 音色库：系统 GM 音源只能实时发声，无法离线渲染成音频文件。\n"
            "请在“音色库 → 追加 SF2 音色库…”里加一个 .sf2 文件（系统预设音色仍可照常使用）。")
    preset_cache = {}

    tracks = project.audible_tracks()
    results = []
    audio_cache = {}
    n_tracks = max(1, len(tracks))
    for i, tr in enumerate(tracks):
        span = (i, n_tracks)

        def sub_progress(ratio, _span=span):
            if on_progress:
                on_progress((_span[0] + ratio) / float(_span[1]),
                            "正在渲染：%s" % tr.name)

        if tr.kind == "midi":
            chmap = project.channel_map()
            idx = project.tracks.index(tr) if tr in project.tracks else 0
            ch = chmap.get(idx, 0)
            want = int(getattr(tr, "sf2_index", 0) or 0)
            tr_path = slot_at.get(want) or slots[0][1]
            if tr_path not in preset_cache:
                try:
                    preset_cache[tr_path] = read_sf2_presets(tr_path)
                except SF2Error:
                    preset_cache[tr_path] = None
            buf = render_midi_track(tr, ch, project, total, sr, tr_path,
                                    preset_cache[tr_path], gain=project.sf2_gain,
                                    progress=sub_progress)
        else:
            buf = render_audio_track(tr, project, total, sr, audio_cache,
                                     progress=sub_progress)

        left, right = pan_gains(tr.pan)
        vol = float(tr.volume)
        buf = buf * vol
        buf[:, 0] *= left
        buf[:, 1] *= right
        results.append(buf)

    mix = np.zeros((total, 2), dtype=np.float32)
    for buf in results:
        n = min(mix.shape[0], buf.shape[0])
        mix[:n] += buf[:n]
    mix *= float(project.master_volume)

    if reverb is not None:
        if on_progress:
            on_progress(1.0, "正在叠加混响")
        wet = reverb.apply(mix)
        if wet.shape[0] < total:
            wet = np.pad(wet, ((0, total - wet.shape[0]), (0, 0)))
        mix = np.ascontiguousarray(wet[:total], dtype=np.float32)

    if on_progress:
        on_progress(1.0, "渲染完成")
    return mix, sr


# ----------------------------------------------------------------------------
# 导出
# ----------------------------------------------------------------------------
def export_audio(project, path, sample_rate=None, sf2_path=None, preset=None,
                 drum_preset=None, bitrate=192, on_progress=None,
                 normalize=False):
    """渲染并导出 WAV 或 MP3。格式按扩展名判断。返回信息字典。"""
    mix, sr = render_project(project, sample_rate=sample_rate, sf2_path=sf2_path,
                             preset=preset, drum_preset=drum_preset,
                             on_progress=on_progress)
    if normalize:
        mix = audio_io.normalize_peak(mix)

    ext = os.path.splitext(path)[1].lower()
    if ext in (".wav", ".wave"):
        audio_io.write_wav(path, mix, sr)
        fmt = "wav"
    elif ext == ".mp3":
        audio_io.write_mp3(path, mix, sr, bitrate=bitrate)
        fmt = "mp3"
    else:
        raise audio_io.AudioError("不支持的音频导出格式：%s（请用 .wav 或 .mp3）" % ext)

    peak = audio_io.peak_of(mix)
    return {
        "path": path,
        "format": fmt,
        "sample_rate": sr,
        "frames": int(mix.shape[0]),
        "duration": audio_io.duration_of(mix, sr),
        "peak": peak,
        "clipped": audio_io.clipped_ratio(mix),
    }


def describe_export(info):
    parts = [
        "%s，%.1f 秒" % (info.get("format", "wav").upper(), info.get("duration", 0.0)),
        "峰值 %.2f" % info.get("peak", 0.0),
    ]
    if info.get("clipped", 0.0) > 0.001:
        parts.append("有削波（%.2f%% 采样超出），可调低音量后重试"
                     % (info["clipped"] * 100.0))
    return "，".join(parts)


# ---------------------------------------------------------------------------
# 公开封装（音频片段合并等外部调用用）
# ---------------------------------------------------------------------------
def clip_source_samples(clip, sr, cache=None):
    """取音频片段的源采样，返回 (float32 (帧,2), 采样率)；取不到返回 None。"""
    cache = {} if cache is None else cache
    return _merge_source(clip, cache, sr)


def resample_audio(data, sr_src, sr_dst):
    """把采样从 sr_src 重采样到 sr_dst。"""
    return _resample(data, sr_src, sr_dst)


def to_stereo_audio(data):
    """把采样统一成 2 声道。"""
    return _to_stereo(data)
