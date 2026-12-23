import { coverImage, coverImageSet } from "../coverImages";
import { useState } from "react";
import { BookOpen, Check, Headphones, Star } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import QuickAdd from "./QuickAdd";
import { api, result, type Auth } from "../api/client";
import type { Work } from "../api/client";
import { useDisplayPreferences } from "../displayPreferences";
import { canStartDownload } from "../permissions";
import { QUICK_ADD_AUDIOBOOKS } from "../quickAddMedia";
import { requestNames } from "../statusNames";

type Props = {
  providerBook?: { provider: string; external_id: string };
  actions?: boolean;
  title: string;
  cover?: string | null;
  work?: Work | null;
  medium?: "any" | "ebook" | "audio";
  rating?: number | null;
  detail?: boolean;
};
export default function BookCover({
  title,
  providerBook,
  actions = true,
  cover,
  work,
  medium = "any",
  rating,
  detail = false,
}: Props) {
  const display = useDisplayPreferences();
  const { data: session } = useQuery<Auth | null>({
    queryKey: ["session"],
    enabled: false,
  });
  const canDownload = canStartDownload(
    session?.user.permissions,
    session?.user.role,
    !QUICK_ADD_AUDIOBOOKS
      ? "ebook"
      : medium === "ebook" || medium === "audio"
        ? medium
        : undefined,
  );
  const canAdd =
    actions &&
    providerBook?.provider !== "audible" &&
    canDownload &&
    !!session &&
    !!(work || providerBook) &&
    !(
      work?.availability.ebook &&
      (work.availability.audio || !QUICK_ADD_AUDIOBOOKS)
    );
  async function resolveWork() {
    let book = providerBook!;
    if (book.provider === "goodreads" || book.provider === "curation") {
      const resolved = result(
        await api.GET(
          book.provider === "goodreads"
            ? "/api/discovery/goodreads/{external_id}"
            : "/api/discovery/curation/{external_id}",
          {
            params: { path: { external_id: book.external_id } },
          },
        ),
      );
      if (resolved.entry.work) return resolved.entry.work.id;
      if (!resolved.match.book)
        throw new Error(
          resolved.match.reason ||
            "Open this book to choose a matching edition.",
        );
      book = resolved.match.book;
    }
    if (
      book.provider !== "hardcover" &&
      book.provider !== "openlibrary" &&
      book.provider !== "custom"
    )
      throw new Error("Open this book to choose a supported catalog edition.");
    return result(
      await api.POST("/api/metadata/books/{provider}/{external_id}/import", {
        params: {
          path: { provider: book.provider, external_id: book.external_id },
        },
      }),
    ).id;
  }
  const [failed, setFailed] = useState<string[]>([]);
  const [nonPortrait, setNonPortrait] = useState<string[]>([]);
  const availability = work?.availability;
  const format = medium === "any" ? "ebook" : medium;
  const primaryVersion =
    format === "audio"
      ? availability?.primary_audio_version_id
      : availability?.primary_ebook_version_id;
  const libraryCover =
    availability?.owned && work
      ? `/api/catalog/works/${work.id}/cover?medium=${format}${primaryVersion ? `&version=${encodeURIComponent(primaryVersion)}` : ""}`
      : null;
  const shape =
    medium === "any"
      ? display.defaultShape
      : format === "audio"
        ? display.audioShape
        : display.ebookShape;
  const selectedEdition =
    format === "audio"
      ? availability?.primary_audio_selected
      : availability?.primary_ebook_selected;
  const candidates = (
    detail || selectedEdition
      ? [libraryCover, work?.cover_url, cover]
      : [work?.cover_url, cover, libraryCover]
  ).filter((url): url is string => !!url && !failed.includes(url));
  const src =
    shape === "portrait"
      ? candidates.find((url) => !nonPortrait.includes(url)) || candidates[0]
      : candidates[0];
  // T44: only a format that is in the library, whole or in part, has an icon. A missing one
  // is simply absent, so nothing depends on telling two colours apart.
  const formats = (["ebook", "audio"] as const)
    .map((kind) => {
      const owned = !!availability?.[kind];
      return {
        kind,
        owned,
        versions:
          availability?.[
            kind === "audio" ? "audio_versions" : "ebook_versions"
          ] || 0,
        stale: availability?.[kind === "audio" ? "audio_stale" : "ebook_stale"],
        partial:
          !owned && availability?.parts_medium === kind
            ? {
                owned: availability.parts_owned,
                total: availability.parts_total,
              }
            : null,
      };
    })
    .filter((format) => format.owned || format.partial);
  return (
    <div
      className={`book-cover cover-${shape}`}
      tabIndex={canAdd ? 0 : undefined}
      aria-label={canAdd ? `Download options for ${title}` : undefined}
    >
      {src ? (
        <img
          src={coverImage(src, detail ? 1200 : 320)}
          srcSet={detail ? undefined : coverImageSet(src)}
          decoding="async"
          alt={`Cover of ${title}`}
          loading={detail ? "eager" : "lazy"}
          referrerPolicy="no-referrer"
          onError={() => setFailed((old) => [...old, src])}
          onLoad={(event) => {
            const image = event.currentTarget;
            if (
              shape === "portrait" &&
              image.naturalWidth / image.naturalHeight > 0.85
            ) {
              setNonPortrait((old) =>
                old.includes(src) ? old : [...old, src],
              );
            }
          }}
        />
      ) : (
        <div className="type-cover">
          <BookOpen size={28} aria-hidden="true" />
          <span>{title}</span>
          <small>Cover unavailable</small>
        </div>
      )}
      {canAdd && (
        <QuickAdd
          key={
            work?.id || `${providerBook?.provider}:${providerBook?.external_id}`
          }
          workId={work?.id}
          resolveWork={resolveWork}
          coverFormats={{
            ebook: !!availability?.ebook,
            audio: !!availability?.audio,
          }}
        />
      )}
      {availability?.owned && (
        <span
          className="cover-owned"
          role="img"
          aria-label={
            availability.stale
              ? `${requestNames.library} · last known availability`
              : requestNames.library
          }
          title={
            availability.stale
              ? `${requestNames.library} · last known availability`
              : requestNames.library
          }
        >
          <Check size={15} aria-hidden="true" />
          <span className="sr-only">{requestNames.library}</span>
        </span>
      )}
      {formats.length > 0 && (
        <div className="cover-formats">
          {formats.map(({ kind, owned, partial, versions, stale }) => {
            const Icon = kind === "audio" ? Headphones : BookOpen;
            const label = `${kind === "audio" ? "Audiobook" : "Ebook"}: ${owned ? (stale ? `${requestNames.library} (last known)` : requestNames.library) : `${partial!.owned} of ${partial!.total} parts ${requestNames.library.toLowerCase()}`}`;
            return (
              <span
                key={kind}
                className={`cover-format ${owned ? "is-owned" : "is-partial"} ${owned && versions > 1 ? "has-versions" : ""}`}
                role="img"
                aria-label={label}
                title={versions > 1 ? `${label} · ${versions} versions` : label}
              >
                <Icon size={15} aria-hidden="true" />
                {owned && versions > 1 && (
                  <small aria-hidden="true">+{versions - 1}</small>
                )}
                {partial && (
                  <small aria-hidden="true">
                    {partial.owned}/{partial.total}
                  </small>
                )}
              </span>
            );
          })}
        </div>
      )}
      {rating != null && (
        <span className="cover-rating" title="Average rating">
          <Star size={12} aria-hidden="true" />
          {rating.toFixed(1)}
        </span>
      )}
    </div>
  );
}
