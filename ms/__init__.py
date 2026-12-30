# -*- coding: utf-8 -*-
"""MusicStudio 核心包。

模块划分：
- model.py     工程数据模型（轨道 / 片段 / 音符 / 循环）
- gm.py        General MIDI 音色表与类别
- midi_io.py   MIDI 文件导入导出
- synth.py     SF2 音色库：组件探测、预设解析、合成器封装
- clipboard.py 片段 / 时间段跨进程剪贴板（系统剪贴板 + 各自共享文件）
- render.py    多轨离线渲染与音频导出
- audio_io.py  WAV / MP3 读写与编码
- transport.py 走带引擎与输出后端
- recording.py 音频录音与 MIDI 实时录制
- ui/          图形界面
"""

__version__ = "1.0.0"
APP_NAME = "音乐工坊"
APP_EN_NAME = "MusicStudio"
