// Live camera capture for RoadWatch.
//
// Shows the phone's back camera, keeps the GPS position up to date, and can
// send a frame to the existing POST /predict endpoint every few seconds
// ("live scan") to draw the detected damage over the video. "Capture and
// analyse" takes one full-resolution frame and opens the normal result page
// (/upload/result), so saving, PDF/JSON download and the RCI all work as for
// an uploaded photo.
//
// Needs HTTPS (or localhost): browsers only allow camera and GPS on secure pages.

import { useCallback, useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Camera, Loader2, ScanLine, Square } from "lucide-react";
import PageShell from "@/components/roadwatch/PageShell";
import PageIntro from "@/components/roadwatch/PageIntro";
import AnalyzeModeTabs from "@/components/roadwatch/AnalyzeModeTabs";
import { analyzeRoadImage } from "@/services/api";
import { setAnalysisSession } from "@/lib/analysisSession";
import { lookupArea, validateCoords } from "@/lib/geo";

const LIVE_INTERVAL_MS = 2000;  // one frame every 2 s keeps a CPU-only server responsive
const LIVE_MAX_SIDE = 960;      // live frames are downscaled; the captured photo is not
const JPEG_QUALITY = 0.85;

function newReportId() {
  const c = globalThis.crypto;
  if (c?.randomUUID) return c.randomUUID();
  return `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

/** Draw the current video frame on a canvas and return it as a JPEG File. */
function grabFrame(video, maxSide = Infinity) {
  const w = video.videoWidth;
  const h = video.videoHeight;
  if (!w || !h) return Promise.resolve(null);
  const scale = Math.min(1, maxSide / Math.max(w, h));
  const canvas = document.createElement("canvas");
  canvas.width = Math.round(w * scale);
  canvas.height = Math.round(h * scale);
  canvas.getContext("2d").drawImage(video, 0, 0, canvas.width, canvas.height);
  return new Promise((resolve) =>
    canvas.toBlob(
      (blob) => resolve(blob ? new File([blob], `road-camera-${Date.now()}.jpg`, { type: "image/jpeg" }) : null),
      "image/jpeg",
      JPEG_QUALITY
    )
  );
}

export default function LiveCamera() {
  const navigate = useNavigate();
  const videoRef = useRef(null);
  const overlayRef = useRef(null);
  const streamRef = useRef(null);
  const busyRef = useRef(false);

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
          setPosition({ lat: check.lat, lng: check.lng, accuracy: p.coords.accuracy ?? null });
          setGpsError(null);
        }
      },
      (e) => setGpsError(e?.code === 1 ? "Location permission was denied." : "Waiting for GPS…"),
      { enableHighAccuracy: true, maximumAge: 5000, timeout: 20000 }
    );
    return () => navigator.geolocation.clearWatch(id);
  }, []);

  // ---- Draw boxes from the last live result over the video ----
  useEffect(() => {
    const canvas = overlayRef.current;
    const video = videoRef.current;
    if (!canvas || !video) return;
    const rect = video.getBoundingClientRect();
    canvas.width = rect.width;
    canvas.height = rect.height;
    const ctx = canvas.getContext("2d");
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    if (!live || !lastResult) return;
    ctx.lineWidth = 3;
    ctx.font = "14px sans-serif";
    for (const d of lastResult.detections || []) {
      if (!d.box) continue; // normalised [x_left, y_top, w, h]
      const [x, y, w, h] = d.box;
      const px = x * canvas.width, py = y * canvas.height;
      ctx.strokeStyle = "#ef4444";
      ctx.strokeRect(px, py, w * canvas.width, h * canvas.height);
      const label = `${d.label ?? "damage"} ${Math.round((d.confidence ?? 0) * 100)}%`;
      ctx.fillStyle = "#ef4444";
      ctx.fillRect(px, Math.max(0, py - 18), ctx.measureText(label).width + 8, 18);
      ctx.fillStyle = "#fff";
      ctx.fillText(label, px + 4, Math.max(13, py - 5));
    }
  }, [lastResult, live]);

  // ---- Live scan loop: one frame at a time, never overlapping ----
  useEffect(() => {
    if (!live || !ready) return undefined;
    const controller = new AbortController();
    let pauseUntil = 0; // when the server says it is busy, wait before sending the next frame
    const timer = setInterval(async () => {
      if (busyRef.current || Date.now() < pauseUntil) return;
      busyRef.current = true;
      try {
        const frame = await grabFrame(videoRef.current, LIVE_MAX_SIDE);
        if (frame) {
          setLastResult(await analyzeRoadImage(frame, { signal: controller.signal, original: true }));
          setError(null);
        }
      } catch (e) {
        if (e?.name === "AbortError") return;
        if (e?.status === 503 || e?.status === 429) {
          pauseUntil = Date.now() + 10000;
          setError("Many people are using RoadWatch right now. Live scan will continue in a few seconds.");
        } else {
          setError(e?.message || "Live analysis failed.");
        }
      } finally {
        busyRef.current = false;
      }
    }, LIVE_INTERVAL_MS);
    return () => {
      clearInterval(timer);
      controller.abort();
      busyRef.current = false;
    };
  }, [live, ready]);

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
        label="Road inspection"
        title="Inspect a road live."
        description="Point the back camera at the road surface. Live scan marks damage on the video; Capture and analyse saves one photo with its RCI. Do not use this while driving."
        actions={<AnalyzeModeTabs />}
      />

      <div className="mt-10 rw-card rounded-[28px] p-5 text-card-foreground sm:p-6">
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
            {live && lastResult && (
              <div className="absolute left-3 top-3 rounded-full bg-black/70 px-3 py-1 text-sm text-white">
                RCI {lastResult.qualityScore ?? "–"} · {lastResult.detections?.length ?? 0} detections
              </div>
            )}
          </div>
        )}

        {cameraLabel && ready && (
          <p className="mt-4 text-sm text-muted-foreground">
            Camera: {cameraLabel}
            {videoRef.current?.videoWidth ? ` (${videoRef.current.videoWidth}×${videoRef.current.videoHeight})` : ""}
          </p>
        )}
        <p className="mt-1 text-sm text-muted-foreground">
          {position
            ? `GPS: ${position.lat.toFixed(5)}, ${position.lng.toFixed(5)} (±${Math.round(position.accuracy ?? 0)} m)`
            : gpsError || "Getting GPS location…"}
        </p>

        {error && <p className="mt-2 text-sm text-destructive">{error}</p>}

        <div className="mt-5 flex flex-wrap gap-3">
          <button
            type="button"
            onClick={() => setLive((v) => !v)}
            disabled={!ready || capturing || Boolean(cameraError)}
            className="inline-flex items-center justify-center gap-2 rounded-full border border-primary/30 px-6 py-3 text-sm font-semibold text-primary transition hover:bg-primary/10 disabled:opacity-50"
          >
            {live ? <Square className="h-4 w-4" aria-hidden="true" /> : <ScanLine className="h-4 w-4" aria-hidden="true" />}
            {live ? "Stop live scan" : "Start live scan"}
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
        </div>
      </div>
    </PageShell>
  );
}
