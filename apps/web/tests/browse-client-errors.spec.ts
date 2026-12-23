import { expect, test, type Page } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";

// Item 13 (2026-12-16): normal browsing must never answer 404, 403 or 400.
// CrowdSec's crowdsecurity/http-probing scenario bans an address after about ten of these
// on distinct paths within seconds; missing covers did exactly that to a real user.
// Covers are NOT mocked here: the API answers for real (remote hosts are unreachable in
// the browser test server, so every remote cover is missing).
const PROBING = new Set([400, 403, 404]);
const traffic: string[] = [];

async function signIn(page: Page, username: string, password: string) {
  await page.goto("/");
  await page.getByLabel("Username", { exact: true }).fill(username);
  await page.getByLabel("Password", { exact: true }).fill(password);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  const finish = page.getByRole("button", {
    name: "Finish later",
    exact: true,
  });
  const signOut = page.getByRole("button", { name: "Sign out", exact: true });
  await expect(finish.or(signOut).first()).toBeVisible();
  if (await finish.isVisible()) await finish.click();
  await expect(signOut).toBeVisible();
}

async function tour(page: Page, paths: string[]) {
  const seen: string[] = [];
  page.on("response", (response) => {
    const url = new URL(response.url());
    if (
      url.origin === "http://127.0.0.1:8001" &&
      url.pathname.startsWith("/api/")
    )
      traffic.push(`${response.status()} ${url.pathname}`);
    if (
      url.origin === "http://127.0.0.1:8001" &&
      PROBING.has(response.status())
    )
      seen.push(`${response.status()} ${url.pathname}${url.search}`);
  });
  for (const path of paths) {
    await page.goto(path);
    await page.waitForLoadState("networkidle").catch(() => undefined);
    // Scroll so lazy covers load, as a reader browsing the page would.
    await page.mouse.wheel(0, 4000);
    await page.waitForLoadState("networkidle").catch(() => undefined);
  }
  return seen;
}

test("browsing as an administrator and as a member sends no 404, 403 or 400", async ({
  page,
  browser,
}) => {
  test.setTimeout(180_000);
  execFileSync("uv", ["run", "python", "scripts/e2e_auth_budget.py"], {
    cwd: fileURLToPath(new URL("../../../", import.meta.url)),
    stdio: "pipe",
  });
  // Remote hosts never load in tests; same-origin requests go to the real API.
  await page.route(/^https?:\/\/(?!127\.0\.0\.1|localhost)/, (route) =>
    route.abort(),
  );
  await signIn(page, "reader", "browser test password");
  const auth = await (await page.request.get("/api/auth/me")).json();
  const headers = {
    Origin: "http://127.0.0.1:8001",
    "X-CSRF-Token": auth.csrf_token,
  };
  const created = await page.request.post("/api/auth/users", {
    headers,
    data: {
      username: "browse-member",
      display_name: "Browse Member",
      password: "browse member password",
      role: "member",
    },
  });
  expect([201, 409]).toContain(created.status());
  const users = await (await page.request.get("/api/auth/users")).json();
  const member = users.find(
    (user: { username: string }) => user.username === "browse-member",
  );
  for (const library of await (
    await page.request.get("/api/library/libraries")
  ).json()) {
    const grant = await page.request.put(
      `/api/library/libraries/${library.id}/grants`,
      {
        headers,
        data: {
          user_ids: [...new Set([...library.granted_user_ids, member.id])],
        },
      },
    );
    expect(grant.status(), await grant.text()).toBe(204);
  }
  const books = await (await page.request.get("/api/discovery/library")).json();
  const book = books.items[0]?.work?.id;
  const shared = [
    "/library",
    "/library?view=saved",
    "/discover",
    "/discover/series",
    "/discover/lists",
    "/search?q=Synthetic",
    "/requests",
    "/lists",
    "/following",
    "/download-preferences",
    "/accounts",
    ...(book ? [`/books/${book}`] : []),
  ];
  const admin = await tour(page, [
    ...shared,
    "/settings",
    "/organization",
    "/downloaders",
    "/metadata",
    "/sources",
  ]);

  const context = await browser.newContext({
    baseURL: "http://127.0.0.1:8001",
    viewport: { width: 1440, height: 1000 },
  });
  const reader = await context.newPage();
  await reader.route(/^https?:\/\/(?!127\.0\.0\.1|localhost)/, (route) =>
    route.abort(),
  );
  await signIn(reader, "browse-member", "browse member password");
  const memberSeen = await tour(reader, [...shared, "/settings"]);
  await context.close();

  // The tour must really have browsed (covers included) for "no errors" to mean anything.
  expect(traffic.length).toBeGreaterThan(50);
  expect(
    traffic.filter((line) => line.startsWith("204 ")).length,
  ).toBeGreaterThan(0);
  expect({ admin, member: memberSeen }).toEqual({ admin: [], member: [] });
});
