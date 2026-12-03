"""Accélération des clips (×1,5, ×2, auto) pour les longues séquences (braquage, vol, poursuite)."""
from app.clips.composition import VideoCompositionService
from app.models.entities import Video
from app.scoring.llm_picker import duration_rule
from app.services.pipeline import clip_speed, settings_for
from app.services.render import RenderService
from app.video import ffmpeg

from app.clips.tracking import NoFaceDetector


def _s(**opts):
    return settings_for(Video(id="vid_s", source_type="file", options=opts))


def test_x2_doubles_source_durations_but_keeps_output_durations():
    s = _s(min_clip_duration=58, max_clip_duration=62, target_clip_duration=60, speed=2)
    assert s.get("video.min_clip_duration") == 116 and s.get("video.max_clip_duration") == 124
    assert s.get("video.target_clip_duration") == 120
    assert s.get("video.output_min_duration") == 58 and s.get("video.output_max_duration") == 62
    assert clip_speed(s, None, 120) == 2.0
    assert "accélérés ×2" in duration_rule(s)


def test_auto_speeds_up_only_long_sequences():
    s = _s(min_clip_duration=25, max_clip_duration=60, speed="auto")
    assert s.get("video.max_clip_duration") == 120 and s.get("video.output_max_duration") == 60
    assert clip_speed(s, None, 40) == 1.0                  # clip normal : vitesse normale
    assert clip_speed(s, None, 150) == 2.0                 # braquage de 2 min 30 : ×2 (plafond)
    assert clip_speed(s, None, 90) == 1.5                  # 1 min 30 → tient en 1 min
    assert clip_speed(s, {"speed": 1.0}, 150) == 1.0       # choix manuel du clip prioritaire
    assert "braquage" in duration_rule(s)


def test_default_is_normal_speed():
    s = _s()
    assert clip_speed(s, None, 200) == 1.0


def test_render_x2_halves_duration(synthetic_video, tmp_path, settings):
    plan = VideoCompositionService(settings, face_detector=NoFaceDetector()).plan(
        synthetic_video, 1280, 720, 10, 20, layout="gameplay")
    out = tmp_path / "fast.mp4"
    RenderService(settings).render(synthetic_video, 10, 20, plan, out, None, True, 30, speed=2.0)
    info = ffmpeg.probe(out)
    assert abs(info.duration - 5) < 0.3 and info.audio_codec == "aac"
