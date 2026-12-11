import { computed, reactive } from "vue";

// Stable builds omit the experimental player chunk. Both the build and the
// server must explicitly opt in before any entry point or warming is enabled.
export const FEED_BUILD_ENABLED = import.meta.env.VITE_SHIZHEN_FEED === "1";
export const features = reactive({ feed: false, fnos_store: false });
export const feedAvailable = computed(() => FEED_BUILD_ENABLED && features.feed);
export function syncFeatures(value) {
  features.fnos_store = value?.fnos_store === true;
  features.feed = value?.feed === true;
}
