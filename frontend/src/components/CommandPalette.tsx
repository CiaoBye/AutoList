import { useEffect, useRef, useState } from "preact/hooks";
import { api } from "../api";
import { href, navigate } from "../router";
import type { FilmPage } from "../types";
import { Poster } from "./Poster";
import { StatusBadge } from "./StatusBadge";

/** 在别处（顶栏按钮）打开搜索时用的事件名。 */
export const OPEN_SEARCH_EVENT = "autolist:search";

/** 搜索框里能直达的页面与馆务分区。 */
const PAGES: { label: string; to: string; words: string }[] = [
  { label: "藏馆", to: "/", words: "藏馆 首页 home" },
  { label: "书目", to: "/films", words: "书目 影片 片单 films" },
  { label: "遴选", to: "/pick", words: "遴选 挑选 候选 pick" },
  { label: "在途", to: "/downloads", words: "在途 下载 downloads" },
  { label: "补全", to: "/complete", words: "补全 系列 续集 导演 全集 complete" },
  { label: "馆志", to: "/timeline", words: "馆志 动态 timeline" },
  { label: "馆务 · 往来", to: "/settings/services", words: "往来 服务 连接 tmdb emby moviepilot transmission" },
  { label: "馆务 · 联动", to: "/settings/sync", words: "联动 同步 事件 webhook" },
  { label: "馆务 · 站点", to: "/settings/sites", words: "站点 cookie cookiecloud" },
  { label: "馆务 · 编目", to: "/settings/playlists", words: "编目 片单 导入" },
  { label: "馆务 · 馆规", to: "/settings/rules", words: "馆规 入馆标准 规则 升级 试算" },
  { label: "馆务 · 外观", to: "/settings/appearance", words: "外观 主题" },
  { label: "馆务 · 备份", to: "/settings/backups", words: "备份 恢复" },
  { label: "馆务 · 诊断", to: "/settings/logs", words: "诊断 日志 logs" },
];

type Entry =
  | { kind: "page"; key: string; label: string; to: string }
  | { kind: "film"; key: string; film: FilmPage["items"][number] };

/** 全局搜索（⌘K / Ctrl+K / “/”，或点顶栏的放大镜）：跨片单搜影片，也能直达各页面与馆务分区。 */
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
    const onKey = (event: KeyboardEvent) => {
      const typing = (event.target as HTMLElement | null)?.closest("input, textarea, select, [contenteditable=true]");
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setOpen(true);
      } else if (event.key === "/" && !typing && !event.metaKey && !event.ctrlKey && !event.altKey) {
        event.preventDefault();
        setOpen(true);
      }
    };
    window.addEventListener(OPEN_SEARCH_EVENT, show);
    document.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener(OPEN_SEARCH_EVENT, show);
      document.removeEventListener("keydown", onKey);
    };
  }, []);

  useEffect(() => {
    const node = dialog.current;
    if (open && node && !node.open) {
      node.showModal();
      input.current?.focus();
    }
  }, [open]);

  useEffect(() => {
    const text = query.trim();
    if (!open || !text) {
      setFilms([]);
      setPending(false);
      return;
    }
    setPending(true);
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      try {
        const page = await api<FilmPage>(`/api/films?q=${encodeURIComponent(text)}&page_size=24`, { signal: controller.signal });
        // 同一部影片可能在几个片单里：按 TMDB 编号（没有则按编号）只留第一条。
        const seen = new Set<string>();
        const unique = page.items.filter((film) => {
          const key = film.tmdb_id ? `t${film.tmdb_id}` : `i${film.id}`;
          if (seen.has(key)) return false;
          seen.add(key);
          return true;
        });
        setFilms(unique.slice(0, 8));
        setPending(false);
      } catch {
        if (!controller.signal.aborted) {
          setFilms([]);
          setPending(false);
        }
      }
    }, 180);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [query, open]);

  const text = query.trim().toLowerCase();
  const pages: Entry[] = PAGES
    .filter((page) => !text || page.words.toLowerCase().includes(text) || page.label.includes(text))
    .slice(0, text ? 5 : 6)
    .map((page) => ({ kind: "page", key: page.to, label: page.label, to: page.to }));
  const entries: Entry[] = [...films.map((film) => ({ kind: "film", key: `f${film.id}`, film }) as Entry), ...pages];

  useEffect(() => setActive(0), [query, films.length]);

  const close = () => {
    dialog.current?.close();
    setOpen(false);
    setQuery("");
  };
  const choose = (entry: Entry | undefined) => {
    if (!entry) return;
    close();
    navigate(entry.kind === "film" ? href(`/films/${entry.film.id}`, { playlist: entry.film.playlist_id }) : href(entry.to));
  };

  if (!open) return null;
  return (
    <dialog
      ref={dialog}
      class="dialog palette"
      aria-label="搜索"
      onCancel={(event) => {
        event.preventDefault();
        close();
      }}
      onClick={(event) => {
        if (event.target === event.currentTarget) close();
      }}
    >
      <div class="palette-body">
        <input
          ref={input}
          class="palette-input"
          type="search"
          placeholder="搜索影片，或跳到页面"
          value={query}
          autocomplete="off"
          role="combobox"
          aria-expanded="true"
          aria-controls="palette-list"
          onInput={(event) => setQuery((event.target as HTMLInputElement).value)}
          onKeyDown={(event) => {
            if (event.key === "ArrowDown") {
              event.preventDefault();
              setActive((value) => Math.min(entries.length - 1, value + 1));
            } else if (event.key === "ArrowUp") {
              event.preventDefault();
              setActive((value) => Math.max(0, value - 1));
            } else if (event.key === "Enter") {
              event.preventDefault();
              choose(entries[active]);
            }
          }}
        />
        <ul id="palette-list" class="palette-list" role="listbox">
          {entries.map((entry, index) => (
            <li
              key={entry.key}
              role="option"
              aria-selected={index === active}
              class={`palette-item${index === active ? " is-active" : ""}`}
              onMouseEnter={() => setActive(index)}
              onClick={() => choose(entry)}
            >
              {entry.kind === "film" ? (
                <>
                  <span class="palette-poster">
                    <Poster id={entry.film.id} title={entry.film.title} url={entry.film.poster_url} />
                  </span>
                  <span class="palette-text">
                    <strong>{entry.film.title}</strong>
                    <small class="muted">{entry.film.year ?? "—"} · {entry.film.original_title}</small>
                  </span>
                  <StatusBadge status={entry.film.status} />
                </>
              ) : (
                <>
                  <span class="palette-page-mark" aria-hidden="true">→</span>
                  <span class="palette-text"><strong>{entry.label}</strong></span>
                </>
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
