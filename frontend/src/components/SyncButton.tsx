import { api } from "../api";
import { useAction } from "../hooks";
import type { SyncResult } from "../types";

const SOURCE_NAMES: Record<string, string> = { transmission: "Transmission", moviepilot: "MoviePilot", emby: "Emby" };

export function SyncButton({ onDone }: { onDone: () => void | Promise<unknown> }) {
  const { busy, run } = useAction();
  const sync = () => void run(
    () => api<SyncResult>("/api/sync/refresh", { method: "POST", timeoutMs: 90000 }),
    (r) => {
      const broken = Object.entries(r.sources).filter(([, s]) => s.configured && !s.ok);
      return broken.length
        ? `${broken.map(([n]) => SOURCE_NAMES[n] ?? n).join("、")} 暂时无法读取，其余已同步`
        : `已同步：${r.downloading} 部下载中${r.arrived ? `，${r.arrived} 部新入馆` : ""}${r.removed ? `，清理 ${r.removed} 个停滞的旧任务` : ""}`;
    },
    onDone,
  );
  return <button class="btn" type="button" disabled={busy} title="立即向 Transmission、MoviePilot、Emby 读取最新状态" onClick={sync}>{busy ? "同步中…" : "立即同步"}</button>;
}
