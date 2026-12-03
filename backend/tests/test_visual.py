"""L'image compte : voix sur écran figé écartée, action gardée, avis visuel de Claude pris en compte."""
from app.scoring import visual
from app.video.analysis import AnalysisResult

from .conftest import make_words


def _analysis(motion, audio, cuts=None):
    n = len(motion)
    return AnalysisResult(step=0.5, duration=n * 0.5, audio_db=audio, motion=motion,
                          scene_cut=cuts or [0] * n, brightness=[100.0] * n)


def test_talking_over_static_map_is_static():
    # 60 s : 0-30 s carte figée (on parle), 30-60 s fusillade (mouvement + sons de tirs sans parole)
    motion = [0.4] * 60 + [9.0] * 60
    audio = [-30.0] * 120
    for i in (70, 80, 95, 110):
        audio[i] = -8.0                              # coups de feu
    a = _analysis(motion, audio)
    words = make_words([(1, "alors là je regarde la carte on va aller ici"), (12, "ensuite on passe par là")])
    calm = visual.measure(a, 0, 28, words)
    assert calm.is_static and calm.still_ratio > 0.9 and calm.score < 0.2
    action = visual.measure(a, 32, 58, words)
    assert not action.is_static and action.game_sound_events == 4 and action.score > 0.6


def test_loud_voice_is_not_a_game_sound():
    motion = [0.3] * 40
    audio = [-30.0] * 40
    audio[10:14] = [-5.0] * 4                       # il crie… mais c'est sa voix
    a = _analysis(motion, audio)
    words = make_words([(4.8, "NON NON NON NON NON NON NON")])
    st = visual.measure(a, 0, 20, words)
    assert st.game_sound_events == 0 and st.is_static


def test_vision_verdict_rejects_map_and_low_interest():
    assert visual.vision_rejects({"scene": "carte_menu_inventaire", "visual_interest": 8}, 5)
    assert visual.vision_rejects({"scene": "exploration_calme", "visual_interest": 3}, 5)
    assert not visual.vision_rejects({"scene": "action_combat", "visual_interest": 8}, 5)
    assert not visual.vision_rejects(None, 5)


def test_judge_sends_frames_to_llm(synthetic_video):
    seen = {}

    class FakeVisionLLM:
        available = True

        def generate_json_images(self, system, prompt, images, schema, max_tokens=1000):
            seen.update(n=len(images), jpeg=all(i[:2] == b"\xff\xd8" for i in images), prompt=prompt)
            return {"scene": "action_combat", "visual_interest": 8, "what_happens": "fusillade"}

    v = visual.judge(FakeVisionLLM(), synthetic_video, 18, 24, "attention derrière toi")
    assert v["scene"] == "action_combat" and seen["n"] == 4 and seen["jpeg"]
    assert "attention derrière toi" in seen["prompt"]


def test_pipeline_visual_filter_drops_static_and_vision_rejects(synthetic_video, settings):
    from types import SimpleNamespace

    from app.scoring.highlight import MomentCandidate
    from app.services.pipeline import PipelineService
    from app.transcription.base import Transcript

    motion = [0.4] * 60 + [9.0] * 60
    audio = [-30.0] * 120
    audio[90] = -5.0
    a = _analysis(motion, audio)

    def cand(t0, t1):
        return MomentCandidate(peak=(t0 + t1) / 2, onset=t0, reaction_end=t1, components={}, score=50, category="action",
                               reason="", confidence=0.5, start=t0, end=t1)

    class Judge:
        available = True

        def generate_json_images(self, system, prompt, images, schema, max_tokens=1000):
            return {"scene": "carte_menu_inventaire", "visual_interest": 2, "what_happens": "carte"}

    fake = SimpleNamespace(llm=Judge())
    video = SimpleNamespace(id="vid_t", file_path=str(synthetic_video))
    out = PipelineService._visual_filter(fake, video, settings, [cand(2, 25), cand(32, 55)], a,
                                         Transcript(language="fr", segments=[]), lambda *x: None)
    assert out == [], "le passage figé est écarté par la mesure, l'autre par l'avis visuel"
    fake.llm = SimpleNamespace(available=False)
    out = PipelineService._visual_filter(fake, video, settings, [cand(2, 25), cand(32, 55)], a,
                                         Transcript(language="fr", segments=[]), lambda *x: None)
    assert [c.start for c in out] == [32] and out[0].evidence["visual"]["game_sound_events"] == 1
