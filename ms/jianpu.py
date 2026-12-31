# -*- coding: utf-8 -*-
"""简谱图片 → MIDI。

把简谱图片里的数字谱识别成音符，可以导出成 MIDI 文件，也可以导入当前工程。

识别分三层，任何一层出问题都不会让程序崩掉：
  1. 版面分析：连通域 + 形态学剥离横线，分出数字、减时线、增时线、八度点、附点、小节线
  2. 数字识别：优先 Tesseract（装了才用），其次程序内置的字形比对
  3. 组装成"简谱文本"再解析成音符 —— 文本可以手工改，改完再转换

简谱文本语法（程序自己产出的、也可以手写）：

    1 2 3 4 5 6 7     中音区，每个音 1 拍（四分音符）
    1^  1^^           高八度、高两个八度（' 是同义写法）
    3v  3vv           低八度、低两个八度（, 是同义写法）
    5//               减时线：一条减半，两条减到 1/4（十六分音符）
    5 -               增时线：每多一个加一拍（写作 5- 也行）
    4.                附点：时值变成 1.5 倍（4/. 是附点八分）
    #4  b7            升号、降号（写在数字前）
    0                 休止符，同样可以带减时线和附点
    |                 小节线（只用来对齐和校验，本身不发声）
    ~                 延音：这个音不另起，把时值并进前一个音
    空格、换行          分隔用，换行不影响时间轴

音符之间请用空格或小节线分隔；逗号一律表示低八度。
"""

from __future__ import annotations

import os
import re
import unicodedata

import numpy as np

# ----------------------------------------------------------------------------
# 乐理常量
# ----------------------------------------------------------------------------

KEY_TONIC = {
    "C": 0, "C#": 1, "DB": 1, "D": 2, "D#": 3, "EB": 3, "E": 4,
    "F": 5, "F#": 6, "GB": 6, "G": 7, "G#": 8, "AB": 8, "A": 9,
    "A#": 10, "BB": 10, "B": 11,
}
KEY_CHOICES = ["C", "bD", "D", "bE", "E", "F", "#F", "G", "bA", "A", "bB", "B"]

DEGREE_SEMITONE = {1: 0, 2: 2, 3: 4, 4: 5, 5: 7, 6: 9, 7: 11}

BASE_PITCH = 60                      # 1=C 时中音区 do 的音高（C4）
DEFAULT_TEMPO = 120.0
DEFAULT_BEATS_PER_BAR = 4
OCR_MIN_CONF = 55.0                  # 低于这个置信度就写成 ? 交人工校对


class JianpuError(Exception):
    """简谱相关的可读错误。"""


_BARS_RE = re.compile(r"^(\d+)(?:\s*/\s*(\d+))?$")


def parse_beats(text, default=4):
    """把「4」「4/4」「3/4」这类拍号写法解析成分子；写错返回 None。

    default 在填写为空时启用；传 0 表示「交给调用方按图片推断」。
    """
    raw = str(text or "").strip().replace("／", "/")
    if not raw:
        return int(default)
    m = _BARS_RE.match(raw)
    if not m:
        return None
    num = int(m.group(1))
    if m.group(2):
        den = int(m.group(2))
        if den not in (2, 4, 8, 16):
            return None
    if num < 1 or num > 12:
        return None
    return num


def norm_key(name):
    """把各种写法的调号规范成 KEY_TONIC 的键。"""
    if not name:
        return "C"
    s = str(name).strip().replace("调", "").replace("＝", "=").replace("=", " ")
    parts = s.split()
    s = parts[-1] if parts else "C"
    s = s.upper().replace("♭", "B").replace("♯", "#").replace("降", "B").replace("升", "#")
    if len(s) >= 2 and s[0] == "B" and s[1] in "ABCDEFG":
        s = s[1] + "B" + s[2:]
    if s in KEY_TONIC:
        return s
    return "C"


def key_label(key):
    """给用户看的调号写法，如 1=D。"""
    return "1=%s" % norm_key(key)


# ----------------------------------------------------------------------------
# 音符与乐谱
# ----------------------------------------------------------------------------

class JianpuNote(object):
    """简谱上的一个音（或休止）。时值以拍为单位。"""

    __slots__ = ("degree", "octave", "beats", "accidental", "tie", "line",
                 "conf", "bar_after", "uncertain")

    def __init__(self, degree=1, octave=0, beats=1.0, accidental=0,
                 tie=False, line=1, conf=100.0, bar_after=False):
        self.degree = int(degree)          # 1..7，0 = 休止
        self.octave = int(octave)
        self.beats = float(beats)
        self.accidental = int(accidental)  # -1 降，0 原，+1 升
        self.tie = bool(tie)
        self.line = int(line)
        self.conf = float(conf)
        self.bar_after = bool(bar_after)
        self.uncertain = False

    @property
    def is_rest(self):
        return self.degree <= 0

    def pitch(self, key="C"):
        """算成 MIDI 音高，休止返回 None。"""
        if self.is_rest:
            return None
        base = BASE_PITCH + KEY_TONIC.get(norm_key(key), 0)
        return base + DEGREE_SEMITONE[self.degree] + 12 * self.octave + self.accidental

    def clone(self):
        return JianpuNote(self.degree, self.octave, self.beats, self.accidental,
                          self.tie, self.line, self.conf, self.bar_after)

    def __repr__(self):
        return "<JianpuNote %s%d o=%d b=%.3f h=%.0f%s>" % (
            {1: "#", -1: "b"}.get(self.accidental, ""), self.degree,
            self.octave, self.beats, self.conf, "" if not self.bar_after else " |")


class JianpuScore(object):
    """一张简谱：音符序列 + 调号、速度、拍号。"""

    def __init__(self, notes=None, key="C", tempo=DEFAULT_TEMPO,
                 beats_per_bar=DEFAULT_BEATS_PER_BAR,
                 title="", warnings=None):
        self.notes = list(notes or [])
        self.key = norm_key(key)
        self.tempo = float(tempo)
        self.beats_per_bar = int(beats_per_bar) if beats_per_bar else DEFAULT_BEATS_PER_BAR
        self.title = title or ""
        self.warnings = list(warnings or [])

    @property
    def beats(self):
        return sum(n.beats for n in self.notes)

    @property
    def seconds(self):
        return self.beats * 60.0 / max(1e-6, self.tempo)

    def seconds_per_beat(self):
        return 60.0 / max(1e-6, self.tempo)

    def playable(self):
        return [n for n in self.notes if not n.is_rest]

    def describe(self):
        return "%d 个音（含 %d 个休止）· %s · %d/4 拍 · %g BPM · 约 %.1f 秒" % (
            len(self.playable()), len([n for n in self.notes if n.is_rest]),
            key_label(self.key), self.beats_per_bar, self.tempo, self.seconds)


# ----------------------------------------------------------------------------
# 文本语法：解析 / 生成
# ----------------------------------------------------------------------------

def parse_text(text, key="C", tempo=DEFAULT_TEMPO, beats_per_bar=4, title=""):
    """把简谱文本解析成 JianpuScore。语法见模块开头。"""
    score = JianpuScore(key=key, tempo=tempo, beats_per_bar=beats_per_bar, title=title)
    notes = score.notes
    warnings = score.warnings

    pending = None          # 当前正在收集的音符（dict）
    pending_acc = 0         # 还没用掉的变音记号
    pending_tie = False     # 还没用掉的延音记号（作用于下一个音）
    line_no = 1
    bar_index = 0
    bar_notes = []
    uncertain = 0

    def flush():
        nonlocal pending
        if pending is None:
            return
        note = JianpuNote(degree=pending["degree"], octave=pending["octave"],
                          beats=max(1e-6, pending["beats"]),
                          accidental=pending["accidental"], tie=pending["tie"],
                          line=pending["line"], conf=pending["conf"])
        note.uncertain = bool(pending.get("uncertain"))
        if note.tie:
            target = None
            for prev in reversed(notes):
                if not prev.is_rest:
                    target = prev
                    break
            if target is None:
                warnings.append("第 %d 行：延音记号（~）前面没有音，已忽略" % note.line)
            else:
                target.beats += note.beats
                target.bar_after = target.bar_after or note.bar_after
                if not note.is_rest and note.degree != target.degree:
                    warnings.append("第 %d 行：延音后的音与前一个不同，已按前一个音延长" % note.line)
        else:
            notes.append(note)
            if not note.is_rest:
                bar_notes.append(note)
        pending = None

    i = 0
    n = len(text or "")
    while i < n:
        ch = text[i]
        if ch == "\n":
            line_no += 1
            i += 1
            continue
        if ch.isspace():
            i += 1
            continue
        if ch == "|":
            flush()
            if bar_notes:
                bar_index += 1
                total = sum(x.beats for x in bar_notes)
                if abs(total - beats_per_bar) > 0.011:
                    warnings.append("第 %d 行第 %d 小节共 %.2f 拍，与拍号 %d/4 不符"
                                    % (line_no, bar_index, total, beats_per_bar))
                bar_notes = []
            if notes:
                notes[-1].bar_after = True
            i += 1
            continue
        if ch in "#♯":
            pending_acc = 1
            i += 1
            continue
        if ch in "b♭":
            if pending_acc == 0:
                pending_acc = -1
                i += 1
                continue
            warnings.append("第 %d 行：数字前面已经有了一个变音记号，忽略了多余的 %r"
                            % (line_no, ch))
            i += 1
            continue
        if ch == "?" or ch == "？":
            flush()
            pending = dict(degree=1, octave=0, beats=1.0, tie=pending_tie,
                           accidental=pending_acc, line=line_no, conf=0.0, bar_after=False)
            pending["uncertain"] = True
            pending_acc = 0
            pending_tie = False
            warnings.append("第 %d 行：有一个音识别不确定（文本里的 ?），请改成正确的数字"
                            % line_no)
            uncertain += 1
            i += 1
            continue
        if ch.isdigit():
            if ch not in "01234567":
                warnings.append("第 %d 行：简谱只认 0~7，忽略了 %r" % (line_no, ch))
                i += 1
                continue
            flush()
            pending = dict(degree=int(ch), octave=0, beats=1.0, tie=pending_tie,
                           accidental=pending_acc, line=line_no, conf=100.0, bar_after=False)
            pending_acc = 0
            pending_tie = False
            i += 1
            continue
        # 以下都是作用在当前音符上的后缀记号
        if ch in "'’^":
            if pending is None:
                warnings.append("第 %d 行：八度记号 %r 前面没有音，已忽略" % (line_no, ch))
            else:
                pending["octave"] += 1
            i += 1
            continue
        if ch in ",，vV":
            if pending is None:
                warnings.append("第 %d 行：八度记号 %r 前面没有音，已忽略（音符之间请用空格分隔）"
                                % (line_no, ch))
            else:
                pending["octave"] -= 1
            i += 1
            continue
        if ch == "/":
            if pending is None:
                warnings.append("第 %d 行：减时线（/）前面没有音，已忽略" % line_no)
            else:
                pending["beats"] /= 2.0
            i += 1
            continue
        if ch == "-":
            if pending is None:
                warnings.append("第 %d 行：增时线（-）前面没有音，已忽略" % line_no)
            else:
                pending["beats"] += 1.0
            i += 1
            continue
        if ch == ".":
            if pending is None:
                warnings.append("第 %d 行：附点（.）前面没有音，已忽略" % line_no)
            else:
                pending["beats"] *= 1.5
            i += 1
            continue
        if ch == "~":
            pending_tie = True
            i += 1
            continue
        if ch in "()（）[]{}":
            i += 1
            continue
        if unicodedata.category(ch).startswith("L"):
            warnings.append("第 %d 行：忽略了不属于简谱的字符 %r" % (line_no, ch))
        i += 1

    flush()

    if pending_tie:
        warnings.append("第 %d 行末尾的延音记号（~）后面没有音，已忽略" % line_no)
    if bar_notes:
        total = sum(x.beats for x in bar_notes)
        if abs(total - beats_per_bar) > 0.011 and len(notes) > 1:
            warnings.append("最后一段（%.2f 拍）与拍号 %d/4 不符" % (total, beats_per_bar))
    if not notes and (text or "").strip():
        warnings.append("没有解析出任何音符，请检查文本是不是简谱")
    score.uncertain = uncertain
    return score


def _beats_to_marks(beats):
    """把时值折回（减时线条数, 是否附点, 增时线条数）。"""
    for k in range(0, 6):
        for dots in (1, 0):
            v = (1.0 / (2 ** k)) * (1.5 if dots else 1.0)
            dash = int(round(beats - v))
            if dash >= 0 and abs(v + dash - beats) < 1e-6:
                return k, dots, dash
    return 0, 0, max(0, int(round(beats - 1.0)))


def _note_to_token(note):
    parts = []
    if note.accidental > 0:
        parts.append("#")
    elif note.accidental < 0:
        parts.append("b")
    parts.append(str(note.degree))
    if note.octave > 0:
        parts.append("^" * note.octave)
    elif note.octave < 0:
        parts.append("v" * (-note.octave))
    under, dot, dash = _beats_to_marks(note.beats)
    parts.append("/" * under)
    parts.append("." * dot)
    parts.append(" -" * dash)
    if note.tie:
        parts.append("~")
    return "".join(parts)


def format_text(score, bars_per_line=4):
    """把乐谱写回简谱文本（按原图的行和每几小节折行）。"""
    lines = []
    buf = []
    buf_beats = 0.0
    bar_beats = 0.0
    bars = 0
    last_line = None
    for note in score.notes:
        if last_line is not None and note.line != last_line and buf:
            lines.append(" ".join(buf))
            buf = []
            bars = 0
        last_line = note.line
        buf.append(_note_to_token(note))
        bar_beats += note.beats
        buf_beats += note.beats
        done = note.bar_after or abs(bar_beats - score.beats_per_bar) < 0.011
        if done:
            buf.append("|")
            bar_beats = 0.0
            bars += 1
            if bars >= bars_per_line:
                lines.append(" ".join(buf))
                buf = []
                bars = 0
    if buf:
        lines.append(" ".join(buf))
    return "\n".join(lines) if lines else ""


# ----------------------------------------------------------------------------
# 乐谱 → 音符 / 工程 / MIDI
# ----------------------------------------------------------------------------

def score_to_notes(score):
    """把乐谱算成 (pitch, start_seconds, duration_seconds) 列表。"""
    spb = score.seconds_per_beat()
    out = []
    t = 0.0
    for note in score.notes:
        dur = max(0.01, note.beats * spb)
        if not note.is_rest:
            pitch = note.pitch(score.key)
            if pitch < 0 or pitch > 127:
                score.warnings.append("第 %d 行的音超出 MIDI 音域（算出 %d），已收到 0~127 内"
                                      % (note.line, pitch))
                pitch = max(0, min(127, pitch))
            out.append((pitch, t, dur))
        t += dur
    return out


def build_project(score, name=None, track_name="简谱轨", program=0, channel=0):
    """把一张简谱做成只有一条 MIDI 轨的工程。"""
    from . import model
    proj = model.Project(name or (score.title or "简谱工程"))
    proj.tempo = float(score.tempo)
    try:
        proj.time_signature = (int(score.beats_per_bar), 4)
    except Exception:
        pass
    track = proj.add_track(model.Track(track_name, "midi"))
    track.program = int(program)
    clip = model.MidiClip("简谱片段", 0.0, 2.0, channel=int(channel))
    for (pitch, start, dur) in score_to_notes(score):
        clip.add_note(pitch, start, dur, 96)
    if clip.notes:
        clip.fit_length(0.1)
    else:
        clip.length = 2.0
    track.add_clip(clip)
    return proj


def export_score_midi(score, path, ppq=480, name=None):
    """把一张简谱直接写成 MIDI 文件，返回写入的路径。"""
    from . import midi_io
    proj = build_project(score, name=name)
    if not proj.tracks[0].clips[0].notes:
        raise JianpuError("这张简谱里没有任何发声音符，没有内容可导出")
    midi_io.export_midi(proj, path, ppq=ppq)
    return path


def text_to_midi(text, path, key="C", tempo=DEFAULT_TEMPO, beats_per_bar=4):
    """简谱文本直接转 MIDI 文件。"""
    score = parse_text(text, key=key, tempo=tempo, beats_per_bar=beats_per_bar)
    return export_score_midi(score, path)


# ----------------------------------------------------------------------------
# 图片读写（Windows 中文路径安全）
# ----------------------------------------------------------------------------

def read_image_gray(path):
    """读成 (灰度图, 彩色图)。路径含中文也能读。"""
    import cv2
    if not os.path.exists(path):
        raise JianpuError("找不到图片文件：%s" % path)
    data = np.fromfile(path, dtype=np.uint8)
    if data.size == 0:
        raise JianpuError("图片是空文件：%s" % path)
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None or img.size == 0:
        raise JianpuError("这个文件读不出图像内容（不是常见图片格式？）：%s"
                          % os.path.basename(path))
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), img


def write_image(path, img):
    """写出图片，路径含中文也安全。"""
    import cv2
    ext = os.path.splitext(path)[1] or ".png"
    if ext.lower() not in (".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff"):
        ext = ".png"
    ok, buf = cv2.imencode(ext, img)
    if not ok:
        raise JianpuError("图片写出失败：%s" % path)
    buf.tofile(path)
    return path


# ----------------------------------------------------------------------------
# 数字识别引擎
# ----------------------------------------------------------------------------

TESSERACT_HINT = ("没找到 Tesseract（一款免费的文字识别程序），已改用程序内置的字形比对。"
                  "想更准可以去 github.com/UB-Mannheim/tesseract 装一个 Windows 版，"
                  "装好后本程序会自动使用它。")


class TesseractEngine(object):
    """用 Tesseract 识别单个数字。"""

    name = "Tesseract"

    def __init__(self):
        self._mod = None
        self._failed = None

    def available(self):
        if self._mod is not None:
            return True
        if self._failed is not None:
            return False
        try:
            import pytesseract
            pytesseract.get_tesseract_version()
        except Exception:
            self._failed = TESSERACT_HINT
            return False
        self._mod = pytesseract
        return True

    def reason(self):
        self.available()
        return self._failed or ""

    def _single_char_image(self, crop):
        """把裁剪区整理成 Tesseract 更喜欢的单字符图。

        原实现把附点、八度点和减时线一起交给 Tesseract，psm=10 时容易被
        当成多个字符或噪声；这里先取主字形、放大并加白边。
        """
        import cv2
        if crop.size == 0 or crop.shape[0] < 3 or crop.shape[1] < 2:
            return None
        bin_img = cv2.threshold(crop, 0, 255,
                                cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
        if bin_img is None or not bin_img.any():
            return None
        try:
            n, labels, stats, _c = cv2.connectedComponentsWithStats(
                (bin_img < 128).astype(np.uint8), connectivity=8)
            if n > 1:
                pick = max(range(1, n),
                           key=lambda i: stats[i][4] * (1 + stats[i][3]))
                bin_img = np.where(labels == pick, 0, 255).astype(np.uint8)
        except Exception:
            pass
        scale = 96.0 / max(1, bin_img.shape[0])
        img = cv2.resize(bin_img,
                         (max(10, int(bin_img.shape[1] * scale)), 96),
                         interpolation=cv2.INTER_CUBIC)
        return cv2.copyMakeBorder(img, 24, 24, 24, 24,
                                  cv2.BORDER_CONSTANT, value=255)

    def _read_one(self, img, psm):
        try:
            data = self._mod.image_to_data(
                img,
                config="--psm %d -c tessedit_char_whitelist=01234567" % psm,
                output_type=self._mod.Output.DICT)
        except Exception:
            return "", -1.0
        best, conf = "", -1.0
        for i, txt in enumerate(data.get("text", [])):
            txt = (txt or "").strip()
            try:
                c = float(data["conf"][i])
            except Exception:
                c = -1.0
            if txt and c >= conf:
                best, conf = txt, c
        if best and best[0] not in "01234567":
            return "", -1.0
        return best[:1], conf

    def recognize(self, crop):
        """crop：uint8 灰度、白底黑字。返回 (字符, 置信度)。"""
        img = self._single_char_image(crop)
        if img is None:
            return "", -1.0
        # psm=10 最适合单字符；置信度不足时再用 psm=8 复核，避免每个音都调用两次。
        best = self._read_one(img, 10)
        if best[1] < 82.0:
            ch, conf = self._read_one(img, 8)
            if ch and conf > best[1]:
                best = (ch, conf)
        return best


_TEMPLATE_FONTS = [
    "C:/Windows/Fonts/simsun.ttc",
    "C:/Windows/Fonts/simsunb.ttf",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/simkai.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Helvetica.ttc",
    # Windows 上其余常见西文字体（数字字形清楚，兜底用）
    "C:/Windows/Fonts/arial.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/tahoma.ttf",
    "C:/Windows/Fonts/verdana.ttf",
    "C:/Windows/Fonts/consola.ttf",
]


def _find_font_paths(limit=10):
    """收集多个能渲染数字的系统字体，用于内置字形投票。

    只用一个字体时，截图换一种字体（雅黑、黑体、宋体、Arial）就可能把
    1/7、3/5、6/0 认错；多字体模板投票能明显降低这种系统性误差。
    """
    out = []
    for p in _TEMPLATE_FONTS:
        if os.path.isfile(p) and p not in out:
            out.append(p)
    for d in ("C:/Windows/Fonts", "/usr/share/fonts", "/System/Library/Fonts",
              "/usr/local/share/fonts", os.path.expanduser("~/.fonts")):
        try:
            names = sorted(os.listdir(d))
        except Exception:
            continue
        for name in names:
            if not name.lower().endswith((".ttf", ".ttc", ".otf")):
                continue
            p = os.path.join(d, name)
            if os.path.isfile(p) and p not in out:
                out.append(p)
            if len(out) >= max(1, int(limit)):
                return out[:max(1, int(limit))]
    return out[:max(1, int(limit))]


def _find_font_path():
    """兼容旧接口：返回第一个可用字体。"""
    paths = _find_font_paths(1)
    return paths[0] if paths else None


def _cv2_or_error():
    """图像处理组件；缺了就抛中文提示，而不是让用户看到英文报错。"""
    try:
        import cv2
    except Exception as exc:
        raise JianpuError(
            "这个功能需要图像处理组件 opencv-python，请先执行 "
            "python -m pip install opencv-python（打包版已自带，无需安装）。"
            "（原因：%s）" % exc)
    return cv2


def _normalize_mask(mask, size):
    """紧贴包围盒 → 等比缩放（长边 = size）→ 居中放进 size×size 方形画布。"""
    import cv2
    if mask is None or not mask.any():
        return None
    rows = np.any(mask, axis=1)
    cols = np.any(mask, axis=0)
    y0, y1 = np.where(rows)[0][[0, -1]]
    x0, x1 = np.where(cols)[0][[0, -1]]
    sub = mask[y0:y1 + 1, x0:x1 + 1]
    h, w = sub.shape
    if h < 1 or w < 1:
        return None
    k = float(size) / float(max(h, w))
    nh = max(1, min(size, int(round(h * k))))
    nw = max(1, min(size, int(round(w * k))))
    big = cv2.resize(sub.astype(np.uint8) * 255, (nw, nh),
                     interpolation=cv2.INTER_AREA)
    canvas = np.zeros((size, size), dtype=bool)
    oy = (size - nh) // 2
    ox = (size - nw) // 2
    canvas[oy:oy + nh, ox:ox + nw] = big > 127
    return canvas


class TemplateEngine(object):
    """内置多字体字形比对：用多种系统字体渲染 0~7，再按形状投票。

    输出置信度仍是 0~100。它不依赖 Tesseract，适合作为兜底和交叉验证。
    """

    name = "内置字形比对"
    min_conf = 45.0

    def __init__(self, size=64, max_fonts=8):
        self.size = int(size)
        self.max_fonts = int(max_fonts)
        self._templates = None
        self._font_count = 0
        self._reason = ""

    def available(self):
        if self._templates is not None:
            return True
        try:
            from PIL import Image, ImageDraw, ImageFont
        except Exception as exc:
            self._reason = "缺少图像处理组件 Pillow（%s），内置字形比对不可用" % exc
            return False
        paths = _find_font_paths(self.max_fonts)
        if not paths:
            self._reason = "系统里没找到可用的字体文件，内置字形比对不可用"
            return False
        size = self.size
        templates = []
        loaded = 0
        for font_path in paths:
            try:
                font = ImageFont.truetype(font_path, 72)
            except Exception:
                continue
            grids = {}
            for ch in "01234567":
                im = Image.new("L", (size * 2, size * 2), 255)
                ImageDraw.Draw(im).text((16, 16), ch, font=font, fill=0)
                if not im.getbbox():
                    continue
                mask = np.asarray(im, dtype=np.uint8) < 128
                g = _normalize_mask(mask, size)
                if g is None:
                    continue
                grids[ch] = g
            if len(grids) == 8:
                templates.append(grids)
                loaded += 1
        if not templates:
            self._reason = "字体渲染不出数字模板，内置字形比对不可用"
            return False
        self._templates = templates
        self._font_count = loaded
        return True

    def reason(self):
        self.available()
        return self._reason

    def _mask(self, crop):
        """取裁剪里的主字形。附点、八度点和减时线不参与数字识别。"""
        import cv2
        if getattr(crop, "size", 0) == 0 or crop.shape[0] < 3 or crop.shape[1] < 2:
            return None
        bin_img = cv2.threshold(crop, 0, 255,
                                cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1] < 128
        if not bin_img.any():
            return None
        try:
            n, labels, stats, _ = cv2.connectedComponentsWithStats(
                bin_img.astype(np.uint8), connectivity=8)
        except Exception:
            return _normalize_mask(bin_img, self.size)
        if n <= 1:
            return _normalize_mask(bin_img, self.size)
        # 主字形优先“面积 × 高度”，比只看高度更稳：防止粗大的附点抢走数字。
        pick = max(range(1, n), key=lambda i: stats[i][4] * (1 + stats[i][3]))
        return _normalize_mask(labels == pick, self.size)

    def recognize(self, crop):
        import cv2
        if not self.available():
            return "", -1.0
        canvas = self._mask(crop)
        if canvas is None:
            return "", -1.0
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
        probe = cv2.dilate(canvas.astype(np.uint8), kernel).astype(bool)
        by_char = {ch: [] for ch in "01234567"}
        winners = []
        for grids in self._templates:
            local = []
            for ch, tpl in grids.items():
                t_d = cv2.dilate(tpl.astype(np.uint8), kernel).astype(bool)
                inter = float(np.logical_and(probe, t_d).sum())
                union = float(np.logical_or(probe, t_d).sum())
                if union <= 0:
                    continue
                score = inter / union
                by_char[ch].append(score)
                local.append((score, ch))
            if local:
                local.sort(reverse=True)
                winners.append(local[0][1])
        if not any(by_char.values()):
            return "", -1.0
        means = {ch: float(np.mean(v)) for ch, v in by_char.items() if v}
        maxima = {ch: float(np.max(v)) for ch, v in by_char.items() if v}
        votes = {ch: winners.count(ch) for ch in by_char if by_char[ch]}
        # 最高分代表“最像的字体”，平均分防止某一种字体的偶然高分压过多数。
        best = max(means, key=lambda ch: (means[ch], maxima[ch], votes[ch]))
        score = 0.68 * maxima[best] + 0.32 * means[best]
        if self._font_count > 1:
            score += 0.035 * votes[best]
            score = min(0.99, score)
        return best, score * 100.0


class HybridEngine(object):
    """自动模式：Tesseract 与多字体内置比对互相校验。

    两个引擎一致时直接采用；不一致时把模板置信度归一化后与 Tesseract
    比较，避免 Tesseract 对单字符 psm 模式偶尔把 1/7、6/0 认错。
    """

    name = "多引擎融合"
    min_conf = 45.0

    def __init__(self):
        self.tesseract = TesseractEngine()
        self.template = TemplateEngine()
        ok_t = self.tesseract.available()
        ok_p = self.template.available()
        self.name = ("多引擎融合" if ok_t and ok_p else
                     self.tesseract.name if ok_t else self.template.name)

    def available(self):
        return self.tesseract.available() or self.template.available()

    def reason(self):
        return "；".join(x for x in (self.tesseract.reason(), self.template.reason()) if x)

    @staticmethod
    def _template_conf(conf):
        """把模板 IoU 分数大致映射到 0~100 的置信度尺度。"""
        if conf < 0:
            return -1.0
        return max(-1.0, min(100.0, (float(conf) - 35.0) * 100.0 / 45.0))

    def recognize(self, crop):
        t_ch, t_conf = self.tesseract.recognize(crop) if self.tesseract.available() else ("", -1.0)
        p_ch, p_conf = self.template.recognize(crop) if self.template.available() else ("", -1.0)
        if not t_ch and not p_ch:
            return "", -1.0
        if not t_ch:
            return p_ch, p_conf
        if not p_ch:
            return t_ch, t_conf
        if t_ch == p_ch:
            # 一致时给更高置信度，减少被 OCR_MIN_CONF 误判为 ?。
            return t_ch, max(t_conf, self._template_conf(p_conf) + 10.0)
        p_norm = self._template_conf(p_conf)
        if t_conf >= OCR_MIN_CONF and t_conf >= p_norm + 12.0:
            return t_ch, t_conf
        if p_conf >= self.template.min_conf and p_norm >= t_conf:
            return p_ch, p_conf
        return (t_ch, t_conf) if t_conf >= p_norm else (p_ch, p_conf)


_TESS = None
_TMPL = None
_HYBRID = None


def get_engine(which="auto"):
    """取识别引擎：auto（多引擎融合）/ tesseract / template。"""
    global _TESS, _TMPL, _HYBRID
    if _TESS is None:
        _TESS = TesseractEngine()
    if _TMPL is None:
        _TMPL = TemplateEngine()
    if which in ("auto", "hybrid", "融合", "多引擎融合"):
        if _HYBRID is None:
            _HYBRID = HybridEngine()
        if not _HYBRID.available():
            raise JianpuError("没有可用的简谱数字识别引擎：%s" % _HYBRID.reason())
        return _HYBRID
    if which == "tesseract":
        if not _TESS.available():
            raise JianpuError("没有可用的 Tesseract：%s" % _TESS.reason())
        return _TESS
    if which == "template":
        if not _TMPL.available():
            raise JianpuError("内置字形比对不可用：%s" % _TMPL.reason())
        return _TMPL
    raise JianpuError("未知的简谱识别引擎：%s" % which)


def engine_status():
    """(是否可用, 说明文字)。"""
    global _TESS, _TMPL
    try:
        _cv2_or_error()
    except JianpuError as exc:
        return False, str(exc)
    if _TESS is None:
        _TESS = TesseractEngine()
    if _TMPL is None:
        _TMPL = TemplateEngine()
    ok_t = _TESS.available()
    ok_p = _TMPL.available()
    if ok_t and ok_p:
        mode = "自动模式为多引擎融合（Tesseract + 多字体内置比对）"
    else:
        mode = "自动模式使用可用引擎"
    parts = ["Tesseract 可用" if ok_t else "Tesseract 没装（用内置多字体字形比对）",
             "内置多字体字形比对可用（%d 种字体）" % _TMPL._font_count
              if ok_p else "内置字形比对不可用（%s）" % _TMPL.reason(),
             mode]
    return (ok_t or ok_p), "；".join(parts)


# ----------------------------------------------------------------------------
# 版面分析
# ----------------------------------------------------------------------------

def _binarize(gray, target_short=900, max_short=2600):
    """灰度 → 二值图（前景为 255）。顺带做缩放、去噪。"""
    import cv2
    h, w = gray.shape[:2]
    short = min(h, w)
    if short < 320:
        scale = target_short / float(max(1, short))
        gray = cv2.resize(gray, (int(w * scale), int(h * scale)),
                          interpolation=cv2.INTER_CUBIC)
    elif short > max_short:
        scale = max_short / float(short)
        gray = cv2.resize(gray, (int(w * scale), int(h * scale)),
                          interpolation=cv2.INTER_AREA)
    if min(gray.shape[:2]) >= 5:
        gray = cv2.medianBlur(gray, 3)
    _, bin1 = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    ink = float((bin1 > 0).sum()) / float(bin1.size)
    if ink > 0.55 or ink < 0.003:
        # 反色图或极端光照：用自适应阈值兜底
        bin2 = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C,
                                     cv2.THRESH_BINARY_INV, 31, 12)
        ink2 = float((bin2 > 0).sum()) / float(bin2.size)
        if 0.002 < ink2 < 0.6:
            bin1 = bin2
    # 去孤立小噪点
    bin1 = cv2.morphologyEx(bin1, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
    return gray, bin1


def _estimate_skew(bin_img):
    """从近似水平笔画估计小幅倾斜角（度）。没有把握返回 0。"""
    import cv2
    h, w = bin_img.shape[:2]
    min_len = max(40, int(min(w, h) * 0.18))
    lines = cv2.HoughLinesP(bin_img, 1, np.pi / 180.0, threshold=80,
                            minLineLength=min_len,
                            maxLineGap=max(5, int(h * 0.02)))
    if lines is None:
        return 0.0
    angles = []
    for x1, y1, x2, y2 in np.asarray(lines).reshape(-1, 4):
        dx, dy = float(x2 - x1), float(y2 - y1)
        if abs(dx) < 1e-6:
            continue
        ang = np.degrees(np.arctan2(dy, dx))
        # 只用近水平线：小节线、增时线、减时线最可靠，竖线/斜笔画不参与。
        if 0.12 < abs(ang) < 8.0:
            angles.append(float(ang))
    if len(angles) < 3:
        return 0.0
    med = float(np.median(angles))
    # Hough 线方向可能相反；统一符号后中位数太分散就不旋转。
    if med < 0:
        angles = [-a for a in angles]
        med = -med
    spread = float(np.percentile(angles, 75) - np.percentile(angles, 25))
    if spread > 2.0:
        return 0.0
    return med


def _deskew(gray, bin_img, color):
    """小幅自动摆正。手机拍照常差 1~3 度，这会显著影响连通域和行分组。"""
    import cv2
    angle = _estimate_skew(bin_img)
    if not angle or abs(angle) < 0.12:
        return gray, bin_img, color, 0.0
    h, w = gray.shape[:2]
    mat = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), angle, 1.0)
    flags = cv2.INTER_CUBIC
    gray2 = cv2.warpAffine(gray, mat, (w, h), flags=flags,
                           borderMode=cv2.BORDER_CONSTANT, borderValue=255)
    bin2 = cv2.warpAffine(bin_img, mat, (w, h), flags=flags,
                          borderMode=cv2.BORDER_CONSTANT, borderValue=0)
    color2 = cv2.warpAffine(color, mat, (w, h), flags=flags,
                            borderMode=cv2.BORDER_CONSTANT, borderValue=(255, 255, 255))
    return gray2, bin2, color2, angle


def _components(mask, min_area=6):
    """连通域 → dict 列表。"""
    import cv2
    n, _labels, stats, _cent = cv2.connectedComponentsWithStats(mask, 8)
    out = []
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if area < min_area:
            continue
        out.append(dict(x=int(x), y=int(y), w=int(w), h=int(h), area=int(area)))
    return out


def _height_ref(parts):
    hs = np.array([p["h"] for p in parts], dtype=float)
    if hs.size == 0:
        return 10.0
    return max(7.0, float(np.percentile(hs, 70)))


def _split_by_morphology(bin_img, h_ref0):
    """把横线（减时线/增时线）用形态学单独拎出来，剩下的就是数字、点和竖线。"""
    import cv2
    klen = max(9, int(h_ref0 * 0.80))
    horiz = cv2.morphologyEx(bin_img, cv2.MORPH_OPEN,
                             cv2.getStructuringElement(cv2.MORPH_RECT, (klen, 1)))
    digits_img = cv2.subtract(bin_img, horiz)
    return horiz, digits_img


def _classify(parts, h_ref, digits_only=True):
    """给部件打类型标签。"""
    for p in parts:
        w, h = p["w"], p["h"]
        ratio = w / float(max(1, h))
        if ratio >= 2.2 and h <= 0.20 * h_ref:
            p["k"] = "LINE"
        elif h >= 0.7 * h_ref and ratio >= 0.95:
            p["k"] = "TEXT"
        elif h >= 0.55 * h_ref and ratio >= 0.30 and p["area"] >= 0.06 * h_ref * h_ref:
            p["k"] = "DIGIT"
        elif h >= 0.80 * h_ref and ratio <= 0.25:
            p["k"] = "BAR"
        elif h <= 0.42 * h_ref and w <= 0.42 * h_ref and 0.4 <= ratio <= 2.6:
            p["k"] = "DOT"
        else:
            p["k"] = "OTHER"
    return parts


def _group_rows(parts, h_ref):
    """以 DIGIT 为锚把图分成若干行。"""
    anchors = sorted([p for p in parts if p["k"] == "DIGIT"],
                     key=lambda p: p["y"] + p["h"] / 2.0)
    rows = []
    cur = None
    for p in anchors:
        c = p["y"] + p["h"] / 2.0
        if cur is None or abs(c - cur["c"]) > 0.65 * h_ref:
            cur = dict(c=c, items=[p])
            rows.append(cur)
        else:
            cur["items"].append(p)
            cur["c"] = float(np.mean([q["y"] + q["h"] / 2.0 for q in cur["items"]]))
    for r in rows:
        r["top"] = min(q["y"] for q in r["items"])
        r["bot"] = max(q["y"] + q["h"] for q in r["items"])
    return rows


def _assign_to_rows(parts, rows, h_ref):
    """把点、线、竖线归到最近的一行。"""
    for p in parts:
        if p["k"] == "DIGIT":
            continue
        if p["k"] == "TEXT":
            continue
        c = p["y"] + p["h"] / 2.0
        best, dist = None, 1e18
        for r in rows:
            if r["top"] <= c <= r["bot"]:
                d = 0.0
            else:
                d = min(abs(c - r["top"]), abs(c - r["bot"]))
            if d < dist:
                best, dist = r, d
        if best is not None and dist <= 1.4 * h_ref:
            best.setdefault("extra", []).append(p)


def _x_overlap(a, b):
    return max(0, min(a["x"] + a["w"], b["x"] + b["w"]) - max(a["x"], b["x"]))


def _build_row_symbols(row, gray, engine, ocr_min_conf, stats):
    """把一行的部件组装成 token 序列。

    点的分配分两遍：先按"数字正上下方"认八度点，再按"数字右侧"认附点，
    免得远处的低八度点被别的数字抢去当附点。
    """
    digits = sorted([p for p in row["items"] if p["k"] == "DIGIT"], key=lambda p: p["x"])
    lines = sorted([p for p in row.get("extra", []) if p["k"] == "LINE"], key=lambda p: p["x"])
    dots = sorted([p for p in row.get("extra", []) if p["k"] == "DOT"], key=lambda p: p["x"])
    bars = sorted([p for p in row.get("extra", []) if p["k"] == "BAR"], key=lambda p: p["x"])
    h_ref = row.get("h_ref", 44)

    used_line = set()
    used_dot = set()
    items = []

    for p in digits:
        cx = p["x"] + p["w"] / 2.0
        top, bot = p["y"], p["y"] + p["h"]
        pad_x = max(4, int(p["w"] * 0.12))
        pad_y = max(6, int(p["h"] * 0.15))
        y0 = max(0, p["y"] - pad_y)
        y1 = min(gray.shape[0], bot + pad_y)
        x0 = max(0, p["x"] - pad_x)
        x1 = min(gray.shape[1], p["x"] + p["w"] + pad_x)
        crop = gray[y0:y1, x0:x1]
        ch, conf = ("", -1.0) if crop.size == 0 else engine.recognize(crop)
        rec = dict(p=p, x=p["x"], degree=int(ch) if ch.isdigit() else 1,
                   recognised=bool(ch.isdigit()
                                   and conf >= getattr(engine, "min_conf", ocr_min_conf)),
                   conf=conf, up=0, dn=0, under=0, dash=0, dotted=False)
        # 线：紧贴数字右侧的是增时线，压在数字下方的是减时线
        for p2 in lines:
            if id(p2) in used_line:
                continue
            cy = p2["y"] + p2["h"] / 2.0
            ov = _x_overlap(p, p2)
            # 增时线要贴在数字右侧：距离上限放宽到约一个字高，
            # 否则小节末尾的 "-" 会因几像素之差被漏掉
            right_ok = (p["x"] + p["w"] - 2 <= p2["x"]
                        <= p["x"] + p["w"] + max(10, int(1.6 * p["w"]),
                                                 int(0.6 * h_ref)))
            if right_ok and top - p["h"] * 0.05 <= cy <= bot + p["h"] * 0.05:
                rec["dash"] += 1
                used_line.add(id(p2))
            elif ov >= 0.45 * min(p["w"], p2["w"]) and cy >= bot - 0.15 * p["h"]:
                rec["under"] += 1
                used_line.add(id(p2))
        # 点：正上方 = 高八度，正下方 = 低八度
        for p2 in dots:
            cx2 = p2["x"] + p2["w"] / 2.0
            cy = p2["y"] + p2["h"] / 2.0
            if abs(cx2 - cx) > 0.75 * p["w"]:
                continue
            if cy < top:
                rec["up"] += 1
                used_dot.add(id(p2))
            elif cy > bot:
                rec["dn"] += 1
                used_dot.add(id(p2))
        stats["digit"] += 1
        if not rec["recognised"]:
            stats["uncertain"] += 1
        items.append(rec)

    # 第二遍：剩下的点落在数字右肩上的就是附点
    for rec in items:
        p = rec["p"]
        top, bot = p["y"], p["y"] + p["h"]
        rx0 = p["x"] + p["w"] + max(2, int(0.10 * p["w"]))
        rx1 = p["x"] + p["w"] + max(8, int(1.10 * p["w"]))
        for p2 in dots:
            if id(p2) in used_dot:
                continue
            cx2 = p2["x"] + p2["w"] / 2.0
            cy = p2["y"] + p2["h"] / 2.0
            if rx0 <= cx2 <= rx1 and top + 0.25 * p["h"] <= cy <= bot + 0.25 * p["h"]:
                rec["dotted"] = True
                used_dot.add(id(p2))

    events = [(p["x"], "bar", p) for p in bars]
    for rec in items:
        beats = (1.0 / (2 ** min(rec["under"], 6))) + float(rec["dash"])
        if rec["dotted"]:
            beats *= 1.5
        events.append((rec["x"], "note", dict(
            degree=rec["degree"], octave=rec["up"] - rec["dn"], beats=beats,
            conf=rec["conf"], recognised=rec["recognised"],
            under=rec["under"], dash=rec["dash"], dotted=rec["dotted"])))
    stats["line"] = len(lines)
    stats["dot"] = len(dots)
    stats["bar"] = len(bars)
    events.sort(key=lambda e: e[0])
    return events


def _events_to_tokens(events, line_no, warnings):
    """token 序列 → 简谱文本片段。"""
    parts = []
    bar_beats = 0.0
    for (_x, kind, data) in events:
        if kind == "bar":
            parts.append("|")
            bar_beats = 0.0
            continue
        if kind == "other_line":
            parts.append("-")
            continue
        if kind == "note":
            token = []
            token.append("?" if not data["recognised"] else str(data["degree"]))
            if data["octave"] > 0:
                token.append("^" * data["octave"])
            elif data["octave"] < 0:
                token.append("v" * (-data["octave"]))
            under, dot, dash = _beats_to_marks(data["beats"])
            token.append("/" * under)
            token.append("." * dot)
            token.append(" -" * dash)
            if not data["recognised"]:
                warnings.append("第 %d 行有一个音没能认准，文本里写成 ?，请改成正确的数字"
                                % line_no)
            parts.append("".join(token))
            bar_beats += data["beats"]
            continue
    return " ".join(parts), bar_beats


# ----------------------------------------------------------------------------
# 调号与拍号推断
# ----------------------------------------------------------------------------

def detect_key_from_image(gray, engine):
    """在图片上半部分找 1=X 这样的调号标注。找不到返回 None。"""
    tess = engine if isinstance(engine, TesseractEngine) else getattr(engine, "tesseract", None)
    if tess is None or not tess.available():
        return None
    import cv2
    h = gray.shape[0]
    top = gray[0:max(20, int(h * 0.22)), :]
    try:
        txt = tess._mod.image_to_string(top, config="--psm 6")
    except Exception:
        return None
    m = re.search(r"1\s*[=＝:：]\s*([A-Ga-g])\s*([#b♯♭]?)", txt)
    if not m:
        return None
    letter = m.group(1).upper()
    acc = m.group(2)
    if acc in ("#", "♯"):
        return norm_key(letter + "#")
    if acc in ("b", "♭"):
        return norm_key("b" + letter)
    return norm_key(letter)


def guess_beats_per_bar(bar_beats, notes_count):
    """从每小节的拍数推拍号。"""
    if not bar_beats:
        return DEFAULT_BEATS_PER_BAR
    vals = [round(b, 3) for b in bar_beats if b >= 0.4]
    if not vals:
        return DEFAULT_BEATS_PER_BAR
    counts = {}
    for v in vals:
        counts[v] = counts.get(v, 0) + 1
    best = max(counts.items(), key=lambda kv: (kv[1], -abs(kv[0] - 4)))[0]
    if 1 <= best <= 12 and abs(best - round(best)) < 0.05:
        return int(round(best))
    return DEFAULT_BEATS_PER_BAR


# ----------------------------------------------------------------------------
# 识别主入口
# ----------------------------------------------------------------------------

class RecognizeResult(object):
    """识别结果。"""

    def __init__(self):
        self.text = ""
        self.score = None
        self.warnings = []
        self.engine = ""
        self.key = "C"
        self.key_guess = None
        self.beats_per_bar = DEFAULT_BEATS_PER_BAR
        self.tempo = DEFAULT_TEMPO
        self.rows = 0
        self.stats = {}
        self.annotation = None
        self.source = ""

    def summary(self):
        s = self.stats or {}
        return ("识别引擎 %s · %d 行 · %d 个数字（%d 个不确定）· %s"
                % (self.engine, self.rows, s.get("digit", 0),
                   s.get("uncertain", 0), key_label(self.key)))


def recognize_image(path, key=None, tempo=None, beats_per_bar=None,
                    engine="auto", annotate=True, on_progress=None):
    """识别一张简谱图片，返回 RecognizeResult。"""
    cv2 = _cv2_or_error()
    if on_progress:
        on_progress(0.05, "读取图片")
    gray, color = read_image_gray(path)
    gray, bin_img = _binarize(gray)
    gray, bin_img, color, skew = _deskew(gray, bin_img, color)

    eng = get_engine(engine)
    if on_progress:
        on_progress(0.2, "分析版面")

    parts0 = _components(bin_img, 6)
    if not parts0:
        raise JianpuError("这张图片里没找到任何笔画，可能太模糊或是空白图")

    h_ref0 = _height_ref(parts0)
    horiz, digits_img = _split_by_morphology(bin_img, h_ref0)
    line_parts = _components(horiz, 6)
    digit_parts = _components(digits_img, 6)
    all_parts = digit_parts + line_parts
    h_ref = _height_ref([p for p in digit_parts if p["h"] >= 4] or all_parts)

    _classify(digit_parts, h_ref)
    _classify(line_parts, h_ref)

    rows = _group_rows(digit_parts, h_ref)
    if not rows:
        raise JianpuError("没识别到简谱数字。请确认图片里是数字简谱（不是五线谱），"
                          "并且数字清晰、方向是正的。")
    _assign_to_rows(line_parts, rows, h_ref)
    _assign_to_rows(digit_parts, rows, h_ref)

    stats = dict(digit=0, uncertain=0, line=0, dot=0, bar=0, row=len(rows))
    text_rows = []
    all_warnings = []
    bar_beats_all = []
    for ri, row in enumerate(rows, start=1):
        row["h_ref"] = h_ref
        events = _build_row_symbols(row, gray, eng, OCR_MIN_CONF, stats)
        # 统计小节拍数
        cur = 0.0
        for (_x, kind, data) in events:
            if kind == "bar":
                if cur > 0.4:
                    bar_beats_all.append(cur)
                cur = 0.0
            elif kind == "note":
                cur += data["beats"]
        if cur > 0.4:
            bar_beats_all.append(cur)
        line_text, _bb = _events_to_tokens(events, ri, all_warnings)
        if line_text.strip("| "):
            text_rows.append(line_text)
        if on_progress:
            on_progress(0.2 + 0.6 * ri / float(len(rows)), "识别第 %d 行" % ri)

    text = "\n".join(text_rows)
    key_guess = detect_key_from_image(gray, eng)
    final_key = norm_key(key) if key else (key_guess or "C")
    final_beats = int(beats_per_bar) if beats_per_bar else guess_beats_per_bar(
        bar_beats_all, stats["digit"])
    final_tempo = float(tempo) if tempo else DEFAULT_TEMPO

    score = parse_text(text, key=final_key, tempo=final_tempo,
                       beats_per_bar=final_beats)

    result = RecognizeResult()
    result.text = text
    result.score = score
    result.warnings = all_warnings + score.warnings
    result.engine = eng.name
    result.key = final_key
    result.key_guess = key_guess
    result.beats_per_bar = final_beats
    result.tempo = final_tempo
    result.rows = len(rows)
    result.stats = stats
    result.source = path

    if stats["digit"] == 0:
        result.warnings.append("一个数字都没认出来，请检查图片清晰度")

    if annotate:
        try:
            result.annotation = annotate_image(color, rows, h_ref, text, eng.name)
        except Exception as exc:
            result.warnings.append("标注预览图生成失败（%s），不影响转换结果" % exc)
    if on_progress:
        on_progress(1.0, "识别完成")
    return result


def annotate_image(color, rows, h_ref, text, engine_name):
    """在彩色原图上框出各部件，便于人工核对。"""
    import cv2
    img = color.copy()
    for ri, row in enumerate(rows, start=1):
        for p in row["items"]:
            cv2.rectangle(img, (p["x"], p["y"]), (p["x"] + p["w"], p["y"] + p["h"]),
                          (0, 170, 0), 2)
        for p in row.get("extra", []):
            if p["k"] == "LINE":
                col = (200, 120, 0)
            elif p["k"] == "DOT":
                col = (0, 200, 200)
            elif p["k"] == "BAR":
                col = (0, 0, 220)
            else:
                col = (150, 150, 150)
            cv2.rectangle(img, (p["x"], p["y"]), (p["x"] + p["w"], p["y"] + p["h"]), col, 1)
        cv2.putText(img, "row %d" % ri, (max(2, row["items"][0]["x"] - 46),
                                         row["bot"]),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 0, 0), 1, cv2.LINE_AA)
    h = img.shape[0]
    banner = np.zeros((30, img.shape[1], 3), dtype=np.uint8)
    banner[:] = (40, 40, 40)
    cv2.putText(banner, "engine: %s" % engine_name.replace("内置", "-"),
                (6, 21), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1, cv2.LINE_AA)
    return np.vstack([banner, img])
