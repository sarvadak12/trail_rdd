import test from "node:test";
import assert from "node:assert/strict";
import { createCollector, distanceMeters, mergeDetections, positionAt, prepareReview, reviewSummary } from "./liveDetection.js";

const det = (trackId, x = 0.4, { w = 0.2, confidence = 0.8, confirmed = true, type = "D40_pothole", y = 0.4 } = {}) =>
  ({ trackId, confirmed, confidence, type, box: { x, y, w, h: 0.2 } });

test("a defect that stays in view gives one finding, with its best frame", () => {
  const c = createCollector();
  assert.equal(c.add([det(1, 0.4, { confirmed: false })], { time: 1, id: "a" }), null);
  assert.equal(c.add([det(1)], { time: 2, id: "a" }).isNew, true);
  assert.equal(c.add([det(1)], { time: 3, id: "b" }), null);                       // not better
  const better = c.add([det(1, 0.3, { w: 0.4 })], { time: 4, id: "c" });
  assert.equal(better.isNew, false);
  assert.deepEqual([c.findings.length, c.findings[0].id, c.findings[0].time], [1, "a", 4]);
});

test("a new defect joins the photo that shows both, or gets its own", () => {
  const c = createCollector();
  c.add([det(1)], { time: 1, id: "a" });
  assert.equal(c.add([det(1), det(2, 0.7)], { time: 2, id: "b" }).isNew, false);
  assert.equal(c.findings[0].detections.length, 2);
  assert.equal(c.add([det(2, 0.7)], { time: 3, id: "c" }), null);                  // already photographed
  assert.equal(c.add([det(3)], { time: 4, id: "d" }).isNew, true);
  assert.equal(c.findings.length, 2);
});

test("numbers that start again after a reconnect are new defects", () => {
  const c = createCollector();
  c.add([det(1)], { time: 1, id: "a" });
  c.newConnection();
  assert.equal(c.add([det(1)], { time: 2, id: "b" }).isNew, true);
});

test("the list has a limit", () => {
  const c = createCollector({ max: 2 });
  [1, 2, 3].forEach((n) => c.add([det(n)], { time: n, id: `${n}` }));
  assert.equal(c.findings.length, 2);
  assert.equal(c.full, true);
});

test("position is taken between the fixes before and after the frame", () => {
  const fixes = [{ time: 1000, lat: 18, lng: 73, accuracy: 5 }, { time: 2000, lat: 18.001, lng: 73, accuracy: 9 }];
  const p = positionAt(fixes, 1500);
  assert.ok(Math.abs(p.lat - 18.0005) < 1e-9);
  assert.ok(Math.abs(p.accuracy - 7) < 1e-9);
  assert.equal(positionAt(fixes, 5000).lat, 18.001);
  assert.equal(positionAt(fixes, 60000), null);
  assert.equal(positionAt([], 1), null);
});

test("one photo per 50 m is ticked; poor or missing GPS is not", () => {
  const f = (id, time, quality) => ({ id, time, quality, tracks: [id], detections: [] });
  const fixes = [
    { time: 1000, lat: 18, lng: 73, accuracy: 5 }, { time: 2000, lat: 18.0002, lng: 73, accuracy: 5 },
    { time: 3000, lat: 18.002, lng: 73, accuracy: 5 }, { time: 4000, lat: 18.01, lng: 73, accuracy: 80 },
  ];
  assert.ok(distanceMeters(fixes[0], fixes[1]) < 50 && distanceMeters(fixes[0], fixes[2]) > 50);
  const items = prepareReview([f("a", 1000, 1), f("b", 2000, 2), f("c", 3000, 1), f("d", 4000, 9), f("e", 99999, 1)], fixes);
  assert.deepEqual(items.map((i) => i.selected), [false, true, true, false, false]);
  assert.deepEqual(items.map((i) => i.stretch), [1, 1, 2, 3, 4]);
  assert.match(items[0].note, /clearer photo/);
  assert.match(items[3].note, /±80 m/);
  assert.match(items[4].note, /No GPS/);
});

test("live boxes missing from the full analysis are kept and flagged", () => {
  const full = [{ ...det(null, 0.41), polygon: [[0, 0]] }];
  const out = mergeDetections([det(1, 0.4), det(2, 0.7, { confidence: 0.85, w: 0.1 }), det(3, 0.05, { confidence: 0.3 })], full);
  assert.deepEqual(out.map((d) => [d.liveOnly, d.include]), [[false, true], [true, true], [true, false]]);
  assert.equal(new Set(out.map((d) => d.id)).size, 3);
  assert.equal(reviewSummary([out[0]], () => "Pothole"),
    "Live camera inspection: 1 defect confirmed by the reporter (Pothole 80%).");
});
