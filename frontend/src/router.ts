import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import { closeFilmHooks, openFilmHooks, runTransition } from "./transition";

/**
 * Hash 路由：#/、#/films、#/films/12?status=missing、#/downloads?state=stalled、#/settings（概览）、#/settings/sites。
 * 直接访问、刷新与浏览器前进后退都由 hash 本身恢复，服务端只需提供 /。
 */
export type RouteName = "home" | "films" | "pick" | "downloads" | "complete" | "timeline" | "settings" | "not_found";

export type SettingsSection = "overview" | "services" | "sites" | "playlists" | "rules" | "appearance" | "backups" | "logs" | "sync";

/** 可以直接出现在地址里的设置分区；概览就是 #/settings 本身。 */
export const SETTINGS_SECTIONS: Exclude<SettingsSection, "overview">[] = ["services", "sync", "sites", "playlists", "rules", "appearance", "backups", "logs"];

export interface Route {
  name: RouteName;
  filmId: number | null;
  section: SettingsSection | null;
  query: URLSearchParams;
}

export const parseRoute = (hash: string): Route => {
  const raw = hash.replace(/^#/, "") || "/";
  const [pathPart, queryPart = ""] = raw.split("?", 2);
  const segments = pathPart.split("/").filter(Boolean);
  const query = new URLSearchParams(queryPart);
  const [first, second] = segments;
  const base = { filmId: null, section: null, query };
  if (!first) return { name: "home", ...base };
  if (first === "films") {
    const filmId = second && /^\d+$/.test(second) ? Number(second) : null;
    return { ...base, name: second && filmId === null ? "not_found" : "films", filmId };
  }
  if (first === "settings") {
    if (!second) return { ...base, name: "settings", section: "overview" };
    const section = SETTINGS_SECTIONS.find((item) => item === second) ?? null;
    return { ...base, name: section ? "settings" : "not_found", section };
  }
  if ((first === "pick" || first === "downloads" || first === "complete" || first === "timeline") && !second) return { ...base, name: first };
  return { ...base, name: "not_found" };
};

export const href = (path: string, query?: Record<string, string | number | null | undefined>): string => {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query || {})) {
    if (value !== null && value !== undefined && value !== "") params.set(key, String(value));
  }
  const text = params.toString();
  return `#${path}${text ? `?${text}` : ""}`;
};

export const navigate = (target: string, replace = false): void => {
  if (replace) window.history.replaceState(null, "", target);
  else window.history.pushState(null, "", target);
  window.dispatchEvent(new HashChangeEvent("hashchange"));
};

/** 换了页面才做页面转场；同一书目里打开 / 关闭影片详情做海报展开；只改筛选、分页等查询参数时直接更新。 */
const transitionFor = (from: Route, to: Route) => {
  if (from.name === to.name && from.filmId !== to.filmId) {
    if (to.filmId !== null && from.filmId === null) return { kind: "film" as const, hooks: openFilmHooks(to.filmId) };
    if (to.filmId === null && from.filmId !== null) return { kind: "film" as const, hooks: closeFilmHooks(from.filmId) };
    // 详情之间直接切换：弹窗位置不变，内容交叉淡入。
    return { kind: "film" as const, hooks: {} };
  }
  if (from.name !== to.name || from.section !== to.section) {
    if (to.filmId !== null) return { kind: "film" as const, hooks: openFilmHooks(to.filmId) };
    return { kind: "page" as const, hooks: {} };
  }
  return null;
};

export const useRoute = (): Route => {
  const [route, setRoute] = useState(() => parseRoute(window.location.hash));
  const current = useRef(route);
  const rendered = useRef<(() => void) | null>(null);
  const lastHash = useRef(window.location.hash);
  // 新路由渲染进页面后才让转场拍新帧。
  useLayoutEffect(() => {
    current.current = route;
    rendered.current?.();
    rendered.current = null;
  }, [route]);
  useEffect(() => {
    const update = () => {
      // 浏览器后退会同时触发 popstate 与 hashchange，同一个地址只处理一次。
      if (window.location.hash === lastHash.current) return;
      lastHash.current = window.location.hash;
      const next = parseRoute(window.location.hash);
      const transition = transitionFor(current.current, next);
      if (!transition) {
        setRoute(next);
        return;
      }
      runTransition(
        transition.kind,
        () =>
          new Promise<void>((resolve) => {
            rendered.current = resolve;
            // 万一这次没有重新渲染，也不让转场一直等着。
            window.setTimeout(resolve, 400);
            setRoute(next);
          }),
        transition.hooks,
      );
    };
    window.addEventListener("hashchange", update);
    window.addEventListener("popstate", update);
    return () => {
      window.removeEventListener("hashchange", update);
      window.removeEventListener("popstate", update);
    };
  }, []);
  return route;
};
