import { expect, test, type Page } from "../fixtures";

async function setup(
  page: Page,
  role: "admin" | "member",
  lists = { stuck: 2, review: 1 },
  requests: () => unknown[] = () => [],
  start = "/discover",
) {
  const seen = { counts: 0 };
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    let data: unknown = [];
    if (path === "/api/auth/me")
      data = {
        user: {
          id: role,
          role,
          display_name: "Reader",
          onboarding_status: "complete",
          permissions: [],
        },
        csrf_token: "test",
      };
    else if (path === "/api/setup/onboarding") data = { status: "completed" };
    else if (path === "/api/metadata/account") data = { enabled: false };
    else if (path === "/api/discovery/home")
      data = {
        layout: { order: [], hidden: [] },
        index: { items: [], years: [] },
        public_lists: { items: [] },
        saved: { items: [] },
        selected: [],
      };
    else if (path === "/api/discovery/library")
      data = { items: [], has_more: false };
    else if (path === "/api/health/connections")
      data = { connections: [], issues: 0, check_interval_seconds: 300 };
    else if (path === "/api/requests/counts") {
      seen.counts++;
      data = {
        pending: 0,
        waiting: 0,
        ...lists,
        attention: lists.stuck + lists.review,
        all: 3,
        downloading: 0,
        library: 0,
        declined: 0,
        withdrawn: 0,
        active: 3,
        sidebar_status: role === "admin" ? "attention" : "downloading",
      };
    } else if (path === "/api/requests") {
      const items = requests();
      data = { items, total: items.length, offset: 0, limit: 20 };
    }
    return route.fulfill({ json: data });
  });
  await page.goto(start);
  return seen;
}

const region = (page: Page) =>
  page.getByRole("region", { name: "Downloads to look at" });

test("admins see their two problem lists by name, each number opening its list", async ({
  page,
}) => {
  await setup(page, "admin");
  const bar = region(page);
  await expect(bar).toContainText("Requests: Stuck 2 · Download review 1");
  await bar.getByRole("link", { name: "Open Stuck" }).click();
  await expect(page).toHaveURL(/\/requests\?status=stuck$/);
  await expect(
    page
      .getByRole("navigation", { name: "Request filters" })
      .getByRole("link", { name: "Stuck", exact: true }),
  ).toHaveAttribute("aria-current", "page");
  // Already on the list: the bar stays, without a link to itself.
  await expect(bar.getByRole("link")).toHaveCount(1);
  await bar.getByRole("link", { name: "Open Download review" }).click();
  await expect(page).toHaveURL(/\/requests\?status=review$/);
});

test("the bar is hidden when both lists are empty", async ({ page }) => {
  const seen = await setup(page, "admin", { stuck: 0, review: 0 });
  await expect.poll(() => seen.counts).toBeGreaterThan(0);
  await expect(region(page)).toHaveCount(0);
});

test("non-admins never see the bar", async ({ page }) => {
  const seen = await setup(page, "member");
  await expect(page.getByRole("link", { name: "Requests" })).toBeVisible();
  await expect.poll(() => seen.counts).toBeGreaterThan(0);
  await expect(region(page)).toHaveCount(0);
});

test("the bar follows the list when a held download resumes in the background", async ({
  page,
}) => {
  // T-80: after a Recheck the list updated but the bar kept its old count until its own poll.
  await page.clock.install();
  const live = { state: "held" };
  const lists = { stuck: 1, review: 0 };
  await setup(
    page,
    "admin",
    lists,
    () => [
      {
        id: "request-1",
        work_id: "work-1",
        work_title: "A Held Book",
        status: "approved",
        specification: { mode: "ebook" },
        reasons: [],
        targets: [
          {
            slot: "ebook",
            state: "wanted",
            attempt_id: "attempt-1",
            attempt_state: live.state,
            status: live.state === "held" ? "stuck" : live.state,
            needs_review: false,
          },
        ],
      },
    ],
    "/requests?status=stuck",
  );
  const bar = region(page);
  await expect(bar).toContainText("Stuck 1");
  await expect(page.getByText("A Held Book")).toBeVisible();
  // The download resumes; the bar's own poll (30 s) has not come round yet.
  live.state = "downloading";
  Object.assign(lists, { stuck: 0 });
  await page.clock.fastForward(16_000);
  await expect(bar).toHaveCount(0);
});
