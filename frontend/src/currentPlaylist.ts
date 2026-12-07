import { storageGet, storageSet } from "./hooks";
const KEY = "autolist.current-playlist";
export const readCurrentPlaylist = (): string | null => { const v = storageGet(KEY); return v && /^\d+$/.test(v) ? v : null; };
export const rememberCurrentPlaylist = (v: string | number | null | undefined): void => { if (v !== null && v !== undefined && /^\d+$/.test(String(v))) storageSet(KEY, String(v)); };
export const forgetCurrentPlaylist = (): void => storageSet(KEY, null);
