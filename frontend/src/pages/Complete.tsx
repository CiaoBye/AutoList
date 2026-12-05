import { useState } from "preact/hooks";
import { api, ApiError } from "../api";
import { confirmDialog } from "../components/ConfirmDialog";
import { ListSkeleton } from "../components/Skeleton";
import { EmptyState, ErrorNotice } from "../components/StateViews";
import { useLoad, useToast } from "../hooks";
import { href, type Route } from "../router";
import type { CompletionAdded, CompletionCollections, CompletionPart, DirectorFilmography, DirectorMatch } from "../types";

const STATE_LABEL: Record<CompletionPart["state"], string> = {
  owned: "已入馆",
  listed: "在片单里",
  missing: "缺",
  ignored: "已忽略",
  unreleased: "未上映",
};

/** 一部影片的一行：缺的可以直接下载（加入自动管理的“补全”片单并寻片）或忽略。 */
function PartRow({ part, busy, onAdd, onIgnore }: {
  part: { tmdb_id: number; title: string; year: number | null; state: CompletionPart["state"] };
  busy: boolean;
  onAdd: (ids: number[]) => void;
  onIgnore: (id: number, ignored: boolean) => void;
}) {
  return (
    <li class={`part-row part-${part.state}`}>
      <span class="part-title">
        {part.title}
        {part.year ? <span class="muted"> · {part.year}</span> : null}
      </span>
      <span class="part-actions">
        {part.state === "missing" ? (
          <>
            <button class="btn btn-small btn-primary" type="button" disabled={busy} onClick={() => onAdd([part.tmdb_id])}>下载</button>
            <button class="btn btn-small" type="button" disabled={busy} onClick={() => onIgnore(part.tmdb_id, true)}>忽略</button>
          </>
        ) : part.state === "ignored" ? (
          <>
            <span class="muted">{STATE_LABEL.ignored}</span>
            <button class="btn btn-small" type="button" disabled={busy} onClick={() => onIgnore(part.tmdb_id, false)}>恢复</button>
          </>
        ) : (
          <span class="muted">{STATE_LABEL[part.state]}</span>
        )}
      </span>
    </li>
  );
}

/** 系列与导演两个分页共用：下载 / 忽略的请求与提示。 */
function useCompletionActions(reload: () => Promise<unknown>) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const add = async (ids: number[]) => {
    setBusy(true);
    try {
      const result = await api<CompletionAdded>("/api/completion/add", { method: "POST", body: { tmdb_ids: ids.slice(0, 30) }, timeoutMs: 120000 });
      toast.show(`已加入“补全”片单并开始寻片（${result.added} 部），结果在遴选里挑选`);
      await reload();
    } catch (error) {
      toast.show(error instanceof ApiError ? error.message : "加入失败");
    } finally {
      setBusy(false);
    }
  };
  const ignore = async (id: number, ignored: boolean) => {
    setBusy(true);
    try {
      await api("/api/completion/ignore", { method: "POST", body: { tmdb_id: id, ignored } });
      await reload();
    } catch (error) {
      toast.show(error instanceof ApiError ? error.message : "操作失败");
    } finally {
      setBusy(false);
    }
  };
  return { busy, add, ignore };
}

const confirmAll = (title: string, count: number) =>
  confirmDialog({
    title: `下载缺的 ${count} 部？`,
    message: `${title}：加入“补全”片单并立即寻片，候选出来后仍由你在遴选里挑选、提交。`,
    confirmText: "开始寻片",
  });

function Collections() {
  const page = useLoad<CompletionCollections>(
    (signal) => api<CompletionCollections>("/api/completion/collections", { signal }),
    [],
    (data) => (data && data.scanned < data.total ? 15000 : null),
    "completion:collections",
  );
  const { busy, add, ignore } = useCompletionActions(page.reload);
  const data = page.data;
  if (!data) return page.error ? <ErrorNotice message={`读取失败：${page.error.message}`} onRetry={() => void page.reload()} /> : <ListSkeleton rows={4} />;
  return (
    <>
      {data.scanned < data.total ? (
        <p class="muted complete-note">正在后台读取影片所属的系列（{data.scanned} / {data.total}），读完会自动出现更多。</p>
      ) : null}
      {!data.collections.length ? (
        <EmptyState title={data.scanned < data.total ? "还没有读到可补全的系列" : "已入馆影片所属的系列都齐了"} description="已入馆影片所属的系列读完后，会在这里列出还缺的影片。" />
      ) : (
        <ul class="complete-list">
          {data.collections.map((collection) => {
            const missing = collection.parts.filter((part) => part.state === "missing");
            return (
              <li key={collection.id} class="card complete-card">
                <div class="complete-head">
                  <strong class="serif">{collection.name}</strong>
                  <span class="muted">已有 {collection.owned} / {collection.total}</span>
                  <span class="grow" />
                  <button
                    class="btn btn-small btn-primary"
                    type="button"
                    disabled={busy}
                    onClick={async () => {
                      if (await confirmAll(collection.name, missing.length)) void add(missing.map((part) => part.tmdb_id));
                    }}
                  >
                    下载缺的（{missing.length}）
                  </button>
                </div>
                <ul class="part-list">
                  {collection.parts.map((part) => <PartRow key={part.tmdb_id} part={part} busy={busy} onAdd={add} onIgnore={ignore} />)}
                </ul>
              </li>
            );
          })}
        </ul>
      )}
    </>
  );
}

function Directors() {
  const toast = useToast();
  const [query, setQuery] = useState("");
  const [matches, setMatches] = useState<DirectorMatch[] | null>(null);
  const [searching, setSearching] = useState(false);
  const [selected, setSelected] = useState<number | null>(null);
  const [obscure, setObscure] = useState(false);
  const films = useLoad<DirectorFilmography | null>(
    (signal) => (selected === null ? Promise.resolve(null) : api<DirectorFilmography>(`/api/completion/directors/${selected}?min_votes=${obscure ? 0 : 100}`, { signal })),
    [selected, obscure],
  );
  const { busy, add, ignore } = useCompletionActions(films.reload);

  const search = async (event: Event) => {
    event.preventDefault();
    if (!query.trim()) return;
    setSearching(true);
    try {
      setMatches(await api<DirectorMatch[]>(`/api/completion/directors?q=${encodeURIComponent(query.trim())}`));
      setSelected(null);
    } catch (error) {
      toast.show(error instanceof ApiError ? error.message : "搜索失败");
    } finally {
      setSearching(false);
    }
  };

  const data = films.data;
  const missing = data?.films.filter((film) => film.state === "missing") ?? [];
  return (
    <>
      <form class="complete-search" onSubmit={search}>
        <input type="search" value={query} placeholder="导演名（中文或英文）" onInput={(event) => setQuery((event.target as HTMLInputElement).value)} />
        <button class="btn btn-primary" type="submit" disabled={searching || !query.trim()}>{searching ? "搜索中…" : "搜索导演"}</button>
      </form>
      {matches && !matches.length ? <EmptyState title="没有找到导演" description="换个写法，或用英文名再试一次。" /> : null}
      {matches?.length ? (
        <div class="chips" role="group" aria-label="搜索到的导演">
          {matches.map((match) => (
            <button key={match.id} class="chip" type="button" aria-pressed={selected === match.id} onClick={() => setSelected(match.id)}
              title={match.known_for.join("、")}>
              {match.name}
              {match.known_for[0] ? <span class="muted"> · {match.known_for[0]}</span> : null}
            </button>
          ))}
        </div>
      ) : null}
      {selected !== null && !data ? (films.error ? <ErrorNotice message={`读取失败：${films.error.message}`} onRetry={() => void films.reload()} /> : <ListSkeleton rows={4} />) : null}
      {data ? (
        <section class="card complete-card">
          <div class="complete-head">
            <strong class="serif">{data.name}</strong>
            <span class="muted">已有 {data.owned} / {data.total}</span>
            <span class="grow" />
            <label class="check">
              <input type="checkbox" checked={obscure} onChange={(event) => setObscure((event.target as HTMLInputElement).checked)} />
              <span>含冷门片</span>
            </label>
            <button
              class="btn btn-small btn-primary"
              type="button"
              disabled={busy || !missing.length}
              onClick={async () => {
                if (await confirmAll(data.name, Math.min(30, missing.length))) void add(missing.map((film) => film.tmdb_id));
              }}
            >
              下载缺的（{missing.length}）
            </button>
          </div>
          <ul class="part-list">
            {data.films.map((film) => <PartRow key={film.tmdb_id} part={film} busy={busy} onAdd={add} onIgnore={ignore} />)}
          </ul>
        </section>
      ) : null}
    </>
  );
}

export function Complete({ route }: { route: Route }) {
  const tab = route.query.get("tab") === "director" ? "director" : "collection";
  return (
    <main class="page complete-page">
      <div class="page-head">
        <h1>补全</h1>
        <span class="page-head-sub">缺的影片直接寻片，结果在遴选里挑选</span>
      </div>
      <nav class="chips complete-tabs" aria-label="补全分类">
        <a class="chip" aria-current={tab === "collection" ? "true" : undefined} href={href("/complete")}>系列</a>
        <a class="chip" aria-current={tab === "director" ? "true" : undefined} href={href("/complete", { tab: "director" })}>导演</a>
      </nav>
      {tab === "collection" ? <Collections /> : <Directors />}
    </main>
  );
}
