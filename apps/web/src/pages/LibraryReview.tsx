import { useEffect, useState, type FormEvent } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router-dom";
import { CheckCircle2, ExternalLink } from "lucide-react";
import { api, result } from "../api/client";
import type { components } from "../api/schema";
import { Empty, Loading, Notice } from "../components";
import AssetMatchForm, { useAssetMatch } from "../components/AssetMatchForm";
import BookDialog from "../components/BookDialog";
import { CombineButton, combineStateLabel } from "../components/CombineParts";
import InfiniteScroll from "../components/InfiniteScroll";
import { useLibraryReviewCount } from "../hooks/useLibraryReviewCount";
import { usePagedQuery } from "../hooks/usePagedQuery";
import ProviderSearch from "./ProviderSearch";
import { bookNames, reviewNames } from "../statusNames";
import { searchTitle } from "../titleLabels";
import { reviewKind, reviewTabs } from "./reviewTabs";

type Asset = components["schemas"]["AssetView"];
type ReadIssue = components["schemas"]["ReadIssueView"];
type Item = components["schemas"]["ReviewItem"];
const SOURCES = [
  ["dewarr", "In your catalog"],
  ["hardcover", "On Hardcover"],
] as const;

const REASONS: Record<string, string> = {
  title: "Missing title",
  authors: "Unreadable authors",
  narrators: "Unreadable narrators",
  language: "Unrecognized language",
  description: "Unreadable description",
  year: "Unreadable publication year",
  abridged: "Unreadable abridged flag",
  series: "Unreadable series",
  isbn: "Unreadable ISBN",
  asin: "Unreadable ASIN",
  old_id: "Unreadable legacy item ID",
};

const reasonLabel = (reason: string) => REASONS[reason] || reason;

const appName = (kind: string) =>
  kind === "grimmory" ? "Grimmory" : "Audiobookshelf";

const itemKey = (item: Item) =>
  item.kind === "asset"
    ? `asset:${item.asset!.id}`
    : `issue:${item.read_issue!.id}`;

const itemTitle = (item: Item) =>
  item.asset ? item.asset.title : item.read_issue!.title;

export default function LibraryReview() {
  const [params, setParams] = useSearchParams();
  const kind = reviewKind(params.get("kind"));
  const reason = (params.get("reason") || "").slice(0, 40);
  const q = (params.get("q") || "").slice(0, 300);
  const selectedKey = params.get("item");
  const [input, setInput] = useState(q);
  const [resolved, setResolved] = useState("");
  const [continueReview, setContinueReview] = useState(true);
  const update = (values: Record<string, string>) => {
    const next = new URLSearchParams(params);
    for (const [key, value] of Object.entries(values)) {
      if (value) next.set(key, value);
      else next.delete(key);
    }
    setParams(next);
  };
  const summary = useLibraryReviewCount(true);
  const items = usePagedQuery({
    queryKey: ["library-review", kind, q, reason],
    queryFn: async (offset, signal) =>
      result(
        await api.GET("/api/library/review", {
          signal,
          params: {
            query: {
              kind,
              q,
              offset,
              limit: 40,
              ...(reason ? { reason } : {}),
            },
          },
        }),
      ),
    initial: 0,
    next: (last, pages) => {
      const count = pages.reduce((n, p) => n + p.items.length, 0);
      return last.items.length && count < last.total ? count : undefined;
    },
    staleTime: 0,
    retry: false,
  });
  // Offset pages can overlap when items are resolved or synced between page loads.
  // T43: "No catalog match" for one, several or all items.
  const cache = useQueryClient();
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const dismiss = useMutation({
    mutationFn: async (ids: string[]) =>
      result(
        await api.POST("/api/library/review/dismiss", {
          body: { asset_ids: ids },
        }),
      ),
    onSuccess: async (outcome) => {
      setPicked(new Set());
      setResolved(
        `${outcome.done} marked "No catalog match"` +
          (outcome.refused ? `, ${outcome.refused} not changed` : ""),
      );
      await cache.invalidateQueries({ queryKey: ["library-review"] });
      await cache.invalidateQueries({ queryKey: ["library"] });
    },
  });
  const shown = [
    ...new Map(
      (items.data?.items ?? []).map((item) => [itemKey(item), item]),
    ).values(),
  ];
  const selected = shown.find((item) => itemKey(item) === selectedKey);
  const nextItem =
    shown[shown.findIndex((item) => itemKey(item) === selectedKey) + 1];
  useEffect(() => {
    if (
      selected &&
      !nextItem &&
      items.hasNextPage &&
      !items.isFetching &&
      !items.isFetchNextPageError
    )
      void items.fetchNextPage();
  }, [
    selectedKey,
    !!nextItem,
    items.hasNextPage,
    items.isFetching,
    items.isFetchNextPageError,
  ]);
  const remaining = Math.max(
    0,
    (items.data?.total || 0) -
      shown.findIndex((item) => itemKey(item) === selectedKey) -
      1,
  );
  const close = () => update({ item: "", source: "" });
  const search = (event: FormEvent) => {
    event.preventDefault();
    update({ q: input.trim(), item: "" });
  };
  const reasons = summary.data?.reasons ?? [];
  return (
    <div className="library-review">
      <h1 className="workspace-title">Library review</h1>
      <nav className="page-tabs" aria-label="Review filter">
        {reviewTabs.map(({ id, title, count }) => {
          const total = summary.data ? count(summary.data) : 0;
          const next = new URLSearchParams(params);
          next.delete("item");
          next.delete("source");
          next.delete("reason");
          if (id === "all") next.delete("kind");
          else next.set("kind", id);
          return (
            <Link
              key={id}
              to={`?${next}`}
              aria-current={kind === id && !reason ? "page" : undefined}
            >
              {title}
              {total > 0 && <span className="requests-tab-count">{total}</span>}
            </Link>
          );
        })}
      </nav>
      <div className="review-toolbar">
        <form
          className="library-search review-search"
          role="search"
          onSubmit={search}
        >
          <label>
            <span className="sr-only">Search review items</span>
            <input
              type="search"
              placeholder="Search by title or author"
              value={input}
              maxLength={300}
              onChange={(event) => setInput(event.target.value)}
            />
          </label>
        </form>
        {reasons.length > 0 && (
          <div className="review-insights" aria-label="Most common problems">
            <span>Most common problems</span>
            <ul>
              {reasons.slice(0, 4).map((row) => {
                const next = new URLSearchParams(params);
                next.delete("item");
                next.delete("source");
                if (reason === row.reason) next.delete("reason");
                else next.set("reason", row.reason);
                return (
                  <li key={row.reason}>
                    <Link
                      to={`?${next}`}
                      aria-current={reason === row.reason ? "true" : undefined}
                      title={
                        reason === row.reason
                          ? "Show every review item"
                          : "Show only items with this problem"
                      }
                    >
                      {reasonLabel(row.reason)}
                      <strong>{row.count}</strong>
                    </Link>
                  </li>
                );
              })}
            </ul>
          </div>
        )}
      </div>
      {resolved && (
        <p className="review-resolved" role="status">
          <CheckCircle2 size={16} aria-hidden />
          {resolved}
          <button type="button" onClick={() => setResolved("")}>
            Dismiss
          </button>
        </p>
      )}
      <Notice error={summary.error || items.error} />
      {reason && items.data && (
        <p className="muted review-filter-count" role="status">
          {items.data.total} {items.data.total === 1 ? "item" : "items"} with “
          {reasonLabel(reason)}”
        </p>
      )}
      {items.isPending ? (
        <Loading />
      ) : shown.length ? (
        <>
          {shown.some(dismissable) && (
            <div
              className="request-bulk-bar"
              role="toolbar"
              aria-label="Actions on selected review items"
            >
              <span role="status">{picked.size} selected</span>
              <button
                type="button"
                disabled={dismiss.isPending}
                onClick={() =>
                  setPicked(
                    new Set(shown.filter(dismissable).map((i) => i.asset!.id)),
                  )
                }
              >
                Select all {shown.filter(dismissable).length} shown
              </button>
              <button
                type="button"
                disabled={dismiss.isPending || !picked.size}
                onClick={() => setPicked(new Set())}
              >
                Clear selection
              </button>
              <button
                type="button"
                disabled={dismiss.isPending || !picked.size}
                onClick={() => dismiss.mutate([...picked])}
              >
                No catalog match
              </button>
            </div>
          )}
          <Notice error={dismiss.error} />
          <div className="review-grid">
            {shown.map((item) => (
              <ReviewCard
                key={itemKey(item)}
                item={item}
                open={() => update({ item: itemKey(item) })}
                picked={!!item.asset && picked.has(item.asset.id)}
                onPick={
                  dismissable(item)
                    ? () =>
                        setPicked((current) => {
                          const next = new Set(current);
                          const id = item.asset!.id;
                          if (next.has(id)) next.delete(id);
                          else next.add(id);
                          return next;
                        })
                    : undefined
                }
                onDismiss={
                  dismissable(item)
                    ? () => dismiss.mutate([item.asset!.id])
                    : undefined
                }
                busy={dismiss.isPending}
              />
            ))}
          </div>
        </>
      ) : (
        !items.isError && (
          <Empty
            title={q || reason ? "No review items match" : "All caught up"}
          >
            {q
              ? "Try another title or author."
              : reason
                ? "No open items have this problem."
                : kind === "details"
                  ? "Every library item was read with all its details."
                  : "Every library item is matched and read cleanly."}
          </Empty>
        )
      )}
      <InfiniteScroll query={items} />
      {selected && (
        <BookDialog
          key={itemKey(selected)}
          title="Review library item"
          close={close}
          className="review-dialog"
        >
          {selected.asset && (
            <label className="check-label review-next-control">
              <input
                type="checkbox"
                checked={continueReview}
                onChange={(event) => setContinueReview(event.target.checked)}
              />
              Review next item after saving · {remaining} remaining
            </label>
          )}
          {selected.asset ? (
            <AssetReview
              continueReview={continueReview && !!nextItem}
              item={selected}
              asset={selected.asset}
              close={close}
              matched={(workId) => {
                setResolved(
                  workId
                    ? `Linked “${itemTitle(selected)}”. It now counts as owned.`
                    : `Left “${itemTitle(selected)}” unmatched.`,
                );
                if (continueReview && nextItem)
                  update({ item: itemKey(nextItem), source: "" });
                else close();
              }}
            />
          ) : (
            <ReadIssueReview issue={selected.read_issue!} />
          )}
        </BookDialog>
      )}
    </div>
  );
}

function Chip({
  tone,
  children,
}: {
  tone: "match" | "linked" | "warn" | "error";
  children: string;
}) {
  return (
    <span className="review-chip" data-tone={tone}>
      {children}
    </span>
  );
}

/** The same rule as `review_kind` on the server: every item is in exactly one tab. */
function itemStatus({ asset }: Item) {
  if (!asset) return "read-issue";
  if (
    asset.read_issues?.some((issue) => issue === "title" || issue === "authors")
  )
    return "read-issue";
  return asset.match_status === "needs-review" ? "needs-matching" : "details";
}

function dismissable(item: Item) {
  return item.asset?.match_status === "needs-review";
}

function ReviewCard({
  item,
  open,
  picked = false,
  onPick,
  onDismiss,
  busy = false,
}: {
  item: Item;
  open: () => void;
  picked?: boolean;
  onPick?: () => void;
  onDismiss?: () => void;
  busy?: boolean;
}) {
  const asset = item.asset;
  const issue = item.read_issue;
  const title = itemTitle(item);
  const authors = (asset ? asset.authors : issue!.authors) ?? [];
  const reasons = (asset ? asset.read_issues : issue!.reasons) ?? [];
  const kind = asset ? asset.server_kind : issue!.server_kind;
  const format = asset
    ? asset.medium === "audio"
      ? "Audiobook"
      : "Ebook"
    : "Unknown format";
  // The one tab the item is in, by the rule its number is counted with.
  const status = itemStatus(item);
  const linked = Boolean(
    asset &&
    asset.match_status !== "needs-review" &&
    item.linked_titles?.length,
  );
  return (
    <article className="review-card" aria-label={title}>
      <div className="review-card-body">
        <div className="request-cover" aria-hidden="true">
          <span>{title}</span>
        </div>
        <div className="review-card-main">
          <h2>{title}</h2>
          <p className="muted">{authors.join(", ") || "Unknown author"}</p>
          <p className="review-card-source">
            {format} · {asset ? asset.library_name : issue!.library_name}
          </p>
          {linked && (
            <p className="review-card-linked">
              Linked to {item.linked_titles!.join(", ")}
            </p>
          )}
          <div className="review-chips">
            <Chip tone={status === "read-issue" ? "error" : "match"}>
              {reviewNames[status]}
            </Chip>
            {linked && <Chip tone="linked">{bookNames.matched}</Chip>}
            {item.parts && (
              <Chip tone="match">{`Part ${asset!.part_index} of ${item.parts.total}`}</Chip>
            )}
            {reasons.map((reason) => (
              <Chip tone={asset ? "warn" : "error"} key={reason}>
                {reasonLabel(reason)}
              </Chip>
            ))}
          </div>
        </div>
      </div>
      <footer className="review-card-actions">
        {onPick && (
          <label>
            <input type="checkbox" checked={picked} onChange={onPick} /> Select
          </label>
        )}
        {onDismiss && (
          <button type="button" disabled={busy} onClick={onDismiss}>
            No catalog match
          </button>
        )}
        <a
          href={asset ? asset.open_url : issue!.open_url}
          target="_blank"
          rel="noreferrer"
        >
          Open in {appName(kind)}
          <ExternalLink size={13} aria-hidden />
        </a>
        <button className={linked ? undefined : "primary"} onClick={open}>
          {linked ? "Check the match" : asset ? "Find the book" : "See details"}
        </button>
      </footer>
    </article>
  );
}

function BackendReport({
  kind,
  title,
  authors,
  narrators = [],
  library,
  paths,
  reasons,
  values = {},
  linked = [],
  parts,
  openUrl,
  unread,
}: {
  kind: string;
  title: string;
  authors: string[];
  narrators?: string[];
  library: string;
  paths: string[];
  reasons: string[];
  values?: Record<string, string>;
  linked?: string[];
  parts?:
    | (components["schemas"]["PartSet"] & {
        index: number;
      })
    | null;
  openUrl: string;
  unread: boolean;
}) {
  const missingParts = parts
    ? Array.from({ length: parts.total }, (_, i) => i + 1).filter(
        (part) => !parts.present.includes(part),
      )
    : [];
  return (
    <section className="review-report" aria-label="Library details">
      <div className="review-report-heading">
        <div className="request-cover" aria-hidden="true">
          <span>{title}</span>
        </div>
        <div>
          <p className="review-report-eyebrow">What {appName(kind)} reports</p>
          <h2>{title}</h2>
          <p className="muted">{authors.join(", ") || "No readable author"}</p>
        </div>
      </div>
      <dl>
        {narrators.length > 0 && (
          <div>
            <dt>Narrators</dt>
            <dd>{narrators.join(", ")}</dd>
          </div>
        )}
        <div>
          <dt>Library</dt>
          <dd>{library}</dd>
        </div>
        {linked.length > 0 && (
          <div>
            <dt>Linked to</dt>
            <dd>{linked.join(", ")}</dd>
          </div>
        )}
        {parts && (
          <div>
            <dt>Parts</dt>
            <dd>
              {`Part ${parts.index} of ${parts.total}. In this library: ${parts.present.join(", ")}`}
              {missingParts.length > 0 &&
                `; missing ${missingParts.join(", ")}. The book counts as owned once every part is here.`}
            </dd>
          </div>
        )}
        {parts?.combine_state && (
          <div className="review-report-wide">
            <dt>Combining</dt>
            <dd>
              {combineStateLabel(parts.combine_state)}
              {parts.combine_reason && `. ${parts.combine_reason}`}
              {parts.can_combine && parts.library_id && parts.version_id && (
                <div className="button-row">
                  <CombineButton
                    libraryId={parts.library_id}
                    versionId={parts.version_id}
                  />
                </div>
              )}
            </dd>
          </div>
        )}
        {reasons.length > 0 && (
          <div>
            <dt>{reviewNames[unread ? "read-issue" : "details"]}</dt>
            <dd>
              <ul className="review-read-values">
                {reasons.map((reason) => (
                  <li key={reason}>
                    {reasonLabel(reason)}
                    {values[reason] !== undefined && (
                      <>
                        {": "}
                        <code>{values[reason]}</code>
                      </>
                    )}
                  </li>
                ))}
              </ul>
            </dd>
          </div>
        )}
        {paths.length > 0 && (
          <div className="review-report-wide">
            <dt>{paths.length === 1 ? "Location" : "Files"}</dt>
            <dd>
              <ul>
                {paths.map((path) => (
                  <li key={path}>
                    <code>{path}</code>
                  </li>
                ))}
              </ul>
            </dd>
          </div>
        )}
      </dl>
      <a href={openUrl} target="_blank" rel="noreferrer">
        Open in {appName(kind)}
        <ExternalLink size={13} aria-hidden />
      </a>
    </section>
  );
}

function AssetReview({
  item,
  asset,
  close,
  matched,
  continueReview,
}: {
  continueReview: boolean;
  item: Item;
  asset: Asset;
  close: () => void;
  matched: (workId: string | null) => void;
}) {
  const [params] = useSearchParams();
  const source = params.get("source") === "hardcover" ? "hardcover" : "dewarr";
  const match = useAssetMatch(asset, matched);
  const authors = asset.authors ?? [];
  const query =
    item.search_query ||
    `${searchTitle(asset.title)} ${authors[0] || ""}`.trim();
  return (
    <div className="asset-review-layout">
      <details className="review-evidence" open>
        <summary>File and library evidence</summary>
        <BackendReport
          kind={asset.server_kind}
          title={asset.title}
          authors={authors}
          narrators={asset.narrators}
          library={asset.library_name}
          paths={(asset.files || []).map((file) => file.path)}
          reasons={asset.read_issues || []}
          unread={itemStatus(item) === "read-issue"}
          values={item.issue_values}
          linked={
            asset.match_status !== "needs-review" ? item.linked_titles : []
          }
          parts={
            item.parts && asset.part_index
              ? { index: asset.part_index, ...item.parts }
              : null
          }
          openUrl={asset.open_url}
        />
      </details>
      <section className="review-find" aria-label="Find the book">
        <h3>Which book is this?</h3>
        <p className="review-item-context">
          <strong>{asset.title}</strong> · {asset.library_name}
        </p>
        {item.auto_match && item.auto_match.status !== "matched" && (
          <div className="review-auto-match" role="note">
            <p>
              {`Automatic Hardcover matching didn't choose a book: ${item.auto_match.reason || "no confident match"}`}
            </p>
            {(item.auto_match.candidates ?? []).length > 0 && (
              <p className="muted">
                {`Closest Hardcover books: ${(item.auto_match.candidates ?? [])
                  .map(
                    (book) =>
                      book.title +
                      (book.authors?.length ? ` (${book.authors[0]})` : ""),
                  )
                  .join("; ")}`}
              </p>
            )}
          </div>
        )}
        <nav className="settings-subtabs" aria-label="Where to look">
          {SOURCES.map(([id, label]) => {
            const next = new URLSearchParams(params);
            if (id === "dewarr") next.delete("source");
            else next.set("source", id);
            return (
              <Link
                key={id}
                to={`?${next}`}
                replace
                aria-current={source === id ? "page" : undefined}
              >
                {label}
              </Link>
            );
          })}
        </nav>
        {source === "dewarr" ? (
          <AssetMatchForm
            asset={asset}
            close={close}
            onMatched={matched}
            heading={false}
            continueReview={continueReview}
          />
        ) : (
          <div className="book-match-search">
            <Notice error={match.error} />
            {match.isPending && <Loading label="Linking…" />}
            <ProviderSearch
              canEdit
              initialQuery={query}
              onImported={(work) => match.mutate({ id: work.id })}
            />
          </div>
        )}
      </section>
    </div>
  );
}

function ReadIssueReview({ issue }: { issue: ReadIssue }) {
  return (
    <>
      <BackendReport
        kind={issue.server_kind}
        title={issue.title}
        authors={issue.authors}
        library={issue.library_name}
        paths={issue.path ? [issue.path] : []}
        reasons={issue.reasons}
        unread
        openUrl={issue.open_url}
      />
      <div className="review-next-step">
        <h3>How to fix it</h3>
        <p>
          {`BiblioHound couldn't read this item's files, so it can't count it as owned or link it to a book yet. Check the item in ${appName(issue.server_kind)}, then run a library sync. Once its files can be read, it moves to ${reviewNames["needs-matching"]}.`}
        </p>
      </div>
    </>
  );
}
