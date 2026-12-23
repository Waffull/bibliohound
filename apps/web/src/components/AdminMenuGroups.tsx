import { ChevronDown, Download, ListChecks } from "lucide-react";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { Link, useLocation } from "react-router-dom";
import type { components } from "../api/schema";
import { requestFilter } from "../pages/requestFilters";
import { adminLists, requestListHref } from "../pages/requestMenu";
import { reviewKind, reviewTabs } from "../pages/reviewTabs";
import "./admin-menu.css";

type Counts = components["schemas"]["RequestCounts"];
type Summary = components["schemas"]["ReviewSummary"];
type GroupId = "requests" | "review";
type Line = {
  id: string;
  title: string;
  to: string;
  count?: number;
  here: boolean;
};

/** Long enough to cross the menu without opening a group on the way. */
const HOVER_DELAY = 120;

/**
 * The administrator's Requests and Library review entries: the name opens
 * the page; the page's own tabs are listed under it on mouse-over or with the arrow.
 */
export default function AdminMenuGroups({
  counts,
  review,
}: {
  counts?: Counts;
  review?: Summary;
}) {
  const { pathname, search, hash } = useLocation();
  const params = new URLSearchParams(search);
  const page: GroupId | null =
    pathname === "/requests"
      ? "requests"
      : pathname === "/review"
        ? "review"
        : null;
  // What the arrow was last set to; without a choice, mouse-over and the open page decide.
  const [chosen, setChosen] = useState<Partial<Record<GroupId, boolean>>>({});
  const [hovered, setHovered] = useState<GroupId[]>([]);
  const timer = useRef<number | undefined>(undefined);
  const groups = useRef<HTMLDivElement>(null);
  useEffect(() => setChosen({}), [page]);
  // An open group stays open until the pointer leaves the whole menu. Closing it sooner
  // would move the entries below it away from under the pointer.
  useEffect(() => {
    const menu = groups.current?.closest("nav");
    const leave = () => {
      window.clearTimeout(timer.current);
      setHovered([]);
      setChosen((now) =>
        Object.fromEntries(
          Object.entries(now).filter(([id, open]) => open || id === page),
        ),
      );
    };
    menu?.addEventListener("pointerleave", leave);
    return () => {
      window.clearTimeout(timer.current);
      menu?.removeEventListener("pointerleave", leave);
    };
  }, [page]);

  const isOpen = (id: GroupId) =>
    chosen[id] ?? (hovered.includes(id) || page === id);

  function group(
    id: GroupId,
    title: string,
    to: string,
    icon: ReactNode,
    total: number | undefined,
    unit: string,
    lines: Line[],
  ) {
    const open = isOpen(id);
    return (
      <div
        className="nav-group"
        data-open={open}
        onPointerEnter={(event) => {
          if (event.pointerType !== "mouse") return;
          window.clearTimeout(timer.current);
          timer.current = window.setTimeout(
            () => setHovered((now) => (now.includes(id) ? now : [...now, id])),
            HOVER_DELAY,
          );
        }}
        onPointerLeave={() => window.clearTimeout(timer.current)}
      >
        <div className="nav-group-head">
          <Link to={to} className={page === id ? "active" : undefined}>
            {icon}
            {title}
            {total !== undefined && (
              <span className="nav-count">
                {total}
                <span className="sr-only"> {unit} to look at</span>
              </span>
            )}
          </Link>
          <button
            type="button"
            className="nav-group-toggle"
            aria-expanded={open}
            aria-controls={`menu-${id}`}
            aria-label={`${title} tabs`}
            onClick={() =>
              // A group open only by mouse-over is kept open by the first click.
              setChosen((now) => ({
                ...now,
                [id]: !open || (now[id] === undefined && page !== id),
              }))
            }
          >
            <ChevronDown size={16} aria-hidden="true" />
          </button>
        </div>
        <div
          id={`menu-${id}`}
          className="nav-group-lines"
          role="group"
          aria-label={`${title} tabs`}
          hidden={!open}
        >
          {lines.map((line) => (
            <Link
              key={line.id}
              to={line.to}
              className={line.here ? "nav-line active" : "nav-line"}
              aria-current={line.here ? "page" : undefined}
            >
              {line.title}
              {line.count !== undefined && (
                <span className="nav-count">
                  {line.count}
                  <span className="sr-only"> {unit}</span>
                </span>
              )}
            </Link>
          ))}
        </div>
      </div>
    );
  }

  const status = requestFilter(hash, params.get("status"));
  const kind = reviewKind(params.get("kind"));
  return (
    <div className="nav-groups" ref={groups}>
      {group(
        "requests",
        "Requests",
        "/requests",
        <Download size={19} aria-hidden="true" />,
        counts?.attention,
        "requests",
        adminLists.map(({ id, title }) => ({
          id,
          title,
          to: requestListHref(id),
          count: counts?.[id],
          here: page === "requests" && status === id,
        })),
      )}
      {group(
        "review",
        "Library review",
        "/review",
        <ListChecks size={19} aria-hidden="true" />,
        review?.total,
        "library items",
        reviewTabs.slice(1).map(({ id, title, count }) => ({
          id,
          title,
          to: `/review?kind=${id}`,
          count: review && count(review),
          here: page === "review" && kind === id && !params.get("reason"),
        })),
      )}
    </div>
  );
}
