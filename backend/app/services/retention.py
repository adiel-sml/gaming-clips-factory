"""Purge automatique : libère l'espace disque du serveur.

Une vidéo (lien ou fichier envoyé) et tout ce qui en découle — extraits téléchargés, analyse, clips
rendus — est supprimée quand personne n'y a touché depuis `retention.hours` (1 h par défaut, voir config.yaml).
« Toucher » = import, analyse, génération, rendu, ou modification d'un clip.
Les fichiers en dehors des dossiers de l'application (ex : vidéo locale importée en CLI) ne sont jamais
supprimés : seule leur fiche disparaît."""
from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlmodel import Session, select

from app.core.config import Settings, get_settings
from app.core.utils import get_logger, utcnow
from app.models.entities import Clip, Highlight, Job, Video, VideoStatus

log = get_logger("retention")

BUSY_VIDEO = {VideoStatus.DOWNLOADING, VideoStatus.QUEUED, VideoStatus.ANALYZING}


def _aware(d: datetime | None) -> datetime | None:
    if d is None:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)   # SQLite rend des dates « naïves » (UTC)


def _inside(p: Path, root: Path) -> bool:
    try:
        p.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def _size(p: Path) -> int:
    if p.is_file():
        return p.stat().st_size
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.exists() else 0


@dataclass
class PurgeReport:
    videos: list[str] = field(default_factory=list)
    files: int = 0
    freed_bytes: int = 0
    dry_run: bool = False

    def to_dict(self) -> dict:
        return {"videos": self.videos, "files": self.files, "freed_mb": round(self.freed_bytes / 1e6, 1),
                "dry_run": self.dry_run}


def last_activity(db: Session, video: Video) -> datetime:
    dates = [_aware(video.updated_at), _aware(video.created_at)]
    dates += [_aware(c.updated_at) for c in db.exec(select(Clip).where(Clip.video_id == video.id)).all()]
    dates += [_aware(j.finished_at or j.started_at or j.created_at)
              for j in db.exec(select(Job).where(Job.target_id == video.id)).all()]
    return max(d for d in dates if d is not None)


def expires_at(db: Session, video: Video, s: Settings | None = None) -> datetime | None:
    s = s or get_settings()
    hours = float(s.get("retention.hours", 1) or 0)
    if not s.get("retention.enabled", True) or hours <= 0:
        return None
    return last_activity(db, video) + timedelta(hours=hours)


def _video_busy(db: Session, video: Video) -> bool:
    if video.status in BUSY_VIDEO:
        return True
    clip_ids = [c.id for c in db.exec(select(Clip).where(Clip.video_id == video.id)).all()]
    targets = [video.id, *clip_ids, *[h.id for h in db.exec(select(Highlight).where(Highlight.video_id == video.id)).all()]]
    active = db.exec(select(Job).where(Job.target_id.in_(targets), Job.status.in_(["queued", "running"]))).first()
    return active is not None


def free_bytes(s: Settings) -> int:
    s.data_dir.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(s.data_dir).free


def min_free_bytes(s: Settings) -> int:
    """Espace libre à garantir : retention.min_free_gb ou retention.min_free_percent du disque (le plus grand)."""
    s.data_dir.mkdir(parents=True, exist_ok=True)
    total = shutil.disk_usage(s.data_dir).total
    gb = float(s.get("retention.min_free_gb", 2) or 0) * 1e9
    pct = float(s.get("retention.min_free_percent", 15) or 0) / 100 * total
    return int(min(max(gb, pct), total * 0.5))


def delete_video(db: Session, video: Video, s: Settings | None = None) -> int:
    """Supprime une vidéo : ses fichiers (extraits, analyse, clips) puis ses fiches. Renvoie les octets libérés."""
    s = s or get_settings()
    freed = 0
    paths = [s.data_dir / "videos" / video.id, s.output_dir / video.id]
    if video.file_path and _inside(Path(video.file_path), s.data_dir):
        paths.append(Path(video.file_path))
    for p in paths:
        if p.exists():
            freed += _size(p)
            shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
    clips = db.exec(select(Clip).where(Clip.video_id == video.id)).all()
    hls = db.exec(select(Highlight).where(Highlight.video_id == video.id)).all()
    targets = [video.id, *[c.id for c in clips], *[h.id for h in hls]]
    for job in db.exec(select(Job).where(Job.target_id.in_(targets))).all():
        db.delete(job)
    for row in [*clips, *hls]:
        db.delete(row)
    db.commit()
    db.delete(video)
    db.commit()
    return freed


def _busy_protector(db: Session, videos: list[Video], data: Path):
    """Pendant un téléchargement, on ne garde du cache de ce lien que l'utile : les morceaux de la plage
    demandée et ce qui est en cours d'écriture. Les vieux morceaux d'autres plages du même lien partent."""
    import hashlib

    busy: dict[str, list[tuple[float, float] | None]] = {}
    for v in videos:
        if v.source_url and _video_busy(db, v):
            o = v.options or {}
            rng = None
            if "section_end" in o:
                rng = (float(o.get("section_requested_start", o.get("section_start", 0.0))) - 30,
                       float(o["section_end"]) + 30)
            busy.setdefault(hashlib.sha1(v.source_url.encode()).hexdigest()[:16], []).append(rng)
    sources = data / "sources"
    fresh = time.time() - 1800

    def protect(f: Path) -> bool:
        try:
            rel = f.relative_to(sources)
        except ValueError:
            return False
        ranges = busy.get(rel.parts[0])
        if ranges is None:
            return False
        if f.suffix in (".part", ".ytdl", ".json", ".txt") or f.stat().st_mtime > fresh or None in ranges:
            return True
        try:
            a, b = (float(x) for x in f.stem.split("_", 1)[1].split("_"))
        except (ValueError, IndexError):
            return True
        return any(a < r[1] and b > r[0] for r in ranges)
    return protect


def disk_breakdown(s: Settings | None = None) -> dict:
    """Ce qui occupe le disque, en Go (affiché sur le tableau de bord)."""
    s = s or get_settings()
    data, out = s.data_dir, s.output_dir

    def gb(*paths: Path) -> float:
        return round(sum(_size(p) for p in paths if p.exists()) / 1e9, 2)

    clips = [d for d in out.iterdir() if d.name != "ready"] if out.exists() else []
    try:   # place réservée par le système de fichiers (ext4 : ~5 % pour root + journal) : jamais disponible
        st = os.statvfs(data)
        reserved = round((st.f_bfree - st.f_bavail) * st.f_frsize / 1e9, 2)
    except (OSError, AttributeError):
        reserved = 0.0
    return {"system": reserved, "videos": gb(data / "videos"), "clips": gb(*clips), "cache": gb(data / "sources", data / "uploads",
                                                                           out / "ready"),
            "database": gb(*data.glob("gcf.db*")), "logs": gb(data / "logs")}


def purge(db: Session, s: Settings | None = None, now: datetime | None = None, dry_run: bool = False,
          hours: float | None = None, free_fn=None) -> PurgeReport:
    """`hours` : délai d'inactivité (défaut retention.hours ; 0 = tout ce qui n'est pas en cours).
    Si le disque reste trop plein après la purge normale, les vidéos les plus anciennes sont supprimées
    à leur tour (puis les caches), jusqu'à retrouver `min_free` d'espace libre."""
    s = s or get_settings()
    report = PurgeReport(dry_run=dry_run)
    if hours is None:
        if not s.get("retention.enabled", True):
            return report
        hours = float(s.get("retention.hours", 1) or 0)
        if hours <= 0:
            return report
    free_fn = free_fn or (lambda: free_bytes(s))
    now = now or utcnow()
    limit = now - timedelta(hours=hours)
    data, out = s.data_dir, s.output_dir

    def remove(p: Path) -> None:
        if not p.exists():
            return
        report.freed_bytes += _size(p)
        report.files += sum(1 for f in p.rglob("*") if f.is_file()) if p.is_dir() else 1
        if not dry_run:
            shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)

    def drop_video(video: Video) -> None:
        report.videos.append(video.id)
        remove(data / "videos" / video.id)
        remove(out / video.id)
        if video.file_path and _inside(Path(video.file_path), data):   # jamais en dehors de data/
            remove(Path(video.file_path))
        if dry_run:
            return
        try:
            clips = db.exec(select(Clip).where(Clip.video_id == video.id)).all()
            hls = db.exec(select(Highlight).where(Highlight.video_id == video.id)).all()
            targets = [video.id, *[c.id for c in clips], *[h.id for h in hls]]
            for job in db.exec(select(Job).where(Job.target_id.in_(targets))).all():
                db.delete(job)
            for row in [*clips, *hls]:
                db.delete(row)
            db.commit()
            db.delete(video)
            db.commit()
        except Exception:   # disque plein : les fichiers sont déjà effacés, la fiche partira au prochain passage
            db.rollback()
            log.exception("Suppression de la fiche %s impossible pour l'instant", video.id)

    # 1) vidéos inactives depuis plus de retention.hours : fichiers + fiches
    idle = [(last_activity(db, v), v) for v in db.exec(select(Video)).all() if not _video_busy(db, v)]
    idle.sort(key=lambda t: t[0])                      # les plus anciennes d'abord
    for when, video in idle:
        if when <= limit:
            drop_video(video)

    # 2) fichiers isolés trop vieux : extraits en cache par lien, envois, dossier « ready »
    videos_left = db.exec(select(Video)).all()
    kept = {str(Path(v.file_path).resolve()) for v in videos_left if v.file_path}
    cutoff = limit.timestamp()
    protect = _busy_protector(db, videos_left, data)
    for root in (data / "sources", data / "uploads", out / "ready"):
        if not root.exists():
            continue
        for f in root.rglob("*"):
            if not f.is_file() or str(f.resolve()) in kept or f.stat().st_mtime > cutoff or protect(f):
                continue
            remove(f)
        if not dry_run:   # dossiers vidés
            for d in sorted((p for p in root.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
                try:
                    d.rmdir()
                except OSError:
                    pass

    # 2 bis) dossiers orphelins : fichiers d'une vidéo dont la fiche n'existe plus (plantage, ancienne version)
    ids = {v.id for v in videos_left}
    recent = time.time() - 600
    for root in (data / "videos", out):
        if not root.exists():
            continue
        for d in root.iterdir():
            if d.is_dir() and d.name.startswith("vid_") and d.name not in ids and d.stat().st_mtime < recent:
                remove(d)

    # 3) disque presque plein : d'abord les caches (les plus vieux d'abord), puis les vidéos les plus
    #    anciennes même récentes
    need = min_free_bytes(s)
    if not dry_run and free_fn() < need:
        pool = [f for root in (data / "sources", data / "uploads", out / "ready") if root.exists()
                for f in root.rglob("*") if f.is_file() and str(f.resolve()) not in kept and not protect(f)]
        for f in sorted(pool, key=lambda f: f.stat().st_mtime):
            if free_fn() >= need:
                break
            remove(f)
    if not dry_run and free_fn() < need:
        for when, video in idle:
            if free_fn() >= need:
                break
            if video.id in report.videos or db.get(Video, video.id) is None:
                continue
            log.warning("Disque presque plein : suppression anticipée de %s", video.id)
            drop_video(video)
    if report.videos or report.files:
        log.info("Purge%s : %d vidéo(s), %d fichier(s), %.1f Mo libérés", " (simulation)" if dry_run else "",
                 len(report.videos), report.files, report.freed_bytes / 1e6)
    return report


import threading

_PURGE_LOCK = threading.Lock()


class PurgeScheduler:
    """Lance la purge au plus une fois par `retention.check_every_minutes` (appelé depuis la boucle du worker)."""

    def __init__(self, s: Settings | None = None):
        self.s = s or get_settings()
        self.last = 0.0

    def maybe_run(self, db: Session) -> PurgeReport | None:
        every = float(self.s.get("retention.check_every_minutes", 60)) * 60
        low_disk = False
        try:
            low_disk = free_bytes(self.s) < min_free_bytes(self.s)
        except OSError:
            pass
        if not low_disk and time.monotonic() - self.last < every and self.last:
            return None
        if not _PURGE_LOCK.acquire(blocking=False):     # une purge est déjà en cours
            return None
        self.last = time.monotonic()
        try:
            return purge(db, self.s)
        except Exception:  # pragma: no cover - la purge ne doit jamais bloquer le traitement
            log.exception("Purge automatique : erreur")
            db.rollback()
            return None
        finally:
            _PURGE_LOCK.release()


def start_purge_thread(s: Settings | None = None, stop: threading.Event | None = None,
                       every_s: float = 60) -> threading.Thread:
    """Purge dans son propre fil : elle tourne aussi PENDANT un long téléchargement ou une analyse."""
    from app.core.db import get_engine

    s = s or get_settings()
    stop = stop or threading.Event()
    sched = PurgeScheduler(s)

    def loop() -> None:
        while not stop.is_set():
            try:
                with Session(get_engine(), expire_on_commit=False) as db:
                    sched.maybe_run(db)
            except Exception:  # pragma: no cover
                log.exception("Fil de purge : erreur")
            stop.wait(every_s)

    t = threading.Thread(target=loop, name="gcf-purge", daemon=True)
    t.start()
    return t


def startup_disk_rescue(s: Settings | None = None) -> int:
    """Au démarrage, AVANT d'ouvrir la base : si le disque est plein, SQLite ne peut même pas s'ouvrir et
    le serveur plante en boucle. On libère de la place sans toucher à la base, en effaçant d'abord ce qui
    se recrée tout seul : son extrait, morceaux temporaires, caches de téléchargement, journaux.
    En dernier recours seulement, les dossiers des vidéos les plus anciennes. Renvoie les octets libérés."""
    s = s or get_settings()
    data, out = s.data_dir, s.output_dir
    try:
        need = min_free_bytes(s)
        if free_bytes(s) >= need:
            return 0
    except OSError:
        return 0
    freed = 0

    def rm(p: Path) -> None:
        nonlocal freed
        try:
            size = _size(p)
            shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
            freed += size
        except OSError:
            pass

    def enough() -> bool:
        return free_bytes(s) >= need

    regenerable = [*data.glob("videos/*/audio_16k.wav"), *data.glob("videos/*/audio_whisper_16k.wav"),
                   *data.glob("videos/*/assemble"), *data.glob("sources/**/*.part"), *data.glob("sources/**/*.ytdl")]
    caches = [f for root in (data / "sources", out / "ready", data / "uploads") if root.exists()
              for f in root.rglob("*") if f.is_file()]
    caches.sort(key=lambda f: f.stat().st_mtime)
    for p in [*regenerable, *caches]:
        if enough():
            break
        rm(p)
    logs = data / "logs"
    if not enough() and logs.exists():
        for f in logs.glob("*"):
            rm(f)
    if not enough():                       # dernier recours : vidéos les plus anciennes (fiches nettoyées ensuite)
        dirs = [d for d in (data / "videos").glob("*") if d.is_dir()] if (data / "videos").exists() else []
        for d in sorted(dirs, key=lambda d: d.stat().st_mtime):
            if free_bytes(s) >= 200e6:     # 200 Mo suffisent pour redémarrer ; la purge normale fera le reste
                break
            rm(d)
            rm(out / d.name)
    if freed:
        log.warning("Disque plein au démarrage : %.0f Mo libérés avant d'ouvrir la base", freed / 1e6)
    return freed
