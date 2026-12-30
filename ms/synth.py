# -*- coding: utf-8 -*-
"""SF2 音色库支持：动态库探测、预设解析、合成器封装。

三件事：
1. load_fluidsynth()：导入 pyfluidsynth，并把程序自带的 dll 目录纳入搜索路径，
   失败时给出可读原因（位数不符、缺依赖 dll、装错包等）。
2. read_sf2_presets()：只解析 .sf2 的 RIFF / pdta / phdr 块列出预设，
   不需要合成器，界面下拉与命令行列预设都用它。
3. SoundFontSynth：一个合成器实例。offline=True 时不接声卡、用 samples()
   逐块拉音频，供导出 WAV/MP3；offline=False 时启动音频输出做实时播放。
"""

import importlib
import os
import struct
import sys

import numpy as np

DRUM_CHANNEL = 9


class SF2Error(Exception):
    """音色库相关的可读错误。"""


_FL_MODULE = None
_FL_ERROR = None
_FL_DLL_DIRS = []


def project_root():
    """工程根目录（本文件在 ms/ 下，上一层即根）。"""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ----------------------------------------------------------------------------
# 动态库探测
# ----------------------------------------------------------------------------
def _local_dll_dirs():
    base = project_root()
    cands = [
        base,
        os.path.join(base, "bin"),
        os.path.join(base, "fluidsynth", "bin"),
        os.path.join(base, "fluid", "bin"),
    ]
    if getattr(sys, "frozen", False):
        # 打包成 exe 后跑：exe 所在目录也算程序目录，
        # 用户可以把 libfluidsynth 那一套 dll 直接放在 exe 旁边。
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        cands += [
            exe_dir,
            os.path.join(exe_dir, "bin"),
            os.path.join(exe_dir, "fluidsynth", "bin"),
        ]
    return [c for c in cands if os.path.isdir(c)]


def python_bits():
    return struct.calcsize("P") * 8


def _add_dll_dirs():
    """Windows 上把程序自带的目录加入 dll 搜索路径。"""
    if os.name != "nt":
        return []
    added = []
    for d in _local_dll_dirs():
        try:
            os.add_dll_directory(d)
            added.append(d)
        except Exception:
            pass
    return added


def _dll_bits(path):
    """读 PE 头判断 dll 位数；无法判断时返回 0。"""
    try:
        with open(path, "rb") as f:
            if f.read(2) != b"MZ":
                return 0
            f.seek(0x3C)
            pe_off = struct.unpack("<I", f.read(4))[0]
            f.seek(pe_off)
            if f.read(4) != b"PE\x00\x00":
                return 0
            machine = struct.unpack("<H", f.read(2))[0]
        return {0x014C: 32, 0x8664: 64, 0xAA64: 64, 0x01C4: 32}.get(machine, 0)
    except Exception:
        return 0


def find_local_dlls():
    """列出程序目录里找到的 libfluidsynth 动态库路径。"""
    names = ["libfluidsynth-3.dll", "libfluidsynth-2.dll", "libfluidsynth.dll"]
    hits = []
    for d in _local_dll_dirs():
        for n in names:
            p = os.path.join(d, n)
            if os.path.isfile(p):
                hits.append(p)
    return hits


def diagnose(message=""):
    """给出可读的组件状态说明，供界面与命令行显示。"""
    bits = python_bits()
    lines = ["Python 为 %d 位。" % bits]
    dlls = find_local_dlls()
    if dlls:
        for p in dlls:
            b = _dll_bits(p)
            note = "位数 %d" % b if b else "位数未知"
            flag = "" if (not b or b == bits) else "  ← 与 Python 位数不一致！"
            lines.append("找到动态库 %s（%s）%s" % (os.path.basename(p), note, flag))
    else:
        lines.append("程序目录里没有找到 libfluidsynth 动态库。")
    if message:
        lines.append(str(message))
    return "\n".join(lines)


def load_fluidsynth():
    """导入 pyfluidsynth 模块；失败抛出 SF2Error（含可读原因）。"""
    global _FL_MODULE, _FL_ERROR, _FL_DLL_DIRS
    if _FL_MODULE is not None:
        return _FL_MODULE
    if _FL_ERROR is not None:
        raise SF2Error(_FL_ERROR)

    _FL_DLL_DIRS = _add_dll_dirs()

    try:
        mod = importlib.import_module("fluidsynth")
    except Exception as exc:
        _FL_ERROR = (
            "缺少 FluidSynth 组件：请先执行  python -m pip install pyfluidsynth；"
            "Windows 还需把 libfluidsynth-3.dll 及其所在目录里的其余 dll 一起放到程序目录。"
            "（导入失败：%s）" % exc)
        raise SF2Error(_FL_ERROR)

    if not hasattr(mod, "Synth"):
        # 被程序目录里同名的 fluidsynth 文件夹遮蔽了，临时移开再导一次
        sys.modules.pop("fluidsynth", None)
        shadowed = []
        for p in list(sys.path):
            if not p:
                continue
            if os.path.isdir(os.path.join(p, "fluidsynth")):
                shadowed.append(p)
        for p in shadowed:
            try:
                sys.path.remove(p)
            except ValueError:
                pass
        try:
            mod = importlib.import_module("fluidsynth")
        except Exception as exc:
            _FL_ERROR = "导入 pyfluidsynth 失败：%s" % exc
            raise SF2Error(_FL_ERROR)
        finally:
            for p in shadowed:
                sys.path.append(p)
        if not hasattr(mod, "Synth"):
            _FL_ERROR = ("导入到的 fluidsynth 不是 pyfluidsynth（可能被同名文件夹遮蔽）。"
                         "请把 dll 直接放在程序目录，或删除同名的 fluidsynth 文件夹。")
            raise SF2Error(_FL_ERROR)

    _FL_MODULE = mod
    return mod


def engine_status():
    """返回 (是否可用, 说明文本)。"""
    try:
        load_fluidsynth()
    except SF2Error as exc:
        return False, str(exc)
    return True, "FluidSynth 组件可用（Python %d 位）" % python_bits()


def engine_error():
    """返回上一次导入失败的原因，没有则返回空串。"""
    return _FL_ERROR or ""


# ----------------------------------------------------------------------------
# 预设解析
# ----------------------------------------------------------------------------
def _iter_chunks(handle, start, end):
    pos = start
    while pos + 8 <= end:
        handle.seek(pos)
        cid = handle.read(4)
        size = struct.unpack("<I", handle.read(4))[0]
        data_start = pos + 8
        if data_start + size > end:
            size = max(0, end - data_start)
        yield cid, data_start, size
        pos = data_start + size + (size & 1)


def _decode_name(raw):
    text = raw.decode("latin-1", "ignore").replace("\x00", "").strip()
    return text


def read_sf2_presets(path):
    """列出 .sf2 里的预设，返回 [(音库号, 预设号, 名称), ...]。"""
    if not path or not os.path.isfile(path):
        raise SF2Error("找不到音色库文件：%s" % (path or "未指定"))
    with open(path, "rb") as handle:
        header = handle.read(12)
        if len(header) < 12:
            raise SF2Error("音色库文件不完整：%s" % os.path.basename(path))
        if header[0:4] != b"RIFF" or header[8:12] != b"sfbk":
            raise SF2Error("这不是 SoundFont 音色库（应为 RIFF / sfbk 结构）：%s"
                           % os.path.basename(path))
        riff_end = struct.unpack("<I", header[4:8])[0] + 8
        try:
            file_size = os.path.getsize(path)
        except Exception:
            file_size = riff_end
        if riff_end <= 12 or riff_end > file_size:
            riff_end = file_size

        phdr_data = None
        for chunk_id, start, size in _iter_chunks(handle, 12, riff_end):
            if chunk_id != b"LIST":
                continue
            handle.seek(start)
            if handle.read(4) != b"pdta":
                continue
            for sub_id, sub_start, sub_size in _iter_chunks(handle, start + 4, start + size):
                if sub_id == b"phdr":
                    handle.seek(sub_start)
                    phdr_data = handle.read(sub_size)
                    break
            if phdr_data is not None:
                break

    if phdr_data is None:
        raise SF2Error("音色库缺少预设表（pdta / phdr）：%s" % os.path.basename(path))

    presets = []
    for index in range(len(phdr_data) // 38):
        off = index * 38
        name = _decode_name(phdr_data[off:off + 20])
        preset, bank = struct.unpack("<HH", phdr_data[off + 20:off + 24])
        if name.upper() == "EOP":
            break
        presets.append((int(bank), int(preset), name))
    if len(presets) > 1:
        bank, preset, name = presets[-1]
        if not name and bank == 0 and preset == 0:
            presets.pop()
    presets.sort(key=lambda item: (item[0], item[1]))
    presets = list(dict.fromkeys(presets))
    if not presets:
        raise SF2Error("这个音色库里没有读到预设：%s" % os.path.basename(path))
    return presets


def preset_label(bank, program, name=""):
    text = "%d:%03d" % (int(bank), int(program))
    return ("%s  %s" % (text, name)) if name else text


# 找默认预设时优先匹配的名字（洞箫这类民族吹管排在最前）
PREFER_WORDS = ("xiao", "洞箫", "箫", "dizi", "笛", "shakuhachi", "尺八",
                "erhu", "二胡", "pipa", "琵琶", "guzheng", "古筝", "koto",
                "piano", "钢")


def find_drum_preset(presets):
    """在预设表里找鼓组，返回 (bank, prog, name) 或 None。"""
    for bank, program, name in presets:
        low = name.lower()
        if "drum" in low or "鼓" in name or "perc" in low:
            return (bank, program, name)
    for bank, program, name in presets:
        if bank == 128:
            return (bank, program, name)
    return None


def pick_default_preset(presets):
    """挑一个默认预设：优先民族吹管名字，其次钢琴，再次第一个。"""
    for word in PREFER_WORDS:
        for bank, program, name in presets:
            if word.lower() in name.lower():
                return (bank, program, name)
    for bank, program, name in presets:
        if bank == 0 and program == 0:
            return (bank, program, name)
    return presets[0]


def resolve_preset(presets, spec):
    """把用户给的写法解析成 (bank, prog, name)。

    spec 可以是 None（自动挑）、"0:73" / "73" / 73（编号）、"洞箫"（名字片段）。
    """
    if spec is None or (isinstance(spec, str) and not spec.strip()):
        return pick_default_preset(presets)
    if isinstance(spec, (tuple, list)) and len(spec) >= 2:
        bank, program = int(spec[0]), int(spec[1])
        for b, p, n in presets:
            if b == bank and p == program:
                return (b, p, n)
        return (bank, program, "")
    text = str(spec).strip()
    if ":" in text:
        left, right = text.split(":", 1)
        try:
            bank, program = int(left.strip()), int(right.strip())
            for b, p, n in presets:
                if b == bank and p == program:
                    return (b, p, n)
            return (bank, program, "")
        except ValueError:
            pass
    try:
        program = int(text)
        for b, p, n in presets:
            if p == program and b == 0:
                return (b, p, n)
        for b, p, n in presets:
            if p == program:
                return (b, p, n)
        return (0, program, "")
    except ValueError:
        pass
    low = text.lower()
    hits = [item for item in presets if low in item[2].lower()]
    if hits:
        return hits[0]
    raise SF2Error("音色库里找不到预设“%s”，可用 --list-presets 查看全部名称" % spec)


# ----------------------------------------------------------------------------
# 合成器
# ----------------------------------------------------------------------------
class SoundFontSynth(object):
    """一个 SF2 合成器实例。

    offline=True：不接声卡，可用 render() 逐块拉音频（导出用）。
    offline=False：启动音频输出（实时播放用），render() 也可用。
    """

    def __init__(self, soundfont=None, sample_rate=44100, gain=1.0, offline=False,
                 driver="", preset=None, drum_preset=None, soundfonts=None,
                 preset_index=0):
        # soundfont 既可以是单个路径，也可以是路径列表；soundfonts 显式给列表时优先。
        if soundfonts:
            paths = list(soundfonts)
        elif isinstance(soundfont, (list, tuple)):
            paths = list(soundfont)
        elif soundfont:
            paths = [soundfont]
        else:
            paths = []
        cleaned = []
        for item in paths:
            if not item:
                continue
            ap = os.path.abspath(item)
            if ap not in cleaned:
                cleaned.append(ap)
        self.soundfonts = cleaned
        self.soundfont = cleaned[0] if cleaned else None   # 兼容旧属性：主音色库
        self.preset_index = int(preset_index or 0)
        self.sample_rate = int(sample_rate)
        self.gain = float(gain)
        self.offline = bool(offline)
        self.driver = driver or ""
        self.drum_preset = drum_preset
        self.audio_driver = "offline" if offline else ""
        self._fl = None
        self._synth = None
        self._sfid = None
        self._sfids = []
        self._closed = False
        self._ch_preset = {}
        self._ch_index = {}
        self.presets = []
        self.library_presets = []
        if self.soundfont and os.path.isfile(self.soundfont):
            self.presets = read_sf2_presets(self.soundfont)
        self._read_library_presets()
        self._open(preset)

    def _read_library_presets(self):
        """合并所有已挂载音色库的预设，得到 [(库序号, 音库号, 预设号, 名称), ...]。

        第一个库读不出来会抛出（与旧行为一致），其余库读不出来只跳过。
        """
        out = [(0, b, pr, nm) for (b, pr, nm) in self.presets]
        for i, pth in enumerate(self.soundfonts[1:], start=1):
            try:
                for b, pr, nm in read_sf2_presets(pth):
                    out.append((int(i), int(b), int(pr), nm))
            except SF2Error:
                continue
        self.library_presets = out
        return out

    def library_of(self, index):
        """取第 index 个音色库的绝对路径；越界返回 None。"""
        i = int(index)
        if 0 <= i < len(self.soundfonts):
            return self.soundfonts[i]
        return None

    # ---- 打开 ----
    def _open(self, preset):
        self._fl = load_fluidsynth()
        try:
            self._synth = self._fl.Synth(samplerate=float(self.sample_rate),
                                         gain=self.gain)
        except TypeError:
            self._synth = self._fl.Synth()
        if not self.offline:
            self._start_audio()
        self._sfids = []
        for pth in self.soundfonts:
            if not os.path.isfile(pth):
                raise SF2Error("找不到音色库文件：%s" % pth)
            sid = self._synth.sfload(pth)
            if not sid or int(sid) < 0:
                raise SF2Error("音色库加载失败（文件可能损坏或不是 SF2）：%s"
                               % os.path.basename(pth))
            self._sfids.append(int(sid))
        self._sfid = self._sfids[0] if self._sfids else None   # 兼容旧属性
        if preset:
            try:
                bank, program = int(preset[0]), int(preset[1])
            except Exception:
                bank, program = 0, 0
            self.select_preset(bank, program, index=self.preset_index)

    def _start_audio(self):
        attempts = [self.driver] if self.driver else \
            ["", "dsound", "wasapi", "directsound", "coreaudio", "alsa", "pulseaudio"]
        problems = []
        for drv in attempts:
            try:
                if drv:
                    self._synth.start(driver=drv)
                else:
                    self._synth.start()
                self.audio_driver = str(drv or "default")
                return
            except Exception as exc:
                problems.append("%s：%s" % (drv or "系统默认", exc))
        raise SF2Error("内置合成器无法启动音频输出。可改用系统 MIDI 音源，或指定驱动。\n%s"
                       % "；".join(problems))

    # ---- 查询 ----
    @property
    def opened(self):
        return self._synth is not None and not self._closed

    def preset_of(self, channel):
        return self._ch_preset.get(int(channel))

    # ---- 预设 ----
    def sfid_of(self, index=0):
        """取第 index 个音色库在合成器里的装载号；越界返回 None。"""
        i = int(index)
        if 0 <= i < len(self._sfids):
            return self._sfids[i]
        return None

    def select_preset(self, bank, program, channel=None, index=0):
        """给通道选预设；index 指定用第几个已挂载的音色库（从 0 起）。"""
        if self._synth is None or not self._sfids:
            raise SF2Error("合成器或音色库尚未就绪")
        i = int(index)
        if i < 0 or i >= len(self._sfids):
            raise SF2Error("音色库序号超出范围：%d（已挂载 %d 个）"
                           % (i, len(self._sfids)))
        sfid = self._sfids[i]
        chans = list(range(16)) if channel is None else [int(channel)]
        for ch in chans:
            b, p = int(bank), int(program)
            if ch == DRUM_CHANNEL and self.drum_preset:
                b, p = int(self.drum_preset[0]), int(self.drum_preset[1])
            try:
                self._synth.program_select(ch, sfid, b, p)
            except Exception as exc:
                raise SF2Error("选择预设失败（音色库 %d，音库 %d 预设 %d）：%s"
                               % (i, b, p, exc))
            self._ch_preset[ch] = (b, p)
            self._ch_index[ch] = i
        return (int(bank), int(program))

    def program_select(self, channel, bank, program, index=0):
        """只给某一个通道选预设（多轨时每条轨一个通道）。"""
        return self.select_preset(bank, program, channel=channel, index=index)

    def preset_library_of(self, channel):
        """取某通道当前所用音色库的序号。"""
        return self._ch_index.get(int(channel), 0)

    # ---- 发声 ----
    def note_on(self, channel, pitch, velocity=100):
        if self._synth is None:
            return
        self._synth.noteon(int(channel), int(pitch), max(1, min(127, int(velocity))))

    def note_off(self, channel, pitch):
        if self._synth is None:
            return
        self._synth.noteoff(int(channel), int(pitch))

    def control_change(self, channel, control, value):
        if self._synth is None:
            return
        self._synth.cc(int(channel), int(control), int(value))

    def pitch_bend(self, channel, value):
        if self._synth is None:
            return
        self._synth.pitch_bend(int(channel), int(value))

    def all_notes_off(self):
        """所有通道松开所有音，避免停止后留下长音。"""
        if self._synth is None:
            return
        for ch in range(16):
            try:
                self._synth.cc(ch, 123, 0)   # All Notes Off
            except Exception:
                pass

    def reset(self):
        if self._synth is None:
            return
        try:
            self._synth.system_reset()
        except Exception:
            pass

    # ---- 渲染 ----
    def render(self, frames):
        """推进 frames 个采样帧，返回 float32 数组，形状 (frames, 2)。"""
        if self._synth is None:
            raise SF2Error("合成器尚未打开")
        n = int(frames)
        if n <= 0:
            return np.zeros((0, 2), dtype=np.float32)
        buf = self._synth.get_samples(n)
        arr = np.asarray(buf)
        need = n * 2
        if arr.size < need:
            arr = np.resize(arr, need)
        arr = arr[:need].reshape(n, 2).astype(np.float32) / 32768.0
        return arr

    def set_gain(self, gain):
        self.gain = float(gain)
        if self._synth is not None:
            try:
                self._synth.set_gain(self.gain)
            except Exception:
                pass

    # ---- 关闭 ----
    def close(self):
        if self._closed:
            return
        self._closed = True
        synth = self._synth
        self._synth = None
        if synth is not None:
            try:
                synth.delete()
            except Exception:
                pass


def collect_presets(paths):
    """把多个音色库的预设合并成 [(库序号, 音库号, 预设号, 名称), ...]。

    读不出来的库直接跳过，不影响其它库。
    """
    out = []
    for i, p in enumerate(paths or []):
        try:
            for b, pr, nm in read_sf2_presets(p):
                out.append((int(i), int(b), int(pr), nm))
        except SF2Error:
            continue
    return out


def catalog_label(index, bank, program, name="", one_based=True):
    """界面里展示一条自定义音色库预设：`库1 · 0:073  洞箫`。"""
    shown = int(index) + 1 if one_based else int(index)
    return "库%d · %s" % (shown, preset_label(bank, program, name))


def library_summary(path):
    """给界面用的一行摘要：预设数量与几个示例。"""
    try:
        presets = read_sf2_presets(path)
    except SF2Error as exc:
        return str(exc)
    head = "，".join(preset_label(b, p, n) for b, p, n in presets[:3])
    more = "" if len(presets) <= 3 else " 等"
    return "共 %d 个预设：%s%s" % (len(presets), head, more)
