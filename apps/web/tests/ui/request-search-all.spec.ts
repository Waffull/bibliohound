import { expect, test } from "../fixtures";

// T25-6 (2026-12-19): a search on the Active tab looks through every request, so a
// finished request ("A Crown Imperilled", already imported) is found too.
test("a search on the Active tab finds finished requests", async ({ page }) => {
  const seen: Record<string, string | null>[] = [];
  await page.route("**/api/**", (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    let data: unknown = { items: [], total: 0 };
    if (path === "/api/auth/me")
      data = {
        user: {
          id: "reader",
          role: "member",
          username: "reader",
          display_name: "Test Reader",
          onboarding_status: "completed",
          permissions: [],
        },
        csrf_token: "test",
      };
    else if (path === "/api/setup/onboarding") data = { status: "completed" };
    else if (path === "/api/request-quotas/me")
      data = { bypass: true, windows: [], pending_remaining: null };
    else if (path === "/api/requests/counts")
      data = { pending: 0, downloading: 0, review: 0, active: 0 };
    else if (path === "/api/requests") {
      seen.push({
        q: url.searchParams.get("q"),
        active_only: url.searchParams.get("active_only"),
      });
      data = { items: [], total: 0, offset: 0, limit: 10 };
    }
    return route.fulfill({ json: data });
  });
  await page.goto("/requests");
  await expect.poll(() => seen.length).toBeGreaterThan(0);
  expect(seen[0]).toEqual({ q: null, active_only: "true" });
  await page.getByLabel("Search requests").fill("A Crown Imperilled");
  await page.getByRole("button", { name: "Search requests" }).click();
  await expect
    .poll(() => seen.find((query) => query.q === "A Crown Imperilled"))
    .toEqual({ q: "A Crown Imperilled", active_only: null });
});
