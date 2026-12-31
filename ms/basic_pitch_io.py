# -*- coding: utf-8 -*-
"""? Spotify Basic Pitch ??????? MIDI?

Basic Pitch ????????/????????? mp3?wav ?????
??????? MIDI???????????????????????
????????????????
"""

from __future__ import annotations

import inspect
import os


class BasicPitchError(Exception):
    """??? MIDI ??????"""


SUPPORTED_AUDIO_EXTS = (
    ".wav", ".mp3", ".flac", ".ogg", ".aiff", ".aif",
    ".m4a",
)


def _import_predict():
    """?? Basic Pitch??? (predict, Model, ICASSP_2022_MODEL_PATH)?"""
    try:
        from basic_pitch import ICASSP_2022_MODEL_PATH
        from basic_pitch.inference import Model, predict
    except Exception as exc:
        raise BasicPitchError(
            "???????? MIDI ?? Basic Pitch?"
            "????????python -m pip install basic-pitch"
            f"????{exc}?"
        )
    return predict, Model, ICASSP_2022_MODEL_PATH


def available():
    """?? Basic Pitch ??????????????"""
    try:
        _import_predict()
    except BasicPitchError as exc:
        return False, str(exc)
    return True, "Basic Pitch ??"


def _audio_path(path):
    if not path or not os.path.isfile(path):
        raise BasicPitchError(f"????????{path}")
    ext = os.path.splitext(str(path).lower())[1]
    if ext and ext not in SUPPORTED_AUDIO_EXTS:
        raise BasicPitchError(
            f"??????????{ext}??? {'?'.join(SUPPORTED_AUDIO_EXTS)}?"
        )
    return str(path)


def _call_predict(predict, Model, model_path, audio_path):
    """? Basic Pitch ?? API ??????? predict?"""
    try:
        params = list(inspect.signature(predict).parameters)
    except (TypeError, ValueError):
        params = []

    model = Model(model_path)
    # Basic Pitch ?? API?predict(audio_path, model)??????????
    # model_or_model_path???????????????????
    if len(params) >= 2 and params[1] in ("model", "model_or_model_path"):
        return predict(audio_path, model)
    return predict(audio_path)


def convert_audio_to_midi(audio_path, midi_path, on_progress=None):
    """????????? MIDI??????? dict?

    ????? notes?duration?path?source?????? BasicPitchError?
    """
    src = _audio_path(audio_path)
    if not midi_path or not str(midi_path).strip():
        raise BasicPitchError("???????? MIDI ???")

    out = str(midi_path)
    if not out.lower().endswith((".mid", ".midi")):
        out += ".mid"
    parent = os.path.dirname(os.path.abspath(out))
    if not os.path.isdir(parent):
        raise BasicPitchError(f"????????{parent}")

    if on_progress:
        on_progress(0.08, "?? Basic Pitch ??")
    predict, Model, model_path = _import_predict()
    try:
        if on_progress:
            on_progress(0.25, "??????")
        result = _call_predict(predict, Model, model_path, src)
        if not isinstance(result, tuple) or len(result) < 2:
            raise BasicPitchError("Basic Pitch ??????????")

        midi_data = result[1]
        if midi_data is None:
            raise BasicPitchError("Basic Pitch ???? MIDI ??")

        if on_progress:
            on_progress(0.85, "?? MIDI ??")
        midi_data.write(out)
        if not os.path.isfile(out) or os.path.getsize(out) == 0:
            raise BasicPitchError(f"Basic Pitch ???? MIDI ???{out}")

        notes = sum(
            len(getattr(instrument, "notes", []))
            for instrument in getattr(midi_data, "instruments", [])
        )
        try:
            duration = float(midi_data.get_end_time())
        except Exception:
            duration = 0.0

        if on_progress:
            on_progress(1.0, "????")
        return {
            "path": out,
            "source": src,
            "notes": int(notes),
            "duration": max(0.0, duration),
        }
    except BasicPitchError:
        raise
    except Exception as exc:
        raise BasicPitchError(f"??? MIDI???{exc}") from exc


def describe(info):
    """??????????????"""
    info = info or {}
    return "%d ?????? %.1f ?" % (
        int(info.get("notes", 0)),
        float(info.get("duration", 0.0)),
    )
