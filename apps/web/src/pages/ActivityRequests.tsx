import { ContextLink } from "../components/NavigationContinuity";
import ContentSkeleton from "../components/ContentSkeleton";
import { Fragment, useEffect, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  BookOpen,
  Check,
  ChevronRight,
  ClipboardCheck,
  ListChecks,
  CircleAlert,
  CircleCheck,
  LoaderCircle,
  Download,
  ExternalLink,
  Eye,
  Headphones,
  RefreshCw,
  Search,
  Undo2,
  X,
  type LucideIcon,
} from "lucide-react";
import { useNavigate } from "react-router-dom";
import { api, result } from "../api/client";
import type { components } from "../api/schema";
import { Notice } from "../components";
import InfiniteScroll from "../components/InfiniteScroll";
import BookDialog from "../components/BookDialog";
import { usePagedQuery } from "../hooks/usePagedQuery";
import { randomUUID } from "../randomUUID";
import DownloadConstraints from "./DownloadConstraints";
import DownloadRepair from "./DownloadRepair";
import DownloadRecoveryDetails from "../components/DownloadRecoveryDetails";
import ChooseRelease from "./ChooseRelease";
import { EffectivePreferences } from "./PreferenceFields";
import {
  nextRequestOffset,
  requestCountLabel,
  type RequestFilter,
} from "./requestFilters";
import {
  alertStatuses,
  chipState,
  liveDownloadStates,
  movingStatuses,
} from "./requestStatus";
import { requestNames as names, requestStatusName } from "../statusNames";
import { EffectiveScope } from "./ScopeFields";

type Request = components["schemas"]["RequestView"];
type Target = components["schemas"]["TargetView"];

export type { RequestFilter };

const nothingIn = (name: string) => `No requests in ${name}.`;
const emptyCopy: Record<RequestFilter, string> = {
  all: nothingIn(names.active),
  pending: nothingIn(names.pending),
  downloading: nothingIn(names.downloading),
  library: nothingIn(names.library),
  declined: nothingIn(names.declined),
  withdrawn: nothingIn(names.withdrawn),
  review: nothingIn(names.review),
  waiting: nothingIn(names.waiting),
  stuck: nothingIn(names.stuck),
};

function mediumLabel(slot: string) {
  if (slot === "audio") return "Audiobook";
  if (slot === "either") return "Either";
  return "Ebook";
}

function targetNotes(label: string, target: Target) {
  const redundant = new Set([
    label,
    "Request declined",
    names.pending,
    "Acquisition pending; check download activity",
  ]);
  const parts = [
    target.message,
    target.attempt_message,
    target.repair_message,
    target.review_message,
    ...(target.transfer_notes ?? []),
  ].filter(
    (part): part is string =>
      !!part &&
      !redundant.has(part) &&
      // The structured hold below already says stage, reason and fix.
      !(target.hold && part.startsWith("Stopped at ")),
  );
  return [...new Set(parts)];
}

type RowAction = {
  key: string;
  label: string;
  icon: LucideIcon;
  href?: string;
  danger?: boolean;
  onSelect?: () => void;
};

function requester(request: Request) {
  if (request.reasons.some((reason) => reason.label === "Your request"))
    return "You";
  return request.owner_name || "Requested";
}

function shortDate(value?: string | null) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
  });
}

function inProgress(request: Request) {
  return request.targets.some(
    (target) =>
      ["queued", "running", "searching", "scheduled"].includes(
        target.selection_status || "",
      ) ||
      (target.attempt_state && liveDownloadStates.has(target.attempt_state)) ||
      ["queued", "inspecting", "importing"].includes(target.import_state || ""),
  );
}

function expectedStatus(request: Request) {
  if (
    request.approval_status === "approved" ||
    request.approval_status === "declined"
  )
    return request.approval_status;
  return "pending" as const;
}

export default function ActivityRequests({
  canManage,
  admin = false,
  status,
  sort,
  q = "",
}: {
  canManage: boolean;
  admin?: boolean;
  status: RequestFilter;
  sort: "newest" | "title";
  q?: string;
}) {
  const cache = useQueryClient();
  const navigate = useNavigate();
  const claimKeys = useRef(new Map<string, string>());
  const requests = usePagedQuery({
    queryKey: ["requests", "board", status, sort, q],
    queryFn: async (offset, signal) =>
      result(
        await api.GET("/api/requests", {
          signal,
          params: {
            query: {
              offset,
              limit: 10,
              sort,
              q: q || undefined,
              // T25-6: a search on the Active tab looks through every request, so a
              // finished one ("A Crown Imperilled", imported) is found too.
              ...(status === "all"
                ? q
                  ? {}
                  : { active_only: true }
                : { status }),
            },
          },
        }),
      ),
    refetchInterval: (query) =>
      query.state.data?.pages.some((page) => page.items.some(inProgress))
        ? 3000
        : 15000,
    staleTime: 0,
    gcTime: 10 * 60_000,
    retry: false,
    initial: 0,
    next: (page, pages, requested) => nextRequestOffset(page, pages, requested),
  });
  // Keep the attention bar and the tab counts in step with this list (T-80): a Recheck or
  // a finished import changes a row in the background, and the list polls faster than they do.
  const rowStates = requests.data?.items
    .flatMap((request) =>
      request.targets.map(
        (target) =>
          `${target.attempt_id}:${target.attempt_state}:${target.import_state}:${target.needs_review}`,
      ),
    )
    .join("|");
  const seenStates = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (rowStates === undefined) return;
    if (seenStates.current !== undefined && seenStates.current !== rowStates) {
      void cache.invalidateQueries({ queryKey: ["requests", "attention"] });
      void cache.invalidateQueries({ queryKey: ["requests", "counts"] });
    }
    seenStates.current = rowStates;
  }, [rowStates, cache]);
  const refresh = async () => {
    await Promise.all(
      [
        "requests",
        "request-preview",
        "activity",
        "downloads",
        "list-monitor",
        "book-sources",
        "source-request",
        "quick-add",
      ].map((key) => cache.invalidateQueries({ queryKey: [key] })),
    );
  };
  const withdraw = useMutation({
    mutationFn: async ({
      intent,
      reason,
    }: {
      intent: string;
      reason: string;
    }) =>
      result(
        await api.DELETE("/api/requests/{intent_id}/reasons/{reason_id}", {
          params: { path: { intent_id: intent, reason_id: reason } },
        }),
      ),
    onSuccess: refresh,
  });
  const decide = useMutation({
    mutationFn: async ({
      id,
      status: decision,
      download,
      expected,
    }: {
      id: string;
      status: "approved" | "declined";
      download: boolean;
      expected: "pending" | "approved" | "declined";
    }) =>
      result(
        await api.POST("/api/requests/{intent_id}/decision", {
          params: {
            path: { intent_id: id },
            header: { "idempotency-key": randomUUID() },
          },
          body: { status: decision, download, expected_status: expected },
        }),
      ),
    onSuccess: async () => {
      await cache.invalidateQueries({ queryKey: ["requests"] });
    },
  });
  const transfer = useMutation({
    mutationFn: async ({
      id,
      cancel,
      retryImport = false,
    }: {
      id: string;
      cancel: boolean;
      retryImport?: boolean;
    }) => {
      const params = { path: { attempt_id: id } };
      // T41: an administrator retries a held import from the request itself.
      if (retryImport)
        return result(
          await api.POST(
            "/api/acquisition/downloads/{attempt_id}/retry-import",
            {
              params,
            },
          ),
        );
      return result(
        cancel
          ? await api.DELETE("/api/acquisition/downloads/{attempt_id}", {
              params,
            })
          : await api.POST("/api/acquisition/downloads/{attempt_id}/recheck", {
              params,
            }),
      );
    },
    onSuccess: refresh,
  });
  const [chosenMessage, setChosenMessage] = useState<string | null>(null);
  const searchNow = useMutation({
    mutationFn: async (id: string) =>
      result(
        await api.POST("/api/requests/{intent_id}/search", {
          params: { path: { intent_id: id } },
        }),
      ),
    onSettled: refresh,
  });
  // T43: administrator actions on one, several or all requests.
  const [selected, setSelected] = useState<Set<string>>(new Set());
  useEffect(() => setSelected(new Set()), [status, sort, q]);
  const bulk = useMutation({
    mutationFn: async ({
      action,
      ids,
    }: {
      action: BulkAction;
      ids: string[];
    }) =>
      result(
        await api.POST("/api/requests/bulk", {
          body: { action, request_ids: ids },
        }),
      ),
    onSuccess: async () => {
      setSelected(new Set());
      await refresh();
    },
  });
  const selectAll = useMutation({
    mutationFn: async () => {
      const ids: string[] = [];
      let offset: number | null | undefined = 0;
      while (offset !== null && offset !== undefined && ids.length < 500) {
        const page: components["schemas"]["RequestPage"] = result(
          await api.GET("/api/requests", {
            params: {
              query: {
                offset,
                limit: 100,
                sort,
                q: q || undefined,
                ...(status === "all"
                  ? q
                    ? {}
                    : { active_only: true }
                  : { status }),
              },
            },
          }),
        );
        ids.push(...page.items.map((item) => item.id));
        offset =
          page.next_offset ??
          (page.items.length === 100 && offset + 100 < page.total
            ? offset + 100
            : null);
      }
      return ids;
    },
    onSuccess: (ids) => setSelected(new Set(ids)),
  });
  const toggle = (id: string) =>
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  const claim = useMutation({
    mutationFn: async (target: Target) => {
      const revision = `${target.attempt_id}:${target.review_revision}`;
      if (!claimKeys.current.has(revision))
        claimKeys.current.set(revision, randomUUID());
      return result(
        await api.POST("/api/acquisition/reviews/{attempt_id}/claim", {
          params: {
            path: { attempt_id: target.attempt_id! },
            header: { "idempotency-key": claimKeys.current.get(revision)! },
          },
          body: { revision: target.review_revision! },
        }),
      );
    },
    onSuccess: (review) => {
      if (review.inspection_id)
        navigate(
          `/organization/inspections?inspection=${review.inspection_id}`,
        );
    },
    onSettled: refresh,
  });
  return (
    <section className="requests-board" aria-label="Requests">
      <Notice
        error={
          requests.error ||
          withdraw.error ||
          decide.error ||
          transfer.error ||
          claim.error ||
          searchNow.error ||
          bulk.error ||
          selectAll.error
        }
      />
      {requests.isPending && <ContentSkeleton />}
      {requests.error && (
        <button
          type="button"
          disabled={requests.isFetching}
          onClick={() => requests.refetch()}
        >
          Retry requests
        </button>
      )}
      {requests.data && (
        <>
          <p className="requests-count muted" role="status">
            {requestCountLabel(
              requests.data.items.length,
              requests.data.total,
              !!requests.data.total_bounded,
              requests.hasNextPage,
            )}
          </p>
          {!requests.data.items.length && !requests.hasNextPage && (
            <p className="requests-empty">{emptyCopy[status]}</p>
          )}
          {admin && requests.data.items.length > 0 && (
            <BulkBar
              count={selected.size}
              pageIds={requests.data.items.map((item) => item.id)}
              total={requests.data.total}
              busy={bulk.isPending || selectAll.isPending}
              onPage={(ids) => setSelected(new Set(ids))}
              onAll={() => selectAll.mutate()}
              onClear={() => setSelected(new Set())}
              onAction={(action) => bulk.mutate({ action, ids: [...selected] })}
            />
          )}
          {bulk.data && (
            <div className="notice" role="status">
              <p>
                {bulk.data.done} done
                {bulk.data.refused ? `, ${bulk.data.refused} not done` : ""}.
              </p>
              {bulk.data.refused > 0 && (
                <ul>
                  {bulk.data.items
                    .filter((item) => !item.ok)
                    .slice(0, 20)
                    .map((item) => (
                      <li key={item.id}>
                        {item.id.slice(0, 8)}: {item.message}
                      </li>
                    ))}
                </ul>
              )}
            </div>
          )}
          <div className="request-ledger-scroll">
            <table className="request-ledger">
              <caption className="sr-only">
                Book requests and download activity
              </caption>
              <thead>
                <tr>
                  <th>Book</th>
                  <th>Format</th>
                  <th>Status</th>
                  <th>Progress</th>
                  <th>Speed</th>
                  <th>Time left</th>
                  <th>
                    <span className="sr-only">Actions</span>
                  </th>
                </tr>
              </thead>
              {requests.data.items.map((request) => (
                <RequestCard
                  key={request.id}
                  request={request}
                  canManage={canManage}
                  selectable={admin}
                  selected={selected.has(request.id)}
                  onSelect={() => toggle(request.id)}
                  busy={
                    withdraw.isPending ||
                    decide.isPending ||
                    transfer.isPending ||
                    claim.isPending ||
                    searchNow.isPending
                  }
                  onWithdraw={(reason) =>
                    withdraw.mutate({ intent: request.id, reason })
                  }
                  onDecide={(decision, download) =>
                    decide.mutate({
                      id: request.id,
                      status: decision,
                      download,
                      expected: expectedStatus(request),
                    })
                  }
                  onTransfer={(id, cancel, retryImport) =>
                    transfer.mutate({ id, cancel, retryImport })
                  }
                  onClaim={(target) => claim.mutate(target)}
                  onSearchNow={() => searchNow.mutate(request.id)}
                  onChosen={(message) => {
                    setChosenMessage(message);
                    refresh();
                  }}
                />
              ))}
            </table>
          </div>
          {chosenMessage && (
            <p className="notice" role="status">
              {chosenMessage}
            </p>
          )}
          {searchNow.data?.message && (
            <p className="notice" role="status">
              {searchNow.data.message}
            </p>
          )}
          {decide.data?.download_message && (
            <p className="notice" role="status">
              {decide.data.download_message}
            </p>
          )}
          <InfiniteScroll query={requests} />
        </>
      )}
    </section>
  );
}

function RequestCover({
  title,
  url,
  workId,
  medium,
}: {
  title: string;
  url?: string | null;
  workId?: string;
  medium: "ebook" | "audio";
}) {
  const candidates = [
    url,
    workId
      ? `/api/catalog/works/${encodeURIComponent(workId)}/cover?medium=${medium}`
      : null,
  ].filter((candidate): candidate is string => !!candidate);
  const [candidate, setCandidate] = useState(0);
  // Item 13: a missing cover answers 204, and is never asked for again on this page; a
  // retry would only repeat requests for covers known to be missing.
  const [failed, setFailed] = useState(false);
  const selected = candidates[candidate];
  const src = selected?.startsWith("https://")
    ? `/api/catalog/cover-image?url=${encodeURIComponent(selected)}`
    : selected;
  return (
    <div className="request-cover" aria-hidden="true">
      {src && !failed ? (
        <img
          key={candidate}
          src={src || undefined}
          alt=""
          referrerPolicy="no-referrer"
          onError={() => {
            if (candidate + 1 < candidates.length) {
              setCandidate((value) => value + 1);
            } else setFailed(true);
          }}
        />
      ) : (
        <span>
          {title
            .split(/\s+/)
            .slice(0, 2)
            .map((word) => word[0])
            .join("")}
        </span>
      )}
    </div>
  );
}

function targetActions(
  request: Request,
  target: Target,
  canManage: boolean,
  onTransfer: (
    attemptId: string,
    cancel: boolean,
    retryImport?: boolean,
  ) => void,
  onClaim: (target: Target) => void,
  onSearchNow: () => void,
  onChooseRelease: (slot: string) => void = () => {},
) {
  if (target.state === "satisfied") return [];
  const qualify = (label: string) =>
    request.targets.length > 1
      ? `${label} · ${mediumLabel(target.slot)}`
      : label;
  const actions: RowAction[] = [];
  // T23-2: administrators choose one of the found releases on the request itself
  // (first, so it is the row's visible action; Search now is under the details).
  if (target.can_choose_release && target.state === "wanted")
    actions.push({
      key: `choose-${target.slot}`,
      label: qualify("Choose a release"),
      icon: ListChecks,
      onSelect: () => onChooseRelease(target.slot),
    });
  // T22: the owner or an administrator searches a waiting request now; the
  // automatic schedule restarts from this search. Nobody picks a release.
  if (request.can_search_now && target.state === "wanted")
    actions.push({
      key: `search-now-${target.slot}`,
      label: qualify("Search now"),
      icon: RefreshCw,
      onSelect: onSearchNow,
    });
  if (target.next_action === "search" && request.can_open_book)
    actions.push({
      key: `search-${target.slot}`,
      label: "Browse sources",
      icon: Search,
      href: `/books/${request.work_id}?tab=sources&request=${request.id}&slot=${target.slot}`,
    });
  if (
    target.needs_review &&
    target.can_claim &&
    target.attempt_id &&
    target.review_revision
  ) {
    const label = target.review_retry
      ? "Retry"
      : target.review_reassignment
        ? "Reassign"
        : "Review files";
    actions.push({
      key: `claim-${target.slot}`,
      label: qualify(label),
      icon: ClipboardCheck,
      onSelect: () => onClaim(target),
    });
  }
  if (canManage && target.can_cancel && target.attempt_id)
    actions.push({
      key: `cancel-${target.slot}`,
      label: target.shared_download
        ? "Cancel for every book"
        : qualify("Cancel download"),
      icon: X,
      danger: true,
      onSelect: () => onTransfer(target.attempt_id!, true),
    });
  if (target.can_retry_import && target.attempt_id)
    actions.push({
      key: `retry-import-${target.slot}`,
      label: qualify("Retry import"),
      icon: RefreshCw,
      onSelect: () => onTransfer(target.attempt_id!, false, true),
    });
  if (canManage && target.can_recheck && target.attempt_id)
    actions.push({
      key: `recheck-${target.slot}`,
      label: qualify("Recheck"),
      icon: RefreshCw,
      onSelect: () => onTransfer(target.attempt_id!, false),
    });
  if (target.next_action === "selected-release" && target.source_artifact_id)
    actions.push({
      key: `release-${target.slot}`,
      label: qualify("Release"),
      icon: ExternalLink,
      href: `/sources/artifacts/${target.source_artifact_id}`,
    });
  if (target.inspection_id)
    actions.unshift({
      key: `inspect-${target.slot}`,
      label: qualify(target.needs_review ? "Review files" : "Inspect"),
      icon: Eye,
      href: `/organization/inspections?inspection=${target.inspection_id}`,
    });
  return actions;
}

function ActionButton({
  action,
  busy,
  compact = false,
}: {
  action: RowAction;
  busy: boolean;
  compact?: boolean;
}) {
  const Icon = action.icon;
  if (action.href)
    return (
      <ContextLink
        className={compact ? "request-icon-action" : "control-action"}
        to={action.href}
        aria-label={action.label}
        title={action.label}
      >
        <Icon size={14} aria-hidden />
        {action.label}
      </ContextLink>
    );
  return (
    <button
      type="button"
      disabled={busy}
      className={compact ? "request-icon-action" : undefined}
      aria-label={action.label}
      title={action.label}
      data-danger={action.danger || undefined}
      onClick={action.onSelect}
    >
      <Icon size={14} aria-hidden />
      {action.label}
    </button>
  );
}

function RequestCard({
  request,
  canManage,
  selectable = false,
  selected = false,
  onSelect,
  busy,
  onWithdraw,
  onDecide,
  onTransfer,
  onClaim,
  onSearchNow,
  onChosen,
}: {
  selectable?: boolean;
  selected?: boolean;
  onSelect?: () => void;
  request: Request;
  canManage: boolean;
  busy: boolean;
  onWithdraw: (reasonId: string) => void;
  onDecide: (status: "approved" | "declined", download: boolean) => void;
  onTransfer: (
    attemptId: string,
    cancel: boolean,
    retryImport?: boolean,
  ) => void;
  onClaim: (target: Target) => void;
  onSearchNow: () => void;
  onChosen: (message: string) => void;
}) {
  const when = shortDate(request.created_at);
  const byline = [
    request.authors?.length ? request.authors.join(", ") : request.description,
    requester(request),
    when,
  ]
    .filter(Boolean)
    .join(" · ");
  const [withdrawReason, setWithdrawReason] = useState<string | null>(null);
  const [choosing, setChoosing] = useState<string | null>(null);
  const requestActions: RowAction[] = [];
  if (request.can_decide)
    requestActions.push({
      key: "decline",
      label: "Decline",
      icon: X,
      danger: true,
      onSelect: () => onDecide("declined", false),
    });
  if (
    request.can_withdraw &&
    request.targets.some((target) => target.state !== "satisfied")
  )
    for (const reason of request.reasons.filter((item) => item.active))
      requestActions.push({
        key: `withdraw-${reason.id}`,
        label: `Withdraw ${reason.label.toLowerCase()}`,
        icon: Undo2,
        onSelect: () => setWithdrawReason(reason.id),
      });
  const rows = request.targets.map((target) => {
    const actions = targetActions(
      request,
      target,
      canManage,
      onTransfer,
      onClaim,
      onSearchNow,
      setChoosing,
    );
    const primary = actions.find(
      (action) => !action.danger && !action.label.startsWith("Recheck"),
    );
    const secondary = actions.filter((action) => action !== primary);
    return { target, primary, secondary };
  });
  const [expanded, setExpanded] = useState<string | null>(null);
  return (
    <tbody
      id={`request-${request.id}`}
      aria-label={`${request.work_title} request`}
    >
      {rows.map(({ target, primary, secondary }, index) => {
        const isExpanded = expanded === target.slot;
        const detailsId = `request-details-${request.id}-${target.slot}`;
        const state = target.status ?? "wanted";
        const label = requestStatusName(state);
        const active = state === "downloading";
        const spinning = movingStatuses.has(state);
        const progress =
          typeof target.progress === "number"
            ? Math.max(0, Math.min(1, target.progress))
            : null;
        const notes = targetNotes(label, target);
        return (
          <Fragment key={target.slot}>
            <tr
              className="request-ledger-row"
              data-expanded={isExpanded || undefined}
            >
              <td>
                <div
                  className="request-book-cell"
                  data-continuation={index > 0 || undefined}
                >
                  {selectable && index === 0 && (
                    <input
                      type="checkbox"
                      className="request-select"
                      checked={selected}
                      onChange={onSelect}
                      aria-label={`Select ${request.work_title}`}
                    />
                  )}
                  <RequestCover
                    key={`${request.work_id}:${request.can_open_book}:${request.cover_url}`}
                    title={request.work_title}
                    url={request.cover_url}
                    workId={request.can_open_book ? request.work_id : undefined}
                    medium={target.slot === "audio" ? "audio" : "ebook"}
                  />
                  <div className="request-row-identity">
                    <h2>
                      {request.can_open_book ? (
                        <ContextLink to={`/books/${request.work_id}`}>
                          {request.work_title}
                        </ContextLink>
                      ) : (
                        request.work_title
                      )}
                    </h2>
                    <p className="request-row-meta">{byline}</p>
                    {index === 0 && request.also_waiting?.length ? (
                      <p className="request-row-meta" role="note">
                        Also waiting for this book:{" "}
                        {request.also_waiting.join(", ")}
                      </p>
                    ) : null}
                  </div>
                </div>
              </td>
              <td>
                <span className="request-medium">
                  {target.slot === "audio" ? (
                    <Headphones size={14} aria-hidden />
                  ) : (
                    <BookOpen size={14} aria-hidden />
                  )}
                  {mediumLabel(target.slot)}
                </span>
              </td>
              <td>
                <button
                  type="button"
                  className="request-status"
                  data-state={chipState(state)}
                  title={["View request details", ...notes].join(". ")}
                  aria-label={`${label}: ${request.work_title} ${mediumLabel(target.slot).toLowerCase()} request details`}
                  aria-expanded={isExpanded}
                  aria-controls={detailsId}
                  onClick={() => setExpanded(isExpanded ? null : target.slot)}
                >
                  {spinning ? (
                    <LoaderCircle
                      size={14}
                      className="source-download-spinner"
                      aria-hidden
                    />
                  ) : state === "library" ? (
                    <CircleCheck size={14} aria-hidden />
                  ) : alertStatuses.has(state) ? (
                    <CircleAlert size={14} aria-hidden />
                  ) : null}
                  {label}
                  <ChevronRight
                    size={14}
                    className="request-details-chevron"
                    aria-hidden
                  />
                </button>
                {target.hold ? (
                  <div className="request-status-hint request-hold">
                    <p>
                      Stopped at {target.hold.stage}: {target.hold.reason}.
                    </p>
                    <p>To fix: {target.hold.fix}.</p>
                    {target.review_path && (
                      <p>
                        <ContextLink to={target.review_path}>
                          Open in file review
                        </ContextLink>
                      </p>
                    )}
                  </div>
                ) : (
                  [
                    "review",
                    "searching",
                    "waiting",
                    "request-queued",
                    "preparing",
                  ].includes(state) && (
                    <p className="request-status-hint">
                      {target.review_message ||
                        target.message ||
                        (target.selection_status === "held"
                          ? "Choose a matching download source"
                          : "Checking download files")}
                    </p>
                  )
                )}
                {target.details && (
                  <details className="request-status-details">
                    <summary>Details</summary>
                    <p>{target.details}</p>
                  </details>
                )}
                {state === "queued" && target.attempt_message && (
                  <p className="request-status-hint">
                    {target.attempt_message}
                  </p>
                )}
              </td>
              <td>
                <div className="request-transfer-progress">
                  {target.state === "satisfied" ? (
                    <span className="muted">{names.library}</span>
                  ) : progress === 1 ? (
                    <span className="muted">Download complete</span>
                  ) : progress !== null ? (
                    <>
                      <span className="request-percent">
                        {Math.round(progress * 100)}%
                      </span>
                      <progress
                        max={1}
                        value={progress}
                        aria-label={`${request.work_title} ${mediumLabel(target.slot).toLowerCase()} download progress`}
                      />
                    </>
                  ) : active ? (
                    <span className="muted">Connecting…</span>
                  ) : (
                    <span className="muted">—</span>
                  )}
                </div>
              </td>
              <td className="request-metric">
                {active ? transferSpeed(target.download_speed) : "—"}
              </td>
              <td className="request-metric">
                {active ? transferTime(target.eta_seconds) : "—"}
              </td>
              <td>
                <div className="request-row-tools">
                  {index === 0 && request.can_decide && (
                    <button
                      className="primary"
                      disabled={busy}
                      onClick={() => onDecide("approved", false)}
                    >
                      <Check size={14} aria-hidden />
                      Approve
                    </button>
                  )}
                  {index === 0 && request.can_start_download && (
                    <button
                      disabled={busy}
                      onClick={() => onDecide("approved", true)}
                    >
                      <Download size={14} aria-hidden />
                      Download
                    </button>
                  )}
                  {primary && <ActionButton action={primary} busy={busy} />}
                  {index === 0 &&
                    requestActions.map((action) => (
                      <ActionButton
                        key={action.key}
                        action={action}
                        busy={busy}
                        compact
                      />
                    ))}
                  {secondary
                    .filter((action) => action.danger)
                    .map((action) => (
                      <ActionButton
                        key={action.key}
                        action={action}
                        busy={busy}
                        compact
                      />
                    ))}
                </div>
              </td>
            </tr>
            {isExpanded && (
              <tr id={detailsId} className="request-detail-row">
                <td colSpan={7}>
                  <div className="request-detail-content">
                    <div className="request-detail-heading">
                      <span className="request-medium">
                        {target.slot === "audio" ? (
                          <Headphones size={16} aria-hidden />
                        ) : (
                          <BookOpen size={16} aria-hidden />
                        )}
                        {mediumLabel(target.slot)} details
                      </span>
                      <span className="muted">{label}</span>
                    </div>
                    <div className="request-detail-summary">
                      {targetNotes(label, target).map((note) => (
                        <p className="request-target-note" key={note}>
                          {note}
                        </p>
                      ))}
                      {!!target.shared_books?.length && (
                        <p className="request-target-note">
                          Shared with {target.shared_books.join(", ")}
                        </p>
                      )}
                      {target.can_repair && target.attempt_id && (
                        <DownloadRepair attemptId={target.attempt_id} />
                      )}
                    </div>
                    <div className="request-detail-sections">
                      {target.attempt_id &&
                        target.can_view_download_history && (
                          <DownloadRecoveryDetails
                            attemptId={target.attempt_id}
                            workId={request.work_id}
                          />
                        )}
                      <RequestDetails request={request} />
                    </div>
                    <ul className="request-reasons">
                      {request.reasons.map((reason) => (
                        <li key={reason.id}>
                          {reason.label}
                          {reason.active ? "" : ` · ${names.withdrawn}`}
                          {reason.decision_note && (
                            <p>{reason.decision_note}</p>
                          )}
                        </li>
                      ))}
                    </ul>
                    {!!secondary.filter((action) => !action.danger).length && (
                      <div className="actions" aria-label="Request actions">
                        {secondary
                          .filter((action) => !action.danger)
                          .map((action) => (
                            <ActionButton
                              key={action.key}
                              action={action}
                              busy={busy}
                            />
                          ))}
                      </div>
                    )}
                  </div>
                </td>
              </tr>
            )}
          </Fragment>
        );
      })}
      {choosing && (
        <tr>
          <td colSpan={7} className="request-dialog-cell">
            <ChooseRelease
              requestId={request.id}
              title={request.work_title}
              slot={choosing}
              close={() => setChoosing(null)}
              onChosen={onChosen}
            />
          </td>
        </tr>
      )}
      {withdrawReason && (
        <tr>
          <td colSpan={7} className="request-dialog-cell">
            <BookDialog
              title="Withdraw request"
              close={() => setWithdrawReason(null)}
            >
              <p>
                Stop requesting <strong>{request.work_title}</strong>?
              </p>
              <p className="muted">
                This withdraws your request for{" "}
                {request.targets
                  .filter((target) => target.state !== "satisfied")
                  .map((target) => mediumLabel(target.slot).toLowerCase())
                  .join(" and ")}
                . Books already in your library stay there. Downloads needed by
                other requests continue.
              </p>
              <div className="actions">
                <button onClick={() => setWithdrawReason(null)}>
                  Keep request
                </button>
                <button
                  className="primary"
                  disabled={busy}
                  onClick={() => {
                    onWithdraw(withdrawReason);
                    setWithdrawReason(null);
                  }}
                >
                  Withdraw request
                </button>
              </div>
            </BookDialog>
          </td>
        </tr>
      )}
    </tbody>
  );
}

function transferSpeed(value?: number | null) {
  if (value == null) return "—";
  if (value >= 1048576) return `${(value / 1048576).toFixed(1)} MiB/s`;
  if (value >= 1024) return `${Math.round(value / 1024)} KiB/s`;
  return `${value} B/s`;
}

function transferTime(value?: number | null) {
  if (value == null || value >= 8640000) return "—";
  if (value < 60) return "< 1m";
  if (value < 3600) return `${Math.ceil(value / 60)}m`;
  return `${Math.floor(value / 3600)}h ${Math.ceil((value % 3600) / 60)}m`;
}

function RequestDetails({ request }: { request: Request }) {
  const [open, setOpen] = useState(false);
  return (
    <details
      className="request-preferences request-disclosure"
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary>
        <ChevronRight
          size={14}
          aria-hidden
          className="request-details-chevron"
        />
        Request preferences
      </summary>
      {open && (
        <div className="request-preferences-body">
          <EffectiveScope
            specification={request.specification}
            origins={request.release_policy?.scope_origins}
          />
          {request.release_policy && (
            <EffectivePreferences
              preferences={request.release_policy.preferences}
              origins={request.release_policy.origins || {}}
            />
          )}
          <DownloadConstraints
            value={request.specification.download_constraints}
          />
        </div>
      )}
    </details>
  );
}

type BulkAction = components["schemas"]["BulkInput"]["action"];

const bulkActions: { action: BulkAction; label: string; danger?: boolean }[] = [
  { action: "retry", label: "Search or retry now" },
  { action: "approve", label: "Approve" },
  { action: "choose-next", label: "Choose another release" },
  {
    action: "reject-release",
    label: "Reject release and search again",
    danger: true,
  },
  { action: "remove", label: "Remove request", danger: true },
];

function BulkBar({
  count,
  pageIds,
  total,
  busy,
  onPage,
  onAll,
  onClear,
  onAction,
}: {
  count: number;
  pageIds: string[];
  total: number;
  busy: boolean;
  onPage: (ids: string[]) => void;
  onAll: () => void;
  onClear: () => void;
  onAction: (action: BulkAction) => void;
}) {
  const [confirming, setConfirming] = useState<BulkAction | null>(null);
  const chosen = bulkActions.find((item) => item.action === confirming);
  return (
    <div
      className="request-bulk-bar"
      role="toolbar"
      aria-label="Actions on selected requests"
    >
      <span role="status">
        {count ? `${count} selected` : "Tick a request to use these"}
      </span>
      <button type="button" disabled={busy} onClick={() => onPage(pageIds)}>
        Select this page
      </button>
      <button type="button" disabled={busy} onClick={onAll}>
        Select all {total}
      </button>
      <button type="button" disabled={busy || !count} onClick={onClear}>
        Clear selection
      </button>
      {bulkActions.map((item) => (
        <button
          key={item.action}
          type="button"
          disabled={busy || !count}
          data-danger={item.danger || undefined}
          onClick={() =>
            item.danger ? setConfirming(item.action) : onAction(item.action)
          }
        >
          {item.label}
        </button>
      ))}
      {chosen && (
        <span role="alert">
          {chosen.label} for {count} request{count === 1 ? "" : "s"}?{" "}
          <button
            type="button"
            data-danger
            disabled={busy}
            onClick={() => {
              setConfirming(null);
              onAction(chosen.action);
            }}
          >
            Yes, {chosen.label.toLowerCase()}
          </button>{" "}
          <button type="button" onClick={() => setConfirming(null)}>
            Keep them
          </button>
        </span>
      )}
    </div>
  );
}
