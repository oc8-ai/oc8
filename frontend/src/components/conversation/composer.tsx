// frontend/src/components/conversation/composer.tsx
// The only composer (spec §2.1). Owns typing, sigils, attachments and keys;
// sending, stopping and session creation belong to the caller.
//
// Slots, so later tasks extend it instead of forking it:
//   above          C2 QuestionCard, C3 PinnedBar
//   target         C4 "To the running run …"
//   extraPlusItems C3 data source, knowledge base, oc8 object
//   trailing       C5 more trailing buttons (core's mic: voice/dictation-button)
import {
  useEffect,
  useRef,
  useState,
  type ClipboardEvent,
  type DragEvent,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import { useChatSlot } from "@/edition/composition";
import { SlotBoundary, useSidePanel } from "@/edition/slots";
import { ArrowUp, Paperclip, Pin, Square, Upload, X } from "lucide-react";

import {
  SigilPopover,
  activeSigil,
  cycleIndex,
  replaceSigil,
  type SigilItem,
  type SigilToken,
} from "@/components/composer-sigils";
import {
  ATTACHMENT_ACCEPT,
  MAX_ATTACHMENT_BYTES,
  isAllowedAttachment,
  uploadChatAttachment,
  type FileAttachmentDTO,
} from "@/lib/api";
import {
  chatCommands,
  commandSummary,
  detectCommand,
  matchCommands,
  useChatModes,
} from "@/lib/chat-commands";
import { useContextSearch, type ContextItem } from "@/lib/conversation-api";
import { useCan } from "@/lib/governance-hooks";
import { haptic } from "@/lib/haptics";
import { useT } from "@/lib/i18n";
import type { ReasoningLevel } from "@/lib/reasoning-levels";
import { cn } from "@/lib/utils";

import { kindIcon, kindLabel } from "./context-icons";
import { sendSlotControl } from "./composer-send-slot";
import { SendMenu } from "./send-menu";
import { ModelPicker } from "./model-picker";
import { EffortPicker } from "./effort-picker";
import { PlusMenu, type PlusMenuItem } from "./plus-menu";
import { WebToggle } from "./web-toggle";
import { useIsMobile } from "@/hooks/use-mobile";
import { TranscriptionStatus } from "./transcription-status";
import { DictationButton, DictationStatus } from "./voice/dictation-button";
import { useDictation } from "./voice/use-dictation";
import { RecordingBar } from "./voice/recording-bar";

export type { PlusMenuItem } from "./plus-menu";

export interface ComposerSubmit {
  text: string;
  attachmentIds: string[];
  contextRefs: ContextItem[];
}

export interface ComposerProps {
  sessionId: string | null;
  ensureSession: () => Promise<string>;
  draft: string;
  onDraftChange: (text: string) => void;
  /** A run is answering this chat: Send becomes Stop and Esc stops. */
  busy: boolean;
  onSend: (submit: ComposerSubmit) => void;
  onStop: () => void;
  /** ↑ in an empty composer. */
  onEditLast?: () => void;
  onLocalCommand?: (key: string) => void;
  /** A bare sticky command ("/agent"): switch the chat, send nothing. */
  onEnterMode?: (key: string) => void;
  placeholder?: string;
  modelValue: string | null;
  showModelPicker: boolean;
  /** Whose models a chat that does not exist yet lists. */
  agentId?: string;
  /** A new chat: the model pick is held by the caller, not written yet. */
  onModelPick?: (modelConfigId: string | null) => void;
  /** The chat's reasoning level (or the one held for a new chat). */
  effortValue?: ReasoningLevel | null;
  /** A new chat: the level pick is held by the caller, not written yet. */
  onEffortPick?: (level: ReasoningLevel | null) => void;
  /** The "Web" switch for this message; left out (no search provider), the
   *  composer shows none. */
  web?: { on: boolean; onChange: (on: boolean) => void };
  /** While busy, a send goes to the running run (steering): Send stays
   *  beside Stop, and Enter sends. */
  sendWhileBusy?: boolean;
  /** While busy, "Send after" queues the text as the next message once the
   *  answer is done (spec §5.5). With `sendWhileBusy` the plain Send becomes
   *  "Steer now" beside it; Enter takes "Steer now" when it is offered,
   *  otherwise "Send after". */
  onSendAfter?: (submit: ComposerSubmit) => void;
  agentItems?: SigilItem[];
  onAddressAgent?: (agentId: string) => void;
  /** C4: "To the running run …" */
  target?: ReactNode;
  /** C2 QuestionCard, C3 PinnedBar. */
  above?: ReactNode;
  /** C3: data source, knowledge base, oc8 object. */
  extraPlusItems?: PlusMenuItem[];
  /** C5: more buttons before Send (core's own mic is shown before them). */
  trailing?: ReactNode;
  /** Read-only share: no Stop button, Esc does not stop. */
  disabled?: boolean;
  /** Typing goes on, sending waits. */
  holdSend?: boolean;
  /** Focus the message box on mount (the dock, when it opens). */
  autoFocus?: boolean;
  sendLabel?: string;
  /** C3: lets the + menu and # add a ref from outside (data source browser). */
  contextRefs?: ContextItem[];
  onContextRefsChange?: (refs: ContextItem[]) => void;
  /** C3: "Pin to this chat" on a ref chip; left out, the chips offer no pin. */
  onPinRef?: (ref: ContextItem) => void;
  /** A pin write is running: the chips' pin buttons wait for it. */
  pinBusy?: boolean;
  /** C2: what is sent answers an open question, as text only. The hint says
   *  so; the + menu, the drop zone and # are off, and a send that still
   *  carries files or context is refused (they are never dropped). */
  textOnlyHint?: string;
}

const MAX_REFS = 10;
/** What `@` lists, in this order (agent-control spec §7). */
export const MENTION_KINDS = ["agent", "department", "skill", "file", "flow"];

function mentionGroup(kind: string, t: (en: string, de?: string) => string): string {
  switch (kind) {
    case "agent":
      return t("Agents", "Agenten");
    case "department":
      return t("Departments", "Abteilungen");
    case "skill":
      return t("Skills", "Skills");
    case "file":
      return t("Files", "Dateien");
    case "flow":
      return t("Flows", "Abläufe");
    default:
      return kindLabel(kind, t);
  }
}
const EDITION_PREFIX = "edition:";
// Read when needed, not at import: every page imports this through the dock,
// and tests that stub `@/lib/api` should not have to stub this constant too.
function maxMb(): number {
  return Math.round(MAX_ATTACHMENT_BYTES / (1024 * 1024));
}

// 44 px on touch screens, 36 px with a pointer (DESIGN.md, Buttons).
const ICON_BUTTON =
  "grid size-11 place-items-center sm:size-9 rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2";

// One control of the send/stop slot: all sit on the same spot, the active one
// is shown and the rest fade out (no fade for people who ask for none).
function slotLayer(active: boolean): string {
  return cn(
    "absolute inset-0 transition-opacity duration-150 motion-reduce:transition-none",
    active ? "opacity-100" : "pointer-events-none opacity-0",
  );
}
function layerState(active: boolean) {
  return { inert: !active, "aria-hidden": !active || undefined };
}

export function Composer(props: ComposerProps) {
  const t = useT();
  const can = useCan();
  const { data: modes } = useChatModes();
  // A sticky mode is offered only where the conversation can enter it
  // (Agent mode: the Copilot's chat alone).
  const commands = chatCommands(modes, can).filter((c) => !c.sticky || !!props.onEnterMode);
  const readOnly = !!props.disabled;
  const composerActions = useChatSlot("composerActions");
  const editionPickers = useChatSlot("composerPickers");
  const { open: openSidePanel } = useSidePanel();
  const slotProps = {
    sessionId: props.sessionId,
    readOnly,
    insert: (text: string) => props.onDraftChange(props.draft + text),
    openSidePanel,
  };
  // A read-only chat offers no edition write paths.
  const pickers = readOnly ? [] : editionPickers;
  const pickerCommands = pickers.filter((p) => p.command);
  const textarea = useRef<HTMLTextAreaElement>(null);
  const card = useRef<HTMLDivElement>(null);
  const isMobile = useIsMobile();
  // Phones keep the composer to one calm line until it is used: "active" is
  // focus anywhere in it, in the menus its pickers open included (React
  // events bubble out of portals), or a press on it.
  const [active, setActive] = useState(false);
  const leaving = useRef<ReturnType<typeof setTimeout>>(undefined);
  const pressing = useRef(false);
  const pressTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const pressEvent = useRef<Event | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const [caret, setCaret] = useState(0);
  const [pickerIndex, setPickerIndex] = useState(0);
  const [ownRefs, setOwnRefs] = useState<ContextItem[]>([]);
  const refs = props.contextRefs ?? ownRefs;
  const setRefs = props.onContextRefsChange ?? setOwnRefs;
  const [attachments, setAttachments] = useState<FileAttachmentDTO[]>([]);
  const [uploading, setUploading] = useState(0);
  const [dragging, setDragging] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The token Esc closed; it stays closed until the caret moves or the
  // token changes, so Esc is not swallowed by a popover that reopens at once.
  const [dismissed, setDismissed] = useState<SigilToken | null>(null);
  const textOnly = !!props.textOnlyHint;
  const typedSigil = props.disabled ? null : activeSigil(props.draft, caret);
  // # pins context, which an answer cannot carry. `@` points at an agent, department, skill, file or flow (a reference
  // the Copilot is handed, agent-control spec §7) -- context too, so it is
  // off where `#` is.
  const rawSigil =
    textOnly && (typedSigil?.kind === "#" || typedSigil?.kind === "@") ? null : typedSigil;
  const sigil: SigilToken | null =
    rawSigil &&
    !(
      dismissed &&
      dismissed.kind === rawSigil.kind &&
      dismissed.start === rawSigil.start &&
      dismissed.end === rawSigil.end &&
      dismissed.query === rawSigil.query
    )
      ? rawSigil
      : null;

  // Attachments and context belong to one chat. Switching chats drops them
  // (and ignores uploads still running for the old one); the first session
  // being created under a draft (null -> id) keeps them.
  const generation = useRef(0);
  const [seenSession, setSeenSession] = useState(props.sessionId);
  if (seenSession !== props.sessionId) {
    setSeenSession(props.sessionId);
    if (seenSession !== null) {
      generation.current += 1;
      setAttachments([]);
      setOwnRefs([]);
      setError(null);
    }
  }
  const { onContextRefsChange } = props;
  const previousSession = useRef(props.sessionId);
  useEffect(() => {
    const before = previousSession.current;
    previousSession.current = props.sessionId;
    if (before !== null && before !== props.sessionId) onContextRefsChange?.([]);
  }, [props.sessionId, onContextRefsChange]);
  const autoFocus = !!props.autoFocus;
  useEffect(() => {
    if (autoFocus) textarea.current?.focus();
    // On mount (the dock mounts a fresh chat whenever it opens), and when the
    // page asks for it later: a chat opened with something pinned.
  }, [autoFocus]);
  // A bare `#` lists the first hits of each kind, as C1 listed knowledge bases.
  const contextItems = useContextSearch(sigil?.kind === "#" ? sigil.query : null, undefined, {
    recents: true,
  });
  // `@`: the server's own search, so only what this member may see is listed.
  const mentionHits = useContextSearch(sigil?.kind === "@" ? sigil.query : null, MENTION_KINDS, {
    recents: true,
  });
  const mentionItems = MENTION_KINDS.flatMap((kind) =>
    mentionHits.filter((c) => c.kind === kind),
  ).filter((c) => !refs.some((r) => r.kind === c.kind && r.id === c.id));

  const sigilItems: SigilItem[] =
    sigil?.kind === "/"
      ? [
          ...matchCommands(sigil.query, commands).map((c) => ({
            id: c.key,
            label: `/${c.key}`,
            hint: commandSummary(c.key, c.summary, t),
          })),
          ...pickerCommands
            .filter((p) => (p.command ?? "").startsWith(sigil.query.trim().toLowerCase()))
            .map((p) => ({
              id: `${EDITION_PREFIX}${p.id}`,
              label: `/${p.command}`,
              hint: t(p.label.en, p.label.de),
            })),
        ]
      : sigil?.kind === "@"
        ? mentionItems.map((c) => {
            // The dock can also hand the chat to that agent instead.
            const addressee =
              c.kind === "agent" && props.onAddressAgent
                ? props.agentItems?.find((a) => a.id === c.id && !a.blocked)
                : undefined;
            return {
              id: `${c.kind}:${c.id}`,
              label: c.label,
              hint: addressee
                ? [c.hint, t("→ chat with it directly", "→ direkt damit chatten")]
                    .filter(Boolean)
                    .join(" · ")
                : c.hint,
              icon: kindIcon(c.kind),
              group: mentionGroup(c.kind, t),
              action: addressee
                ? {
                    label: t("Chat directly", "Direkt chatten"),
                    onSelect: () => address(addressee.id),
                  }
                : undefined,
            };
          })
        : sigil?.kind === "#"
          ? contextItems
              .filter((c) => !refs.some((r) => r.kind === c.kind && r.id === c.id))
              .map((c) => ({
                id: `${c.kind}:${c.id}`,
                label: c.label,
                hint: c.hint ?? kindLabel(c.kind, t),
                icon: kindIcon(c.kind),
                blocked: c.connected === false ? t("Not connected", "Nicht verbunden") : undefined,
              }))
          : [];

  function pick(item: SigilItem | undefined) {
    if (!sigil || !item || item.blocked) return;
    if (sigil.kind === "/" && item.id.startsWith(EDITION_PREFIX)) {
      // An edition command is answered locally, never sent as a message.
      props.onDraftChange(replaceSigil(props.draft, sigil, ""));
      setCaret(sigil.start);
      pickers.find((p) => `${EDITION_PREFIX}${p.id}` === item.id)?.onSelect(slotProps);
    } else if (sigil.kind === "/") {
      const sticky = commands.find((c) => c.key === item.id && c.sticky);
      if (sticky && props.onEnterMode) {
        // "/agent" switches the chat; whatever the member types next is the
        // first thing said in that mode.
        props.onDraftChange(replaceSigil(props.draft, sigil, ""));
        setCaret(sigil.start);
        props.onEnterMode(sticky.key);
      } else {
        const next = replaceSigil(props.draft, sigil, `/${item.id} `);
        props.onDraftChange(next);
        setCaret(item.id.length + 2);
      }
    } else {
      // A source_file id holds colons of its own: only the first one splits.
      const [kind, ...rest] = item.id.split(":");
      const mention = sigil.kind === "@";
      const found = (mention ? mentionHits : contextItems).find(
        (c) => c.kind === kind && c.id === rest.join(":"),
      );
      const ref = found ?? { kind, id: rest.join(":"), label: item.label };
      if (refs.length < MAX_REFS) {
        setRefs([...refs, mention ? { ...ref, mention: true } : ref]);
      } else {
        setError(t("You can attach up to 10 items.", "Du kannst bis zu 10 Einträge anhängen."));
      }
      props.onDraftChange(replaceSigil(props.draft, sigil, ""));
      setCaret(sigil.start);
    }
    setPickerIndex(0);
    textarea.current?.focus();
  }

  /** The dock's "Chat directly" on an `@` agent row: the chat goes to that
   *  agent, and the typed `@…` goes away. */
  function address(agentId: string) {
    if (!sigil) return;
    props.onAddressAgent?.(agentId);
    props.onDraftChange(replaceSigil(props.draft, sigil, ""));
    setCaret(sigil.start);
    setPickerIndex(0);
    textarea.current?.focus();
  }

  async function addFiles(files: File[]) {
    if (textOnly) {
      setError(
        t(
          "Files can be attached once the question is answered.",
          "Dateien kannst du anhängen, sobald die Frage beantwortet ist.",
        ),
      );
      return;
    }
    const refused: string[] = [];
    const accepted: File[] = [];
    for (const file of files) {
      if (!isAllowedAttachment(file)) {
        refused.push(
          t(
            `${file.name}: file type not supported`,
            `${file.name}: Dateityp wird nicht unterstützt`,
          ),
        );
      } else if (file.size > MAX_ATTACHMENT_BYTES) {
        refused.push(
          t(
            `${file.name} is larger than ${maxMb()} MB. Pick a smaller file.`,
            `${file.name} ist größer als ${maxMb()} MB. Wähl eine kleinere Datei.`,
          ),
        );
      } else {
        accepted.push(file);
      }
    }
    setError(refused.length > 0 ? refused.join(". ") : null);
    if (accepted.length === 0) return;
    const mine = generation.current;
    // Every file waits for the one session: resolved once, before the loop,
    // so a multi-file drop on a new chat never creates two.
    setUploading((n) => n + accepted.length);
    let sessionId: string;
    try {
      sessionId = props.sessionId ?? (await props.ensureSession());
    } catch {
      setUploading((n) => n - accepted.length);
      if (mine === generation.current) {
        setError(
          t(
            "Your files could not be uploaded. Try again.",
            "Deine Dateien konnten nicht hochgeladen werden. Versuch es noch einmal.",
          ),
        );
      }
      return;
    }
    for (const file of accepted) {
      try {
        const uploaded = await uploadChatAttachment(sessionId, file);
        if (mine === generation.current) setAttachments((prev) => [...prev, uploaded]);
      } catch {
        if (mine !== generation.current) continue;
        setError(
          t(
            `${file.name} could not be uploaded. Try again.`,
            `${file.name} konnte nicht hochgeladen werden. Versuch es noch einmal.`,
          ),
        );
      } finally {
        setUploading((n) => n - 1);
      }
    }
  }

  /** `after`: the "Send after" button, or Enter while it is the only send.
   *  `draft`: what to send when it is not yet in `props.draft` (a dictation
   *  sent by voice, written to the draft in the same tick). */
  function submit(
    after = props.busy && !!props.onSendAfter && !props.sendWhileBusy,
    draft = props.draft,
  ) {
    const text = draft.trim();
    const queueing = props.busy && after && !!props.onSendAfter;
    const steering = props.busy && !queueing && !!props.sendWhileBusy;
    if (
      !text ||
      props.disabled ||
      props.holdSend ||
      (props.busy && !steering && !queueing) ||
      uploading > 0
    ) {
      return;
    }
    if (queueing && (attachments.length > 0 || refs.length > 0)) {
      setError(
        t(
          "A message for after the answer is text only. Remove the attachments, or send them once it's done.",
          "Eine Nachricht für nach der Antwort geht nur als Text. Entfern die Anhänge oder schick sie, wenn sie fertig ist.",
        ),
      );
      return;
    }
    if (steering && (attachments.length > 0 || refs.length > 0)) {
      setError(
        t(
          "A message to the running answer is text only. Remove the attachments, or send them once it's done.",
          "Eine Nachricht an die laufende Antwort geht nur als Text. Entfern die Anhänge oder schick sie, wenn sie fertig ist.",
        ),
      );
      return;
    }
    if (textOnly && (attachments.length > 0 || refs.length > 0)) {
      // Never dropped silently: the draft and the chips stay as they are.
      setError(
        t(
          "An answer is sent as text only. Remove the attachments, or send them after answering.",
          "Eine Antwort geht nur als Text. Entfern die Anhänge oder schick sie nach der Antwort.",
        ),
      );
      return;
    }
    const typed = pickerCommands.find((p) => text === `/${p.command}`);
    if (typed) {
      props.onDraftChange("");
      typed.onSelect(slotProps);
      return;
    }
    const local = detectCommand(text, commands);
    if (local?.command.local) {
      props.onLocalCommand?.(local.command.key);
      props.onDraftChange("");
      return;
    }
    if (local?.command.sticky && !local.body) {
      props.onEnterMode?.(local.command.key);
      props.onDraftChange("");
      return;
    }
    const sent = { text, attachmentIds: attachments.map((a) => a.id), contextRefs: refs };
    if (queueing) props.onSendAfter?.(sent);
    else props.onSend(sent);
    haptic("tap");
    setAttachments([]);
    setRefs([]);
    setError(null);
  }

  function onKeyDown(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
    // Ctrl/Cmd/Alt chords belong to the browser and the OS, not to us.
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.key === "Escape" && sigil) {
      e.preventDefault();
      setDismissed(sigil);
      return;
    }
    if (sigil && sigilItems.length > 0) {
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        setPickerIndex((i) => cycleIndex(i, e.key === "ArrowDown" ? 1 : -1, sigilItems.length));
        return;
      }
      // The highlighted row's second action (the dock's "Chat directly").
      const action = sigilItems[Math.min(pickerIndex, sigilItems.length - 1)]?.action;
      if (action && (e.key === "ArrowRight" || (e.key === "Enter" && e.shiftKey))) {
        e.preventDefault();
        action.onSelect();
        return;
      }
      if (e.key === "Tab" || (e.key === "Enter" && !e.shiftKey)) {
        e.preventDefault();
        pick(sigilItems[Math.min(pickerIndex, sigilItems.length - 1)]);
        return;
      }
    }
    if (e.key === "Escape" && props.busy && !props.disabled) {
      e.preventDefault();
      props.onStop();
      return;
    }
    if (e.key === "ArrowUp" && props.draft === "" && props.onEditLast) {
      e.preventDefault();
      props.onEditLast();
      return;
    }
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      submit();
    }
  }

  function onPaste(e: ClipboardEvent<HTMLTextAreaElement>) {
    const files = Array.from(e.clipboardData?.files ?? []);
    if (files.length > 0) {
      e.preventDefault();
      void addFiles(files);
    }
  }

  function carriesFiles(e: DragEvent<HTMLDivElement>): boolean {
    const dt = e.dataTransfer;
    return Array.from(dt?.types ?? []).includes("Files") || (dt?.files?.length ?? 0) > 0;
  }

  function onDragOver(e: DragEvent<HTMLDivElement>) {
    if (!carriesFiles(e)) return;
    // Always claim a file drag, read-only too: otherwise the browser
    // navigates away to open the dropped file.
    e.preventDefault();
    if (!props.disabled && !textOnly) setDragging(true);
  }

  function onDragLeave(e: DragEvent<HTMLDivElement>) {
    if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setDragging(false);
  }

  function onDrop(e: DragEvent<HTMLDivElement>) {
    setDragging(false);
    const files = Array.from(e.dataTransfer?.files ?? []);
    if (files.length === 0) return;
    e.preventDefault();
    if (!props.disabled) void addFiles(files);
  }

  const plusItems: PlusMenuItem[] = [
    {
      id: "upload",
      label: t("Upload file", "Datei hochladen"),
      icon: <Upload className="size-4" aria-hidden />,
      onSelect: () => fileInput.current?.click(),
    },
    ...(props.extraPlusItems ?? []),
    ...pickers.map((p) => ({
      id: `${EDITION_PREFIX}${p.id}`,
      label: t(p.label.en, p.label.de),
      icon: <p.icon className="size-4" aria-hidden />,
      onSelect: () => p.onSelect(slotProps),
    })),
  ];
  /** Dictated words go where the caret is, spaced from their neighbours,
   *  for the person to read over: never sent from here. */
  function insertDictation(text: string) {
    const box = textarea.current;
    const current = box?.value ?? props.draft;
    const at = Math.min(box?.selectionStart ?? current.length, current.length);
    const before = current.slice(0, at);
    const after = current.slice(at);
    const lead = before && !/\s$/.test(before) ? " " : "";
    const trail = after && !/^\s/.test(after) ? " " : "";
    const end = before.length + lead.length + text.length;
    props.onDraftChange(before + lead + text + trail + after);
    setCaret(end);
    setTimeout(() => {
      textarea.current?.focus();
      textarea.current?.setSelectionRange(end, end);
    }, 0);
  }

  // A voice send on a touch screen leaves the box unfocused, so the
  // on-screen keyboard does not open over the answer.
  const sentByVoice = useRef(false);

  /** ↑ in the recording bar: the words join what the box already holds and
   *  go through the same send as the Send button, attachments included. If
   *  that send refuses, they stay in the box. */
  function sendDictation(text: string) {
    const current = textarea.current?.value ?? props.draft;
    const combined = current.trim() ? `${current.trimEnd()} ${text}` : text;
    props.onDraftChange(combined);
    setCaret(combined.length);
    sentByVoice.current = true;
    submit(undefined, combined);
  }

  const dictation = useDictation({
    sessionId: props.sessionId,
    ensureSession: props.ensureSession,
    onTranscript: insertDictation,
    onSendTranscript: sendDictation,
    enabled: !readOnly,
  });
  const recording = dictation.phase === "recording" || dictation.phase === "transcribing";
  // When the bar goes, focus goes back to the box, unless the person has
  // moved it somewhere else meanwhile.
  const wasRecording = useRef(false);
  useEffect(() => {
    const ended = wasRecording.current && !recording;
    wasRecording.current = recording;
    if (!ended) return;
    const voiceSend = sentByVoice.current;
    sentByVoice.current = false;
    if (voiceSend && window.matchMedia?.("(pointer: coarse)").matches) {
      // Nothing in the composer holds focus now: fold a phone's composer
      // back to its one calm line.
      setActive(false);
      return;
    }
    const focused = document.activeElement;
    if (!focused || focused === document.body) textarea.current?.focus();
  }, [recording]);
  // Sending by voice is offered where a typed send would go somewhere now.
  // While a file uploads, a send would be refused; ↑ waits for it.
  const canSendByVoice =
    !props.disabled &&
    !props.holdSend &&
    uploading === 0 &&
    !(props.busy && !props.sendWhileBusy && !props.onSendAfter);

  // A press outside the composer and its menus (the page, a bar) ends "active"
  // even where nothing takes focus (iOS buttons do not).
  useEffect(() => {
    if (!active) return;
    const onDown = (e: Event) => {
      if (e === pressEvent.current) return;
      // An earlier press inside must not shield the blur this one causes.
      pressing.current = false;
      // A scroll or a tap on something that takes no focus leaves the field
      // focused, keyboard up: still in use.
      if (card.current?.contains(document.activeElement)) return;
      clearTimeout(leaving.current);
      setActive(false);
    };
    document.addEventListener("pointerdown", onDown);
    return () => document.removeEventListener("pointerdown", onDown);
  }, [active]);
  useEffect(
    () => () => {
      clearTimeout(leaving.current);
      clearTimeout(pressTimer.current);
    },
    [],
  );

  const canSend = !!props.draft.trim() && !props.disabled && !props.holdSend && uploading === 0;
  const slot = sendSlotControl({
    busy: props.busy,
    disabled: readOnly,
    canSend,
    canQueue: !!props.onSendAfter,
    sendWhileBusy: !!props.sendWhileBusy,
  });
  const chips = attachments.length > 0 || refs.length > 0 || uploading > 0;
  // Everything shows on desktop, while used, and while there is anything to
  // see in it; a phone's idle, empty composer is the one line.
  // While recording the bar needs the full box and row to cover.
  const expanded = !isMobile || active || recording || !!props.draft || chips || !!props.target;

  return (
    <div className="space-y-2" onDragOver={onDragOver} onDragLeave={onDragLeave} onDrop={onDrop}>
      {props.above}
      {sigil && (
        <SigilPopover
          title={
            sigil.kind === "/"
              ? t("Commands", "Befehle")
              : sigil.kind === "@"
                ? t("Point at", "Verweisen auf")
                : t("Attach context", "Kontext anhängen")
          }
          items={sigilItems}
          activeIndex={pickerIndex}
          onPick={pick}
          onHoverIndex={setPickerIndex}
          emptyText={t("Nothing matches that.", "Dazu passt nichts.")}
        />
      )}
      <div
        ref={card}
        className={cn(
          "relative rounded-3xl border border-border bg-card px-3 py-2 shadow-lg shadow-black/10 focus-within:ring-2 focus-within:ring-ring",
          dragging && "ring-2 ring-ring",
        )}
        onPointerDownCapture={(e) => {
          // A press inside (its menus too) is not leaving, whatever it blurs.
          pressEvent.current = e.nativeEvent;
          pressing.current = true;
          clearTimeout(pressTimer.current);
          pressTimer.current = setTimeout(() => (pressing.current = false), 500);
        }}
        onFocus={() => {
          clearTimeout(leaving.current);
          setActive(true);
        }}
        onBlur={(e) => {
          if (pressing.current) return;
          if (e.relatedTarget instanceof Node && card.current?.contains(e.relatedTarget)) return;
          // Focus may land in a menu a moment later (onFocus cancels this).
          leaving.current = setTimeout(() => setActive(false), 0);
        }}
        onClick={(e) => {
          // The idle line is one big field: a tap anywhere on it types.
          if (expanded || (e.target as HTMLElement).closest("button")) return;
          // Also where the field is focused already but the line folded.
          setActive(true);
          textarea.current?.focus();
        }}
      >
        {props.target && (
          <div className="px-1 pb-1 text-xs text-muted-foreground">{props.target}</div>
        )}
        {chips && (
          <ul className="flex flex-wrap gap-1 px-1 pb-1" aria-live="polite">
            {attachments.map((a) => (
              <li
                key={a.id}
                className="inline-flex h-9 items-center gap-1 rounded-full border border-border pl-3 text-xs"
              >
                <Paperclip className="size-3.5" aria-hidden />
                {a.filename}
                <TranscriptionStatus attachment={a} />
                <button
                  type="button"
                  aria-label={t(`Remove ${a.filename}`, `${a.filename} entfernen`)}
                  onClick={() => setAttachments((p) => p.filter((x) => x.id !== a.id))}
                  className="grid size-9 place-items-center rounded-full text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  <X className="size-3.5" aria-hidden />
                </button>
              </li>
            ))}
            {refs.map((r) => {
              const Icon = kindIcon(r.kind);
              return (
                <li
                  key={`${r.kind}:${r.id}`}
                  data-mention={r.mention ? "" : undefined}
                  className={cn(
                    "inline-flex h-9 min-w-0 max-w-full items-center gap-1 rounded-full border pl-3 text-xs",
                    r.mention
                      ? "border-primary/25 bg-primary/12 font-medium text-[var(--tone-info-fg)]"
                      : "border-border text-muted-foreground",
                  )}
                >
                  <Icon className="size-3.5 shrink-0" aria-hidden />
                  <span className="min-w-0 truncate">
                    {r.mention ? "@" : ""}
                    {r.label}
                  </span>
                  {props.onPinRef && (
                    <button
                      type="button"
                      aria-label={t(
                        `Pin ${r.label} to this chat`,
                        `${r.label} an diesen Chat heften`,
                      )}
                      title={t("Pin to this chat", "An diesen Chat heften")}
                      disabled={props.pinBusy}
                      onClick={() => props.onPinRef?.(r)}
                      className="grid size-9 shrink-0 place-items-center rounded-full hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50"
                    >
                      <Pin className="size-3.5" aria-hidden />
                    </button>
                  )}
                  <button
                    type="button"
                    aria-label={t(`Remove ${r.label}`, `${r.label} entfernen`)}
                    onClick={() =>
                      setRefs(refs.filter((x) => !(x.kind === r.kind && x.id === r.id)))
                    }
                    className="grid size-9 place-items-center rounded-full hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    <X className="size-3.5" aria-hidden />
                  </button>
                </li>
              );
            })}
            {uploading > 0 && (
              <li className="inline-flex h-9 items-center px-3 text-xs text-muted-foreground">
                {t("Uploading …", "Wird hochgeladen …")}
              </li>
            )}
          </ul>
        )}
        <div className="relative">
          <div
            // While recording the bar covers the box and its row: they keep
            // their place (no layout jump) and the draft, out of reach.
            style={recording ? { visibility: "hidden" } : undefined}
            aria-hidden={recording || undefined}
          >
            <textarea
              ref={textarea}
              aria-label={t("Message", "Nachricht")}
              value={props.draft}
              disabled={props.disabled}
              rows={1}
              placeholder={props.placeholder ?? t("Ask anything …", "Frag, was du willst …")}
              onChange={(e) => {
                props.onDraftChange(e.target.value);
                setCaret(e.target.selectionStart ?? e.target.value.length);
                setPickerIndex(0);
              }}
              onKeyUp={(e) => setCaret(e.currentTarget.selectionStart ?? 0)}
              onClick={(e) => setCaret(e.currentTarget.selectionStart ?? 0)}
              onKeyDown={onKeyDown}
              onPaste={onPaste}
              className={cn(
                "edition-accent-focus text-chat max-h-48 min-h-10 w-full resize-none rounded-md bg-transparent px-1 py-1 outline-none placeholder:text-muted-foreground",
                // Room for the dictation and send buttons beside the line.
                // The same line height in both states, so the text stays put.
                isMobile && "py-2",
                !expanded && "pr-24",
              )}
            />
            <div
              className={cn(
                "flex min-w-0 items-center gap-1",
                !expanded && "composer-reveal absolute bottom-0 right-0",
              )}
            >
              {expanded && (
                <div
                  className={cn(
                    "flex min-w-0 flex-1 items-center gap-1",
                    isMobile && "composer-reveal",
                  )}
                >
                  <PlusMenu items={plusItems} disabled={props.disabled || textOnly} />
                  {props.showModelPicker && (
                    <>
                      <ModelPicker
                        sessionId={props.sessionId}
                        value={props.modelValue}
                        disabled={props.disabled}
                        agentId={props.agentId}
                        onPick={props.onModelPick}
                      />
                      <EffortPicker
                        sessionId={props.sessionId}
                        agentId={props.agentId}
                        modelValue={props.modelValue}
                        value={props.effortValue ?? null}
                        disabled={props.disabled}
                        onPick={props.onEffortPick}
                      />
                    </>
                  )}
                  {props.web && (
                    <WebToggle
                      on={props.web.on}
                      onChange={props.web.onChange}
                      disabled={props.disabled}
                    />
                  )}
                </div>
              )}
              {!readOnly && <DictationButton dictation={dictation} className={ICON_BUTTON} />}
              {expanded && props.trailing}
              {expanded &&
                !readOnly &&
                composerActions.map(({ id, component: Action }) => (
                  <SlotBoundary key={id} id={id} resetKey={props.sessionId}>
                    <Action {...slotProps} />
                  </SlotBoundary>
                ))}
              {/* One fixed-size slot for Stop and the send, so the buttons before
                  it never move when an answer starts or ends; what is not
                  offered fades out in place (inert: no focus, no taps). */}
              <div className="relative size-11 shrink-0 sm:size-9" data-testid="composer-send-slot">
                <div className={slotLayer(slot === "stop")} {...layerState(slot === "stop")}>
                  {/* Never the default action: Enter sends (or does nothing), and
                      only a click or Esc stops. */}
                  <button
                    type="button"
                    onClick={props.onStop}
                    aria-label={t("Stop the answer", "Antwort stoppen")}
                    className={cn(ICON_BUTTON, "bg-foreground text-background")}
                  >
                    <Square className="size-3.5" aria-hidden />
                  </button>
                </div>
                <div className={slotLayer(slot === "send")} {...layerState(slot === "send")}>
                  <button
                    type="button"
                    onClick={() => submit()}
                    disabled={!canSend}
                    aria-label={props.sendLabel ?? t("Send", "Senden")}
                    className={cn(
                      ICON_BUTTON,
                      canSend
                        ? "bg-primary text-primary-foreground"
                        : "bg-muted text-muted-foreground",
                    )}
                  >
                    <ArrowUp className="size-4" aria-hidden />
                  </button>
                </div>
                <div className={slotLayer(slot === "menu")} {...layerState(slot === "menu")}>
                  <SendMenu
                    shown={slot === "menu"}
                    returnFocus={() => textarea.current?.focus()}
                    label={t("Send while it answers", "Senden, während es antwortet")}
                    menuLabel={t("Send", "Senden")}
                    className={cn(ICON_BUTTON, "bg-primary text-primary-foreground")}
                    items={[
                      ...(props.sendWhileBusy && props.onSendAfter
                        ? [
                            {
                              id: "steer",
                              label: t("Steer now", "Jetzt einlenken"),
                              hint: t(
                                "Goes to the running answer before its next step",
                                "Geht vor dem nächsten Schritt an die laufende Antwort",
                              ),
                              onSelect: () => submit(false),
                            },
                          ]
                        : props.sendWhileBusy
                          ? [
                              {
                                id: "send",
                                label: props.sendLabel ?? t("Send", "Senden"),
                                onSelect: () => submit(),
                              },
                            ]
                          : []),
                      ...(props.onSendAfter
                        ? [
                            {
                              id: "after",
                              label: t("Send after", "Danach senden"),
                              hint: t(
                                "Becomes the next message when the answer is done",
                                "Wird die nächste Nachricht, wenn die Antwort fertig ist",
                              ),
                              onSelect: () => submit(true),
                            },
                          ]
                        : []),
                      {
                        id: "stop",
                        label: t("Stop the answer", "Antwort stoppen"),
                        onSelect: props.onStop,
                      },
                    ]}
                  >
                    <ArrowUp className="size-4" aria-hidden />
                  </SendMenu>
                </div>
              </div>
            </div>
          </div>
          {recording && (
            <RecordingBar
              dictation={dictation}
              canSend={canSendByVoice}
              className="absolute inset-0"
            />
          )}
        </div>
        {/* Outside the hidden row, so it is heard while the bar shows. */}
        {dictation.available && <DictationStatus dictation={dictation} />}
      </div>
      {props.textOnlyHint && (
        <p className="px-1 text-xs text-muted-foreground">{props.textOnlyHint}</p>
      )}
      {error && (
        <p className="px-1 text-xs text-status-error" role="alert">
          {error}
        </p>
      )}
      <input
        ref={fileInput}
        type="file"
        multiple
        hidden
        accept={ATTACHMENT_ACCEPT}
        onChange={(e) => {
          void addFiles(Array.from(e.target.files ?? []));
          e.target.value = "";
        }}
      />
    </div>
  );
}
