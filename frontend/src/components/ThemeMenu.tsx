import { useEffect, useRef, useState } from "preact/hooks";
import { THEMES, type Theme } from "../theme";
import { ThemeIcon, ThemeTile } from "./ThemeIcon";

export function ThemeMenu({ theme, onChange }: { theme: Theme; onChange: (theme: Theme, origin?: Element | null) => void }) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const current = THEMES.find((i) => i.id === theme);

  useEffect(() => {
    if (!open) return;
    const onPointer = (e: MouseEvent) => { if (!root.current?.contains(e.target as Node)) setOpen(false); };
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") { setOpen(false); button.current?.focus(); } };
    document.addEventListener("mousedown", onPointer);
    document.addEventListener("keydown", onKey);
    return () => { document.removeEventListener("mousedown", onPointer); document.removeEventListener("keydown", onKey); };
  }, [open]);

  return (
    <div class="theme-menu" ref={root}>
      <button ref={button} class="nav-btn icon-btn" type="button" aria-haspopup="true" aria-expanded={open} aria-label={`主题：${current?.name ?? ""}，点开切换`} onClick={() => setOpen((v) => !v)}>
        <span class="theme-icon"><ThemeIcon theme={theme} /></span>
      </button>
      {open ? (
        <div class="theme-pop" role="radiogroup" aria-label="选择主题">
          {THEMES.map((item) => (
            <button key={item.id} class="theme-pop-item" type="button" role="radio" aria-checked={item.id === theme} onClick={() => { onChange(item.id, button.current); setOpen(false); }}>
              <ThemeTile theme={item.id} paper={item.paper} accent={item.accent} />
              <span class="theme-pop-text"><strong>{item.name}</strong><small>{item.tagline}</small></span>
            </button>
          ))}
        </div>
      ) : null}
    </div>
  );
}
