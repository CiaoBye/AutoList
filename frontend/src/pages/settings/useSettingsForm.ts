import { useEffect, useState } from "preact/hooks";
import { api } from "../../api";
import { useLoad, type Loadable } from "../../hooks";
import { buildSettingsPayload, SECRET_FIELDS, type SettingsForm } from "../../settingsPayload";
import type { RuntimeSettings } from "../../types";

const initialValue = (data: RuntimeSettings, name: string) => ((SECRET_FIELDS as readonly string[]).includes(name) ? "" : (data[name] ?? ""));

export function useSettingsDraft(fields: readonly string[], settings: Loadable<RuntimeSettings>) {
  const [form, setForm] = useState<SettingsForm>({});
  const [touched, setTouched] = useState<string[]>([]);
  const [cleared, setCleared] = useState<string[]>([]);

  useEffect(() => {
    const data = settings.data;
    if (!data) return;
    setForm((cur) => Object.fromEntries(fields.map((n) => [n, touched.includes(n) || cleared.includes(n) ? cur[n] : initialValue(data, n)])));
  }, [settings.data]);

  const set = (name: string, value: string | boolean | number) => {
    setForm((cur) => ({ ...cur, [name]: value }));
    setTouched((cur) => (cur.includes(name) ? cur : [...cur, name]));
  };
  const toggleClear = (name: string) => {
    setCleared((cur) => (cur.includes(name) ? cur.filter((i) => i !== name) : [...cur, name]));
    setForm((cur) => ({ ...cur, [name]: "" }));
  };
  const reset = () => {
    const data = settings.data;
    if (!data) return;
    setForm(Object.fromEntries(fields.map((n) => [n, initialValue(data, n)])));
    setTouched([]); setCleared([]);
  };
  const save = async () => {
    const names = [...new Set([...touched, ...cleared])].filter((n) => fields.includes(n));
    if (!names.length) return null;
    const result = await api<RuntimeSettings>("/api/settings", { method: "PUT", body: buildSettingsPayload(form, names, cleared) });
    setTouched([]); setCleared([]);
    await settings.reload();
    return result;
  };
  return { settings, form, set, cleared, toggleClear, configured: (n: string) => Boolean(settings.data?.[`${n}_configured`]), dirty: touched.length > 0 || cleared.length > 0, save, reset };
}

export type SettingsDraft = ReturnType<typeof useSettingsDraft>;
export const useSettingsForm = (fields: readonly string[]) => useSettingsDraft(fields, useLoad<RuntimeSettings>((signal) => api<RuntimeSettings>("/api/settings", { signal }), [], undefined, "settings"));
