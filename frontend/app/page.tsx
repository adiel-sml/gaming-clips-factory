"use client";
import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { fmtTime } from "@/components/controls";
import { Alert, CategoryTag, Empty, ScoreRing, StatCard, StatusPill } from "@/components/ui";
import { usePoll } from "@/hooks/usePoll";
import { useToast } from "@/components/Toast";
import { api, Stats, SystemInfo, Video } from "@/lib/api";

const ACTIVE = ["downloading", "queued", "analyzing"];

export default function Dashboard() {
  const stats = usePoll<Stats>(api.stats, () => true, 6000);
  const videos = usePoll<Video[]>(api.videos, useCallback((d?: Video[]) => !!d?.some((v) => ACTIVE.includes(v.status)), []), 3000);
  const s = stats.data;
  const list = videos.data ?? [];
  const [system, setSystem] = useState<SystemInfo>();
  useEffect(() => { api.system().then(setSystem).catch(() => {}); }, []);
  const storage = system?.storage;
  const toast = useToast();
  const [purging, setPurging] = useState(false);
  const usedPct = storage && storage.total_gb ? Math.round(100 * (1 - storage.free_gb / storage.total_gb)) : 0;
  const purge = async (mode: "auto" | "all") => {
    if (mode === "all" && !confirm("Supprimer toutes les vidéos et tous les clips du serveur (sauf ceux en cours de traitement) ? Enregistrez d'abord sur votre téléphone les clips à garder.")) return;
    setPurging(true);
    try {
      const r = await api.purge(mode);
      setSystem((sys) => (sys ? { ...sys, storage: r.storage } : sys));
      toast(r.freed_mb ? `${r.freed_mb >= 1000 ? (r.freed_mb / 1000).toFixed(1) + " Go" : r.freed_mb + " Mo"} libérés (${r.videos.length} vidéo(s))` : "Rien à supprimer pour l'instant", "ok");
      videos.reload();
    } catch (e) {
      toast(e instanceof Error ? e.message : String(e), "err");
    } finally {
      setPurging(false);
    }
  };

  return (
    <div className="stack-lg">
      <section className="card card-lg hero stack">
        <span className="eyebrow">GamingClips Factory</span>
        <h1>Tes meilleurs moments,<br />prêts pour TikTok.</h1>
        <p className="text-2 small" style={{ maxWidth: 460 }}>Un lien ou un fichier → les moments forts, recadrés en vertical, sous-titrés, avec hook et hashtags.</p>
        <div className="row" style={{ position: "relative", zIndex: 1 }}>
          <Link href="/import" className="btn btn-primary btn-lg">✨ Nouvelle vidéo</Link>
          <Link href="/clips" className="btn btn-lg">Mes clips</Link>
        </div>
      </section>

      <Alert>{stats.error && `Serveur injoignable : ${stats.error}`}</Alert>
      {storage?.persistent === false && (
        <Alert kind="error">
          <strong>Stockage non permanent :</strong> vidéos et clips sont effacés à chaque redéploiement du serveur.
          Sur Railway : clic droit sur le service (ou bouton +) → <em>Volume</em> → point de montage <code>/data</code>,
          avec les variables GCF_DATA_DIR=/data/data et GCF_OUTPUT_DIR=/data/output.
        </Alert>
      )}
      {storage && (
        <section className="card stack-sm">
          <div className="row-nowrap spread">
            <strong>💾 Espace du serveur</strong>
            <span className="small mono text-2">{storage.free_gb} Go libres / {storage.total_gb} Go</span>
          </div>
          <div style={{ height: 8, borderRadius: 99, background: "var(--panel-2)", overflow: "hidden" }}>
            <div style={{ width: `${usedPct}%`, height: "100%", background: usedPct > 85 ? "var(--bad)" : usedPct > 70 ? "var(--warn)" : "var(--accent)" }} />
          </div>
          {storage.breakdown_gb && (() => {
            const b = storage.breakdown_gb;
            const known = b.videos + b.clips + b.cache + b.database + b.logs;
            const used = storage.total_gb - storage.free_gb;
            const system = Math.min(b.system ?? 0, Math.max(0, used - known));
            const other = Math.max(0, used - known - system);
            return (
              <div className="meta-row">
                <span className="tag mono">🎞 Vidéos {b.videos} Go</span>
                <span className="tag mono">✂️ Clips {b.clips} Go</span>
                <span className="tag mono">📦 Cache {b.cache} Go</span>
                {system > 0.05 && <span className="tag mono" title="Place réservée par le système de fichiers du volume (environ 5 %). Elle ne peut pas être libérée, c'est normal.">🔒 Réservé système {system.toFixed(2)} Go</span>}
                {other > 0.1 && <span className="tag mono" title="Structure du disque, ou fichiers en cours d'écriture">❓ Autre {other.toFixed(2)} Go</span>}
              </div>
            );
          })()}
          {usedPct > 85 && <p className="small" style={{ color: "var(--bad)" }}>Disque presque plein : les imports risquent d&apos;échouer. Libérez de l&apos;espace.</p>}
          <p className="small muted">Les vidéos et clips sont supprimés automatiquement {system?.retention?.hours ?? 1} h après la dernière activité (ou plus tôt si le disque se remplit) : enregistrez vos clips sur votre téléphone.</p>
          <div className="row">
            <button className="btn btn-sm" disabled={purging} onClick={() => purge("auto")}>{purging ? "Nettoyage…" : "🧹 Libérer de l'espace"}</button>
            <button className="btn btn-sm btn-danger" disabled={purging} onClick={() => purge("all")}>🗑 Tout vider</button>
          </div>
        </section>
      )}

      <div className="grid grid-stats">
        <StatCard label="Vidéos" value={s?.videos ?? "–"} />
        <StatCard label="Clips créés" value={s?.clips_total ?? "–"} />
        <StatCard label="À vérifier" value={s?.clips_needs_review ?? "–"} tone={s?.clips_needs_review ? "warn" : undefined} />
        <StatCard label="Validés / exportés" value={s?.clips_validated ?? "–"} tone="good" />
      </div>

      <section>
        <div className="section-title"><h2>Vidéos récentes</h2></div>
        {!videos.data ? (
          <div className="stack-sm">{[0, 1].map((i) => <div key={i} className="skeleton" style={{ height: 76 }} />)}</div>
        ) : list.length === 0 ? (
          <Empty emoji="🎬" title="Aucune vidéo pour l'instant">
            <p className="muted small">Importe ton premier stream pour générer des clips.</p>
            <Link href="/import" className="btn btn-primary">Importer une vidéo</Link>
          </Empty>
        ) : (
          <div className="stack-sm">
            {list.slice(0, 8).map((v) => {
              const p = v.stats?.progress;
              return (
                <Link key={v.id} href={`/videos/${v.id}`} className="card card-link stack-sm">
                  <div className="row-nowrap spread">
                    <strong className="clamp-1 grow">{v.title ?? v.id}</strong>
                    <StatusPill status={v.status} />
                  </div>
                  <div className="meta-row tiny muted">
                    {v.duration ? <span className="mono">⏱ {fmtTime(v.duration)}</span> : null}
                    <span>· {v.highlight_count ?? 0} moments</span>
                    <span>· {v.clip_count ?? 0} clips</span>
                    {v.game && <span>· 🎮 {v.game.toUpperCase()}</span>}
                  </div>
                  {ACTIVE.includes(v.status) && (
                    <div className={`bar ${p?.pct == null ? "indeterminate" : ""}`}><span style={{ width: `${p?.pct ?? 30}%` }} /></div>
                  )}
                  {v.status === "failed" && v.error && <p className="tiny" style={{ color: "var(--bad)" }}>{v.error.slice(0, 140)}</p>}
                </Link>
              );
            })}
          </div>
        )}
      </section>

      {!!s?.best_highlights.length && (
        <section>
          <div className="section-title"><h2>🔥 Meilleurs moments</h2></div>
          <div className="stack-sm">
            {s.best_highlights.map((h) => (
              <Link key={h.id} href={`/videos/${h.video_id}`} className="card card-link row-nowrap">
                <ScoreRing score={h.score} size="sm" />
                <div className="grow stack-sm" style={{ gap: 4 }}>
                  <div className="row"><CategoryTag category={h.category} /><span className="tiny muted mono">{(h.source_offset ? h.source_start_ts : h.start_ts)?.slice(0, 8)} · {Math.round(h.duration)} s</span></div>
                  <p className="small text-2 clamp-1">{h.transcript || h.reason}</p>
                </div>
              </Link>
            ))}
          </div>
        </section>
      )}

      {!!s?.errors.length && (
        <details className="card adv">
          <summary>⚠️ {s.errors.length} erreur(s) récente(s)</summary>
          <ul className="stack-sm small" style={{ margin: "12px 0 0", paddingLeft: 18 }}>
            {s.errors.map((e, i) => (
              <li key={i}><strong>{e.title ?? e.type ?? e.video_id ?? e.job_id}</strong> — <span className="muted">{e.error}</span></li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}
