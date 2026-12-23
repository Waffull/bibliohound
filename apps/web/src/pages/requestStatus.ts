export const liveDownloadStates = new Set([
  "queued",
  "preflight",
  "submitting",
  "uncertain",
  "downloading",
  "held",
]);

/** Statuses of a download that is moving by itself; the chip shows a spinner. */
export const movingStatuses = new Set([
  "downloading",
  "importing",
  "preparing",
  "searching",
  "request-queued",
]);

/** Statuses an administrator has to look at; the chip shows a warning sign. */
export const alertStatuses = new Set(["review", "stuck", "not-started"]);

const chipStates: Record<string, string> = {
  review: "paused",
  stuck: "paused",
  queued: "paused",
  pending: "paused",
  "check-inventory": "paused",
  "not-started": "failed",
  preparing: "downloading",
  searching: "downloading",
  waiting: "downloading",
  "request-queued": "downloading",
  downloading: "downloading",
  importing: "downloading",
  library: "satisfied",
  declined: "cancelled",
  withdrawn: "cancelled",
};

/** The look of a status chip. The name and icon carry the meaning, not this. */
export const chipState = (status: string) => chipStates[status] ?? "wanted";
