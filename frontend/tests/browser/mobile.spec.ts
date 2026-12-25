import { expect, test, type Page, type Locator } from "@playwright/test";

async function press(control: Locator) {
  if (test.info().project.use.hasTouch) await control.tap();
  else await control.click();
}

async function fileAction(page: Page, name: string) {
  const files = page.getByRole("button", { name: "Files", exact: true });
  await press(await files.isVisible() ? files : page.getByRole("button", { name: "More", exact: true }));
  await press(page.getByRole("button", { name, exact: true }));
}

async function fitsScreen(page: Page) {
  if (await page.locator(".modal").count()) await expect(page.locator(".modal").last()).toHaveCSS("transform", "none");
  const overflow = await page.evaluate(() => {
    const targets = [document.documentElement, document.body, ...document.querySelectorAll<HTMLElement>(".content, .toolbar, .modal-body, .table-region")];
    return targets.filter((el) => el.scrollWidth > el.clientWidth + 1).map((el) => ({ element: el.className || el.tagName, width: el.clientWidth, scroll: el.scrollWidth }));
  });
  expect(overflow).toEqual([]);
}

test("all main screens fit and navigation remains reachable", async ({ page }) => {
  for (const [route, ready] of [["/", ".poster-card"], ["/series/1", ".issue-table"], ["/wanted", ".data-table"], ["/calendar", ".calendar-issue"], ["/library/import", ".import-folder"], ["/activity", ".data-table"], ["/settings", ".site-row"], ["/add", "form input"]]) {
    await page.goto(route);
    await expect(page.locator(ready).first()).toBeVisible();
    for (const summary of await page.locator("details.advanced > summary").all()) await press(summary);
    await fitsScreen(page);
    const nav = await page.getByRole("link", { name: "Settings", exact: true }).boundingBox();
    expect(nav).toBeTruthy();
    expect(nav!.x + nav!.width).toBeLessThanOrEqual(page.viewportSize()!.width + 1);
    expect(nav!.y + nav!.height).toBeLessThanOrEqual(page.viewportSize()!.height + 1);
  }
  await page.locator("form input").fill("Injustice");
  await press(page.getByRole("button", { name: "Search", exact: true }));
  await expect(page.locator(".search-result")).toBeVisible();
  await fitsScreen(page);
  await press(page.locator(".search-result"));
  await expect(page.getByRole("dialog")).toBeVisible();
  await fitsScreen(page);
});

test("series actions, issue search and management dialogs fit", async ({ page }) => {
  await page.goto("/series/1");
  await expect(page.locator(".issue-table")).toBeVisible();
  if (page.viewportSize()!.width <= 1024) {
    const cover = await page.locator("img.cover").boundingBox();
    expect(cover!.width).toBe(104);
    expect(await page.locator(".issue-table td").nth(1).evaluate((el) => getComputedStyle(el, "::before").display)).toBe("none");
    const title = await page.locator(".series-title-block").boundingBox();
    expect(title!.x).toBeGreaterThanOrEqual(cover!.x + cover!.width);
    expect(await page.locator(".series-header").evaluate((el) => getComputedStyle(el).display)).toBe("grid");
  }
  for (const label of ["Browse files", "Rename files", "Clean up", "Search releases"]) {
    if (label === "Search releases") await press(page.getByRole("button", { name: label }));
    else await fileAction(page, label);
    await expect(page.getByRole("dialog")).toBeVisible();
    await expect(page.locator(".modal-body .spinner")).toHaveCount(0);
    await fitsScreen(page);
    await press(page.getByRole("button", { name: "Close dialog" }));
  }
  await press(page.getByRole("button", { name: "Interactive search" }));
  await expect(page.getByRole("dialog")).toBeVisible();
  await fitsScreen(page);
  await press(page.getByRole("button", { name: "Close dialog" }));
  await press(page.getByRole("button", { name: "Edit sources" }));
  await expect(page.getByRole("dialog")).toBeVisible();
  await fitsScreen(page);
});

test("activity tabs retain bulk selection and fit", async ({ page }) => {
  await page.goto("/activity");
  await expect(page.getByRole("checkbox", { name: "Select all downloads" })).toBeVisible();
  await press(page.getByRole("checkbox", { name: "Select all downloads" }));
  await expect(page.getByRole("button", { name: "Remove selected" })).toBeEnabled();
  for (const name of ["Failed", "Jobs", "History"]) {
    await press(page.getByRole("button", { name, exact: true }));
    await expect(page.locator(".data-table tbody tr").first()).toBeVisible();
    await fitsScreen(page);
  }
});

test("scheduled jobs link to monitoring controls and back", async ({ page }) => {
  await page.goto("/activity?tab=jobs");
  await expect(page.getByText("1 checked, 1 failed")).toBeVisible();
  await expect(page.getByText("Paused", { exact: true })).toBeVisible();
  await fitsScreen(page);
  await press(page.getByRole("link", { name: "Automation settings" }));
  const monitor = page.getByRole("switch", { name: "Automatic monitoring" });
  await expect(monitor).toBeInViewport();
  await press(monitor);
  await expect(monitor).toHaveAttribute("aria-checked", "false");
  await press(page.getByRole("link", { name: "View scheduled tasks" }));
  await expect(page.getByText("Series monitor", { exact: true })).toBeVisible();
});

test("monitor preview and pass history fit the screen", async ({ page }) => {
  await page.goto("/activity?tab=jobs");
  const preview = page.getByRole("region", { name: "Monitor preview" });
  await expect(preview.getByText("#36, #37")).toBeVisible();
  await expect(preview.getByText(/refresh metadata first/)).toBeVisible();
  await press(preview.getByText(/Why some issues were not matched/));
  await expect(preview.getByText(/none covered the 3 missing/)).toBeVisible();
  const history = page.getByRole("region", { name: "Monitor history" });
  await press(history.getByRole("button", { name: /Show details/ }));
  await expect(history.getByText(/Library unavailable/)).toBeVisible();
  await fitsScreen(page);
});

test("installed shell gives a reconnect screen and never caches private data", async ({ page, context }) => {
  await page.goto("/series/1");
  await page.evaluate(async () => {
    await navigator.serviceWorker.ready;
    if (!navigator.serviceWorker.controller) await new Promise<void>((resolve) => navigator.serviceWorker.addEventListener("controllerchange", () => resolve(), { once: true }));
  });
  const cached = await page.evaluate(async () => {
    const names = await caches.keys();
    const urls = await Promise.all(names.map(async (name) => (await (await caches.open(name)).keys()).map((request) => new URL(request.url).pathname)));
    return urls.flat();
  });
  expect(cached).toEqual(["/offline.html"]);
  await context.setOffline(true);
  await page.reload();
  await expect(page.getByRole("heading", { name: "Connect to Pullarr" })).toBeVisible();
  await fitsScreen(page);
  await context.setOffline(false);
  await press(page.getByRole("button", { name: "Try again" }));
  await expect(page.locator(".issue-table")).toBeVisible();
});

test("safe areas and a shorter viewport keep controls clear", async ({ page }) => {
  test.skip(page.viewportSize()!.width > 1024, "Phone safe areas");
  await page.goto("/series/1");
  await expect(page.locator(".issue-table")).toBeVisible();
  const styles = await page.evaluate(() => Array.from(document.styleSheets).flatMap((sheet) => Array.from(sheet.cssRules, (rule) => rule.cssText)).join("\n"));
  await page.addStyleTag({ content: styles
    .replace(/env\(safe-area-inset-top(?:,[^)]*)?\)/g, "47px")
    .replace(/env\(safe-area-inset-bottom(?:,[^)]*)?\)/g, "34px")
    .replace(/env\(safe-area-inset-(?:left|right)(?:,[^)]*)?\)/g, "44px") });
  await fitsScreen(page);
  expect(await page.locator(".toolbar").evaluate((el) => parseFloat(getComputedStyle(el).paddingTop))).toBeGreaterThanOrEqual(47);
  expect(await page.locator(".sidebar").evaluate((el) => parseFloat(getComputedStyle(el).paddingBottom))).toBe(34);
  await page.setViewportSize({ width: page.viewportSize()!.width, height: 360 });
  await fileAction(page, "Browse files");
  await expect(page.getByRole("dialog")).toBeVisible();
  await fitsScreen(page);
  const dialog = await page.getByRole("dialog").boundingBox();
  expect(dialog!.y).toBeGreaterThanOrEqual(47);
  expect(dialog!.y + dialog!.height).toBeLessThanOrEqual(361);
  expect(await page.locator(".modal-body").evaluate((el) => parseFloat(getComputedStyle(el).paddingBottom))).toBeGreaterThanOrEqual(34);
  await press(page.getByRole("button", { name: "Close dialog" }));
  await expect(page.getByRole("dialog")).toHaveCount(0);
});

test("Mangarr-style sheets and automation keep the series page compact", async ({ page }) => {
  await page.goto("/series/1");
  await expect(page.locator(".issue-table")).toBeVisible();
  await expect(page.getByLabel("Automatic grabs")).toHaveCount(0);
  await press(page.getByRole("button", { name: "More", exact: true }));
  await press(page.getByRole("button", { name: "Automation", exact: true }));
  const dialog = page.getByRole("dialog", { name: /Series automation/ });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole("heading", { name: "Torrent search options" })).toBeVisible();
  await page.getByLabel("Automatic grabs").selectOption("from_issue");
  await page.getByLabel("Starting issue number").fill("12");
  const saved = page.waitForRequest((request) => request.method() === "PUT" && request.url().endsWith("/api/v1/series/1"));
  await press(page.getByRole("button", { name: "Apply", exact: true }));
  expect((await saved).postDataJSON()).toEqual({ monitor_mode: "from_issue", monitor_from: 12 });
  await fitsScreen(page);
  if (page.viewportSize()!.width <= 1024) {
    await expect(page.locator(".modal")).toHaveCSS("border-top-left-radius", "14px");
    const bounds = await dialog.boundingBox();
    expect(bounds!.y + bounds!.height).toBeLessThanOrEqual(page.viewportSize()!.height + 1);
    expect(await page.locator(".modal-backdrop").evaluate((el) => getComputedStyle(el).alignItems)).toBe("flex-end");
  }
  await press(page.getByRole("button", { name: "Close dialog" }));
  await expect(dialog).toHaveCount(0);
});


test("series actions stay on one row and dismiss without removing the series", async ({ page }) => {
  await page.goto("/series/1");
  const toolbar = page.locator(".series-toolbar");
  await expect(toolbar).toBeVisible();
  await fitsScreen(page);
  const more = toolbar.getByRole("button", { name: "More", exact: true });
  const search = toolbar.getByRole("button", { name: "Search missing" });
  const releases = toolbar.getByRole("button", { name: "Search releases" });
  const y = (await more.boundingBox())!.y;
  for (const button of [search, releases]) {
    await expect(button).toBeInViewport({ ratio: 1 });
    expect((await button.boundingBox())!.y).toBeCloseTo(y, 0);
  }
  await press(more);
  await expect(page.getByRole("button", { name: "Remove series" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(more).toHaveAttribute("aria-expanded", "false");
  await expect(more).toBeFocused();
  await press(page.getByRole("button", { name: "Folders", exact: true }));
  await expect(page.getByText("+ Add folder")).toBeVisible();
  await fitsScreen(page);
  await page.getByLabel("Filter issues").selectOption("downloaded");
  await expect(page.getByText("No issues match this filter.")).toBeVisible();
  await page.getByLabel("Filter issues").selectOption("all");
  await expect(page.locator(".issue-table")).toBeVisible();
});

test("tablet keeps both menus visible and combines them on rotation to phone width", async ({ page }) => {
  test.skip(test.info().project.name !== "iphone-webkit", "Touch WebKit layout");
  await page.setViewportSize({ width: 744, height: 1133 });
  await page.goto("/series/1");
  const files = page.getByRole("button", { name: "Files", exact: true });
  const more = page.getByRole("button", { name: "More", exact: true });
  await expect(files).toBeVisible();
  await fitsScreen(page);
  expect((await files.boundingBox())!.y).toBe((await more.boundingBox())!.y);
  await press(files);
  await expect(page.getByRole("button", { name: "Scan disk" })).toBeVisible();
  await press(more);
  await expect(page.getByRole("button", { name: "Scan disk" })).toHaveCount(0);
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(files).toHaveCount(0);
  await press(more);
  const sheet = page.getByRole("dialog", { name: "Series actions" });
  await expect(sheet.getByRole("button", { name: "Scan disk" })).toBeVisible();
  await expect(sheet.getByRole("button", { name: "Refresh metadata" })).toBeVisible();
  await fitsScreen(page);
});

test("series filters and one-character queries survive opening a library result and going back", async ({ page }) => {
  let searches = 0;
  page.on("request", (request) => {
    if (request.url().includes("/search/metadata?")) searches++;
  });
  await page.goto("/add");
  await page.getByRole("searchbox").fill("X");
  await press(page.getByRole("button", { name: "Search", exact: true }));
  await page.getByLabel("Filter by publisher").selectOption("Dark Horse Comics");
  await page.getByLabel("Filter by start year").selectOption("1994");
  await expect(page.getByText("1 of 2 results")).toBeVisible();
  await fitsScreen(page);
  await press(page.getByRole("link", { name: /Open in library/ }));
  await expect(page).toHaveURL(/\/series\/1$/);
  await page.goBack();
  await expect(page.getByRole("searchbox")).toHaveValue("X");
  await expect(page.getByLabel("Filter by start year")).toHaveValue("1994");
  await expect(page.getByText("1 of 2 results")).toBeVisible();
  expect(searches).toBe(1);
});
