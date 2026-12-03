from __future__ import annotations

from typing import Literal, Optional, Union

from pydantic import BaseModel, Field


class VideoOptions(BaseModel):
    profile: Optional[str] = Field(None, description="Type de contenu : stream | sport | talk (config/profiles.yaml)")
    max_video_duration: Optional[float] = Field(None, description="N'analyser que les N premières secondes")
    clips_per_video: Optional[int] = Field(None, ge=1, le=50)
    min_clip_duration: Optional[float] = Field(None, ge=5, le=180)
    max_clip_duration: Optional[float] = Field(None, ge=5, le=180)
    target_clip_duration: Optional[float] = Field(None, ge=5, le=180, description="Durée visée (ex. 60 = 1 min)")
    speed: Optional[Union[float, Literal["auto"]]] = Field(
        None, description="Accélération des clips : 1, 1.5, 2 ou « auto » (accélère seulement les longues séquences)")
    language: Optional[str] = None
    subtitle_style: Optional[str] = None
    aggressiveness: Optional[Literal["conservative", "normal", "aggressive"]] = None
    layout: Optional[str] = None


class VideoCreate(BaseModel):
    source: str = Field(..., description="URL (YouTube…) ou chemin d'un fichier présent sur le serveur")
    rights_confirmed: bool = Field(False, description="Je confirme avoir le droit d'utiliser cette vidéo")
    rights_note: Optional[str] = None
    title: Optional[str] = None
    start: Optional[str] = Field(None, description="Début de l'extrait à importer : « 6:00:00 », « 6h », « 21600 »… (vide = début)")
    end: Optional[str] = Field(None, description="Fin de l'extrait : « 7:00:00 », « 7h »… (vide = fin de la vidéo)")
    options: VideoOptions = Field(default_factory=VideoOptions)
    auto: Literal["none", "analyze", "pipeline"] = "analyze"


class ProbeRequest(BaseModel):
    source: str


class AnalyzeRequest(BaseModel):
    force: bool = False


class GenerateRequest(BaseModel):
    variants: Optional[list[str]] = None


class ClipPatch(BaseModel):
    start: Optional[float] = None
    end: Optional[float] = None
    layout: Optional[str] = None
    crop: Optional[dict] = Field(None, description="ex. {\"x\": 0.4} ou {\"webcam_region\": [x,y,w,h]}")
    subtitle_style: Optional[str] = None
    speed: Optional[float] = Field(None, ge=1, le=2, description="Accélération de ce clip (1 = normal, 2 = ×2)")
    hook_text: Optional[str] = None
    hook_duration: Optional[float] = None
    title: Optional[str] = None
    hashtags: Optional[list[str]] = None
    status: Optional[Literal["approved", "rejected", "ready", "needs_review"]] = None
    performance: Optional[dict] = Field(None, description="Statistiques de publication (vues, likes…)")


class ExportRequest(BaseModel):
    force: bool = False
