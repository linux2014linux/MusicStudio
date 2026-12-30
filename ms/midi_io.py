# -*- coding: utf-8 -*-
"""MIDI 文件导入与导出。

导入：把一个 .mid 拆成多条轨道 + 多条 MIDI 片段，保留音高、力度、起止时间、
      音色编号与文件速度；文件中途变速按分段换算为秒。
导出：写成标准 type 1 MIDI，每个 MIDI 轨一轨，写入音色与音库选择消息。

只依赖 mido，不依赖音频库，便于单独测试。
"""

import os

import mido

from .model import (
    Project, Track, MidiClip, Note, DRUM_CHANNEL, TRACK_COLORS,
    format_time_signature,
)

PPQ = 480          # 导出时的每拍脉冲数
MIN_DUR = 0.01


def _open_midi(path):
    """打开 MIDI 文件：优先按 UTF-8 解码文本，失败退回 latin-1。"""
    try:
        return mido.MidiFile(path, charset="utf8")
    except TypeError:
        return mido.MidiFile(path)
    except (UnicodeError, ValueError):
        return mido.MidiFile(path, charset="latin1")


def _save_midi(mid, path):
    """保存 MIDI 文件：允许中文轨道名，文本按 UTF-8 写。

    mido 保存时按 MidiFile 实例的 charset 属性编码文本，
    因此这里显式把实例的 charset 设为 utf8（不支持时忽略）。
    """
    try:
        mid.charset = "utf8"
    except Exception:
        pass
    mid.save(path)


# ----------------------------------------------------------------------------
# tick 换算
# ----------------------------------------------------------------------------
class TickClock(object):
    """把 tick 换算成秒，支持文件中途变速。"""

    def __init__(self, tempo_map, ticks_per_beat):
        self.tpb = max(1, int(ticks_per_beat))
        pts = sorted(tempo_map) or [(0, 500000)]
        clean = []
        for tk, tpl in pts:
            if clean and clean[-1][0] == tk:
                clean[-1] = (tk, tpl)
            else:
                clean.append((tk, tpl))
        self.initial_tempo = clean[0][1]
        self.last_tempo = clean[-1][1]
        self.segs = []
        cur_tick = 0
        cur_sec = 0.0
        cur_tempo = clean[0][1]
        for tk, tpl in clean:
            if tk > cur_tick:
                spt = cur_tempo / float(self.tpb) / 1e6
                self.segs.append((cur_tick, cur_sec, spt))
                cur_sec += (tk - cur_tick) * spt
                cur_tick = tk
            cur_tempo = tpl
        spt = cur_tempo / float(self.tpb) / 1e6
        self.segs.append((cur_tick, cur_sec, spt))

    def sec(self, tick):
        tick = int(tick)
        lo, hi = 0, len(self.segs) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.segs[mid][0] <= tick:
                lo = mid
            else:
                hi = mid - 1
        base_tick, base_sec, spt = self.segs[lo]
        return base_sec + (tick - base_tick) * spt

    def tempo_change_count(self):
        return max(0, len(self.segs) - 1)

    def bpm(self):
        return 60e6 / max(1, self.initial_tempo)


def _abs_events(track):
    """把 mido 轨的 delta 时间累加为绝对 tick。"""
    t = 0
    out = []
    for msg in track:
        t += msg.time
        out.append((t, msg))
    return out


# ----------------------------------------------------------------------------
# 导入
# ----------------------------------------------------------------------------
def load_midi(path, name=None):
    """读取 MIDI 文件，返回 (Project, 报告字典)。"""
    mid = _open_midi(path)
    tpb = mid.ticks_per_beat

    tempo_pts = []
    for tr in mid.tracks:
        for tick, msg in _abs_events(tr):
            if msg.type == "set_tempo":
                tempo_pts.append((tick, msg.tempo))
    clock = TickClock(tempo_pts, tpb)

    p = Project(name or os.path.splitext(os.path.basename(path))[0])
    p.tempo = round(clock.bpm(), 3)
    # 拍号也从文件里读出来（取第一个 time_signature meta），读不到就留 4/4
    ts_found = None
    for tr in mid.tracks:
        for _tick, msg in _abs_events(tr):
            if getattr(msg, "type", "") == "time_signature":
                try:
                    ts_found = (int(msg.numerator), int(msg.denominator))
                except (AttributeError, TypeError, ValueError):
                    ts_found = None
                break
        if ts_found:
            break
    if ts_found:
        p.set_time_signature(*ts_found)

    total_notes = 0
    skipped = 0
    for ti, tr in enumerate(mid.tracks):
        evs = _abs_events(tr)
        if not evs:
            continue
        active = {}
        notes_by_ch = {}
        progs = {}
        ccs = {}
        title = None
        for tick, msg in evs:
            tp = msg.type
            if tp == "track_name":
                if title is None:
                    title = msg.name
            elif tp == "program_change":
                progs[msg.channel] = msg.program
            elif tp == "control_change":
                ccs.setdefault(msg.channel, {})[msg.control] = msg.value
            elif tp == "note_on" and msg.velocity > 0:
                active[(msg.channel, msg.note)] = (clock.sec(tick), msg.velocity)
            elif tp == "note_off" or (tp == "note_on" and msg.velocity == 0):
                key = (msg.channel, msg.note)
                if key in active:
                    st, vel = active.pop(key)
                    dur = clock.sec(tick) - st
                    if dur < MIN_DUR:
                        dur = MIN_DUR
                        skipped += 1
                    notes_by_ch.setdefault(msg.channel, []).append(
                        Note(msg.note, st, dur, vel))
                else:
                    skipped += 1
        # 文件结束时仍未抬起的音：按一个短音收尾
        for (ch, pitch), (st, vel) in active.items():
            notes_by_ch.setdefault(ch, []).append(Note(pitch, st, 0.25, vel))
            skipped += 1

        for ch, notes in sorted(notes_by_ch.items()):
            if not notes:
                continue
            t0 = min(n.start for n in notes)
            for n in notes:
                n.start = max(0.0, n.start - t0)
            content = max(n.end for n in notes)
            base = title or ("MIDI 轨 %d" % (len(p.tracks) + 1))
            label = base if len(notes_by_ch) == 1 else "%s 通道%d" % (base, ch + 1)
            trk = Track(label, "midi", TRACK_COLORS[len(p.tracks) % len(TRACK_COLORS)])
            trk.channel = ch
            trk.is_drum = (ch == DRUM_CHANNEL)
            trk.program = progs.get(ch, 0)
            trk.bank_msb = ccs.get(ch, {}).get(0, 0)
            trk.bank_lsb = ccs.get(ch, {}).get(32, 0)
            clip = MidiClip(label, t0, max(0.05, content), notes=notes,
                            channel=ch, program=progs.get(ch, 0),
                            bank_msb=trk.bank_msb, bank_lsb=trk.bank_lsb,
                            color=trk.color)
            clip.fit_length()
            trk.add_clip(clip)
            p.add_track(trk)
            total_notes += len(notes)

    if not p.tracks:
        p.add_track(Track("空轨", "midi", TRACK_COLORS[0]))

    report = {
        "path": path,
        "tempo": p.tempo,
        "time_signature": format_time_signature(p.time_signature),
        "track_count": len(p.tracks),
        "note_count": total_notes,
        "duration": p.duration,
        "tempo_changes": clock.tempo_change_count(),
        "skipped": skipped,
        "type": mid.type,
    }
    return p, report


# ----------------------------------------------------------------------------
# 导出
# ----------------------------------------------------------------------------
def _iter_export_events(track, channel, sec_to_tick):
    """产出 (tick, order, mido.Message)，已把片段循环展开。"""
    evs = []
    for clip in track.clips:
        if not isinstance(clip, MidiClip):
            continue
        if getattr(clip, "muted", False):
            continue  # 片段被静音：不写进导出的 MIDI
        program = clip.program if clip.program is not None else track.program
        for base, _rep in clip.repeats():
            for n in clip.notes:
                if not n.enabled:
                    continue
                on = sec_to_tick(base + n.start)
                off = max(on + 1, sec_to_tick(base + n.start + n.duration))
                # 同一个时刻先收音后起音：相邻两个同音高的音首尾相接时才不会互相吃掉
                evs.append((on, 1, mido.Message(
                    "note_on", channel=channel, note=n.pitch, velocity=n.velocity)))
                evs.append((off, 0, mido.Message(
                    "note_off", channel=channel, note=n.pitch, velocity=0)))
        if clip.preset_name is not None and clip.bank_msb == 0 and clip.bank_lsb == 0:
            pass  # 预设名只用于本程序内部发声，导出仍按编号写
        _ = program
    evs.sort(key=lambda x: (x[0], x[1]))
    return evs


def export_midi(project, path, ppq=PPQ):
    """把工程写成 type 1 MIDI 文件，返回写入的文件路径。"""
    try:
        mid = mido.MidiFile(type=1, ticks_per_beat=ppq, charset="utf8")
    except TypeError:
        mid = mido.MidiFile(type=1, ticks_per_beat=ppq)
    sec_per_beat = 60.0 / max(1e-6, float(project.tempo))

    def sec_to_tick(t):
        return int(round(max(0.0, float(t)) / sec_per_beat * ppq))

    meta = mido.MidiTrack()
    mid.tracks.append(meta)
    meta.append(mido.MetaMessage("track_name", name=project.name, time=0))
    meta.append(mido.MetaMessage(
        "set_tempo", tempo=int(round(60e6 / max(1e-6, float(project.tempo)))), time=0))
    num, den = project.time_signature
    meta.append(mido.MetaMessage("time_signature", numerator=int(num),
                                 denominator=int(den), time=0))
    meta.append(mido.MetaMessage("end_of_track", time=0))

    chmap = project.channel_map()
    written = 0
    for i, tr in enumerate(project.tracks):
        if tr.kind != "midi":
            continue
        ch = chmap.get(i, 0)
        mt = mido.MidiTrack()
        mid.tracks.append(mt)
        mt.append(mido.MetaMessage("track_name", name=tr.name, time=0))
        mt.append(mido.Message("program_change", channel=ch,
                               program=max(0, min(127, int(tr.program))), time=0))
        if tr.bank_msb or tr.bank_lsb:
            mt.append(mido.Message("control_change", channel=ch, control=0,
                                   value=max(0, min(127, int(tr.bank_msb))), time=0))
            mt.append(mido.Message("control_change", channel=ch, control=32,
                                   value=max(0, min(127, int(tr.bank_lsb))), time=0))

        evs = _iter_export_events(tr, ch, sec_to_tick)
        prev = 0
        for tick, _order, msg in evs:
            msg.time = max(0, tick - prev)
            prev = tick
            mt.append(msg)
        mt.append(mido.MetaMessage("end_of_track", time=0))
        written += 1

    if written == 0:
        # 没有任何 MIDI 轨时也给一个合法的空文件
        meta[-1] = mido.MetaMessage("end_of_track", time=0)

    _save_midi(mid, path)
    return path


def count_notes(project):
    n = 0
    for tr in project.tracks:
        for c in tr.clips:
            if getattr(c, "muted", False):
                continue
            if isinstance(c, MidiClip):
                n += len([x for x in c.notes if x.enabled])
    return n


def describe_report(report):
    """把报告字典编成一行中文摘要。"""
    parts = [
        "速度 %.1f BPM" % report.get("tempo", 120.0),
        "拍号 %s" % report.get("time_signature", "4/4"),
        "%d 条轨道" % report.get("track_count", 0),
        "%d 个音符" % report.get("note_count", 0),
    ]
    if report.get("tempo_changes"):
        parts.append("文件中途变速 %d 处（已按分段换算）" % report["tempo_changes"])
    if report.get("skipped"):
        parts.append("忽略异常事件 %d 个" % report["skipped"])
    return "，".join(parts)
