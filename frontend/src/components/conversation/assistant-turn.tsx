// No bubble, full column width. Top to bottom: thought, steps, the answer
// (before its first word, the breathing presence line; while it streams, a
// soft dot after the last word), cards, sources, then actions (spec §2.1).
import { useEffect, useRef, useState, type ReactNode } from "react";
import {
  Check,
  ChevronLeft,
  ChevronRight,
  Copy,
  RotateCcw,
  ThumbsDown,
  ClipboardCheck,
  ThumbsUp,
} from "lucide-react";

import { useChatSlot } from "@/edition/composition";
import { MessageActions, MessageParts } from "@/edition/slots";
import { CitedSources } from "@/components/cited";
import { RunComponents } from "@/components/run-record-card";
import { AccessRefusedNotice } from "@/components/connections/access-refused-notice";
import { SystemChangedNotice } from "@/components/connections/system-changed-notice";
import { ConnectionRequiredNotice } from "@/components/connections/connection-required-notice";
import { ToolNotices } from "@/components/connections/tool-notices";
import { ToolDeniedNotice } from "@/components/connections/tool-denied-notice";
import { ContentWithheld } from "@/components/data-rights/content-withheld";
import { AgentTestCaseForm, Modal } from "@/components/agent-tests-tab";
import { useMessageFeedback, useTurnRun } from "@/lib/conversation-api";
import { useAgent } from "@/lib/hooks-agent-detail";
import { useGovernance, useMayManageAgent } from "@/lib/governance-hooks";
import { sourcesOf, useChatMessages, type RunActivityDTO } from "@/lib/hooks-chat";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

import { ActionButton } from "./action-button";
import { liveArtifactsId } from "./artifacts/context";
import { isEmptyReply } from "./empty-reply";
import { Sources } from "./sources";
import { StepList } from "./step-list";
import { withoutInternalNotes } from "./internal-notes";
import { StreamingText } from "./streaming-text";
import { ThinkingPresence } from "./thinking-presence";
import { ThoughtDisclosure, thoughtOf } from "./thought-disclosure";
import type { AssistantTurnModel } from "./types";
import { useMinVisible } from "./use-min-visible";
import { useObjectNavigation } from "./use-object-navigation";
import { ReadAloudButton } from "./voice/read-aloud-button";

const TERMINAL = new Set(["done", "failed", "interrupted"]);
/** A run in these states is waiting on a person, not working: the turn shows
 *  the question or the approval, never "Thinking …". */
const WAITING_ON_PERSON = new Set(["waiting_for_input", "waiting_for_approval"]);
/** The breathing mark stays at least this long once shown, so an answer
 *  whose first word comes right away does not flash it for a frame. */
export const PRESENCE_MIN_MS = 400;

/** After the viewer's own thumbs-down: turn the question this answer replied to
 *  into a test case of the agent that answered. Rendered only once the viewer
 *  rated down, so the agent and the transcript are looked up only then. Nothing
 *  is saved until the form is confirmed. */
function UseAsTestCase({
  agentId,
  sessionId,
  messageId,
  replyToId,
}: {
  agentId: string;
  sessionId: string | null;
  messageId: string;
  replyToId: string | null;
}) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const { data: agent } = useAgent(agentId);
  const mayManageDept = useMayManageAgent()(agent?.departmentId);
  // The owner of a personal agent writes it without agent:manage: their seat in
  // that department carries ownerPermissions (backend authorize_agent_write).
  const { data: governance } = useGovernance();
  const ownsIt = !!governance?.seats?.some(
    (s) => s.departmentId === agent?.departmentId && !!s.ownerPermissions?.length,
  );
  const mayManage = !agent?.contentHidden && (mayManageDept || ownsIt);
  const { data: messages } = useChatMessages(sessionId);
  const question = messages?.find((m) => m.id === replyToId && m.role === "user")?.content;
  if (!mayManage || !question) return null;
  return (
    <>
      <ActionButton
        label={t("Use as test case", "Als Testfall übernehmen")}
        onClick={() => setOpen(true)}
      >
        <ClipboardCheck className="size-4" />
      </ActionButton>
      {open && (
        <Modal title={t("New test case", "Neuer Testfall")} onClose={() => setOpen(false)}>
          <AgentTestCaseForm
            agentId={agentId}
            initial={{ title: question.slice(0, 80), input: question }}
            source="feedback"
            sourceMessageId={messageId}
            onSaved={() => setOpen(false)}
            onCancel={() => setOpen(false)}
          />
        </Modal>
      )}
    </>
  );
}

export function AssistantTurn({
  sessionId,
  turn,
  run: suppliedRun,
  trigger,
  cards,
  footer,
  readOnly = false,
  noFeedback = false,
  labelsOnly = false,
  fromOscar = false,
  onRegenerate,
  onSelectVariant,
}: {
  sessionId: string | null;
  turn: AssistantTurnModel;
  run?: RunActivityDTO;
  trigger?: ReactNode;
  cards?: ReactNode;
  footer?: ReactNode;
  readOnly?: boolean;
  /** No rating: a temporary chat keeps none (the server refuses it). */
  noFeedback?: boolean;
  /** A colleague's run: steps as labels only (see StepList). */
  labelsOnly?: boolean;
  /** The chat is with Oscar (the tenant Assistant), not another agent. */
  fromOscar?: boolean;
  onRegenerate?: (replyToId: string) => void;
  /** In a message tree: make this variant the visible branch (PUT …/leaf). */
  onSelectVariant?: (messageId: string) => void;
}) {
  const t = useT();
  const total = turn.variants.length + (turn.liveRunId ? 1 : 0);
  const [picked, setPicked] = useState<number | null>(null);
  // A new answer (a regenerate starting, or one landing) is what the user
  // asked for: show it, even if they had paged back to an older one.
  useEffect(() => {
    setPicked(null);
  }, [total, turn.liveRunId, turn.selectedId]);
  // In a tree the visible branch decides which variant shows; a run still
  // writing a new one is shown until it lands.
  const treeIndex = turn.selectedId ? turn.variants.findIndex((v) => v.id === turn.selectedId) : -1;
  const defaultIndex = treeIndex >= 0 && !turn.liveRunId ? treeIndex : total - 1;
  const index = picked === null ? defaultIndex : Math.min(picked, total - 1);
  function pick(next: number) {
    setPicked(next);
    const variant = turn.variants[next];
    if (variant && onSelectVariant && turn.selectedId) onSelectVariant(variant.id);
  }
  const showingLive = !!turn.pending || (turn.liveRunId !== null && index === turn.variants.length);
  const message = showingLive ? null : (turn.variants[index] ?? null);
  const runId = showingLive ? turn.liveRunId : (message?.runId ?? null);
  const { data: fetchedRun } = useTurnRun(suppliedRun ? null : sessionId, runId);
  const run = suppliedRun ?? fetchedRun;
  const live = showingLive && !!run && !TERMINAL.has(run.state);
  // The server left this answer's content out for this reader.
  const withheld = !!(message ? message.contentHidden : run?.contentHidden);
  // The buttons under the answer exist once the run is over and there is an
  // answer (or other answers to page to); the row fades in with them.
  const hasActions = !live && (!!message || total > 1);
  // Room is kept for the row while an answer is still to come: the run is
  // writing, not loaded yet, or done and its message is on its way. A run
  // that failed or was interrupted brings none, so it gives the room back.
  const answerExpected = !run || !TERMINAL.has(run.state) || run.state === "done";
  // A run that is not a chat turn (a timeline run) has no answer message:
  // once it has ended, its output is the answer.
  // The harness's own notes about how the run ended never show (see
  // internal-notes.ts).
  const answer = withoutInternalNotes(
    message
      ? message.content
      : run?.liveAnswer || (run && TERMINAL.has(run.state) ? (run.output ?? "") : ""),
  );
  const thought = run ? thoughtOf(run) : { text: null, seconds: null };
  // The live turn before its first word -- including the moment before its
  // run has loaded and an isolated run's workspace start.
  const awaitingFirstWord =
    showingLive &&
    !answer &&
    (!run || (!TERMINAL.has(run.state) && !WAITING_ON_PERSON.has(run.state)));
  const presence = useMinVisible(awaitingFirstWord, PRESENCE_MIN_MS);
  // The first words wait while the mark finishes its minimum, then catch up.
  const holdText = presence && !awaitingFirstWord;
  // Copied and rated belong to the answer on screen, not to the turn.
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [ratings, setRatings] = useState<Record<string, "up" | "down">>({});
  const copied = !!message && copiedId === message.id;
  const rating = message ? (ratings[message.id] ?? null) : null;
  const article = useRef<HTMLElement>(null);
  const [highlighted, setHighlighted] = useState<number | null>(null);
  const feedback = useMessageFeedback(sessionId);
  const openObject = useObjectNavigation();
  const sources = sourcesOf(message);
  // An edition that draws `sources` itself replaces the core list.
  const partRenderers = useChatSlot("messageParts");
  const editionSources = partRenderers.some((r) => r.type === "sources");
  const components = message ? message.renderedComponents : (run?.components ?? []);
  const noAnswer =
    !withheld &&
    isEmptyReply(message) &&
    !run?.connectionRequired &&
    !run?.toolDenied &&
    !run?.accessRefused &&
    !run?.systemChanged &&
    run?.state !== "interrupted";

  function toSource(n: number) {
    setHighlighted(n);
    // In this answer: every one has a source 1.
    const entry = article.current?.querySelector<HTMLElement>(`[id="source-${n}"]`);
    entry?.scrollIntoView({ block: "nearest" });
    entry?.focus({ preventScroll: true });
  }

  function copy() {
    if (!message) return;
    const id = message.id;
    // navigator.clipboard is undefined outside a secure context.
    if (!navigator.clipboard) return;
    navigator.clipboard
      .writeText(answer)
      .then(() => {
        setCopiedId(id);
        setTimeout(() => setCopiedId((current) => (current === id ? null : current)), 1500);
      })
      .catch(() => undefined);
  }

  const [feedbackFailed, setFeedbackFailed] = useState<string | null>(null);
  function rate(value: "up" | "down") {
    if (!message) return;
    const id = message.id;
    const before = ratings[id];
    setFeedbackFailed(null);
    setRatings((prev) => ({ ...prev, [id]: value }));
    feedback.mutate(
      { messageId: id, rating: value },
      {
        // A failed save reverts the control and says so (DESIGN.md, Error).
        onError: () => {
          setRatings((prev) => {
            const next = { ...prev };
            if (before) next[id] = before;
            else delete next[id];
            return next;
          });
          setFeedbackFailed(id);
        },
      },
    );
  }

  return (
    <article ref={article} className="turn-in space-y-2" aria-label={t("Answer", "Antwort")}>
      {trigger}
      {!withheld && (
        <ThoughtDisclosure live={live && !answer} text={thought.text} seconds={thought.seconds} />
      )}
      {run && !withheld && <StepList run={run} labelsOnly={labelsOnly} />}
      {/* Before the first word: the breathing mark and what the run is doing
          now -- "Thinking …", the current step, or an isolated run's
          workspace start. Gone the moment text arrives. */}
      {presence && <ThinkingPresence run={run ?? null} fromOscar={fromOscar} />}
      {withheld && <ContentWithheld because={message?.hiddenBecause} />}
      <StreamingText
        text={holdText || withheld ? "" : answer}
        streaming={live || holdText}
        // Only a saved answer's links are checked and can be clickable: the
        // streamed text, even once its stream ended, waits for the message.
        messageId={message?.id}
        // A saved answer's artifacts are numbered under its id, a live one's
        // under its run until it is saved (see useArtifactsPanel).
        artifactsOf={message ? message.id : runId ? liveArtifactsId(runId) : undefined}
        sources={sources}
        onObjectClick={openObject}
        onCitation={toSource}
      />
      {noAnswer && (
        <p role="status" className="text-sm text-muted-foreground">
          {fromOscar
            ? t(
                "Oscar returned no answer. Try again or rephrase.",
                "Oscar hat keine Antwort geliefert. Versuch es nochmal oder formuliere anders.",
              )
            : t(
                "The agent returned no answer. Try again or rephrase.",
                "Der Agent hat keine Antwort geliefert. Versuch es nochmal oder formuliere anders.",
              )}
        </p>
      )}
      {/* Stopped by a person (or the run's owner went away): say so, rather
          than leave a turn that just ends (E2E N7). */}
      {run?.state === "interrupted" && (
        <p role="status" className="text-sm text-muted-foreground">
          {t(
            "Stopped. Nothing more was done in this turn.",
            "Gestoppt. Danach wurde nichts mehr ausgeführt.",
          )}
        </p>
      )}
      {run?.state === "waiting_for_input" && showingLive && (
        <p className="text-xs text-status-warning" aria-live="polite">
          {t("Waiting for answers…", "Wartet auf Antworten …")}
        </p>
      )}
      {/* A tool call needed an account that is not there: say which, and
          link to where it gets connected. */}
      <ConnectionRequiredNotice
        value={run?.connectionRequired}
        agentId={run?.agentId}
        yours={run?.loginIsYours}
      />
      <AccessRefusedNotice run={run} />
      {run?.systemChanged && <SystemChangedNotice />}
      {/* A tool the run could not offer (an incomplete or ambiguous login). */}
      <ToolNotices value={run?.toolNotices} />
      {/* A tool call the guardrails withhold: say which, and where to allow it. */}
      <ToolDeniedNotice value={run?.toolDenied} />
      <CitedSources.Provider value={{ sources, onCitation: toSource }}>
        <RunComponents components={components} />
      </CitedSources.Provider>
      {cards}
      {message && !withheld && <MessageParts message={message} renderers={partRenderers} />}
      {!editionSources && <Sources sources={sources} highlighted={highlighted} />}
      {footer}
      {/* Here from the first word, at its final height and unseen, so the
          buttons fading in when the answer ends move nothing under it. */}
      {(hasActions || (showingLive && answerExpected)) && (
        <div
          data-testid="turn-actions"
          aria-hidden={!hasActions || undefined}
          className={cn(
            "flex min-h-9 flex-wrap items-center gap-1 transition-opacity duration-150 motion-reduce:transition-none",
            hasActions ? "opacity-100" : "pointer-events-none opacity-0",
          )}
        >
          {!live && total > 1 && (
            <span className="inline-flex items-center gap-0.5 text-xs text-muted-foreground">
              <ActionButton
                label={t("Previous answer", "Vorherige Antwort")}
                onClick={() => pick(Math.max(0, index - 1))}
              >
                <ChevronLeft className="size-4" />
              </ActionButton>
              <span className="font-mono tabular-nums">
                {index + 1}/{total}
              </span>
              <ActionButton
                label={t("Next answer", "Nächste Antwort")}
                onClick={() => pick(Math.min(total - 1, index + 1))}
              >
                <ChevronRight className="size-4" />
              </ActionButton>
            </span>
          )}
          {!live && message && (
            <>
              {!withheld && (
                <ActionButton
                  label={copied ? t("Copied", "Kopiert") : t("Copy answer", "Antwort kopieren")}
                  onClick={copy}
                >
                  {copied ? <Check className="size-4" /> : <Copy className="size-4" />}
                </ActionButton>
              )}
              {/* Voice works in a temporary chat too; a shared view has no speech. */}
              {!readOnly && !withheld && sessionId && (
                <ReadAloudButton
                  sessionId={sessionId}
                  messageId={message.id}
                  restricted={message.restricted}
                />
              )}
              {!readOnly && turn.replyToId && onRegenerate && (
                <ActionButton
                  label={t("Regenerate answer", "Antwort neu erzeugen")}
                  onClick={() => onRegenerate(turn.replyToId as string)}
                >
                  <RotateCcw className="size-4" />
                </ActionButton>
              )}
              {!readOnly && !noFeedback && !withheld && (
                <>
                  <ActionButton
                    label={t("Good answer", "Gute Antwort")}
                    pressed={rating === "up"}
                    onClick={() => rate("up")}
                  >
                    <ThumbsUp className="size-4" />
                  </ActionButton>
                  <ActionButton
                    label={t("Bad answer", "Schlechte Antwort")}
                    pressed={rating === "down"}
                    onClick={() => rate("down")}
                  >
                    <ThumbsDown className="size-4" />
                  </ActionButton>
                  {rating === "down" && run?.agentId && (
                    <UseAsTestCase
                      agentId={run.agentId}
                      sessionId={sessionId}
                      messageId={message.id}
                      replyToId={turn.replyToId}
                    />
                  )}
                </>
              )}
            </>
          )}
          {!live && message && !withheld && (
            <MessageActions message={message} sessionId={sessionId} readOnly={readOnly} />
          )}
        </div>
      )}
      {message && feedbackFailed === message.id && (
        <p role="alert" className="text-xs text-status-error">
          {t(
            "Your rating was not saved. Try again.",
            "Deine Bewertung wurde nicht gespeichert. Versuch es noch einmal.",
          )}
        </p>
      )}
    </article>
  );
}
