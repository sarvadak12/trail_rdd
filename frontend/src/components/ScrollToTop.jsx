import { useEffect } from "react";
import { useLocation, useNavigationType } from "react-router-dom";

const getHashId = (hash) => {
  const rawId = hash.slice(1);

  try {
    return decodeURIComponent(rawId);
  } catch {
    return rawId;
  }
};

/**
 * Scroll so a home-page section sits in the middle of the screen, below the fixed header.
 * The section's content (its first child) is measured, not its padding, so the heading and
 * cards are centred. Content taller than the screen starts just below the header instead.
 */
export function scrollToSection(element) {
  if (!element) return;
  const header = document.querySelector("header.fixed");
  const headerHeight = header ? header.offsetHeight : 0;
  const content = element.firstElementChild || element;
  const rect = content.getBoundingClientRect();
  const contentTop = rect.top + window.scrollY;
  const visible = window.innerHeight - headerHeight;
  const target =
    rect.height <= visible
      ? contentTop - headerHeight - (visible - rect.height) / 2
      : contentTop - headerHeight - 16;
  const reduceMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
  window.scrollTo({ top: Math.max(0, target), left: 0, behavior: reduceMotion ? "auto" : "smooth" });
}

export default function ScrollToTop() {
  const { pathname, hash, key } = useLocation();
  const navigationType = useNavigationType();

  useEffect(() => {
    if (navigationType === "POP") return;

    if (hash) {
      const id = getHashId(hash);
      const timer = window.setTimeout(() => {
        scrollToSection(document.getElementById(id));
      }, 50);
      return () => window.clearTimeout(timer);
    }

    window.scrollTo({ top: 0, left: 0, behavior: "instant" });
    // With a #section, `key` (new on every click) makes a repeated click on the same link scroll again.
    // Without one it is left out, so filter changes (?query) do not jump to the top.
  }, [pathname, hash, hash ? key : null, navigationType]);

  return null;
}
