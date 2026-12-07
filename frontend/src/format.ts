export const formatSize = (bytes: number | null | undefined): string => {
  if (!bytes) return "—";
  const gb = bytes / 1024 ** 3;
  return gb >= 1024 ? `${(gb / 1024).toFixed(2)} TB` : gb >= 1 ? `${gb.toFixed(2)} GB` : `${Math.max(0.01, bytes / 1024 ** 2).toFixed(2)} MB`;
};

export const formatTime = (value: string | null | undefined): string => {
  const d = value ? new Date(value) : null;
  return !d || Number.isNaN(d.getTime()) ? "—" : new Intl.DateTimeFormat("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" }).format(d);
};

export const formatRate = (bps: number): string => bps >= 1024 ** 2 ? `${(bps / 1024 ** 2).toFixed(1)} MB/s` : bps >= 1024 ? `${Math.round(bps / 1024)} KB/s` : `${bps} B/s`;

export const formatEta = (s: number | null | undefined): string | null =>
  s == null || s < 0 ? null : s >= 86400 ? `剩余约 ${Math.round(s / 86400)} 天` : s >= 3600 ? `剩余 ${Math.floor(s / 3600)} 小时 ${Math.round((s % 3600) / 60)} 分` : `剩余 ${Math.max(1, Math.round(s / 60))} 分钟`;

export const percent = (part: number, whole: number): number => (whole > 0 ? (part / whole) * 100 : 0);

const WRONG_RE = /片名不匹配|IMDb 编号不匹配/;
export const excludedSentence = (summary: { reason: string; count: number }[], total: number): string => {
  if (!total) return "没有匹配的搜索结果";
  const wrong = summary.filter((i) => WRONG_RE.test(i.reason)).reduce((s, i) => s + i.count, 0);
  const policy = summary.filter((i) => !WRONG_RE.test(i.reason)).reduce((s, i) => s + i.count, 0);
  return `搜到 ${total} 个，${[wrong && `${wrong} 个不是这部电影`, policy && `${policy} 个不符合入馆标准`].filter(Boolean).join("，")}`;
};

export const excludedReasons = (summary: { reason: string }[]): string =>
  [...new Set(summary.filter((i) => !WRONG_RE.test(i.reason)).map((i) => i.reason.replace(/[：:].*$/, "")))].join("、");

export const percentLabel = (part: number, whole: number): string => { const v = percent(part, whole); return v > 0 && v < 0.1 ? "<0.1" : String(Math.round(v * 10) / 10); };
export const posterTone = (id: number): number => (Math.abs(id) % 6) + 1;
export const rankDigits = (rank: number): string => String(rank).padStart(3, "0");
