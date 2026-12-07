import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import { closeFilmHooks, openFilmHooks, runTransition } from "./transition";

export type RouteName = "home" | "films" | "pick" | "downloads" | "complete" | "timeline" | "settings" | "not_found";
export type SettingsSection = "overview" | "services" | "sites" | "playlists" | "rules" | "appearance" | "backups" | "logs" | "sync";
export const SETTINGS_SECTIONS: Exclude<SettingsSection, "overview">[] = ["services", "sync", "sites", "playlists", "rules", "appearance", "backups", "logs"];
export interface Route { name: RouteName; filmId: number | null; section: SettingsSection | null; query: URLSearchParams; }

export const parseRoute = (hash: string): Route => {
  const [pathPart, queryPart = ""] = (hash.replace(/^#/, "") || "/").split("?", 2);
  const [first, second] = pathPart.split("/").filter(Boolean);
  const base = { filmId: null, section: null, query: new URLSearchParams(queryPart) };
  if (!first) return { name: "home", ...base };
  if (first === "films") {
    const filmId = second && /^\d+$/.test(second) ? Number(second) : null;
    return { ...base, name: second && filmId === null ? "not_found" : "films", filmId };
  }
  if (first === "settings") {
    if (!second) return { ...base, name: "settings", section: "overview" };
    const section = SETTINGS_SECTIONS.find((i) => i === second) ?? null;
    return { ...base, name: section ? "settings" : "not_found", section };
  }
  if ((first === "pick" || first === "downloads" || first === "complete" || first === "timeline") && !second) return { ...base, name: first };
  return { ...base, name: "not_found" };
};

export const href = (path: string, query?: Record<string, string | number | null | undefined>): string => {
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(query || {})) if (v !== null && v !== undefined && v !== "") params.set(k, String(v));
  const text = params.toString();
  return `#${path}${text ? `?${text}` : ""}`;
};

export const navigate = (target: string, replace = false): void => {
  window.history[replace ? "replaceState" : "pushState"](null, "", target);
  window.dispatchEvent(new HashChangeEvent("hashchange"));
};

const transitionFor = (from: Route, to: Route) => {
  if (from.name === to.name && from.filmId !== to.filmId) {
    if (to.filmId !== null && from.filmId === null) return { kind: "film" as const, hooks: openFilmHooks(to.filmId) };
    if (to.filmId === null && from.filmId !== null) return { kind: "film" as const, hooks: closeFilmHooks(from.filmId) };
    return { kind: "film" as const, hooks: {} };
  }
  if (from.name !== to.name || from.section !== to.section) return { kind: to.filmId !== null ? ("film" as const) : ("page" as const), hooks: to.filmId !== null ? openFilmHooks(to.filmId) : {} };
  return null;
};

export const useRoute = (): Route => {
  const [route, setRoute] = useState(() => parseRoute(window.location.hash));
  const current = useRef(route);
  const rendered = useRef<(() => void) | null>(null);
  const lastHash = useRef(window.location.hash);
  useLayoutEffect(() => { current.current = route; rendered.current?.(); rendered.current = null; }, [route]);
  useEffect(() => {
    const update = () => {
      if (window.location.hash === lastHash.current) return;
      lastHash.current = window.location.hash;
      const next = parseRoute(window.location.hash);
      const t = transitionFor(current.current, next);
      if (!t) { setRoute(next); return; }
      runTransition(t.kind, () => new Promise<void>((resolve) => { rendered.current = resolve; window.setTimeout(resolve, 400); setRoute(next); }), t.hooks);
    };
    window.addEventListener("hashchange", update);
    window.addEventListener("popstate", update);
    return () => { window.removeEventListener("hashchange", update); window.removeEventListener("popstate", update); };
  }, []);
  return route;
};
