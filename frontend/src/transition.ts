/**
 * 页面级转场：切换页面、打开 / 关闭影片详情、切换主题时用 View Transitions 衔接前后两帧。
 * 这里只负责“何时拍下前后两帧”，具体的动作全在 styles/motion.css（按 html[data-vt] 区分种类）。
 * 浏览器不支持或开启了“减少动态效果”时直接更新，不做任何过渡。
 */
export type TransitionKind = "page" | "film" | "theme";

const reducedMotion = (): boolean => window.matchMedia("(prefers-reduced-motion: reduce)").matches;

export const canTransition = (): boolean => typeof document.startViewTransition === "function" && !reducedMotion();

/** 影片详情与它的海报共用这个名字：海报在打开前拿到它，详情弹窗从海报的位置展开，关闭时缩回去。 */
const FOCUS_NAME = "film-focus";

export const filmPoster = (filmId: number): HTMLElement | null =>
  document.querySelector<HTMLElement>(`.film-card[data-film="${filmId}"] .poster`);

/**
 * 运行一次转场。update 返回的 Promise 在新页面渲染完成时 resolve；
 * before / after 分别在拍旧帧前、拍新帧前调用（用来给海报临时挂上共享名字）。
 */
export const runTransition = (
  kind: TransitionKind,
  update: () => void | Promise<void>,
  hooks: { before?: () => void; after?: () => void } = {},
): void => {
  if (!canTransition()) {
    void update();
    return;
  }
  const root = document.documentElement;
  root.dataset.vt = kind;
  hooks.before?.();
  const transition = document.startViewTransition(async () => {
    await update();
    hooks.after?.();
  });
  // 连续点击时上一次转场会被跳过，它的 ready 随之 reject：这是正常情况，不算错误。
  transition.ready.catch(() => undefined);
  const cleanup = () => {
    if (root.dataset.vt === kind) delete root.dataset.vt;
    for (const element of document.querySelectorAll<HTMLElement>(`[style*="${FOCUS_NAME}"]`)) element.style.viewTransitionName = "";
  };
  transition.finished.then(cleanup, cleanup);
};

/** 打开影片详情：拍旧帧时海报叫 film-focus，新帧里换成详情弹窗叫这个名字（海报必须先摘掉，名字不能重复）。 */
export const openFilmHooks = (filmId: number) => {
  const poster = filmPoster(filmId);
  return {
    before: () => {
      if (poster) poster.style.viewTransitionName = FOCUS_NAME;
    },
    after: () => {
      if (poster) poster.style.viewTransitionName = "";
    },
  };
};

/** 关闭影片详情：旧帧里是详情弹窗，新帧里由列表中那张海报接过名字，弹窗缩回海报。 */
export const closeFilmHooks = (filmId: number) => ({
  after: () => {
    const poster = filmPoster(filmId);
    if (poster) poster.style.viewTransitionName = FOCUS_NAME;
  },
});

/** 主题切换从这个点向外扩散（通常是被点的主题按钮的中心）。 */
export const setTransitionOrigin = (origin: Element | null | undefined): void => {
  const root = document.documentElement;
  if (!origin) {
    root.style.removeProperty("--vt-x");
    root.style.removeProperty("--vt-y");
    return;
  }
  const rect = origin.getBoundingClientRect();
  root.style.setProperty("--vt-x", `${Math.round(rect.left + rect.width / 2)}px`);
  root.style.setProperty("--vt-y", `${Math.round(rect.top + rect.height / 2)}px`);
};
