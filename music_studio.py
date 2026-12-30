# -*- coding: utf-8 -*-
"""音乐工坊 MusicStudio 程序入口。

    python music_studio.py                  直接打开图形界面
    python music_studio.py 曲子.mid          打开界面并导入这个 MIDI
    python music_studio.py --sf2 民乐.sf2    启动时追加这本音色库
    python music_studio.py --export 输出.wav 渲染导出（无界面，供批处理）
    python music_studio.py --jianpu 简谱.png --jianpu-out 输出.mid
                                            识别简谱图片并直接写出 MIDI（无界面）
    python music_studio.py --jianpu 简谱.png
                                            打开界面并自动识别这张简谱图片
"""

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)


def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        prog="music_studio.py",
        description="音乐工坊：多轨编曲、钢琴卷帘编辑、SF2 音色库、导出 WAV/MP3/MIDI")
    ap.add_argument("midi", nargs="?", default=None,
                    help="启动后导入的 MIDI 文件")
    ap.add_argument("--sf2", default=None, help="启动时追加进清单的 SF2 音色库（系统预设音色不受影响）")
    ap.add_argument("--sf2-preset", default=None,
                    help="音色库预设，可写编号 73 / 0:73 或名字关键字（如 洞箫）")
    ap.add_argument("--export", default=None,
                    help="无界面渲染导出（按扩展名决定 WAV 或 MP3）")
    ap.add_argument("--bitrate", type=int, default=192, help="导出 MP3 的码率")
    ap.add_argument("--sample-rate", type=int, default=None, help="渲染采样率")
    ap.add_argument("--effect", default="默认",
                    help="演奏效果预设：默认 / 关闭 / 小房间 / 厅堂 / 洞箫·气声余韵\n"
                         "（默认 = 用工程自带的设置：混响开、气声按音色自动）")
    ap.add_argument("--list-presets", default=None,
                    help="只列出某个音色库的预设，不启动界面")
    ap.add_argument("--jianpu", default=None,
                    help="简谱图片路径；只写它则打开界面并自动识别，"
                         "配合 --jianpu-out 则无界面直接写出 MIDI")
    ap.add_argument("--jianpu-out", default=None,
                    help="把简谱图片识别后写成 MIDI 文件（无界面）")
    ap.add_argument("--jianpu-text", default=None,
                    help="顺便把识别出的简谱文本写进这个文件（.txt）")
    ap.add_argument("--jianpu-preview", default=None,
                    help="顺便写出标注预览图（.png），便于人工核对")
    ap.add_argument("--jianpu-key", default=None,
                    help="调号，如 C / D / bB；不写则先试着从图片上找 1=X")
    ap.add_argument("--jianpu-tempo", type=float, default=None,
                    help="每分钟拍数，默认 120")
    ap.add_argument("--jianpu-bars", default=None,
                    help="拍号的分子，如 4（即 4/4）；不写则按图片推断")
    ap.add_argument("--jianpu-engine", default="auto",
                    choices=["auto", "tesseract", "template"],
                    help="数字识别引擎：auto（默认）/ tesseract / template")
    ap.add_argument("--check", action="store_true",
                    help="打印环境自检信息（图形库、音色库组件、编码器等）")
    return ap.parse_args(argv)


def print_check():
    from ms import synth, audio_io
    print("Python：%s（%d 位）" % (sys.version.split()[0], synth.python_bits()))
    try:
        import tkinter  # noqa: F401
        print("图形界面：tkinter 可用")
    except Exception as exc:
        print("图形界面：tkinter 不可用（%s）" % exc)
    ok, msg = synth.engine_status()
    print("音色库组件：%s" % msg)
    if not ok:
        print(synth.diagnose())
    ok2, how = audio_io.mp3_available()
    print("MP3 编码：%s" % (("可用（%s）" % how) if ok2 else how))
    try:
        import sounddevice  # noqa: F401
        print("音频录音与实时发声：sounddevice 可用")
    except Exception as exc:
        print("音频录音与实时发声：不可用（%s）" % exc)
    from ms import realtime
    print("演奏效果实时发声：%s" % (
        "可用" if realtime.available()
        else "不可用（缺 sounddevice；导出的音频文件不受影响）"))
    try:
        import mido
        names = mido.get_input_names()
        print("MIDI 输入：%s" % ("、".join(names) if names else "未发现设备"))
    except Exception as exc:
        print("MIDI 输入：不可用（%s）" % exc)


def run_headless_export(args):
    from ms import model, midi_io, synth, render
    if args.midi:
        project, report = midi_io.load_midi(args.midi)
        print("已导入：%s" % midi_io.describe_report(report))
    else:
        project = model.create_demo_project()
        print("已使用示例工程")
    if args.sf2:
        path = os.path.abspath(args.sf2)
        try:
            presets = synth.read_sf2_presets(path)
            if args.sf2_preset:
                bank, program, name = synth.resolve_preset(presets, args.sf2_preset)
            else:
                bank, program, name = synth.pick_default_preset(presets)
            project.add_soundfont(path, name=name, bank=bank, program=program)
            print("已追加音色库：%s" % synth.library_summary(path))
        except synth.SF2Error as exc:
            print("音色库读取失败：%s" % exc)
    key = synth.SF2Error
    _ = key

    from ms import fx, realtime
    if args.effect and args.effect not in ("默认", ""):
        values = fx.PRESETS.get(args.effect)
        if values is None:
            print("没有这个演奏效果预设：%s（可选：%s）"
                  % (args.effect, " / ".join(fx.PRESETS)))
            return 2
        room, damp, wet, width, hpf = values
        project.reverb_on = wet > 0.0
        project.reverb_room, project.reverb_damp = room, damp
        project.reverb_wet, project.reverb_width = wet, width
        project.reverb_hpf = hpf
    print("演奏效果：%s" % realtime.describe(project))

    def progress(ratio, text=""):
        sys.stdout.write("\r渲染进度 %5.1f%%  %s" % (ratio * 100.0, text))
        sys.stdout.flush()

    try:
        info = render.export_audio(project, args.export,
                                   sample_rate=args.sample_rate,
                                   sf2_path=project.sf2_path,
                                   bitrate=args.bitrate,
                                   on_progress=progress)
    except Exception as exc:
        print("\n导出失败：%s" % exc)
        return 2
    print("\n已导出 %s（%s）" % (info["path"], render.describe_export(info)))
    return 0


def run_jianpu_export(args):
    """无界面的简谱图片 → MIDI。"""
    from ms import jianpu

    bars = 0
    if args.jianpu_bars:
        bars = jianpu.parse_beats(args.jianpu_bars, 0)
        if bars is None:
            print("拍号写法不对：请写成 4 或 4/4（分子 1~12，分母 2/4/8/16）")
            return 2

    print("正在识别简谱图片：%s" % args.jianpu)
    try:
        res = jianpu.recognize_image(
            args.jianpu, key=args.jianpu_key, tempo=args.jianpu_tempo,
            beats_per_bar=bars, engine=args.jianpu_engine,
            annotate=bool(args.jianpu_preview))
    except jianpu.JianpuError as exc:
        print("识别失败：%s" % exc)
        return 2

    print("  %s" % res.summary())
    for line in res.text.split("\n"):
        print("  %s" % line)
    if res.warnings:
        print("  提示：")
        for w in res.warnings[:6]:
            print("    - %s" % w)

    try:
        jianpu.export_score_midi(res.score, args.jianpu_out)
    except Exception as exc:
        print("导出 MIDI 失败：%s" % exc)
        return 2
    print("已写出 MIDI：%s（%s）" % (args.jianpu_out, res.score.describe()))

    if args.jianpu_text:
        try:
            with open(args.jianpu_text, "w", encoding="utf-8") as f:
                f.write(res.text + "\n")
            print("已写出简谱文本：%s" % args.jianpu_text)
        except Exception as exc:
            print("简谱文本写出失败：%s" % exc)
    if args.jianpu_preview and res.annotation is not None:
        try:
            jianpu.write_image(args.jianpu_preview, res.annotation)
            print("已写出标注预览图：%s" % args.jianpu_preview)
        except Exception as exc:
            print("标注预览图写出失败：%s" % exc)
    return 0


def main(argv=None):
    args = parse_args(argv)

    if args.check:
        print_check()
        return 0

    if args.list_presets:
        from ms import synth
        try:
            presets = synth.read_sf2_presets(args.list_presets)
        except synth.SF2Error as exc:
            print("读取失败：%s" % exc)
            return 2
        print("共 %d 个预设：" % len(presets))
        for bank, program, name in presets:
            print("  %s" % synth.preset_label(bank, program, name))
        return 0

    if args.export:
        return run_headless_export(args)

    if args.jianpu and args.jianpu_out:
        return run_jianpu_export(args)

    from ms.ui.app import run_app
    return run_app(args.midi, args.sf2, args.sf2_preset,
                   jianpu_path=args.jianpu or None)


if __name__ == "__main__":
    sys.exit(main())
