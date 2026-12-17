import { Briefcase, MoreHorizontal, Pause, Play, UserRound } from "lucide-react";
import type { ReactNode } from "react";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { cn } from "@/lib/utils";
import { useT } from "@/lib/i18n";
import { mascotState, statusLabel } from "@/lib/copilot-status";
import { usePauseCopilot, useResumeCopilot, useCopilotProfile } from "@/lib/hooks-copilot";

type MascotState = "idle" | "working" | "waiting" | "paused";

/** The Copilot's name, the same for everyone: Oscar is a proper name, not a
 *  setting, so a name the profile still carries from before is not shown. */
export const OSCAR_NAME = "Oscar";

/** The oc8 octopus is the Copilot's face; the state only changes motion/overlay. */
export function CopilotAvatar({ state, size = 32 }: { state: MascotState; size?: number }) {
  return (
    <span
      data-avatar-state={state}
      className={cn(
        "relative inline-block shrink-0",
        state === "working" && "octopus-breathe",
        state === "paused" && "opacity-50 grayscale",
      )}
      style={{ width: size, height: size }}
    >
      <img
        src="/octopus_oc8.svg"
        alt=""
        aria-hidden="true"
        draggable={false}
        width={size}
        height={size}
        className="select-none"
      />
      {state === "waiting" && (
        <span
          data-testid="avatar-waiting-dot"
          className="absolute -right-0.5 -top-0.5 h-2.5 w-2.5 rounded-full border-2 border-background bg-amber-500 motion-safe:animate-pulse"
        />
      )}
    </span>
  );
}

export function CopilotPersonaHeader({
  variant,
  onOpenProfile,
  children,
}: {
  variant: "dock" | "page";
  onOpenProfile?: () => void;
  children?: ReactNode;
}) {
  const t = useT();
  const { data: profile } = useCopilotProfile();
  const pause = usePauseCopilot();
  const resume = useResumeCopilot();

  const status = profile?.status ?? "ready";
  const state = mascotState(status);
  const paused = profile?.pausedAt != null;
  const page = variant === "page";

  return (
    <div className={cn("flex items-center gap-2.5", page && "gap-3")}>
      <CopilotAvatar state={state} size={page ? 40 : 32} />
      <div className="min-w-0 flex-1 leading-tight">
        <div className={cn("truncate font-serif", page ? "text-lg" : "text-base")}>
          {OSCAR_NAME}
        </div>
        <div className="text-[11px] text-muted-foreground">
          {statusLabel(t, status, profile?.activeCount ?? 0)}
        </div>
      </div>
      {page && (
        <>
          <button
            type="button"
            onClick={() => (paused ? resume.mutate() : pause.mutate())}
            disabled={pause.isPending || resume.isPending}
            className="inline-flex items-center gap-1 rounded-md border border-border px-2 py-1 text-xs text-muted-foreground transition hover:text-foreground disabled:opacity-50"
          >
            {paused ? (
              <Play className="h-3.5 w-3.5" aria-hidden />
            ) : (
              <Pause className="h-3.5 w-3.5" aria-hidden />
            )}
            {/* Under 400px the title needs the room: the label stays for a
                screen reader only. */}
            <span className="max-[399px]:sr-only">
              {paused ? t("Resume", "Fortsetzen") : t("Pause", "Pausieren")}
            </span>
          </button>
          {/* Only where a caller has a profile to open: the name and the
              face are fixed, so there is nothing of Oscar's to edit. */}
          {onOpenProfile && (
            <button
              type="button"
              onClick={onOpenProfile}
              className="inline-flex items-center gap-1 rounded-md border border-border px-2 py-1 text-xs text-muted-foreground transition hover:text-foreground"
            >
              <UserRound className="h-3.5 w-3.5" aria-hidden />
              <span className="max-[399px]:sr-only">{t("Profile", "Profil")}</span>
            </button>
          )}
        </>
      )}
      {children}
    </div>
  );
}

/** The Copilot page's controls that do not fit a phone's one-line header:
 *  Pause/Resume, the profile and the work panel, behind one "..." button. */
export function CopilotPhoneMenu({
  onOpenProfile,
  onOpenWork,
  waiting,
}: {
  onOpenProfile?: () => void;
  onOpenWork: () => void;
  /** Items waiting on the member: shown on the button and on "Work". */
  waiting: number;
}) {
  const t = useT();
  const { data: profile } = useCopilotProfile();
  const pause = usePauseCopilot();
  const resume = useResumeCopilot();
  const paused = profile?.pausedAt != null;
  const busy = pause.isPending || resume.isPending;
  return (
    <DropdownMenu>
      <DropdownMenuTrigger
        aria-label={t("More", "Mehr")}
        className="relative grid h-10 w-10 shrink-0 place-items-center rounded-md text-muted-foreground transition hover:text-foreground focus:outline-none"
      >
        <MoreHorizontal className="h-4 w-4" aria-hidden />
        {waiting > 0 && (
          // Waiting on you: the orange dot (DESIGN.md).
          <span
            aria-hidden
            className="absolute right-2 top-2 size-2 rounded-full bg-status-warning"
          />
        )}
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="w-52">
        <DropdownMenuItem onSelect={onOpenWork} className="gap-2">
          <Briefcase className="h-4 w-4" aria-hidden />
          <span className="flex-1">{t("Work", "Arbeit")}</span>
          {waiting > 0 && <span className="text-xs tabular-nums">{waiting}</span>}
        </DropdownMenuItem>
        <DropdownMenuItem
          disabled={busy}
          onSelect={() => (paused ? resume.mutate() : pause.mutate())}
          className="gap-2"
        >
          {paused ? (
            <Play className="h-4 w-4" aria-hidden />
          ) : (
            <Pause className="h-4 w-4" aria-hidden />
          )}
          {paused ? t("Resume", "Fortsetzen") : t("Pause", "Pausieren")}
        </DropdownMenuItem>
        {onOpenProfile && (
          <DropdownMenuItem onSelect={onOpenProfile} className="gap-2">
            <UserRound className="h-4 w-4" aria-hidden />
            {t("Profile", "Profil")}
          </DropdownMenuItem>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
