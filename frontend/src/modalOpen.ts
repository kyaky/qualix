// Visibility-aware modal detection (GAP-A11Y-02).
//
// Panels such as Coding, Cases and Codebook stay mounted inside a [hidden]
// wrapper when another tab is active.  A dialog rendered inside such a hidden
// subtree must not make the rest of the application believe a modal is open
// on screen: keyboard reader shortcuts would otherwise be disabled until the
// hidden dialog is dismissed from its own tab.

function styleHides(el: Element): boolean {
  if (typeof window === "undefined" || typeof window.getComputedStyle !== "function") {
    return false;
  }
  let style: CSSStyleDeclaration | null = null;
  try {
    style = window.getComputedStyle(el);
  } catch {
    return false;
  }
  if (!style) return false;
  if (style.display === "none" || style.visibility === "hidden") return true;
  const contentVisibility = (style as CSSStyleDeclaration & { contentVisibility?: string })
    .contentVisibility;
  return contentVisibility === "hidden";
}

function nodeHidden(el: Element): boolean {
  // Layout-capable DOMs can answer the whole ancestor chain in one call
  // (display/visibility/content-visibility and [hidden]).
  const checkVisibility = (el as Element & {
    checkVisibility?: (opts?: Record<string, boolean>) => boolean;
  }).checkVisibility;
  if (typeof checkVisibility === "function") {
    try {
      if (!checkVisibility.call(el, { checkOpacity: false, checkVisibilityCSS: true })) {
        return true;
      }
    } catch {
      // fall through to the manual ancestor walk
    }
  }
  let cur: Element | null = el;
  while (cur) {
    if ((cur as Element & { hidden?: boolean }).hidden) return true;
    if (styleHides(cur)) return true;
    cur = cur.parentElement;
  }
  return false;
}

export function visibleModalOpen(root: ParentNode = document): boolean {
  if (!root || typeof root.querySelectorAll !== "function") return false;
  const nodes = root.querySelectorAll(
    ".modal-backdrop, [role='dialog'], [role='alertdialog']");
  for (const el of Array.from(nodes)) {
    if (!nodeHidden(el)) return true;
  }
  return false;
}

export function isHiddenSubtree(el: Element | null): boolean {
  return Boolean(el && nodeHidden(el));
}
