import { Link } from "@tanstack/react-router";
import { Panel } from "@/components/app-shell";
import { CopilotAvatar, OSCAR_NAME } from "@/components/copilot-persona";
import { mascotState, statusLabel } from "@/lib/copilot-status";
import { useCopilotProfile } from "@/lib/hooks-copilot";
import { useT } from "@/lib/i18n";

/** Oscar among what is a person's own: the way to his page. He is no agent anybody hired, so
 *  he can be neither deleted nor archived. For who holds `copilot:use`. */
export function OscarTile() {
  const t = useT();
  const { data: profile } = useCopilotProfile();
  const status = profile?.status ?? "ready";
  return (
    <Link
      to="/oscar/settings"
      className="group block rounded-xl focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <Panel className="h-full p-5 transition hover:border-primary/50 hover:room-glow">
        <div className="flex items-center gap-3">
          <CopilotAvatar state={mascotState(status)} size={44} />
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-serif text-xl leading-tight">{OSCAR_NAME}</span>
              <span className="rounded-full border border-primary/40 bg-primary/10 px-1.5 py-0.5 text-[10px] uppercase tracking-wider text-primary">
                {t("Personal", "Persönlich")}
              </span>
            </div>
            {profile && (
              <div className="text-xs text-muted-foreground">
                {statusLabel(t, status, profile.activeCount)}
              </div>
            )}
          </div>
        </div>
        <p className="mt-4 text-sm">
          {t(
            "Your own assistant: what he reaches, where he reports and what he remembers.",
            "Dein eigener Assistent: was er erreicht, wo er sich meldet und was er sich merkt.",
          )}
        </p>
      </Panel>
    </Link>
  );
}
