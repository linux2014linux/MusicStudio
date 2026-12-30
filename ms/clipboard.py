# -*- coding: utf-8 -*-
"""片段跨进程剪贴板：把片段塞进系统剪贴板，同时落一份共享文件。

为什么需要它：程序内部的片段剪贴板原本就是一个内存变量（`_clip_clipboard`），
在 A 窗口 Ctrl+C 复制、切到 B 窗口（另一个 MusicStudio 进程）Ctrl+V 是拿不到的。
这里把片段序列化成一段带标记的 JSON 文本，走两条通道：

1. 系统剪贴板（tkinter 的 clipboard_* 接口，在 Windows 上就是系统剪贴板，跨进程可读）；
2. 系统临时目录下的一份共享文件，作为兜底——写进剪贴板的数据会随着那个进程退出而失效
   （Windows 上 Tk 的剪贴板就是这种脾气：数据由 Tk 进程持有，进程一退就没了），
   共享文件却一直留着，所以「在 A 里复制、关掉 A、再打开 B 粘贴」也能用。

文本格式（第一行是标记，便于一眼判断剪贴板里到底是不是本程序的数据）::

    MusicStudio-Clip-1
    {"magic": "...", "sender": "pid-1234", "stamp": 0.0, "clips": [ ... ]}

读取顺序：系统剪贴板 → 共享文件；两处都没有本程序的片段数据时由调用方决定怎么办。
"""

import json
import os
import tempfile
import time

from . import model

MAGIC = "MusicStudio-Clip-1"
HEAD = MAGIC + "\n"
SHARE_NAME = "musicstudio_clip_v1.txt"


def share_path():
    """共享文件位置（系统临时目录，同一台机器的各进程都能读写）。"""
    return os.path.join(tempfile.gettempdir(), SHARE_NAME)


def own_sender():
    """本进程的标识，写进片段数据里，用来分辨「这段是不是我自己刚复制的」。"""
    return "pid-%d" % os.getpid()


def is_own(sender):
    return str(sender or "") == own_sender()


# ------------------------------------------------------------------ 序列化
def dumps(clips, sender=None, stamp=None):
    """把片段列表编成剪贴板文本（片段为空也照编，便于表达"清空"）。"""
    payload = {
        "magic": MAGIC,
        "sender": sender or own_sender(),
        "stamp": float(stamp if stamp is not None else time.time()),
        "clips": [c.to_dict() for c in (clips or [])],
    }
    return HEAD + json.dumps(payload, ensure_ascii=False)


def parse(text):
    """把剪贴板文本解析成 (片段列表, 发送者)。

    不是本程序的数据、或者数据坏了，都返回 (None, "")，不抛异常。
    """
    if not isinstance(text, str) or not text.startswith(MAGIC):
        return None, ""
    body = text[len(MAGIC):].lstrip("\r\n")
    if not body:
        return None, ""
    try:
        payload = json.loads(body)
    except ValueError:
        return None, ""
    if not isinstance(payload, dict) or payload.get("magic") != MAGIC:
        return None, ""
    raw = payload.get("clips")
    if not isinstance(raw, list):
        return None, ""
    out = []
    for item in raw:
        if not isinstance(item, dict):
            return None, ""
        try:
            out.append(model.Clip.from_dict(item))
        except Exception:
            return None, ""
    return out, str(payload.get("sender") or "")


def loads(text):
    """只要片段列表；不是本程序数据时返回 None。"""
    return parse(text)[0]


def describe(clips):
    """一句话说明这堆片段（状态栏用）。"""
    if not clips:
        return "空"
    if clips[0].kind == "audio":
        return "%d 个音频片段" % len(clips)
    notes = sum(len(c.notes) for c in clips if getattr(c, "kind", "") == "midi")
    return "%d 个 MIDI 片段（共 %d 个音符）" % (len(clips), notes)


def publish_hint(ok_sys, ok_file):
    """复制之后接在状态栏后面的说明。"""
    if ok_sys and ok_file:
        return "；已放进系统剪贴板，另一个「音乐工坊」窗口也能粘贴"
    if ok_file:
        return "；已放进共享剪贴板，另一个「音乐工坊」窗口也能粘贴（系统剪贴板暂时用不了）"
    if ok_sys:
        return "；已放进系统剪贴板，另一个「音乐工坊」窗口也能粘贴（共享文件没写成）"
    return "（本窗口内可用；跨窗口剪贴板暂时用不了）"


# ------------------------------------------------------------------ 系统剪贴板
def write_system(widget, text):
    """写系统剪贴板；没有窗口对象或系统剪贴板不可用时返回 False。"""
    if widget is None:
        return False
    try:
        widget.clipboard_clear()
        widget.clipboard_append(text)
        return True
    except Exception:
        return False


def read_system(widget):
    """读系统剪贴板；拿不到（空、或里面是别的程序的文本）时返回 ""。"""
    if widget is None:
        return ""
    try:
        text = widget.clipboard_get()
    except Exception:
        return ""
    return text if isinstance(text, str) else ""


# ------------------------------------------------------------------ 共享文件
def write_share(text):
    """把剪贴板文本写进共享文件（先写临时文件再改名，避免别人读到半截）。"""
    path = share_path()
    tmp = "%s.tmp%d" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def read_share():
    """读共享文件；文件不在或读不动时返回 ""。"""
    try:
        with open(share_path(), "r", encoding="utf-8") as fh:
            return fh.read()
    except (OSError, UnicodeDecodeError):
        return ""


# ------------------------------------------------------------------ 对外接口
def publish(widget, clips):
    """复制片段：同时写系统剪贴板与共享文件。返回 (写好系统剪贴板, 写好共享文件)。"""
    text = dumps(clips)
    ok_sys = write_system(widget, text)
    ok_file = write_share(text)
    return ok_sys, ok_file


def fetch(widget):
    """取跨进程剪贴板里的片段。

    返回 (片段列表 或 None, 来源, 发送者)；来源是 "system"（系统剪贴板）或
    "file"（共享文件），两处都没有本程序数据时返回 (None, "", "")。
    """
    clips, sender = parse(read_system(widget))
    if clips is not None:
        return clips, "system", sender
    clips, sender = parse(read_share())
    if clips is not None:
        return clips, "file", sender
    return None, "", ""


def clear_share():
    """删掉共享文件（自测用）。"""
    try:
        os.remove(share_path())
        return True
    except OSError:
        return False


# ==================================================================== 时间段剪贴板
# 与片段剪贴板同一套机制，但另起一个标记与另起一个共享文件：系统剪贴板同一时刻
# 只装得下一份文本，片段与时间段的数据会互相覆盖，所以靠「标记 + 两份共享文件」
# 来保证无论系统剪贴板里放的是哪一种，另一种仍能从共享文件里兜底取回。
RANGE_MAGIC = "MusicStudio-Range-1"
RANGE_HEAD = RANGE_MAGIC + "\n"
RANGE_SHARE_NAME = "musicstudio_range_v1.txt"


def range_share_path():
    """时间段剪贴板的共享文件位置（系统临时目录）。"""
    return os.path.join(tempfile.gettempdir(), RANGE_SHARE_NAME)


def dumps_range(cb, sender=None, stamp=None):
    """把时间段剪贴板编成文本。

    cb 的结构与界面里的 self._range_clipboard 一致：
    {"t0":.., "t1":.., "span":.., "items":[(轨道序号, [片段,..]),..], "count":..}
    """
    payload = {
        "magic": RANGE_MAGIC,
        "sender": sender or own_sender(),
        "stamp": float(stamp if stamp is not None else time.time()),
        "t0": float((cb or {}).get("t0", 0.0) or 0.0),
        "t1": float((cb or {}).get("t1", 0.0) or 0.0),
        "span": float((cb or {}).get("span", 0.0) or 0.0),
        "items": [{"track": int(i), "clips": [c.to_dict() for c in (pieces or [])]}
                  for i, pieces in ((cb or {}).get("items") or [])],
    }
    return RANGE_HEAD + json.dumps(payload, ensure_ascii=False)


def parse_range(text):
    """把时间段剪贴板文本解析成 (剪贴板字典, 发送者)。

    不是本程序的时间段数据、或者数据坏了，都返回 (None, "")，不抛异常。
    """
    if not isinstance(text, str) or not text.startswith(RANGE_MAGIC):
        return None, ""
    body = text[len(RANGE_MAGIC):].lstrip("\r\n")
    if not body:
        return None, ""
    try:
        payload = json.loads(body)
    except ValueError:
        return None, ""
    if not isinstance(payload, dict) or payload.get("magic") != RANGE_MAGIC:
        return None, ""
    raw = payload.get("items")
    if not isinstance(raw, list) or not raw:
        return None, ""
    items = []
    count = 0
    for entry in raw:
        if not isinstance(entry, dict):
            return None, ""
        try:
            idx = int(entry.get("track"))
        except (TypeError, ValueError):
            return None, ""
        pieces = []
        for item in (entry.get("clips") or []):
            if not isinstance(item, dict):
                return None, ""
            try:
                pieces.append(model.Clip.from_dict(item))
            except Exception:
                return None, ""
        count += len(pieces)
        items.append((idx, pieces))
    t0 = float(payload.get("t0", 0.0) or 0.0)
    t1 = float(payload.get("t1", 0.0) or 0.0)
    span = payload.get("span")
    span = float(span) if isinstance(span, (int, float)) else t1 - t0
    out = {"t0": t0, "t1": t1, "span": span, "items": items, "count": count}
    return out, str(payload.get("sender") or "")


def loads_range(text):
    """只要时间段剪贴板字典；不是本程序数据时返回 None。"""
    return parse_range(text)[0]


def describe_range(cb):
    """一句话说明时间段剪贴板里有什么（状态栏用）。"""
    if not cb:
        return "空"
    n_tracks = len(cb.get("items") or [])
    count = int(cb.get("count", 0) or 0)
    span = float(cb.get("span", 0.0) or 0.0)
    return "%d 条轨、共 %d 个片段（长 %.1f 秒）" % (n_tracks, count, span)


def write_share_range(text):
    """把时间段剪贴板文本写进共享文件（先写临时文件再改名）。"""
    path = range_share_path()
    tmp = "%s.tmp%d" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def read_share_range():
    """读时间段共享文件；文件不在或读不动时返回 ""。"""
    try:
        with open(range_share_path(), "r", encoding="utf-8") as fh:
            return fh.read()
    except (OSError, UnicodeDecodeError):
        return ""


def publish_range(widget, cb):
    """复制时间段：同时写系统剪贴板与共享文件。

    返回 (写好系统剪贴板, 写好共享文件)。
    """
    text = dumps_range(cb)
    ok_sys = write_system(widget, text)
    ok_file = write_share_range(text)
    return ok_sys, ok_file


def fetch_range(widget):
    """取跨进程剪贴板里的时间段内容。

    返回 (剪贴板字典 或 None, 来源, 发送者)；来源是 "system"（系统剪贴板）或
    "file"（共享文件），两处都没有本程序的时间段数据时返回 (None, "", "")。
    """
    cb, sender = parse_range(read_system(widget))
    if cb is not None:
        return cb, "system", sender
    cb, sender = parse_range(read_share_range())
    if cb is not None:
        return cb, "file", sender
    return None, "", ""


def clear_range_share():
    """删掉时间段共享文件（自测用）。"""
    try:
        os.remove(range_share_path())
        return True
    except OSError:
        return False
