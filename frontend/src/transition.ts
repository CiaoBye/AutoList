export type TransitionKind = "page" | "film" | "theme";
const FOCUS_NAME = "film-focus";
export const canTransition = (): boolean => typeof document.startViewTransition === "function" && !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
export const filmPoster = (filmId: number): HTMLElement | null => document.querySelector<HTMLElement>(`.film-card[data-film="${filmId}"] .poster`);

export const runTransition = (kind: TransitionKind, update: () => void | Promise<void>, hooks: { before?: () => void; after?: () => void } = {}): void => {
  if (!canTransition()) { void update(); return; }
  const root = document.documentElement;
  root.dataset.vt = kind;
  hooks.before?.();
  const transition = document.startViewTransition(async () => { await update(); hooks.after?.(); });
  transition.ready.catch(() => undefined);
  const cleanup = () => {
    if (root.dataset.vt === kind) delete root.dataset.vt;
    for (const el of document.querySelectorAll<HTMLElement>(`[style*="${FOCUS_NAME}"]`)) el.style.viewTransitionName = "";
  };
  transition.finished.then(cleanup, cleanup);
};

export const openFilmHooks = (filmId: number) => {
  const poster = filmPoster(filmId);
  return { before: () => { if (poster) poster.style.viewTransitionName = FOCUS_NAME; }, after: () => { if (poster) poster.style.viewTransitionName = ""; } };
};
export const closeFilmHooks = (filmId: number) => ({ after: () => { const p = filmPoster(filmId); if (p) p.style.viewTransitionName = FOCUS_NAME; } });

export const setTransitionOrigin = (origin: Element | null | undefined): void => {
  const root = document.documentElement;
  if (!origin) { root.style.removeProperty("--vt-x"); root.style.removeProperty("--vt-y"); return; }
  const r = origin.getBoundingClientRect();
  root.style.setProperty("--vt-x", `${Math.round(r.left + r.width / 2)}px`);
  root.style.setProperty("--vt-y", `${Math.round(r.top + r.height / 2)}px`);
};
