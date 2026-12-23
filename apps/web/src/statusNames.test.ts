import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import ts from "typescript";
import list from "../../../services/app/data/status_names.json" with { type: "json" };
import { chipState } from "./pages/requestStatus.ts";

const source = dirname(fileURLToPath(import.meta.url));
const { about: _about, former, ...groups } = list;
const listed = new Map(
  Object.entries(groups).flatMap(([group, names]) =>
    Object.values(names).map((name) => [name.toLowerCase(), group] as const),
  ),
);

// The same word for something that is not the status of a book, request or import.
const otherMeanings: Record<string, string[]> = {
  "components/LibraryGroups.tsx": ["all"], // every group
  "pages/Following.tsx": ["all"], // every follow
  "components/ListDownloads.tsx": ["checking"], // a progress count
  "pages/Destinations.tsx": ["checking"], // a folder check
  "components/ApplicationRelease.tsx": ["available"], // an app update
  "pages/AccountSignIn.tsx": ["available"], // a sign-in method
  "pages/Sources.tsx": ["rejected", "failed"], // a search result, a search
  "pages/MamControlCenter.tsx": ["downloaded"], // MAM's own ratio figures
};

type Text = { file: string; line: number; text: string; status: boolean };

function files(folder: string): string[] {
  return readdirSync(folder, { withFileTypes: true }).flatMap((entry) => {
    const path = join(folder, entry.name);
    if (entry.isDirectory()) return files(path);
    return /\.tsx?$/.test(entry.name) &&
      !/\.test\.ts$|schema\.d\.ts$/.test(path)
      ? [path]
      : [];
  });
}

/** Text shown as a status: inside a chip, badge or status cell. */
const statusClass =
  /(^|\s)(status|request-status|review-chip|download-import-state|reading-status|follow-freshness|connection-state)(\s|$)/;

function isStatusElement(node: ts.Node): boolean {
  const opening = ts.isJsxElement(node) ? node.openingElement : null;
  return !!opening?.attributes.properties.some(
    (attribute) =>
      ts.isJsxAttribute(attribute) &&
      attribute.name.getText() === "className" &&
      statusClass.test(
        (attribute.initializer?.getText() ?? "").replace(/["'`{}$?:]/g, " "),
      ),
  );
}

/** Every text the source can show, comments and attribute values such as classes aside. */
export function texts(file: string, code: string): Text[] {
  const tree = ts.createSourceFile(
    file,
    code,
    ts.ScriptTarget.Latest,
    true,
    file.endsWith("x") ? ts.ScriptKind.TSX : ts.ScriptKind.TS,
  );
  const found: Text[] = [];
  const visit = (node: ts.Node, status: boolean) => {
    if (ts.isImportDeclaration(node)) return;
    if (
      ts.isJsxAttribute(node) &&
      /^(className|to|href|key|id|type|name|value|data-.*)$/.test(
        node.name.getText(),
      )
    )
      return;
    const inside = status || isStatusElement(node);
    if (
      ts.isStringLiteralLike(node) ||
      ts.isJsxText(node) ||
      ts.isTemplateHead(node) ||
      ts.isTemplateMiddle(node) ||
      ts.isTemplateTail(node)
    ) {
      const text = node.text.replace(/\s+/g, " ").trim();
      // Compared with, or removed from, a message the server sent; never shown.
      const compared =
        ts.isBinaryExpression(node.parent) ||
        ts.isCaseClause(node.parent) ||
        (ts.isCallExpression(node.parent) &&
          /\.startsWith$/.test(node.parent.expression.getText())) ||
        (ts.isArrayLiteralExpression(node.parent) &&
          ts.isNewExpression(node.parent.parent));
      if (/[a-z]/i.test(text) && !compared)
        found.push({
          file: relative(source, file),
          line: tree.getLineAndCharacterOfPosition(node.getStart()).line + 1,
          text,
          status: inside,
        });
    }
    ts.forEachChild(node, (child) => visit(child, inside));
  };
  visit(tree, false);
  return found;
}

const label = (text: string) =>
  text
    .replace(/^[\s·✓:;,(—–-]+|[\s·:;,)—–-]+$/g, "")
    .replaceAll("’", "'")
    .toLowerCase();
const formerNames = Object.keys(former).map((name) => name.toLowerCase());

/** Why a text breaks the rule "one name per status, from the one list". */
export function problem({ file, text, status }: Text): string | null {
  const name = label(text);
  // Keys such as "needs-review" and "downloading" are lower case; names never are.
  const key = /^[a-z0-9][a-z0-9_-]*$/.test(text);
  // "3 missing" inside a sentence is a count, not a status name.
  if (
    /^\W*[A-Z]/.test(text) &&
    listed.has(name) &&
    !otherMeanings[file]?.includes(name)
  )
    return "is typed by hand; read it from statusNames";
  const short = text.split(" ").length <= 6 && !/[.?!]$/.test(text);
  if (
    short &&
    !key &&
    !otherMeanings[file]?.includes(name) &&
    formerNames.some(
      (old) => name === old || (old.includes(" ") && name.includes(old)),
    )
  )
    return "is a former name of a status";
  if (
    status &&
    !key &&
    /\b(attention|review|stuck|held|paused|pending|waiting|declined|withdrawn|cancelled|library|queued|failed|importing|couldn't|missing)\b/.test(
      name,
    )
  )
    return "is a status name outside the list";
  return null;
}

test("no text in the app names a status outside the shared list", () => {
  const wrong = files(source)
    .filter((file) => !file.endsWith("statusNames.ts"))
    .flatMap((file) => texts(file, readFileSync(file, "utf8")))
    .flatMap((text) => {
      const why = problem(text);
      return why ? [`${text.file}:${text.line} "${text.text}" ${why}`] : [];
    });
  assert.deepEqual(wrong, []);
});

test("the check catches a former, a retyped and a new status name", () => {
  const found = texts(
    "x.tsx",
    `const a = <><b className="status">Waiting on a librarian</b>
      <i>Needs attention</i><i>{ok ? "Stuck" : "fine"}</i></>;`,
  ).map(problem);
  assert.deepEqual(found, [
    "is a status name outside the list",
    "is a former name of a status",
    "is typed by hand; read it from statusNames",
    null,
  ]);
});

test("one name belongs to one status, and every request status has a look", () => {
  const names = Object.values(groups).flatMap((group) => Object.values(group));
  assert.equal(new Set(names.map((n) => n.toLowerCase())).size, names.length);
  for (const name of names) assert(!formerNames.includes(name.toLowerCase()));
  for (const now of Object.values(former)) assert(names.includes(now));
  for (const key of Object.keys({ ...list.requests, ...list.steps }))
    if (!["active", "wanted"].includes(key))
      assert.notEqual(chipState(key), "wanted", key);
});
