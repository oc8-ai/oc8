// Publishing the canvas draft and keeping it in this browser until then: the
// version bump, the layout sent along, the publish that lost a race, the
// local autosave with its restore offer, and the warning on leaving.

import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";

import { buildFlowSpec, nextVersion } from "@/components/flows/flow-draft";
import type { Layout } from "@/components/flows/flow-graph";
import {
  clearFlowDraft,
  readFlowDraft,
  sameDraft,
  writeFlowDraft,
} from "@/components/flows/flow-local-draft";
import type { IncomingDraft } from "@/components/flows/use-copilot-flow-draft";
import type { EditorDraft } from "@/components/flows/use-flow-editor";
import { api, ApiError } from "@/lib/api";
import { flowDraftsHeld } from "@/lib/flow-draft-storage";
import { describeFlowRefusal, type FlowRefusal } from "@/lib/flows";
import { usePublishFlow, type FlowListDTO, type FlowVersionDTO } from "@/lib/hooks";
import { useT } from "@/lib/i18n";

/** How long the draft waits after an edit before it is kept locally. */
export const LOCAL_DRAFT_DELAY_MS = 500;

/** The published flow the editor started from; it moves on with each publish. */
export interface PublishedBase {
  semver: string | null;
  versionCount: number;
  /** The stage ids of the current version. */
  ids: string[];
  layout: Layout | null;
}

/** Someone published this version first: `POST /flows` refuses a version a
 *  flow already has with 400 "flow version X already exists" (any 409 is
 *  taken the same way). */
export function isVersionTaken(error: unknown): boolean {
  if (!(error instanceof ApiError)) return false;
  if (error.status === 409) return true;
  const detail = (error.body as { detail?: unknown } | undefined)?.detail;
  return (
    error.status === 400 &&
    typeof detail === "string" &&
    /^flow version .+ already exists$/.test(detail)
  );
}

/** How many later patch versions a publish tries when the one it computed
 *  is taken although the flow has not moved on (an older version has it). */
export const FREE_VERSION_TRIES = 5;

/** The draft's positions, of its own stages only. */
export function layoutOfStages(draft: EditorDraft): Layout {
  const ids = new Set(draft.stages.map((s) => s.id));
  return Object.fromEntries(Object.entries(draft.layout).filter(([id]) => ids.has(id)));
}

export type RestoreOffer = {
  draft: EditorDraft;
  baseSemver: string | null;
  /** The Copilot draft the kept edit started from. */
  copilotDraftId?: string;
};

/** The Copilot draft a restored edit started from, as the editor holds an
 *  opened one: its publish still names it (`copilotDraftId`), so the
 *  triggers it waits with are created. What it was made on is not kept. */
function keptCopilot(kept: RestoreOffer): IncomingDraft | null {
  return kept.copilotDraftId
    ? { id: kept.copilotDraftId, draft: kept.draft, baseSemver: null, triggers: [] }
    : null;
}

/** A Copilot draft and a kept one: which to open is the person's choice. */
export type DraftChoice = { kept: RestoreOffer; incoming: IncomingDraft };

export function useFlowPublish({
  flowId,
  draft,
  initialBase,
  draftKey,
  agentName,
  restore,
  incoming = null,
  load,
  onPublished,
}: {
  /** The flow being edited; null for a new one. */
  flowId: string | null;
  draft: EditorDraft;
  initialBase: PublishedBase;
  /** Where the draft is kept in this browser; null keeps nothing. */
  draftKey: string | null;
  agentName: (id: string) => string;
  /** Put a kept draft back into the editor. */
  restore: (draft: EditorDraft) => void;
  /** A Copilot draft to open over the flow as it opened. */
  incoming?: IncomingDraft | null;
  /** Open a draft as one undoable change. */
  load?: (draft: EditorDraft) => void;
  /** A publish made another flow (a new one, or "Save as new flow"). */
  onPublished?: (flowId: string) => void;
}) {
  const t = useT();
  const qc = useQueryClient();
  const publish = usePublishFlow();
  const [base, setBase] = useState(initialBase);
  // The draft as last opened or published: what "unpublished changes" means.
  const [loaded, setLoaded] = useState(draft);
  const [refusal, setRefusal] = useState<FlowRefusal | null>(null);
  const [collision, setCollision] = useState(false);
  const [offer, setOffer] = useState<RestoreOffer | null>(null);
  const [checked, setChecked] = useState(draftKey === null && !incoming);
  const [choice, setChoice] = useState<DraftChoice | null>(null);
  // The Copilot draft opened, until published: its base may be stale.
  const [copilot, setCopilot] = useState<IncomingDraft | null>(null);
  // A published stage's move is saved to the flow by itself: not a change
  // to publish, keep or warn about.
  const dirty = useMemo(() => !sameDraft(draft, loaded, base.ids), [draft, loaded, base.ids]);
  const version = flowId ? nextVersion(base.semver, base.versionCount) : "1.0.0";

  // What leaving the page keeps: read by the unload and unmount handlers.
  const latest = useRef({
    dirty,
    draft,
    semver: base.semver,
    held: false,
    copilotId: undefined as string | undefined,
  });
  useEffect(() => {
    latest.current = {
      dirty,
      draft,
      semver: base.semver,
      held: offer !== null || choice !== null || !checked,
      copilotId: copilot?.id,
    };
  }, [dirty, draft, base.semver, offer, choice, checked, copilot]);

  // A draft kept from before: offered once the editor is open (after
  // mounting: the server never sees this browser's storage). With a Copilot
  // draft to open as well, the person picks one; neither is overwritten
  // until then.
  useEffect(() => {
    let kept = draftKey ? readFlowDraft(draftKey) : null;
    if (draftKey && kept && sameDraft(kept.draft, loaded, base.ids)) {
      clearFlowDraft(draftKey);
      kept = null;
    }
    if (incoming) {
      // Kept as it was opened (a reload before the param was dropped).
      if (kept && !sameDraft(kept.draft, incoming.draft, base.ids)) {
        setChoice({ kept, incoming });
      } else {
        load?.(incoming.draft);
        setCopilot(incoming);
      }
    } else if (kept) setOffer(kept);
    setChecked(true);
    // Read once per key: `loaded` is the draft as the editor opened.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draftKey]);

  // Keep the edit a moment after it was made; nothing while the offer to
  // restore an older one (or the choice between it and a Copilot draft) is
  // open, which would overwrite it.
  useEffect(() => {
    if (!draftKey || !checked || offer || choice) return;
    const timer = setTimeout(() => {
      if (dirty) writeFlowDraft(draftKey, draft, base.semver, copilot?.id);
      else clearFlowDraft(draftKey);
    }, LOCAL_DRAFT_DELAY_MS);
    return () => clearTimeout(timer);
  }, [draftKey, checked, offer, choice, dirty, draft, base.semver, copilot]);

  // Leaving with unpublished changes: keep them now, and ask the browser to
  // warn. `leaving` lets the editor's own reload through.
  const leaving = useRef(false);
  useEffect(() => {
    function onBeforeUnload(event: BeforeUnloadEvent) {
      const now = latest.current;
      // Signed out: the drafts are gone and the page is on its way out.
      if (!now.dirty || leaving.current || flowDraftsHeld()) return;
      if (draftKey && !now.held) writeFlowDraft(draftKey, now.draft, now.semver, now.copilotId);
      event.preventDefault();
      // Older browsers show the warning only with a return value.
      event.returnValue = "";
    }
    window.addEventListener("beforeunload", onBeforeUnload);
    return () => window.removeEventListener("beforeunload", onBeforeUnload);
  }, [draftKey]);
  useEffect(
    () => () => {
      const now = latest.current;
      if (draftKey && now.dirty && !now.held)
        writeFlowDraft(draftKey, now.draft, now.semver, now.copilotId);
    },
    [draftKey],
  );

  const restoreKept = useCallback(() => {
    if (!offer) return;
    restore(offer.draft);
    setCopilot(keptCopilot(offer));
    setOffer(null);
  }, [offer, restore]);

  const discardKept = useCallback(() => {
    if (draftKey) clearFlowDraft(draftKey);
    setOffer(null);
  }, [draftKey]);

  /** Open the Copilot draft; the kept one is replaced as the edit is kept. */
  const chooseCopilot = useCallback(() => {
    if (!choice) return;
    load?.(choice.incoming.draft);
    setCopilot(choice.incoming);
    setChoice(null);
  }, [choice, load]);

  /** Open the kept draft instead of the Copilot's. */
  const chooseKept = useCallback(() => {
    if (!choice) return;
    restore(choice.kept.draft);
    setCopilot(keptCopilot(choice.kept));
    setChoice(null);
  }, [choice, restore]);

  /** The Copilot draft was made on a version the flow has moved on from. */
  const copilotStale =
    copilot && copilot.baseSemver !== null && copilot.baseSemver !== base.semver
      ? { made: copilot.baseSemver, now: base.semver }
      : null;

  /** Whether the flow is still at the version the editor started from (a
   *  taken version is then not someone else's publish, and a reload would
   *  compute it again). False when the flows cannot be read. */
  const unchanged = useCallback(async (): Promise<boolean> => {
    try {
      const flows = await qc.fetchQuery({
        queryKey: ["flows"],
        queryFn: () => api.get<FlowListDTO[]>("/flows"),
        staleTime: 0,
      });
      const now = flows.find((f) => f.id === flowId);
      return (
        now !== undefined &&
        now.semver === base.semver &&
        (now.versionCount ?? 1) === base.versionCount
      );
    } catch {
      return false;
    }
  }, [qc, flowId, base.semver, base.versionCount]);

  /** Publish the draft: as the flow's next version, or (`asNew`) as a new
   *  flow with that id at 1.0.0. */
  const run = useCallback(
    async (asNew?: string) => {
      setRefusal(null);
      setCollision(false);
      const id = asNew ?? draft.id;
      const layout = layoutOfStages(draft);
      // A new version names its flow; a new flow and "Save as new flow" do not.
      const onto = flowId && !asNew ? flowId : undefined;
      const attempt = (semver: string) =>
        publish.mutateAsync({
          spec: buildFlowSpec({ ...draft, id }, semver),
          layout,
          flowId: onto,
          copilotDraftId: copilot?.id,
        });
      let created;
      try {
        created = await attempt(asNew ? "1.0.0" : version);
      } catch (error) {
        if (isVersionTaken(error) && flowId && !asNew) {
          // Keep this edit at once (another tab's publish may have cleared it).
          if (draftKey) writeFlowDraft(draftKey, draft, base.semver, copilot?.id);
          if (!(await unchanged())) {
            // Someone published meanwhile: say how to see theirs.
            setCollision(true);
            return;
          }
          // Nobody did: an older version holds the one computed. Take the
          // next free patch version.
          let semver = version;
          let last: unknown = error;
          for (let i = 0; i < FREE_VERSION_TRIES && created === undefined; i++) {
            semver = nextVersion(semver, 0);
            try {
              created = await attempt(semver);
            } catch (retryError) {
              last = retryError;
              if (!isVersionTaken(retryError)) break;
            }
          }
          if (created === undefined) {
            setRefusal(describeFlowRefusal(last, t, agentName));
            return;
          }
        } else if (isVersionTaken(error)) {
          setRefusal({
            message: t(
              "A flow with this id already exists. Choose another id.",
              "Einen Flow mit dieser ID gibt es schon. Wähle eine andere ID.",
            ),
            lines: [],
          });
          return;
        } else {
          setRefusal(describeFlowRefusal(error, t, agentName));
          return;
        }
      }
      const done = created;
      toast.success(
        t(`Published version ${done.semver}`, `Version ${done.semver} veröffentlicht`),
        { description: done.name },
      );
      announceCopilotTriggers(done.copilotTriggers ?? [], t);
      if (draftKey) clearFlowDraft(draftKey);
      latest.current = { ...latest.current, dirty: false };
      setLoaded(draft);
      setCopilot(null);
      if (flowId && !asNew) {
        setBase((b) => ({
          semver: done.semver,
          versionCount: b.versionCount + 1,
          ids: draft.stages.map((s) => s.id),
          layout,
        }));
      } else {
        onPublished?.(done.flowId);
      }
    },
    [
      draft,
      version,
      publish,
      t,
      draftKey,
      flowId,
      onPublished,
      base.semver,
      agentName,
      unchanged,
      copilot,
    ],
  );

  const reload = useCallback(() => {
    leaving.current = true;
    window.location.reload();
  }, []);

  return {
    base,
    version,
    dirty,
    publishing: publish.isPending,
    publish: () => run(),
    saveAsNew: (id: string) => run(id),
    refusal,
    collision,
    reload,
    offer,
    restoreKept,
    discardKept,
    choice,
    chooseCopilot,
    chooseKept,
    copilotStale,
    /** The triggers the opened Copilot draft's publish creates. */
    copilotTriggers: copilot?.triggers ?? [],
  };
}

/** What a publish did with the Copilot draft's triggers. */
function announceCopilotTriggers(
  triggers: NonNullable<FlowVersionDTO["copilotTriggers"]>,
  t: ReturnType<typeof useT>,
) {
  const created = triggers.filter((tr) => tr.status === "created").length;
  if (created > 0) {
    toast.success(
      created === 1
        ? t("1 trigger created, switched off", "1 Auslöser angelegt, ausgeschaltet")
        : t(
            `${created} triggers created, switched off`,
            `${created} Auslöser angelegt, ausgeschaltet`,
          ),
      {
        description:
          created === 1
            ? t("Switch it on under Starts.", "Schalte ihn unter „Startet durch“ ein.")
            : t("Switch them on under Starts.", "Schalte sie unter „Startet durch“ ein."),
      },
    );
  }
  const missed = triggers.filter((tr) => tr.status !== "created");
  if (missed.length > 0) {
    toast.warning(
      t(
        `${missed.length} trigger(s) could not be created`,
        `${missed.length} Auslöser konnten nicht angelegt werden`,
      ),
      {
        description: missed
          .map((tr) => `${tr.name ?? `#${tr.index + 1}`}: ${tr.reason ?? tr.message ?? ""}`)
          .join("; "),
      },
    );
  }
}
