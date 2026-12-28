// "Who's who": the colleagues, for everybody who may see the company overview once it is
// switched on. Who manages the members has it always, with a part of its own to do so.
import { useState } from "react";

import { LoadFailed, LoadingLine } from "@/components/data-rights/states";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Notice } from "@/components/world/overview-gate";
import { nothingText } from "@/components/world/world-texts";
import { useDirectorySettings, useMayManageDirectory } from "@/lib/directory-api";
import { useGovernance, useMay } from "@/lib/governance-hooks";
import { useT } from "@/lib/i18n";
import { useWorldState } from "@/lib/world-map-api";
import { Colleagues } from "./colleagues";
import { directoryName } from "./directory-texts";
import { ManageDirectory } from "./manage-directory";

interface Asked {
  data: unknown;
  isError: boolean;
  isFetching: boolean;
  refetch: () => unknown;
}

/** In place of what is not known yet. */
function Waiting({ query }: { query: Asked }) {
  return (
    <Notice>
      {query.isError && !query.isFetching ? (
        <LoadFailed onRetry={() => void query.refetch()} />
      ) : (
        <LoadingLine />
      )}
    </Notice>
  );
}

export function DirectoryPage() {
  const governance = useGovernance();
  const mayManage = useMayManageDirectory();
  const maySee = useMay()("world:view");
  if (!governance.data) return <Waiting query={governance} />;
  if (mayManage) return <ForManager maySee={maySee} />;
  return maySee ? <ForEverybody /> : <Nothing />;
}

/** The same whether it is off or not for them. */
function Nothing() {
  const t = useT();
  return (
    <Notice>
      <p className="text-sm">{nothingText(t)}</p>
    </Notice>
  );
}

function ForEverybody() {
  const state = useWorldState();
  if (!state.data) return <Waiting query={state} />;
  return state.data.directory ? <Colleagues /> : <Nothing />;
}

type Tab = "colleagues" | "manage";

function ForManager({ maySee }: { maySee: boolean }) {
  const t = useT();
  const settings = useDirectorySettings();
  const { data } = settings;
  const [chosen, setChosen] = useState<Tab | null>(null);
  const [first, setFirst] = useState<Tab | null>(null);
  if (!data) return <Waiting query={settings} />;
  // Settled when the page opens: switching it on or off does not lead away.
  if (first === null) setFirst(data.enabled ? "colleagues" : "manage");
  const manage = <ManageDirectory settings={data} />;
  if (!maySee) return manage;
  return (
    <Tabs value={chosen ?? first ?? "manage"} onValueChange={(to) => setChosen(to as Tab)}>
      <TabsList aria-label={directoryName(t)}>
        <TabsTrigger value="colleagues">{t("Colleagues", "Kollegen")}</TabsTrigger>
        <TabsTrigger value="manage">{t("Manage", "Verwalten")}</TabsTrigger>
      </TabsList>
      <TabsContent value="colleagues" className="mt-4">
        {data.enabled ? (
          <Colleagues />
        ) : (
          <Notice>
            <p className="text-sm">
              {t(
                "“Who's who” is switched off. You can switch it on under “Manage”.",
                "„Wer ist wer“ ist ausgeschaltet. Unter „Verwalten“ kannst du es einschalten.",
              )}
            </p>
          </Notice>
        )}
      </TabsContent>
      <TabsContent value="manage" className="mt-4">
        {manage}
      </TabsContent>
    </Tabs>
  );
}
