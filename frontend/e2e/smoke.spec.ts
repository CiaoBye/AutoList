import { expect, test, type Page } from "@playwright/test";

const ROUTES = [
  "#/", "#/films", "#/pick", "#/downloads", "#/complete", "#/complete?tab=director", "#/timeline",
  "#/settings", "#/settings/services", "#/settings/sync", "#/settings/sites",
  "#/settings/playlists", "#/settings/rules", "#/settings/appearance", "#/settings/backups", "#/settings/logs",
];
const WIDTHS = [1440, 1024, 768, 375];

// 运行态顶栏文案最长的一档：寻片中 12 / 50；异常态取 2 项服务异常。
const RUNNING_TASK = {
  id: 7, parent_task_id: null, playlist_id: 1, trigger: "manual", status: "running",
  range_start: 1, range_end: 50, total: 50, completed: 12, matched: 9, error_message: null,
  created_at: "2026-01-01 00:00:00", updated_at: "2026-01-01 00:10:00",
  attempt_summary: { total: 12, ok: 12, failed: 0 },
};
const connection = (failing: number) => ({
  ok: failing === 0, message: "", version: "smoke",
  providers: {
    tmdb: { configured: true, ok: failing < 1 },
    emby: { configured: true, ok: failing < 2 },
    moviepilot: { configured: true, ok: true },
  },
});

function watchErrors(page: Page): string[] {
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(`pageerror: ${error.message}`));
  page.on("console", (msg) => {
    if (msg.type() === "error") errors.push(`console: ${msg.text()}`);
  });
  return errors;
}

for (const width of WIDTHS) {
  test(`全部页面可渲染且无横向溢出 @${width}`, async ({ page }) => {
    const errors = watchErrors(page);
    await page.setViewportSize({ width, height: 900 });
    for (const route of ROUTES) {
      await page.goto(`/${route}`);
      await page.waitForLoadState("networkidle");
      await expect(page.locator("#app, main").first(), route).not.toBeEmpty();
      await expect(page.getByText("页面不存在"), route).toHaveCount(0);
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
      expect(overflow, `${route} 横向溢出`).toBeLessThanOrEqual(0);
    }
    expect(errors).toEqual([]);
  });
}

test("hash 路由支持刷新与前进后退", async ({ page }) => {
  await page.goto("/#/settings/rules");
  await page.reload();
  await expect(page).toHaveURL(/#\/settings\/rules$/);
  await page.goto("/#/timeline");
  await page.goBack();
  await expect(page).toHaveURL(/#\/settings\/rules$/);
  await page.goForward();
  await expect(page).toHaveURL(/#\/timeline$/);
});

test("四套主题可切换", async ({ page }) => {
  const errors = watchErrors(page);
  await page.goto("/#/settings/appearance");
  await page.waitForLoadState("networkidle");
  for (const theme of ["paper", "jade", "lacquer", "darkroom"]) {
    await page.evaluate((id) => document.documentElement.setAttribute("data-theme", id), theme);
    const bg = await page.evaluate(() => getComputedStyle(document.body).backgroundColor);
    expect(bg, theme).not.toBe("");
  }
  expect(errors).toEqual([]);
});

test("不存在的页面给出提示", async ({ page }) => {
  await page.goto("/#/nowhere");
  await expect(page.locator("body")).toContainText(/不存在|未找到/);
});

async function checkTopnavAt375(page: Page): Promise<void> {
  const errors = watchErrors(page);
  const overflow = () => page.evaluate(() => {
    const nav = document.querySelector(".topnav");
    return Math.max(document.documentElement.scrollWidth - window.innerWidth, nav ? nav.scrollWidth - nav.clientWidth : 0);
  });
  await page.route("**/api/search-tasks*", (route) => route.fulfill({ json: [RUNNING_TASK] }));
  await page.route("**/api/connection*", (route) => route.fulfill({ json: connection(0) }));
  await page.goto("/#/");
  await page.waitForLoadState("networkidle");
  await expect(page.locator(".nav-status")).toHaveClass(/is-busy/);
  await expect(page.locator(".nav-status-compact")).toHaveText("12/50");
  await expect(page.locator(".nav-status-full")).toBeHidden();
  expect(await overflow(), "寻片中 12 / 50 时顶栏溢出").toBeLessThanOrEqual(0);

  await page.unroute("**/api/search-tasks*");
  await page.unroute("**/api/connection*");
  await page.route("**/api/search-tasks*", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/connection*", (route) => route.fulfill({ json: connection(2) }));
  await page.reload();
  await page.waitForLoadState("networkidle");
  await expect(page.locator(".nav-status")).toHaveClass(/is-bad/);
  await expect(page.locator(".nav-status-compact")).toHaveText("2 异常");
  expect(await overflow(), "2 项服务异常时顶栏溢出").toBeLessThanOrEqual(0);
  expect(errors).toEqual([]);
}

test("375px 下顶栏忙碌与异常态不横向溢出", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await checkTopnavAt375(page);
});

test.describe("375px 触屏（控件高度 44px）", () => {
  test.use({ viewport: { width: 375, height: 812 }, hasTouch: true, isMobile: true });
  test("顶栏忙碌与异常态不横向溢出", async ({ page }) => {
    await checkTopnavAt375(page);
  });
});

test("全局搜索可用快捷键打开并直达页面", async ({ page }) => {
  const errors = watchErrors(page);
  await page.goto("/#/");
  await page.waitForLoadState("networkidle");
  await page.keyboard.press("Control+k");
  await expect(page.locator("dialog.palette")).toBeVisible();
  await page.keyboard.type("备份");
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/#\/settings\/backups$/);
  await expect(page.locator("dialog.palette")).toHaveCount(0);
  expect(errors).toEqual([]);
});
