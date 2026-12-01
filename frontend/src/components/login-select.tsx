import { Plus } from "lucide-react";
import { useState } from "react";
import { ConnectDialog } from "@/components/connections/connect-dialog";
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectSeparator,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { type LoginOwner, type LoginService, useLoginOptions } from "@/lib/login-options";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export function OwnerTag({ owner }: { owner: LoginOwner }) {
  const t = useT();
  return (
    <span
      className={cn(
        "shrink-0 rounded-full border px-1.5 py-px text-[9px] font-medium uppercase tracking-wider",
        owner === "me"
          ? "border-primary/40 bg-primary/10 text-primary"
          : "border-amber-500/40 bg-amber-500/10 text-amber-600 dark:text-amber-400",
      )}
    >
      {owner === "me" ? t("Mine", "Meins") : t("Organisation", "Organisation")}
    </span>
  );
}

const NEW = "__new__";
const NONE = "__none__";

/** A dropdown of the logins a hire may use for one service: the person's own
 *  on top, the organisation's below, each tagged, and "connect a new one". */
export function LoginSelect({
  service,
  departmentId,
  personal,
  organisationOnly = false,
  value,
  onChange,
  ariaLabel,
  onConnectNew,
  fallback,
  onClear,
}: {
  service: LoginService;
  departmentId: string;
  personal: boolean;
  /** Offer the organisation's logins alone, and connect a new one as one. */
  organisationOnly?: boolean;
  value: string;
  onChange: (id: string, owner: LoginOwner) => void;
  ariaLabel: string;
  /** Connect a new login inline instead of in the connect dialog. */
  onConnectNew?: () => void;
  /** The bound login when it is none of the viewer's options (e.g. another
   *  member's own account): shown, not offered. */
  fallback?: { label: string; owner?: LoginOwner } | null;
  /** Offers "no fixed login" while one is chosen. */
  onClear?: () => void;
}) {
  const t = useT();
  const options = useLoginOptions(service, { departmentId, personal, organisationOnly });
  const [connecting, setConnecting] = useState(false);
  const own = options.filter((o) => o.owner === "me");
  const shared = options.filter((o) => o.owner === "organisation");
  const chosen =
    options.find((o) => o.id === value) ??
    (value && fallback ? { id: value, label: fallback.label, owner: fallback.owner } : undefined);

  return (
    <>
      <Select
        value={chosen ? chosen.id : ""}
        onValueChange={(id) => {
          if (id === NONE) {
            onClear?.();
            return;
          }
          if (id === NEW) {
            if (onConnectNew) onConnectNew();
            else setConnecting(true);
            return;
          }
          const picked = options.find((o) => o.id === id);
          if (picked) onChange(picked.id, picked.owner);
        }}
      >
        <SelectTrigger aria-label={ariaLabel} className="h-10 bg-background/40">
          {chosen ? (
            // A div, not a span: the trigger line-clamps its direct spans,
            // which drops the flex gap between the name and the tag.
            <div className="flex min-w-0 items-center gap-2">
              <span className="truncate">{chosen.label}</span>
              {chosen.owner && <OwnerTag owner={chosen.owner} />}
            </div>
          ) : (
            <SelectValue placeholder={t("Choose a login …", "Zugang wählen …")} />
          )}
        </SelectTrigger>
        <SelectContent>
          {chosen && !options.some((o) => o.id === chosen.id) && (
            <SelectItem value={chosen.id} disabled>
              <span className="flex items-center gap-2.5">
                {chosen.label} {chosen.owner && <OwnerTag owner={chosen.owner} />}
              </span>
            </SelectItem>
          )}
          {own.length > 0 && (
            <SelectGroup>
              <SelectLabel className="text-[10px] uppercase tracking-widest text-muted-foreground">
                {t("Your logins", "Deine Zugänge")}
              </SelectLabel>
              {own.map((o) => (
                <SelectItem key={o.id} value={o.id}>
                  <span className="flex items-center gap-2.5">
                    {o.label} <OwnerTag owner="me" />
                  </span>
                </SelectItem>
              ))}
            </SelectGroup>
          )}
          {shared.length > 0 && (
            <SelectGroup>
              {own.length > 0 && <SelectSeparator />}
              <SelectLabel className="text-[10px] uppercase tracking-widest text-muted-foreground">
                {t("Organisation", "Organisation")}
              </SelectLabel>
              {shared.map((o) => (
                <SelectItem key={o.id} value={o.id}>
                  <span className="flex items-center gap-2.5">
                    {o.label} <OwnerTag owner="organisation" />
                  </span>
                </SelectItem>
              ))}
            </SelectGroup>
          )}
          {onClear && chosen && (
            <>
              <SelectSeparator />
              <SelectItem value={NONE}>
                <span className="text-muted-foreground">
                  {t("No fixed login", "Kein fester Zugang")}
                </span>
              </SelectItem>
            </>
          )}
          {(service.integration || onConnectNew) && (
            <>
              {options.length > 0 && <SelectSeparator />}
              <SelectItem value={NEW}>
                <span className="flex items-center gap-2 text-muted-foreground">
                  <Plus className="h-3.5 w-3.5" /> {t("Connect a new one", "Neuen verbinden")}
                </span>
              </SelectItem>
            </>
          )}
        </SelectContent>
      </Select>
      {options.length === 0 && (
        <p className="mt-1 text-[11px] text-muted-foreground">
          {t("No login yet — connect one.", "Noch kein Zugang — verbinde einen.")}
        </p>
      )}
      {service.integration && !onConnectNew && (
        <ConnectDialog
          integration={service.integration}
          open={connecting}
          onOpenChange={setConnecting}
          defaultOwner={organisationOnly ? "organisation" : "me"}
        />
      )}
    </>
  );
}
