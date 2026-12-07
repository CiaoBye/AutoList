import { storageGet, storageSet } from "./hooks";
import { runTransition, setTransitionOrigin } from "./transition";

export type Theme = "paper" | "jade" | "lacquer" | "darkroom";
export const THEMES: { id: Theme; name: string; tagline: string; dark: boolean; paper: string; accent: string }[] = [
  { id: "paper", name: "宣纸朱砂", tagline: "典籍与印章", dark: false, paper: "#f3ede0", accent: "#b3261e" },
  { id: "jade", name: "青绿山水", tagline: "卷轴与签条", dark: false, paper: "#eef1ea", accent: "#2f6f6a" },
  { id: "lacquer", name: "玄漆描金", tagline: "漆器与装裱", dark: true, paper: "#14110f", accent: "#d4a24c" },
  { id: "darkroom", name: "暗房红灯", tagline: "胶片与场记", dark: true, paper: "#120c0c", accent: "#e0453a" },
];
const THEME_KEY = "autolist-theme";
const LEGACY: Record<string, Theme> = { archive: "paper", cinema: "lacquer" };

export const readTheme = (): Theme => {
  const s = storageGet(THEME_KEY) || "";
  return THEMES.some((i) => i.id === s) ? (s as Theme) : (LEGACY[s] ?? "paper");
};

export const applyTheme = (theme: Theme, persist = false): void => {
  document.documentElement.dataset.theme = theme;
  const color = getComputedStyle(document.documentElement).getPropertyValue("--paper").trim();
  if (color) document.querySelector('meta[name="theme-color"]')?.setAttribute("content", color);
  if (persist) storageSet(THEME_KEY, theme);
};

export const switchTheme = (theme: Theme, origin: Element | null | undefined, update: () => void): void => {
  setTransitionOrigin(origin);
  runTransition("theme", () => { applyTheme(theme, true); update(); });
};
