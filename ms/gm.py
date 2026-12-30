# -*- coding: utf-8 -*-
"""General MIDI 音色表、类别分组与鼓组名称。

这一层只提供常量与查询函数，不依赖 GUI，也不依赖音频库，
可以被界面、合成引擎、导出模块共同引用。
"""

# GM 的 16 个类别，每类 8 个音色，区间为闭区间 [lo, hi]
GM_FAMILIES = [
    ("钢琴", 0, 7),
    ("色彩打击", 8, 15),
    ("风琴", 16, 23),
    ("吉他", 24, 31),
    ("贝司", 32, 39),
    ("弦乐", 40, 47),
    ("合奏", 48, 55),
    ("铜管", 56, 63),
    ("簧管", 64, 71),
    ("吹管", 72, 79),
    ("合成主音", 80, 87),
    ("合成铺底", 88, 95),
    ("合成效果", 96, 103),
    ("民族乐器", 104, 111),
    ("打击乐", 112, 119),
    ("音效", 120, 127),
]

# 128 个音色：中文名 + 官方英文名，编号 0..127
GM_PROGRAMS = [
    ("大钢琴", "Acoustic Grand Piano"),
    ("明亮钢琴", "Bright Acoustic Piano"),
    ("电钢琴", "Electric Grand Piano"),
    ("酒吧钢琴", "Honky-tonk Piano"),
    ("电钢琴 1", "Electric Piano 1"),
    ("电钢琴 2", "Electric Piano 2"),
    ("大键琴", "Harpsichord"),
    ("击弦古钢琴", "Clavinet"),
    ("钢片琴", "Celesta"),
    ("钟琴", "Glockenspiel"),
    ("八音盒", "Music Box"),
    ("颤音琴", "Vibraphone"),
    ("马林巴", "Marimba"),
    ("木琴", "Xylophone"),
    ("管钟", "Tubular Bells"),
    ("扬琴", "Dulcimer"),
    ("拉杆风琴", "Drawbar Organ"),
    ("打击风琴", "Percussive Organ"),
    ("摇滚风琴", "Rock Organ"),
    ("教堂管风琴", "Church Organ"),
    ("簧风琴", "Reed Organ"),
    ("手风琴", "Accordion"),
    ("口琴", "Harmonica"),
    ("探戈手风琴", "Tango Accordion"),
    ("尼龙弦吉他", "Acoustic Guitar (nylon)"),
    ("钢弦吉他", "Acoustic Guitar (steel)"),
    ("爵士电吉他", "Electric Guitar (jazz)"),
    ("清音电吉他", "Electric Guitar (clean)"),
    ("闷音电吉他", "Electric Guitar (muted)"),
    ("过载吉他", "Overdriven Guitar"),
    ("失真吉他", "Distortion Guitar"),
    ("吉他泛音", "Guitar Harmonics"),
    ("原声贝司", "Acoustic Bass"),
    ("指弹电贝司", "Electric Bass (finger)"),
    ("拨片电贝司", "Electric Bass (pick)"),
    ("无品贝司", "Fretless Bass"),
    ("击弦贝司 1", "Slap Bass 1"),
    ("击弦贝司 2", "Slap Bass 2"),
    ("合成贝司 1", "Synth Bass 1"),
    ("合成贝司 2", "Synth Bass 2"),
    ("小提琴", "Violin"),
    ("中提琴", "Viola"),
    ("大提琴", "Cello"),
    ("低音提琴", "Contrabass"),
    ("颤音弦乐", "Tremolo Strings"),
    ("拨弦弦乐", "Pizzicato Strings"),
    ("管弦竖琴", "Orchestral Harp"),
    ("定音鼓", "Timpani"),
    ("弦乐合奏 1", "String Ensemble 1"),
    ("弦乐合奏 2", "String Ensemble 2"),
    ("合成弦乐 1", "Synth Strings 1"),
    ("合成弦乐 2", "Synth Strings 2"),
    ("人声合唱 Aah", "Choir Aahs"),
    ("人声合唱 Ooh", "Voice Oohs"),
    ("合成人声", "Synth Voice"),
    ("管弦乐齐奏", "Orchestra Hit"),
    ("小号", "Trumpet"),
    ("长号", "Trombone"),
    ("大号", "Tuba"),
    ("弱音小号", "Muted Trumpet"),
    ("圆号", "French Horn"),
    ("铜管合奏", "Brass Section"),
    ("合成铜管 1", "Synth Brass 1"),
    ("合成铜管 2", "Synth Brass 2"),
    ("高音萨克斯", "Soprano Sax"),
    ("中音萨克斯", "Alto Sax"),
    ("次中音萨克斯", "Tenor Sax"),
    ("上低音萨克斯", "Baritone Sax"),
    ("双簧管", "Oboe"),
    ("英国管", "English Horn"),
    ("巴松管", "Bassoon"),
    ("单簧管", "Clarinet"),
    ("短笛", "Piccolo"),
    ("长笛", "Flute"),
    ("竖笛", "Recorder"),
    ("排箫", "Pan Flute"),
    ("吹瓶", "Blown Bottle"),
    ("尺八", "Shakuhachi"),
    ("口哨", "Whistle"),
    ("陶笛", "Ocarina"),
    ("方波主音", "Lead 1 (square)"),
    ("锯齿波主音", "Lead 2 (sawtooth)"),
    ("汽笛风琴主音", "Lead 3 (calliope)"),
    ("气声主音", "Lead 4 (chiff)"),
    ("拨弦主音", "Lead 5 (charang)"),
    ("人声主音", "Lead 6 (voice)"),
    ("五度主音", "Lead 7 (fifths)"),
    ("贝司加主音", "Lead 8 (bass + lead)"),
    ("新时代铺底", "Pad 1 (new age)"),
    ("暖色铺底", "Pad 2 (warm)"),
    ("多合成铺底", "Pad 3 (polysynth)"),
    ("合唱铺底", "Pad 4 (choir)"),
    ("弓弦铺底", "Pad 5 (bowed)"),
    ("金属铺底", "Pad 6 (metallic)"),
    ("光环铺底", "Pad 7 (halo)"),
    ("扫掠铺底", "Pad 8 (sweep)"),
    ("雨声效果", "FX 1 (rain)"),
    ("音轨效果", "FX 2 (soundtrack)"),
    ("水晶效果", "FX 3 (crystal)"),
    ("氛围效果", "FX 4 (atmosphere)"),
    ("明亮效果", "FX 5 (brightness)"),
    ("小鬼效果", "FX 6 (goblins)"),
    ("回声效果", "FX 7 (echoes)"),
    ("科幻效果", "FX 8 (sci-fi)"),
    ("西塔琴", "Sitar"),
    ("班卓琴", "Banjo"),
    ("三味线", "Shamisen"),
    ("古筝", "Koto"),
    ("卡林巴", "Kalimba"),
    ("风笛", "Bagpipe"),
    ("民谣提琴", "Fiddle"),
    ("唢呐", "Shan"),
    ("铃铛", "Tinkle Bell"),
    ("拉丁打铃", "Agogo"),
    ("钢鼓", "Steel Drums"),
    ("木鱼", "Woodblock"),
    ("太鼓", "Taiko Drum"),
    ("旋律鼓", "Melodic Tom"),
    ("合成鼓", "Synth Drum"),
    ("反向镲", "Reverse Cymbal"),
    ("吉他品丝噪音", "Guitar Fret Noise"),
    ("呼吸声", "Breath Noise"),
    ("海浪", "Seashore"),
    ("鸟鸣", "Bird Tweet"),
    ("电话铃声", "Telephone Ring"),
    ("直升机", "Helicopter"),
    ("掌声", "Applause"),
    ("枪声", "Gunshot"),
]

# GM 鼓组（第 10 通道 128 号音库中的常用鼓组）
GM_DRUM_KITS = [
    (0, "标准鼓组"),
    (8, "房间鼓组"),
    (16, "强力鼓组"),
    (24, "电子鼓组"),
    (25, "TR-808 鼓组"),
    (32, "爵士鼓组"),
    (40, "刷擦鼓组"),
    (48, "管弦鼓组"),
    (56, "音效鼓组"),
]

# 常用鼓件音高（第 10 通道），用于钢琴卷帘左侧标注
DRUM_NOTE_NAMES = {
    35: "底鼓 2", 36: "底鼓 1", 37: "军鼓边击", 38: "军鼓", 39: "击掌",
    40: "军鼓(小)", 41: "嗵鼓 1", 42: "踩镲(闭)", 43: "嗵鼓 2", 44: "踩镲(踏)",
    45: "嗵鼓 3", 46: "开镲(高)", 47: "嗵鼓 4", 48: "嗵鼓 5", 49: "碎镲 1",
    50: "碎镲 2", 51: "叮叮镲 1", 52: "叮叮镲 2", 53: "铃圈", 54: "铃鼓",
    55: "小镲", 56: "牛铃", 57: "碎镲 3", 58: "小鼓", 59: "叮叮镲 3",
    60: "拉丁鼓 1", 61: "拉丁鼓 2", 61: "拉丁鼓 2", 62: "康加鼓(高)",
    63: "康加鼓(低)", 64: "沙锤", 65: "木鱼", 66: "阿哥哥(高)",
    67: "阿哥哥(低)", 68: "卡巴萨", 69: "沙锤(长)", 70: "响板",
    75: "铃鼓(长)", 76: "卡巴萨(长)", 81: "三角铁",
}


# 吹管类音色（簧管 64-71 与吹管 72-79 两族）：这些音色天生带气流声，
# 没手填气息发送量时自动给一点，别的音色不给。
WIND_PROGRAMS = tuple(range(64, 80))
AUTO_BREATH = 55

_WIND_WORDS = ("xiao", "洞箫", "箫", "dizi", "笛", "shakuhachi", "尺八", "flute",
               "recorder", "ocarina", "whistle", "flute", "oboe", "bassoon",
               "clari", "sax", "bagpipe", "风笛", "葫芦丝", "埙", "笙", "唢呐",
               "管子", "尺八")


def is_wind(program, name=""):
    """是不是吹管类音色：GM 编号落在簧管/吹管两族，或音色名里有吹管的字眼。"""
    try:
        if int(program) in WIND_PROGRAMS:
            return True
    except (TypeError, ValueError):
        pass
    text = str(name or "").lower()
    return any(word in text for word in _WIND_WORDS)


def auto_breath(program, name=""):
    """没手填气息发送量时该发多少：吹管类给 AUTO_BREATH，其他音色给 0。"""
    return AUTO_BREATH if is_wind(program, name) else 0


def program_label(index):
    """界面下拉用的显示文案：  '041 小提琴 Violin'。"""
    idx = max(0, min(127, int(index)))
    cn, en = GM_PROGRAMS[idx]
    return "%03d %s %s" % (idx + 1, cn, en)


def program_name(index):
    """只取中文名。"""
    idx = max(0, min(127, int(index)))
    return GM_PROGRAMS[idx][0]


def program_en_name(index):
    idx = max(0, min(127, int(index)))
    return GM_PROGRAMS[idx][1]


def family_names():
    return [f[0] for f in GM_FAMILIES]


def programs_in_family(family_name):
    """返回该类别下的 (编号, 文案) 列表。"""
    for name, lo, hi in GM_FAMILIES:
        if name == family_name:
            return [(i, program_label(i)) for i in range(lo, hi + 1)]
    return []


def family_of(index):
    idx = max(0, min(127, int(index)))
    for name, lo, hi in GM_FAMILIES:
        if lo <= idx <= hi:
            return name
    return GM_FAMILIES[0][0]


def drum_kit_label(bank):
    for b, name in GM_DRUM_KITS:
        if b == bank:
            return name
    return "%d 号鼓组" % bank


def drum_note_label(pitch):
    return DRUM_NOTE_NAMES.get(int(pitch), "")


# 音名换算：pitch -> 'C4' 这样的文本，以及反向解析
_PITCH_CLASS = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def pitch_to_name(pitch, middle_c_octave=4):
    """60 -> 'C4'。"""
    p = max(0, min(127, int(pitch)))
    octave = p // 12 - 1
    return "%s%d" % (_PITCH_CLASS[p % 12], octave)


def name_to_pitch(text, middle_c_octave=4):
    """'C4' / 'f#5' / 'Bb3' -> MIDI 音高；无法解析时抛 ValueError。"""
    s = str(text).strip().replace(" ", "")
    if not s:
        raise ValueError("音名为空")
    letter = s[0].upper()
    if letter not in "ABCDEFG":
        try:
            return max(0, min(127, int(s)))
        except ValueError:
            raise ValueError("无法识别的音名: %s" % text)
    rest = s[1:]
    accidental = 0
    while rest and rest[0] in "#bB":
        accidental += 1 if rest[0] == "#" else -1
        rest = rest[1:]
    if not rest:
        octave = 4
    else:
        try:
            octave = int(rest)
        except ValueError:
            raise ValueError("无法识别的音名: %s" % text)
    base = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}[letter]
    pitch = (octave + 1) * 12 + base + accidental
    return max(0, min(127, pitch))
