import { useMutation, useQuery } from "@tanstack/react-query";
import { api, result } from "../api/client";
import { Notice } from "../components";
import BookDialog from "../components/BookDialog";

// T23-2 (2026-12-19): D8 stays, members never pick. An administrator sees the
// releases the request's last search found, each with why it was not downloaded
// automatically, and may choose one. It downloads as the request's owner through the
// normal selection run and import checks.
export default function ChooseRelease({
  requestId,
  title,
  slot,
  close,
  onChosen,
}: {
  requestId: string;
  title: string;
  slot: string;
  close: () => void;
  onChosen: (message: string) => void;
}) {
  const found = useQuery({
    queryKey: ["request-releases", requestId, slot],
    queryFn: async () =>
      result(
        await api.GET("/api/requests/{intent_id}/releases/{slot}", {
          params: { path: { intent_id: requestId, slot } },
        }),
      ),
  });
  const choose = useMutation({
    mutationFn: async (resultId: string) =>
      result(
        await api.POST("/api/requests/{intent_id}/releases", {
          params: { path: { intent_id: requestId } },
          body: { slot, result_id: resultId },
        }),
      ),
    onSuccess: (data) => {
      onChosen(data.message);
      close();
    },
  });
  const state = found.data?.state;
  return (
    <BookDialog title={`Choose a release for ${title}`} close={close}>
      <h2>Choose a release</h2>
      <p className="muted">
        None of these could be downloaded automatically. The one you choose
        downloads for the person who requested it; its files are still checked
        before import.
      </p>
      <Notice error={found.error} />
      <Notice error={choose.error} />
      {found.isPending && <p className="muted">Loading releases…</p>}
      {state === "expired" && (
        <p className="notice" role="status">
          These search results have expired. Use Search now, then choose again.
        </p>
      )}
      {state === "running" && (
        <p className="notice" role="status">
          A search is running. Try again when it finishes.
        </p>
      )}
      {state === "none" && (
        <p className="muted">The last search found no releases.</p>
      )}
      {!!found.data?.items.length && (
        <ul className="choose-release-list" aria-label="Found releases">
          {found.data.items.map((item) => (
            <li key={item.result_id}>
              <div>
                <strong>{item.title}</strong>
                <span className="muted"> · {item.source}</span>
                <ul className="muted">
                  {item.reasons.map((reason) => (
                    <li key={reason}>{reason}</li>
                  ))}
                </ul>
              </div>
              <button
                disabled={!item.can_choose || choose.isPending}
                aria-label={`Download ${item.title}`}
                onClick={() => choose.mutate(item.result_id)}
              >
                Download
              </button>
            </li>
          ))}
        </ul>
      )}
      <div className="actions">
        <button onClick={close}>Close</button>
      </div>
    </BookDialog>
  );
}
