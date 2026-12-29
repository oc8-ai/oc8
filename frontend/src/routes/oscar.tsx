import { createFileRoute, Navigate, useNavigate, useRouterState } from "@tanstack/react-router";
import { PanelRightClose, PanelRightOpen, X } from "lucide-react";
import { type ReactNode, useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ChatHeaderActions, SidePanelHost, SidePanelProvider } from "@/edition/slots";
import { Conversation } from "@/components/conversation";
import { copilotStarters } from "@/components/conversation/copilot-starters";
import { CopilotSidebar } from "@/components/conversation/copilot-sidebar";
import {
  CopilotPersonaHeader,
  CopilotPhoneMenu,
  OscarSettingsLink,
} from "@/components/copilot-persona";
import { useCopilotPhoneHeader } from "@/components/copilot-phone-header";
import { CopilotGreeting } from "@/components/copilot-greeting";
import { CopilotWorkPanel } from "@/components/copilot-work-panel";
import { isWorkPanelTab, useWorkRail, type WorkPanelTab } from "@/components/copilot-work-rail";
import { isPlainClick } from "@/components/conversation/object-links";
import {
  parsePin,
  useOpenPinnedChat,
  type OpenedChat,
} from "@/components/conversation/open-pinned-chat";
import { useObjectNavigation } from "@/components/conversation/use-object-navigation";
import { nothingText } from "@/components/world/world-texts";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Sheet, SheetClose, SheetContent, SheetTitle, SheetTrigger } from "@/components/ui/sheet";
import { useIsMobile } from "@/hooks/use-mobile";
import { ApiError } from "@/lib/api";
import { mascotState } from "@/lib/copilot-status";
import { useGovernance, useMay } from "@/lib/governance-hooks";
import { onboardingRedirect, useFrontendEdition } from "@/edition/composition";
import { useChatSession } from "@/lib/conversation-api";
import { useAgent, useAuth } from "@/lib/hooks";
import { useChatSessions, useMainSession } from "@/lib/hooks-chat";
import { useAgentIdeas } from "@/lib/agent-builder-api";
import { useCopilotProfile } from "@/lib/hooks-copilot";
import { useCopilotWorkCount } from "@/lib/copilot-work-count";
import { useLang, useT } from "@/lib/i18n";
import { urlId } from "@/lib/ids";
import { leavesCopilotForHome } from "@/lib/mobile-shell";
import { cn } from "@/lib/utils";

export interface CopilotSearch {
  /** A conversation to open -- where an answer's session chip
   *  ("oc8://chat_session/<id>") lands. */
  session?: string;
  /** An object to pin to a new conversation, as "<kind>:<id>" -- "Discuss
   *  with Copilot" and the Live tab's "Continue" send it. Untrusted: kept
   *  here as text and checked by `parsePin` before anything is created. */
  pin?: string;
  /** A work panel tab to open -- a Copilot lesson's notification links to
   *  "notes", the person's own notes. Dropped from the address once shown. */
  work?: WorkPanelTab;
}

export const Route = createFileRoute("/oscar")({
  validateSearch: (search: Record<string, unknown>): CopilotSearch => {
    const session = urlId(search.session);
    const pin = typeof search.pin === "string" && search.pin.length <= 4200 ? search.pin : null;
    const work = isWorkPanelTab(search.work) ? search.work : null;
    return {
      ...(session ? { session } : {}),
      ...(pin ? { pin } : {}),
      ...(work ? { work } : {}),
    };
  },
  component: CopilotRoute,
});

function CopilotRoute() {
  const { session, pin, work } = Route.useSearch();
  const navigate = useNavigate();
  // Every navigation gets a fresh history key, so following the same link
  // again (after switching conversations) selects it again.
  const navKey = useRouterState({
    select: (s) => s.location.state.__TSR_key ?? s.location.state.key ?? s.location.href,
  });
  // The installed app starts here, so an unfinished onboarding is sent on
  // exactly as it is from `/`. null while the rights load, so an admin is
  // never sent to the member welcome on the first paint.
  const { data: me } = useAuth();
  const may = useMay();
  const { data: governance } = useGovernance();
  const edition = useFrontendEdition();
  const redirectTo = onboardingRedirect(
    me,
    governance ? may("department:manage") : null,
    edition.onboarding,
  );
  if (redirectTo) {
    // Edition routes are code-based and absent from the generated route types.
    return <Navigate to={redirectTo as never} />;
  }
  if (leavesCopilotForHome(Boolean(governance), may("copilot:use"))) {
    return <Navigate to="/" />;
  }
  return (
    <CopilotPage
      initialSessionId={session ?? null}
      navKey={navKey}
      pin={pin}
      workTab={work}
      onWorkHandled={() => {
        void navigate({
          to: "/oscar",
          search: (prev: CopilotSearch) => ({ ...prev, work: undefined }),
          replace: true,
        });
      }}
      // The address follows the open chat, without a history entry per click.
      onSessionOpened={(next) => {
        void navigate({ to: "/oscar", search: next ? { session: next } : {}, replace: true });
      }}
      // So a reload does not create another chat.
      onPinHandled={(sessionId) => {
        // A link that also named a chat keeps it when the pin is refused.
        const keep = sessionId ?? session;
        void navigate({ to: "/oscar", search: keep ? { session: keep } : {}, replace: true });
      }}
    />
  );
}

/** The work panel on a phone. Its close button has a row of its own: laid over
 *  the panel it covered the last tab. */
function WorkSheetContent({ children }: { children: ReactNode }) {
  const t = useT();
  return (
    <SheetContent
      side="bottom"
      hideClose
      className="flex h-[80dvh] flex-col gap-0 p-0 pb-[env(safe-area-inset-bottom)]"
    >
      <div className="flex shrink-0 items-center justify-between pl-4 pr-1 pt-1">
        <SheetTitle className="text-sm">{t("Work", "Arbeit")}</SheetTitle>
        <SheetClose
          aria-label={t("Close", "Schließen")}
          className="grid h-10 w-10 place-items-center rounded-md text-muted-foreground transition hover:text-foreground focus:outline-none focus:ring-2 focus:ring-ring"
        >
          <X className="h-4 w-4" aria-hidden />
        </SheetClose>
      </div>
      <div className="min-h-0 flex-1">{children}</div>
    </SheetContent>
  );
}

/** A link named a conversation that is not the Copilot's: say whose it is
 *  and link there rather than opening it under the Copilot's name. */
function ForeignSessionNotice({ agentId }: { agentId: string }) {
  const t = useT();
  const { data: agent } = useAgent(agentId);
  const openObject = useObjectNavigation();
  const href = `/agents/${encodeURIComponent(agentId)}`;
  return (
    <p role="status" className="border-b border-border px-4 py-2 text-xs text-muted-foreground">
      {t("This chat belongs to ", "Dieser Chat gehört zu ")}
      <a
        href={href}
        onClick={(e) => {
          if (!openObject || !isPlainClick(e)) return;
          e.preventDefault();
          openObject(href);
        }}
        className="text-primary hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        {agent?.name ?? t("another agent", "einem anderen Agenten")}
      </a>
      .
    </p>
  );
}

/** Why the new chat has nothing pinned, or null. A thing of the company
 *  overview can only be pinned from its own page. */
function notPinnedText(
  pinned: OpenedChat["pinned"],
  kind: string,
  t: (en: string, de: string) => string,
): string | null {
  const isThing = kind === "thing";
  switch (pinned) {
    case "ok":
      return null;
    case "not_read":
      return t(
        "This could not be read just now, so it is not pinned. You can chat all the same.",
        "Das ließ sich gerade nicht lesen und ist deshalb nicht angeheftet. Chatten kannst du trotzdem.",
      );
    case "refused":
      return isThing ? nothingText(t) : t("You can't pin that", "Das kannst du nicht anheften");
    case "failed":
      return isThing
        ? t(
            "This was not pinned. You can chat all the same. Open its page again to pin it.",
            "Das wurde nicht angeheftet. Chatten kannst du trotzdem. Zum Anheften öffne seine Seite noch einmal.",
          )
        : t(
            "The object was not pinned. Try pinning it from the + menu.",
            "Das Objekt wurde nicht angeheftet. Versuch es über das Plus-Menü.",
          );
  }
}

export function CopilotPage({
  initialSessionId = null,
  navKey,
  pin,
  workTab,
  onWorkHandled,
  onPinHandled,
  onSessionOpened,
}: {
  initialSessionId?: string | null;
  navKey?: string;
  /** The raw `?pin=` value: a new chat is opened with that object pinned. */
  pin?: string;
  /** `?work=`: open the work panel (the sheet on a phone) on this tab. */
  workTab?: WorkPanelTab;
  /** The work tab was shown: drop it from the address. */
  onWorkHandled?: () => void;
  /** The pin was handled (chat created, or the link refused): drop it from
   *  the address, selecting `sessionId` when there is one. */
  onPinHandled?: (sessionId: string | null) => void;
  /** The open chat changed (picked in the sidebar, deleted, or a new one
   *  created): the address is replaced with it, null for no chat. */
  onSessionOpened?: (sessionId: string | null) => void;
} = {}) {
  const t = useT();
  const may = useMay();
  const { data: profile } = useCopilotProfile();
  const agentId = profile?.agentId ?? "";
  const { data: sessions = [] } = useChatSessions(agentId || undefined);
  const [sessionId, setSessionId] = useState<string | null>(null);
  // A linked conversation opens here only if it is the Copilot's own: known
  // from its session list, else from the session itself.
  const listed = !!initialSessionId && sessions.some((s) => s.id === initialSessionId);
  const { data: linked, error: linkedError } = useChatSession(
    initialSessionId && !listed ? initialSessionId : null,
  );
  // The chat is gone or not this member's (404): say so, then a plain chat.
  const linkedGone = linkedError instanceof ApiError && linkedError.status === 404;
  const owner = listed ? agentId : (linked?.agentId ?? null);
  const ownLink = !!initialSessionId && !!agentId && owner === agentId;
  const foreignOwner = initialSessionId && owner && owner !== agentId ? owner : null;
  // The chat this page opened itself, until the address names it too. The
  // router hands out a navigation's new key before its search, so for one
  // render "Neuer Chat" looked like the old link followed again and reopened
  // the chat just left.
  const openedHere = useRef<string | null | undefined>(undefined);
  // No chat was named: the main conversation is opened, once it is known.
  const [wantsMain, setWantsMain] = useState(false);
  // The empty chat on screen is one the person chose ("New chat", a temporary
  // one, a pin that was refused): it stays until another chat is opened,
  // whatever links to this page follow. What they type there is for no other.
  const choseNew = useRef(false);
  useEffect(() => {
    if (openedHere.current !== undefined) {
      if ((initialSessionId ?? null) !== openedHere.current) return;
      openedHere.current = undefined;
    }
    if (initialSessionId || pin) setWantsMain(false);
    if (ownLink && initialSessionId) {
      choseNew.current = false;
      setSessionId(initialSessionId);
    }
    // The address dropped the chat still open here (the nav's "Oscar"
    // link, a handled `?work=` link): name it again, or Back from the flow
    // editor or a reload would open the greeting instead of this chat. A
    // `?pin=` or `?work=` link is left to its own effect first.
    else if (!initialSessionId && !pin && !workTab) {
      if (sessionId) onSessionOpened?.(sessionId);
      else if (!choseNew.current) setWantsMain(true);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- runs per address, not per pick
  }, [ownLink, initialSessionId, navKey]);
  // A `?pin=` link: one new chat per link, however often this effect runs
  // (StrictMode, a second click on the same link). It only creates the chat
  // and pins the object; it never sends a message or starts a run.
  const openPinned = useOpenPinnedChat();
  const [pinNote, setPinNote] = useState<string | null>(null);
  const pinStarted = useRef<string | null>(null);
  // The cursor goes into the text field of a chat opened by such a link.
  const [pinOpened, setPinOpened] = useState(false);
  // The opening somebody still waits for: until it is done, nothing is sent,
  // as the question would go out without the thing it is about.
  const opening = useRef<object | null>(null);
  const [isOpening, setIsOpening] = useState(false);
  const leaveOpening = () => {
    if (!opening.current) return;
    opening.current = null;
    setIsOpening(false);
    setPinNote(null);
  };
  const stayNew = () => {
    choseNew.current = true;
    if (onPinHandled) openedHere.current = initialSessionId ?? null;
  };
  const mayUse = may("copilot:use");
  // Once the member has left, a late reply must not select, note or navigate
  // (a navigate would pull them back here).
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  useEffect(() => {
    if (!pin) {
      pinStarted.current = null;
      // The address went elsewhere meanwhile.
      leaveOpening();
      return;
    }
    if (!mayUse || pinStarted.current === pin) return;
    pinStarted.current = pin;
    const parsed = parsePin(pin);
    leaveOpening();
    if (!parsed) {
      setPinNote(
        t(
          "That link did not name an object I can pin, so this is a new chat.",
          "Dieser Link nennt kein Objekt, das ich anheften kann. Das hier ist ein neuer Chat.",
        ),
      );
      stayNew();
      onPinHandled?.(null);
      return;
    }
    const mine = {};
    opening.current = mine;
    const isMine = () => mounted.current && opening.current === mine;
    const settle = () => {
      opening.current = null;
      setIsOpening(false);
    };
    setIsOpening(true);
    setPinOpened(false);
    // A thing may take a moment: it is looked up in its systems.
    setPinNote(
      t(
        "One moment, I'm opening a new chat about it.",
        "Einen Moment, ich öffne einen neuen Chat dazu.",
      ),
    );
    openPinned(parsed).then(
      (opened) => {
        if (!isMine()) return;
        settle();
        choseNew.current = false;
        setSessionId(opened.sessionId);
        setPinOpened(true);
        setPinNote(notPinnedText(opened.pinned, parsed.kind, t));
        onPinHandled?.(opened.sessionId);
      },
      () => {
        if (!isMine()) return;
        settle();
        setPinNote(
          t(
            "The new chat could not be created. Try again.",
            "Der neue Chat konnte nicht angelegt werden. Versuch es noch einmal.",
          ),
        );
        stayNew();
        onPinHandled?.(null);
      },
    );
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once per pin value; the ref guards re-runs
  }, [pin, mayUse]);
  // The work rail stays folded while it has nothing to show (and opens when
  // the first item turns up), unless the member chose otherwise.
  const workCount = useCopilotWorkCount(agentId || null);
  const { open: panelOpen, toggle: togglePanel, show: showPanel } = useWorkRail(workCount);
  const railId = useId();
  // The next new chat is a temporary one (spec §5.6) until it is created or
  // another chat is opened; once created, the chat itself says so.
  const [temporaryNew, setTemporaryNew] = useState(false);
  const openSession = (id: string | null) => {
    leaveOpening();
    setWantsMain(false);
    setTemporaryNew(false);
    choseNew.current = id === null;
    setSessionId(id);
    openedHere.current = id !== (initialSessionId ?? null) ? id : undefined;
    onSessionOpened?.(id);
  };
  const mainSession = useMainSession(mayUse);
  const mainId = mainSession.data?.id;
  useEffect(() => {
    if (wantsMain && mainId) openSession(mainId);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once it is known
  }, [wantsMain, mainId]);
  const startTemporary = () => {
    openSession(null);
    setTemporaryNew(true);
  };
  // On a phone the shell's header is this page's header: it draws the face,
  // the name and "New chat", and this page fills its slot (see
  // CopilotPhoneHeader).
  const phoneHeader = useCopilotPhoneHeader();
  const inShellHeader = phoneHeader.claimed;
  const newChatRef = phoneHeader.newChat;
  const [workSheetOpen, setWorkSheetOpen] = useState(false);
  useEffect(() => {
    if (!inShellHeader) return;
    newChatRef.current = () => openSession(null);
    return () => {
      newChatRef.current = null;
    };
  });
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const { data: current } = useChatSession(sessionId);
  const mobile = useIsMobile();
  // A `?work=` link (a Copilot lesson's notification: "notes"): the panel
  // opens on that tab, remounted so a second click switches back to it.
  const [workRequest, setWorkRequest] = useState<{ tab: WorkPanelTab; n: number } | null>(null);
  useEffect(() => {
    if (!workTab) return;
    setWorkRequest((prev) => ({ tab: workTab, n: (prev?.n ?? 0) + 1 }));
    if (mobile) setWorkSheetOpen(true);
    else showPanel();
    onWorkHandled?.();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once per link; the address drops it
  }, [workTab]);
  const workPanel = <CopilotWorkPanel key={workRequest?.n ?? 0} initialTab={workRequest?.tab} />;
  // Agent ideas for this tenant's systems first (Copilot Agent Builder §3.6),
  // then the Copilot's own ways in.
  const { data: me, isPending: authPending } = useAuth();
  const { lang } = useLang();
  const { data: ideas = [] } = useAgentIdeas(may("copilot:use"));
  if (!may("copilot:use")) return null; // nav is the main gate; defense in depth
  const pick = (text: { en: string; de: string }) => (lang === "de" ? text.de : text.en);
  const starters = [
    ...ideas.map((idea) => ({
      title: pick(idea.title),
      subtitle: pick(idea.subtitle),
      prompt: pick(idea.prompt),
    })),
    ...copilotStarters(t),
  ];
  const chat = agentId ? (
    <Conversation
      agentId={agentId}
      isOscar
      sessionId={sessionId}
      onSessionChange={openSession}
      temporary={temporaryNew}
      variant="full"
      agentMode
      autoFocus={pinOpened}
      opening={isOpening || wantsMain}
      promptStarters={starters}
      emptyState={
        <CopilotGreeting
          displayName={me?.displayName}
          ready={!authPending}
          avatarState={mascotState(profile?.status ?? "ready")}
        />
      }
    />
  ) : (
    <div className="mx-auto w-full max-w-[50rem] space-y-3 p-6" aria-busy="true">
      <Skeleton className="h-4 w-1/2 rounded-md" />
      <Skeleton className="h-4 w-2/3 rounded-md" />
    </div>
  );
  // On a phone the chat list is a sheet opened from the chat header; beside
  // the chat everywhere else.
  const sidebar = agentId && (
    <CopilotSidebar
      agentId={agentId}
      sessionId={sessionId}
      onSelect={openSession}
      onStartTemporary={startTemporary}
      collapsed={sidebarCollapsed}
      onToggle={() => setSidebarCollapsed((v) => !v)}
    />
  );
  const persona = (
    <CopilotPersonaHeader variant="page">
      <ChatHeaderActions sessionId={sessionId} readOnly={!!current?.readOnly} />
      <OscarSettingsLink />
      {mobile ? (
        <Sheet open={workSheetOpen} onOpenChange={setWorkSheetOpen}>
          <SheetTrigger asChild>
            <Button variant="outline" size="sm">
              {t("Work", "Arbeit")}
              {profile?.status === "waiting" && profile.activeCount > 0 && (
                // Waiting on you: the orange dot and count (DESIGN.md).
                <span className="ml-1 inline-flex items-center gap-1 text-xs">
                  <span className="size-2 rounded-full bg-status-warning" aria-hidden />
                  {profile.activeCount}
                </span>
              )}
            </Button>
          </SheetTrigger>
          <WorkSheetContent>{workPanel}</WorkSheetContent>
        </Sheet>
      ) : (
        <Button
          variant="ghost"
          size="icon"
          className="relative"
          onClick={togglePanel}
          aria-expanded={panelOpen}
          aria-controls={railId}
          aria-label={
            panelOpen
              ? t("Hide work panel", "Arbeitsbereich ausblenden")
              : workCount > 0
                ? t(
                    "Show work panel ({count} items)",
                    "Arbeitsbereich einblenden ({count} Einträge)",
                  ).replace("{count}", String(workCount))
                : t("Show work panel", "Arbeitsbereich einblenden")
          }
        >
          {panelOpen ? (
            <PanelRightClose className="h-4 w-4" />
          ) : (
            <PanelRightOpen className="h-4 w-4" />
          )}
          {!panelOpen && workCount > 0 && (
            <span
              data-testid="work-rail-count"
              aria-hidden
              className="absolute -right-1 -top-1 grid h-5 min-w-5 place-items-center rounded-full bg-[color:var(--status-warning)] px-1 text-[10px] font-semibold text-black tabular-nums"
            >
              {workCount > 99 ? "99+" : workCount}
            </span>
          )}
        </Button>
      )}
    </CopilotPersonaHeader>
  );
  const phoneTools = (
    <>
      {sidebar}
      <ChatHeaderActions sessionId={sessionId} readOnly={!!current?.readOnly} />
      <CopilotPhoneMenu
        onOpenWork={() => setWorkSheetOpen(true)}
        waiting={profile?.status === "waiting" ? profile.activeCount : 0}
      />
      <Sheet open={workSheetOpen} onOpenChange={setWorkSheetOpen}>
        <WorkSheetContent>{workPanel}</WorkSheetContent>
      </Sheet>
    </>
  );
  return (
    <SidePanelProvider>
      <div className="flex min-h-0 flex-1 flex-col sm:flex-row">
        {!mobile && sidebar}
        <section className="flex min-h-0 min-w-0 flex-1 flex-col border-r border-border">
          {inShellHeader ? (
            phoneHeader.slot && createPortal(phoneTools, phoneHeader.slot)
          ) : (
            <div data-testid="copilot-chat-header" className="border-b border-border px-4 py-3">
              {mobile ? (
                <div className="flex items-center gap-1">
                  {sidebar}
                  <div className="min-w-0 flex-1">{persona}</div>
                </div>
              ) : (
                persona
              )}
            </div>
          )}
          {foreignOwner && <ForeignSessionNotice agentId={foreignOwner} />}
          {linkedGone && !pinNote && (
            <p
              role="status"
              className="border-b border-border px-4 py-2 text-xs text-muted-foreground"
            >
              {t(
                "That chat doesn't exist or isn't yours.",
                "Diesen Chat gibt es nicht oder er gehört nicht dir.",
              )}
            </p>
          )}
          {wantsMain && mainSession.isError && (
            <div
              role="alert"
              className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-2 text-xs text-muted-foreground"
            >
              {t(
                "Your conversation with Oscar could not be loaded. Until then nothing is sent; you can also start a new chat.",
                "Deine Unterhaltung mit Oscar konnte nicht geladen werden. Bis dahin wird nichts gesendet; du kannst auch einen neuen Chat beginnen.",
              )}
              <Button
                size="sm"
                variant="outline"
                disabled={mainSession.isFetching}
                onClick={() => void mainSession.refetch()}
              >
                {t("Try again", "Erneut versuchen")}
              </Button>
            </div>
          )}
          {pinNote && (
            <p
              role="status"
              className="border-b border-border px-4 py-2 text-xs text-muted-foreground"
            >
              {pinNote}
            </p>
          )}
          {chat}
        </section>
        {!mobile && <SidePanelHost sessionId={sessionId} />}
        {!mobile && (
          // Always in the tree so the toggle's aria-controls has a target;
          // the width slides between 0 and the rail (no motion when the
          // member asked for less), and the panel itself only mounts open.
          <aside
            id={railId}
            aria-label={t("Work", "Arbeit")}
            data-state={panelOpen ? "open" : "closed"}
            className={cn(
              "hidden shrink-0 overflow-hidden md:flex md:flex-col motion-safe:transition-[width] motion-safe:duration-200 motion-safe:ease-out",
              panelOpen ? "w-[23.75rem]" : "w-0",
            )}
          >
            {panelOpen && (
              <div className="flex min-h-0 w-[23.75rem] flex-1 flex-col">{workPanel}</div>
            )}
          </aside>
        )}
      </div>
    </SidePanelProvider>
  );
}
