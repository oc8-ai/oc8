// Direct 1:1 chat with a single agent (oc8.chat.service on the backend).
// Every message is a real AgentRun under the hood, so guardrails/approvals
// apply exactly as they do to an autonomous run -- this file only has to
// manage the session/message list, not any of that. Live updates arrive on
// the socket (lib/live/apply-event.ts); nothing here polls.

import { useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { api, retryUnlessRefused, uploadChatAttachment, type FileAttachmentDTO } from "@/lib/api";
import type { ConnectionRequiredInfo, ToolDeniedInfo, ToolNoticeInfo } from "@/lib/connections";
import type { QueuedTurnDTO } from "@/lib/conversation-api";
import type { LiveReasoning, RunComponentDTO } from "@/lib/hooks";

export type { FileAttachmentDTO } from "@/lib/api";

export interface ChatSessionDTO {
  id: string;
  agentId: string;
  title: string;
  createdAt: string;
  lastMessageAt: string | null;
  // Pinned chats are listed first by `GET /chat/sessions`; pick a default with
  // `mostRecentSession` (lib/chat-sessions.ts), not the list's first entry.
  pinned?: boolean;
  projectId?: string | null;
  // The newest message of the branch the chat shows. Null for a chat without a
  // message tree (live chats, older rows): the transcript is then linear.
  currentLeafId?: string | null;
  // A chat that is not kept (spec §5.6): never in the list, no rating, pin,
  // project or export, deleted when the person leaves it
  // (components/conversation/temporary-chat.ts) or after 24 hours.
  temporary?: boolean;
  // The person's one lasting conversation with Oscar (`useMainSession`): first
  // in the list, under a fixed name, never deleted or renamed.
  main?: boolean;
}

export interface ChatContextRefDTO {
  kind: string;
  id: string;
  label: string;
}

export interface ChatMessageDTO {
  id: string;
  sessionId: string;
  role: "user" | "assistant" | "followup";
  content: string;
  runId: string | null;
  renderedComponents: RunComponentDTO[];
  createdAt: string;
  attachments: FileAttachmentDTO[];
  // How this turn was asked -- "ask" | "plan" | "do" | "summarise", or null for
  // an ordinary message. The transcript renders it as a badge; the command word
  // itself is not part of `content` (the backend strips it).
  mode: string | null;
  contextRefs: ChatContextRefDTO[];
  // The member who wrote a human turn (null for assistant turns and old rows).
  authorMemberId: string | null;
  authorName: string | null;
  // For an assistant turn: the user turn it answers. Regenerated answers share it.
  replyToId: string | null;
  // The message this one follows in the tree; siblings are edits or
  // regenerated answers. Absent or null in a linear chat.
  parentId?: string | null;
  // C2: one-click replies the model offered with suggest_replies.
  suggestions?: string[];
  // The run read restricted data: the chat shows this answer's HTML
  // previews without scripts.
  restricted?: boolean;
  // The reader may not see what this answer was made from: its content,
  // parts, components and suggestions are left out.
  contentHidden?: boolean;
  // Why, in the reader's own chat: an administrator blocked the system it
  // came from. Absent or null for any other reason.
  hiddenBecause?: "blocked" | null;
  // Typed parts an edition tool returned (spec §6.2), e.g.
  // {type: "sources", items: ChatSourceDTO[]} -- stored and delivered unchanged.
  parts?: Record<string, unknown>[];
}

export interface ChatSourceDTO {
  n: number;
  title: string;
  /** null for a record its system gives no address of. */
  url?: string | null;
  favicon?: string | null;
  snippet?: string;
  /** "web", "knowledge", "record" (of a connected system), or one that this
   *  build does not know yet. */
  kind: string;
  /** Of a record: the system it is from. */
  system?: string;
}

const isSource = (item: unknown): item is ChatSourceDTO => {
  const one = item as Partial<ChatSourceDTO> | null;
  return typeof one === "object" && Number.isInteger(one?.n) && typeof one?.title === "string";
};

/** The items of a message's `sources` part. They are stored as they came, so
 *  one without a number or a title is left out. */
export function sourcesOf(message: ChatMessageDTO | null | undefined): ChatSourceDTO[] {
  const part = (message?.parts ?? []).find((p) => p.type === "sources");
  return Array.isArray(part?.items) ? part.items.filter(isSource) : [];
}

/** The `answers` part of a user turn that answered an agent's questions
 *  (spec §4.1). Its questions are stored unchanged, so in snake_case; only
 *  the fields the summary reads are typed. */
export interface ChatAnswersPart {
  questions: Array<{ id: string; prompt: string; options: Array<{ key: string; label: string }> }>;
  answers: Record<string, string[] | string>;
}

export function answersOf(message: ChatMessageDTO | null | undefined): ChatAnswersPart | null {
  const part = (message?.parts ?? []).find((p) => p.type === "answers");
  if (!part || !Array.isArray(part.questions) || typeof part.answers !== "object" || !part.answers)
    return null;
  return {
    questions: part.questions as ChatAnswersPart["questions"],
    answers: part.answers as ChatAnswersPart["answers"],
  };
}

export const chatKeys = {
  sessions: (agentId?: string) => ["chat", "sessions", agentId ?? "all"] as const,
  messages: (sessionId: string) => ["chat", "messages", sessionId] as const,
  main: ["chat", "main"] as const,
};

/** The person's main conversation, created by the first request for it. */
export function useMainSession(enabled: boolean) {
  const qc = useQueryClient();
  return useQuery({
    queryKey: chatKeys.main,
    queryFn: async () => {
      const main = await api.get<ChatSessionDTO>("/copilot/main-session");
      const lists = qc.getQueriesData<ChatSessionDTO[]>({ queryKey: ["chat", "sessions"] });
      if (lists.some(([, list]) => !list?.some((s) => s.id === main.id))) {
        void qc.invalidateQueries({ queryKey: ["chat", "sessions"] });
      }
      return main;
    },
    enabled,
    // It stays the same one.
    staleTime: Infinity,
    retry: retryUnlessRefused,
  });
}

export function useChatSessions(agentId?: string) {
  return useQuery({
    queryKey: chatKeys.sessions(agentId),
    queryFn: () =>
      api.get<ChatSessionDTO[]>(`/chat/sessions${agentId ? `?agentId=${agentId}` : ""}`),
  });
}

/** What a new chat is created for: an agent, or an agent and `temporary`
 *  for a chat that is not kept. */
export type NewChatSession = string | { agentId: string; temporary?: boolean };

export function useCreateChatSession() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (target: NewChatSession) =>
      api.post<ChatSessionDTO>(
        "/chat/sessions",
        typeof target === "string" ? { agentId: target } : target,
      ),
    onSuccess: (session) => {
      qc.invalidateQueries({ queryKey: chatKeys.sessions(session.agentId) });
      qc.invalidateQueries({ queryKey: chatKeys.sessions() });
    },
  });
}

// No polling (spec §2.1): new turns arrive as "chat.message_created" on the
// live socket (lib/live/apply-event.ts), and a terminal "run.status" refetches
// as a backstop.
export function useChatMessages(sessionId: string | null) {
  return useQuery({
    queryKey: chatKeys.messages(sessionId ?? ""),
    queryFn: () =>
      api.get<ChatMessageDTO[]>(`/chat/sessions/${encodeURIComponent(sessionId ?? "")}/messages`),
    enabled: !!sessionId,
    retry: retryUnlessRefused,
  });
}

/** The main conversation, pinned chats, then newest activity first: the order of
 *  `GET /chat/sessions`, kept when a write changes one row in the cache. */
function inListOrder(sessions: ChatSessionDTO[]): ChatSessionDTO[] {
  return [...sessions].sort(
    (a, b) =>
      Number(!!b.main) - Number(!!a.main) ||
      Number(!!b.pinned) - Number(!!a.pinned) ||
      (b.lastMessageAt ?? "").localeCompare(a.lastMessageAt ?? ""),
  );
}

/** A write's reply (the session as the server now has it) written into every
 *  cached session list and the session itself: no refetch of the whole list. */
export function writeSessionToCache(qc: QueryClient, session: ChatSessionDTO) {
  const { id, title, lastMessageAt, pinned, projectId, currentLeafId } = session;
  qc.setQueriesData<ChatSessionDTO[]>({ queryKey: ["chat", "sessions"] }, (prev) =>
    prev?.some((s) => s.id === id)
      ? inListOrder(
          prev.map((s) =>
            s.id === id ? { ...s, title, lastMessageAt, pinned, projectId, currentLeafId } : s,
          ),
        )
      : prev,
  );
  qc.setQueryData<ChatSessionDTO>(["chat", "session", id], (prev) =>
    prev ? { ...prev, title, lastMessageAt, pinned, projectId, currentLeafId } : prev,
  );
}

export function useRenameChatSession() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ sessionId, title }: { sessionId: string; title: string }) =>
      api.patch<ChatSessionDTO>(`/chat/sessions/${encodeURIComponent(sessionId)}`, { title }),
    onSuccess: (session) => writeSessionToCache(qc, session),
  });
}

/** A deleted chat out of every cache: the lists, the chat, its messages. */
export function forgetDeletedSession(qc: QueryClient, sessionId: string) {
  qc.setQueriesData<ChatSessionDTO[]>({ queryKey: ["chat", "sessions"] }, (prev) =>
    prev?.filter((s) => s.id !== sessionId),
  );
  qc.removeQueries({ queryKey: ["chat", "session", sessionId] });
  qc.removeQueries({ queryKey: chatKeys.messages(sessionId) });
}

export function useDeleteChatSession() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (sessionId: string) =>
      api.delete<void>(`/chat/sessions/${encodeURIComponent(sessionId)}`),
    onSuccess: (_void, sessionId) => forgetDeletedSession(qc, sessionId),
  });
}

/** `prev` with `message` at the end, never twice: the POST reply and the
 *  refetch a live "chat.message_created" starts race to the same cache. */
export function appendMessage(
  prev: ChatMessageDTO[] | undefined,
  message: ChatMessageDTO,
): ChatMessageDTO[] {
  if (prev?.some((m) => m.id === message.id)) return prev;
  return [...(prev ?? []), message];
}

/** A chat send's answer: the stored message (201), or, while an answer still
 *  runs, the message queued behind it (202, spec §5.5). */
export function isQueuedTurn(sent: ChatMessageDTO | QueuedTurnDTO): sent is QueuedTurnDTO {
  return "queued" in sent && sent.queued === true;
}

export function useSendChatMessage(sessionId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      message,
      attachmentIds,
      contextRefs,
    }: {
      message: string;
      attachmentIds?: string[];
      contextRefs?: { kind: string; id: string }[];
    }) =>
      api.post<ChatMessageDTO | QueuedTurnDTO>(
        `/chat/sessions/${encodeURIComponent(sessionId)}/messages`,
        { message, attachmentIds, contextRefs },
      ),
    onSuccess: (message) => {
      // Queued behind a running answer (202): no message in the transcript yet.
      if (isQueuedTurn(message)) return;
      qc.setQueryData<ChatMessageDTO[]>(chatKeys.messages(sessionId), (prev) =>
        appendMessage(prev, message),
      );
      // Every cached session list (its order follows the newest message).
      qc.invalidateQueries({ queryKey: ["chat", "sessions"] });
    },
  });
}

// Uploads a file ahead of the message that will reference it -- see
// `oc8.api.v1.files`'s `upload_chat_attachment`: it's owned by the SESSION
// until the message that names it in `attachmentIds` is actually sent, at
// which point `chat/service.py::send_message` re-points `owner_id` to the
// new `ChatMessage`. Nothing here removes an attachment the caller uploaded
// and then never sent -- see the Conversation composer's pending-chip removal.
export function useUploadChatAttachment(sessionId: string) {
  return useMutation({
    mutationFn: (file: File) => uploadChatAttachment(sessionId, file),
  });
}

export interface RunActivityDTO {
  id: string;
  agentId: string;
  state: string;
  phase: string | null;
  output: string | null;
  // See RunDTO.failureReason (lib/hooks.ts): both routes share run_to_dto.
  failureReason?: string | null;
  // See RunDTO.connectionRequired (lib/hooks.ts).
  connectionRequired?: ConnectionRequiredInfo | null;
  // See RunDTO.toolNotices (lib/hooks.ts).
  toolNotices?: ToolNoticeInfo[];
  // See RunDTO.toolDenied (lib/hooks.ts).
  toolDenied?: ToolDeniedInfo | null;
  // See RunDTO.accessRefused (lib/hooks.ts).
  accessRefused?: boolean;
  // See RunDTO.systemChanged (lib/hooks.ts).
  systemChanged?: boolean;
  // See RunDTO.contentHidden and RunDTO.loginIsYours (lib/hooks.ts).
  contentHidden?: boolean;
  loginIsYours?: boolean;
  steps: number;
  toolCalls: Record<string, unknown>[];
  // Same list GET /runs/{id} returns (both routes share run_to_dto) --
  // optional because a run recorded before this field existed simply has
  // none, and because the WS patcher may fill it in before a refetch does.
  stepTimings?: Record<string, unknown>[];
  taskId: string | null;
  question: string | null;
  renderedComponents: RunComponentDTO[];
  // filled by the run.component_rendered live patcher
  components?: RunComponentDTO[];
  // Not part of the GET /runs/{id} response -- only ever appears once the
  // "run.token_delta" WS patcher (live/apply-event.ts) has concatenated at
  // least one fragment onto this cache entry. Absent (not "") until then.
  liveAnswer?: string;
  // Same WS-only rule, from "run.reasoning_delta": the reasoning of the step
  // in progress.
  liveReasoning?: LiveReasoning;
}
