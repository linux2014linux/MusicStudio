# -*- coding: utf-8 -*-
"""Basic Pitch ??? MIDI ??????"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ms import basic_pitch_io


class FakeNote:
    pass


class FakeInstrument:
    def __init__(self, count):
        self.notes = [FakeNote() for _ in range(count)]


class FakeMidiData:
    def __init__(self):
        self.instruments = [FakeInstrument(2), FakeInstrument(3)]
        self.written = None

    def write(self, path):
        Path(path).write_bytes(b"MThd fake midi")
        self.written = path

    def get_end_time(self):
        return 12.5


class BasicPitchIoTests(unittest.TestCase):
    def test_convert_audio_to_midi_uses_loaded_model_and_writes_mid(self):
        calls = []

        class FakeModel:
            def __init__(self, path):
                calls.append(("model", path))

        def fake_predict(audio_path, model_or_model_path):
            calls.append(("predict", audio_path, model_or_model_path))
            return {}, FakeMidiData(), []

        with tempfile.TemporaryDirectory(dir=".") as td:
            source = Path(td) / "song.mp3"
            source.write_bytes(b"fake mp3")
            output = Path(td) / "song"

            with mock.patch.object(
                basic_pitch_io,
                "_import_predict",
                return_value=(fake_predict, FakeModel, Path("/fake/basic-pitch")),
            ):
                progress = []
                info = basic_pitch_io.convert_audio_to_midi(
                    source, output,
                    on_progress=lambda ratio, text: progress.append((ratio, text)),
                )

            self.assertEqual(
                calls,
                [
                    ("model", Path("/fake/basic-pitch")),
                    ("predict", str(source), calls[1][2]),
                ],
            )
            self.assertEqual(calls[1][2].__class__, FakeModel)
            self.assertEqual(info["path"], str(Path(td) / "song.mid"))
            self.assertEqual(info["source"], str(source))
            self.assertEqual(info["notes"], 5)
            self.assertAlmostEqual(info["duration"], 12.5)
            self.assertEqual(progress[0], (0.08, "?? Basic Pitch ??"))
            self.assertEqual(progress[-1], (1.0, "????"))
            self.assertTrue((Path(td) / "song.mid").exists())

    def test_missing_audio_gets_readable_error(self):
        with tempfile.TemporaryDirectory(dir=".") as td:
            with self.assertRaises(basic_pitch_io.BasicPitchError) as ctx:
                basic_pitch_io.convert_audio_to_midi(
                    Path(td) / "missing.mp3", Path(td) / "out.mid"
                )
            self.assertIn("???????", str(ctx.exception))

    def test_unsupported_extension_gets_readable_error(self):
        with tempfile.TemporaryDirectory(dir=".") as td:
            source = Path(td) / "video.txt"
            source.write_bytes(b"not audio")
            with self.assertRaises(basic_pitch_io.BasicPitchError) as ctx:
                basic_pitch_io.convert_audio_to_midi(source, Path(td) / "out.mid")
            self.assertIn("?????????", str(ctx.exception))

    def test_available_reports_install_hint(self):
        error = basic_pitch_io.BasicPitchError("请安装 basic-pitch")
        with mock.patch.object(
            basic_pitch_io, "_import_predict", side_effect=error
        ):
            ok, reason = basic_pitch_io.available()
        self.assertFalse(ok)
        self.assertIn("basic-pitch", reason)


if __name__ == "__main__":
    unittest.main()
