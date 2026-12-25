// "System verbinden" on Connections: pick a system in the gallery, then the
// window connects it for the organisation or a department. There is no agent
// here, so the button shows only while some system may be connected for one
// of those two (R13).
import { Plug } from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { useT } from "@/lib/i18n";
import { useSystems } from "@/lib/systems";
import { SystemConnectDialog } from "./system-connect-dialog";

export function ConnectSystemButton() {
  const t = useT();
  const [open, setOpen] = useState(false);
  const catalogue = useSystems({});
  const offered =
    Array.isArray(catalogue.data) &&
    catalogue.data.some(
      (entry) =>
        entry.connectVia === "window" &&
        (entry.scopes.org === null || entry.scopes.department === null),
    );
  // Connecting the last system leaves nothing to offer, but the open window
  // still has its last step.
  if (!offered && !open) return null;
  return (
    <>
      <Button size="sm" onClick={() => setOpen(true)}>
        <Plug />
        {t("Connect a system", "System verbinden")}
      </Button>
      <SystemConnectDialog open={open} onOpenChange={setOpen} context={{}} defaultScope="org" />
    </>
  );
}
