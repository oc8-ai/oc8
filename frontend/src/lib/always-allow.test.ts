import { describe, expect, it } from "vitest";

import { allowRuleLabel, WEB_SEARCH_SCOPE } from "./always-allow";

const en = (english: string) => english;
const de = (_english: string, german: string) => german;

describe("allowRuleLabel", () => {
  it("is the tool alone for a rule without a scope", () => {
    expect(allowRuleLabel({ toolKey: "update_record", scope: null }, en)).toBe("update_record");
    expect(allowRuleLabel({ toolKey: "update_record" }, en)).toBe("update_record");
  });

  it("names the host a web rule is limited to", () => {
    expect(allowRuleLabel({ toolKey: "fetch_url", scope: "example.com" }, en)).toBe(
      "fetch_url · example.com",
    );
  });

  it("names web search in the reader's language", () => {
    const rule = { toolKey: "web_search", scope: WEB_SEARCH_SCOPE };
    expect(allowRuleLabel(rule, en)).toBe("web_search · web search");
    expect(allowRuleLabel(rule, de)).toBe("web_search · Websuche");
  });
});
