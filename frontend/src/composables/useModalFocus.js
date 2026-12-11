import { nextTick, onBeforeUnmount, watch } from "vue";

const FOCUSABLE_SELECTOR = [
  "a[href]",
  "button:not(:disabled)",
  "input:not(:disabled):not([type='hidden'])",
  "select:not(:disabled)",
  "textarea:not(:disabled)",
  "[tabindex]:not([tabindex='-1'])",
].join(",");

// 叠层弹窗（如回收站内嵌确认框）只有栈顶拦截 Tab 并负责恢复自身焦点。
const activeModalStack = [];

function getFocusableElements(container) {
  if (!container) return [];
  return Array.from(container.querySelectorAll(FOCUSABLE_SELECTOR)).filter(
    (el) => el.offsetParent !== null || el.getClientRects().length > 0,
  );
}

function onDocumentKeydown(event) {
  if (event.key !== "Tab" || !activeModalStack.length) return;
  const top = activeModalStack[activeModalStack.length - 1];
  const card = top.cardRef.value;
  if (!card) return;

  const focusables = getFocusableElements(card);
  if (!focusables.length) {
    event.preventDefault();
    card.focus();
    return;
  }

  const first = focusables[0];
  const last = focusables[focusables.length - 1];
  const active = document.activeElement;

  if (!card.contains(active)) {
    event.preventDefault();
    (event.shiftKey ? last : first).focus();
    return;
  }

  if (event.shiftKey) {
    if (active === first || active === card) {
      event.preventDefault();
      last.focus();
    }
  } else if (active === last) {
    event.preventDefault();
    first.focus();
  }
}

let listenerAttached = false;
function syncKeydownListener() {
  if (typeof document === "undefined") return;
  if (activeModalStack.length && !listenerAttached) {
    document.addEventListener("keydown", onDocumentKeydown);
    listenerAttached = true;
  } else if (!activeModalStack.length && listenerAttached) {
    document.removeEventListener("keydown", onDocumentKeydown);
    listenerAttached = false;
  }
}

export function useModalFocus(isOpen, cardRef) {
  const entry = { cardRef, restoreEl: null };

  function activate() {
    entry.restoreEl =
      typeof document !== "undefined" && document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
    if (!activeModalStack.includes(entry)) {
      activeModalStack.push(entry);
      syncKeydownListener();
    }
    nextTick(() => {
      if (!isOpen()) return;
      const card = cardRef.value;
      if (!card) return;
      const focusables = getFocusableElements(card);
      (focusables[0] || card).focus();
    });
  }

  function deactivate(restoreFocus = true) {
    const index = activeModalStack.indexOf(entry);
    if (index >= 0) {
      activeModalStack.splice(index, 1);
      syncKeydownListener();
    }
    const target = entry.restoreEl;
    entry.restoreEl = null;
    if (restoreFocus && target && target.isConnected && typeof target.focus === "function") {
      nextTick(() => {
        target.focus();
      });
    }
  }

  watch(
    isOpen,
    (open, prev) => {
      if (open && !prev) {
        activate();
      } else if (!open && prev) {
        deactivate(true);
      }
    },
    { immediate: true },
  );

  onBeforeUnmount(() => {
    deactivate(false);
  });
}
