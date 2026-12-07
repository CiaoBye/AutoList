import { storageGet, storageSet } from "./hooks";
const KEY = "autolist.last-pick";
export const rememberLastPick = (id: number | null | undefined): void => { if (id) storageSet(KEY, String(id), true); };
export const readLastPick = (): number | null => { const v = Number(storageGet(KEY, true)); return Number.isInteger(v) && v > 0 ? v : null; };
export const forgetLastPick = (): void => storageSet(KEY, null, true);
