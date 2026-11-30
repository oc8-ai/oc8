import { KeyRound, Plug, PlugZap } from "lucide-react";
import { useMemo } from "react";
import { Link } from "@tanstack/react-router";
import { ChoiceTile, TileGallery, TileIcon } from "@/components/tile-gallery";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import type { Integration, Owner } from "@/lib/connections";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";
import { IntegrationIcon } from "./integration-icon";
import { oneLineBenefit } from "./texts";

/** A credential type that is not an integration (storage, mail server, a
 *  model key): created as an organisation credential. */
export interface PlainCredentialType {
  name: string;
  displayName: string;
  displayNameTranslations: Record<string, string>;
}

function AppIcon({ integration }: { integration: Integration }) {
  // The capa's own icon, on the same square as tiles without one.
  return (
    <TileIcon>
      <IntegrationIcon integration={integration} size={22} />
      <Plug className="hidden h-5 w-5 only:block" aria-hidden />
    </TileIcon>
  );
}

/** "New connection": every connection that can be stored, as tiles side by
 *  side -- each installed app, the ones an administrator can still make
 *  available, a custom server or API, and (for the organisation) the plain
 *  credential types -- searchable and paged, like the hire wizard's
 *  templates. Picking one goes on to that app's own connect steps. */
export function NewConnectionDialog({
  open,
  onOpenChange,
  owner,
  available,
  notYetAvailable,
  plainTypes,
  mayInstall,
  onPickIntegration,
  onMakeAvailable,
  onCustom,
  onPickPlainType,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  owner: Owner;
  available: Integration[];
  /** Installed, not available yet: an administrator makes it available. */
  notYetAvailable: Integration[];
  plainTypes: PlainCredentialType[];
  mayInstall: boolean;
  onPickIntegration: (integration: Integration) => void;
  onMakeAvailable: (integration: Integration) => void;
  onCustom?: () => void;
  onPickPlainType: (type: string) => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const items = useMemo(
    () => [
      ...[...available]
        .sort((a, b) => a.label.localeCompare(b.label))
        .map((i) => ({
          key: `app:${i.name}`,
          label: i.label,
          summary: i.summary,
          tile: (
            <ChoiceTile
              onSelect={() => onPickIntegration(i)}
              icon={<AppIcon integration={i} />}
              title={i.label}
              description={i.summary || oneLineBenefit(i, t)}
            />
          ),
        })),
      ...notYetAvailable.map((i) => ({
        key: `install:${i.name}`,
        label: i.label,
        summary: i.summary,
        tile: (
          <ChoiceTile
            muted
            onSelect={() => onMakeAvailable(i)}
            icon={<AppIcon integration={i} />}
            title={i.label}
            description={i.summary || oneLineBenefit(i, t)}
            tag={t("Make available", "Bereitstellen")}
          />
        ),
      })),
      ...plainTypes.map((ty) => {
        const label = resolveTranslation(ty.displayName, ty.displayNameTranslations, lang);
        const summary = t(
          "A credential for a capa or data source, e.g. storage, mail server or model key.",
          "Zugangsdaten für eine Capa oder Datenquelle, z. B. Speicher, Mailserver oder Modellschlüssel.",
        );
        return {
          key: `type:${ty.name}`,
          label,
          summary,
          tile: (
            <ChoiceTile
              onSelect={() => onPickPlainType(ty.name)}
              icon={
                <TileIcon>
                  <KeyRound className="h-5 w-5" />
                </TileIcon>
              }
              title={label}
              description={summary}
            />
          ),
        };
      }),
    ],
    [
      available,
      notYetAvailable,
      plainTypes,
      lang,
      t,
      onPickIntegration,
      onMakeAvailable,
      onPickPlainType,
    ],
  );

  const custom = onCustom
    ? [
        <ChoiceTile
          key="custom"
          onSelect={onCustom}
          icon={
            <TileIcon>
              <PlugZap className="h-5 w-5" />
            </TileIcon>
          }
          title={t("Custom server or API", "Eigener Server oder eigene API")}
          description={t(
            "Connect your own MCP server or a REST API.",
            "Verbinde deinen eigenen MCP-Server oder eine REST-API.",
          )}
        />,
      ]
    : [];

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-4xl">
        <DialogHeader>
          <DialogTitle>{t("New connection", "Neue Verbindung")}</DialogTitle>
          <DialogDescription>
            {owner === "organisation"
              ? t(
                  "Pick what to connect for the organisation.",
                  "Wähle, was du für die Organisation verbinden willst.",
                )
              : t("Pick what to connect for yourself.", "Wähle, was du für dich verbinden willst.")}
          </DialogDescription>
        </DialogHeader>
        <TileGallery
          items={items}
          leading={custom}
          heading={t("Apps and credentials", "Apps und Zugangsdaten")}
          searchLabel={t("Search connections", "Verbindungen durchsuchen")}
          emptyText={t("Nothing matches your search.", "Nichts passt zu deiner Suche.")}
        />
        <p className="text-xs text-muted-foreground">
          {t("Don't see your app?", "Deine App ist nicht dabei?")}{" "}
          {mayInstall ? (
            <Link to="/capas" className="underline underline-offset-2 hover:text-foreground">
              {t(
                "Find more integrations under Capas →",
                "Weitere Integrationen findest du unter Capas →",
              )}
            </Link>
          ) : (
            t(
              "Ask your admin to install it under Capas.",
              "Bitte deinen Admin, sie unter Capas zu installieren.",
            )
          )}
        </p>
      </DialogContent>
    </Dialog>
  );
}
