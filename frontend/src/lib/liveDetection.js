// Rules behind the live camera page: which frames are kept for review, where each one was taken,
// which are ticked by default, and how the live boxes are combined with the full analysis.
// No imports and no browser objects, so it runs under Node: node --test src/lib/liveDetection.test.mjs

export const STRETCH_METERS = 50;        // same distance the server uses to group reports into one road patch
export const GOOD_ACCURACY_METERS = 25;  // worse GPS than this could put a report on the wrong road
export const MAX_FINDINGS = 30;          // photos kept in memory until they are reviewed
const MAX_FIX_AGE_MS = 10000;

const boxOf = (d) => d.box || null;      // { x, y, w, h } as fractions, top-left (see normalizeDetection)

export function overlap(a, b) {
  if (!a || !b) return { iou: 0, inside: 0 };
  const w = Math.min(a.x + a.w, b.x + b.w) - Math.max(a.x, b.x);
  const h = Math.min(a.y + a.h, b.y + b.h) - Math.max(a.y, b.y);
  if (w <= 0 || h <= 0) return { iou: 0, inside: 0 };
  const inter = w * h;
  const areaA = a.w * a.h, areaB = b.w * b.h;
  return { iou: inter / (areaA + areaB - inter), inside: inter / Math.min(areaA, areaB) };
}

/** How well a frame shows its defects: sure, large, and not cut off by the edge of the picture. */
export function frameQuality(detections) {
  return detections.reduce((sum, d) => {
    const b = boxOf(d);
    if (!b) return sum;
    const cut = b.x < 0.01 || b.y < 0.01 || b.x + b.w > 0.99 || b.y + b.h > 0.99;
    return sum + (d.confidence ?? 0) * Math.sqrt(b.w * b.h) * (cut ? 0.5 : 1);
  }, 0);
}

/* ───────────────────────────── Frames to keep ──────────────────────────── */

export function createCollector({ max = MAX_FINDINGS } = {}) {
  let findings = [];
  const seen = new Set();                // track ids that already have a photo
  let connection = 0;                    // track numbers start again after a reconnect

  return {
    get findings() { return findings; },
    get full() { return findings.length >= max; },
    newConnection() { connection += 1; },
    clear() { findings = []; seen.clear(); },

    /**
     * One live result. Returns null (nothing to keep) or { finding, isNew }: the caller then stores this
     * frame's picture on `finding`. A defect that stays in view keeps one finding, with its best frame.
     */
    add(detections, { time, id }) {
      const sure = detections.filter((d) => d.confirmed && d.trackId != null && boxOf(d));
      if (!sure.length) return null;
      const keys = sure.map((d) => `${connection}:${d.trackId}`);
      const quality = frameQuality(sure);

      const known = findings.find((f) => f.tracks.every((k) => keys.includes(k)));
      if (known) {
        const more = keys.some((k) => !known.tracks.includes(k) && !seen.has(k));
        if (!more && quality < known.quality * 1.1) return null;
        Object.assign(known, { tracks: [...new Set([...known.tracks, ...keys])], detections: sure, quality, time });
        keys.forEach((k) => seen.add(k));
        return { finding: known, isNew: false };
      }
      if (keys.every((k) => seen.has(k)) || findings.length >= max) return null;
      const finding = { id, tracks: keys, detections: sure, quality, time };
      keys.forEach((k) => seen.add(k));
      findings = [...findings, finding];
      return { finding, isNew: true };
    },
  };
}

/* ───────────────────────────── Location ────────────────────────────────── */

export function distanceMeters(a, b) {
  const rad = Math.PI / 180;
  const dLat = (b.lat - a.lat) * rad, dLng = (b.lng - a.lng) * rad;
  const s = Math.sin(dLat / 2) ** 2 + Math.cos(a.lat * rad) * Math.cos(b.lat * rad) * Math.sin(dLng / 2) ** 2;
  return 2 * 6371000 * Math.asin(Math.sqrt(s));
}

/** Position at the moment a frame was taken, between the GPS fixes before and after it. Null when none is recent. */
export function positionAt(fixes, time) {
  let before = null, after = null;
  for (const f of fixes) {
    if (f.time <= time) before = f;
    else { after = f; break; }
  }
  const recent = (f) => f && Math.abs(f.time - time) <= MAX_FIX_AGE_MS;
  if (recent(before) && recent(after)) {
    const k = (time - before.time) / (after.time - before.time || 1);
    return {
      lat: before.lat + (after.lat - before.lat) * k,
      lng: before.lng + (after.lng - before.lng) * k,
      accuracy: before.accuracy == null || after.accuracy == null ? null
        : before.accuracy + (after.accuracy - before.accuracy) * k,
    };
  }
  const f = recent(before) ? before : recent(after) ? after : null;
  return f ? { lat: f.lat, lng: f.lng, accuracy: f.accuracy ?? null } : null;
}

/**
 * Adds position, stretch number, `selected` and `note` to each finding. By default one photo per 50 m of road is
 * ticked (the clearest), so one drive does not save the same damaged spot many times. The person can change it.
 */
export function prepareReview(findings, fixes) {
  const stretches = [];
  const items = findings.map((f) => {
    const position = positionAt(fixes, f.time);
    let stretch = position ? stretches.find((s) => distanceMeters(s.position, position) <= STRETCH_METERS) : null;
    if (!stretch) {
      stretch = { number: stretches.length + 1, position: position || { lat: NaN, lng: NaN }, best: null };
      stretches.push(stretch);
    }
    const reliable = Boolean(position) && position.accuracy != null && position.accuracy <= GOOD_ACCURACY_METERS;
    const item = { ...f, position, reliable, stretch: stretch.number };
    if (reliable && (!stretch.best || f.quality > stretch.best.quality)) stretch.best = item;
    return item;
  });
  return items.map((item) => {
    const best = stretches[item.stretch - 1].best === item;
    let note = null;
    if (!item.position) note = "No GPS position, so it will not appear on the map.";
    else if (!item.reliable) {
      note = `GPS is only accurate to ${item.position.accuracy == null ? "an unknown distance" : `±${Math.round(item.position.accuracy)} m`}. Check the place before saving.`;
    } else if (!best) note = `Within ${STRETCH_METERS} m of a clearer photo.`;
    return { ...item, selected: best, note };
  });
}

/* ─────────────────── Live boxes + full analysis (with outlines) ─────────── */

/**
 * The full analysis gives outlines and drops boxes for which it finds none. Damage the person saw marked on the live
 * video must not vanish silently, so such boxes are added back, flagged `liveOnly`, for the person to decide.
 * Uncertain ones (under 50 %) start unticked.
 */
export function mergeDetections(live, full) {
  const matched = (d) => full.some((f) => {
    const o = overlap(boxOf(d), boxOf(f));
    return o.iou >= 0.3 || o.inside >= 0.6;
  });
  return [
    ...full.map((d) => ({ ...d, liveOnly: false, include: true })),
    ...live.filter((d) => !matched(d)).map((d) => ({ ...d, liveOnly: true, include: (d.confidence ?? 0) >= 0.5 })),
  ].map((d, i) => ({ ...d, id: `review-${i}` }));
}

export function reviewSummary(detections, label) {
  const n = detections.length;
  const parts = detections.map((d) => `${label(d.type)} ${Math.round((d.confidence ?? 0) * 100)}%`);
  return `Live camera inspection: ${n} ${n === 1 ? "defect" : "defects"} confirmed by the reporter (${parts.join(", ")}).`;
}
