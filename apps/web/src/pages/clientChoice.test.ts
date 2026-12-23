import { test } from "node:test";
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

// Item 10 (decision 10-3): a release's type chooses its download client. Download
// clients are chosen only in Settings (RouteFields, shown to administrators); no other
// page may put a client choice to the user.
const pages = fileURLToPath(new URL(".", import.meta.url));
const allowed = new Set(["RouteFields.tsx"]);

test("no page outside Settings offers a download-client select", () => {
  const offenders = readdirSync(pages)
    .filter((name) => name.endsWith(".tsx") && !allowed.has(name))
    .filter((name) => {
      const source = readFileSync(pages + name, "utf8");
      return (
        source.includes("Choose a tested downloader") ||
        /setDownloaderId\(/.test(source) ||
        /<label>\s*Downloader\s*<select/.test(source)
      );
    });
  assert.deepEqual(offenders, []);
});
