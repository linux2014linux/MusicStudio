#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键把音乐工坊 MusicStudio 打包成 Windows 单文件可执行程序。

在 Windows 上使用：

    python build_exe.py                打包成无控制台的图形版（双击即用，推荐）
    python build_exe.py --console      打包成保留控制台窗口的版本（方便命令行批处理）
    python build_exe.py --minimal      只装必需依赖（不装录音、MIDI 输入等可选组件）
    python build_exe.py --no-install   跳过依赖安装，直接用现有环境打包
    python build_exe.py --fluidsynth-dll D:/fluidsynth/bin/libfluidsynth-3.dll
                                       指定 FluidSynth 动态库，随 exe 一起内嵌

脚本会依次完成：
    1. 检查 Python 版本、入口文件、tkinter（图形界面必需）
    2. 安装打包与运行所需的依赖
    3. 调用 PyInstaller 打成单文件，把音色库动态库一并内嵌
    4. 校验并把产物改成中文文件名
"""

import argparse
import glob
import importlib.util
import os
import shutil
import subprocess
import sys

SOURCE_NAME = "music_studio.py"
INTERNAL_NAME = "MusicStudio"
DISPLAY_NAME = "音乐工坊"
ICON_NAME = "app.ico"
APP_TITLE = "音乐工坊 MusicStudio"
MIN_PYTHON = (3, 8)

# 必需依赖：装了才会被内嵌进 exe
# 简谱图片转 MIDI：opencv-python 做版面分析、Pillow 做内置字形比对，两者都必需
REQUIRED_PACKAGES = ("pyinstaller", "mido", "pyfluidsynth", "numpy", "lameenc",
                     "opencv-python", "Pillow")
# 可选依赖：装了才有录音、MIDI 键盘演奏、更多音频格式支持
OPTIONAL_PACKAGES = ("sounddevice", "python-rtmidi", "soundfile")

# FluidSynth 动态库的常见文件名
FLUIDSYNTH_LIB_PATTERNS = (
    "libfluidsynth-*.dll", "fluidsynth-*.dll", "libfluidsynth.dll", "fluidsynth.dll",
    "libfluidsynth-*.dylib", "libfluidsynth.dylib", "libfluidsynth.so*",
)


def log(message=""):
    print(message)


def use_utf8_output():
    """让 Windows 控制台也能正常显示中文提示。"""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def run(command):
    log(">> " + " ".join(command))
    result = subprocess.run(command)
    if result.returncode != 0:
        raise RuntimeError("命令执行失败（返回码 %d）：%s"
                           % (result.returncode, " ".join(command)))
    return result


def has_module(name):
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def check_python(force=False):
    if sys.version_info < MIN_PYTHON:
        message = "需要 Python %d.%d 或更高版本，当前是 %s" % (
            MIN_PYTHON[0], MIN_PYTHON[1], sys.version.split()[0])
        if not force:
            raise RuntimeError(message)
        log("[警告] %s" % message)
    log("Python 版本：%s" % sys.version.split()[0])
    try:
        import tkinter  # noqa: F401
        log("图形界面库 tkinter：可用")
    except Exception:
        message = ("当前 Python 缺少 tkinter（图形界面库），打包出来的程序没有界面。\n"
                   "请到 python.org 重新安装 Python，安装时勾选 tcl/tk and IDLE。")
        if not force:
            raise RuntimeError(message)
        log("[警告] %s" % message.replace("\n", " "))


def install_dependencies(minimal=False):
    log()
    packages = list(REQUIRED_PACKAGES)
    if not minimal:
        packages += list(OPTIONAL_PACKAGES)
    log("正在安装 / 升级依赖：%s" % "、".join(packages))
    run([sys.executable, "-m", "pip", "install", "--upgrade", "pip"])
    run([sys.executable, "-m", "pip", "install", "--upgrade"] + packages)
    log("依赖已就绪。")


def find_fluidsynth_libs(explicit=""):
    """定位 FluidSynth 动态库；找到后连同同目录的其余 dll 一起内嵌。

    .sf2 音色库发声要靠它。Windows 官方包的 libfluidsynth 还依赖
    glib / intl / sndfile 等一系列 dll，只内嵌本体在干净电脑上会报
    WinError 126，所以定位到库所在目录后把该目录的全部 dll 一并带上。
    """
    core = []
    if explicit:
        if not os.path.exists(explicit):
            raise RuntimeError("指定的 FluidSynth 动态库不存在：%s" % explicit)
        core = [os.path.abspath(explicit)]
    else:
        here = os.path.dirname(os.path.abspath(__file__))
        for folder in (here, os.path.join(here, "bin"), os.path.join(here, "fluidsynth", "bin")):
            if not os.path.isdir(folder):
                continue
            for pattern in FLUIDSYNTH_LIB_PATTERNS:
                for path in sorted(glob.glob(os.path.join(folder, pattern))):
                    full = os.path.abspath(path)
                    if full not in core:
                        core.append(full)

    found = []

    def remember(path):
        full = os.path.abspath(path)
        if os.path.isfile(full) and full not in found:
            found.append(full)

    for lib in core:
        remember(lib)
        if os.name == "nt":
            bin_dir = os.path.dirname(lib)
            for dep in sorted(glob.glob(os.path.join(bin_dir, "*.dll"))):
                remember(dep)
    return found


def build(console_mode, icon_path, fluidsynth_libs):
    exe_suffix = ".exe" if os.name == "nt" else ""
    command = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile",
        "--name", INTERNAL_NAME,
        # mido 的后端是动态导入的，显式收集
        "--collect-submodules", "mido",
        "--hidden-import", "mido",
        # 音色库后端（pyfluidsynth）也是在函数里动态导入的
        "--hidden-import", "fluidsynth",
        # 用不到的大块头排掉，明显减小体积（环境里装了也不会被误打包）
        "--exclude-module", "scipy",
        "--exclude-module", "matplotlib",
        "--exclude-module", "pandas",

        "--exclude-module", "pygame",
    ]

    if has_module("PIL"):
        command += ["--hidden-import", "PIL", "--collect-submodules", "PIL"]
    else:
        log("[提示] 没装 Pillow，内置字形比对不可用（简谱识别只能靠 Tesseract）。")

    if has_module("cv2"):
        command += ["--hidden-import", "cv2"]
    else:
        log("[提示] 没装 opencv-python，简谱图片转 MIDI 用不了。")

    if has_module("pytesseract"):
        command += ["--hidden-import", "pytesseract"]
    else:
        log("[提示] 没装 pytesseract，简谱识别走内置字形比对（一样能用，准头略低）。")

    if has_module("lameenc"):
        command += ["--hidden-import", "lameenc"]
    else:
        log("[提示] 没装 lameenc，打包出的程序只能导出 WAV（有 ffmpeg 时例外）。")

    if has_module("sounddevice"):
        # 把 sounddevice 自带的 PortAudio 动态库一起带上，否则录音用不了
        command += ["--collect-all", "sounddevice", "--hidden-import", "sounddevice"]
    else:
        log("[提示] 没装 sounddevice，打包出的程序不能录音、不能播放音频轨，\n"
            "         实时播放的混响与气声也听不到（导出的音频文件不受影响）。")

    if has_module("rtmidi"):
        command += ["--hidden-import", "rtmidi"]
    else:
        log("[提示] 没装 python-rtmidi，打包出的程序读不到 MIDI 键盘输入。")

    if has_module("soundfile"):
        command += ["--collect-all", "soundfile", "--hidden-import", "soundfile"]

    for lib in (fluidsynth_libs or []):
        sep = ";" if os.name == "nt" else ":"
        # 放进包根目录：运行时这些 dll 会被程序当作"程序目录里的动态库"加载
        command += ["--add-binary", "%s%s." % (lib, sep)]

    command += ["--console" if console_mode else "--windowed"]
    if icon_path:
        command += ["--icon", icon_path]
    command.append(SOURCE_NAME)
    run(command)

    raw = os.path.join("dist", INTERNAL_NAME + exe_suffix)
    if not os.path.exists(raw):
        raise RuntimeError("打包命令已结束，但没有找到产物：%s" % raw)

    final = os.path.abspath(os.path.join("dist", DISPLAY_NAME + exe_suffix))
    if os.path.abspath(raw) != final:
        if os.path.exists(final):
            os.remove(final)
        shutil.move(os.path.abspath(raw), final)
    return final


def main(argv=None):
    use_utf8_output()
    parser = argparse.ArgumentParser(description="把 %s 打包成单文件可执行程序。" % SOURCE_NAME)
    parser.add_argument("--console", action="store_true",
                        help="保留控制台窗口，便于命令行批处理（默认是纯图形模式）")
    parser.add_argument("--minimal", action="store_true",
                        help="只安装必需依赖（不装录音与 MIDI 输入等可选组件）")
    parser.add_argument("--no-install", action="store_true", help="跳过依赖安装")
    parser.add_argument("--force", action="store_true",
                        help="环境检查不通过时仍继续打包")
    parser.add_argument("--icon", default="", help="指定图标（默认用同目录的 app.ico）")
    parser.add_argument("--fluidsynth-dll", default="", metavar="文件",
                        help="指定 FluidSynth 动态库（如 libfluidsynth-3.dll）；"
                             "留空则自动在本目录、bin、fluidsynth\\bin 里查找")
    args = parser.parse_args(argv)

    here = os.path.dirname(os.path.abspath(__file__))
    os.chdir(here)

    log("=" * 64)
    log("%s —— 打包脚本" % APP_TITLE)
    log("=" * 64)

    try:
        check_python(args.force)
        if not os.path.exists(SOURCE_NAME):
            raise RuntimeError("同目录下没有找到入口文件 %s" % SOURCE_NAME)
        icon_path = ""
        candidate = args.icon or ICON_NAME
        if candidate and os.path.exists(candidate):
            icon_path = os.path.abspath(candidate)
            log("使用图标：%s" % candidate)
        if not args.no_install:
            install_dependencies(args.minimal)
        fluidsynth_libs = find_fluidsynth_libs(args.fluidsynth_dll)
        if fluidsynth_libs:
            log("将内嵌的 FluidSynth 动态库 %d 个：" % len(fluidsynth_libs))
            for lib in fluidsynth_libs:
                log("  " + os.path.basename(lib))
        else:
            log("[提示] 没找到 FluidSynth 动态库。")
            log("       没有它，程序不能加载 .sf2 音色库，也不能导出音频。")
            log("       把 libfluidsynth-3.dll 及其同目录的其余 dll 放到本目录")
            log("       （或本目录下的 fluidsynth\\bin）后重新打包即可。")
        log()
        log("正在打包（首次运行需要一两分钟，请耐心等待）……")
        product = build(args.console, icon_path, fluidsynth_libs)
    except RuntimeError as exc:
        log()
        log("[失败] %s" % exc)
        log()
        log("排查建议：")
        log("  1. 确认已安装 Python 3，且安装时勾选了 Add to PATH 与 tcl/tk and IDLE")
        log("  2. 网络不畅导致 pip 下载失败时，可加国内镜像重试：")
        log("     python -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple "
            "pyinstaller mido pyfluidsynth numpy lameenc")
        log("  3. 杀毒软件拦截时，把本目录加入白名单后重试")
        return 1

    log()
    log("[成功] 打包完成")
    log("可执行文件：%s" % product)
    log("文件大小：%.1f MB" % (os.path.getsize(product) / 1024.0 / 1024.0))
    log()
    log("把这个文件拷到任意 Windows 电脑即可使用，无需再装 Python。")
    log("双击打开图形界面；若打包时用了 --console，也可命令行使用：")
    log('  "%s" --check' % product)
    log('  "%s" 你的曲子.mid --sf2 民乐.sf2' % product)
    log('  "%s" --export 输出.wav --sf2 民乐.sf2' % product)
    log('  "%s" --list-presets 民乐.sf2' % product)
    return 0


if __name__ == "__main__":
    sys.exit(main())
