import type { ComponentChildren } from "preact";
import { useState } from "preact/hooks";
import { api, ApiError } from "../../api";
import { useAction, useToast } from "../../hooks";
import type { ProviderStatus } from "../../types";

export { useAction };

export function SectionHead({ title, children, actions }: { title: string; children?: ComponentChildren; actions?: ComponentChildren }) {
  return (
    <div class="section-head">
      <div><h2 class="section-title">{title}</h2>{children ? <p class="muted section-lead">{children}</p> : null}</div>
      {actions ? <div class="actions">{actions}</div> : null}
    </div>
  );
}

export function TextField({ label, value, onInput, placeholder, type = "text", hint, autocomplete = "off", inputMode, wide = false }: {
  label: string; value: string | number; onInput: (value: string) => void; placeholder?: string; type?: string; hint?: string; autocomplete?: string; inputMode?: "numeric" | "url" | "text"; wide?: boolean;
}) {
  return (
    <label class={wide ? "field field-wide" : "field"}>
      <span>{label}</span>
      <input type={type} value={value} placeholder={placeholder} autocomplete={autocomplete} inputMode={inputMode} onInput={(e) => onInput((e.target as HTMLInputElement).value)} />
      {hint ? <small class="field-hint">{hint}</small> : null}
    </label>
  );
}

export function SecretField({ label, value, onInput, configured, cleared, onToggleClear, multiline = false, hint }: {
  label: string; value: string; onInput: (value: string) => void; configured: boolean; cleared: boolean; onToggleClear?: () => void; multiline?: boolean; hint?: string;
}) {
  const placeholder = cleared ? "保存后将清除已保存的值" : configured ? "已保存；留空保留，输入新值替换" : "未设置";
  return (
    <label class="field">
      <span class="field-label-row">
        {label}
        {configured && !cleared ? <span class="badge st-in_library">已保存</span> : null}
        {cleared ? <span class="badge st-issue">将清除</span> : null}
      </span>
      <span class={`secret-wrap${configured && onToggleClear ? " has-clear" : ""}${multiline ? " is-multiline" : ""}`}>
        {multiline
          ? <textarea rows={3} value={value} placeholder={placeholder} onInput={(e) => onInput((e.target as HTMLTextAreaElement).value)} />
          : <input type="password" autocomplete="new-password" value={value} placeholder={placeholder} onInput={(e) => onInput((e.target as HTMLInputElement).value)} />}
        {configured && onToggleClear ? (
          <button class="btn btn-small secret-clear" type="button" onClick={onToggleClear} aria-pressed={cleared} title={cleared ? "撤销清除" : "保存时清除已保存的值"}>{cleared ? "撤销" : "清除"}</button>
        ) : null}
      </span>
      {hint ? <small class="field-hint">{hint}</small> : null}
    </label>
  );
}

export function CardHead({ id, title, step, icon, note, children }: { id: string; title: string; step?: number; icon?: string; note?: ComponentChildren; children?: ComponentChildren }) {
  return (
    <header class="setting-card-head">
      {step ? <span class="setting-card-step" aria-hidden="true">{step}</span> : null}
      {icon ? <img src={icon} alt="" width="20" height="20" /> : null}
      <h3 id={id}>{title}</h3>
      {note ? <span class="muted setting-card-note">{note}</span> : null}
      {children ? <span class="setting-card-actions">{children}</span> : null}
    </header>
  );
}

export function DirtyNote({ dirty, onReset }: { dirty: boolean; onReset: () => void }) {
  return (
    <>
      {dirty ? <span class="service-row-dirty"><span class="dot dot-warn" aria-hidden="true" />有未保存的修改</span> : null}
      <span class="grow" />
      {dirty ? <button class="btn" type="button" onClick={onReset}>放弃修改</button> : null}
    </>
  );
}

export function SwitchRow({ label, hint, checked, onChange }: { label: string; hint?: string; checked: boolean; onChange: (value: boolean) => void }) {
  return (
    <label class="setting-row">
      <span class="setting-row-text"><strong>{label}</strong>{hint ? <small>{hint}</small> : null}</span>
      <input class="switch" type="checkbox" role="switch" checked={checked} onChange={(e) => onChange((e.target as HTMLInputElement).checked)} />
    </label>
  );
}

export function ProviderBadge({ status }: { status: ProviderStatus | undefined }) {
  if (!status) return <span class="badge st-unchecked">未检测</span>;
  if (status.ok) return <span class="badge st-in_library">连接正常</span>;
  return <span class={`badge ${status.configured === false ? "st-missing" : "st-issue"}`}>{status.configured === false ? "未配置" : "连接失败"}</span>;
}

export function useProviderTest() {
  const toast = useToast();
  const [results, setResults] = useState<Record<string, ProviderStatus>>({});
  const [testing, setTesting] = useState<string | null>(null);
  const test = async (provider?: string) => {
    setTesting(provider || "all");
    try {
      const response = await api<Record<string, ProviderStatus>>(`/api/settings/test${provider ? `?provider=${provider}` : ""}`, { method: "POST", timeoutMs: 45000 });
      setResults((cur) => ({ ...cur, ...response }));
      if (provider) { const item = response[provider]; toast.show(item?.ok ? `${provider}：连接正常` : `${provider}：${item?.message || "连接失败"}`); }
    } catch (error) {
      toast.show(error instanceof ApiError ? error.message : "检测失败");
    } finally { setTesting(null); }
  };
  return { results, testing, test };
}
