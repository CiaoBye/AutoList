import { useEffect, useRef, useState } from "preact/hooks";

export interface ConfirmOptions { title: string; message?: string; facts?: [string, string][]; confirmText?: string; danger?: boolean; }
interface Pending extends ConfirmOptions { resolve: (value: boolean) => void; }
let open: ((pending: Pending) => void) | null = null;

export const confirmDialog = (options: ConfirmOptions): Promise<boolean> => new Promise((resolve) => {
  if (!open) { resolve(window.confirm([options.title, options.message].filter(Boolean).join("\n"))); return; }
  open({ ...options, resolve });
});

export const releaseConfirm = (film: { title: string; year: number | null }, candidate: { title: string; exclusion_reason: string | null }): ConfirmOptions => ({
  title: "人工放行这条资源？",
  facts: [["片单影片", `${film.title}${film.year ? `（${film.year}）` : ""}`], ["资源", candidate.title], ["不符合标准", candidate.exclusion_reason ?? "未说明"]],
  message: "确认是这部影片，并人工放行加入待入馆清单？",
  confirmText: "放行并选定",
});

export function ConfirmHost() {
  const [pending, setPending] = useState<Pending | null>(null);
  const dialogRef = useRef<HTMLDialogElement>(null);
  const confirmRef = useRef<HTMLButtonElement>(null);

  useEffect(() => { open = (next) => setPending(next); return () => { open = null; }; }, []);
  useEffect(() => { if (pending && dialogRef.current && !dialogRef.current.open) { dialogRef.current.showModal(); confirmRef.current?.focus(); } }, [pending]);

  const finish = (value: boolean) => {
    if (!pending) return;
    const cur = pending;
    setPending(null);
    dialogRef.current?.close();
    cur.resolve(value);
  };

  if (!pending) return null;
  return (
    <dialog ref={dialogRef} class="dialog confirm-dialog" aria-labelledby="confirm-title" onCancel={(e) => { e.preventDefault(); finish(false); }} onClick={(e) => { if (e.target === e.currentTarget) finish(false); }}>
      <div class="dialog-body">
        <h2 id="confirm-title" class="confirm-title">{pending.title}</h2>
        {pending.facts?.length ? <dl class="confirm-facts">{pending.facts.map(([k, v]) => <div key={k}><dt>{k}</dt><dd>{v}</dd></div>)}</dl> : null}
        {pending.message ? <p class="confirm-message">{pending.message}</p> : null}
        <div class="confirm-actions">
          <button class="btn" type="button" onClick={() => finish(false)}>取消</button>
          <button ref={confirmRef} class={`btn ${pending.danger ? "btn-danger" : "btn-primary"}`} type="button" onClick={() => finish(true)}>{pending.confirmText ?? "确定"}</button>
        </div>
      </div>
    </dialog>
  );
}
