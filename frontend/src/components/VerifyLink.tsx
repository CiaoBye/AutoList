import { api, ApiError } from "../api";
import { useToast } from "../hooks";
import type { SiteCheck } from "../types";

export function VerifyLink({ url, siteId, onChecked }: { url: string; siteId: number | null; onChecked?: () => void }) {
  const toast = useToast();
  const recheckOnReturn = () => {
    if (siteId === null) return;
    const recheck = async () => {
      window.removeEventListener("focus", recheck);
      try {
        const r = await api<SiteCheck>(`/api/sites/${siteId}/test`, { method: "POST", timeoutMs: 60000 });
        toast.show(r.ok ? `${r.name} 验证通过，已恢复` : `${r.name} 仍未通过：${r.message}`);
      } catch (e) { toast.show(e instanceof ApiError ? e.message : "站点检测失败"); }
      onChecked?.();
    };
    window.addEventListener("focus", recheck);
  };
  return (
    <a class="btn btn-small verify-link" href={url} target="_blank" rel="noopener noreferrer"
      title="在浏览器完成验证后回到这里，会自动重新检测该站点；进行中的寻片会自动继续，已结束的任务可点“重试失败的站点”"
      onClick={(e) => { e.stopPropagation(); recheckOnReturn(); }}>去验证</a>
  );
}
