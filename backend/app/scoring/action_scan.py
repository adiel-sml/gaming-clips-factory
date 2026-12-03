"""Repérage des scènes de combat sur TOUTE la vidéo (pas seulement là où quelqu'un parle).

Avant, l'IA choisissait les moments en lisant la transcription : une fusillade ou un corps-à-corps sans
parole marquante passait inaperçu. Deux mesures complètent maintenant la lecture :

1. Balayage visuel (si une clé Claude est configurée) : une image toutes les ~5 s, assemblées en
   planches de 16 vignettes numérotées. Claude dit pour chaque vignette ce qu'il voit (arme, tirs, sang,
   feu, explosion, corps-à-corps, élimination…) et note l'intensité de 0 à 10. Coût : ~45 images par
   heure de vidéo.
2. Impacts sonores (toujours, gratuit) : attaques brusques et « bruitées » dans le son (coups de feu,
   explosions, coups) détectées sur des tranches de 10 ms.

Le résultat devient une courbe « action » (0-1) par pas d'analyse : annotée dans la transcription lue
par l'IA (<<COMBAT : tirs, sang 8/10>>), utilisée pour proposer les combats silencieux et pour
favoriser les passages d'action au classement.
"""
from __future__ import annotations

import json
import wave
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from app.core.utils import fmt_ts, get_logger

log = get_logger("action_scan")

TAGS = ["arme", "tir", "explosion", "feu", "sang", "corps_a_corps", "elimination", "degats", "poursuite",
        "braquage", "cambriolage", "vol_butin", "otage", "gang", "police", "rien"]
TAG_LABELS = {"arme": "arme", "tir": "tirs", "explosion": "explosion", "feu": "feu", "sang": "sang",
              "corps_a_corps": "corps-à-corps", "elimination": "élimination", "degats": "dégâts",
              "poursuite": "poursuite", "braquage": "braquage", "cambriolage": "cambriolage",
              "vol_butin": "vol du butin", "otage": "otage", "gang": "gang", "police": "police"}
COMBAT_TAGS = {"tir", "explosion", "feu", "sang", "corps_a_corps", "elimination", "degats"}
CRIME_TAGS = {"braquage", "cambriolage", "vol_butin", "otage", "gang"}      # cœur d'une scène de crime
CRIME_CONTEXT = CRIME_TAGS | COMBAT_TAGS | {"arme", "police", "poursuite"}  # ce qui prolonge la scène

SHEET_SCHEMA = {
    "type": "object",
    "properties": {
        "tiles": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "i": {"type": "integer", "description": "numéro écrit sur la vignette"},
                    "intensity": {"type": "integer", "description": "0-10 : intensité de l'action visible"},
                    "tags": {"type": "array", "items": {"type": "string", "enum": TAGS}},
                },
                "required": ["i", "intensity", "tags"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["tiles"],
    "additionalProperties": False,
}

SHEET_SYSTEM = (
    "Tu analyses des vignettes numérotées tirées dans l'ordre d'une vidéo (jeu vidéo, stream, match). "
    "Pour CHAQUE vignette, dis ce qu'on voit à l'écran (pas la webcam) avec les étiquettes : arme (arme "
    "visible, en main ou braquée), tir (coup de feu, flash de tir, traçantes, impacts), explosion, feu "
    "(flammes, incendie), sang (sang, gerbe rouge, blessure), corps_a_corps (coups, mêlée, couteau, "
    "bagarre), elimination (ennemi abattu, KO, kill feed, écran de mort), degats (barre de vie qui baisse, "
    "écran rouge, impacts sur le joueur), poursuite (course-poursuite, conduite rapide), braquage (banque, "
    "bijouterie, magasin, fourgon : cagoules, armes braquées, coffre, caisse, vitrines), cambriolage (entrée "
    "par effraction dans une maison/un bâtiment, fouille), vol_butin (on prend de l'argent, des bijoux, de la "
    "drogue, des sacs de billets, un coffre ouvert), otage, gang (groupe armé, guerre de gangs, règlement de "
    "comptes), police (voitures de police, gyrophares, étoiles de recherche, flics), rien. "
    "intensity : 0 = menu, carte, chargement, rien ne se passe ; 3 = exploration calme ; 5 = arme en main, "
    "tension ; 7 = combat en cours ; 9-10 = combat intense (fusillade, explosion, sang, corps-à-corps). "
    "Ne devine pas : si ce n'est pas visible, ne l'étiquette pas."
)
CRIME_FOCUS = (
    " PRIORITÉ : ce joueur cherche les scènes de crime (braquages, cambriolages, vols d'argent, de bijoux ou "
    "de drogue, otages, gangs, tueries, fuite devant la police). Un braquage ou un cambriolage en cours vaut "
    "au moins 7 même sans tir ; avec fusillade, otages ou fuite avec le butin : 9-10."
)


@dataclass
class ActionTimeline:
    every: float
    points: list[dict] = field(default_factory=list)   # {"t", "intensity", "tags", "source"}
    focus: str = ""

    def signal(self, step: float, n: int) -> tuple[np.ndarray, list[list[str]]]:
        """Courbe 0-1 par pas d'analyse + étiquettes associées."""
        act = np.zeros(n, dtype=np.float32)
        tags: list[list[str]] = [[] for _ in range(n)]
        half = self.every / 2
        for p in self.points:
            lo, hi = max(0, int((p["t"] - half) / step)), min(n, int((p["t"] + half) / step) + 1)
            v = float(p.get("intensity", 0)) / 10
            for i in range(lo, hi):
                if v >= act[i]:
                    act[i] = v
                    tags[i] = [t for t in p.get("tags", []) if t != "rien"]
        return act, tags

    def to_json(self) -> dict:
        return {"every": self.every, "points": self.points, "focus": self.focus}

    @classmethod
    def from_json(cls, d: dict) -> ActionTimeline:
        return cls(float(d.get("every", 5)), list(d.get("points", [])), str(d.get("focus", "")))


# ------------------------------------------------------------------ impacts sonores
def audio_impacts(wav: Path, step: float, n: int, rise_db: float = 15.0, floor_db: float = -38.0,
                  zcr_min: float = 0.10) -> np.ndarray:
    """Nombre d'impacts (attaque brusque + son bruité, typique des tirs/explosions/coups) par pas."""
    out = np.zeros(n, dtype=np.float32)
    if not wav or not Path(wav).exists():
        return out
    with wave.open(str(wav), "rb") as w:
        sr, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        hop, frame = int(sr * step), max(1, int(sr * 0.01))
        prev = np.full(3, -90.0, dtype=np.float32)
        for i in range(n):
            raw = w.readframes(hop)
            if not raw:
                break
            x = np.frombuffer(raw, dtype=np.int16 if width == 2 else np.int8).astype(np.float32)
            x /= 32768.0 if width == 2 else 128.0
            if ch > 1:
                x = x.reshape(-1, ch).mean(axis=1)
            m = x.size // frame
            if m == 0:
                continue
            fr = x[: m * frame].reshape(m, frame)
            db = 20 * np.log10(np.sqrt(np.mean(fr ** 2, axis=1)) + 1e-9)
            zcr = np.mean(np.abs(np.diff(np.signbit(fr).astype(np.int8), axis=1)), axis=1)
            hist = np.concatenate([prev, db])
            before = np.minimum.reduce([hist[k:k + m] for k in range(3)])     # niveau sur les 30 ms d'avant
            hits = (db - before >= rise_db) & (db > floor_db) & (zcr >= zcr_min)
            # une attaque = un impact (pas une par tranche de 10 ms)
            out[i] = float(np.sum(hits[1:] & ~hits[:-1]) + (1 if hits.size and hits[0] else 0))
            prev = db[-3:] if db.size >= 3 else np.concatenate([prev, db])[-3:]
    return out


# ------------------------------------------------------------------ balayage visuel
def _local_features(img) -> dict:
    """Indices gratuits : part de rouge sang et d'orange feu dans l'image."""
    import cv2

    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    h, s, v = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    blood = ((h < 6) | (h > 172)) & (s > 150) & (v > 50) & (v < 200)
    fire = (h >= 8) & (h <= 25) & (s > 150) & (v > 190)
    return {"red": round(float(np.mean(blood)), 4), "fire": round(float(np.mean(fire)), 4)}


def _sheet(frames: list[tuple[int, np.ndarray]], cols: int = 4, tile_w: int = 320) -> bytes | None:
    import cv2

    if not frames:
        return None
    tiles = []
    for num, img in frames:
        h = int(img.shape[0] * tile_w / img.shape[1])
        t = cv2.resize(img, (tile_w, h))
        cv2.rectangle(t, (0, 0), (44, 30), (0, 0, 0), -1)
        cv2.putText(t, str(num), (4, 23), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (255, 255, 255), 2, cv2.LINE_AA)
        tiles.append(t)
    th = max(t.shape[0] for t in tiles)
    tiles = [cv2.copyMakeBorder(t, 0, th - t.shape[0], 0, 0, cv2.BORDER_CONSTANT) for t in tiles]
    blank = np.zeros_like(tiles[0])
    while len(tiles) % cols:
        tiles.append(blank)
    rows = [np.hstack(tiles[r:r + cols]) for r in range(0, len(tiles), cols)]
    ok, buf = cv2.imencode(".jpg", np.vstack(rows), [cv2.IMWRITE_JPEG_QUALITY, 78])
    return buf.tobytes() if ok else None


def scan_visual(video: Path, duration: float, llm, every: float = 5.0, per_sheet: int = 16,
                max_frames: int = 1500, workers: int = 4, progress=None, focus: str = "") -> ActionTimeline:
    from app.video import ffmpeg

    every = max(every, duration / max_frames)
    times = [round(t, 2) for t in np.arange(every / 2, max(duration, every / 2 + 0.01), every)]
    use_llm = bool(getattr(llm, "available", False) and hasattr(llm, "generate_json_images"))

    def grab(t):
        try:
            return ffmpeg.read_frame_bgr(video, t, width=320)
        except Exception:
            return None

    timeline = ActionTimeline(every)
    sheets = [times[k:k + per_sheet] for k in range(0, len(times), per_sheet)]
    done = 0

    def handle(chunk: list[float]) -> list[dict]:
        imgs = [grab(t) for t in chunk]
        pts = []
        for t, img in zip(chunk, imgs):
            pts.append({"t": t, "intensity": 0, "tags": [], "source": "none",
                        **({"local": _local_features(img)} if img is not None else {})})
        if use_llm:
            frames = [(k + 1, img) for k, img in enumerate(imgs) if img is not None]
            sheet = _sheet(frames)
            if sheet:
                prompt = (f"{len(frames)} vignettes numérotées de 1 à {len(chunk)}, une toutes les {every:.0f} s, "
                          f"de {fmt_ts(chunk[0])[:8]} à {fmt_ts(chunk[-1])[:8]}. Réponds pour chaque vignette.")
                system = SHEET_SYSTEM + (CRIME_FOCUS if focus == "crime" else "")
                data = llm.generate_json_images(system, prompt, [sheet], SHEET_SCHEMA, max_tokens=3000)
                for tile in (data or {}).get("tiles", []):
                    k = int(tile.get("i", 0)) - 1
                    if 0 <= k < len(pts):
                        pts[k]["intensity"] = int(max(0, min(10, tile.get("intensity", 0))))
                        pts[k]["tags"] = [x for x in tile.get("tags", []) if x in TAGS]
                        pts[k]["source"] = "vision"
        return pts

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for pts in pool.map(handle, sheets):
            timeline.points.extend(pts)
            done += 1
            if progress:
                progress(done / max(1, len(sheets)))
    return timeline


# ------------------------------------------------------------------ assemblage
@dataclass
class ActionSignals:
    action: np.ndarray            # 0-1 par pas : intensité visuelle (Claude) mêlée aux impacts sonores
    impacts: np.ndarray           # impacts sonores par pas
    tags: list[list[str]]
    vision: bool                  # True si le balayage par Claude a eu lieu
    timeline: ActionTimeline | None = None

    def window(self, step: float, start: float, end: float) -> dict:
        n = self.action.size
        lo, hi = max(0, int(start / step)), min(n, int(end / step) + 1)
        if hi <= lo:
            return {"action": 0.0, "impacts": 0, "tags": []}
        tags: dict[str, int] = {}
        for i in range(lo, hi):
            for t in self.tags[i]:
                tags[t] = tags.get(t, 0) + 1
        return {"action": round(float(np.max(self.action[lo:hi])), 2),
                "action_mean": round(float(np.mean(self.action[lo:hi])), 2),
                "impacts": int(np.sum(self.impacts[lo:hi])),
                "tags": [t for t, _ in sorted(tags.items(), key=lambda x: -x[1])]}


def combine(timeline: ActionTimeline | None, impacts: np.ndarray, step: float, n: int) -> ActionSignals:
    if timeline is not None and any(p.get("source") == "vision" for p in timeline.points):
        vis, tags = timeline.signal(step, n)
        vision = True
    else:
        vis, tags, vision = np.zeros(n, dtype=np.float32), [[] for _ in range(n)], False
    # impacts sonores lissés sur ~3 s : une rafale de tirs = action, un bruit isolé non
    k = max(1, int(round(3.0 / step)))
    dens = np.convolve(impacts[:n], np.ones(k, dtype=np.float32), mode="same") if n else impacts
    snd = np.clip(dens / 6.0, 0, 1)
    action = np.maximum(vis, 0.7 * snd) if vision else 0.8 * snd
    if vision:  # le son confirme ce qu'on voit
        action = np.clip(action + 0.15 * snd * (vis >= 0.5), 0, 1)
    return ActionSignals(action.astype(np.float32), impacts[:n].astype(np.float32), tags, vision,
                         timeline if vision else None)


def run(video: Path, wav: Path | None, work_dir: Path, step: float, n: int, duration: float, llm, cfg: dict,
        force: bool = False, progress=None) -> ActionSignals:
    """Calcule (ou relit le cache) les signaux d'action de la vidéo."""
    imp_path, scan_path = work_dir / "impacts.npy", work_dir / "action_scan.json"
    impacts = None
    if imp_path.exists() and not force:
        impacts = np.load(imp_path)
        if impacts.size != n:
            impacts = None
    if impacts is None:
        impacts = audio_impacts(wav, step, n) if wav else np.zeros(n, dtype=np.float32)
        if wav and Path(wav).exists():
            np.save(imp_path, impacts)
    timeline = None
    focus = str(cfg.get("focus", "") or "")
    if cfg.get("vision", True):
        if scan_path.exists() and not force:
            try:
                timeline = ActionTimeline.from_json(json.loads(scan_path.read_text()))
            except (ValueError, OSError):
                timeline = None
            if timeline is not None and getattr(timeline, "focus", "") != focus:
                timeline = None                    # balayage fait avec une autre priorité : on le refait
        if timeline is None or not any(p.get("source") == "vision" for p in timeline.points):
            if getattr(llm, "available", False):
                timeline = scan_visual(video, duration, llm, every=float(cfg.get("every", 5)),
                                       per_sheet=int(cfg.get("per_sheet", 16)),
                                       max_frames=int(cfg.get("max_frames", 1500)), progress=progress,
                                       focus=focus)
                timeline.focus = focus
                if any(p.get("source") == "vision" for p in timeline.points):
                    scan_path.write_text(json.dumps(timeline.to_json()))
    sig = combine(timeline, impacts, step, n)
    log.info("Action : %d pas ≥ 0,6 sur %d (balayage visuel : %s, impacts sonores : %d)",
             int(np.sum(sig.action >= 0.6)), n, "oui" if sig.vision else "non", int(np.sum(impacts)))
    return sig


def tag_text(tags: list[str], limit: int = 3) -> str:
    return ", ".join(TAG_LABELS.get(t, t) for t in tags[:limit] if t in TAG_LABELS)


def combat_seeds(sig: ActionSignals, step: float, existing: list, min_level: float = 0.7, min_len: float = 4.0,
                 max_seeds: int = 15) -> list:
    """Combats repérés à l'image/au son qu'aucun moment proposé ne couvre : on les ajoute comme candidats."""
    from app.scoring.highlight import MomentCandidate

    hot = sig.action >= min_level
    runs, i, n = [], 0, hot.size
    while i < n:
        if hot[i]:
            j = i
            while j + 1 < n and (hot[j + 1] or (j + 2 < n and hot[j + 2])):   # tolère un trou d'un pas
                j += 1
            if (j - i + 1) * step >= min_len:
                runs.append((i * step, (j + 1) * step))
            i = j + 1
        else:
            i += 1
    out = []
    for a, b in runs:
        if any(c.start < b and a < c.end for c in existing):
            continue
        w = sig.window(step, a, b)
        lo, hi = int(a / step), max(int(a / step) + 1, int(b / step))
        peak = (lo + int(np.argmax(sig.action[lo:hi]))) * step
        level = w["action"]
        txt = tag_text(w["tags"]) or "action"
        c = MomentCandidate(
            peak=peak, onset=a, reaction_end=b, components={"action": level},
            score=round(45 + 45 * level + min(10, w["impacts"]), 1), category="action",
            reason=f"Combat à l'écran ({txt}, intensité {round(level * 10)}/10)",
            confidence=round(0.5 + 0.4 * level, 2),
            evidence={"combat_seed": True, "action": w},
        )
        c.start, c.end = a, b
        out.append(c)
    out.sort(key=lambda c: c.score, reverse=True)
    return out[:max_seeds]


# ------------------------------------------------------------------ scènes de crime (longues)
def crime_sequences(sig: ActionSignals, max_gap: float = 25.0, min_len: float = 15.0) -> list[dict]:
    """Scènes de crime entières (braquage, cambriolage, vol, gang…), souvent de plusieurs minutes.

    Une scène = suite d'images étiquetées crime/combat/police, les trous de moins de `max_gap` s étant
    comblés (on traverse la boutique, on recharge…). Elle doit contenir au moins une image « cœur de
    crime » (braquage, cambriolage, vol du butin, otage, gang)."""
    tl = sig.timeline
    if tl is None:
        return []
    pts = sorted((p for p in tl.points if p.get("source") == "vision"), key=lambda p: p["t"])
    seqs, cur = [], None
    for p in pts:
        tags = set(p.get("tags", []))
        hot = bool(tags & CRIME_CONTEXT) and int(p.get("intensity", 0)) >= 4
        if not hot:
            continue
        if cur and p["t"] - cur["last"] <= max_gap:
            cur["last"] = p["t"]
            cur["points"].append(p)
        else:
            cur = {"first": p["t"], "last": p["t"], "points": [p]}
            seqs.append(cur)
    out = []
    half = tl.every / 2
    for sq in seqs:
        tags: dict[str, int] = {}
        for p in sq["points"]:
            for tg in p.get("tags", []):
                tags[tg] = tags.get(tg, 0) + 1
        if not set(tags) & CRIME_TAGS:
            continue
        a, b = max(0.0, sq["first"] - half - 5), sq["last"] + half + 8   # un peu de mise en place et de fuite
        if b - a < min_len:
            continue
        levels = [int(p.get("intensity", 0)) for p in sq["points"]]
        out.append({"start": a, "end": b, "points": sq["points"],
                    "tags": [t for t, _ in sorted(tags.items(), key=lambda x: -x[1])],
                    "level": max(levels) / 10, "mean": sum(levels) / len(levels) / 10})
    return out


def condense(seq: dict, budget: float, block: float = 10.0) -> list[tuple[float, float]]:
    """Scène trop longue pour un clip : on garde le début (l'entrée), la fin (la fuite) et les passages les
    plus intenses, dans l'ordre, jusqu'à `budget` secondes (avant accélération)."""
    a, b = seq["start"], seq["end"]
    if b - a <= budget:
        return [(round(a, 2), round(b, 2))]
    blocks = []
    t = a
    while t < b - 0.5:
        e = min(b, t + block)
        lv = [int(p.get("intensity", 0)) + 2 * len(set(p.get("tags", [])) & CRIME_TAGS)
              for p in seq["points"] if t - 2.5 <= p["t"] < e + 2.5]
        blocks.append((t, e, max(lv) if lv else 0))
        t = e
    chosen = {0, len(blocks) - 1}
    total = sum(blocks[i][1] - blocks[i][0] for i in chosen)
    for i in sorted(range(len(blocks)), key=lambda i: -blocks[i][2]):
        if i in chosen:
            continue
        d = blocks[i][1] - blocks[i][0]
        if total + d > budget:
            continue
        chosen.add(i)
        total += d
    segs: list[list[float]] = []
    for i in sorted(chosen):
        s0, e0 = blocks[i][0], blocks[i][1]
        if segs and abs(segs[-1][1] - s0) < 0.01:
            segs[-1][1] = e0
        else:
            segs.append([s0, e0])
    return [(round(x, 2), round(y, 2)) for x, y in segs]


def crime_seeds(sig: ActionSignals, step: float, existing: list, budget: float, max_seeds: int = 15) -> list:
    """Une scène de crime = un candidat couvrant toute la scène (condensée si elle dépasse `budget`)."""
    from app.scoring.highlight import MomentCandidate

    out = []
    for sq in crime_sequences(sig):
        a, b = sq["start"], sq["end"]
        # déjà proposée en entier par l'IA ? (un extrait de 20 s d'un braquage de 3 min ne suffit pas)
        if any(c.start <= a + 15 and c.end >= b - 15 for c in existing):
            continue
        segs = condense(sq, budget)
        txt = tag_text(sq["tags"], 4) or "crime"
        peak_p = max(sq["points"], key=lambda p: int(p.get("intensity", 0)))
        c = MomentCandidate(
            peak=peak_p["t"], onset=a, reaction_end=b, components={"action": sq["level"]},
            score=round(60 + 30 * sq["level"] + 10 * sq["mean"], 1), category="heist",
            reason=f"Scène de crime de {fmt_ts(b - a)[3:8]} ({txt})"
                   + (f", résumée en {len(segs)} passages" if len(segs) > 1 else ""),
            confidence=round(0.55 + 0.4 * sq["level"], 2),
            evidence={"crime_seed": True, "crime_tags": sq["tags"], "scene": [round(a, 2), round(b, 2)],
                      **({"segments": [list(s) for s in segs]} if len(segs) > 1 else {})},
        )
        c.start, c.end = segs[0][0], segs[-1][1]
        out.append(c)
    out.sort(key=lambda c: c.score, reverse=True)
    return out[:max_seeds]
