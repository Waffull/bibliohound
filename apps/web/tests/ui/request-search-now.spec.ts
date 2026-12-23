import { expect, test } from "../fixtures";

// T22 (2026-12-18): a waiting request says why it waits, with times, and its
// owner or an administrator can start a search now. Nobody picks a release.
test("a waiting request can be searched now", async ({ page }) => {
  let searches = 0;
  let searching = false;
  const waiting = () => ({
    id: "james",
    work_id: "james",
    work_title: "James",
    authors: ["Percival Everett"],
    owner_name: "Test Reader",
    can_open_book: true,
    can_withdraw: true,
    can_decide: false,
    can_search_now: !searching,
    approval_status: "approved",
    specification: { mode: "ebook" },
    reasons: [
      {
        id: "james-reason",
        active: true,
        label: "Your request",
        approval_status: "approved",
      },
    ],
    targets: [
      {
        slot: "ebook",
        state: "wanted",
        next_action: "none",
        selection_status: "waiting",
        status: "waiting",
        message:
          "Waiting for a release. The last search found no releases for this ebook. " +
          "Last searched 2026-12-18 9:23 AM EST. " +
          "Next automatic search: within an hour after 2026-12-19 5:23 AM EST.",
      },
    ],
  });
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
      data = { pending: 0, downloading: 0, review: 0, active: 1 };
    else if (path === "/api/requests/james/search") {
      expect(route.request().method()).toBe("POST");
      searches += 1;
      searching = true;
      data = {
        request: waiting(),
        operation_id: "search-1",
        message:
          "Searching now. The result shows here when the search finishes.",
      };
    } else if (path === "/api/requests")
      data = { items: [waiting()], total: 1, offset: 0, limit: 10 };
    else if (path.includes("/acquisition/preferences/"))
      data = { effective: { desired_media: "both" } };
    return route.fulfill({ json: data });
  });
  await page.goto("/requests");
  const card = page.getByRole("rowgroup", { name: "James request" });
  await expect(card).toContainText("Waiting for a release");
  await expect(card).toContainText("found no releases for this ebook");
  await expect(card).toContainText("9:23 AM EST");
  await expect(card.getByRole("link", { name: /Choose release/ })).toHaveCount(
    0,
  );
  await card.getByRole("button", { name: "Search now" }).click();
  await expect(
    page.getByRole("status").filter({ hasText: "Searching now." }),
  ).toBeVisible();
  expect(searches).toBe(1);
  await expect(card.getByRole("button", { name: "Search now" })).toHaveCount(0);
});

// T23-2 (2026-12-19): D8 stays; an administrator chooses one found release on the
// request itself, sees why each was rejected, and it downloads as the owner.
test("an administrator chooses a found release on a waiting request", async ({
  page,
}) => {
  let chosen: unknown = null;
  const item = {
    id: "james",
    work_id: "james",
    work_title: "James",
    authors: ["Percival Everett"],
    owner_name: "Test Reader",
    can_open_book: true,
    can_withdraw: false,
    can_decide: false,
    can_search_now: true,
    approval_status: "approved",
    specification: { mode: "ebook" },
    reasons: [],
    targets: [
      {
        slot: "ebook",
        state: "wanted",
        next_action: "none",
        selection_status: "waiting",
        status: "waiting",
        can_choose_release: true,
        message:
          "Waiting for a release. The last search found 1 release, but none can be downloaded automatically: 1 is not clearly this book (title or author differ).",
      },
    ],
  };
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    let data: unknown = { items: [], total: 0 };
    if (path === "/api/auth/me")
      data = {
        user: {
          id: "admin",
          role: "admin",
          username: "admin",
          display_name: "Admin",
          onboarding_status: "completed",
          permissions: [],
        },
        csrf_token: "test",
      };
    else if (path === "/api/setup/onboarding") data = { status: "completed" };
    else if (path === "/api/request-quotas/me")
      data = { bypass: true, windows: [], pending_remaining: null };
    else if (path === "/api/requests/counts")
      data = { pending: 0, downloading: 0, review: 0, active: 1 };
    else if (path === "/api/requests/james/releases/ebook")
      data = {
        state: "ready",
        searched_at: "2026-12-19T02:23:00Z",
        items: [
          {
            result_id: "11111111-1111-4111-8111-111111111111",
            source: "slskd",
            title: "Everett, Percival - James (2024)",
            reasons: [
              "The source must corroborate the catalog title and author",
            ],
            can_choose: true,
          },
        ],
      };
    else if (path === "/api/requests/james/releases") {
      chosen = route.request().postDataJSON();
      data = {
        request: item,
        operation_id: "op-1",
        message:
          "Downloading the chosen release for this request. Its progress shows here.",
      };
    } else if (path === "/api/requests")
      data = { items: [item], total: 1, offset: 0, limit: 10 };
    else if (path.includes("/acquisition/preferences/"))
      data = { effective: { desired_media: "both" } };
    return route.fulfill({ json: data });
  });
  await page.goto("/requests");
  const card = page.getByRole("rowgroup", { name: "James request" });
  await card.getByRole("button", { name: /Choose a release/ }).click();
  const dialog = page.getByRole("dialog", {
    name: "Choose a release for James",
  });
  await expect(dialog).toContainText("Everett, Percival - James (2024)");
  await expect(dialog).toContainText(
    "The source must corroborate the catalog title and author",
  );
  await dialog
    .getByRole("button", { name: "Download Everett, Percival - James (2024)" })
    .click();
  await expect(
    page
      .getByRole("status")
      .filter({ hasText: "Downloading the chosen release" }),
  ).toBeVisible();
  expect(chosen).toEqual({
    slot: "ebook",
    result_id: "11111111-1111-4111-8111-111111111111",
  });
});
