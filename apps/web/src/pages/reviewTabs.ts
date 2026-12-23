import type { components } from "../api/schema";
import { reviewNames } from "../statusNames";

type Summary = components["schemas"]["ReviewSummary"];
export type ReviewKind = keyof typeof reviewNames;

/** The tabs of Library review; the menu shows all but the first. */
export const reviewTabs: {
  id: ReviewKind;
  title: string;
  count: (summary: Summary) => number;
}[] = [
  { id: "all", title: reviewNames.all, count: (s) => s.total },
  {
    id: "needs-matching",
    title: reviewNames["needs-matching"],
    count: (s) => s.needs_matching,
  },
  {
    id: "read-issue",
    title: reviewNames["read-issue"],
    count: (s) => s.read_issues,
  },
  {
    id: "details",
    title: reviewNames.details,
    count: (s) => s.details ?? 0,
  },
];

export const reviewKind = (value: string | null): ReviewKind =>
  reviewTabs.find((tab) => tab.id === value)?.id ?? "all";
