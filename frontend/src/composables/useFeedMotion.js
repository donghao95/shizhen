import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue";
import { feedGestureIntent, updateFeedGesture } from "../utils/feedGesture.js";

export function useFeedMotion({ deck, getId, getNeighbor, canDecide, enabled = () => true, onNavigate, onDecision }) {
  const x = ref(0);
  const y = ref(0);
  const angle = ref(0);
  const scale = ref(1);
  const axis = ref("");
  const settling = ref(false);
  const dragging = ref(false);
  const boundary = ref("");
  const internalChange = ref(false);
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");
  let gesture = null;
  let animation = null;
  let animationVersion = 0;
  let suppressUntil = 0;
  let destroyed = false;
  const pointers = new Set();

  const busy = computed(() => dragging.value || settling.value);
  const action = computed(() => axis.value === "horizontal" && x.value ? x.value < 0 ? "delete" : "archive" : "");
  const progress = computed(() => Math.min(1, Math.abs(x.value) / Math.max(1, (deck.value?.clientWidth || 1) * .32)));
  const armed = computed(() => Boolean(action.value && progress.value >= 1 && canDecide()));
  const style = computed(() => ({
    "--feed-x": `${x.value}px`, "--feed-y": `${y.value}px`, "--feed-angle": `${angle.value}deg`,
    "--feed-scale": scale.value, "--feed-reveal": action.value ? progress.value : 0,
  }));

  function paint(dx = 0, dy = 0, rotation = 0, zoom = 1) {
    x.value = dx; y.value = dy; angle.value = reduced.matches ? 0 : rotation; scale.value = zoom;
  }
  function reset() {
    paint(); axis.value = ""; boundary.value = ""; dragging.value = false; settling.value = false;
  }
  function abortAnimation() {
    animationVersion += 1;
    if (!animation) return;
    clearTimeout(animation.timer);
    animation.resolve(false);
    animation = null;
  }
  function releaseCapture(id) {
    if (deck.value?.hasPointerCapture?.(id)) deck.value.releasePointerCapture(id);
  }
  function cancel() {
    if (gesture || busy.value) suppressUntil = Date.now() + 450;
    const id = gesture?.id;
    gesture = null;
    if (id !== undefined) releaseCapture(id);
    abortAnimation(); reset();
  }
  async function animate(dx, dy, rotation = 0) {
    abortAnimation();
    const version = animationVersion;
    dragging.value = false;
    settling.value = true;
    await nextTick();
    if (destroyed || !settling.value || version !== animationVersion) return false;
    void deck.value?.offsetWidth;
    paint(dx, dy, rotation, dx ? .98 : 1);
    return new Promise(resolve => {
      animation = { resolve, timer: window.setTimeout(() => { animation = null; resolve(true); }, reduced.matches ? 90 : 280) };
    });
  }
  async function rebound() {
    if (await animate(0, 0)) reset();
  }
  async function navigate(delta) {
    if (busy.value || gesture || !getNeighbor(delta)) return;
    const id = getId();
    const target = getNeighbor(delta)?.video_id;
    axis.value = "vertical";
    if (!await animate(0, -delta * deck.value.clientHeight)) return;
    if (getId() !== id || getNeighbor(delta)?.video_id !== target) { reset(); return; }
    internalChange.value = true;
    try { await onNavigate(delta); await nextTick(); }
    finally { internalChange.value = false; reset(); }
  }
  async function decide(kind, expectedId = getId()) {
    if (busy.value || gesture || !canDecide() || getId() !== expectedId) return;
    axis.value = "horizontal";
    const direction = kind === "delete" ? -1 : 1;
    if (!await animate(direction * deck.value.clientWidth * 1.4, 8, direction * 6)) return;
    if (getId() !== expectedId || !canDecide()) { reset(); return; }
    internalChange.value = true;
    try {
      // Start the existing action without blocking browsing on long filesystem IO.
      onDecision(kind, expectedId);
      await nextTick();
    } finally { internalChange.value = false; reset(); }
  }
  async function enterFrom(direction) {
    if (!direction || destroyed) return;
    cancel();
    axis.value = "horizontal";
    paint(direction * (deck.value?.clientWidth || 1) * 1.4, 8, direction * 6, .98);
    await nextTick();
    if (await animate(0, 0)) reset();
  }
  function consumeClick() {
    if (Date.now() < suppressUntil || busy.value) return true;
    return false;
  }
  function onPointerDown(event) {
    pointers.add(event.pointerId);
    if (!event.isPrimary || pointers.size > 1) { onCancel(); return; }
    if (event.pointerType !== "touch" || !enabled() || busy.value || gesture) return;
    if (event.target.closest("button:not(.feed-play-overlay), input, select, textarea, .feed-tutorial")) return;
    const rect = deck.value.getBoundingClientRect();
    // Reserve edge gestures for the OS without shrinking the visible video.
    if (event.clientX - rect.left < 32 || rect.right - event.clientX < 32) return;
    gesture = { id: event.pointerId, x: event.clientX, y: event.clientY, width: rect.width, height: rect.height,
      t: performance.now(), videoId: getId(), dx: 0, dy: 0, axis: null };
    deck.value.setPointerCapture?.(event.pointerId);
  }
  function onPointerMove(event) {
    if (!gesture || gesture.id !== event.pointerId) return;
    updateFeedGesture(gesture, event.clientX, event.clientY);
    const g = gesture;
    if (g.axis === "cancel") {
      if (dragging.value) { dragging.value = false; void rebound(); }
      return;
    }
    if (!g.axis) return;
    dragging.value = true;
    axis.value = g.axis;
    if (g.axis === "horizontal") {
      paint(g.dx, Math.max(-14, Math.min(14, g.dy * .12)), g.dx / g.width * 6, 1 - Math.min(1, Math.abs(g.dx) / g.width) * .035);
    } else {
      const delta = g.dy < 0 ? 1 : -1;
      const edge = !getNeighbor(delta);
      boundary.value = edge ? delta > 0 ? "已是最后一条" : "已是第一条" : "";
      paint(0, edge ? Math.sign(g.dy) * Math.min(55, Math.abs(g.dy) * .2) : g.dy);
    }
  }
  function onPointerUp(event) {
    pointers.delete(event.pointerId);
    if (!gesture || gesture.id !== event.pointerId) return;
    onPointerMove(event);
    const g = gesture;
    gesture = null;
    releaseCapture(g.id);
    if (Math.max(Math.abs(g.dx), Math.abs(g.dy)) > 10) suppressUntil = Date.now() + 450;
    if (settling.value) return;
    dragging.value = false;
    const intent = feedGestureIntent(g, { videoId: getId(), canDecide: canDecide(), previous: getNeighbor(-1), next: getNeighbor(1), now: performance.now() });
    if (intent === "next" || intent === "previous") void navigate(intent === "next" ? 1 : -1);
    else if (intent) void decide(intent, g.videoId);
    else if (g.axis) void rebound();
    else reset();
  }
  function onCancel(event) {
    if (event?.pointerId !== undefined) pointers.delete(event.pointerId);
    if (!gesture) return;
    const id = gesture.id;
    gesture = null;
    releaseCapture(id);
    suppressUntil = Date.now() + 450;
    if (!settling.value) void rebound();
  }
  const forgetPointer = event => pointers.delete(event.pointerId);
  window.addEventListener("pointerup", forgetPointer);
  window.addEventListener("pointercancel", forgetPointer);
  window.addEventListener("resize", onCancel);
  window.addEventListener("blur", onCancel);
  watch(getId, () => { if (!internalChange.value) cancel(); });
  onBeforeUnmount(() => {
    destroyed = true; cancel(); pointers.clear();
    window.removeEventListener("pointerup", forgetPointer);
    window.removeEventListener("pointercancel", forgetPointer);
    window.removeEventListener("resize", onCancel);
    window.removeEventListener("blur", onCancel);
  });
  return { x, y, axis, busy, dragging, settling, action, progress, armed, style, boundary, navigate, decide,
    enterFrom, cancel, consumeClick, onPointerDown, onPointerMove, onPointerUp, onCancel };
}
