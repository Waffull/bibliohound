import ListBookPicker from "./ListBookPicker";
import { EffectiveScope } from "./ScopeFields";
import RequestPreferences, { type Choice } from "./RequestPreferences";
import { EffectivePreferences } from "./PreferenceFields";
import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, result, type Auth } from "../api/client";
import { canRequestMedium, canStartDownload } from "../permissions";
import type { components } from "../api/schema";
import { Loading, Notice } from "../components";
import DownloadConstraints from "./DownloadConstraints";
import { randomUUID } from "../randomUUID";
import {
  bookNames,
  requestNames,
  reviewNames,
  stepNames,
} from "../statusNames";

type Spec = components["schemas"]["RequestOptions"];
const states: Record<string, string> = {
  satisfied: requestNames.library,
  wanted: bookNames.missing,
  pending: bookNames.requested,
  "awaiting-inventory": stepNames["check-inventory"],
  paused: requestNames.pending,
  unresolved: reviewNames["needs-matching"],
};
const media: Record<string, string> = {
  ebook: "Ebook",
  audio: "Audiobook",
  both: "Both",
  either: "Either medium",
};

export default function ListRequests({ listId }: { listId: string }) {
  const policy = useQuery({
    queryKey: ["list-policy", listId],
    queryFn: async () =>
      result(
        await api.GET("/api/lists/{list_id}/acquisition", {
          params: { path: { list_id: listId } },
        }),
      ),
  });
  if (policy.isPending) return <Loading />;
  if (policy.isError) return <Notice error={policy.error} />;
  return (
    <ListRequestEditor
      key={`${listId}:${policy.data?.revision || 0}`}
      listId={listId}
      defaults={
        policy.data
          ? {
              ...policy.data.configuration.specification,
              download_constraints:
                policy.data.configuration.request_constraints,
            }
          : undefined
      }
      profile={policy.data?.configuration.profile}
    />
  );
}

function ListRequestEditor({
  listId,
  defaults,
  profile,
}: {
  listId: string;
  defaults?: Spec;
  profile?: components["schemas"]["ProfileSnapshot"];
}) {
  const client = useQueryClient();
  const session = useQuery<Auth | null>({
    queryKey: ["session"],
    enabled: false,
  });
  const requestEbook = canRequestMedium(
    session.data?.user.permissions,
    session.data?.user.role,
    "ebook",
  );
  const requestAudio = canRequestMedium(
    session.data?.user.permissions,
    session.data?.user.role,
    "audio",
  );
  const requestBoth = canRequestMedium(
    session.data?.user.permissions,
    session.data?.user.role,
  );
  const canDownloadAny =
    canStartDownload(
      session.data?.user.permissions,
      session.data?.user.role,
      "ebook",
    ) ||
    canStartDownload(
      session.data?.user.permissions,
      session.data?.user.role,
      "audio",
    );
  const path = { list_id: listId };
  const [id, setId] = useState<string | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [spec, setSpec] = useState<Spec>({
    download_constraints: defaults?.download_constraints,
  });
  const [preferences, setPreferences] = useState<Choice>({});
  const [selectionValid, setSelectionValid] = useState(false);
  const [contentRevision, setContentRevision] = useState<string>();
  const [historyOffset, setHistoryOffset] = useState(0);
  const key = useRef(randomUUID());
  const completed = useRef<string | null>(null);
  const history = useQuery({
    queryKey: ["list-request-history", listId, historyOffset],
    queryFn: async () =>
      result(
        await api.GET("/api/lists/{list_id}/requests", {
          params: { path, query: { offset: historyOffset, limit: 10 } },
        }),
      ),
  });
  const libraries = useQuery({
    queryKey: ["libraries"],
    queryFn: async () => result(await api.GET("/api/library/libraries")),
  });
  const saved = useQuery({
    queryKey: ["list-request-preview", listId, id],
    enabled: Boolean(id),
    queryFn: async () =>
      result(
        await api.GET("/api/lists/{list_id}/requests/{operation_id}", {
          params: { path: { ...path, operation_id: id! } },
        }),
      ),
    refetchInterval: (query) =>
      ["queued", "running"].includes(query.state.data?.status || "")
        ? 1000
        : false,
  });
  const refresh = () => {
    for (const name of [
      "list-request-history",
      "requests",
      "request-preview",
      "activity",
    ]) {
      void client.invalidateQueries({ queryKey: [name] });
    }
  };
  useEffect(() => {
    if (
      saved.data?.status === "completed" &&
      completed.current !== saved.data.id
    ) {
      completed.current = saved.data.id;
      for (const name of [
        "list-request-history",
        "requests",
        "request-preview",
        "activity",
      ]) {
        void client.invalidateQueries({ queryKey: [name] });
      }
    }
  }, [saved.data, client]);
  const preview = useMutation({
    mutationFn: async () =>
      result(
        await api.POST("/api/lists/{list_id}/requests/preview", {
          params: { path, header: { "idempotency-key": key.current } },
          body: {
            work_ids: selected,
            expected_content_revision: contentRevision,
            specification: spec,
            release_preferences: preferences,
          },
        }),
      ),
    onSuccess: (data) => {
      client.setQueryData(["list-request-preview", listId, data.id], data);
      setId(data.id);
      refresh();
    },
  });
  const submit = useMutation({
    mutationFn: async () =>
      result(
        await api.POST("/api/lists/{list_id}/requests/{operation_id}/submit", {
          params: { path: { ...path, operation_id: id! } },
        }),
      ),
    onSuccess: (data) => {
      client.setQueryData(["list-request-preview", listId, data.id], data);
      refresh();
    },
  });
  const cancel = useMutation({
    mutationFn: async () =>
      result(
        await api.POST("/api/lists/{list_id}/requests/{operation_id}/cancel", {
          params: { path: { ...path, operation_id: id! } },
        }),
      ),
    onSuccess: (data) => {
      client.setQueryData(["list-request-preview", listId, data.id], data);
      refresh();
    },
  });
  const changed = () => {
    key.current = randomUUID();
    preview.reset();
  };
  const value = saved.data;
  const batchMode = value?.specification.mode;
  const canDownloadBatch = canStartDownload(
    session.data?.user.permissions,
    session.data?.user.role,
    batchMode === "ebook" || batchMode === "audio" ? batchMode : undefined,
  );
  const waitingForApproval = value?.records.some((record) =>
    record.targets.some((target) => target.message === requestNames.pending),
  );
  return (
    <section className="panel editor" aria-label="List wanted media">
      <h2>Request books from this list</h2>
      <p className="muted">
        {canDownloadAny
          ? "Choose up to 100 books, check what you already have, then save the media you want. Release selection and download remain separate steps."
          : "Choose up to 100 books, then send the requests for approval. Downloads stay paused until a request is approved."}
      </p>
      {defaults && (
        <p className="muted">
          Media, destinations and download limits start from this list’s saved
          policy. You can change them for this request.
        </p>
      )}
      <Notice
        error={
          preview.error ||
          saved.error ||
          submit.error ||
          cancel.error ||
          history.error ||
          libraries.error
        }
      />
      {!id ? (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            preview.mutate();
          }}
        >
          <fieldset disabled={preview.isPending} className="editor">
            <legend>Select books and media</legend>
            <ListBookPicker
              listId={listId}
              selected={selected}
              onChange={(ids) => {
                setSelected(ids);
                changed();
              }}
              maximum={100}
              label="Find books in this list"
              onValidityChange={setSelectionValid}
              onRevisionChange={setContentRevision}
            />
            <label>
              Media to request
              <select
                value={spec.mode || ""}
                onChange={(event) => {
                  const mode = event.target.value as Spec["mode"];
                  setSpec({
                    ...spec,
                    mode: mode || undefined,
                    preferred_medium: mode === "either" ? "audio" : undefined,
                    ...(mode === "ebook"
                      ? { audio_library_id: null, abridged: null }
                      : {}),
                    ...(mode === "audio" ? { ebook_library_id: null } : {}),
                  });
                  changed();
                }}
              >
                <option value="">Use list or profile media</option>
                {requestBoth && (
                  <option value="either">Either ebook or audiobook</option>
                )}
                {requestBoth && (
                  <option value="both">Both ebook and audiobook</option>
                )}
                {requestEbook && <option value="ebook">Ebook</option>}
                {requestAudio && <option value="audio">Audiobook</option>}
              </select>
            </label>
            {spec.mode === "either" && (
              <label>
                When neither is available
                <select
                  value={spec.preferred_medium || "audio"}
                  onChange={(event) => {
                    setSpec({
                      ...spec,
                      preferred_medium: event.target.value as "ebook" | "audio",
                    });
                    changed();
                  }}
                >
                  <option value="audio">Prefer audiobook</option>
                  <option value="ebook">Prefer ebook</option>
                </select>
              </label>
            )}
            <RequestPreferences
              value={preferences}
              inherited={profile}
              onChange={(value) => {
                setPreferences(value);
                key.current = randomUUID();
              }}
            />
            <button
              className="primary"
              disabled={
                !selected.length || preview.isPending || !selectionValid
              }
            >
              Preview wanted media
            </button>
          </fieldset>
        </form>
      ) : saved.isPending ? (
        <Loading />
      ) : value ? (
        <>
          <h3>
            {media[value.specification.mode]} · {value.records.length} selected{" "}
            {value.records.length === 1 ? "book" : "books"}
          </h3>
          <p role="status">{value.message}</p>
          <EffectiveScope
            specification={value.specification}
            origins={value.release_policy?.scope_origins}
          />
          <p className="muted">
            Current media targets:{" "}
            {Object.entries(value.counts)
              .filter(([, count]) => count)
              .map(
                ([state, count]) =>
                  `${count} ${states[state]?.toLocaleLowerCase() || state}`,
              )
              .join(" · ")}
            . Inventory is checked again when saving.
          </p>
          {value.release_policy && (
            <EffectivePreferences
              preferences={value.release_policy.preferences}
              origins={value.release_policy.origins || {}}
            />
          )}
          {value.specification.language && (
            <p>Required language: {value.specification.language}</p>
          )}
          <DownloadConstraints
            value={value.specification.download_constraints}
          />
          {value.records.map((record) => (
            <article key={record.work_id} className="source-attribution">
              <div>
                {record.issue ? (
                  <strong>{record.title}</strong>
                ) : (
                  <Link to={`/books/${record.work_id}`}>{record.title}</Link>
                )}
                {record.issue ? (
                  <p>{record.issue}</p>
                ) : (
                  record.targets.map((t) => (
                    <p key={t.slot}>
                      {t.message === requestNames.pending
                        ? `${media[t.slot]}: ${requestNames.pending}`
                        : `${media[t.slot]}: ${states[t.state] || t.state} · ${t.message}`}
                    </p>
                  ))
                )}
              </div>
            </article>
          ))}
          <div className="inline-form">
            {["preview", "failed"].includes(value.status) && (
              <button
                className="primary"
                disabled={
                  submit.isPending ||
                  cancel.isPending ||
                  Boolean(value.counts.unresolved)
                }
                onClick={() => submit.mutate()}
              >
                {value.status === "failed"
                  ? canDownloadBatch
                    ? "Retry saving wanted media"
                    : "Retry sending for approval"
                  : canDownloadBatch
                    ? "Save wanted media"
                    : "Send for approval"}
              </button>
            )}
            {!["completed", "cancelled"].includes(value.status) && (
              <button
                disabled={cancel.isPending || submit.isPending}
                onClick={() => cancel.mutate()}
              >
                Cancel this batch
              </button>
            )}
            <button
              disabled={submit.isPending || cancel.isPending}
              onClick={() => {
                setSelected(value.records.map((r) => r.work_id));
                setSpec(value.specification);
                setId(null);
                changed();
                submit.reset();
                cancel.reset();
              }}
            >
              New selection
            </button>
          </div>
          {value.receipt && (
            <p>
              Saved {value.receipt.length} request{" "}
              {value.receipt.length === 1 ? "link" : "links"}. Reopening this
              receipt does not request these books again.{" "}
              {waitingForApproval
                ? "They are ${requestNames.pending}: a download starts once they are approved."
                : // T19-2 (D8): members never pick a release.
                  "They are searched for and downloaded automatically. Open a book to manage its request reasons."}
            </p>
          )}
        </>
      ) : null}
      {history.data?.items.length ? (
        <details>
          <summary>Saved previews and request receipts</summary>
          {history.data.items.map((item) => (
            <p key={item.id}>
              <button
                type="button"
                onClick={() => {
                  setId(item.id);
                  submit.reset();
                  cancel.reset();
                }}
              >
                {item.count} {item.count === 1 ? "book" : "books"} ·{" "}
                {item.status} · {new Date(item.created_at).toLocaleString()}
              </button>
            </p>
          ))}
          <div className="inline-form">
            <button
              disabled={historyOffset === 0}
              onClick={() => setHistoryOffset(Math.max(0, historyOffset - 10))}
            >
              Previous request batches
            </button>
            <button
              disabled={historyOffset + 10 >= history.data.total}
              onClick={() => setHistoryOffset(historyOffset + 10)}
            >
              Next request batches
            </button>
          </div>
        </details>
      ) : null}
    </section>
  );
}
