export const PosterSkeletons = ({ count, className = "film-wall" }: { count: number; className?: string }) => (
  <div class={className} aria-hidden="true">
    {Array.from({ length: count }, (_, i) => <span key={i} class="film-card skeleton-card"><span class="poster skeleton" /><span class="skeleton skeleton-line" /><span class="skeleton skeleton-line is-short" /></span>)}
  </div>
);

export const ListSkeleton = ({ rows = 6, lines = 2 }: { rows?: number; lines?: number }) => (
  <div aria-hidden="true">
    {Array.from({ length: rows }, (_, i) => <div key={i} class="skeleton-row">{Array.from({ length: lines }, (_, l) => <span key={l} class={`skeleton skeleton-line${l ? " is-short" : ""}`} />)}</div>)}
  </div>
);

export const CardsSkeleton = ({ cards = 3 }: { cards?: number }) => (
  <div aria-hidden="true">
    {Array.from({ length: cards }, (_, i) => <div key={i} class="card skeleton-card-body"><span class="skeleton skeleton-line is-title" /><span class="skeleton skeleton-line" /><span class="skeleton skeleton-line is-short" /></div>)}
  </div>
);

export const HomeSkeleton = () => (
  <div aria-hidden="true">
    <div class="home-top">
      <div class="card hero"><span class="skeleton skeleton-line is-short" /><span class="skeleton skeleton-figure" /><span class="skeleton skeleton-bar" /></div>
      <div class="card todo-card"><span class="skeleton skeleton-line is-short" /></div>
    </div>
    <section class="shelf"><span class="skeleton skeleton-line is-title" /><PosterSkeletons count={10} className="shelf-row" /></section>
    <section class="shelf"><span class="skeleton skeleton-line is-title" /><PosterSkeletons count={10} className="shelf-row" /></section>
  </div>
);

export const DrawerSkeleton = () => (
  <div class="film-hero" aria-hidden="true">
    <span class="poster skeleton" />
    <span class="film-meta"><span class="skeleton skeleton-line is-title" /><span class="skeleton skeleton-line" /><span class="skeleton skeleton-line is-short" /></span>
  </div>
);
