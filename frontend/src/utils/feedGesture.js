// Gesture intent is separate from rendering and file operations.
export function updateFeedGesture(gesture, x, y) {
  gesture.dx = x - gesture.x;
  gesture.dy = y - gesture.y;
  const ax = Math.abs(gesture.dx);
  const ay = Math.abs(gesture.dy);
  if (!gesture.axis && Math.max(ax, ay) > 10) {
    if (ax >= ay * 1.4) {
      gesture.axis = "horizontal";
      gesture.direction = Math.sign(gesture.dx);
    } else if (ay >= ax * 1.4) gesture.axis = "vertical";
    else if (Math.max(ax, ay) > 24) gesture.axis = "cancel";
  }
  if (gesture.axis === "horizontal" && (
    gesture.dx * gesture.direction < -8 || ay > Math.max(40, ax * .85)
  )) gesture.axis = "cancel";
  return gesture;
}

export function feedGestureIntent(gesture, { videoId, canDecide, previous, next, now }) {
  if (gesture.videoId !== videoId) return null;
  const ax = Math.abs(gesture.dx);
  const ay = Math.abs(gesture.dy);
  if (gesture.axis === "horizontal") {
    if (!canDecide || ax < gesture.width * .32 || ax < ay * 1.4) return null;
    return gesture.dx < 0 ? "delete" : "archive";
  }
  if (gesture.axis === "vertical") {
    if (ay < ax * 1.4) return null;
    const velocity = ay / Math.max(1, now - gesture.t);
    if (ay < gesture.height * .18 && !(velocity > .65 && ay >= gesture.height * .08)) return null;
    if (gesture.dy < 0 && next) return "next";
    if (gesture.dy > 0 && previous) return "previous";
  }
  return null;
}
