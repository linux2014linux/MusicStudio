# -*- coding: utf-8 -*-
"""简谱图片识别的回归测试。"""

import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from ms import jianpu


class JianpuRecognitionTests(unittest.TestCase):
    def test_sample_image(self):
        root = Path(__file__).resolve().parents[1]
        path = root / "简谱示例.png"
        if not path.exists():
            self.skipTest("示例图不存在")
        result = jianpu.recognize_image(str(path), annotate=False)
        self.assertEqual(
            result.text,
            "1 1 5 5 | 6 6 5 - | 4 4 3 3 | 2 2 1 - |\n"
            "1^ 1^ 5^ 5^ | 3// 3// 5// 5// | 6v 6v 5v - | 0 0 0 0 |",
        )
        self.assertEqual(result.stats.get("uncertain", 0), 0)

    def test_multiple_fonts_and_small_rotation(self):
        text = "0 1 2 3 4 5 6 7 0 1 2 3 4 5 6 7"
        fonts = [
            "C:/Windows/Fonts/arial.ttf",
            "C:/Windows/Fonts/simsun.ttc",
            "C:/Windows/Fonts/segoeui.ttf",
        ]
        available = [p for p in fonts if Path(p).is_file()]
        if not available:
            self.skipTest("本机没有可用测试字体")
        with tempfile.TemporaryDirectory() as td:
            for font_path in available:
                im = Image.new("L", (1400, 220), 255)
                draw = ImageDraw.Draw(im)
                draw.text((30, 60), text, font=ImageFont.truetype(font_path, 84), fill=0)
                im = im.rotate(1.5, expand=True, fillcolor=255)
                path = Path(td) / (Path(font_path).stem + ".png")
                im.save(path)
                result = jianpu.recognize_image(str(path), annotate=False)
                self.assertEqual(" ".join(result.text.split()), text)
                self.assertEqual(result.stats.get("uncertain", 0), 0)


if __name__ == "__main__":
    unittest.main()
