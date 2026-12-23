import list from "../../../services/app/data/status_names.json" with { type: "json" };

/**
 * The one list of status names, shared with the server. Every menu, tab,
 * chip and message takes its status names from here; `tests/unit/test_status_names.py`
 * fails on a status name typed anywhere else.
 */
export const requestNames = list.requests;
export const stepNames = list.steps;
export const reviewNames = list.review;
export const bookNames = list.books;
export const copyNames = list.copies;
export const downloadNames = list.downloads;
export const importNames = list.imports;
export const problemNames = list.problems;

export type RequestStatusKey =
  keyof typeof requestNames | keyof typeof stepNames;

const requestStatuses: Record<string, string> = {
  ...requestNames,
  ...stepNames,
};

/** The name of a status key the server sent for a request. */
export function requestStatusName(key: string) {
  return requestStatuses[key] ?? key;
}
