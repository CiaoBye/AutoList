import { useEffect, useRef, useState } from "preact/hooks";
import { api, ApiError } from "../api";
import type { ImportPreview, PlaylistImported } from "../types";

type Mode = "url" | "file" | "paste";

const PRESETS: { name: string; url: string; limit: number; hint: string }[] = [
  { name: "IMDb 电影 Top 250", url: "https://www.themoviedb.org/list/10265", limit: 250, hint: "约 250 部" },
  { name: "AFI 百年百大电影（10 周年版）", url: "https://www.themoviedb.org/list/145406", limit: 100, hint: "100 部" },
  { name: "奥斯卡最佳影片", url: "https://www.themoviedb.org/list/28", limit: 150, hint: "历届获奖影片，约 98 部" },
  { name: "戛纳金棕榈", url: "https://www.themoviedb.org/list/229", limit: 150, hint: "历届获奖影片，约 91 部" },
  { name: "Criterion Collection", url: "https://www.themoviedb.org/list/8551925", limit: 2000, hint: "标准收藏，约 1340 部" },
  { name: "1001 部必看电影", url: "https://www.themoviedb.org/list/8649029", limit: 2000, hint: "《1001 部你一生必看的电影》，历版合计约 1260 部" },
];

const fileToBase64 = (file: File): Promise<string> => new Promise((resolve, reject) => {
  const reader = new FileReader();
  reader.onload = () => resolve(String(reader.result).split(",", 2)[1] || "");
  reader.onerror = () => reject(new Error("文件读取失败"));
  reader.readAsDataURL(file);
});

const parseJson = (raw: string) => {
  try { return JSON.parse(raw); }
  catch (r) { throw new Error(`JSON 格式无效：${r instanceof Error ? r.message : ""}`); }
};

export function ImportDialog({ onClose, onImported }: { onClose: () => void; onImported: (result: PlaylistImported) => void }) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const [mode, setMode] = useState<Mode>("url");
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [pasted, setPasted] = useState("");
  const [pastedCsv, setPastedCsv] = useState(false);
  const [limit, setLimit] = useState("5000");
  const [preview, setPreview] = useState<ImportPreview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => { if (dialogRef.current && !dialogRef.current.open) dialogRef.current.showModal(); }, []);

  const buildPayload = async (): Promise<Record<string, unknown>> => {
    const payload: Record<string, unknown> = { name: name.trim() || null, limit: Math.min(10000, Math.max(1, Number(limit) || 5000)) };
    if (mode === "url") { if (!url.trim()) throw new Error("请输入片单网址"); payload.source_url = url.trim(); }
    else if (mode === "paste") { if (!pasted.trim()) throw new Error("请粘贴 JSON 或 CSV 内容"); if (pastedCsv) payload.csv_text = pasted.trim(); else payload.json_data = parseJson(pasted); }
    else {
      if (!file) throw new Error("请选择 XLSX、CSV 或 JSON 文件");
      const lower = file.name.toLowerCase();
      if (lower.endsWith(".json")) payload.json_data = parseJson(await file.text());
      else if (lower.endsWith(".csv")) payload.csv_text = await file.text();
      else if (lower.endsWith(".xlsx")) payload.xlsx_base64 = await fileToBase64(file);
      else throw new Error("仅支持 XLSX、CSV 或 JSON 文件");
    }
    return payload;
  };

  const act = async (kind: "preview" | "import") => {
    setBusy(true); setError(null);
    try {
      const payload = await buildPayload();
      if (kind === "preview") setPreview(await api<ImportPreview>("/api/playlists/import/preview", { method: "POST", body: payload, timeoutMs: 120000 }));
      else { onImported(await api<PlaylistImported>("/api/playlists/import", { method: "POST", body: payload, timeoutMs: 180000 })); dialogRef.current?.close(); }
    } catch (r) { setError(r instanceof ApiError || r instanceof Error ? r.message : "导入失败"); }
    finally { setBusy(false); }
  };

  return (
    <dialog ref={dialogRef} class="dialog" aria-labelledby="import-title" onClose={onClose}>
      <form method="dialog" class="dialog-body" onSubmit={(e) => { e.preventDefault(); void act(preview ? "import" : "preview"); }}>
        <div class="drawer-head">
          <h2 id="import-title" class="section-title">导入片单</h2>
          <button class="btn icon-btn" type="button" aria-label="关闭" onClick={() => dialogRef.current?.close()}>
            <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M3 3l10 10M13 3L3 13" /></svg>
          </button>
        </div>
        <div class="segmented" role="group" aria-label="导入方式">
          {([["url", "网址"], ["file", "文件"], ["paste", "粘贴"]] as [Mode, string][]).map(([m, label]) => (
            <button key={m} type="button" aria-pressed={mode === m} onClick={() => { setMode(m); setPreview(null); setError(null); }}>{label}</button>
          ))}
        </div>

        {mode === "url" ? (
          <>
            <div class="import-presets" role="group" aria-label="常用榜单">
              <span class="muted">常用榜单</span>
              <div class="chips">
                {PRESETS.map((p) => (
                  <button key={p.url} class="chip" type="button" title={p.hint} aria-pressed={url === p.url} onClick={() => { setUrl(p.url); setName(p.name); setLimit(String(p.limit)); setPreview(null); }}>{p.name}</button>
                ))}
              </div>
            </div>
            <label class="field"><span>片单网址</span><input type="url" value={url} placeholder="https://letterboxd.com/…/list/… 或 TMDB、IMDb、MDBList 片单" onInput={(e) => { setUrl((e.target as HTMLInputElement).value); setPreview(null); }} /></label>
          </>
        ) : null}
        {mode === "file" ? <label class="field"><span>文件（XLSX、CSV 或 JSON）</span><input type="file" accept=".xlsx,.csv,.json" onChange={(e) => { setFile((e.target as HTMLInputElement).files?.[0] ?? null); setPreview(null); }} /></label> : null}
        {mode === "paste" ? (
          <>
            <label class="field"><span>内容</span><textarea rows={6} value={pasted} placeholder={pastedCsv ? "rank,title,year,imdb" : '{"name": "片单", "films": [{"title": "…", "year": 1999}]}'} onInput={(e) => { setPasted((e.target as HTMLTextAreaElement).value); setPreview(null); }} /></label>
            <label class="check"><input type="checkbox" checked={pastedCsv} onChange={(e) => { setPastedCsv((e.target as HTMLInputElement).checked); setPreview(null); }} /><span>内容是 CSV</span></label>
          </>
        ) : null}

        <div class="field-grid">
          <label class="field"><span>片单名称（可选）</span><input value={name} placeholder="留空使用来源名称" onInput={(e) => setName((e.target as HTMLInputElement).value)} /></label>
          <label class="field"><span>最多导入</span><input type="number" value={limit} onInput={(e) => setLimit((e.target as HTMLInputElement).value)} /></label>
        </div>

        {error ? <div class="notice notice-bad" role="alert">{error}</div> : null}
        {preview ? (
          <div class="panel" role="status">
            <strong>{preview.name || "未命名片单"} · {preview.count} 部</strong>
            <span class="muted">来源：{preview.source_type || "文件"}</span>
            <ol class="preview-list">{preview.sample.map((i) => <li key={i.rank_no}>{i.rank_no}. {i.chinese_title || i.original_title}{i.year ? ` (${i.year})` : ""}</li>)}</ol>
          </div>
        ) : null}

        <div class="settings-actions">
          <button class="btn btn-primary btn-large" type="submit" disabled={busy}>
            {preview ? (busy ? "导入中…" : `导入 ${preview.count} 部`) : (busy ? "读取中…" : "预览")}
          </button>
        </div>
      </form>
    </dialog>
  );
}
