"""Ce qu'on VOIT et ENTEND du jeu, pas seulement la voix.

Problème corrigé : un streamer qui parle devant la carte (ou un menu) donnait un clip = sa voix + une
image fixe. Deux garde-fous :

1. Mesure (toujours active, gratuite) : part du passage où l'image est quasi immobile, intensité du
   mouvement, changements de plan, et sons forts du JEU (tirs, explosions, crashs) = pics sonores
   pendant lesquels personne ne parle. Un passage surtout immobile, sans son de jeu, est écarté.
2. Regard de Claude (si une clé API est configurée) : quelques images du passage sont envoyées à
   Claude, qui dit ce qu'il voit (fusillade, poursuite, explosion… ou carte, menu, écran de
   chargement) et note l'intérêt visuel de 0 à 10. Les écrans sans action sont écartés.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from app.core.utils import get_logger

log = get_logger("visual")

STILL_MOTION = 1.5          # différence moyenne entre images (0-255, 160 px) : en dessous = image figée
DULL_SCENES = {"carte_menu_inventaire", "ecran_statique", "chargement", "pause_ou_absent"}


@dataclass
class VisualStats:
    still_ratio: float           # part du passage où l'image est figée (0-1)
    motion_rel: float            # mouvement moyen / mouvement médian de la vidéo
    cuts: int                    # changements de plan
    game_sound_events: int       # pics sonores sans parole (tirs, explosions…)
    score: float = 0.0           # intérêt visuel mesuré 0-1
    vision: dict = field(default_factory=dict)

    @property
    def is_static(self) -> bool:
        """Image figée la plupart du temps, aucun son de jeu marquant, pas de montage."""
        return self.still_ratio >= 0.6 and self.game_sound_events == 0 and self.cuts <= 1

    def to_dict(self) -> dict:
        return {"still_ratio": round(self.still_ratio, 2), "motion_rel": round(self.motion_rel, 2),
                "cuts": self.cuts, "game_sound_events": self.game_sound_events, "score": round(self.score, 2),
                **({"vision": self.vision} if self.vision else {})}


def speech_mask(words, step: float, n: int) -> np.ndarray:
    mask = np.zeros(n, dtype=bool)
    for w in words:
        a, b = int(max(0, w.start - 0.15) / step), int((w.end + 0.15) / step) + 1
        mask[max(0, a):min(n, b)] = True
    return mask


def measure(analysis, start: float, end: float, words=(), speech: np.ndarray | None = None) -> VisualStats:
    step, n = analysis.step, len(analysis.motion)
    lo, hi = max(0, int(start / step)), min(n, int(end / step) + 1)
    if hi <= lo:
        return VisualStats(1.0, 0.0, 0, 0)
    motion = np.asarray(analysis.motion, dtype=np.float32)
    seg = motion[lo:hi]
    video_med = float(np.median(motion)) or 1.0
    still_thr = max(STILL_MOTION, 0.2 * video_med)
    still_ratio = float(np.mean(seg < still_thr))
    motion_rel = float(np.mean(seg)) / max(video_med, 0.5)
    cuts = int(np.sum(np.asarray(analysis.scene_cut[lo:hi])))
    audio = np.asarray(analysis.audio_db, dtype=np.float32)
    if speech is None:
        speech = speech_mask(words, step, n)
    loud = audio[lo:hi] > float(np.median(audio)) + 10      # nettement plus fort que d'habitude
    events = loud & ~speech[lo:hi]
    # compte les « bouffées » distinctes (un tir = 1 événement, pas 6 pas de 0,5 s)
    game_sound_events = int(np.sum(events[1:] & ~events[:-1]) + (1 if events.size and events[0] else 0))
    score = float(np.clip(0.45 * (1 - still_ratio) + 0.25 * min(1.0, motion_rel / 2)
                          + 0.15 * min(1.0, cuts / 3) + 0.15 * min(1.0, game_sound_events / 2), 0, 1))
    return VisualStats(still_ratio, motion_rel, cuts, game_sound_events, score)


# ------------------------------------------------------------------ regard de Claude
VISION_SCHEMA = {
    "type": "object",
    "properties": {
        "scene": {"type": "string", "enum": [
            "action_combat", "poursuite_conduite", "explosion_destruction", "cascade_exploit", "match_sport_action",
            "reaction_facecam", "dialogue_cinematique", "exploration_calme",
            "carte_menu_inventaire", "ecran_statique", "chargement", "pause_ou_absent", "autre"]},
        "visual_interest": {"type": "integer", "description": "0-10 : à quel point les IMAGES accrochent"},
        "what_happens": {"type": "string", "description": "une phrase en français : ce qu'on voit"},
        "combat": {"type": "array", "description": "éléments de combat visibles", "items": {"type": "string", "enum": [
            "arme", "tir", "explosion", "feu", "sang", "corps_a_corps", "elimination", "degats"]}},
    },
    "required": ["scene", "visual_interest", "what_happens", "combat"],
    "additionalProperties": False,
}

VISION_SYSTEM = (
    "Tu es monteur de clips courts (TikTok, Shorts, Reels). Tu reçois quelques images tirées dans l'ordre "
    "d'un passage de vidéo (stream de jeu, match ou émission), avec ce qui est dit. Juge UNIQUEMENT ce qu'on "
    "voit : un clip doit montrer quelque chose d'attrayant (tirs, poursuite, explosion, crash, action de "
    "match, réaction visible et expressive…). Une carte, un menu, un inventaire, un écran de chargement ou "
    "une image qui ne change pas ne font pas un bon clip, même si la personne parle bien. "
    "Les scènes de combat sont les plus recherchées : armes, tirs, explosions, feu, sang, corps-à-corps, "
    "éliminations. Liste dans combat ce qui est réellement visible. "
    "Note visual_interest sévèrement : 0-3 rien à voir, 4-6 correct, 7-10 accrocheur (un combat intense "
    "et lisible vaut 8-10). N'invente rien."
)


def sample_frames(video: Path, start: float, end: float, count: int = 4, width: int = 512) -> list[bytes]:
    import cv2

    from app.video import ffmpeg

    frames = []
    dur = max(0.1, end - start)
    for k in range(count):
        img = ffmpeg.read_frame_bgr(video, start + dur * (k + 0.5) / count, width=width)
        if img is None:
            continue
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if ok:
            frames.append(buf.tobytes())
    return frames


def judge(llm, video: Path, start: float, end: float, transcript: str = "", count: int = 4) -> dict | None:
    """Avis de Claude sur les images du passage ; None si indisponible (on garde alors la mesure seule)."""
    if not getattr(llm, "available", False) or not hasattr(llm, "generate_json_images"):
        return None
    frames = sample_frames(video, start, end, count)
    if not frames:
        return None
    prompt = (f"Passage de {end - start:.0f} s, {len(frames)} images dans l'ordre.\n"
              f"Ce qui est dit : « {transcript[:600] or '(pas de parole)'} »")
    return llm.generate_json_images(VISION_SYSTEM, prompt, frames, VISION_SCHEMA, max_tokens=1000)


def vision_rejects(v: dict | None, min_interest: int) -> bool:
    if not v:
        return False
    if v.get("combat"):            # un combat visible n'est jamais écarté
        return False
    return v.get("scene") in DULL_SCENES or int(v.get("visual_interest", 10)) < min_interest

