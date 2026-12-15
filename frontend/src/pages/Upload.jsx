import { useCallback, useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { motion, useReducedMotion } from "framer-motion";
import { Loader2, RefreshCw, ScanLine, UploadCloud } from "lucide-react";
import PageShell from "@/components/roadwatch/PageShell";
import PageIntro from "@/components/roadwatch/PageIntro";
import RoadScanAnimation from "@/components/roadwatch/RoadScanAnimation";
import LocationPanel from "@/components/roadwatch/LocationPanel";
import AnalyzeModeTabs from "@/components/roadwatch/AnalyzeModeTabs";
import { analyzeRoadImage } from "@/services/api";
import { setAnalysisSession } from "@/lib/analysisSession";
import { geocodeAddress, lookupArea, readExifGps, requestCurrentPosition, validateCoords } from "@/lib/geo";
import { warmUpStampReader, readStampedLocationWithin } from "@/lib/ocrLocation";

const MAX_BYTES = 12 * 1024 * 1024;
// The scan stays on screen at least this long, so the inspection is visible even when the model is fast.
const MIN_SCAN_MS = 3000;

// Address parts sent with the report besides "Area, City". The server makes the final road choice
// (OpenStreetMap road match first) and records where the name came from; these are only hints.
const EMPTY_DETAILS = { road: "", locality: "", district: "", state: "", postcode: "", fullAddress: "", roadSource: "" };
const ROAD_WORD = /\b(rd|road|marg|path|street|st|lane|ln|highway|hwy|nh|sh|bypass|expressway|chowk|flyover|bridge|avenue)\b/i;

/**
 * "6, Sinhgad Rd, Nanded Fata" -> "Sinhgad Rd": the part that names the road.
 * With strict = false (text the user typed) the first real part is used when no part looks like a road;
 * with strict = true a locality such as "Moshi" is never passed off as a road name.
 */
function roadFromArea(text, strict = false) {
  const parts = String(text || "").split(",").map((p) => p.trim()).filter((p) => p && !/^[\d/-]+[a-z]?$/i.test(p));
  return parts.find((p) => ROAD_WORD.test(p)) || (strict ? "" : parts[0] || "");
}

function stampDetails(stamp) {
  return {
    road: stamp?.road || "",
    locality: stamp?.locality || "",
    district: "",
    state: stamp?.state || "",
    postcode: stamp?.pincode || "",
    fullAddress: stamp?.address || "",
    roadSource: stamp?.road ? "photo_stamp" : "",
  };
}

/** Fill only the empty parts of `current` from `extra` (the photo's stamp wins over a map lookup). */
function mergeDetails(current, extra) {
  const out = { ...current };
  for (const key of Object.keys(EMPTY_DETAILS)) if (!out[key] && extra?.[key]) out[key] = extra[key];
  if (!current.road && extra?.road) out.roadSource = extra.roadSource;
  return out;
}


/** crypto.randomUUID() only exists on secure origins; fall back so plain-http dev still works. */
function newReportId() {
  const c = globalThis.crypto;
  if (c?.randomUUID) return c.randomUUID();
  const bytes = c.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0"));
  return [hex.slice(0, 4), hex.slice(4, 6), hex.slice(6, 8), hex.slice(8, 10), hex.slice(10)]
    .map((part) => part.join(""))
    .join("-");
}

/* Decorative road backdrop. Pure CSS/SVG; the dash animation is stopped by the global reduced-motion rule. */
function RoadBackdrop() {
  return (
    <div aria-hidden="true" className="pointer-events-none absolute inset-x-0 -top-40 -z-10 h-[760px] overflow-hidden">
      <svg
        viewBox="0 0 1200 760"
        preserveAspectRatio="xMidYMax slice"
        className="absolute inset-0 h-full w-full opacity-[0.16]"
      >
        <polygon points="60,760 1140,760 650,150 550,150" fill="hsl(var(--primary))" />
        <line x1="600" y1="760" x2="600" y2="150" stroke="hsl(var(--primary-foreground))" strokeWidth="7" className="road-dashes-svg" />
        <line x1="190" y1="760" x2="560" y2="150" stroke="hsl(var(--primary-foreground))" strokeWidth="3" opacity="0.7" />
        <line x1="1010" y1="760" x2="640" y2="150" stroke="hsl(var(--primary-foreground))" strokeWidth="3" opacity="0.7" />
      </svg>
      <div className="absolute inset-0 bg-gradient-to-b from-accent/80 via-background/70 to-background" />
    </div>
  );
}

export default function Upload() {
  const navigate = useNavigate();
  const reduceMotion = useReducedMotion();

  const [file, setFile] = useState(null);
  const [preview, setPreview] = useState(null);
  const [dragging, setDragging] = useState(false);
  const [status, setStatus] = useState("idle"); // idle | analyzing | error  (a finished analysis opens the result page)
  const [error, setError] = useState(null);

  // Location: the photo's GPS data, else the coordinates printed on the photo (OCR), else this device's GPS, else a typed address.
  const [locStatus, setLocStatus] = useState("idle"); // idle | reading | ocr-reading | gps-reading | photo | ocr | gps | manual
  const [locScan, setLocScan] = useState(false); // scan shown on the photo while its location is read
  const [address, setAddress] = useState("");
  const [addressSearch, setAddressSearch] = useState("idle"); // idle | searching | found | notfound | failed
  const [coords, setCoords] = useState({ lat: "", lng: "", accuracy: null });
  const [area, setArea] = useState("");
  const [city, setCity] = useState("");
  const [lookingUp, setLookingUp] = useState(false);
  const [details, setDetails] = useState(EMPTY_DETAILS);
  const [areaEdited, setAreaEdited] = useState(false); // the user typed the Area box themselves

  const abortRef = useRef(null);
  const analyzingRef = useRef(false);
  const fileRef = useRef(null);

  useEffect(
    () => () => {
      if (preview) URL.revokeObjectURL(preview);
    },
    [preview]
  );
  useEffect(() => () => abortRef.current?.abort(), []);
  useEffect(() => { warmUpStampReader(); }, []);   // load the OCR engine before the first photo arrives

  const busy = status === "analyzing";
  const scanning = busy || locScan;

  const checked = validateCoords(coords.lat, coords.lng);
  const source = { photo: "exif_gps", ocr: "photo_ocr", gps: "browser_gps" }[locStatus] || "manual_location";
  const confirmedLoc = checked.ok ? { lat: checked.lat, lng: checked.lng, source, accuracy: coords.accuracy } : null;
  // A typed address is kept in full; otherwise "Area, City".
  const placeName =
    locStatus === "manual" && address.trim() ? address.trim() : [area.trim(), city.trim()].filter(Boolean).join(", ");

  const clearReport = () => {
    setStatus("idle");
    setError(null);
  };

  const clearLocation = () => {
    setCoords({ lat: "", lng: "", accuracy: null });
    setArea("");
    setCity("");
    setLookingUp(false);
    setAddress("");
    setAddressSearch("idle");
    setDetails(EMPTY_DETAILS);
    setAreaEdited(false);
  };

  // `printed` = area/city read from the photo's stamp; it wins over the map lookup when present.
  const fillFrom = async (next, lat, lng, accuracy, kind, printed = null) => {
    if (fileRef.current !== next) return;
    setCoords({ lat: lat.toFixed(6), lng: lng.toFixed(6), accuracy });
    setLocStatus(kind);
    setArea(printed?.area || "");
    setCity(printed?.city || "");
    setDetails(printed?.area || printed?.city ? stampDetails(printed) : EMPTY_DETAILS);
    if ((printed?.area && printed?.city) || printed?.skipLookup) return;
    setLookingUp(true);
    try {
      const found = await lookupArea(lat, lng);
      if (fileRef.current !== next || !found) return;
      setArea((current) => current || found.area || "");
      setCity((current) => current || found.city || "");
      setDetails((current) => mergeDetails(current, { ...found, roadSource: found.road ? "address_lookup" : "" }));
    } catch {
      /* lookup unavailable: the boxes stay editable */
    } finally {
      if (fileRef.current === next) setLookingUp(false);
    }
  };

  // Decide the location for a new photo (no artificial wait: done as soon as it is read):
  //   1. GPS data saved in the photo (EXIF)                  -> exact coordinates
  //   2. the location printed on the photo, read with OCR    -> GPS Map Camera-style stamps; its area and
  //      city are used even when EXIF coordinates exist (the printed address is more precise than a map lookup)
  //   3. none of these                                       -> ask for the address (prefilled from the stamp)
  // This device's own GPS is NOT used automatically: it is where the phone or laptop is now, not where the
  // photo was taken. The user can still choose it with "Use my current location".
  const locate = async (next) => {
    clearLocation();
    setLocScan(true);
    setLocStatus("reading");
    try {
      const fromExif = await readExifGps(next);
      if (fileRef.current !== next) return;
      if (fromExif) {
        // Coordinates are ready now; the printed area/city (if any) is read in the background.
        fillFrom(next, fromExif.lat, fromExif.lng, null, "photo", { area: "", city: "", skipLookup: true });
        setLocScan(false);
        let stamp = null;
        try { stamp = await readStampedLocationWithin(next); } catch { stamp = null; }
        if (fileRef.current !== next) return;
        if (stamp?.area || stamp?.city) {
          setArea(stamp.area || ""); setCity(stamp.city || "");
          setDetails(stampDetails(stamp));
        } else {
          fillFrom(next, fromExif.lat, fromExif.lng, null, "photo");   // map lookup for area/city
        }
        return;
      }
      setLocStatus("ocr-reading");
      let stamp = null;
      try {
        stamp = await readStampedLocationWithin(next);
      } catch {
        stamp = null; // OCR unavailable (e.g. offline)
      }
      if (fileRef.current !== next) return;
      if (stamp?.lat != null) {
        fillFrom(next, stamp.lat, stamp.lng, null, "ocr", stamp);
        return;
      }
      setLocStatus("manual");
      if (stamp) {
        setArea(stamp.area || "");
        setCity(stamp.city || "");
        setDetails(stampDetails(stamp));
        if (stamp.address) setAddress(stamp.address);   // "Find coordinates" can work from the printed address
      }
    } finally {
      if (fileRef.current === next) setLocScan(false);
    }
  };

  // Only when the user asks: the location of this device right now (they are standing at the damage).
  const useDeviceLocation = async () => {
    const current = file;
    setLocStatus("gps-reading");
    try {
      const here = await requestCurrentPosition({ timeout: 12000 });
      if (fileRef.current !== current) return;
      fillFrom(current, here.lat, here.lng, here.accuracy, "gps");
    } catch {
      if (fileRef.current === current) setLocStatus("manual");
    }
  };

  // Turn the typed address into coordinates (and area/city when they are still empty).
  const findAddress = async () => {
    if (!address.trim() || addressSearch === "searching") return;
    setAddressSearch("searching");
    try {
      const found = await geocodeAddress(address);
      if (!found) {
        setAddressSearch("notfound");
        return;
      }
      setCoords({ lat: found.lat.toFixed(6), lng: found.lng.toFixed(6), accuracy: null });
      setArea((current) => current || found.area || "");
      setCity((current) => current || found.city || "");
      setDetails((current) => mergeDetails(current, {
        road: roadFromArea(found.area, true), roadSource: roadFromArea(found.area, true) ? "address_lookup" : "",
        fullAddress: address.trim(),
      }));
      setAddressSearch("found");
    } catch {
      setAddressSearch("failed");
    }
  };

  const chooseFile = (next) => {
    if (!next || scanning) return;
    if (!next.type.startsWith("image/")) {
      setError("Choose an image file (JPG, PNG or WEBP).");
      return;
    }
    if (next.size > MAX_BYTES) {
      setError("That image is larger than 12 MB. Choose a smaller one.");
      return;
    }
    clearReport();
    fileRef.current = next;
    setFile(next);
    setPreview((current) => {
      if (current) URL.revokeObjectURL(current);
      return URL.createObjectURL(next);
    });
    locate(next);
  };

  const analyze = useCallback(async () => {
    if (!file || analyzingRef.current || locScan) return; // blocks double clicks and Enter-key repeats
    analyzingRef.current = true;
    const controller = new AbortController();
    abortRef.current = controller;
    setStatus("analyzing");
    setError(null);
    // The scan stays on screen for at least MIN_SCAN_MS, however quickly the model answers.
    const started = Date.now();
    const settle = () => new Promise((resolve) => setTimeout(resolve, Math.max(0, MIN_SCAN_MS - (Date.now() - started))));
    try {
      let analysis;
      try {
        analysis = await analyzeRoadImage(file, { location: placeName, signal: controller.signal });
      } catch (analysisError) {
        if (analysisError?.name !== "AbortError") await settle();
        throw analysisError;
      }
      await settle();
      if (controller.signal.aborted) return;
      // Open the result page; the location is fixed from here on.
      // Road hint: what the user typed wins over what was read or looked up (recorded as user_entered).
      const typedRoad = areaEdited ? roadFromArea(area) : "";
      const locationDetails = {
        ...details,
        road: typedRoad || details.road,
        roadSource: typedRoad ? "user_entered" : details.road ? details.roadSource : "",
        locality: details.locality,
        city: city.trim(),
        fullAddress: details.fullAddress || (locStatus === "manual" ? address.trim() : ""),
      };
      setAnalysisSession({
        file,
        result: analysis,
        reportId: newReportId(),
        analyzedAt: new Date(),
        coords,
        locStatus,
        area,
        city,
        address,
        placeName,
        confirmedLoc,
        locationDetails,
      });
      navigate("/upload/result");
    } catch (analysisError) {
      if (analysisError?.name === "AbortError") return;
      setError(analysisError?.message || "The image could not be analyzed.");
      setStatus("error");
    } finally {
      analyzingRef.current = false;
      abortRef.current = null;
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [file, placeName, locScan, coords, locStatus, area, city, address, details, areaEdited, navigate]);

  const reset = () => {
    if (busy) return;
    if (preview) URL.revokeObjectURL(preview);
    fileRef.current = null;
    setFile(null);
    setPreview(null);
    clearReport();
    clearLocation();
    setLocStatus("idle");
    setLocScan(false);
  };

  return (
    <PageShell>
      <div className="relative isolate">
        <RoadBackdrop />

        <PageIntro
          label="Road inspection"
          title="Inspect a road from one photo."
          description="Upload a photo of the road surface to detect damage and score its condition."
          actions={<AnalyzeModeTabs />}
        />

        <div className="mt-10 grid gap-6 lg:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
          {/* Photo */}
          <div className="rw-card rounded-[28px] p-5 text-card-foreground sm:p-6">
            <input
              id="road-image-input"
              type="file"
              accept="image/*"
              className="peer sr-only"
              disabled={scanning}
              onChange={(event) => {
                chooseFile(event.target.files && event.target.files[0]);
                event.target.value = ""; // allow choosing the same file again
              }}
            />

            {preview ? (
              <div className="relative aspect-square overflow-hidden rounded-[22px] bg-[#1d2622]">
                <img
                  src={preview}
                  alt="Selected road"
                  className={`h-full w-full object-cover transition-[filter,transform] duration-500 ${scanning ? "scale-[1.03] blur-[4px]" : ""}`}
                />
                {scanning ? <RoadScanAnimation key={busy ? "analyze" : "locate"} mode={busy ? "analyze" : "locate"} /> : null}
              </div>
            ) : (
              <label
                htmlFor="road-image-input"
                onDragOver={(event) => {
                  event.preventDefault();
                  setDragging(true);
                }}
                onDragLeave={() => setDragging(false)}
                onDrop={(event) => {
                  event.preventDefault();
                  setDragging(false);
                  chooseFile(event.dataTransfer.files && event.dataTransfer.files[0]);
                }}
                className={`flex aspect-square cursor-pointer flex-col items-center justify-center gap-4 rounded-[22px] border border-dashed px-6 text-center transition-colors peer-focus-visible:outline peer-focus-visible:outline-2 peer-focus-visible:outline-offset-2 peer-focus-visible:outline-primary ${
                  dragging ? "border-primary bg-primary/10" : "border-primary/40 hover:border-primary"
                }`}
              >
                <motion.span
                  animate={reduceMotion ? undefined : { y: [0, -8, 0] }}
                  transition={{ duration: 2.4, repeat: Infinity, ease: "easeInOut" }}
                  className="flex h-16 w-16 items-center justify-center rounded-full bg-primary/10"
                >
                  <UploadCloud className="h-8 w-8 text-primary" aria-hidden="true" />
                </motion.span>
                <span className="text-lg font-medium">Drop a road photo here</span>
                <span className="text-sm text-muted-foreground">or click to browse · JPG, PNG or WEBP, up to 12 MB</span>
              </label>
            )}

            <p role="status" className="sr-only">
              {busy ? "Analyzing road image" : locScan ? "Reading the photo's location" : ""}
            </p>

          </div>

          {/* Location and actions */}
          <div className="space-y-6">
            <LocationPanel
              status={locStatus}
              lat={coords.lat}
              lng={coords.lng}
              area={area}
              city={city}
              lookingUp={lookingUp}
              onLatLng={(lat, lng) => setCoords({ lat, lng, accuracy: null })}
              address={address}
              onAddress={(value) => {
                setAddress(value);
                if (addressSearch !== "searching") setAddressSearch("idle");
              }}
              onFindAddress={findAddress}
              onUseDeviceLocation={useDeviceLocation}
              addressSearch={addressSearch}
              onArea={(value) => {
                setArea(value);
                setAreaEdited(true);
              }}
              onCity={setCity}
              disabled={busy}
            />
            <div>
            <div className="flex flex-wrap gap-3">
              <button
                type="button"
                onClick={analyze}
                disabled={!file || scanning}
                aria-busy={busy}
                className="inline-flex items-center justify-center gap-2 rounded-full bg-primary px-6 py-3 text-sm font-semibold text-primary-foreground transition hover:scale-[1.02] disabled:opacity-50"
              >
                {busy ? (
                  <>
                    <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                    Analyzing…
                  </>
                ) : (
                  <>
                    <ScanLine className="h-4 w-4" aria-hidden="true" />
                    Analyze road
                  </>
                )}
              </button>
              {file ? (
                <button
                  type="button"
                  onClick={reset}
                  disabled={scanning}
                  className="inline-flex items-center justify-center rounded-full border border-primary/40 px-6 py-3 text-sm font-semibold text-primary transition-colors hover:bg-primary/5 disabled:opacity-50"
                >
                  Start over
                </button>
              ) : null}
            </div>

            {error ? (
              <div role="alert" className="mt-5 rounded-[16px] bg-destructive/10 px-4 py-3 text-sm text-destructive">
                {status === "error" ? <p className="mb-1 font-semibold">The analysis didn't complete</p> : null}
                <p>{error}</p>
                {file && status === "error" ? (
                  <button type="button" onClick={analyze} className="mt-3 inline-flex items-center gap-2 font-semibold underline">
                    <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                    Try again
                  </button>
                ) : null}
              </div>
            ) : null}
            </div>
          </div>
        </div>

      </div>
    </PageShell>
  );
}
