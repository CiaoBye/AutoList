import type { ComponentChildren } from "preact";
import { useEffect, useState } from "preact/hooks";
import { storageGet, storageSet } from "../hooks";
import { href, type SettingsSection } from "../router";
import type { Theme } from "../theme";
import { Appearance } from "./settings/Appearance";
import { Backups } from "./settings/Backups";
import { useSettingsHealth, type SettingsHealth } from "./settings/health";
import { levelOf } from "./settings/logText";
import { Logs } from "./settings/Logs";
import { Overview } from "./settings/Overview";
import { Playlists } from "./settings/Playlists";
import { ProxySettings } from "./settings/Proxy";
import { Rules } from "./settings/Rules";
import { Services } from "./settings/Services";
import { Sites } from "./settings/Sites";
import { SyncSettings } from "./settings/Sync";

const SECTION_LABELS: Record<SettingsSection, string> = { overview: "概览", services: "往来", sync: "联动", sites: "站点", playlists: "编目", rules: "馆规", appearance: "外观", backups: "备份", logs: "诊断" };
const GROUPS: { label: string | null; items: SettingsSection[] }[] = [
  { label: null, items: ["overview"] },
  { label: "连接", items: ["services", "sync"] },
  { label: "内容", items: ["sites", "playlists", "rules"] },
  { label: "系统", items: ["appearance", "backups", "logs"] },
];

interface SectionState { tone: "ok" | "bad" | "warn"; mark?: string; text: string; signature?: string; }
const SEEN_KEY = "autolist.settings-seen";
const readSeen = (): Record<string, string> => { try { return JSON.parse(storageGet(SEEN_KEY) || "{}") as Record<string, string>; } catch { return {}; } };

const sectionState = (section: SettingsSection, health: SettingsHealth): SectionState | null => {
  if (section === "services") {
    if (!health.services.data) return null;
    return health.failingServices
      ? { tone: "bad", mark: String(health.failingServices), text: `${health.failingServices} 项异常`, signature: Object.entries(health.services.data).filter(([, i]) => i.configured !== false && !i.ok).map(([n]) => n).sort().join(",") }
      : { tone: "ok", text: "正常" };
  }
  if (section === "sites") {
    if (health.failingSites.length) return { tone: "bad", mark: String(health.failingSites.length), text: `${health.failingSites.length} 个失败`, signature: health.failingSites.map((s) => `${s.id}:${s.last_message || ""}`).sort().join("|") };
    if (health.emptySites.length) return { tone: "warn", mark: String(health.emptySites.length), text: `${health.emptySites.length} 个搜不到`, signature: `empty:${health.emptySites.map((s) => s.id).sort().join(",")}` };
    return null;
  }
  if (section === "appearance") return health.settings.data?.access_token_strength === "weak" ? { tone: "bad", mark: "!", text: "访问令牌强度不足", signature: "weak" } : null;
  if (section === "logs") {
    const errors = health.recentProblems.filter((ev) => levelOf(ev) === "ERROR");
    return errors.length ? { tone: "bad", mark: String(errors.length), text: `${errors.length} 条错误`, signature: errors.map((ev) => String(ev.ts)).sort().pop() } : null;
  }
  return null;
};

export function Settings({ section, onThemeChange }: { section: SettingsSection; onThemeChange: (theme: Theme) => void }) {
  const health = useSettingsHealth();
  const [seen, setSeen] = useState(readSeen);
  const currentSignature = section === "overview" ? undefined : sectionState(section, health)?.signature;
  useEffect(() => {
    if (section === "overview" || !currentSignature || seen[section] === currentSignature) return;
    const next = { ...seen, [section]: currentSignature };
    storageSet(SEEN_KEY, JSON.stringify(next));
    setSeen(next);
  }, [section, currentSignature]);

  const bodies: Record<SettingsSection, ComponentChildren> = {
    overview: <Overview health={health} />,
    services: <div class="settings-stack"><Services health={health} /><ProxySettings health={health} /></div>,
    sync: <SyncSettings />, sites: <Sites health={health} />, rules: <Rules />, playlists: <Playlists />,
    appearance: <Appearance onThemeChange={onThemeChange} />, backups: <Backups />, logs: <Logs />,
  };
  const isOverview = section === "overview";
  return (
    <main class={`page settings-page${isOverview ? " is-index" : ""}`}>
      <div class="page-head"><h1>馆务</h1></div>
      <div class="settings-layout">
        <nav class="settings-nav" aria-label="馆务分区">
          {GROUPS.map((group) => (
            <div key={group.label || "top"} class="settings-nav-group">
              {group.label ? <div class="settings-nav-heading">{group.label}</div> : null}
              <div class="settings-nav-items">
                {group.items.map((item) => {
                  const state = sectionState(item, health);
                  return (
                    <a key={item} class="settings-nav-link" href={href(item === "overview" ? "/settings" : `/settings/${item}`)} aria-current={section === item ? "page" : undefined}>
                      {item === "services" && state ? <span class={`dot dot-${state.tone}`} aria-hidden="true" /> : null}
                      <span class="settings-nav-label">{SECTION_LABELS[item]}</span>
                      {state?.mark && seen[item] !== state.signature ? <span class={`settings-nav-mark mark-${state.tone}`} aria-label={state.text}>{state.mark}</span> : null}
                      {state ? <span class={`settings-nav-state text-${state.tone}`}>{state.text}</span> : null}
                      <span class="settings-nav-chevron" aria-hidden="true">›</span>
                    </a>
                  );
                })}
              </div>
            </div>
          ))}
        </nav>
        <div class="settings-content" key={section}>
          {isOverview ? null : <a class="settings-back" href={href("/settings")}>‹ 设置</a>}
          {bodies[section]}
        </div>
      </div>
    </main>
  );
}
