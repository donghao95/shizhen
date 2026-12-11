import assert from "node:assert/strict";
import test from "node:test";
import { feedGestureIntent, updateFeedGesture } from "../src/utils/feedGesture.js";

const gesture = () => ({ x: 180, y: 400, width: 360, height: 800, t: 0, videoId: "a", dx: 0, dy: 0, axis: null });
const context = { videoId: "a", canDecide: true, previous: {}, next: {}, now: 1000 };
test("horizontal decisions require distance even with a very fast flick", () => {
  const g = gesture();
  updateFeedGesture(g, 140, 400);
  assert.equal(feedGestureIntent(g, { ...context, now: 1 }), null);
  updateFeedGesture(g, 60, 400);
  assert.equal(feedGestureIntent(g, context), "delete");
});
test("dragging back below the threshold abandons the decision", () => {
  const g = gesture(); updateFeedGesture(g, 310, 400); updateFeedGesture(g, 220, 400);
  assert.equal(feedGestureIntent(g, context), null);
});
test("crossing the center cannot change a delete gesture into archive", () => {
  const g = gesture(); updateFeedGesture(g, 60, 400); updateFeedGesture(g, 320, 400);
  assert.equal(feedGestureIntent(g, context), null);
});
test("ambiguous diagonal drags never acquire a later destructive axis", () => {
  const g = gesture(); updateFeedGesture(g, 130, 350); updateFeedGesture(g, 20, 380);
  assert.equal(feedGestureIntent(g, context), null);
});
test("turning a horizontal drag into vertical motion cancels it", () => {
  const g = gesture(); updateFeedGesture(g, 90, 400); updateFeedGesture(g, 60, 200);
  assert.equal(feedGestureIntent(g, context), null);
});
test("changed identity and busy items cannot receive a decision", () => {
  const g = gesture(); updateFeedGesture(g, 310, 400);
  assert.equal(feedGestureIntent(g, { ...context, videoId: "b" }), null);
  assert.equal(feedGestureIntent(g, { ...context, canDecide: false }), null);
  assert.equal(feedGestureIntent(g, context), "archive");
});
test("a release at an ambiguous angle cannot commit a locked horizontal gesture", () => {
  const g = gesture(); updateFeedGesture(g, 220, 400); updateFeedGesture(g, 320, 510);
  assert.equal(feedGestureIntent(g, context), null);
});
test("vertical navigation respects first/last boundaries and permits deliberate flicks", () => {
  const g = gesture(); updateFeedGesture(g, 180, 325);
  assert.equal(feedGestureIntent(g, context), null);
  assert.equal(feedGestureIntent(g, { ...context, now: 100 }), "next");
  assert.equal(feedGestureIntent(g, { ...context, now: 100, next: null }), null);
  const back = gesture(); updateFeedGesture(back, 180, 580);
  assert.equal(feedGestureIntent(back, context), "previous");
  assert.equal(feedGestureIntent(back, { ...context, previous: null }), null);
});
