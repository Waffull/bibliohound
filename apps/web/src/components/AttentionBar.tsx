import { TriangleAlert } from "lucide-react";
import { Link, useLocation } from "react-router-dom";
import { useRequestCounts } from "../hooks/useRequestCounts";
import { requestListHref } from "../pages/requestMenu";
import { requestNames } from "../statusNames";
import "./attention-bar.css";

/**
 * Admin-only bar on every page while a download needs an administrator (#80, D7a). Each
 * number is the one of the list it opens.
 */
export default function AttentionBar({ admin }: { admin: boolean }) {
  const counts = useRequestCounts().data;
  const { pathname, search } = useLocation();
  if (!admin || !counts) return null;
  const lists = (["stuck", "review"] as const).filter((id) => counts[id]);
  if (!lists.length) return null;
  const here =
    pathname === "/requests" ? new URLSearchParams(search).get("status") : null;
  return (
    <section className="attention-bar" aria-label="Downloads to look at">
      <TriangleAlert size={20} aria-hidden="true" />
      <p aria-live="polite">
        <strong>Requests:</strong>{" "}
        {lists.map((id) => `${requestNames[id]} ${counts[id]}`).join(" · ")}
      </p>
      {lists
        .filter((id) => id !== here)
        .map((id) => (
          <Link
            key={id}
            className="attention-bar-link"
            to={requestListHref(id)}
          >
            Open {requestNames[id]}
          </Link>
        ))}
    </section>
  );
}
