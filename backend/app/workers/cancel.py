"""Annulation d'un traitement en cours (import, analyse, rendu) d'une vidéo.

Le worker traite une tâche à la fois : arrêter les processus enfants (FFmpeg, téléchargement) suffit
à interrompre la tâche en cours ; le drapeau empêche ensuite toute relance automatique."""
from __future__ import annotations

import os
import signal
import threading

_lock = threading.Lock()
_cancelled: set[str] = set()


class JobCancelled(Exception):
    pass


def request(video_id: str) -> None:
    with _lock:
        _cancelled.add(video_id)


def clear(video_id: str) -> None:
    with _lock:
        _cancelled.discard(video_id)


def is_cancelled(video_id: str | None) -> bool:
    with _lock:
        return bool(video_id) and video_id in _cancelled


def check(video_id: str | None) -> None:
    if is_cancelled(video_id):
        raise JobCancelled("Traitement annulé")


def _children(pid: int) -> list[int]:
    out = []
    for entry in os.listdir("/proc") if os.path.isdir("/proc") else []:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat") as f:
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        if ppid == pid:
            out.append(int(entry))
    return out


def kill_children() -> int:
    """Tue les processus lancés par le serveur (FFmpeg, yt-dlp…), petits-enfants compris."""
    todo, killed = _children(os.getpid()), 0
    while todo:
        pid = todo.pop()
        todo.extend(_children(pid))
        try:
            os.kill(pid, signal.SIGKILL)
            killed += 1
        except OSError:
            pass
    return killed
