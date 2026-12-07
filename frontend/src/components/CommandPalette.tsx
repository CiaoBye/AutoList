import { useEffect, useRef, useState } from "preact/hooks";
import { api } from "../api";
import { href, navigate } from "../router";
import type { FilmPage } from "../types";
import { Poster } from "./Poster";
import { StatusBadge } from "./StatusBadge";

export const OPEN_SEARCH_EVENT = "autolist:search";

const PAGES = [
  ["藏馆", "/", "藏馆 首页 home"], ["书目", "/films", "书目 影片 片单 films"], ["遴选", "/pick", "遴选 挑选 候选 pick"],
  ["在途", "/downloads", "在途 下载 downloads"], ["补全", "/complete", "补全 系列 续集 导演 全集 complete"], ["馆志", "/timeline", "馆志 动态 timeline"],
  ["馆务 · 往来", "/settings/services", "往来 服务 连接 tmdb emby moviepilot transmission"], ["馆务 · 联动", "/settings/sync", "联动 同步 事件 webhook"],
  ["馆务 · 站点", "/settings/sites", "站点 cookie cookiecloud"], ["馆务 · 编目", "/settings/playlists", "编目 片单 导入"],
  ["馆务 · 馆规", "/settings/rules", "馆规 入馆标准 规则 升级 试算"], ["馆务 · 外观", "/settings/appearance", "外观 主题"],
  ["馆务 · 备份", "/settings/backups", "备份 恢复"], ["馆务 · 诊断", "/settings/logs", "诊断 日志 logs"],
] as const;

type Entry = { kind: "page"; key: string; label: string; to: string } | { kind: "film"; key: string; film: FilmPage["items"][number] };

export function CommandPalette() {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [films, setFilms] = useState<FilmPage["items"]>([]);
  const [active, setActive] = useState(0);
  const [pending, setPending] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLInputElement>(null);

  useEffect(() => {
    const show = () => setOpen(true);
    const onKey = (e: KeyboardEvent) => {
      const typing = (e.target as HTMLElement | null)?.closest("input, textarea, select, [contenteditable=true]");
      if (((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") || (e.key === "/" && !typing && !e.metaKey && !e.ctrlKey && !e.altKey)) { e.preventDefault(); setOpen(true); }
    };
    window.addEventListener(OPEN_SEARCH_EVENT, show);
    document.addEventListener("keydown", onKey);
    return () => { window.removeEventListener(OPEN_SEARCH_EVENT, show); document.removeEventListener("keydown", onKey); };
  }, []);

  useEffect(() => { if (open && dialog.current && !dialog.current.open) { dialog.current.showModal(); input.current?.focus(); } }, [open]);

  useEffect(() => {
    const text = query.trim();
    if (!open || !text) { setFilms([]); setPending(false); return; }
    setPending(true);
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      try {
        const page = await api<FilmPage>(`/api/films?q=${encodeURIComponent(text)}&page_size=24`, { signal: controller.signal });
        const seen = new Set<string>();
        setFilms(page.items.filter((f) => { const k = f.tmdb_id ? `t${f.tmdb_id}` : `i${f.id}`; if (seen.has(k)) return false; seen.add(k); return true; }).slice(0, 8));
        setPending(false);
      } catch { if (!controller.signal.aborted) { setFilms([]); setPending(false); } }
    }, 180);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [query, open]);

  const text = query.trim().toLowerCase();
  const pages: Entry[] = PAGES.filter(([label, , words]) => !text || words.toLowerCase().includes(text) || label.includes(text)).slice(0, text ? 5 : 6).map(([label, to]) => ({ kind: "page", key: to, label, to }));
  const entries: Entry[] = [...films.map((film) => ({ kind: "film", key: `f${film.id}`, film }) as Entry), ...pages];
  useEffect(() => setActive(0), [query, films.length]);

  const close = () => { dialog.current?.close(); setOpen(false); setQuery(""); };
  const choose = (entry: Entry | undefined) => {
    if (!entry) return;
    close();
    navigate(entry.kind === "film" ? href(`/films/${entry.film.id}`, { playlist: entry.film.playlist_id }) : href(entry.to));
  };

  if (!open) return null;
  return (
    <dialog ref={dialog} class="dialog palette" aria-label="搜索" onCancel={(e) => { e.preventDefault(); close(); }} onClick={(e) => { if (e.target === e.currentTarget) close(); }}>
      <div class="palette-body">
        <input ref={input} class="palette-input" type="search" placeholder="搜索影片，或跳到页面" value={query} autocomplete="off" role="combobox" aria-expanded="true" aria-controls="palette-list"
          onInput={(e) => setQuery((e.target as HTMLInputElement).value)}
          onKeyDown={(e) => {
            if (e.key === "ArrowDown") { e.preventDefault(); setActive((v) => Math.min(entries.length - 1, v + 1)); }
            else if (e.key === "ArrowUp") { e.preventDefault(); setActive((v) => Math.max(0, v - 1)); }
            else if (e.key === "Enter") { e.preventDefault(); choose(entries[active]); }
          }}
        />
        <ul id="palette-list" class="palette-list" role="listbox">
          {entries.map((entry, idx) => (
            <li key={entry.key} role="option" aria-selected={idx === active} class={`palette-item${idx === active ? " is-active" : ""}`} onMouseEnter={() => setActive(idx)} onClick={() => choose(entry)}>
              {entry.kind === "film" ? (
                <>
                  <span class="palette-poster"><Poster id={entry.film.id} title={entry.film.title} url={entry.film.poster_url} /></span>
                  <span class="palette-text"><strong>{entry.film.title}</strong><small class="muted">{entry.film.year ?? "—"} · {entry.film.original_title}</small></span>
                  <StatusBadge status={entry.film.status} />
                </>
              ) : (
                <><span class="palette-page-mark" aria-hidden="true">→</span><span class="palette-text"><strong>{entry.label}</strong></span></>
              )}
            </li>
          ))}
          {text && !pending && !entries.length ? <li class="palette-empty muted">没有匹配的影片或页面</li> : null}
        </ul>
        <p class="palette-hint muted">↑↓ 选择 · 回车打开 · Esc 关闭</p>
      </div>
    </dialog>
  );
}
