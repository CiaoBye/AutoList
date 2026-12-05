import type { ComponentChildren } from "preact";

/** 空状态：标题、一句说明和可选的主操作。所有页面的空态都用它，形状一致。 */
export function EmptyState({ title, description, children }: { title: string; description?: string; children?: ComponentChildren }) {
  return (
    <div class="state-empty">
      <svg width="40" height="40" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round" aria-hidden="true">
        <path d="M3 13h5l2 3h4l2-3h5M5 5h14l2 8v6H3v-6z" />
      </svg>
      <strong>{title}</strong>
      {description ? <p>{description}</p> : null}
      {children}
    </div>
  );
}

/** 读取失败：页面内的提示条，带重试。所有页面的出错态都用它。 */
export function ErrorNotice({ message, onRetry }: { message: string; onRetry: () => void }) {
  return (
    <div class="notice notice-bad" role="alert">
      <span>{message}</span>
      <button class="btn btn-small" type="button" onClick={onRetry}>
        重试
      </button>
    </div>
  );
}
