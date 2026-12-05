/** 读取中的占位：保持与真实内容相同的形状，数据到达时页面不跳动。 */

export function PosterSkeletons({ count, className = "film-wall" }: { count: number; className?: string }) {
  return (
    <div class={className} aria-hidden="true">
      {Array.from({ length: count }, (_, index) => (
        <span key={index} class="film-card skeleton-card">
          <span class="poster skeleton" />
          <span class="skeleton skeleton-line" />
          <span class="skeleton skeleton-line is-short" />
        </span>
      ))}
    </div>
  );
}

/** 列表的骨架：一行行细条（遴选、在途、馆志）。 */
export function ListSkeleton({ rows = 6, lines = 2 }: { rows?: number; lines?: number }) {
  return (
    <div aria-hidden="true">
      {Array.from({ length: rows }, (_, index) => (
        <div key={index} class="skeleton-row">
          {Array.from({ length: lines }, (_, line) => (
            <span key={line} class={`skeleton skeleton-line${line ? " is-short" : ""}`} />
          ))}
        </div>
      ))}
    </div>
  );
}

/** 卡片的骨架：每张卡片几行细条（遴选、馆务概览）。 */
export function CardsSkeleton({ cards = 3 }: { cards?: number }) {
  return (
    <div aria-hidden="true">
      {Array.from({ length: cards }, (_, index) => (
        <div key={index} class="card skeleton-card-body">
          <span class="skeleton skeleton-line is-title" />
          <span class="skeleton skeleton-line" />
          <span class="skeleton skeleton-line is-short" />
        </div>
      ))}
    </div>
  );
}

export function HomeSkeleton() {
  return (
    <div aria-hidden="true">
      <div class="home-top">
        <div class="card hero">
          <span class="skeleton skeleton-line is-short" />
          <span class="skeleton skeleton-figure" />
          <span class="skeleton skeleton-bar" />
        </div>
        <div class="card todo-card">
          <span class="skeleton skeleton-line is-short" />
        </div>
      </div>
      <section class="shelf">
        <span class="skeleton skeleton-line is-title" />
        <PosterSkeletons count={10} className="shelf-row" />
      </section>
      <section class="shelf">
        <span class="skeleton skeleton-line is-title" />
        <PosterSkeletons count={10} className="shelf-row" />
      </section>
    </div>
  );
}

export function DrawerSkeleton() {
  return (
    <div class="film-hero" aria-hidden="true">
      <span class="poster skeleton" />
      <span class="film-meta">
        <span class="skeleton skeleton-line is-title" />
        <span class="skeleton skeleton-line" />
        <span class="skeleton skeleton-line is-short" />
      </span>
    </div>
  );
}
