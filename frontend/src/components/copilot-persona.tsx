import { Pause, Play, UserRound } from "lucide-react";
import type { ReactNode } from "react";
import { cn } from "@/lib/utils";
import { useT } from "@/lib/i18n";
import { mascotState, statusLabel } from "@/lib/copilot-status";
import { usePauseCopilot, useResumeCopilot, useCopilotProfile } from "@/lib/hooks-copilot";

type MascotState = "idle" | "working" | "waiting" | "paused";

/** The oc8 octopus is the Copilot's face; the state only changes motion/overlay. */
export function CopilotAvatar({ state, size = 32 }: { state: MascotState; size?: number }) {
  return (
    <span
      data-avatar-state={state}
      className={cn(
        "relative inline-block shrink-0",
        state === "working" && "motion-safe:animate-pulse",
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
  const name = profile?.displayName ?? "Copilot";
  const paused = profile?.pausedAt != null;
  const page = variant === "page";

  return (
    <div className={cn("flex items-center gap-2.5", page && "gap-3")}>
      <CopilotAvatar state={state} size={page ? 40 : 32} />
      <div className="min-w-0 flex-1 leading-tight">
        <div className={cn("truncate font-serif", page ? "text-lg" : "text-base")}>{name}</div>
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
          <button
            type="button"
            onClick={onOpenProfile}
            className="inline-flex items-center gap-1 rounded-md border border-border px-2 py-1 text-xs text-muted-foreground transition hover:text-foreground"
          >
            <UserRound className="h-3.5 w-3.5" aria-hidden />
            <span className="max-[399px]:sr-only">{t("Profile", "Profil")}</span>
          </button>
        </>
      )}
      {children}
    </div>
  );
}
