# -*- coding: utf-8 -*-
"""音频文件读写：WAV 用标准库，MP3 用 lameenc（缺失时退回 ffmpeg）。

读音频优先用 soundfile（支持 wav/flac/ogg/aiff），没有该库时只支持 WAV；
MP3 等压缩格式在没有 soundfile 时用系统 ffmpeg 解码。
"""

import os
import shutil
import subprocess
import tempfile
import wave

import numpy as np


class AudioError(Exception):
    """音频读写相关的可读错误。"""


_DTYPE_READ = {
    1: ("uint8", 128.0),
    2: ("<i2", 32768.0),
    4: ("<i4", 2147483648.0),
}


def _to_float(arr):
    return np.asarray(arr, dtype=np.float32)


def normalize_shape(samples, channels=None):
    """把输入统一成 (帧数, 声道数) 的 float32 数组。"""
    arr = np.asarray(samples, dtype=np.float32)
    if arr.ndim == 1:
        arr = arr[:, None]
    elif arr.ndim == 2 and arr.shape[0] < arr.shape[1] and arr.shape[1] > 8:
        # 被当成 (声道, 帧) 传进来的，转一下
        arr = arr.T
    if channels is not None and arr.shape[1] != int(channels):
        ch = int(channels)
        if arr.shape[1] == 1:
            arr = np.repeat(arr, ch, axis=1)
        elif ch < arr.shape[1]:
            arr = arr[:, :ch]
        else:
            arr = np.repeat(arr[:, -1:], ch - arr.shape[1] + 1, axis=1)
    return np.ascontiguousarray(arr, dtype=np.float32)


def to_int16(arr):
    a = np.clip(np.asarray(arr, dtype=np.float32), -1.0, 1.0)
    return (a * 32767.0).astype(np.int16)


# ----------------------------------------------------------------------------
# WAV
# ----------------------------------------------------------------------------
def write_wav(path, samples, sample_rate, channels=None, subtype="PCM_16"):
    """把 float32 采样写成 WAV 文件。"""
    arr = normalize_shape(samples, channels)
    n, ch = arr.shape
    if subtype not in ("PCM_16",):
        subtype = "PCM_16"
    pcm = to_int16(arr)
    tmp = path + ".part"
    with wave.open(tmp, "wb") as w:
        w.setnchannels(ch)
        w.setsampwidth(2)
        w.setframerate(int(sample_rate))
        w.writeframes(pcm.tobytes())
    os.replace(tmp, path)
    return path


def read_wav(path):
    """读 WAV，返回 (float32 (帧, 声道), 采样率)。"""
    if not os.path.isfile(path):
        raise AudioError("找不到音频文件：%s" % path)
    try:
        with wave.open(path, "rb") as w:
            ch = w.getnchannels()
            sw = w.getsampwidth()
            sr = w.getframerate()
            frames = w.getnframes()
            raw = w.readframes(frames)
    except wave.Error:
        # 个别 WAV 带 WAVE_FORMAT_EXTENSIBLE，标准库读不了，交给 soundfile
        try:
            import soundfile as sf
            data, sr = sf.read(path, always_2d=True, dtype="float32")
            return np.ascontiguousarray(data, dtype=np.float32), int(sr)
        except Exception as exc:
            raise AudioError("这个 WAV 无法读取：%s（%s）" % (os.path.basename(path), exc))

    if sw == 3:
        b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        v = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
        v = np.where(v >= 0x800000, v - 0x1000000, v)
        data = v.astype(np.float32) / 8388608.0
    else:
        dtype, scale = _DTYPE_READ.get(sw, ("<i2", 32768.0))
        data = np.frombuffer(raw, dtype=dtype).astype(np.float32)
        data = (data - 128.0) / scale if sw == 1 else data / scale
    if ch > 0:
        data = data.reshape(-1, ch)
    return np.ascontiguousarray(data, dtype=np.float32), int(sr)


# ----------------------------------------------------------------------------
# 通用读取
# ----------------------------------------------------------------------------
READABLE = (".wav", ".flac", ".ogg", ".aiff", ".aif", ".mp3", ".m4a", ".opus")


def read_audio(path):
    """读任意支持的音频文件，返回 (float32 (帧, 声道), 采样率)。

    优先 soundfile；没有它时：WAV 走标准库，压缩格式借系统 ffmpeg 解码。
    """
    ext = os.path.splitext(path)[1].lower()
    try:
        import soundfile as sf
        data, sr = sf.read(path, always_2d=True, dtype="float32")
        return np.ascontiguousarray(data, dtype=np.float32), int(sr)
    except ImportError:
        pass
    except Exception as exc:
        raise AudioError("读取音频失败：%s（%s）" % (os.path.basename(path), exc))

    if ext == ".wav":
        return read_wav(path)

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise AudioError(
            "读取 %s 需要 soundfile 库或系统 ffmpeg：\n"
            "  python -m pip install soundfile\n"
            "或把 ffmpeg 加入 PATH 后再试。" % ext)
    tmp = tempfile.mktemp(suffix=".wav")
    try:
        proc = subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-i", path, tmp],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode != 0 or not os.path.exists(tmp):
            raise AudioError("ffmpeg 解码失败：%s" % proc.stderr.decode("utf-8", "ignore")[-300:])
        return read_wav(tmp)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except Exception:
                pass


# ----------------------------------------------------------------------------
# MP3
# ----------------------------------------------------------------------------
def mp3_available():
    """返回 (是否可用, 说明)。"""
    try:
        import lameenc  # noqa: F401
        return True, "lameenc"
    except ImportError:
        pass
    if shutil.which("ffmpeg"):
        return True, "ffmpeg"
    return False, "缺少 lameenc，也没有找到 ffmpeg"


def write_mp3(path, samples, sample_rate, bitrate=192):
    """把 float32 采样写成 MP3，返回文件路径。"""
    arr = normalize_shape(samples)
    n, ch = arr.shape
    if ch > 2:
        arr = arr[:, :2]
        ch = 2
    pcm = to_int16(arr)
    tmp = path + ".part"

    try:
        import lameenc
        enc = lameenc.Encoder()
        enc.set_bit_rate(int(bitrate))
        enc.set_in_sample_rate(int(sample_rate))
        enc.set_channels(int(ch))
        enc.set_quality(2)
        data = enc.encode(pcm.tobytes()) + enc.flush()
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        return path
    except ImportError:
        pass

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise AudioError(
            "导出 MP3 需要 lameenc 或系统 ffmpeg：\n"
            "  python -m pip install lameenc\n"
            "或安装 ffmpeg 并加入 PATH。")
    src = tempfile.mktemp(suffix=".wav")
    try:
        write_wav(src, arr, sample_rate)
        # 中间文件叫 xxx.mp3.part，ffmpeg 认不出扩展名，必须显式指定 -f mp3
        proc = subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-i", src,
             "-b:a", "%dk" % int(bitrate), "-f", "mp3", tmp],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode != 0:
            raise AudioError("ffmpeg 编码 MP3 失败：%s"
                             % proc.stderr.decode("utf-8", "ignore")[-300:])
        os.replace(tmp, path)
        return path
    finally:
        for p in (src, tmp):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass


# ----------------------------------------------------------------------------
# 小工具
# ----------------------------------------------------------------------------
def duration_of(samples, sample_rate):
    if sample_rate <= 0:
        return 0.0
    return float(np.asarray(samples).shape[0]) / float(sample_rate)


def peak_of(samples):
    arr = np.asarray(samples, dtype=np.float32)
    if arr.size == 0:
        return 0.0
    return float(np.max(np.abs(arr)))


def normalize_peak(samples, target=0.95):
    """把峰值抬到目标响度；全静音时原样返回。"""
    peak = peak_of(samples)
    if peak <= 1e-6:
        return np.asarray(samples, dtype=np.float32)
    return np.asarray(samples, dtype=np.float32) * (float(target) / peak)


def clipped_ratio(samples):
    """统计超过 1.0 的采样占比，用于提示削波。"""
    arr = np.asarray(samples, dtype=np.float32)
    if arr.size == 0:
        return 0.0
    return float(np.count_nonzero(np.abs(arr) > 1.0)) / float(arr.size)
