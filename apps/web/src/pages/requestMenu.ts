import { requestNames } from "../statusNames";
import type { RequestFilter } from "./requestFilters";

export type RequestList = { id: RequestFilter; title: string };

const list = (id: RequestFilter, name: keyof typeof requestNames) => ({
  id,
  title: requestNames[name],
});
export const activeList = list("all", "active");
export const pendingList = list("pending", "pending");
const downloading = list("downloading", "downloading");
const library = list("library", "library");
const ended = [list("declined", "declined"), list("withdrawn", "withdrawn")];

/**
 * An administrator's request lists, in the order of the left menu and of the tabs on the
 * Requests page. The first four add up to the menu's Requests number.
 */
export const adminLists: RequestList[] = [
  pendingList,
  list("waiting", "waiting"),
  list("stuck", "stuck"),
  list("review", "review"),
  activeList,
  downloading,
  library,
  ...ended,
];
export const memberLists: RequestList[] = [
  activeList,
  downloading,
  library,
  ...ended,
];
export const approverLists: RequestList[] = [
  activeList,
  pendingList,
  downloading,
  library,
  ...ended,
];
/** Where a list opens; the page without a status is the Active list. */
export const requestListHref = (id: RequestFilter) =>
  id === "all" ? "/requests" : `/requests?status=${id}`;
