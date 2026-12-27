import { useCallback, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { AlertTriangle, CheckCircle2, Loader2, Lock, MapPin, Save, Trash2 } from "lucide-react";
import AnnotatedImage from "@/components/roadwatch/AnnotatedImage";
import { SEVERITY_COLORS } from "@/components/roadwatch/DetectionImage";
import { useAuth } from "@/lib/AuthContext";
import { liveSession } from "@/lib/analysisSession";
import { formatCoords, lookupArea } from "@/lib/geo";
import { mergeDetections, reviewSummary } from "@/lib/liveDetection";
import { damageLabel } from "@/lib/roadwatch";
import { analyzeRoadImage, saveAnalysisReport } from "@/services/api";

/**
 * Photos collected by the live camera, for the person to check. Each photo first gets the same full analysis as an
 * uploaded one (POST /predict). Only ticked photos, with their ticked defects, are saved, through the same function
 * as the result page (saveAnalysisReport). The server calculates the score from what is saved.
 */
export default function LiveReview({ initialItems, onClose }) {
  const { isAuthenticated, isLoadingAuth } = useAuth();
  const [items, setItems] = useState(initialItems);
  const [isPublic, setIsPublic] = useState(false);
  const [saving, setSaving] = useState(false);
  const itemsRef = useRef(items);
  const headingRef = useRef(null);
  const places = useRef(new Map());         // one address lookup per 50 m stretch

  const update = useCallback((id, changes) => {
    itemsRef.current = itemsRef.current.map((i) => (i.id === id ? { ...i, ...changes } : i));
    if (liveSession.items) liveSession.items = itemsRef.current;    // survives signing in
    setItems(itemsRef.current);
  }, []);

  useEffect(() => { headingRef.current?.focus(); }, []);

  // Full analysis, one photo after another.
  useEffect(() => {
    const controller = new AbortController();
    (async () => {
      for (const { id } of itemsRef.current) {
        const item = itemsRef.current.find((i) => i.id === id);
        if (!item || item.review) continue;
        let full = null;
        try {
          full = await analyzeRoadImage(item.file, { signal: controller.signal, original: true });
        } catch (e) {
          if (controller.signal.aborted) return;
          update(id, { checkError: e?.message || "The full analysis is not available." });
        }
        if (controller.signal.aborted) return;
        update(id, { review: mergeDetections(item.detections, full?.detections || []) });
      }
    })();
    return () => controller.abort();
  }, [update]);

  const chosen = items.filter((i) => i.selected && i.status !== "saved" && (i.review || []).some((d) => d.include));
  const waiting = items.some((i) => i.selected && !i.review);
  const savedCount = items.filter((i) => i.status === "saved").length;
  const left = items.length - savedCount;

  const saveAll = async () => {
    if (saving) return;
    setSaving(true);
    for (const item of chosen) {
      update(item.id, { status: "saving", error: null });
      try {
        const { position, stretch } = item;
        if (position && !places.current.has(stretch)) {
          places.current.set(stretch, await lookupArea(position.lat, position.lng).catch(() => null)); // optional
        }
        const place = position ? places.current.get(stretch) : null;
        const detections = item.review.filter((d) => d.include);
        const { report } = await saveAnalysisReport({
          reportId: item.id,                // the same id on a retry, so nothing is saved twice
          file: item.file,
          analysis: { detections, summary: reviewSummary(detections, damageLabel) },
          location: position ? { ...position, source: "browser_gps" } : null,
          placeName: [place?.area, place?.city].filter(Boolean).join(", "),
          details: place ? { ...place, roadSource: place.road ? "address_lookup" : "" } : null,
          isPublic,
          captureTime: item.time,
        });
        update(item.id, { status: "saved", report });
      } catch (e) {
        update(item.id, { status: "failed", error: e?.message || "The report could not be saved." });
        if (e?.status === 401 || e?.kind === "network" || e?.kind === "auth") break;   // the others would fail too
      }
    }
    setSaving(false);
  };

  const remove = (id) => {
    itemsRef.current = itemsRef.current.filter((i) => i.id !== id);
    if (liveSession.items) liveSession.items = itemsRef.current;
    setItems(itemsRef.current);
    if (!itemsRef.current.length) onClose();
  };

  const close = () => {
    if (left > 0 && !window.confirm(`${left} ${left === 1 ? "photo has" : "photos have"} not been saved and will be deleted. Continue?`)) return;
    onClose();
  };

  return (
    <section aria-labelledby="review-heading" className="mt-10">
      <h2 id="review-heading" ref={headingRef} tabIndex={-1} className="card-title outline-none">
        Review before saving
      </h2>
      <p className="mt-1 max-w-2xl text-sm text-muted-foreground">
        Untick anything that is not road damage. One clear photo per 50 m of road is ticked for you.
      </p>

      <ul className="mt-6 grid gap-6 md:grid-cols-2">
        {items.map((item, index) => (
          <ReviewCard
            key={item.id}
            item={item}
            number={index + 1}
            locked={saving || item.status === "saved"}
            onChange={(changes) => update(item.id, changes)}
            onRemove={() => remove(item.id)}
          />
        ))}
      </ul>

      <div className="mt-6 rw-card rounded-[28px] p-5 sm:p-6">
        {!isAuthenticated && !isLoadingAuth ? (
          <div className="flex items-start gap-3">
            <Lock className="mt-0.5 h-5 w-5 shrink-0 text-muted-foreground" aria-hidden="true" />
            <div>
              <h3 className="text-base font-semibold">Sign in to save</h3>
              <p className="mt-1 text-sm text-muted-foreground">Your photos stay here while you sign in. Do not close or reload the page.</p>
              <Link
                to="/login"
                state={{ from: "/camera" }}
                className="mt-4 inline-flex items-center rounded-full bg-primary px-5 py-2.5 text-sm font-semibold text-primary-foreground transition hover:scale-[1.02]"
              >
                Sign in
              </Link>
            </div>
          </div>
        ) : left > 0 ? (
          <label className="flex cursor-pointer items-start gap-3 text-sm">
            <input
              type="checkbox"
              checked={isPublic}
              disabled={saving}
              onChange={(e) => setIsPublic(e.target.checked)}
              className="mt-1 h-4 w-4 accent-[hsl(var(--primary))]"
            />
            <span>
              <span className="font-semibold">Share publicly</span>
              <span className="block text-muted-foreground">
                Off by default. When on, anyone can see these reports, including the photo and exact position.
              </span>
            </span>
          </label>
        ) : null}

        <p role="status" className="mt-4 text-sm text-muted-foreground">
          {savedCount > 0 ? `${savedCount} ${savedCount === 1 ? "report" : "reports"} saved to Road History. ` : ""}
          {waiting ? "Checking the photos…" : ""}
        </p>
        <div className="mt-4 flex flex-wrap gap-3">
          {isAuthenticated && left > 0 ? (
            <button
              type="button"
              onClick={saveAll}
              disabled={saving || waiting || !chosen.length}
              className="inline-flex items-center justify-center gap-2 rounded-full bg-primary px-6 py-3 text-sm font-semibold text-primary-foreground transition hover:scale-[1.02] disabled:opacity-50"
            >
              {saving ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : <Save className="h-4 w-4" aria-hidden="true" />}
              {saving ? "Saving…" : `Confirm and save ${chosen.length} ${chosen.length === 1 ? "report" : "reports"}`}
            </button>
          ) : null}
          <button
            type="button"
            onClick={close}
            disabled={saving}
            className="inline-flex items-center justify-center gap-2 rounded-full border border-primary/30 px-6 py-3 text-sm font-semibold text-primary transition hover:bg-primary/10 disabled:opacity-50"
          >
            {left > 0 ? "Discard the rest and go back" : "Back to the camera"}
          </button>
        </div>
      </div>
    </section>
  );
}

function ReviewCard({ item, number, locked, onChange, onRemove }) {
  const detections = item.review || item.detections.map((d, i) => ({ ...d, id: `live-${i}`, include: true }));
  const saved = item.status === "saved";
  const toggle = (id) => onChange({ review: item.review.map((d) => (d.id === id ? { ...d, include: !d.include } : d)) });
  return (
    <li className="rw-card rounded-[28px] p-5 sm:p-6">
      <div className="mb-4 flex items-center justify-between gap-3">
        <label className="flex cursor-pointer items-center gap-3 text-sm font-semibold">
          <input
            type="checkbox"
            checked={item.selected}
            disabled={locked}
            onChange={(e) => onChange({ selected: e.target.checked })}
            className="h-4 w-4 accent-[hsl(var(--primary))]"
          />
          Save photo {number}
        </label>
        {!locked ? (
          <button type="button" onClick={onRemove} aria-label={`Delete photo ${number}`} className="rounded-full p-2 text-muted-foreground transition hover:bg-destructive/10 hover:text-destructive">
            <Trash2 className="h-4 w-4" aria-hidden="true" />
          </button>
        ) : null}
      </div>

      <AnnotatedImage src={item.url} detections={detections.filter((d) => d.include)} showTable={false} maskHint={false} />

      <ul className="mt-4 space-y-2" aria-label={`Defects in photo ${number}`}>
        {detections.map((d) => (
          <li key={d.id}>
            <label className="flex cursor-pointer flex-wrap items-center gap-x-3 gap-y-1 text-sm">
              <input
                type="checkbox"
                checked={d.include}
                disabled={locked || !item.review}
                onChange={() => toggle(d.id)}
                className="h-4 w-4 accent-[hsl(var(--primary))]"
              />
              <span className="h-2.5 w-2.5 rounded-full" style={{ background: SEVERITY_COLORS[d.severity] || "#f97316" }} aria-hidden="true" />
              <span className="font-semibold">{damageLabel(d.type, d.label)}</span>
              <span className="tabular-nums text-muted-foreground">{Math.round((d.confidence ?? 0) * 100)}%</span>
              {d.liveOnly ? <span className="text-xs text-muted-foreground">Seen live, not in the full analysis. Please check.</span> : null}
            </label>
          </li>
        ))}
      </ul>

      <p className="mt-4 flex items-center gap-1.5 text-sm text-muted-foreground">
        <MapPin className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        {item.position
          ? `${formatCoords(item.position.lat, item.position.lng)}${item.position.accuracy == null ? "" : ` (±${Math.round(item.position.accuracy)} m)`}`
          : "No location"}
        {" · "}{new Date(item.time).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}
      </p>
      {item.note && !saved ? <p className="mt-1 text-sm text-muted-foreground">{item.note}</p> : null}
      {!item.review ? (
        <p className="mt-2 flex items-center gap-2 text-sm text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> Checking this photo…
        </p>
      ) : null}
      {item.checkError && !saved ? <p className="mt-2 text-sm text-muted-foreground">Only the live boxes are shown: {item.checkError}</p> : null}
      {item.status === "failed" ? (
        <p role="alert" className="mt-3 flex items-start gap-2 rounded-[14px] bg-destructive/10 px-4 py-3 text-sm text-destructive">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" /> Not saved: {item.error}
        </p>
      ) : null}
      {saved ? (
        <p className="mt-3 flex flex-wrap items-center gap-2 text-sm">
          <CheckCircle2 className="h-4 w-4 text-primary" aria-hidden="true" />
          Saved{item.report?.qualityScore != null ? ` · RCI ${item.report.qualityScore} (${item.report.qualityCategory})` : ""}
          <Link to={`/reports/${item.id}`} className="font-semibold text-primary underline">Open report</Link>
        </p>
      ) : null}
    </li>
  );
}
