// Live road damage detection.
//
// Shows the phone's back camera and sends small frames, one at a time, to the WebSocket /ws/detect (best.pt).
// The answers are drawn over the video: boxes, damage type and confidence, with the GPS position. Defects are
// followed from frame to frame; each one that is seen several times gets one photo in the "Found so far" list.
// Nothing is saved until the person has checked that list (LiveReview) and confirmed it.
//
// If the server has no live connection, the page falls back to POST /predict every 2 seconds (boxes only).
// "Capture and analyse" takes one full-resolution frame and opens the normal result page (/upload/result),
// so saving, PDF/JSON download and the RCI all work as for an uploaded photo.
//
// Needs HTTPS (or localhost): browsers only allow camera and GPS on secure pages.

import { useCallback, useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Camera, ListChecks, Loader2, MapPin, ScanLine, Square } from "lucide-react";
import PageShell from "@/components/roadwatch/PageShell";
import PageIntro from "@/components/roadwatch/PageIntro";
import AnalyzeModeTabs from "@/components/roadwatch/AnalyzeModeTabs";
import LiveReview from "@/components/roadwatch/LiveReview";
import { SEVERITY_COLORS } from "@/components/roadwatch/DetectionImage";
import { analyzeRoadImage, API_BASE_URL, normalizeAnalysis } from "@/services/api";
import { liveSession, setAnalysisSession } from "@/lib/analysisSession";
import { createCollector, prepareReview } from "@/lib/liveDetection";
import { createLiveSocket, liveSocketUrl } from "@/lib/liveSocket";
import { damageLabel } from "@/lib/roadwatch";
import { lookupArea, validateCoords } from "@/lib/geo";

const LIVE_MAX_SIDE = 640;      // frames sent for live boxes; small, so they arrive quickly
const KEEP_MAX_SIDE = 1600;     // the same frame, kept in case it becomes a report photo
const FALLBACK_INTERVAL_MS = 2000; // without the live connection: one frame every 2 s through /predict
const FALLBACK_MAX_SIDE = 960;
const MAX_FIXES = 3600;         // GPS history (about an hour)
const JPEG_QUALITY = 0.85;

function newReportId() {
  const c = globalThis.crypto;
  if (c?.randomUUID) return c.randomUUID();
  return `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** Copy a video or canvas onto `canvas`, at most maxSide px. False while there is no picture yet. */
function drawFrame(source, canvas, maxSide = Infinity) {
  const w = source?.videoWidth ?? source?.width;
  const h = source?.videoHeight ?? source?.height;
  if (!w || !h) return false;
  const scale = Math.min(1, maxSide / Math.max(w, h));
  canvas.width = Math.round(w * scale);
  canvas.height = Math.round(h * scale);
  canvas.getContext("2d").drawImage(source, 0, 0, canvas.width, canvas.height);
  return true;
}

const toJpeg = (canvas, quality = JPEG_QUALITY) =>
  new Promise((resolve) => canvas.toBlob((blob) => resolve(blob), "image/jpeg", quality));

/** The current video frame as a JPEG File. */
async function grabFrame(video, maxSide = Infinity) {
  const canvas = document.createElement("canvas");
  if (!drawFrame(video, canvas, maxSide)) return null;
  const blob = await toJpeg(canvas);
  return blob ? new File([blob], `road-camera-${Date.now()}.jpg`, { type: "image/jpeg" }) : null;
}

const LINK_TEXT = {
  connecting: "Connecting…",
  open: "Live",
  reconnecting: "Connection lost. Reconnecting…",
  full: "Live detection is busy. Waiting for a free place…",
  unavailable: "Basic mode: 1 frame every 2 s",
};

export default function LiveCamera() {
  const navigate = useNavigate();
  const videoRef = useRef(null);
  const overlayRef = useRef(null);
  const streamRef = useRef(null);
  const shownRef = useRef([]);                      // boxes on screen, with their moving position
  const loopRef = useRef(null);                     // resolves when the live loop has finished its last frame

  const [cameraError, setCameraError] = useState(null);
  const [cameras, setCameras] = useState([]);       // video inputs, for the camera picker
  const [deviceId, setDeviceId] = useState("");      // "" = let the browser choose
  const [cameraLabel, setCameraLabel] = useState("");
  const [ready, setReady] = useState(false);
  const [live, setLive] = useState(false);
  const [lastResult, setLastResult] = useState(null);
  const [position, setPosition] = useState(null);   // { lat, lng, accuracy }
  const [gpsError, setGpsError] = useState(null);
  const [capturing, setCapturing] = useState(false);
  const [error, setError] = useState(null);
  const [link, setLink] = useState("connecting");   // live connection, see LINK_TEXT
  if (!liveSession.collector) liveSession.collector = createCollector();
  const [found, setFound] = useState(() => [...liveSession.collector.findings]);
  const [review, setReview] = useState(() => liveSession.items);   // set = the review is open

  // ---- Camera ----
  // Laptops often list an infrared "Windows Hello" camera next to the normal webcam. It opens
  // without error but shows only black, so the page skips IR cameras and lets the user pick another.
  useEffect(() => {
    let cancelled = false;
    let watchdog = null;
    async function start() {
      if (!window.isSecureContext) {
        setCameraError("The camera needs a secure (https://) page.");
        return;
      }
      if (!navigator.mediaDevices?.getUserMedia) {
        setCameraError("This browser cannot open the camera. Use Upload a photo instead.");
        return;
      }
      setReady(false);
      setCameraError(null);
      try {
        const stream = await navigator.mediaDevices.getUserMedia({
          // Chosen camera if any; otherwise the back camera on phones. No fixed resolution,
          // because some laptop webcams stall on 1080p.
          video: deviceId ? { deviceId: { exact: deviceId } } : { facingMode: { ideal: "environment" } },
          audio: false,
        });
        if (cancelled) {
          stream.getTracks().forEach((t) => t.stop());
          return;
        }
        const track = stream.getVideoTracks()[0];
        const label = track?.label || "";

        // Labels are only readable after permission, so list the cameras now.
        const all = (await navigator.mediaDevices.enumerateDevices()).filter((d) => d.kind === "videoinput");
        if (cancelled) {
          stream.getTracks().forEach((t) => t.stop());
          return;
        }
        setCameras(all);
        const isIR = (text) => /\bIR\b|infrared/i.test(text || "");
        if (!deviceId && isIR(label)) {
          const normal = all.find((d) => !isIR(d.label));
          if (normal) {
            stream.getTracks().forEach((t) => t.stop());
            setDeviceId(normal.deviceId); // the effect runs again with the normal webcam
            return;
          }
        }

        streamRef.current = stream;
        setCameraLabel(label);
        const video = videoRef.current;
        video.muted = true;
        video.srcObject = stream;
        await video.play();
        if (cancelled) return;
        setReady(true);

        // Check that frames are really arriving: currentTime must move.
        const t0 = video.currentTime;
        watchdog = setTimeout(() => {
          const v = videoRef.current;
          if (cancelled || !v) return;
          if (!v.videoWidth || v.currentTime === t0 || track?.muted) {
            setCameraError(
              `No picture is coming from "${label || "this camera"}". ` +
                (all.length > 1
                  ? "Choose another camera from the list above."
                  : "Close other apps that use the camera (Teams, Zoom, the Camera app), check the laptop's camera switch, and reload.")
            );
          }
        }, 4000);
      } catch (e) {
        if (cancelled) return;
        setCameraError(
          e?.name === "NotAllowedError"
            ? "Camera permission was denied. Allow it in the browser settings."
            : e?.name === "NotReadableError"
              ? "The camera is being used by another app. Close it and reload this page."
              : e?.name === "NotFoundError" || e?.name === "OverconstrainedError"
                ? "That camera was not found. Choose another camera or use Upload a photo."
                : "The camera could not be opened."
        );
      }
    }
    start();
    return () => {
      cancelled = true;
      clearTimeout(watchdog);
      streamRef.current?.getTracks().forEach((t) => t.stop());
      streamRef.current = null;
    };
  }, [deviceId]);

  // ---- GPS (kept up to date while the page is open) ----
  useEffect(() => {
    if (!navigator.geolocation) {
      setGpsError("Location is not available in this browser.");
      return undefined;
    }
    const id = navigator.geolocation.watchPosition(
      (p) => {
        const check = validateCoords(p.coords.latitude, p.coords.longitude);
        if (check.ok) {
          const accuracy = p.coords.accuracy ?? null;
          setPosition({ lat: check.lat, lng: check.lng, accuracy });
          // Some devices report their own clock; fall back to this one when the two disagree.
          const time = Math.abs(p.timestamp - Date.now()) < 60000 ? p.timestamp : Date.now();
          liveSession.fixes.push({ time, lat: check.lat, lng: check.lng, accuracy });
          if (liveSession.fixes.length > MAX_FIXES) liveSession.fixes.shift();
          setGpsError(null);
        }
      },
      (e) => setGpsError(e?.code === 1 ? "Location permission was denied." : "Waiting for GPS…"),
      { enableHighAccuracy: true, maximumAge: 1000, timeout: 20000 }
    );
    return () => navigator.geolocation.clearWatch(id);
  }, []);

  // ---- Boxes over the video. They glide to each new position, so tracking looks smooth between answers. ----
  useEffect(() => {
    const canvas = overlayRef.current;
    const video = videoRef.current;
    if (!canvas || !video) return undefined;
    const ctx = canvas.getContext("2d");
    if (!live || !lastResult) {
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      return undefined;
    }
    const jump = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    const previous = shownRef.current;
    const shown = lastResult.detections.filter((d) => d.box).map((d) => {
      const from = d.trackId != null && !jump ? previous.find((p) => p.trackId === d.trackId) : null;
      return { ...d, at: { ...(from ? from.at : d.box) } };
    });
    shownRef.current = shown;
    let raf = 0;
    const draw = () => {
      const ratio = window.devicePixelRatio || 1;
      const W = video.clientWidth, H = video.clientHeight;
      if (canvas.width !== Math.round(W * ratio) || canvas.height !== Math.round(H * ratio)) {
        canvas.width = Math.round(W * ratio);
        canvas.height = Math.round(H * ratio);
      }
      ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
      ctx.clearRect(0, 0, W, H);
      if (Date.now() - lastResult.receivedAt > (lastResult.basic ? 5000 : 2000)) return; // too old to be true
      ctx.font = "600 13px sans-serif";
      for (const d of shown) {
        for (const k of ["x", "y", "w", "h"]) d.at[k] += (d.box[k] - d.at[k]) * 0.3;
        const x = d.at.x * W, y = d.at.y * H, w = d.at.w * W, h = d.at.h * H;
        const color = SEVERITY_COLORS[d.severity] || "#f97316";
        ctx.lineWidth = 3;
        ctx.strokeStyle = color;
        ctx.setLineDash(d.confirmed === false ? [6, 5] : []);     // dashed until it has been seen often enough
        ctx.strokeRect(x, y, w, h);
        const label = `${damageLabel(d.type, d.label)} ${Math.round((d.confidence ?? 0) * 100)}%`;
        const lw = ctx.measureText(label).width + 10;
        const lx = Math.max(0, Math.min(x, W - lw)), ly = Math.max(0, y - 20);
        ctx.fillStyle = color;
        ctx.fillRect(lx, ly, lw, 20);
        ctx.fillStyle = d.severity === "low" ? "#2b2300" : "#fff";
        ctx.fillText(label, lx + 5, ly + 14);
      }
      raf = requestAnimationFrame(draw);
    };
    draw();
    return () => cancelAnimationFrame(raf);
  }, [lastResult, live]);

  // ---- Live detection loop: one frame at a time, never a queue ----
  useEffect(() => {
    if (!live || !ready) return undefined;
    const { collector } = liveSession;
    const controller = new AbortController();
    let stopped = false;
    let basic = false;
    const socket = createLiveSocket(liveSocketUrl(API_BASE_URL), {
      onOpen: () => collector.newConnection(),
      onStatus: (status) => {
        if (stopped) return;
        if (status === "unavailable") basic = true;
        setLink(status);
      },
    });
    const keep = document.createElement("canvas");
    const small = document.createElement("canvas");

    const liveFrame = async () => {
      if (!socket.isOpen || !drawFrame(videoRef.current, keep, KEEP_MAX_SIDE)) return 100;
      const time = Date.now();
      drawFrame(keep, small, LIVE_MAX_SIDE);
      const message = await socket.detect(await toJpeg(small, 0.7));
      if (!message) return 100;                                   // stopped, or the connection was lost
      if (message.type === "busy") {
        setError("The server is analysing photos right now. Live detection continues in a moment.");
        return message.retry_ms || 1000;
      }
      if (message.type !== "result") {
        setError(message.message || "Live detection failed.");
        return 1000;
      }
      setError(null);
      const detections = normalizeAnalysis(message).detections
        .map((d) => ({ ...d, trackId: d.raw.track_id, confirmed: Boolean(d.raw.confirmed) }));
      setLastResult({ detections, receivedAt: Date.now() });
      const kept = collector.add(detections, { time, id: newReportId() });
      if (kept) {
        const blob = await toJpeg(keep);
        if (kept.finding.url) URL.revokeObjectURL(kept.finding.url);
        kept.finding.file = new File([blob], `road-live-${time}.jpg`, { type: "image/jpeg" });
        kept.finding.url = URL.createObjectURL(kept.finding.file);
        setFound([...collector.findings]);
      }
      return Math.max(0, socket.minInterval - (Date.now() - time));
    };

    const basicFrame = async () => {
      try {
        const frame = await grabFrame(videoRef.current, FALLBACK_MAX_SIDE);
        if (frame) {
          const result = await analyzeRoadImage(frame, { signal: controller.signal, original: true });
          setLastResult({ ...result, basic: true, receivedAt: Date.now() });
          setError(null);
        }
      } catch (e) {
        if (e?.name === "AbortError") return 0;
        if (e?.status === 503 || e?.status === 429) {
          setError("Many people are using RoadWatch right now. Live scan will continue in a few seconds.");
          return 10000;
        }
        setError(e?.message || "Live analysis failed.");
      }
      return FALLBACK_INTERVAL_MS;
    };

    loopRef.current = (async () => {
      while (!stopped) {
        const wait = document.hidden ? 500 : await (basic ? basicFrame() : liveFrame());
        if (!stopped) await sleep(wait);
      }
    })();
    return () => {
      stopped = true;
      controller.abort();
      socket.close();
    };
  }, [live, ready]);

  // ---- Keep the screen on while live detection runs ----
  useEffect(() => {
    if (!live || !navigator.wakeLock) return undefined;
    let lock = null, ended = false;
    const request = () => {
      if (document.hidden) return;
      navigator.wakeLock.request("screen").then((l) => { if (ended) l.release(); else lock = l; }).catch(() => {});
    };
    request();
    document.addEventListener("visibilitychange", request);       // the browser drops it when the page is hidden
    return () => {
      ended = true;
      document.removeEventListener("visibilitychange", request);
      lock?.release().catch(() => {});
    };
  }, [live]);

  // ---- Closing the tab would lose photos that have not been reviewed ----
  const unsaved = found.length > 0 || Boolean(review);
  useEffect(() => {
    if (!unsaved) return undefined;
    const warn = (e) => {
      if (liveSession.items?.every((i) => i.status === "saved")) return;
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [unsaved]);

  const openReview = useCallback(async () => {
    setLive(false);
    await sleep(0);                       // lets the loop see that it was stopped
    await loopRef.current;                // the last photo may still be on its way
    const items = prepareReview(liveSession.collector.findings.filter((f) => f.file), liveSession.fixes);
    liveSession.items = items;
    setReview(items);
  }, []);

  const closeReview = useCallback(() => {
    liveSession.collector.findings.forEach((f) => f.url && URL.revokeObjectURL(f.url));
    liveSession.collector.clear();
    liveSession.items = null;
    setReview(null);
    setFound([]);
    setLastResult(null);
  }, []);

  // ---- Capture one full-resolution photo and open the normal result page ----
  const capture = useCallback(async () => {
    if (!ready || capturing) return;
    setCapturing(true);
    setError(null);
    setLive(false);
    try {
      const file = await grabFrame(videoRef.current);
      if (!file) throw new Error("No camera frame yet. Try again.");
      let area = "";
      let city = "";
      let found = null;
      if (position) {
        try {
          found = await lookupArea(position.lat, position.lng);
          area = found?.area || "";
          city = found?.city || "";
        } catch {
          /* place name is optional */
        }
      }
      const placeName = [area, city].filter(Boolean).join(", ");
      const result = await analyzeRoadImage(file, { location: placeName });
      const confirmedLoc = position
        ? { lat: position.lat, lng: position.lng, source: "browser_gps", accuracy: position.accuracy }
        : null;
      setAnalysisSession({
        file,
        result,
        reportId: newReportId(),
        analyzedAt: new Date(),
        coords: position
          ? { lat: position.lat.toFixed(6), lng: position.lng.toFixed(6), accuracy: position.accuracy }
          : { lat: "", lng: "", accuracy: null },
        locStatus: position ? "gps" : "idle",
        area,
        city,
        address: "",
        placeName,
        confirmedLoc,
        // Same shape as the upload page; the server matches the road segment itself.
        locationDetails: {
          road: found?.road || "",
          roadSource: found?.road ? "address_lookup" : "",
          locality: found?.locality || "",
          city,
          district: found?.district || "",
          state: found?.state || "",
          postcode: found?.postcode || "",
          fullAddress: found?.fullAddress || "",
        },
      });
      navigate("/upload/result");
    } catch (e) {
      setError(e?.message || "The photo could not be analysed.");
    } finally {
      setCapturing(false);
    }
  }, [ready, capturing, position, navigate]);

  return (
    <PageShell>
      <PageIntro
        label="Live road damage detection"
        title="Inspect a road live."
        description="Point the back camera at the road surface. Live detection marks and follows damage on the video; you check the photos before anything is saved. Capture and analyse takes one photo with its RCI. Do not use this while driving."
        actions={<AnalyzeModeTabs />}
      />

      {review ? <LiveReview initialItems={review} onClose={closeReview} /> : null}

      {/* Hidden, not removed, during the review: the camera is ready again straight afterwards. */}
      <div className={`mt-10 rw-card rounded-[28px] p-5 text-card-foreground sm:p-6 ${review ? "hidden" : ""}`}>
        {cameras.length > 1 && (
          <label className="mb-4 flex flex-wrap items-center gap-3 text-sm">
            <span className="font-semibold">Camera</span>
            <select
              value={deviceId}
              onChange={(e) => {
                setLive(false);
                setDeviceId(e.target.value);
              }}
              className="rounded-full border border-primary/30 bg-transparent px-4 py-2"
            >
              <option value="">Automatic</option>
              {cameras.map((c, i) => (
                <option key={c.deviceId || i} value={c.deviceId}>
                  {c.label || `Camera ${i + 1}`}
                </option>
              ))}
            </select>
          </label>
        )}
        {cameraError && (
          <div className="mb-4 rounded-[22px] border border-destructive/30 bg-destructive/10 p-5 text-sm text-destructive">
            {cameraError}
          </div>
        )}
        {/* The video stays mounted so a newly chosen camera can attach to it. */}
        {(
          <div className={`relative overflow-hidden rounded-[22px] bg-[#1d2622] ${ready ? "" : "min-h-[260px]"}`}>
            <video ref={videoRef} playsInline muted className="block h-auto w-full" />
            <canvas ref={overlayRef} className="pointer-events-none absolute inset-0 h-full w-full" />
            {!ready && (
              <div className="absolute inset-0 flex items-center justify-center text-sm text-white/80">
                <Loader2 className="mr-2 h-5 w-5 animate-spin" aria-hidden="true" /> Opening camera…
              </div>
            )}
            {/* Along the bottom, so they do not cover the labels, which sit at the top of each box. */}
            <div className="pointer-events-none absolute inset-x-3 bottom-3 flex flex-wrap items-center gap-2 text-xs text-white sm:text-sm">
              {live && (
                <div role="status" className="flex items-center gap-2 rounded-full bg-black/70 px-3 py-1">
                  <span
                    aria-hidden="true"
                    className={`h-2 w-2 rounded-full ${link === "open" ? "bg-red-500 motion-safe:animate-pulse" : "bg-amber-400"}`}
                  />
                  {LINK_TEXT[link]}
                  {lastResult && (link === "open" || link === "unavailable")
                    ? ` · ${lastResult.detections.length} ${lastResult.detections.length === 1 ? "defect" : "defects"} in view`
                    : ""}
                </div>
              )}
              {ready && (
                <div className="flex items-center gap-1.5 rounded-full bg-black/70 px-3 py-1 tabular-nums">
                  <MapPin className="h-3.5 w-3.5" aria-hidden="true" />
                  {position
                    ? `${position.lat.toFixed(5)}, ${position.lng.toFixed(5)} (±${Math.round(position.accuracy ?? 0)} m)`
                    : gpsError || "Getting GPS location…"}
                </div>
              )}
            </div>
          </div>
        )}

        {cameraLabel && ready && (
          <p className="mt-4 text-sm text-muted-foreground">
            Camera: {cameraLabel}
            {videoRef.current?.videoWidth ? ` (${videoRef.current.videoWidth}×${videoRef.current.videoHeight})` : ""}
          </p>
        )}
        {live && link === "unavailable" && (
          <p className="mt-2 text-sm text-muted-foreground">
            This server has no live connection, so damage is marked but not collected. Use Capture and analyse to save a photo.
          </p>
        )}

        {found.length > 0 && (
          <section aria-labelledby="found-heading" className="mt-5">
            <h2 id="found-heading" className="card-title">
              Found so far: {found.length} {found.length === 1 ? "photo" : "photos"}
              {liveSession.collector.full ? " (the list is full, please review it now)" : ""}
            </h2>
            <p className="mt-1 text-sm text-muted-foreground">Not saved yet. Review them to choose what to keep.</p>
            <ul className="mt-3 flex gap-3 overflow-x-auto pb-2">
              {found.filter((f) => f.url).map((f) => (
                <li key={f.id} className="w-28 shrink-0">
                  <img src={f.url} alt="" className="h-20 w-28 rounded-[14px] object-cover" />
                  <span className="mt-1 block truncate text-xs text-muted-foreground">
                    {[...new Set(f.detections.map((d) => damageLabel(d.type)))].join(", ")}
                  </span>
                </li>
              ))}
            </ul>
          </section>
        )}

        {error && <p className="mt-2 text-sm text-destructive">{error}</p>}

        <div className="mt-5 flex flex-wrap gap-3">
          <button
            type="button"
            onClick={() => {
              setLastResult(null);
              setLive((v) => !v);
            }}
            disabled={!ready || capturing || Boolean(cameraError)}
            className="inline-flex items-center justify-center gap-2 rounded-full border border-primary/30 px-6 py-3 text-sm font-semibold text-primary transition hover:bg-primary/10 disabled:opacity-50"
          >
            {live ? <Square className="h-4 w-4" aria-hidden="true" /> : <ScanLine className="h-4 w-4" aria-hidden="true" />}
            {live ? "Stop live detection" : "Start live detection"}
          </button>
          <button
            type="button"
            onClick={capture}
            disabled={!ready || capturing || Boolean(cameraError)}
            className="inline-flex items-center justify-center gap-2 rounded-full bg-primary px-6 py-3 text-sm font-semibold text-primary-foreground transition hover:scale-[1.02] disabled:opacity-50"
          >
            {capturing ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : <Camera className="h-4 w-4" aria-hidden="true" />}
            {capturing ? "Analysing…" : "Capture and analyse"}
          </button>
          {found.length > 0 && (
            <button
              type="button"
              onClick={openReview}
              disabled={capturing}
              className="inline-flex items-center justify-center gap-2 rounded-full bg-primary px-6 py-3 text-sm font-semibold text-primary-foreground transition hover:scale-[1.02] disabled:opacity-50"
            >
              <ListChecks className="h-4 w-4" aria-hidden="true" />
              Review and save ({found.length})
            </button>
          )}
        </div>
      </div>
    </PageShell>
  );
}
