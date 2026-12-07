export const SECRET_FIELDS = ["mp_api_key", "emby_api_key", "tmdb_api_key", "fanart_api_key", "mdblist_api_key", "cookiecloud_key", "cookiecloud_password", "ai_api_key", "tr_password"] as const;
export const KEEP_WHEN_BLANK_FIELDS = ["tr_username", "cookiecloud_url", "outbound_proxy_url"] as const;
export const TEXT_FIELDS = ["mp_base_url", "emby_base_url", "tmdb_language", "ai_base_url", "ai_model", "tr_base_url"] as const;
export const BOOLEAN_FIELDS = ["tmdb_proxy_enabled", "pt_proxy_enabled", "dashboard_random_posters", "upgrade_enabled", "search_slow_as_supplement"] as const;
export const CLEARABLE_FIELDS = ["mp_api_key", "emby_api_key", "tmdb_api_key", "fanart_api_key", "mdblist_api_key", "cookiecloud_url", "cookiecloud_key", "cookiecloud_password", "outbound_proxy_url", "ai_api_key", "tr_username", "tr_password"] as const;
export type SettingsForm = Record<string, string | boolean | number | null | undefined>;

export function buildSettingsPayload(form: SettingsForm, fields: readonly string[], cleared: readonly string[] = []): Record<string, unknown> {
  const payload: Record<string, unknown> = {};
  const text = (n: string) => String(form[n] ?? "").trim();
  for (const name of fields) {
    if ((SECRET_FIELDS as readonly string[]).includes(name) || (KEEP_WHEN_BLANK_FIELDS as readonly string[]).includes(name)) {
      const value = text(name);
      payload[name] = value || null;
      if (!value && cleared.includes(name) && (CLEARABLE_FIELDS as readonly string[]).includes(name)) payload[`clear_${name}`] = true;
    } else if ((BOOLEAN_FIELDS as readonly string[]).includes(name)) payload[name] = Boolean(form[name]);
    else if (name === "mp_timeout_seconds") { const v = Number(form[name]); payload[name] = Number.isFinite(v) && v > 0 ? v : 30; }
    else if (name === "cookiecloud_interval_minutes") { const v = Math.floor(Number(form[name])); payload[name] = Number.isFinite(v) && v >= 0 ? v : 1440; }
    else if (name === "tmdb_language") payload[name] = text(name) || "zh-CN";
    else payload[name] = text(name);
  }
  return payload;
}
