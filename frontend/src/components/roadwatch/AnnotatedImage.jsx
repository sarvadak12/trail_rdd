import { useState } from "react";
import { SEVERITY_COLORS } from "@/components/roadwatch/DetectionImage";
import { damageLabel } from "@/lib/roadwatch";

const FALLBACK = "#f97316";

// The five classes the models predict, worst first (codes from RDD2022).
const CLASSES = [
  { key: "pothole", code: "D40", label: "Pothole" },
  { key: "alligator_crack", code: "D20", label: "Alligator crack" },
  { key: "transverse_crack", code: "D10", label: "Transverse crack" },
  { key: "longitudinal_crack", code: "D00", label: "Longitudinal crack" },
  { key: "other_corruption", code: "D44", label: "Other corruption" },
];
const SEVERITY_RANK = { high: 3, medium: 2, low: 1 };
/** "D40_pothole" -> "pothole" (same rule as backend/scoring.py canonical()). */
const typeKey = (value) => String(value || "").trim().toLowerCase().replace(/[\s-]+/g, "_").replace(/^d\d+_/, "");
const colorOf = (item) => SEVERITY_COLORS[item?.severity] || FALLBACK;

function Toggle({ on, onChange, disabled, children, title }) {
  return (
    <button
      type="button"
      onClick={() => onChange(!on)}
      disabled={disabled}
      aria-pressed={on}
      title={title}
      className={`rounded-full px-3 py-1.5 text-xs font-semibold transition-colors disabled:cursor-not-allowed disabled:opacity-45 ${
        on ? "bg-primary text-primary-foreground" : "border border-primary/35 text-primary hover:bg-primary/5"
      }`}
    >
      {children}
    </button>
  );
}

/**
 * Analysed photo inside a square frame, shown at its real proportions so boxes and masks line up.
 * Boxes come from the detection model; masks (polygons) from a segmentation model when one is configured.
 *   detections: [{ box: {x,y,w,h} (0..1, top-left), polygon?: [[x,y],...], severity, type, confidence }]
 *   segments:   [{ polygon, severity?, label, confidence }]  (masks that matched no box)
 */
export default function AnnotatedImage({
  src, width, height, detections = [], segments = [], children = null,
  maskHint = true,  // false where missing masks do not mean that no segmentation model is configured
  showTable = true, // the result page shows the table separately, below the image
  activeType: controlledType, onActiveType,
}) {
  const [natural, setNatural] = useState(width && height ? { w: width, h: height } : null);
  const [showBoxes, setShowBoxes] = useState(true);
  const [showMasks, setShowMasks] = useState(true);
  const [ownType, setOwnType] = useState(null); // highlights every defect of one type
  const activeType = onActiveType ? controlledType ?? null : ownType;
  const setActiveType = onActiveType || setOwnType;

  const masks = [
    ...detections.map((d, i) => (Array.isArray(d.polygon) && d.polygon.length > 2 ? { ...d, key: `d${i}`, index: i } : null)).filter(Boolean),
    ...segments.map((s, i) => (Array.isArray(s.polygon) && s.polygon.length > 2 ? { ...s, key: `s${i}`, index: null } : null)).filter(Boolean),
  ];
  const hasMasks = masks.length > 0;
  const ratio = natural ? natural.w / natural.h : 1;

  return (
    <div>
      <div className="relative flex aspect-square items-center justify-center overflow-hidden rounded-[22px] bg-[#1d2622]">
        {/* blurred copy fills the square around photos that aren't square, without cropping them */}
        <img src={src} alt="" aria-hidden="true" className="absolute inset-0 h-full w-full scale-110 object-cover opacity-70 blur-2xl" />
        {/* inner box has the photo's own aspect ratio, so 0..1 coordinates map exactly */}
        <div
          className="relative max-h-full max-w-full shadow-[0_10px_40px_-10px_rgba(0,0,0,.6)]"
          style={ratio >= 1 ? { width: "100%", aspectRatio: `${ratio}` } : { height: "100%", aspectRatio: `${ratio}` }}
        >
          <img
            src={src}
            alt="Analysed road with detected damage"
            onLoad={(e) => setNatural({ w: e.currentTarget.naturalWidth, h: e.currentTarget.naturalHeight })}
            className="absolute inset-0 h-full w-full object-fill"
          />

          {showMasks && hasMasks ? (
            <svg viewBox="0 0 1 1" preserveAspectRatio="none" className="absolute inset-0 h-full w-full" aria-hidden="true">
              {masks.map((m) => {
                const c = colorOf(m);
                const dim = activeType != null && typeKey(m.type ?? m.label) !== activeType;
                return (
                  <polygon
                    key={m.key}
                    points={m.polygon.map(([x, y]) => `${x},${y}`).join(" ")}
                    fill={c}
                    fillOpacity={dim ? 0.12 : 0.38}
                    stroke={c}
                    strokeWidth="2"
                    vectorEffect="non-scaling-stroke"
                    strokeOpacity={dim ? 0.35 : 1}
                    style={{ transition: "fill-opacity 200ms, stroke-opacity 200ms" }}
                  />
                );
              })}
            </svg>
          ) : null}

          {showBoxes
            ? detections.map((d, i) => {
                if (!d.box) return null;
                const c = colorOf(d);
                const on = activeType != null && typeKey(d.type) === activeType;
                const dim = activeType != null && !on;
                return (
                  <span
                    key={d.id || i}
                    onMouseEnter={() => setActiveType(typeKey(d.type))}
                    onMouseLeave={() => setActiveType(null)}
                    onFocus={() => setActiveType(typeKey(d.type))}
                    onBlur={() => setActiveType(null)}
                    tabIndex={0}
                    aria-label={`${damageLabel(d.type, d.label)}${d.severity ? `, ${d.severity} severity` : ""}`}
                    className="absolute cursor-pointer rounded-[6px] border-2 outline-none transition-opacity duration-200"
                    style={{
                      left: `${d.box.x * 100}%`,
                      top: `${d.box.y * 100}%`,
                      width: `${d.box.w * 100}%`,
                      height: `${d.box.h * 100}%`,
                      borderColor: c,
                      opacity: dim ? 0.3 : 1,
                      boxShadow: on ? `0 0 0 3px ${c}55` : "none",
                    }}
                  >
                    {/* numbered badge always; full label while pointed at, so labels never pile up */}
                    <span
                      className="absolute -left-2.5 -top-2.5 flex h-5 w-5 items-center justify-center rounded-full text-[10px] font-bold shadow"
                      style={{ background: c, color: d.severity === "low" ? "#2b2300" : "#fff" }}
                    >
                      {i + 1}
                    </span>
                    {on ? (
                      <span
                        className="absolute -top-8 left-3 z-10 whitespace-nowrap rounded-full px-2.5 py-1 text-[11px] font-semibold shadow"
                        style={{ background: c, color: d.severity === "low" ? "#2b2300" : "#fff" }}
                      >
                        {damageLabel(d.type, d.label)}
                        {typeof d.confidence === "number" ? ` · ${Math.round(d.confidence * 100)}%` : ""}
                        {d.severity ? ` · ${d.severity}` : ""}
                      </span>
                    ) : null}
                  </span>
                );
              })
            : null}
        </div>
        {children}
      </div>

      <div className="mt-3 flex flex-wrap items-center gap-2">
        <Toggle on={showBoxes} onChange={setShowBoxes} disabled={!detections.some((d) => d.box)}>Boxes</Toggle>
        <Toggle
          on={showMasks && hasMasks}
          onChange={setShowMasks}
          disabled={!hasMasks}
          title={hasMasks ? undefined : "Shown when a segmentation model is configured on the backend"}
        >
          Segmentation
        </Toggle>
        <span className="text-xs text-muted-foreground">
          {detections.length
            ? `${detections.length} ${detections.length === 1 ? "defect" : "defects"} found`
            : "No damage detected"}
          {maskHint && !hasMasks && detections.length ? " · segmentation masks appear once a segmentation model is added" : ""}
        </span>
      </div>

      {showTable ? <div className="mt-4"><DamageTable detections={detections} activeType={activeType} onActiveType={setActiveType} /></div> : null}
    </div>
  );
}


/** Table of the damage types found in the photo; pointing at a row highlights that type's boxes. */
export function DamageTable({ detections = [], activeType = null, onActiveType = () => {} }) {
  // Known types first (worst first), then any type the model returned that isn't in the table.
  const presentKeys = [...new Set(detections.map((d) => typeKey(d.type)))];
  const presentClasses = [
    ...CLASSES.filter((cls) => presentKeys.includes(cls.key)),
    ...presentKeys
      .filter((k) => k && !CLASSES.some((cls) => cls.key === k))
      .map((k) => ({ key: k, code: "", label: k.replace(/_/g, " ").replace(/^\w/, (ch) => ch.toUpperCase()) })),
  ];
  return (
    <div className="overflow-hidden rounded-[16px] border border-border/60" role="table" aria-label="Damage found">
        <div role="row" className="grid grid-cols-[1fr_auto_auto_auto] gap-x-4 bg-muted/60 px-4 py-2 text-[11px] font-semibold text-muted-foreground">
          <span role="columnheader">Damage type</span>
          <span role="columnheader" className="w-12 text-right">Found</span>
          <span role="columnheader" className="w-12 text-right">Best</span>
          <span role="columnheader" className="w-[76px] text-right">Severity</span>
        </div>
        {presentClasses.length === 0 ? (
          <div className="border-t border-border/50 px-4 py-3 text-sm text-muted-foreground">No road damage was detected in this photo.</div>
        ) : null}
        {presentClasses.map((cls) => {
          const found = detections.filter((d) => typeKey(d.type) === cls.key);
          const count = found.length;
          const best = count ? Math.max(...found.map((d) => d.confidence ?? 0)) : null;
          const worst = count ? found.reduce((w, d) => ((SEVERITY_RANK[d.severity] || 0) > (SEVERITY_RANK[w?.severity] || 0) ? d : w), found[0]) : null;
          const c = worst ? colorOf(worst) : "hsl(var(--muted-foreground))";
          return (
            <div
              key={cls.key}
              role="row"
              tabIndex={count ? 0 : -1}
              onMouseEnter={() => count && onActiveType(cls.key)}
              onMouseLeave={() => onActiveType(null)}
              onFocus={() => count && onActiveType(cls.key)}
              onBlur={() => onActiveType(null)}
              className={`grid grid-cols-[1fr_auto_auto_auto] items-center gap-x-4 border-t border-border/50 px-4 py-2.5 text-sm outline-none transition-colors ${
                activeType === cls.key ? "bg-accent" : ""
              } ${count ? "" : "text-muted-foreground"}`}
            >
              <span role="cell" className="flex min-w-0 items-center gap-2.5">
                <span className="h-2.5 w-2.5 shrink-0 rounded-full" style={{ background: count ? c : "transparent", border: count ? "none" : "1.5px solid currentColor" }} />
                <span className={`truncate ${count ? "font-semibold" : ""}`}>{cls.label}</span>
              </span>
              <span role="cell" className="w-12 text-right font-semibold tabular-nums">{count}</span>
              <span role="cell" className="w-12 text-right tabular-nums">{best != null ? `${Math.round(best * 100)}%` : "—"}</span>
              <span role="cell" className="w-[76px] text-right">
                {worst?.severity ? (
                  <span className="rounded-full px-2 py-0.5 text-xs font-semibold capitalize" style={{ background: `${c}22`, color: c }}>
                    {worst.severity}
                  </span>
                ) : (
                  <span className="text-xs">—</span>
                )}
              </span>
            </div>
          );
        })}
      </div>
  );
}
