import type { ComponentChildren } from "preact";
import { useEffect, useState } from "preact/hooks";
import { api, ApiError } from "../../api";
import { useDirtyGuard, useToast } from "../../hooks";
import type { ProviderStatus, RuntimeSettings } from "../../types";
import { dotClass, serviceDetail, type SettingsHealth } from "./health";
import { DirtyNote, SectionHead, SecretField, TextField, useAction } from "./shared";
import { useSettingsDraft, type SettingsDraft } from "./useSettingsForm";

const saved = (s: RuntimeSettings, name: string) => (s[`${name}_configured`] ? "已保存" : "未设置");
const text = (d: SettingsDraft, name: string) => String(d.form[name] ?? "");
const tf = (d: SettingsDraft, name: string, label: string, extra: { placeholder?: string; type?: string; hint?: string; inputMode?: "numeric" | "url" | "text" } = {}) => (
  <TextField label={label} value={text(d, name)} onInput={(v) => d.set(name, v)} {...extra} />
);
const sf = (d: SettingsDraft, name: string, label: string, hint?: string) => (
  <SecretField label={label} value={text(d, name)} onInput={(v) => d.set(name, v)} configured={d.configured(name)} cleared={d.cleared.includes(name)} onToggleClear={() => d.toggleClear(name)} hint={hint} />
);

interface ServiceSpec {
  key: string; label: string; icon: string; provider?: string; fields: string[];
  summary: (s: RuntimeSettings) => string; body: (d: SettingsDraft) => ComponentChildren;
}

const SERVICES: ServiceSpec[] = [
  {
    key: "moviepilot", label: "MoviePilot", icon: "/assets/service-moviepilot.svg", provider: "moviepilot",
    fields: ["mp_base_url", "mp_api_key", "mp_timeout_seconds"],
    summary: (s) => `${s.mp_base_url || "未填写地址"} · API Key ${saved(s, "mp_api_key")} · 超时 ${s.mp_timeout_seconds} 秒`,
    body: (d) => <>{tf(d, "mp_base_url", "地址", { placeholder: "http://192.168.x.x:3000", inputMode: "url" })}{sf(d, "mp_api_key", "API Key")}{tf(d, "mp_timeout_seconds", "请求超时（秒）", { type: "number", hint: "同时用于 TMDB、Emby、Transmission 请求，3–300 秒" })}</>,
  },
  {
    key: "tmdb", label: "TMDB", icon: "/assets/service-tmdb.svg", provider: "tmdb",
    fields: ["tmdb_api_key", "tmdb_language", "mdblist_api_key"],
    summary: (s) => `API Key ${saved(s, "tmdb_api_key")} · 语言 ${s.tmdb_language || "zh-CN"} · MDBList ${saved(s, "mdblist_api_key")}`,
    body: (d) => <>{sf(d, "tmdb_api_key", "API Key / 读取令牌")}{tf(d, "tmdb_language", "语言", { placeholder: "zh-CN" })}{sf(d, "mdblist_api_key", "MDBList API Key（可选）", "公开的 MDBList 片单无需填写")}</>,
  },
  {
    key: "fanart", label: "Fanart.tv", icon: "/assets/service-fanart.svg", provider: "fanart",
    fields: ["fanart_api_key"],
    summary: (s) => `海报优先来源 · API Key ${saved(s, "fanart_api_key")}`,
    body: (d) => sf(d, "fanart_api_key", "Project API Key", "在 fanart.tv 登录后申请"),
  },
  {
    key: "emby", label: "Emby", icon: "/assets/service-emby.svg", provider: "emby",
    fields: ["emby_base_url", "emby_api_key"],
    summary: (s) => `${s.emby_base_url || "未填写地址"} · API Key ${saved(s, "emby_api_key")}`,
    body: (d) => <>{tf(d, "emby_base_url", "地址", { placeholder: "http://192.168.x.x:8096", inputMode: "url" })}{sf(d, "emby_api_key", "API Key")}</>,
  },
  {
    key: "transmission", label: "Transmission", icon: "/assets/service-transmission.svg", provider: "transmission",
    fields: ["tr_base_url", "tr_username", "tr_password"],
    summary: (s) => `${s.tr_base_url || "未填写地址"} · 用户名${saved(s, "tr_username")} · 密码${saved(s, "tr_password")}`,
    body: (d) => <>{tf(d, "tr_base_url", "地址", { placeholder: "http://192.168.x.x:9091", inputMode: "url" })}{sf(d, "tr_username", "用户名")}{sf(d, "tr_password", "密码")}</>,
  },
  {
    key: "ai", label: "AI 辅助识别", icon: "/assets/service-ai.svg",
    fields: ["ai_base_url", "ai_api_key", "ai_model"],
    summary: (s) => (s.ai_base_url ? `${s.ai_base_url} · 模型 ${s.ai_model || "未填写"} · API Key ${saved(s, "ai_api_key")}` : "TMDB 找不到时用兼容 OpenAI 接口的模型纠正片名"),
    body: (d) => <>{tf(d, "ai_base_url", "接口地址", { placeholder: "https://api.example.com/v1", inputMode: "url" })}{sf(d, "ai_api_key", "API Key")}{tf(d, "ai_model", "模型")}</>,
  },
];

function statusBadge(spec: ServiceSpec, status: ProviderStatus | undefined, settings: RuntimeSettings) {
  if (!spec.provider) return settings.ai_base_url && settings.ai_api_key_configured ? <span class="badge st-in_library">已配置</span> : <span class="badge st-missing">未配置 · 可选</span>;
  if (!status) return <span class="badge st-unchecked">检测中</span>;
  if (status.ok) { const d = serviceDetail(spec.key, status); return <span class="badge st-in_library">{d === "连接正常" ? "正常" : `正常 · ${d}`}</span>; }
  return <span class={`badge ${status.configured === false ? "st-missing" : "st-issue"}`}>{status.configured === false ? "未配置" : "连接失败"}</span>;
}

function ServiceRow({ spec, health, status, testing, onTest, onDirty }: {
  spec: ServiceSpec; health: SettingsHealth; status: ProviderStatus | undefined; testing: boolean; onTest: () => Promise<void>; onDirty: (key: string, dirty: boolean) => void;
}) {
  const draft = useSettingsDraft(spec.fields, health.settings);
  const { busy, run } = useAction();
  const [open, setOpen] = useState(false);
  const settings = health.settings.data;
  useEffect(() => onDirty(spec.key, draft.dirty), [draft.dirty]);
  if (!settings) return null;
  const failed = Boolean(spec.provider && status && !status.ok && status.configured !== false);
  const dot = spec.provider ? dotClass(status) : settings.ai_base_url && settings.ai_api_key_configured ? "dot-ok" : "dot-off";
  const panelId = `service-${spec.key}`;
  return (
    <div class={`service-row${open ? " is-open" : ""}`}>
      <button class="service-row-head" type="button" aria-expanded={open} aria-controls={panelId} onClick={() => setOpen(!open)}>
        <span class="service-row-name"><span class={`dot ${dot}`} aria-hidden="true" /><img src={spec.icon} alt="" width="20" height="20" />{spec.label}</span>
        <span class="service-row-summary">{spec.summary(settings)}</span>
        {draft.dirty ? <span class="badge st-candidates">未保存</span> : statusBadge(spec, status, settings)}
        <span class="service-row-toggle">{open ? "收起" : "编辑"}</span>
      </button>
      {failed && !open ? <p class="service-row-error">{String(status?.message || "连接失败")}</p> : null}
      {open ? (
        <form id={panelId} class="service-row-body" onSubmit={(e) => { e.preventDefault(); void run(draft.save, `${spec.label} 已保存`, () => (spec.provider ? onTest() : undefined)); }}>
          {failed ? <p class="notice notice-bad service-row-notice">{String(status?.message || "连接失败")}</p> : null}
          <div class="field-grid">{spec.body(draft)}</div>
          <div class="service-row-actions">
            <DirtyNote dirty={draft.dirty} onReset={draft.reset} />
            {spec.provider ? <button class="btn" type="button" disabled={testing} title={draft.dirty ? "检测使用已保存的配置" : undefined} onClick={() => void onTest()}>{testing ? "检测中…" : "检测"}</button> : null}
            <button class="btn btn-primary" type="submit" disabled={busy || !draft.dirty}>{busy ? "保存中…" : `保存 ${spec.label}`}</button>
          </div>
        </form>
      ) : null}
    </div>
  );
}

export function Services({ health }: { health: SettingsHealth }) {
  const toast = useToast();
  const [overrides, setOverrides] = useState<Record<string, ProviderStatus>>({});
  const [testing, setTesting] = useState<string | null>(null);
  const [dirtyRows, setDirtyRows] = useState<string[]>([]);
  const statuses = { ...(health.services.data || {}), ...overrides };
  useDirtyGuard(dirtyRows.length > 0);

  const testOne = async (spec: ServiceSpec) => {
    if (!spec.provider) return;
    setTesting(spec.key);
    try {
      const response = await api<Record<string, ProviderStatus>>(`/api/settings/test?provider=${spec.provider}`, { method: "POST", timeoutMs: 45000 });
      setOverrides((cur) => ({ ...cur, ...response }));
      const item = response[spec.provider];
      toast.show(item?.ok ? `${spec.label}：连接正常` : `${spec.label}：${item?.message || "连接失败"}`);
    } catch (error) {
      toast.show(error instanceof ApiError ? error.message : "检测失败");
    } finally { setTesting(null); }
  };

  if (health.settings.error && !health.settings.data) return <div class="notice notice-bad" role="alert">设置读取失败：{health.settings.error.message}</div>;
  if (!health.settings.data) return <p class="muted">正在读取设置……</p>;
  const checked = health.checkedAt;
  return (
    <div class="settings-form">
      <SectionHead title="往来" actions={
        <>
          {checked ? <span class="muted section-meta">检测于 {String(checked.getHours()).padStart(2, "0")}:{String(checked.getMinutes()).padStart(2, "0")}</span> : null}
          <button class="btn" type="button" disabled={health.services.loading} onClick={() => { setOverrides({}); void health.services.reload(); }}>{health.services.loading ? "检测中…" : "全部重新检测"}</button>
        </>
      } />
      <div class="card service-list">
        {SERVICES.map((spec) => (
          <ServiceRow key={spec.key} spec={spec} health={health} status={spec.provider ? statuses[spec.provider] : undefined} testing={testing === spec.key} onTest={() => testOne(spec)} onDirty={(k, d) => setDirtyRows((cur) => (d ? (cur.includes(k) ? cur : [...cur, k]) : cur.filter((x) => x !== k)))} />
        ))}
      </div>
    </div>
  );
}
