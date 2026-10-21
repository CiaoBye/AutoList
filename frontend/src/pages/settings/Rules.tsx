import { useEffect, useState } from "preact/hooks";
import { api, ApiError } from "../../api";
import { useLoad } from "../../hooks";
import type { CandidateAnalysis, ReleaseGroupCatalog } from "../../types";
import { CardHead, DirtyNote, SectionHead, useAction } from "./shared";
import { useSettingsForm } from "./useSettingsForm";

interface Profile {
  id: string;
  label: string;
  enabled: boolean;
  codecs: string[];
  groups: string[];
  tier: number;
}

interface Policy {
  profiles: Profile[];
  resolution_order: string[];
  hard_exclusions: { id: string; label: string; enabled: boolean }[];
  custom_release_groups: string[];
  candidate_limit: number;
}

interface Draft {
  policy: Policy;
  groupText: Record<string, string>;
  customText: string;
}

const RESOLUTIONS = ["2160p", "1080p", "720p"];

const splitGroups = (value: string): string[] => [
  ...new Set(value.split(/[,，\s]+/).map((item) => item.trim().toUpperCase()).filter(Boolean)),
];

const draftOf = (policy: Policy): Draft => ({
  policy,
  groupText: Object.fromEntries((policy.profiles || []).map((profile) => [profile.id, profile.groups.join(", ")])),
  customText: (policy.custom_release_groups || []).join("\n"),
});

/** 页面上的规则（含未保存的修改）整理成提交给服务端的格式。 */
const collect = ({ policy, groupText, customText }: Draft): Policy => ({
  ...policy,
  profiles: policy.profiles.map((profile) => ({ ...profile, groups: splitGroups(groupText[profile.id] ?? profile.groups.join(",")) })),
  custom_release_groups: customText.split("\n").map((item) => item.trim()).filter(Boolean),
});

const VERDICT: Record<string, { text: string; className: string }> = {
  preferred: { text: "可入馆 · 推荐", className: "is-ok" },
  fallback: { text: "可入馆 · 保底，需要你确认", className: "is-warn" },
  excluded: { text: "不能入馆", className: "is-bad" },
};

/** 标题试算：放在页面最上面，规则或输入变化后自动按当前页面上的规则重算。 */
function Trial({ rules, valid, order }: { rules: Policy | null; valid: boolean; order: string[] }) {
  const [trial, setTrial] = useState({ title: "", seeders: "10", free: false });
  const [preview, setPreview] = useState<{ result?: CandidateAnalysis; error?: string } | null>(null);
  const [evaluating, setEvaluating] = useState(false);
  const rulesKey = rules ? JSON.stringify(rules) : "";
  const title = trial.title.trim();

  useEffect(() => {
    if (!title || !rules || !valid) {
      setPreview(null);
      return;
    }
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      setEvaluating(true);
      try {
        const result = await api<CandidateAnalysis>("/api/config/score-preview", {
          method: "POST",
          signal: controller.signal,
          body: { title, seeders: Number(trial.seeders) || 0, volume_factor: trial.free ? 0 : 1, candidate_policy: rules },
        });
        setPreview({ result });
      } catch (error) {
        if (controller.signal.aborted) return;
        setPreview({ error: error instanceof ApiError ? error.message : "试算失败" });
      } finally {
        if (!controller.signal.aborted) setEvaluating(false);
      }
    }, 350);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [title, trial.seeders, trial.free, rulesKey, valid]);

  const result = preview?.result;
  const verdict = result ? VERDICT[result.recommendation] || VERDICT.excluded : null;
  const rank = result ? order.indexOf(result.resolution) : -1;

  return (
    <section class="card setting-card rules-trial" aria-labelledby="trial-title">
      <CardHead id="trial-title" title="试一试" note="粘贴一个发布名，看它按下面的规则能不能入馆" />
      <div class="setting-card-body">
        <div class="rules-trial-inputs">
          <label class="field">
            <span>发布名</span>
            <input
              value={trial.title}
              placeholder="Casablanca 1942 1080p BluRay x265 10bit-CHD"
              onInput={(event) => { const next = (event.target as HTMLInputElement).value; setTrial((current) => ({ ...current, title: next })); }}
            />
          </label>
          <label class="field">
            <span>做种人数</span>
            <input type="number" min={0} value={trial.seeders} onInput={(event) => { const next = (event.target as HTMLInputElement).value; setTrial((current) => ({ ...current, seeders: next })); }} />
          </label>
          <label class="field">
            <span>免费</span>
            <input class="switch" type="checkbox" role="switch" checked={trial.free} onChange={(event) => { const next = (event.target as HTMLInputElement).checked; setTrial((current) => ({ ...current, free: next })); }} />
          </label>
        </div>
        {!title ? null : !valid ? (
          <p class="notice notice-bad">规则有误，修正后再试算。</p>
        ) : preview?.error ? (
          <p class="notice notice-bad">{preview.error}</p>
        ) : result && verdict ? (
          <>
            <div class={`trial-verdict ${verdict.className}`} role="status" aria-busy={evaluating}>
              <strong>{verdict.text}</strong>
              <span>{result.eligible ? `命中“${result.profile_label}”` : result.exclusion_reason}</span>
            </div>
            <dl class="trial-facts">
              <div><dt>分辨率</dt><dd>{result.resolution} · {rank >= 0 ? `第 ${rank + 1} 优先` : "不在顺序里，排在最后"}</dd></div>
              <div><dt>编码</dt><dd class="mono">{result.codec}</dd></div>
              <div><dt>制作组</dt><dd class="mono">{result.group || "未识别"}</dd></div>
              <div><dt>来源</dt><dd>{result.source || "—"}</dd></div>
              <div><dt>做种与优惠</dt><dd>{Number(trial.seeders) || 0} 人做种{trial.free ? " · 免费" : ""}</dd></div>
            </dl>
          </>
        ) : (
          <p class="muted settings-note">试算中……</p>
        )}
      </div>
    </section>
  );
}

/** 制作组输入：逗号或空格分隔；输入时按词表补全，词表里没有的组名标黄提示。 */
function GroupField({ id, value, known, label, invalid, onChange }: {
  id: string; value: string; known: Set<string>; label: string; invalid: boolean; onChange: (value: string) => void;
}) {
  const [focused, setFocused] = useState(false);
  const groups = splitGroups(value);
  const last = (value.split(/[,，\s]+/).pop() || "").trim().toUpperCase();
  const taken = new Set(groups);
  const suggestions = focused && last
    ? [...known].filter((name) => name.startsWith(last) && name !== last && !taken.has(name)).slice(0, 6)
    : [];
  const complete = (name: string) => {
    const head = value.replace(/[^,，\s]*$/, "");
    onChange(`${head}${name}, `);
  };
  return (
    <span class="group-field">
      <input
        id={id}
        class="mono"
        value={value}
        aria-invalid={invalid}
        placeholder="制作组，逗号或空格分隔"
        title={label}
        autocomplete="off"
        onFocus={() => setFocused(true)}
        onBlur={() => setFocused(false)}
        onInput={(event) => onChange((event.target as HTMLInputElement).value)}
      />
      {suggestions.length ? (
        <span class="group-suggest" role="listbox" aria-label="词表里的制作组">
          {suggestions.map((name) => (
            <button key={name} class="group-chip" type="button" role="option" aria-selected="false" onMouseDown={(event) => { event.preventDefault(); complete(name); }}>
              {name}
            </button>
          ))}
        </span>
      ) : null}
      {groups.length ? (
        <span class="group-chips">
          {groups.map((name) => (
            <span
              key={name}
              class={`group-chip${known.has(name) ? "" : " is-unknown"}`}
              title={known.has(name) ? undefined : "词表里没有这个制作组；若由自定义规则识别可忽略"}
            >
              {name}
            </span>
          ))}
        </span>
      ) : null}
    </span>
  );
}

/** 分辨率优先顺序：按先后排的小标签，可前移、后移、移除，再从没用到的分辨率里加回来。 */
function ResolutionOrder({ order, valid, onChange }: { order: string[]; valid: boolean; onChange: (next: string[]) => void }) {
  const move = (index: number, step: number) => {
    const next = [...order];
    const target = index + step;
    if (target < 0 || target >= next.length) return;
    [next[index], next[target]] = [next[target], next[index]];
    onChange(next);
  };
  const unused = RESOLUTIONS.filter((item) => !order.includes(item));
  return (
    <span class="order-chips" role="group" aria-label="分辨率优先顺序">
      {order.map((value, index) => (
        <span key={value} class="order-chip">
          <span class="order-rank">{index + 1}</span>
          <strong class="mono">{value}</strong>
          <button class="order-btn" type="button" aria-label={`${value} 前移`} disabled={index === 0} onClick={() => move(index, -1)}>←</button>
          <button class="order-btn" type="button" aria-label={`${value} 后移`} disabled={index === order.length - 1} onClick={() => move(index, 1)}>→</button>
          <button class="order-btn" type="button" aria-label={`移除 ${value}`} disabled={order.length <= 1} onClick={() => onChange(order.filter((item) => item !== value))}>×</button>
        </span>
      ))}
      {unused.map((value) => (
        <button key={value} class="order-add" type="button" aria-label={`加入 ${value}`} onClick={() => onChange([...order, value])}>
          + {value}
        </button>
      ))}
      {valid ? null : <span class="text-issue">分辨率顺序不能重复</span>}
    </span>
  );
}

/** 自定义制作组规则：平时只占两行，聚焦或有内容时展开；每行都按正则检查。 */
function CustomRules({ value, onChange }: { value: string; onChange: (value: string) => void }) {
  const [focused, setFocused] = useState(false);
  const bad = value.split("\n").map((line) => line.trim()).filter(Boolean).filter((line) => {
    try {
      new RegExp(line, "i");
      return false;
    } catch {
      return true;
    }
  });
  return (
    <label class="field">
      <span>自定义制作组规则</span>
      <textarea
        rows={focused || value ? 4 : 2}
        class="mono"
        value={value}
        aria-invalid={bad.length > 0}
        placeholder={"例如：MyGroup(?:HD|WEB)?"}
        onFocus={() => setFocused(true)}
        onBlur={() => setFocused(false)}
        onInput={(event) => onChange((event.target as HTMLTextAreaElement).value)}
      />
      {bad.length ? (
        <small class="field-hint text-issue">有 {bad.length} 行不是有效的正则：{bad[0]}</small>
      ) : (
        <small class="field-hint">每行一条正则，不区分大小写；会拒绝可能导致性能问题的写法。</small>
      )}
    </label>
  );
}

/** 内置制作组词表：默认折叠，可搜索；已被首选或保底使用的组高亮。 */
function Vocabulary({ names, usage }: { names: string[]; usage: Map<string, "preferred" | "fallback"> }) {
  const [query, setQuery] = useState("");
  const needle = query.trim().toUpperCase();
  const shown = needle ? names.filter((name) => name.toUpperCase().includes(needle)) : names;
  const used = names.filter((name) => usage.has(name.toUpperCase())).length;
  return (
    <details class="vocab">
      <summary class="muted">查看内置制作组（{names.length} 个，{used} 个已在上面使用）</summary>
      <div class="vocab-body">
        <input type="search" value={query} placeholder="搜索制作组" aria-label="搜索内置制作组" onInput={(event) => setQuery((event.target as HTMLInputElement).value)} />
        <p class="muted settings-note">
          <span class="badge st-in_library">首选使用</span> <span class="badge st-candidates">保底使用</span> <span class="badge st-missing">未使用</span>
        </p>
        <div class="chip-cloud">
          {shown.map((name) => {
            const tier = usage.get(name.toUpperCase());
            return (
              <span key={name} class={`badge ${tier === "preferred" ? "st-in_library" : tier === "fallback" ? "st-candidates" : "st-missing"}`}>
                {name}
              </span>
            );
          })}
          {shown.length ? null : <span class="muted">没有匹配的制作组</span>}
        </div>
      </div>
    </details>
  );
}

export function Rules() {
  const config = useLoad<{ candidate_policy?: string; candidate_limit?: string }>((signal) => api("/api/config", { signal }), []);
  const catalog = useLoad<ReleaseGroupCatalog>((signal) => api<ReleaseGroupCatalog>("/api/config/release-groups", { signal }), []);
  const [saved, setSaved] = useState<Policy | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const { busy, run } = useAction();

  useEffect(() => {
    if (!config.data) return;
    try {
      const parsed = JSON.parse(config.data.candidate_policy || "{}") as Policy;
      setSaved(parsed);
      setDraft(draftOf(parsed));
    } catch {
      // 规则解析失败时保持读取中的提示。
    }
  }, [config.data]);

  const rules = draft ? collect(draft) : null;
  const dirty = Boolean(rules && saved && JSON.stringify(rules) !== JSON.stringify(collect(draftOf(saved))));
  const orderValid = rules ? new Set(rules.resolution_order).size === rules.resolution_order.length : false;
  const profilesValid = rules ? rules.profiles.every((profile) => profile.groups.length > 0) : false;
  const valid = orderValid && profilesValid;

  useEffect(() => {
    if (!dirty) return;
    const warn = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);

  if (config.error && !config.data) return <div class="notice notice-bad" role="alert">规则读取失败：{config.error.message}</div>;
  if (!draft || !saved || !rules) return <p class="muted">正在读取入馆标准……</p>;

  const { policy, groupText, customText } = draft;
  const order = policy.resolution_order;
  const known = new Set((catalog.data?.builtin_names || []).map((name) => name.toUpperCase()));
  // 词表里的组被哪一档使用：首选（推荐档）优先于保底。
  const usage = new Map<string, "preferred" | "fallback">();
  for (const profile of rules.profiles) {
    if (!profile.enabled) continue;
    for (const name of profile.groups) {
      if (profile.tier === 1 || !usage.has(name)) usage.set(name, profile.tier === 1 ? "preferred" : "fallback");
    }
  }
  // 基于最新草稿修改，避免连续操作时用到旧值。
  const update = (change: (current: Draft) => Draft) => setDraft((current) => (current ? change(current) : current));
  const updatePolicy = (change: (current: Policy) => Policy) => update((current) => ({ ...current, policy: change(current.policy) }));
  const replaceAt = <T,>(list: T[], index: number, change: (item: T) => T) => list.map((item, position) => (position === index ? change(item) : item));

  const save = (event: Event) => {
    event.preventDefault();
    void run(
      () => api("/api/config", { method: "PUT", body: { candidate_policy: rules, candidate_limit: rules.candidate_limit } }),
      "入馆标准已保存，将用于下一次寻片",
      async () => {
        await Promise.all([config.reload(), catalog.reload()]);
      },
    );
  };

  return (
    <div class="settings-form">
      <SectionHead title="馆规" />

      <div class="rules-layout">
        <Trial rules={rules} valid={valid} order={order} />
        <form class="rules-main" onSubmit={save}>
          <section class="card setting-card" aria-labelledby="rules-exclusions">
            <CardHead id="rules-exclusions" title="硬性排除" note="点击切换：红色 = 排除，划线 = 已放开" />
            <div class="setting-card-body">
              <div class="rule-tags">
                {policy.hard_exclusions.map((rule, index) => (
                  <button
                    key={rule.id}
                    class="rule-tag"
                    type="button"
                    aria-pressed={rule.enabled}
                    title={rule.enabled ? "已排除，点击放开" : "已放开，点击恢复排除"}
                    onClick={() =>
                      updatePolicy((current) => ({ ...current, hard_exclusions: replaceAt(current.hard_exclusions, index, (item) => ({ ...item, enabled: !item.enabled })) }))
                    }
                  >
                    {rule.label}
                  </button>
                ))}
              </div>
              <p class="muted settings-note rules-fixed">
                不可调整的固定排除：0 人做种、制作组未识别、多分辨率合集、制作组与编码不符。
              </p>
            </div>
          </section>

          <section class="card setting-card" aria-labelledby="rules-profiles">
            <CardHead id="rules-profiles" title="允许组合" />
            {policy.profiles.map((profile, index) => {
              const empty = splitGroups(groupText[profile.id] ?? "").length === 0;
              return (
                <div key={profile.id} class={`setting-row setting-row-field${profile.enabled ? "" : " is-off"}`}>
                  <label class="setting-row-text" for={`profile-${profile.id}`}>
                    <strong>
                      {profile.label} <span class={`badge ${profile.tier === 1 ? "st-in_library" : "st-candidates"}`}>{profile.tier === 1 ? "推荐" : "保底"}</span>
                    </strong>
                    <small class={empty ? "text-issue" : undefined}>
                      编码 <span class="mono">{profile.codecs.join(" / ")}</span>
                      {empty ? " · 至少需要一个制作组" : ""}
                    </small>
                  </label>
                  <span class="setting-row-control">
                    <GroupField
                      id={`profile-${profile.id}`}
                      value={groupText[profile.id] ?? ""}
                      known={known}
                      label="制作组，逗号或空格分隔"
                      invalid={empty}
                      onChange={(value) => update((current) => ({ ...current, groupText: { ...current.groupText, [profile.id]: value } }))}
                    />
                    <input
                      class="switch"
                      type="checkbox"
                      role="switch"
                      aria-label={`启用${profile.label}`}
                      checked={profile.enabled}
                      onChange={(event) => {
                        const enabled = (event.target as HTMLInputElement).checked;
                        updatePolicy((current) => ({ ...current, profiles: replaceAt(current.profiles, index, (item) => ({ ...item, enabled })) }));
                      }}
                    />
                  </span>
                </div>
              );
            })}
          </section>

          <section class="card setting-card" aria-labelledby="rules-order">
            <CardHead id="rules-order" title="分辨率与数量" />
            <div class="setting-row setting-row-field">
              <span class="setting-row-text">
                <strong>分辨率优先顺序</strong>
                <small>排在前面的分辨率优先入选</small>
              </span>
              <span class="setting-row-control rules-order">
                <ResolutionOrder order={order} valid={orderValid} onChange={(next) => updatePolicy((current) => ({ ...current, resolution_order: next }))} />
              </span>
            </div>
            <div class="setting-row">
              <label class="setting-row-text" for="rules-limit">
                <strong>每部影片保留候选数</strong>
              </label>
              <span class="setting-row-control setting-row-control-narrow">
                <input
                  id="rules-limit"
                  type="number"
                  min={1}
                  max={20}
                  value={policy.candidate_limit}
                  onInput={(event) => {
                    const limit = Math.min(20, Math.max(1, Number((event.target as HTMLInputElement).value) || 6));
                    updatePolicy((current) => ({ ...current, candidate_limit: limit }));
                  }}
                />
              </span>
            </div>
          </section>

          <section class="card setting-card" aria-labelledby="rules-groups">
            <CardHead
              id="rules-groups"
              title="制作组词表"
              note={catalog.data ? `内置 ${catalog.data.builtin_names.length} 个制作组（${catalog.data.builtin_count} 条识别规则），自定义 ${catalog.data.custom_count} 条` : "正在读取词表……"}
            />
            <div class="setting-card-body">
              <CustomRules value={customText} onChange={(value) => update((current) => ({ ...current, customText: value }))} />
              {catalog.data ? <Vocabulary names={catalog.data.builtin_names} usage={usage} /> : null}
            </div>
          </section>

          <SettingSwitch id="rules-upgrade" title="升级画质" label="启用升级画质" hint="关闭后停用书目、遴选、影片详情里的升级入口" field="upgrade_enabled" />
          <SettingSwitch id="rules-slow" title="搜索省请求" label="慢站点只在候选不足时才搜" hint="平均每个检索词超过 6 秒的站点，其他站点找不到足够候选时才搜" field="search_slow_as_supplement" />

          <div class={`card save-bar${dirty ? " is-dirty" : ""}`}>
            <DirtyNote dirty={dirty} onReset={() => setDraft(draftOf(saved))} />
            <button class="btn btn-primary" type="submit" disabled={busy || !dirty || !valid}>
              {busy ? "保存中…" : "保存入馆标准"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

/** 馆规页的一个即时保存的开关：改动立刻写入设置，不用再点保存。 */
function SettingSwitch({ id, title, label, hint, field }: {
  id: string; title: string; label: string; hint: string; field: "upgrade_enabled" | "search_slow_as_supplement";
}) {
  const { settings } = useSettingsForm([field]);
  const { busy, run } = useAction();
  const enabled = settings.data?.[field] !== false;
  return (
    <section class="card setting-card" aria-labelledby={id}>
      <CardHead id={id} title={title} />
      {settings.data ? (
        <label class="setting-row">
          <span class="setting-row-text">
            <strong>{label}</strong>
            <small>{hint}</small>
          </span>
          <input
            class="switch"
            type="checkbox"
            role="switch"
            checked={enabled}
            disabled={busy}
            onChange={(event) => {
              const value = (event.target as HTMLInputElement).checked;
              void run(
                () => api("/api/settings", { method: "PUT", body: { [field]: value } }),
                value ? `已启用${title}` : `已关闭${title}`,
                settings.reload,
              );
            }}
          />
        </label>
      ) : (
        <p class="muted setting-card-body">正在读取设置……</p>
      )}
    </section>
  );
}
