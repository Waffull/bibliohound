import { expect, test, type Page } from "../fixtures";

const counts = {
  pending: 2,
  waiting: 4,
  stuck: 1,
  review: 1,
  attention: 8,
  library: 12,
  downloading: 0,
  declined: 3,
  withdrawn: 5,
  all: 9,
  active: 8,
  sidebar_status: "attention",
};
const row = (id: string) => ({
  id,
  work_id: id,
  work_title: `Book ${id}`,
  owner_name: "You",
  also_waiting: [],
  can_open_book: true,
  can_decide: true,
  can_withdraw: true,
  requested_at: "2026-12-20T00:00:00Z",
  specification: { mode: "ebook" },
  reasons: [
    {
      id: "r",
      active: true,
      kind: "series",
      label: "Bobiverse: The Complete Reading Order",
      approval_status: "approved",
    },
  ],
  targets: [
    {
      slot: "ebook",
      state: "wanted",
      next_action: "downloads",
      message: "",
      status: "stuck",
    },
  ],
  approval_status: "approved",
});

const review = {
  total: 6,
  needs_matching: 3,
  read_issues: 2,
  details: 1,
  reasons: [],
};
const requestLines = [
  ["Pending", "pending", 2],
  ["Waiting for release", "waiting", 4],
  ["Stuck", "stuck", 1],
  ["Download review", "review", 1],
  ["Active", "", 9],
  ["Downloading", "downloading", 0],
  ["In library", "library", 12],
  ["Declined", "declined", 3],
  ["Withdrawn", "withdrawn", 5],
] as const;
const reviewLines = [
  ["Needs matching", "needs-matching", 3],
  ["Couldn't read fully", "read-issue", 2],
  ["Missing details", "details", 1],
] as const;

async function open(page: Page, role: string, path: string) {
  const asked: string[] = [];
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    let data: unknown = { items: [], total: 0 };
    if (url.pathname === "/api/auth/me")
      data = {
        user: { id: "u", username: "u", display_name: "Reader", role },
        csrf_token: "test",
      };
    else if (url.pathname === "/api/setup/onboarding")
      data = { status: "completed" };
    else if (url.pathname === "/api/requests/counts") data = counts;
    else if (url.pathname === "/api/library/review/summary") data = review;
    else if (url.pathname === "/api/requests") {
      asked.push(url.searchParams.get("status") || "");
      data = { items: [row("one")], total: 1, offset: 0, next_offset: null };
    }
    await route.fulfill({ json: data });
  });
  await page.goto(path);
  const menu = page.getByRole("navigation", { name: "Main navigation" });
  return {
    asked,
    menu,
    requests: menu.getByRole("group", { name: "Requests tabs" }),
    review: menu.getByRole("group", { name: "Library review tabs" }),
    arrow: (name: string) => menu.getByRole("button", { name: `${name} tabs` }),
  };
}

test("the admin menu lists each page's own tabs, names and numbers", async ({
  page,
}) => {
  const {
    asked,
    menu,
    requests,
    review: reviewGroup,
  } = await open(page, "admin", "/requests");
  await expect(menu.locator(":scope > a, .nav-group-head > a")).toHaveText([
    /^Discover/,
    /^Following/,
    /^My Library/,
    /^Requests ?8/,
    /^Library review ?6/,
    /^Settings/,
  ]);
  const tabs = page.getByRole("navigation", { name: "Request filters" });
  // Same tabs in the same order, on the page and in the menu.
  await expect(tabs.getByRole("link")).toHaveText(
    requestLines.map(([title]) => new RegExp(`^${title}`)),
  );
  for (const [title, status, count] of requestLines) {
    const line = requests.getByRole("link", {
      name: new RegExp(`^${title} ?${count} requests$`),
    });
    await line.click();
    await expect(page).toHaveURL(
      status ? new RegExp(`status=${status}$`) : /\/requests$/,
    );
    await expect(line).toHaveAttribute("aria-current", "page");
    await expect(
      tabs.getByRole("link", { name: title, exact: true }),
    ).toHaveAttribute("aria-current", "page");
    if (status) await expect.poll(() => asked.at(-1)).toBe(status);
  }
  // The open list is marked by an underline, never by color alone.
  await expect(requests.locator("a.active")).toHaveCSS(
    "text-decoration-line",
    "underline",
  );
  await menu.getByRole("link", { name: /^Library review/ }).click();
  await expect(page).toHaveURL(/\/review$/);
  // The other group closes once the pointer leaves the menu, so nothing jumps under it.
  await page.mouse.move(900, 500);
  await expect(requests).toBeHidden();
  for (const [title, kind, count] of reviewLines) {
    await reviewGroup
      .getByRole("link", { name: new RegExp(`^${title} ?${count} library`) })
      .click();
    await expect(page).toHaveURL(new RegExp(`kind=${kind}`));
    await expect(
      page
        .getByRole("navigation", { name: "Review filter" })
        .getByRole("link", { name: new RegExp(`^${title}`) }),
    ).toHaveAttribute("aria-current", "page");
  }
});

test("menu groups open by mouse-over, arrow and keyboard, and start closed", async ({
  page,
}) => {
  const {
    menu,
    requests,
    review: reviewGroup,
    arrow,
  } = await open(page, "admin", "/following");
  await expect(menu.getByRole("link", { name: /^Requests/ })).toBeVisible();
  await expect(requests).toBeHidden();
  await expect(reviewGroup).toBeHidden();
  await expect(arrow("Requests")).toHaveAttribute("aria-expanded", "false");

  await menu.getByRole("link", { name: /^Requests/ }).hover();
  await expect(requests).toBeVisible();
  await expect(reviewGroup).toBeHidden();
  // Into its lines: still open. Out of the menu: closed again.
  await requests.getByRole("link", { name: /^Stuck/ }).hover();
  await expect(requests).toBeVisible();
  await page.mouse.move(900, 500);
  await expect(requests).toBeHidden();

  await arrow("Library review").focus();
  await page.keyboard.press("Enter");
  await expect(reviewGroup).toBeVisible();
  await expect(arrow("Library review")).toHaveAttribute(
    "aria-expanded",
    "true",
  );
  await page.keyboard.press("Space");
  await expect(reviewGroup).toBeHidden();
  await expect(page).toHaveURL(/\/following$/);
});

test.describe("on a touch screen", () => {
  test.use({ hasTouch: true });
  for (const width of [1440, 900, 390])
    test(`the arrow opens a group and the name its page at ${width} px`, async ({
      page,
    }) => {
      await page.setViewportSize({ width, height: 900 });
      const { menu, requests, arrow } = await open(page, "admin", "/following");
      const phone = page.getByRole("button", { name: /menu/i }).first();
      if (width === 390) await phone.tap();
      await expect(requests).toBeHidden();
      await arrow("Requests").tap();
      await expect(requests).toBeVisible();
      await expect(page).toHaveURL(/\/following$/);
      await arrow("Requests").tap();
      await expect(requests).toBeHidden();
      await arrow("Requests").tap();
      for (const target of [
        arrow("Requests"),
        requests.getByRole("link").first(),
      ])
        expect((await target.boundingBox())!.height).toBeGreaterThanOrEqual(28);
      expect(
        await page.evaluate(
          () => document.documentElement.scrollWidth - innerWidth,
        ),
      ).toBeLessThanOrEqual(0);
      await requests.getByRole("link", { name: /^Stuck/ }).tap();
      await expect(page).toHaveURL(/status=stuck$/);
      if (width === 390) await phone.tap();
      await menu.getByRole("link", { name: /^Requests/ }).tap();
      await expect(page).toHaveURL(/\/requests$/);
    });
});

test("members keep their single Requests entry", async ({ page }) => {
  const { menu } = await open(page, "member", "/requests");
  await expect(menu.getByRole("link", { name: /Requests/ })).toHaveCount(1);
  await expect(menu.getByRole("button")).toHaveCount(0);
  await expect(menu.getByText("Library review")).toHaveCount(0);
  await expect(
    page.getByRole("navigation", { name: "Request filters" }).getByRole("link"),
  ).toHaveText([
    /^Active/,
    /^Downloading/,
    /^In library/,
    /^Declined/,
    /^With/,
  ]);
});

test("the actions of ticked requests fit every width", async ({ page }) => {
  await open(page, "admin", "/requests?status=waiting");
  const bar = page.getByRole("toolbar", {
    name: "Actions on selected requests",
  });
  await expect(bar).toContainText("Tick a request to use these");
  const retry = bar.getByRole("button", { name: "Search or retry now" });
  await expect(retry).toBeDisabled();
  await expect(retry).toHaveCSS("opacity", "1");
  await page.getByRole("checkbox").first().check();
  await expect(retry).toBeEnabled();
  for (const width of [1920, 1440, 1280, 1024, 390]) {
    await page.setViewportSize({ width, height: 900 });
    expect(
      await page
        .locator(".request-ledger-scroll")
        .evaluate((node) => node.scrollWidth - node.clientWidth),
    ).toBeLessThanOrEqual(0);
  }
});
