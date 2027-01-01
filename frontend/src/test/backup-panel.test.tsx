import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { BackupPanel } from "@/components/backup-panel";
import type { BackupPreviewDTO, BackupRestoreResultDTO } from "@/lib/api";
import type { OrganizationSettingsDTO } from "@/lib/hooks";

const { getOrg, previewBackup, restoreBackup, exportBackup } = vi.hoisted(() => ({
  getOrg: vi.fn(),
  previewBackup: vi.fn(),
  restoreBackup: vi.fn(),
  exportBackup: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  api: {
    get: (path: string) =>
      path === "/settings/organization"
        ? getOrg()
        : Promise.reject(new Error(`unexpected GET ${path}`)),
  },
  previewBackup,
  restoreBackup,
  exportBackup,
}));

const ORG: OrganizationSettingsDTO = {
  id: "org-1",
  name: "Acme GmbH",
  slug: "acme",
  tier: "pro",
  region: "eu",
};

const CLEAN_PREVIEW: BackupPreviewDTO = {
  manifest: { excluded: ["audit_log", "metering"] },
  table_counts: { agents: { current: 3, archive: 5 } },
  has_secrets: false,
  problems: [],
  links_left_out: 0,
  logins_left_out: 0,
  permissions_left_out: 0,
};

const PROBLEM_PREVIEW: BackupPreviewDTO = {
  manifest: { excluded: [] },
  table_counts: { agents: { current: 3, archive: 5 } },
  has_secrets: false,
  problems: ["schema version 7 is newer than this server supports"],
  links_left_out: 0,
  logins_left_out: 0,
  permissions_left_out: 0,
};

const RESTORE_RESULT: BackupRestoreResultDTO = {
  tables: { agents: 5 },
  secrets_restored: 0,
  excluded: ["audit_log", "metering"],
  directory_left_out: 0,
  links_left_out: 0,
  logins_left_out: 0,
  permissions_left_out: 0,
  members_back: [],
  requests_expired: 0,
  runs_ended: 0,
};

function renderPanel() {
  // `retry: false`: matches agent-runtime-panel.test.tsx -- without it a
  // rejected mutation/query would retry past this file's `waitFor` timeouts.
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const spy = vi.spyOn(qc, "invalidateQueries");
  render(
    <QueryClientProvider client={qc}>
      <BackupPanel />
    </QueryClientProvider>,
  );
  return { qc, spy };
}

function selectArchiveFile() {
  fireEvent.change(screen.getByLabelText("Archive file"), {
    target: { files: [new File(["x"], "backup.tar.gz")] },
  });
}

/** jsdom does not implement `URL.createObjectURL`, so `handleExport`'s
 * download step is stubbed rather than exercised -- this file cares about
 * the "an export was fetched" state, not the browser's save-as mechanics. */
async function downloadAFreshExport() {
  exportBackup.mockResolvedValue({ blob: new Blob(["x"]), filename: "backup.tar.gz" });
  fireEvent.click(screen.getByRole("button", { name: /download backup/i }));
  await waitFor(() => expect(exportBackup).toHaveBeenCalled());
}

describe("BackupPanel", () => {
  beforeEach(() => {
    getOrg.mockReset();
    previewBackup.mockReset();
    restoreBackup.mockReset();
    exportBackup.mockReset();
    // Stubbed for the same reason as `downloadAFreshExport` above.
    URL.createObjectURL = vi.fn(() => "blob:mock");
    URL.revokeObjectURL = vi.fn();
  });

  it("keeps the restore action out of reach until a preview has actually succeeded", async () => {
    getOrg.mockResolvedValue(ORG);
    renderPanel();
    await screen.findByLabelText("Archive file");

    // No file selected yet -- the confirm button doesn't merely stay
    // disabled, it isn't rendered at all: there is nothing to inspect.
    expect(
      screen.queryByRole("button", { name: /restore company from backup/i }),
    ).not.toBeInTheDocument();

    // A file is selected but the preview hasn't resolved yet.
    let resolvePreview!: (value: BackupPreviewDTO) => void;
    previewBackup.mockReturnValue(
      new Promise((resolve) => {
        resolvePreview = resolve;
      }),
    );
    selectArchiveFile();
    await screen.findByText("Reading archive…");
    expect(
      screen.queryByRole("button", { name: /restore company from backup/i }),
    ).not.toBeInTheDocument();

    resolvePreview(CLEAN_PREVIEW);
    expect(
      await screen.findByRole("button", { name: /restore company from backup/i }),
    ).toBeInTheDocument();
  });

  it("keeps the confirm button disabled until the typed name exactly matches, rejecting a case near-miss", async () => {
    getOrg.mockResolvedValue(ORG);
    previewBackup.mockResolvedValue(CLEAN_PREVIEW);
    renderPanel();
    await downloadAFreshExport();
    selectArchiveFile();

    const button = await screen.findByRole("button", { name: /restore company from backup/i });
    const nameInput = screen.getByLabelText(/type this company's name to confirm/i);
    expect(button).toBeDisabled();

    fireEvent.change(nameInput, { target: { value: "acme gmbh" } });
    expect(button).toBeDisabled();

    fireEvent.change(nameInput, { target: { value: ORG.name } });
    expect(button).toBeEnabled();
  });

  it("rejects a trailing space the backend would not trim either", async () => {
    getOrg.mockResolvedValue(ORG);
    previewBackup.mockResolvedValue(CLEAN_PREVIEW);
    renderPanel();
    await downloadAFreshExport();
    selectArchiveFile();

    const button = await screen.findByRole("button", { name: /restore company from backup/i });
    const nameInput = screen.getByLabelText(/type this company's name to confirm/i);

    fireEvent.change(nameInput, { target: { value: `${ORG.name} ` } });
    expect(button).toBeDisabled();

    fireEvent.change(nameInput, { target: { value: ORG.name } });
    expect(button).toBeEnabled();
  });

  it("keeps the restore button disabled until a fresh export has been downloaded this session, even once the name matches, and explains why", async () => {
    getOrg.mockResolvedValue(ORG);
    previewBackup.mockResolvedValue(CLEAN_PREVIEW);
    renderPanel();
    selectArchiveFile();

    const button = await screen.findByRole("button", { name: /restore company from backup/i });
    const nameInput = screen.getByLabelText(/type this company's name to confirm/i);
    fireEvent.change(nameInput, { target: { value: ORG.name } });

    // Name matches and there are no blocking problems, but nothing has been
    // exported this session yet -- the button must stay disabled and say why.
    expect(button).toBeDisabled();
    expect(screen.getByText(/download a fresh backup above first/i)).toBeInTheDocument();

    await downloadAFreshExport();

    expect(button).toBeEnabled();
    expect(screen.queryByText(/download a fresh backup above first/i)).not.toBeInTheDocument();
  });

  it("keeps the restore action blocked when the preview reports problems, with no way to name past it", async () => {
    getOrg.mockResolvedValue(ORG);
    previewBackup.mockResolvedValue(PROBLEM_PREVIEW);
    renderPanel();
    selectArchiveFile();

    const button = await screen.findByRole("button", { name: /restore company from backup/i });
    expect(button).toBeDisabled();
    expect(await screen.findByText(PROBLEM_PREVIEW.problems[0])).toBeInTheDocument();
    // The confirm-name affordance itself does not render while problems
    // block the restore -- there's no way to even attempt naming past it.
    expect(screen.queryByLabelText(/type this company's name to confirm/i)).not.toBeInTheDocument();

    fireEvent.click(button);
    expect(restoreBackup).not.toHaveBeenCalled();
  });

  it("says before the export that chats with Oscar are not in it", async () => {
    getOrg.mockResolvedValue(ORG);
    renderPanel();
    expect(await screen.findByText(/chats with Oscar are not in the backup/i)).toHaveTextContent(
      /notes, proposals, open cards, "always allow" answers and responsibilities/,
    );
  });

  it("says which settings are not in it, before the export and at a restore", async () => {
    getOrg.mockResolvedValue(ORG);
    const excluded = ["audit_log", "organization_settings"];
    previewBackup.mockResolvedValue({
      ...CLEAN_PREVIEW,
      manifest: { excluded, blocked_systems: [] },
    });
    restoreBackup.mockResolvedValue({ ...RESTORE_RESULT, excluded });
    renderPanel();
    expect(await screen.findByText(/of the settings only the blocked systems/i)).toHaveTextContent(
      /two-factor.*approval of new agents.*learning.*web search/i,
    );
    await downloadAFreshExport();
    selectArchiveFile();
    expect(await screen.findByText(/blocked systems of this archive/i)).toHaveTextContent(
      /are added to yours/,
    );
    fireEvent.change(await screen.findByLabelText(/type this company's name to confirm/i), {
      target: { value: ORG.name },
    });
    fireEvent.click(screen.getByRole("button", { name: /restore company from backup/i }));
    expect(await screen.findByText(/check the settings now/i)).toBeInTheDocument();
    expect(screen.queryByText(/organization_settings/)).toBeNull();
  });

  it("says before and after a restore that they are missing, in words", async () => {
    getOrg.mockResolvedValue(ORG);
    const excluded = ["audit_log", "oscar_chats"];
    previewBackup.mockResolvedValue({ ...CLEAN_PREVIEW, manifest: { excluded } });
    restoreBackup.mockResolvedValue({ ...RESTORE_RESULT, excluded });
    renderPanel();
    await downloadAFreshExport();
    selectArchiveFile();
    expect(await screen.findByText(/this archive has no chats with Oscar/i)).toHaveTextContent(
      /also the ones you have now/,
    );
    fireEvent.change(await screen.findByLabelText(/type this company's name to confirm/i), {
      target: { value: ORG.name },
    });
    fireEvent.click(screen.getByRole("button", { name: /restore company from backup/i }));
    expect(await screen.findByText(/chats with Oscar were not restored/i)).toBeInTheDocument();
    expect(screen.queryByText(/oscar_chats/)).toBeNull();
  });

  it.each([0, 2])(
    "says how many entries of the directory were left out, if any (%i)",
    async (n) => {
      getOrg.mockResolvedValue(ORG);
      previewBackup.mockResolvedValue(CLEAN_PREVIEW);
      restoreBackup.mockResolvedValue({ ...RESTORE_RESULT, directory_left_out: n });
      renderPanel();
      await downloadAFreshExport();
      selectArchiveFile();
      fireEvent.change(await screen.findByLabelText(/type this company's name to confirm/i), {
        target: { value: ORG.name },
      });
      fireEvent.click(screen.getByRole("button", { name: /restore company from backup/i }));
      await screen.findByText("Restore complete.");
      const said = screen.queryByText(/entries of “Who's who” left out/i);
      if (n === 0) expect(said).toBeNull();
      else expect(said).toHaveTextContent(/cannot be shown: 2$/);
    },
  );

  it("counts what members ended since, before and after, and what came back as ended", async () => {
    getOrg.mockResolvedValue(ORG);
    const left = { links_left_out: 1, logins_left_out: 2, permissions_left_out: 5 };
    previewBackup.mockResolvedValue({ ...CLEAN_PREVIEW, ...left });
    restoreBackup.mockResolvedValue({
      ...RESTORE_RESULT,
      ...left,
      requests_expired: 3,
      runs_ended: 4,
    });
    renderPanel();
    await downloadAFreshExport();
    selectArchiveFile();
    expect(await screen.findByText(/open requests come back as expired/i)).toBeInTheDocument();
    const said = /people have ended them.*links: 1, own logins: 2, permissions taken back: 5$/i;
    expect(screen.getByText(said)).toBeInTheDocument();
    fireEvent.change(await screen.findByLabelText(/type this company's name to confirm/i), {
      target: { value: ORG.name },
    });
    fireEvent.click(screen.getByRole("button", { name: /restore company from backup/i }));
    await screen.findByText("Restore complete.");
    expect(screen.getAllByText(said)).toHaveLength(2);
    expect(screen.getByText(/ask for it again.*requests: 3, runs: 4$/i)).toBeInTheDocument();
  });

  it.each([[[]], [["Anna Meier", "ben@example.com"]]])(
    "says that removed members come back, and names them (%j)",
    async (names) => {
      getOrg.mockResolvedValue(ORG);
      previewBackup.mockResolvedValue(CLEAN_PREVIEW);
      restoreBackup.mockResolvedValue({ ...RESTORE_RESULT, members_back: names });
      renderPanel();
      await downloadAFreshExport();
      selectArchiveFile();
      expect(await screen.findByText(/members removed since the backup/i)).toBeInTheDocument();
      fireEvent.change(await screen.findByLabelText(/type this company's name to confirm/i), {
        target: { value: ORG.name },
      });
      fireEvent.click(screen.getByRole("button", { name: /restore company from backup/i }));
      await screen.findByText("Restore complete.");
      const said = screen.queryByText(/in the organisation again, with the access/i);
      if (names.length === 0) expect(said).toBeNull();
      else expect(said).toHaveTextContent(/should not be: Anna Meier, ben@example.com$/);
    },
  );

  it("does not claim it for an archive that still has them", async () => {
    getOrg.mockResolvedValue(ORG);
    previewBackup.mockResolvedValue(CLEAN_PREVIEW);
    renderPanel();
    selectArchiveFile();
    await screen.findByText("Currently in this company → in the archive");
    expect(screen.queryByText(/this archive has no chats with Oscar/i)).toBeNull();
  });

  it("renders the current-vs-archive table counts the confirmation is based on", async () => {
    getOrg.mockResolvedValue(ORG);
    previewBackup.mockResolvedValue(CLEAN_PREVIEW);
    renderPanel();
    selectArchiveFile();

    await screen.findByText("Currently in this company → in the archive");
    const row = screen.getByText("agents").closest("tr")!;
    expect(within(row).getByText("3")).toBeInTheDocument();
    expect(within(row).getByText("5")).toBeInTheDocument();
  });

  it("invalidates the whole query cache and shows what was not restored after a successful restore", async () => {
    getOrg.mockResolvedValue(ORG);
    previewBackup.mockResolvedValue(CLEAN_PREVIEW);
    restoreBackup.mockResolvedValue(RESTORE_RESULT);
    const { spy } = renderPanel();
    await downloadAFreshExport();
    selectArchiveFile();

    const nameInput = await screen.findByLabelText(/type this company's name to confirm/i);
    fireEvent.change(nameInput, { target: { value: ORG.name } });
    const button = screen.getByRole("button", { name: /restore company from backup/i });
    expect(button).toBeEnabled();
    fireEvent.click(button);

    await waitFor(() =>
      expect(restoreBackup).toHaveBeenCalledWith(expect.any(File), ORG.name, undefined),
    );
    // A restore replaces essentially the whole tenant's data -- the whole
    // cache is dropped, not a handful of enumerated keys.
    await waitFor(() => expect(spy).toHaveBeenCalledWith());

    const summary = (await screen.findByText("Restore complete.")).closest("div")!.parentElement!;
    expect(within(summary).getByText(/not restored:/i)).toBeInTheDocument();
    expect(
      within(summary).getByText(RESTORE_RESULT.excluded.join(", "), { exact: false }),
    ).toBeInTheDocument();
  });

  it("shows the passphrase warning right alongside the export passphrase input", async () => {
    getOrg.mockResolvedValue(ORG);
    renderPanel();

    const input = await screen.findByLabelText("Passphrase (optional)");
    const warning = screen.getByText(
      /anyone with the file and the passphrase holds those credentials too/i,
    );
    expect(input.closest("section")).toContainElement(warning);
  });
});
