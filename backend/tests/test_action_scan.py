"""Scènes de combat repérées à l'image et au son ; durée imposée (1 min pile)."""
import wave

import numpy as np

from app.models.entities import Video
from app.scoring import action_scan
from app.scoring.llm_picker import build_annotated_transcript, duration_rule
from app.services.pipeline import settings_for
from app.transcription.base import Transcript
from app.video.analysis import AnalysisResult


def _wav(path, x, sr=16000):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes())


def test_audio_impacts_detects_gunshots_not_voice(tmp_path):
    sr, rng = 16000, np.random.default_rng(0)
    x = np.zeros(sr * 20, dtype=np.float32)
    t = np.arange(sr * 5) / sr
    x[:sr * 5] = 0.3 * np.sin(2 * np.pi * 180 * t)                  # 0-5 s : voix grave continue
    for s in (10.0, 10.6, 11.2, 11.8, 12.4):                          # 10-13 s : rafale de tirs
        i = int(s * sr)
        x[i:i + 1600] = rng.normal(0, 0.5, 1600) * np.exp(-np.arange(1600) / 400)
    _wav(tmp_path / "a.wav", x)
    imp = action_scan.audio_impacts(tmp_path / "a.wav", 0.5, 40)
    assert imp[:10].sum() <= 1                       # la voix n'est pas un tir
    assert imp[20:26].sum() >= 4                     # les 5 tirs sont repérés


def test_timeline_signal_and_combat_seed():
    tl = action_scan.ActionTimeline(5.0, [
        {"t": 2.5, "intensity": 1, "tags": ["rien"], "source": "vision"},
        {"t": 32.5, "intensity": 9, "tags": ["tir", "sang"], "source": "vision"},
        {"t": 37.5, "intensity": 8, "tags": ["corps_a_corps"], "source": "vision"},
    ])
    sig = action_scan.combine(tl, np.zeros(120, dtype=np.float32), 0.5, 120)
    assert sig.vision and sig.action[65] == 0.9 and sig.action[5] < 0.2
    w = sig.window(0.5, 30, 40)
    assert w["action"] == 0.9 and "tir" in w["tags"] and "corps_a_corps" in w["tags"]
    seeds = action_scan.combat_seeds(sig, 0.5, [])
    assert len(seeds) == 1 and 29 <= seeds[0].start <= 31 and seeds[0].category == "action"
    assert "tirs" in seeds[0].reason
    # déjà couvert par un moment proposé : pas de doublon
    assert action_scan.combat_seeds(sig, 0.5, seeds) == []


def test_scan_visual_uses_contact_sheets(synthetic_video):
    calls = []

    class FakeLLM:
        available = True

        def generate_json_images(self, system, prompt, images, schema, max_tokens=1000):
            calls.append(len(images))
            return {"tiles": [{"i": 1, "intensity": 8, "tags": ["tir", "inconnu"]}]}

    tl = action_scan.scan_visual(synthetic_video, 30.0, FakeLLM(), every=5, per_sheet=4)
    assert len(tl.points) == 6 and calls == [1, 1]        # 6 images → 2 planches de 4
    assert tl.points[0]["intensity"] == 8 and tl.points[0]["tags"] == ["tir"]
    assert "local" in tl.points[0]


def test_combat_marker_in_annotated_transcript():
    n = 80
    a = AnalysisResult(step=0.5, duration=40, audio_db=[-30.0] * n, motion=[5.0] * n, scene_cut=[0] * n,
                       brightness=[100.0] * n)
    act = np.zeros(n, dtype=np.float32)
    act[40:60] = 0.9
    tags = [["tir", "sang"] if 40 <= i < 60 else [] for i in range(n)]
    zeros = np.zeros(n, dtype=np.float32)
    sig = {"spike": zeros, "silence_burst": zeros, "motion": zeros, "scene_density": zeros,
           "action": act, "action_tags": tags, "impacts": zeros}
    lines = build_annotated_transcript(Transcript(language="fr", segments=[]), sig, a)
    text = "\n".join(t for _, t in lines)
    assert "COMBAT À L'ÉCRAN : tirs, sang 9/10" in text and len(lines) == 1


def test_one_minute_option_sets_target():
    v = Video(id="vid_x", source_type="file", options={"min_clip_duration": 58, "max_clip_duration": 62,
                                                       "target_clip_duration": 60})
    s = settings_for(v)
    assert s.get("video.target_clip_duration") == 60
    assert "DURÉE IMPOSÉE" in duration_rule(s) and "60 s" in duration_rule(s)
    # une plage choisie sans cible : on vise son milieu (avant : toujours 25 s)
    v2 = Video(id="vid_y", source_type="file", options={"min_clip_duration": 20, "max_clip_duration": 60})
    assert settings_for(v2).get("video.target_clip_duration") == 40
