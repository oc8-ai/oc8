// The pages of the core sidebar (app-shell.tsx `nav`) that mobile-pages.spec.ts
// checks at phone width, each with its header title. A plain module so the
// shell's unit test (app-shell.mobile.test.tsx) can hold it against the nav
// and fail when a page is added to one and not the other.
/** The sidebar's pages (app-shell.tsx `nav`), each with its header title. */
export const PAGES: [path: string, title: string][] = [
  ["/", "Office"],
  ["/workspace", "My work"],
  ["/oscar", "Oscar"],
  ["/overview", "Company overview"],
  ["/directory", "Who's who"],
  ["/departments", "Departments"],
  ["/agents", "Agents"],
  ["/skills", "Skills"],
  ["/handoffs", "Handoffs"],
  ["/flows", "Flows"],
  ["/capas", "Capas"],
  ["/knowledge", "Knowledge"],
  ["/activity", "Activity"],
  ["/costs", "Costs"],
  ["/statistics", "Statistics"],
  ["/governance", "Access & roles"],
  ["/members", "Users"],
  ["/models", "Models"],
  ["/connections", "Connections"],
  ["/audit", "Audit"],
  ["/settings", "Settings"],
];
