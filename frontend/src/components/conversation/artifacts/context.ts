// Which artifact is open beside the conversation, shared by the cards in the
// answers (they open it, and keep a live one current while it streams) and
// the panel. Provided by the conversation; without it, answers show their
// blocks inline as before.

import {
  createContext,
  useCallback,
  useContext,
  useMemo,
  useState,
  useSyncExternalStore,
} from "react";

import { usePreviewSettings } from "@/lib/preview-settings";

import type { AssistantTurnModel, TurnModel } from "../types";
import { artifactsOnPath, versionsOf, type Artifact } from "./extract";

export type ArtifactsState = {
  /** The open artifact's id, or null. */
  openId: string | null;
  /** Open `artifact` in the panel (or bring it to the front). */
  open: (artifact: Artifact) => void;
  /** A newer state of the open artifact while its answer streams. */
  sync: (artifact: Artifact) => void;
};

export const ArtifactsContext = createContext<ArtifactsState | null>(null);

export function useArtifacts(): ArtifactsState | null {
  return useContext(ArtifactsContext);
}

/** Under this width the panel is a sheet over the chat. */
const SHEET_QUERY = "(max-width: 1023px)";

function subscribeSheet(onChange: () => void): () => void {
  if (typeof window.matchMedia !== "function") return () => undefined;
  const mql = window.matchMedia(SHEET_QUERY);
  mql.addEventListener("change", onChange);
  return () => mql.removeEventListener("change", onChange);
}

function belowPanelWidth(): boolean {
  return typeof window.matchMedia === "function" && window.matchMedia(SHEET_QUERY).matches;
}

/** Whether the viewport is too narrow for the panel beside the chat. */
export function usePanelAsSheet(): boolean {
  return useSyncExternalStore(subscribeSheet, belowPanelWidth, () => false);
}

/** The id a live answer's artifacts are numbered under, until it is saved. */
export function liveArtifactsId(runId: string): string {
  return `run:${runId}`;
}

/** The answer an assistant turn shows by default: the variant on the visible
 *  branch, else the newest. */
function shownVariant(turn: AssistantTurnModel) {
  return (
    (turn.selectedId && turn.variants.find((v) => v.id === turn.selectedId)) ||
    turn.variants[turn.variants.length - 1]
  );
}

function sameArtifact(a: Artifact, b: Artifact): boolean {
  return a.id === b.id && a.source === b.source && a.closed === b.closed && a.title === b.title;
}

/** Whether a preview may run its scripts, and if not, why:
 *  - "scripts": a saved answer without restricted content, scripts allowed
 *    (a preview still starts without them, see `previewScripts`);
 *  - "restricted": the answer holds restricted content;
 *  - "unsaved": a live answer (or one no longer in the chat) -- whether it
 *    is restricted is known once it is saved;
 *  - "off": an admin turned scripts in previews off;
 *  - "unknown": that setting could not be read (fail closed);
 *  - "pending": it is still loading. */
/** How long a failing refresh may lean on the setting read before it. */
const STALE_AFTER = 10 * 60_000;

export type PreviewMode = "scripts" | "restricted" | "unsaved" | "off" | "unknown" | "pending";

/** The tenant's script setting as the query hook gives it. */
export type PreviewSettingsState = {
  data?: { runScripts: boolean };
  isError: boolean;
  dataUpdatedAt?: number;
  errorUpdatedAt?: number;
};

/** Whether a saved answer counts as restricted: one that does not say (an
 *  older server) does. */
export function isRestrictedAnswer(message: { restricted?: boolean }): boolean {
  return message.restricted !== false;
}

/** How an answer's scripts may run (previews and Run Python): the tenant's
 *  setting first -- off, unreadable, or failing to refresh for STALE_AFTER
 *  fails closed -- then whether the answer is restricted (`restricted`
 *  undefined: not saved, or not in the chat). */
export function previewMode(
  settings: PreviewSettingsState,
  restricted: boolean | undefined,
): PreviewMode {
  // A failed refresh keeps the last value it read, for STALE_AFTER at most.
  const outdated =
    settings.isError &&
    (settings.errorUpdatedAt ?? 0) - (settings.dataUpdatedAt ?? 0) > STALE_AFTER;
  if (settings.data?.runScripts === false) return "off";
  if (!settings.data || outdated) return settings.isError ? "unknown" : "pending";
  if (restricted === undefined) return "unsaved";
  return restricted ? "restricted" : "scripts";
}

/** Whether a preview runs its scripts now: only where they are allowed
 *  (`mode`, from `previewMode`) and the person asked for them (`asked`,
 *  Run scripts in the panel). Previews start without scripts. */
export function previewScripts(mode: PreviewMode, asked: boolean): boolean {
  return mode === "scripts" && asked;
}

/** The conversation's panel state: what is open, its versions on the
 *  current message path, how its preview may run, and the context the
 *  cards read. The tenant's script setting is read once a preview opens
 *  and again every minute while one is open; one that cannot be read
 *  counts as off (fail closed), and so does the last one read when the
 *  refreshes have failed for STALE_AFTER.
 *
 *  Whether the open preview runs its scripts is the person's choice
 *  (`setScriptsOn`), for that artifact version only and in memory only: it
 *  is forgotten when another artifact or version opens, in another chat,
 *  on a reload, and as soon as scripts are not allowed for it any more
 *  (they must be asked for again). */
export function useArtifactsPanel(sessionId: string | null, turns: TurnModel[]) {
  const [picked, setPicked] = useState<Artifact | null>(null);
  // Another chat starts with the panel closed.
  const [seenSession, setSeenSession] = useState(sessionId);
  if (seenSession !== sessionId) {
    setSeenSession(sessionId);
    setPicked(null);
  }
  const path = useMemo(
    () =>
      turns.flatMap((turn) => {
        if (turn.kind !== "assistant") return [];
        const shown = shownVariant(turn);
        return shown ? [shown] : [];
      }),
    [turns],
  );
  const onPath = useMemo(() => artifactsOnPath(path), [path]);
  // The picked artifact as the path has it now; a live one, once its answer
  // is saved, is the saved answer's artifact at the same place.
  let current = picked;
  if (picked) {
    const landed = path.find((m) => m.runId && liveArtifactsId(m.runId) === picked.messageId);
    const id = landed ? `${landed.id}:${picked.id.slice(picked.messageId.length + 1)}` : picked.id;
    current = onPath.find((a) => a.id === id) ?? picked;
  }
  const versions = current ? versionsOf(current, onPath) : [];
  const settings = usePreviewSettings(picked !== null);
  const messageId = current?.messageId;
  let found: boolean | undefined;
  if (messageId) {
    for (const turn of turns) {
      if (turn.kind !== "assistant") continue;
      const message = turn.variants.find((v) => v.id === messageId);
      if (message) found = isRestrictedAnswer(message);
    }
  }
  const mode = previewMode(settings, found);
  // The artifact version the person ran scripts for, if any.
  const [scriptsFor, setScriptsFor] = useState<string | null>(null);
  const openId = current?.id ?? null;
  if (scriptsFor !== null && (scriptsFor !== openId || mode !== "scripts")) {
    setScriptsFor(null);
  }
  const scriptsOn = previewScripts(mode, scriptsFor !== null && scriptsFor === openId);
  const setScriptsOn = useCallback((on: boolean) => setScriptsFor(on ? openId : null), [openId]);
  const open = useCallback((artifact: Artifact) => setPicked(artifact), []);
  const sync = useCallback(
    (artifact: Artifact) =>
      setPicked((prev) =>
        prev && prev.id === artifact.id && !sameArtifact(prev, artifact) ? artifact : prev,
      ),
    [],
  );
  const close = useCallback(() => setPicked(null), []);
  const context = useMemo<ArtifactsState>(() => ({ openId, open, sync }), [openId, open, sync]);
  return { current, versions, mode, scriptsOn, setScriptsOn, context, open, close };
}
