// A data source that follows the source's own permissions: the line on its
// card (verbatim copy, the content schedule as {interval}), what its stored
// permissions come to, the switch in the edit drawer and the hint for a person
// who sees only what the whole organisation may.
import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

let lang: "en" | "de" = "en";
vi.mock("@/lib/i18n", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/i18n")>();
  return {
    ...actual,
    useT: () => (en: string, de?: string) => (lang === "de" ? (de ?? en) : en),
  };
});

import {
  FollowSourceAccessToggle,
  OrgWideWithoutSignInToggle,
  SourceAccessHintNotice,
  SourceAccessSummary,
} from "@/components/knowledge/source-access";
import { offersOrgWideSwitch, sourceHoldsDocuments } from "@/lib/source-access";

const FOLLOWING = {
  followSourceAccess: true,
  scheduleCron: "*/15 * * * *",
  lastAccessSweepAt: null,
  lastAccessSweepStatus: "failed" as const,
  accessReport: {
    withAccess: 40,
    orgWide: 12,
    hiddenTotal: 9,
    reasonsFrom: "sweep",
    reasonsAt: "2026-12-03T02:00:00Z",
    hidden: [
      { reason: "site_group", count: 3 },
      { reason: "access_missing", count: 1 },
    ],
  },
};

describe("SourceAccessSummary", () => {
  beforeEach(() => {
    lang = "en";
  });

  it("states the verbatim line with the content schedule as the interval", () => {
    render(<SourceAccessSummary source={FOLLOWING} provider="microsoft" />);
    expect(
      screen.getByText(
        "Access follows SharePoint permissions; content changes apply within every 15 minutes, permission changes by the next nightly check.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("40 documents with permissions, 12 shared with the whole organisation."),
    ).toBeInTheDocument();
    // The total is the stored count; the reasons are the newest run's, dated.
    const at = new Date("2026-12-03T02:00:00Z").toLocaleString();
    expect(
      screen.getByText(
        `9 hidden from everyone — from the last check on ${at}: classic site group (3), no permissions delivered (1)`,
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Last permission check: — · failed")).toBeInTheDocument();
  });

  it("states the hidden total even when the newest run counted no reason, in German too", () => {
    lang = "de";
    render(
      <SourceAccessSummary
        source={{
          ...FOLLOWING,
          accessReport: { ...FOLLOWING.accessReport, hidden: [], reasonsAt: null },
        }}
      />,
    );
    expect(screen.getByText("9 für niemanden sichtbar")).toBeInTheDocument();
  });

  it("reads 'manual sync' without a schedule, in German too", () => {
    lang = "de";
    render(
      <SourceAccessSummary
        source={{ ...FOLLOWING, scheduleCron: null, lastAccessSweepStatus: null }}
        provider="microsoft"
      />,
    );
    expect(
      screen.getByText(
        "Zugriff folgt den SharePoint-Berechtigungen; Inhaltsänderungen gelten nach manuellem Sync, Rechteänderungen nach der nächsten nächtlichen Prüfung.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Noch keine Rechteprüfung.")).toBeInTheDocument();
  });

  it("names the source's own permission schedule instead of the nightly check", () => {
    render(
      <SourceAccessSummary
        source={{ ...FOLLOWING, accessScheduleCron: "0 */4 * * *" }}
        provider="microsoft"
      />,
    );
    expect(
      screen.getByText(
        "Access follows SharePoint permissions; content changes apply within every 15 minutes, permission changes by the next permission check (every 4 hours).",
      ),
    ).toBeInTheDocument();
  });

  it("names the source's own permission schedule in German too", () => {
    lang = "de";
    render(<SourceAccessSummary source={{ ...FOLLOWING, accessScheduleCron: "30 2 * * *" }} />);
    expect(
      screen.getByText(
        "Zugriff folgt den Berechtigungen der Quelle; Inhaltsänderungen gelten nach alle 15 Minuten, Rechteänderungen nach der nächsten Rechteprüfung (täglich um 2:30 Uhr).",
      ),
    ).toBeInTheDocument();
  });

  it("shows nothing for a source that does not follow permissions", () => {
    const { container } = render(
      <SourceAccessSummary source={{ ...FOLLOWING, followSourceAccess: false }} />,
    );
    expect(container).toBeEmptyDOMElement();
  });
});

describe("FollowSourceAccessToggle", () => {
  beforeEach(() => {
    lang = "en";
  });

  it("is labelled and warns that held documents stay hidden once turned on", () => {
    const onChange = vi.fn();
    const { rerender } = render(
      <FollowSourceAccessToggle
        checked={false}
        saved={false}
        holdsDocuments
        sweepsAccess
        onChange={onChange}
      />,
    );
    fireEvent.click(screen.getByRole("checkbox", { name: "Follow source permissions" }));
    expect(onChange).toHaveBeenCalledWith(true);
    expect(screen.queryByText(/stay hidden/)).not.toBeInTheDocument();
    rerender(
      <FollowSourceAccessToggle
        checked
        saved={false}
        holdsDocuments
        sweepsAccess
        onChange={onChange}
      />,
    );
    expect(
      screen.getByText(
        "Its documents stay hidden until their permissions have been read. Saving starts a permission check right away.",
      ),
    ).toBeInTheDocument();
  });

  it("promises a check on save only when the connector can run one", () => {
    render(
      <FollowSourceAccessToggle
        checked
        saved={false}
        holdsDocuments
        sweepsAccess={false}
        onChange={vi.fn()}
      />,
    );
    expect(
      screen.getByText("Its documents stay hidden until their permissions have been read."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Saving starts/)).not.toBeInTheDocument();
  });

  it("warns who sees the documents when it is turned off, in German too", () => {
    const props = { saved: true, holdsDocuments: true, sweepsAccess: true, onChange: vi.fn() };
    const { rerender } = render(<FollowSourceAccessToggle checked {...props} />);
    expect(screen.queryByRole("note")).not.toBeInTheDocument();
    rerender(<FollowSourceAccessToggle checked={false} {...props} />);
    expect(
      screen.getByText(
        "Turning this off shows these documents to everyone who can use this knowledge base.",
      ),
    ).toBeInTheDocument();
    lang = "de";
    rerender(<FollowSourceAccessToggle checked={false} {...props} />);
    expect(
      screen.getByText(
        "Wenn du das ausschaltest, sehen alle, die diese Wissensdatenbank nutzen dürfen, diese Dokumente.",
      ),
    ).toBeInTheDocument();
  });

  it("speaks German", () => {
    lang = "de";
    render(
      <FollowSourceAccessToggle
        checked
        saved
        holdsDocuments={false}
        sweepsAccess
        onChange={vi.fn()}
      />,
    );
    expect(
      screen.getByRole("checkbox", { name: "Berechtigungen der Quelle übernehmen" }),
    ).toBeChecked();
  });
});

describe("SourceAccessHintNotice", () => {
  it("asks the person to connect their own account, by provider", () => {
    lang = "en";
    const { rerender } = render(
      <SourceAccessHintNotice hint={{ plugin: "microsoft365", connectProvider: "microsoft" }} />,
    );
    expect(
      screen.getByText(/Connect your Microsoft account to see documents shared with you\./),
    ).toBeInTheDocument();
    lang = "de";
    rerender(
      <SourceAccessHintNotice hint={{ plugin: "microsoft365", connectProvider: "microsoft" }} />,
    );
    expect(
      screen.getByText(
        /Verbinde dein Microsoft-Konto, um Dokumente zu sehen, die für dich freigegeben sind\./,
      ),
    ).toBeInTheDocument();
  });

  it("says nothing without a hint", () => {
    const { container } = render(<SourceAccessHintNotice hint={null} />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("sourceHoldsDocuments", () => {
  it("trusts the access report when the stored count reads 0", () => {
    expect(sourceHoldsDocuments({ docCount: 0, accessReport: FOLLOWING.accessReport })).toBe(true);
    expect(
      sourceHoldsDocuments({
        docCount: 0,
        accessReport: { ...FOLLOWING.accessReport, withAccess: 0, hiddenTotal: 3 },
      }),
    ).toBe(true);
    expect(sourceHoldsDocuments({ docCount: 2, accessReport: null })).toBe(true);
    expect(
      sourceHoldsDocuments({
        docCount: 0,
        accessReport: { ...FOLLOWING.accessReport, withAccess: 0, hiddenTotal: 0 },
      }),
    ).toBe(false);
    expect(sourceHoldsDocuments({ docCount: undefined, accessReport: null })).toBe(false);
  });
});

describe("organisation-wide documents without a sign-in", () => {
  beforeEach(() => {
    lang = "en";
  });

  it("is offered only while following is on, for a connector that carries permissions", () => {
    expect(offersOrgWideSwitch({ carriesAccess: true }, true)).toBe(true);
    expect(offersOrgWideSwitch({ carriesAccess: true }, false)).toBe(false);
    expect(offersOrgWideSwitch({ carriesAccess: false }, true)).toBe(false);
    expect(offersOrgWideSwitch({}, true)).toBe(false);
    expect(offersOrgWideSwitch(undefined, true)).toBe(false);
  });

  it("is labelled, explains both states and warns about guests only when turned on", () => {
    const onChange = vi.fn();
    const { rerender } = render(
      <OrgWideWithoutSignInToggle
        checked={false}
        saved={false}
        provider="microsoft"
        onChange={onChange}
      />,
    );
    const box = screen.getByRole("checkbox", {
      name: "Show organisation-wide documents to everyone",
    });
    expect(box).not.toBeChecked();
    expect(
      screen.getByText(
        "Off: documents shared with the whole organisation are shown only to people whose own Microsoft login confirms them as members. People without their own login, guests and runs without a person (such as scheduled agents) don't see them. On: every member and every run without a person sees them.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("note")).not.toBeInTheDocument();
    fireEvent.click(box);
    expect(onChange).toHaveBeenCalledWith(true);

    rerender(
      <OrgWideWithoutSignInToggle checked saved={false} provider="microsoft" onChange={onChange} />,
    );
    expect(
      screen.getByText(
        "Guests in oc8 without their own Microsoft login will see these documents too.",
      ),
    ).toBeInTheDocument();
    // Already on when the drawer opened: nothing new to warn about.
    rerender(<OrgWideWithoutSignInToggle checked saved provider="microsoft" onChange={onChange} />);
    expect(screen.queryByRole("note")).not.toBeInTheDocument();
  });

  it("speaks German", () => {
    lang = "de";
    render(
      <OrgWideWithoutSignInToggle checked saved={false} provider="microsoft" onChange={vi.fn()} />,
    );
    expect(
      screen.getByRole("checkbox", { name: "Organisationsweite Dokumente allen zeigen" }),
    ).toBeChecked();
    expect(
      screen.getByText(
        "Aus: Dokumente, die für die ganze Organisation freigegeben sind, sehen nur Personen, deren eigenes Microsoft-Konto sie als Mitglied bestätigt. Personen ohne eigenes Konto, Gäste und Läufe ohne Person (etwa geplante Agenten) sehen sie nicht. An: Alle Mitglieder und alle Läufe ohne Person sehen sie.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Auch Gäste in oc8 ohne eigenes Microsoft-Konto sehen diese Dokumente dann.",
      ),
    ).toBeInTheDocument();
  });

  it("names the restriction on the card while the switch is off", () => {
    const line = "Organisation-wide documents: only for people with their own Microsoft login.";
    const { rerender } = render(<SourceAccessSummary source={FOLLOWING} provider="microsoft" />);
    expect(screen.getByText(line)).toBeInTheDocument();
    rerender(
      <SourceAccessSummary
        source={{ ...FOLLOWING, orgWideWithoutSignIn: true }}
        provider="microsoft"
      />,
    );
    expect(screen.queryByText(line)).not.toBeInTheDocument();
    lang = "de";
    rerender(
      <SourceAccessSummary
        source={{ ...FOLLOWING, orgWideWithoutSignIn: false }}
        provider="microsoft"
      />,
    );
    expect(
      screen.getByText(
        "Organisationsweite Dokumente: nur für Personen mit eigenem Microsoft-Konto.",
      ),
    ).toBeInTheDocument();
  });
});
