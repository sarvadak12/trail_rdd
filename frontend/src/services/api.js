import { getToken } from "@/lib/authStore";
import { normalizeDamageKey } from "@/lib/roadwatch";

/**
 * RoadWatch API service — everything goes to the Python backend at VITE_API_BASE_URL
 * (default http://localhost:8000):
 *
 *   POST /predict            YOLO analysis + quality score
 *   WS   /ws/detect          live camera boxes (lib/liveSocket.js)
 *   /api/auth/...            register, login, current user
 *   /api/reports             saved reports (PostgreSQL, through the backend)
 *   /api/detections          detected defects
 *   /api/road-areas          road patches (reports within 75 m) and their history
 *   /uploads/...             stored photos
 */

/* ─────────────────────────── Python backend helpers ────────────────────── */

// The mobile app (and anyone testing) can point to another server from /server; it is kept in localStorage.
export const SERVER_KEY = "roadwatch_server";
function savedServer() {
  try { return (window.localStorage.getItem(SERVER_KEY) || "").trim(); } catch { return ""; }
}
// No URL set: use the same computer that served this page, port 8000. On the laptop that is
// localhost; on a phone opening http://<laptop-ip>:5173 it is the laptop's Wi-Fi address.
function sameHostBackend() {
  try {
    const { protocol, hostname } = window.location;
    if (hostname && /^https?:$/.test(protocol)) return `${protocol}//${hostname}:8000`;
  } catch { /* not in a browser */ }
  return "http://127.0.0.1:8000";
}
export const DEFAULT_API_BASE = String(import.meta.env.VITE_API_BASE_URL ?? "").trim() || sameHostBackend();
const RAW_BASE = savedServer() || DEFAULT_API_BASE;
export const API_BASE_URL = RAW_BASE.replace(/\/+$/, "");
export const API_CONFIGURED = Boolean(API_BASE_URL);

export class ApiError extends Error {
  constructor(message, info = {}) {
    super(message);
    this.name = "ApiError";
    this.kind = info.kind || "http";
    this.status = info.status ?? null;
    this.path = info.path || "";
    // Machine-readable reason from the backend (e.g. "otp_incorrect", "email_not_verified") and its extra fields
    // (attempts_left, retry_after, existing_report_id …).
    this.code = info.code || null;
    this.data = info.data || null;
  }
}

/** Random id this browser keeps, so visitors can vote once per report without an account. */
function deviceId() {
  try {
    let id = window.localStorage.getItem("roadwatch_device");
    if (!id) {
      id = (window.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}${Math.random().toString(36).slice(2)}`);
      window.localStorage.setItem("roadwatch_device", id);
    }
    return id;
  } catch {
    return null;
  }
}

async function backendRequest(path, { method = "POST", formData, json, signal, query } = {}) {
  if (!API_CONFIGURED) {
    throw new ApiError(
      "The RoadWatch backend is not connected. Set VITE_API_BASE_URL in your .env.local.",
      { kind: "unconfigured", path }
    );
  }
  const headers = { Accept: "application/json" };
  const token = getToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;
  const device = deviceId();
  if (device) headers["X-RoadWatch-Device"] = device;
  let body = formData;
  if (json !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(json);
  }
  let url = `${API_BASE_URL}${path}`;
  if (query) {
    const params = new URLSearchParams();
    Object.entries(query).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== "" && v !== false) params.set(k, v === true ? "1" : String(v));
    });
    const qs = params.toString();
    if (qs) url += `?${qs}`;
  }
  let response;
  try {
    response = await fetch(url, { method, headers, body, signal });
  } catch (err) {
    if (err?.name === "AbortError") throw err;
    throw new ApiError("Could not reach the RoadWatch backend. Make sure `python app.py` is running.", { kind: "network", path });
  }
  const text = await response.text().catch(() => "");
  let payload = null;
  try { payload = text ? JSON.parse(text) : null; } catch { payload = text; }
  if (!response.ok) {
    const detail = payload?.detail;
    const msg = payload?.message || payload?.error || (typeof detail === "string" ? detail : null) || `Backend error (${response.status})`;
    throw new ApiError(String(msg), {
      kind: "http",
      status: response.status,
      path,
      code: payload && typeof payload === "object" ? payload.code : null,
      data: payload && typeof payload === "object" ? payload : null,
    });
  }
  return payload;
}

const apiGet = (path, query) => backendRequest(`/api${path}`, { method: "GET", query });

/* ─────────────────────────── Accounts ─────────────────────────────────── */

// Sign-in is two steps. authLogin checks the password and makes the backend email a 6-digit code; it returns
// { otp_required, challenge_id, email (masked), expires_in, resend_in } and never a token. Only
// authVerifyLogin (challenge id + the emailed code) returns { token, user }. The code itself is never stored.
export const authLogin = (email, password) =>
  backendRequest("/api/auth/login", { json: { email, password } });
export const authVerifyLogin = (challengeId, code) =>
  backendRequest("/api/auth/login/verify", { json: { challenge_id: challengeId, code } });
export const authResendLogin = (challengeId) =>
  backendRequest("/api/auth/login/resend", { json: { challenge_id: challengeId } });
export const authLogout = () => backendRequest("/api/auth/logout", { json: {} });

// Registration creates an unverified account and emails a verification code + link (no token).
export const authRegister = (email, password, fullName) =>
  backendRequest("/api/auth/register", { json: { email, password, full_name: fullName } });
export const authVerifyEmail = ({ email, code, token } = {}) =>
  backendRequest("/api/auth/verify-email", { json: token ? { token } : { email, code } });
export const authResendVerification = (email) =>
  backendRequest("/api/auth/verify-email/resend", { json: { email } });
export const authMe = () => apiGet("/auth/me");
export const changePassword = (currentPassword, newPassword) =>
  backendRequest("/api/auth/password", { json: { current_password: currentPassword, new_password: newPassword } });

/* ──────────────────────── Small utilities ──────────────────────────────── */

const num = (v) => {
  if (typeof v === "number") return Number.isFinite(v) ? v : null;
  if (typeof v === "string" && v.trim() !== "") { const p = Number(v); return Number.isFinite(p) ? p : null; }
  return null;
};

// Simple hash for image deduplication (not cryptographic)
async function hashFile(file) {
  // crypto.subtle only exists on secure origins (https / localhost).
  if (!globalThis.crypto?.subtle) return `nohash-${file.size}-${file.lastModified ?? 0}`;
  const buf = await file.arrayBuffer();
  const hashBuf = await crypto.subtle.digest("SHA-256", buf);
  return Array.from(new Uint8Array(hashBuf)).map(b => b.toString(16).padStart(2, "0")).join("").slice(0, 32);
}

// Quality score, category and severity are calculated ONLY by the Python backend
// (backend/scoring.py, RCI-v3). The frontend just displays and stores them, so
// there is a single source of truth.

// Reports saved before v2 used "Better" for the 50–74 band; show it as "Fair".
export function normalizeCategory(value) {
  if (value == null) return null;
  return String(value).trim().toLowerCase() === "better" ? "Fair" : value;
}

/* ─────────────────────── Normalizers ───────────────────────────────────── */

function normalizeReport(row) {
  if (!row) return null;
  const detections = Array.isArray(row.damage_detections) ? row.damage_detections : [];
  const primaryDamage = detections[0]?.damage_type ?? row.damage_type ?? null;
  return {
    id: String(row.id),
    imageUrl: row.image_url ?? null,
    annotatedImageUrl: row.annotated_image_url ?? null,
    damageType: primaryDamage,
    rawDamageType: primaryDamage,
    status: normalizeCategory(row.quality_category) ?? "Unknown",
    qualityScore: num(row.road_quality_score),
    qualityCategory: normalizeCategory(row.quality_category),
    // Free-text summary saved with the report (falls back to nothing for older rows).
    description: row.description ?? null,
    locationSource: row.location_source ?? null,
    isPublic: row.is_public ?? null,
    isOwner: row.is_owner ?? null,
    reporterName: row.profiles?.full_name ?? row.name ?? null,
    address: row.location ?? null,
    city: row.road_areas?.city ?? null,
    votes: {
      confirms: Number(row.votes?.confirms) || 0,
      disputes: Number(row.votes?.disputes) || 0,
      mine: Number(row.votes?.mine) || 0,
    },
    reporterEmail: null,
    location: {
      name: row.road_areas?.road_name ?? row.location ?? null,
      lat: num(row.latitude),
      lng: num(row.longitude),
    },
    // Model confidence only; the quality score has its own field above.
    confidence: num(row.confidence),
    detections: detections.map((d, i) => normalizeDetection(d, i)),
    createdAt: row.created_at ?? null,
    updatedAt: row.updated_at ?? row.created_at ?? null,
    authenticity: row.authenticity_status ?? null,
    raw: row,
  };
}

// A real box has a positive size; [0,0,0,0] is the "no box" placeholder some rows carry.
function toBox(box) {
  let x, y, w, h;
  if (Array.isArray(box) && box.length >= 4) [x, y, w, h] = box.map(Number);
  else if (box && typeof box === "object") [x, y, w, h] = [box.x, box.y, box.w, box.h].map(Number);
  else return null;
  if (![x, y, w, h].every(Number.isFinite) || w <= 0 || h <= 0) return null;
  return { x, y, w, h, unit: "fraction" };
}

export function normalizeDetection(value, index = 0) {
  const source = value && typeof value === "object" ? value : { damage_type: value };
  const rawLabel = source.damage_type ?? source.class_name ?? source.label ?? null;
  const box = source.bbox ?? source.box ?? null;
  return {
    id: source.id || `detection-${index}`,
    type: rawLabel,
    label: rawLabel,
    confidence: num(source.confidence ?? null),
    severity: source.severity ?? null,
    box: toBox(box),
    polygon: toPolygon(source.polygon),
    raw: source,
  };
}

/** Segmentation outline as normalised [[x, y], ...] (0..1), or null. */
function toPolygon(value) {
  if (!Array.isArray(value) || value.length < 3) return null;
  const points = value
    .map((p) => (Array.isArray(p) && p.length >= 2 ? [Number(p[0]), Number(p[1])] : null))
    .filter((p) => p && Number.isFinite(p[0]) && Number.isFinite(p[1]));
  return points.length >= 3 ? points : null;
}

/**
 * The backend returns boxes as normalised [x_centre, y_centre, w, h].
 * The rest of the app (DetectionImage, damage_detections.bbox) uses
 * normalised [x_left, y_top, w, h], so convert once, here.
 */
function centreBoxToTopLeft(box) {
  if (!Array.isArray(box) || box.length < 4) return null;
  const [xc, yc, w, h] = box.map(Number);
  if (![xc, yc, w, h].every(Number.isFinite)) return null;
  return [xc - w / 2, yc - h / 2, w, h];
}

export function normalizeAnalysis(payload) {
  const body = payload ?? {};
  const rawDetections = Array.isArray(body.detections) ? body.detections : [];
  const detections = rawDetections.map((d, i) => {
    const topLeft = centreBoxToTopLeft(d?.bbox);
    return normalizeDetection(topLeft ? { ...d, bbox: topLeft } : { ...d, bbox: null }, i);
  });
  // Only report what the service actually returned. Nothing is calculated here.
  const qualityScore = num(body.quality_score);
  return {
    id: body.id ?? null,
    status: body.status ?? null,
    annotatedImageUrl: body.annotated_image_url ?? body.result_image_url ?? null,
    detections,
    segments: (Array.isArray(body.segments) ? body.segments : [])
      .map((s) => ({
        label: s?.class_name ?? s?.damage_type ?? null,
        type: s?.class_name ?? s?.damage_type ?? null,
        confidence: num(s?.confidence),
        severity: s?.severity ?? null,
        polygon: toPolygon(s?.polygon),
      }))
      .filter((s) => s.polygon),
    segmentationModel: body.segmentation_model ?? null,
    count: num(body.count) ?? rawDetections.length,
    summary: body.summary ?? null,
    qualityScore,
    qualityCategory: qualityScore === null ? null : normalizeCategory(body.quality_category),
    qualityColor: body.quality_color ?? null,
    severitySummary: body.severity_summary && typeof body.severity_summary === "object" ? body.severity_summary : null,
    damageTypeSummary:
      body.damage_type_summary && typeof body.damage_type_summary === "object" ? body.damage_type_summary : null,
    imageWidth: num(body.image_width),
    imageHeight: num(body.image_height),
    scoringVersion: body.scoring_version ?? null,
    scoreBreakdown: body.score_breakdown && typeof body.score_breakdown === "object" ? body.score_breakdown : null,
    raw: body,
  };
}

/* ────────────────────── Python backend: YOLO analysis ──────────────────── */

// Phone photos are often 4000 px wide and 5-12 MB. For analysis they are sent at most
// ANALYSIS_MAX_SIDE px wide: uploads are several times smaller and faster on mobile data, and the
// server decodes them faster, which matters when many people analyse at once. The model itself
// works at 640 px (plus close-up crops), so 2560 px keeps thin cracks visible.
// The original file is still used for the saved report.
const ANALYSIS_MAX_SIDE = 2560;
const SHRINK_ABOVE_BYTES = 1.5 * 1024 * 1024;

async function shrinkForAnalysis(file) {
  try {
    if (!file?.type?.startsWith("image/") || file.size < SHRINK_ABOVE_BYTES) return file;
    if (typeof createImageBitmap !== "function" || typeof document === "undefined") return file;
    // imageOrientation applies the photo's EXIF rotation, so the pixels come out upright.
    const bitmap = await createImageBitmap(file, { imageOrientation: "from-image" });
    const scale = Math.min(1, ANALYSIS_MAX_SIDE / Math.max(bitmap.width, bitmap.height));
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(bitmap.width * scale);
    canvas.height = Math.round(bitmap.height * scale);
    canvas.getContext("2d").drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    bitmap.close?.();
    const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", 0.92));
    if (!blob || blob.size >= file.size) return file;
    const name = (file.name || "road-image").replace(/\.[^.]+$/, "") + ".jpg";
    return new File([blob], name, { type: "image/jpeg" });
  } catch {
    return file; // any problem: send the original
  }
}

export async function analyzeRoadImage(file, options = {}) {
  if (!file) throw new ApiError("Choose a road image first.", { kind: "input" });
  const upload = options.original ? file : await shrinkForAnalysis(file);
  const form = new FormData();
  form.append("image", upload, upload.name || "road-image.jpg");
  if (options.location) form.append("location", options.location);
  const payload = await backendRequest("/predict", { formData: form, signal: options.signal });
  return normalizeAnalysis(payload);
}

export async function analyzeRoadVideo(file, options = {}) {
  if (!file) throw new ApiError("Choose a road video first.", { kind: "input" });
  const form = new FormData();
  form.append("video", file, file.name || "road-video.mp4");
  const payload = await backendRequest("/predict", { formData: form, signal: options.signal });
  return normalizeAnalysis(payload);
}

export async function analyzeRoadFrame(file, options = {}) {
  if (!file) throw new ApiError("Choose a frame first.", { kind: "input" });
  const form = new FormData();
  form.append("frame", file, file.name || "road-frame.jpg");
  const payload = await backendRequest("/predict", { formData: form, signal: options.signal });
  return normalizeAnalysis(payload);
}

/* ──────────────────── Image upload (legacy helper) ──────────────────────── */

export async function uploadRoadImage() {
  // Photos are now uploaded together with the report (see submitRoadReport / saveAnalysisReport).
  throw new ApiError("uploadRoadImage is no longer used; send the image with the report.", { kind: "input" });
}

/* ─────────────── Submit report: upload image + save to DB ──────────────── */

export async function submitRoadReport(formData = {}) {
  // Manual report from the public form (ReportForm.jsx). There is no model run
  // here, so the report has NO quality score: it is stored as "unrated".
  // Works without signing in. The photo is optional.
  const file = formData.imageFile ?? formData.image ?? null;   // ReportForm passes `image`
  const text = (v) => (typeof v === "string" && v.trim() ? v.trim() : null);
  const lat = num(formData.latitude);
  const lng = num(formData.longitude);
  const data = {
    kind: "manual",
    name: text(formData.name),
    email: text(formData.email),
    location: text(formData.location),
    damage_type: text(formData.damageType ?? formData.damage_type),
    description: text(formData.description),
    latitude: lat,
    longitude: lng,
    location_source: formData.location_source ?? null,
  };
  const form = new FormData();
  form.append("data", JSON.stringify(data));
  if (file instanceof File) form.append("image", await prepareImageForStorage(file));
  const row = await backendRequest("/api/reports", { formData: form });
  return normalizeReport(row);
}

/* ─────────── Save a completed analysis (Upload page → Road History) ─────── */

const STORAGE_LIMIT_BYTES = 8 * 1024 * 1024 - 64 * 1024; // keep uploads under 8 MB
const STORAGE_TYPES = ["image/jpeg", "image/png", "image/webp", "image/gif", "image/heic"];

function canvasToBlob(canvas, type, quality) {
  return new Promise((resolve) => canvas.toBlob((blob) => resolve(blob), type, quality));
}

/**
 * The upload page accepts images up to 12 MB but the storage bucket stops at 8 MB
 * and only takes a few formats. Re-encode in the browser only when needed.
 */
async function prepareImageForStorage(file) {
  if (file.size <= STORAGE_LIMIT_BYTES && STORAGE_TYPES.includes(file.type)) return file;

  let bitmap;
  try {
    bitmap = await createImageBitmap(file);
  } catch {
    throw new ApiError(
      "This image is too large, or in a format report storage does not accept, and it could not be converted in your browser. Try a JPG or PNG under 8 MB.",
      { kind: "storage" }
    );
  }
  try {
    for (const maxSide of [2560, 2048, 1600, 1200]) {
      const scale = Math.min(1, maxSide / Math.max(bitmap.width, bitmap.height));
      const canvas = document.createElement("canvas");
      canvas.width = Math.max(1, Math.round(bitmap.width * scale));
      canvas.height = Math.max(1, Math.round(bitmap.height * scale));
      canvas.getContext("2d").drawImage(bitmap, 0, 0, canvas.width, canvas.height);
      const blob = await canvasToBlob(canvas, "image/jpeg", 0.85);
      if (blob && blob.size <= STORAGE_LIMIT_BYTES) {
        const base = (file.name || "road-image").replace(/\.[^.]+$/, "");
        return new File([blob], `${base}.jpg`, { type: "image/jpeg" });
      }
    }
  } finally {
    bitmap.close?.();
  }
  throw new ApiError("This image is still larger than 8 MB after compression. Try a smaller image.", { kind: "storage" });
}

/**
 * Persists a finished analysis using the existing tables:
 *   road_reports (one row)  +  damage_detections (one row per detection)  +  road-images bucket.
 *
 * Safe to call again after a failure or a double click: the report id is created once on the
 * Upload page and reused, the image path is derived from it, and an existing row is treated as
 * "already saved" instead of being inserted twice.
 *
 * Only real values are written. No location means NULL coordinates (never 0,0).
 */
export async function saveAnalysisReport({ reportId, file, analysis, location = null, placeName = "", details = null, isPublic = false, captureTime = null }) {
  if (!reportId) throw new ApiError("Missing report id.", { kind: "input" });
  if (!(file instanceof Blob)) throw new ApiError("The analysed image is no longer available. Analyze it again to save.", { kind: "input" });
  if (!analysis) throw new ApiError("There is no analysis result to save.", { kind: "input" });
  if (!getToken()) throw new ApiError("Sign in to save this report to Road History.", { kind: "auth" });

  const hasCoords = Boolean(location) && num(location.lat) !== null && num(location.lng) !== null;
  const clean = (v) => (typeof v === "string" && v.trim() ? v.trim() : null);
  const data = {
    kind: "analysis",
    id: reportId,
    latitude: hasCoords ? num(location.lat) : null,
    longitude: hasCoords ? num(location.lng) : null,
    location_source: hasCoords ? location.source || "manual_location" : "location_unavailable",
    location_accuracy_meters: hasCoords ? num(location.accuracy) : null,
    location: placeName?.trim() || null,
    // Address parts read on this device (photo stamp / address lookup / typed). Hints only: the server
    // runs the OpenStreetMap road match and records the source of the final road name.
    road: hasCoords ? clean(details?.road) : null,
    road_name_source: hasCoords && details?.road ? details.roadSource || "user_entered" : null,
    locality: clean(details?.locality),
    city: clean(details?.city),
    district: clean(details?.district),
    state: clean(details?.state),
    postcode: clean(details?.postcode),
    full_address: clean(details?.fullAddress),
    is_public: Boolean(isPublic),
    description: analysis.summary ?? null,
    capture_time: captureTime ? new Date(captureTime).toISOString() : undefined, // when it was taken, if not now
    image_hash: await hashFile(file),
    // The backend re-scores these with scoring.py, so the saved score always follows one formula.
    detections: (analysis.detections || []).map((d) => ({
      class_name: d.raw?.class_name ?? d.type,
      confidence: d.confidence ?? 0,
      affected_area_ratio: num(d.raw?.affected_area_ratio) ?? 0,
      bbox: d.box ? [d.box.x, d.box.y, d.box.w, d.box.h] : null,   // normalised top-left x, y, w, h
      polygon: Array.isArray(d.raw?.polygon) ? d.raw.polygon : undefined, // damaged-area coverage
    })),
  };
  const form = new FormData();
  form.append("data", JSON.stringify(data));
  form.append("image", await prepareImageForStorage(file));
  const row = await backendRequest("/api/reports", { formData: form });
  const report = normalizeReport(row);
  return { report, imageUrl: report.imageUrl };
}

/* ──────────────── Road Reports list (with detections join) ─────────────── */

// `status` filters processing_status; `qualityCategory` is the Good / Fair / Poor / Critical label.
const reportQuery = (filters = {}) => ({
  quality_category: filters.qualityCategory,
  status: filters.status,
  road_area_id: filters.road_area_id,
  damage_type: filters.damage_type,
  search: filters.search?.trim(),
  sort: filters.sort,
  mine: filters.mine ? true : undefined,   // only the signed-in user's own reports (checked on the server)
});
export async function getRoadReports(filters = {}) {
  const limit = filters.page && filters.limit ? filters.limit : 50;
  const page = filters.page && filters.limit ? filters.page : 1;
  const { items, total } = await apiGet("/reports", { ...reportQuery(filters), limit, page });
  return { items: (items ?? []).map(normalizeReport), total: total ?? 0, hasMore: page * limit < (total ?? 0) };
}

/** Road segments with report history, trend (points/month) and forecast. See backend/deterioration.py. */
export async function getDeterioration() {
  return apiGet("/deterioration");
}

/** value: 1 = confirm, -1 = dispute, 0 = take the vote back. Returns {confirms, disputes, mine}. */
export async function voteOnReport(id, value) {
  return backendRequest(`/api/reports/${encodeURIComponent(id)}/vote`, { method: "POST", json: { value } });
}

export async function getRoadReport(id) {
  return normalizeReport(await apiGet(`/reports/${encodeURIComponent(id)}`));
}

/* ──────────────────── History ──────────────────────────────────────────── */

export async function getRoadHistory(filters = {}) {
  const { items } = await apiGet("/reports", { ...reportQuery(filters), limit: 100 });
  return (items ?? []).map(normalizeReport);
}

/* ──────────────────── Map locations ────────────────────────────────────── */

export async function getRoadLocations() {
  const { items: data } = await apiGet("/reports", { has_location: true, limit: 200 });
  return (data ?? []).map((row) => ({
    id: String(row.id),
    name: row.road_areas?.road_name ?? row.location ?? `${row.latitude?.toFixed(4)}, ${row.longitude?.toFixed(4)}`,
    lat: num(row.latitude),
    lng: num(row.longitude),
    damageType: row.damage_detections?.[0]?.damage_type ?? null,
    latestStatus: normalizeCategory(row.quality_category),
    qualityScore: num(row.road_quality_score),
    lastReportedAt: row.created_at ?? null,
    raw: row,
  }));
}

/* ──────────────────── Analytics ────────────────────────────────────────── */

export async function getRoadAnalytics() {
  const [{ items: reports }, detections] = await Promise.all([
    apiGet("/reports", { limit: 5000 }),
    apiGet("/detections", { limit: 10000 }),
  ]);

  const rows = reports ?? [];
  const dets = detections ?? [];

  const byType = {};
  dets.forEach((d) => {
    const key = d.damage_type ?? "other_damage";
    byType[key] = (byType[key] ?? 0) + 1;
  });

  return {
    totalReports: rows.length,
    potholes: byType["pothole"] ?? 0,
    cracks: (byType["longitudinal_crack"] ?? 0) + (byType["transverse_crack"] ?? 0) + (byType["alligator_crack"] ?? 0),
    locations: rows.length,
    resolved: rows.filter((r) => normalizeCategory(r.quality_category) === "Good").length,
    open: rows.filter((r) => r.quality_category === "Critical" || r.quality_category === "Poor").length,
    avgQualityScore: rows.length
      ? Math.round(rows.reduce((s, r) => s + (num(r.road_quality_score) ?? 0), 0) / rows.length)
      : null,
    byDamageType: Object.entries(byType).map(([label, count]) => ({ type: label, label, count, key: label })),
    byQuality: ["Good", "Fair", "Poor", "Critical"].map((cat) => ({
      label: cat,
      count: rows.filter((r) => normalizeCategory(r.quality_category) === cat).length,
    })),
    series: [],
    highlights: [],
    raw: rows,
  };
}

/* ──────────────────── Deterioration (quality_history) ──────────────────── */

export async function getDeteriorationData(period = "monthly") {
  const { items: data } = await apiGet("/reports", { sort: "created_at", order: "asc", limit: 5000 });
  const rows = data ?? [];

  const buckets = {};
  const damageCounts = {};
  const categoryCounts = {};
  const titleCase = (v) =>
    String(v).replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());

  rows.forEach((r) => {
    const d = new Date(r.created_at);
    let key;
    if (period === "daily") key = d.toISOString().slice(0, 10);
    else if (period === "weekly") { const wk = Math.ceil(d.getDate() / 7); key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")} W${wk}`; }
    else if (period === "yearly") key = String(d.getFullYear());
    else key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
    if (!buckets[key]) buckets[key] = { scores: [], count: 0 };
    const score = num(r.road_quality_score);
    if (score !== null && score !== undefined) buckets[key].scores.push(score);
    buckets[key].count++;

    if (r.quality_category) {
      const c = titleCase(normalizeCategory(r.quality_category));
      categoryCounts[c] = (categoryCounts[c] || 0) + 1;
    }
    (r.damage_detections || []).forEach((det) => {
      const k = normalizeDamageKey(det.damage_type) || slugOther(det.damage_type);
      const label = DAMAGE_LABELS[k] || titleCase(k);
      damageCounts[label] = (damageCounts[label] || 0) + 1;
    });
  });

  const series = Object.entries(buckets).map(([label, { scores, count }]) => ({
    label,
    value: scores.length ? Math.round(scores.reduce((a, b) => a + b, 0) / scores.length) : 0,
    count,
    key: label,
  }));
  const toList = (o) =>
    Object.entries(o).map(([label, count]) => ({ label, count })).sort((a, b) => b.count - a.count);

  return {
    series,
    byDamageType: toList(damageCounts),
    byCategory: toList(categoryCounts),
    current: null,
    previous: null,
    average: null,
    raw: rows,
  };
}

const DAMAGE_LABELS = {
  pothole: "Pothole",
  longitudinal_crack: "Longitudinal Crack",
  transverse_crack: "Transverse Crack",
  alligator_crack: "Alligator Crack",
  other_corruption: "Other Corruption",
};
const slugOther = (v) => String(v ?? "other_corruption").toLowerCase().replace(/[^a-z0-9]+/g, "_");

/* ──────────────────── History Analytics ───────────────────────────────── */

/**
 * getHistoryAnalytics — aggregate data for the Road History dashboard charts.
 *
 * Returns:
 *   timeSeries    — [{ label, count }]   bucketed by period
 *   byDamageType  — [{ label, count }]   counts per canonical damage type
 *   totalReports  — number
 *
 * Filters applied (same as getRoadHistory):
 *   period        — "daily" | "weekly" | "monthly" | "yearly"
 *   damage_type   — canonical damage key (optional)
 *   status        — workflow status (optional)
 */
export async function getHistoryAnalytics(filters = {}) {
  const period = filters.period || "monthly";

  const { items } = await apiGet("/reports", {
    status: filters.status,
    road_area_id: filters.road_area_id,
    damage_type: filters.damage_type,
    sort: "created_at",
    order: "asc",
    limit: 1000,
  });
  const rows = items ?? [];
  if (filters.damage_type && rows.length === 0) {
    return { timeSeries: [], byDamageType: _allDamageTypesZero(), totalReports: 0 };
  }

  /* ── bucket by time period ── */
  const timeBuckets = {};
  rows.forEach((r) => {
    const d = new Date(r.created_at);
    let key;
    if (period === "daily") {
      key = d.toISOString().slice(0, 10);
    } else if (period === "weekly") {
      // ISO week: year + "W" + week number
      const jan1 = new Date(d.getFullYear(), 0, 1);
      const week = Math.ceil(((d - jan1) / 86400000 + jan1.getDay() + 1) / 7);
      key = `${d.getFullYear()}-W${String(week).padStart(2, "0")}`;
    } else if (period === "yearly") {
      key = String(d.getFullYear());
    } else {
      // monthly (default)
      key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
    }
    timeBuckets[key] = (timeBuckets[key] || 0) + 1;
  });

  const timeSeries = Object.entries(timeBuckets)
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
    .map(([label, count]) => ({ label, count }));

  /* ── damage type counts from detections ── */
  const dtCounts = {};
  rows.forEach((r) => {
    (r.damage_detections || []).forEach((det) => {
      const key = normalizeDamageKey(det.damage_type) || "other_corruption";
      dtCounts[key] = (dtCounts[key] || 0) + 1;
    });
  });

  // Ensure all 5 canonical types are represented (even as 0) so chart is stable
  const CANONICAL = [
    { key: "pothole",            label: "Pothole" },
    { key: "longitudinal_crack", label: "Longitudinal Crack" },
    { key: "transverse_crack",   label: "Transverse Crack" },
    { key: "alligator_crack",    label: "Alligator Crack" },
    { key: "other_corruption",   label: "Other Corruption" },
  ];
  const byDamageType = CANONICAL.map(({ key, label }) => ({
    label,
    count: dtCounts[key] || 0,
    key,
  })).filter((d) => d.count > 0); // only show types with data

  return {
    timeSeries,
    byDamageType: byDamageType.length ? byDamageType : CANONICAL.map(({ label, key }) => ({ label, count: 0, key })),
    totalReports: rows.length,
  };
}

function _allDamageTypesZero() {
  return [
    { label: "Pothole",            count: 0, key: "pothole" },
    { label: "Longitudinal Crack", count: 0, key: "longitudinal_crack" },
    { label: "Transverse Crack",   count: 0, key: "transverse_crack" },
    { label: "Alligator Crack",    count: 0, key: "alligator_crack" },
    { label: "Other Corruption",   count: 0, key: "other_corruption" },
  ];
}

/* ──────────────────── Detections list ─────────────────────────────────── */

export async function getDetections(filters = {}) {
  const data = await apiGet("/detections", { damage_type: filters.damage_type, severity: filters.severity, limit: 100 });

  return (data ?? []).map((d) => ({
    ...normalizeDetection(d),
    reportId: d.road_reports?.id ? String(d.road_reports.id) : null,
    location: d.road_reports ? {
      name: d.road_reports.road_areas?.road_name ?? null,
      lat: num(d.road_reports.latitude),
      lng: num(d.road_reports.longitude),
    } : null,
    createdAt: d.created_at ?? null,
  }));
}

/* ──────────────────── Highlights (recent critical reports) ─────────────── */

export async function getHighlights() {
  const { items } = await apiGet("/reports", { limit: 5 });
  return (items ?? []).map(normalizeReport);
}

/* ──────────────────── Notifications ───────────────────────────────────── */

export async function getNotifications() {
  if (!getToken()) return [];
  let data;
  try {
    data = await apiGet("/notifications");
  } catch (error) {
    console.warn("notifications error:", error.message);
    return [];
  }
  return (data ?? []).map((row) => ({
    id: String(row.id),
    title: row.title ?? "Update",
    message: row.message ?? null,
    type: row.type ?? null,
    link: row.link ?? null,
    read: row.is_read ?? false,
    createdAt: row.created_at ?? null,
    raw: row,
  }));
}

/* ──────────────────── Profile (auth + profiles table) ──────────────────── */

export async function getUserProfile() {
  if (!getToken()) throw new ApiError("Not signed in.", { kind: "auth" });
  const user = await apiGet("/auth/me");
  return {
    name: user.full_name ?? null,
    email: user.email ?? null,
    avatarUrl: user.avatar_url ?? null,
    phone: null,
    role: user.role ?? null,
    reputationScore: null,
    joinedAt: user.created_at ?? null,
    reports: user.reports ?? null,
    detections: user.detections ?? null,
    resolved: null,
    raw: { user },
  };
}

export async function updateUserProfile(updates = {}) {
  if (!getToken()) throw new ApiError("Not signed in.", { kind: "auth" });
  const fullName = updates.full_name ?? updates.name;
  await backendRequest("/api/auth/me", {
    method: "PATCH",
    json: { full_name: fullName ?? undefined, avatar_url: updates.avatar_url ?? undefined },
  });
  return getUserProfile();
}

/* ──────────────────── Users (from profiles table) ──────────────────────── */

export async function getUsers() {
  const data = await apiGet("/users");
  return (data ?? []).map((r) => ({
    id: String(r.id),
    name: r.full_name ?? null,
    email: r.email ?? null,
    role: r.role ?? null,
    status: null,
    avatarUrl: r.avatar_url ?? null,
    reputationScore: null,
    reportCount: r.report_count ?? 0,
    createdAt: r.created_at ?? null,
    raw: r,
  }));
}

/* ──────────────────── Road Areas ───────────────────────────────────────── */

export async function getRoadAreas() {
  return (await apiGet("/road-areas", { limit: 100 })) ?? [];
}

const num0 = (v) => (v === null || v === undefined || v === "" || !Number.isFinite(Number(v)) ? null : Number(v));

/** Road patch as shown in Admin -> Locations (name source, OSM status, address, rename lock). */
export function normalizeRoadArea(r) {
  return {
    id: String(r.id),
    roadName: r.road_name ?? "Unknown Road",
    city: r.city && r.city !== "Unknown City" ? r.city : null,
    locality: r.locality ?? null,
    district: r.district ?? null,
    state: r.state ?? null,
    postcode: r.postcode ?? null,
    fullAddress: r.full_address ?? null,
    nameSource: r.name_source ?? null,          // null = recorded before source tracking existed
    nameReason: r.name_reason ?? null,
    nameLocked: Boolean(r.name_locked),
    renamedAt: r.renamed_at ?? null,
    osmStatus: r.osm_status ?? null,
    osmReason: r.osm_reason ?? null,
    osmWayId: r.osm_way_id ?? null,
    osmHighway: r.osm_highway ?? null,
    osmDistance: num0(r.osm_distance_m),
    lat: num0(r.centre_lat),
    lng: num0(r.centre_lng),
    radius: num0(r.grouping_radius_meters),
    reports: Number(r.report_count) || 0,
    condition: r.condition_label ?? null,
    score: num0(r.current_quality_score),
    lastReportedAt: r.latest_observed_date ?? null,
    raw: r,
  };
}

/** Admin -> Locations: every road patch with at least one report. */
export async function getAdminRoadAreas() {
  const data = await apiGet("/road-areas", { with_reports: true, limit: 2000 });
  return (data ?? []).map(normalizeRoadArea);
}

/** Admin only (checked by the server): rename a road patch and lock the name against automatic matching. */
export async function renameRoadArea(id, roadName) {
  const row = await backendRequest(`/api/road-areas/${encodeURIComponent(id)}`, {
    method: "PATCH", json: { road_name: roadName },
  });
  return normalizeRoadArea(row);
}

/** Admin only: hand a renamed patch back to automatic matching (the current name is kept until a better one comes). */
export async function unlockRoadAreaName(id) {
  const row = await backendRequest(`/api/road-areas/${encodeURIComponent(id)}`, {
    method: "PATCH", json: { name_locked: false },
  });
  return normalizeRoadArea(row);
}

/** Admin only: run the OpenStreetMap road match again for a patch. A locked name is kept. */
export async function rematchRoadArea(id) {
  const row = await backendRequest(`/api/road-areas/${encodeURIComponent(id)}/rematch`, { method: "POST" });
  return normalizeRoadArea(row);
}

/* ──────────────────── Per-road tracking helpers ────────────────────────── */

/**
 * Calls the find_or_create_road_area DB function via RPC.
 * Returns the road_area UUID string, or null on any error / invalid coords.
 * Never throws — failures are silent so report saving always succeeds.
 */
export async function resolveRoadArea() {
  // Road patches are now assigned by the backend when a report is saved.
  return null;
}

/**
 * Returns road areas that have at least one linked report, ordered by most
 * recently observed first. Used to populate road selector dropdowns.
 */
export async function getRoadsWithReports() {
  const data = await apiGet("/road-areas", { with_reports: true, limit: 200 });
  return (data ?? []).map((r) => ({
    id: r.id,
    name: r.road_name ?? "Unknown Road",
    city: r.city ?? null,
    label: [r.road_name, r.city].filter(Boolean).join(", ") || "Unknown Road",
    reportCount: r.report_count ?? 0,
    qualityScore: r.current_quality_score ?? null,
    lastSeen: r.latest_observed_date ?? null,
    trend: r.trend_status ?? null,
  }));
}

/**
 * Returns full history for a single road area: reports list, time-series
 * buckets, damage-type breakdown, and the road area metadata.
 *
 * @param {string} roadAreaId  UUID of the road_area row
 * @param {string} [period]    "daily" | "weekly" | "monthly" | "yearly"
 */
export async function getPerRoadHistory(roadAreaId, period = "monthly") {
  if (!roadAreaId) throw new ApiError("road_area_id is required", { kind: "input" });

  const [areaData, { items: reportsData }] = await Promise.all([
    apiGet(`/road-areas/${encodeURIComponent(roadAreaId)}`),
    apiGet("/reports", { road_area_id: roadAreaId, sort: "created_at", order: "asc", limit: 500 }),
  ]);

  const rows = reportsData ?? [];

  /* time-series buckets */
  const timeBuckets = {};
  rows.forEach((r) => {
    const d = new Date(r.created_at);
    let key;
    if (period === "daily") {
      key = d.toISOString().slice(0, 10);
    } else if (period === "weekly") {
      const jan1 = new Date(d.getFullYear(), 0, 1);
      const week = Math.ceil(((d - jan1) / 86400000 + jan1.getDay() + 1) / 7);
      key = `${d.getFullYear()}-W${String(week).padStart(2, "0")}`;
    } else if (period === "yearly") {
      key = String(d.getFullYear());
    } else {
      key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
    }
    timeBuckets[key] = (timeBuckets[key] || 0) + 1;
  });
  const timeSeries = Object.entries(timeBuckets)
    .sort(([a], [b]) => (a < b ? -1 : 1))
    .map(([label, count]) => ({ label, count }));

  /* quality-score timeline (only rows with real scores) */
  const qualityTimeline = rows
    .filter((r) => r.road_quality_score != null && r.road_quality_score > 0)
    .map((r) => ({ date: r.created_at, score: r.road_quality_score, label: r.created_at?.slice(0, 10) }));

  /* damage-type breakdown */
  const dtCounts = {};
  rows.forEach((r) => {
    (r.damage_detections || []).forEach((det) => {
      const key = normalizeDamageKey(det.damage_type) || "other_corruption";
      dtCounts[key] = (dtCounts[key] || 0) + 1;
    });
  });
  const CANONICAL = [
    { key: "pothole", label: "Pothole" },
    { key: "longitudinal_crack", label: "Longitudinal Crack" },
    { key: "transverse_crack", label: "Transverse Crack" },
    { key: "alligator_crack", label: "Alligator Crack" },
    { key: "other_corruption", label: "Other" },
  ];
  const byDamageType = CANONICAL
    .map(({ key, label }) => ({ key, label, count: dtCounts[key] || 0 }))
    .filter(({ count }) => count > 0);

  return {
    roadArea: areaData,
    reportsList: rows.map(normalizeReport),
    timeSeries,
    qualityTimeline,
    byDamageType,
    totalReports: rows.length,
  };
}

/* ──────────────────── Named export (default) ───────────────────────────── */

export const api = {
  analyzeRoadImage,
  analyzeRoadVideo,
  analyzeRoadFrame,
  uploadRoadImage,
  authLogin,
  authVerifyLogin,
  authResendLogin,
  authLogout,
  authRegister,
  authVerifyEmail,
  authResendVerification,
  authMe,
  changePassword,
  getRoadReports,
  getRoadReport,
  submitRoadReport,
  saveAnalysisReport,
  getRoadHistory,
  getRoadLocations,
  getDetections,
  getRoadAnalytics,
  getDeteriorationData,
  getHistoryAnalytics,
  getHighlights,
  getNotifications,
  getUserProfile,
  updateUserProfile,
  getUsers,
  getRoadAreas,
  getAdminRoadAreas,
  renameRoadArea,
  unlockRoadAreaName,
  rematchRoadArea,
  resolveRoadArea,
  getRoadsWithReports,
  getPerRoadHistory,
};

export default api;
