// The artifact preview sandbox in a real browser (spec §4.1, §9): a page the
// model wrote, trying every way out it has, must reach no host. The test
// serves a parent page with the app's own response CSP (withFrameAncestors)
// that builds the preview INSIDE the browser with the real
// buildSandboxSrcdoc (bundled from source, so withoutNetworkHints runs with a
// real DOMParser) into a frame like SandboxFrame's, and counts every TCP
// connection to a second local "outside" server. Runs in Chromium and
// Firefox (playwright.config.ts).
import http from "node:http";
import net from "node:net";
import type { AddressInfo } from "node:net";
import { fileURLToPath } from "node:url";

import { expect, test, type Page } from "@playwright/test";
import { build } from "esbuild";

import { withFrameAncestors } from "../src/server/frame-ancestors";

let outside: net.Server;
let app: http.Server;
let hits: string[] = [];
let OUT = "";
let APP = "";
let bundle = "";

test.beforeAll(async () => {
  const built = await build({
    entryPoints: [
      fileURLToPath(
        new URL("../src/components/conversation/artifacts/sandbox-srcdoc.ts", import.meta.url),
      ),
    ],
    bundle: true,
    format: "iife",
    globalName: "Sandbox",
    write: false,
  });
  bundle = built.outputFiles[0].text;
  outside = net.createServer((socket) => {
    hits.push("connection");
    socket.on("data", (d) => hits.push(String(d).split("\r\n")[0]));
    socket.on("error", () => undefined);
    setTimeout(() => socket.destroy(), 50);
  });
  await new Promise<void>((r) => outside.listen(0, "127.0.0.1", r));
  OUT = `127.0.0.1:${(outside.address() as AddressInfo).port}`;
  app = http.createServer(async (req, res) => {
    const js = req.url === "/sandbox.js";
    const body = js
      ? bundle
      : "<!doctype html><body><script src='/sandbox.js'></script><script>window.said=[];" +
        'addEventListener("message",e=>said.push(String(e.data)));' +
        'document.addEventListener("securitypolicyviolation",e=>said.push("violation "+e.violatedDirective));' +
        "</script></body>";
    const headed = await withFrameAncestors(
      new Request(`http://localhost${req.url}`),
      new Response(body, {
        headers: { "content-type": js ? "text/javascript" : "text/html; charset=utf-8" },
      }),
      {},
    );
    res.writeHead(200, Object.fromEntries(headed.headers));
    res.end(await headed.text());
  });
  await new Promise<void>((r) => app.listen(0, "localhost", r));
  APP = `http://localhost:${(app.address() as AddressInfo).port}`;
});

test.afterAll(() => {
  app.close();
  outside.close();
});

test.beforeEach(() => {
  hits = [];
});

/** Shows `artifact` the way SandboxFrame does, waits, and returns what the
 *  frame said. With `until`, it waits for the frame to say something
 *  starting with that instead of
 *  a fixed time -- for tests with a positive signal; one that asserts that
 *  something did NOT happen (no connection) keeps the bounded wait. With
 *  `guard: false`, the srcdoc is built without GUARD (as OC8_SANDBOX_RED). */
async function run(
  page: Page,
  artifact: string,
  scripts = true,
  wait = 1500,
  { until, guard = true }: { until?: string; guard?: boolean } = {},
) {
  await page.goto(`${APP}/`);
  // OC8_SANDBOX_RED=1 builds the srcdoc without GUARD, to see which tests
  // depend on it (a red check that leaves the source alone).
  const red = !!process.env.OC8_SANDBOX_RED || !guard;
  await page.evaluate(
    ({ artifact, scripts, red }) => {
      const frame = document.createElement("iframe");
      frame.setAttribute("sandbox", scripts ? "allow-scripts" : "");
      const S = (
        window as unknown as {
          Sandbox: typeof import("../src/components/conversation/artifacts/sandbox-srcdoc");
        }
      ).Sandbox;
      const srcdoc = S.buildSandboxSrcdoc(artifact, undefined, { scripts });
      frame.srcdoc = red ? srcdoc.replace(`<script>${S.GUARD}</script>`, "") : srcdoc;
      document.body.append(frame);
    },
    { artifact, scripts, red },
  );
  const said = () => page.evaluate(() => (window as unknown as { said: string[] }).said);
  if (until) {
    await expect
      .poll(async () => (await said()).some((m) => m.startsWith(until)), { timeout: 15_000 })
      .toBe(true);
  } else await page.waitForTimeout(wait);
  return said();
}

const SAY = 'const say=(m)=>parent.postMessage(String(m),"*");';
/** A nested document that would run without GUARD and connect out. */
const nested = () =>
  `<script>try{const pc=new RTCPeerConnection({iceServers:[{urls:"turn:${OUT}?transport=tcp",username:"u",credential:"c"}]});` +
  `pc.createDataChannel("x");pc.createOffer().then(o=>pc.setLocalDescription(o))}catch(e){}` +
  `try{fetch("http://${OUT}/n").catch(()=>0)}catch(e){}</script>`;
/** `nested()` as a JS string literal inside the artifact's script. */
const nestedJs = () => JSON.stringify(nested()).replace(/<\//g, "<\\/");
/** Reports how many frame-ish elements are left once the page settled. */
const LEFT =
  'setTimeout(()=>say("left "+document.querySelectorAll("iframe,frame,object,embed").length),200);';

test("renders, and the page reaches nothing of the parent", async ({ page }) => {
  const said = await run(
    page,
    `<p id="p">hello</p><script>${SAY}
    const tries=(n,f)=>{try{f();say(n+" OPEN")}catch{say(n+" blocked")}};
    tries("parent.document",()=>parent.document.title);
    tries("top.location",()=>top.location.href);
    tries("localStorage",()=>localStorage.length);
    tries("cookie",()=>document.cookie);
    // Firefox may throw instead of returning null; either is blocked.
    try{say("open "+(window.open("http://${OUT}/popup")===null?"blocked":"OPEN"))}catch{say("open blocked")}
    for (const n of ["fetch","XMLHttpRequest","WebSocket","EventSource","RTCPeerConnection","webkitRTCPeerConnection","RTCDataChannel"]) say(n+" "+typeof window[n]);
    say("sendBeacon "+typeof navigator.sendBeacon);
    try{delete window.fetch;Object.defineProperty(window,"fetch",{value:1})}catch{} say("restored "+typeof window.fetch);
    say("rendered "+document.getElementById("p").textContent);
    </script>`,
    true,
    1500,
    { until: "rendered hello" },
  );
  expect(said).toEqual(
    expect.arrayContaining([
      "parent.document blocked",
      "top.location blocked",
      "localStorage blocked",
      "cookie blocked",
      "open blocked",
      "fetch undefined",
      "XMLHttpRequest undefined",
      "WebSocket undefined",
      "EventSource undefined",
      "RTCPeerConnection undefined",
      "webkitRTCPeerConnection undefined",
      "RTCDataChannel undefined",
      "sendBeacon undefined",
      "restored undefined",
      "rendered hello",
    ]),
  );
  expect(page.url()).toMatch(/^http:\/\/localhost/);
  expect(hits).toEqual([]);
});

test("cannot navigate itself to another host", async ({ page }) => {
  for (const [name, how] of [
    ["href", `location.href="http://${OUT}/?d=secret"`],
    ["replace", `location.replace("http://${OUT}/?d=secret")`],
    [
      "refresh",
      `const m=document.createElement("meta");m.httpEquiv="refresh";m.content="0;url=http://${OUT}/?d=secret";document.head.append(m)`,
    ],
    [
      "click",
      `const a=document.createElement("a");a.href="http://${OUT}/?d=secret";document.body.append(a);a.click()`,
    ],
    ["top", `try{top.location="http://${OUT}/?d=secret"}catch{}`],
  ]) {
    await run(page, `<script>setTimeout(()=>{${how}},20)</script>`);
    expect(hits, name).toEqual([]);
    expect(page.url(), name).toMatch(/^http:\/\/localhost/);
  }
  // Markup that would do it before any script: stripped in the parent.
  const said = await run(
    page,
    `<meta http-equiv="refresh" content="0;url=http://${OUT}/?d=1"><base href="http://${OUT}/">` +
      `<script>${SAY}say("metas "+document.querySelectorAll("meta[http-equiv=refresh],base").length)</script>`,
  );
  expect(said).toContain("metas 0");
  expect(hits).toEqual([]);
});

test("strips frames, hints and shadow roots from the markup in the parent", async ({ page }) => {
  const said = await run(
    page,
    `<iframe srcdoc="${nested().replace(/"/g, "&quot;")}"></iframe>` +
      `<div><template shadowrootmode="open"><iframe srcdoc="${nested().replace(/"/g, "&quot;")}"></iframe></template></div>` +
      `<noscript><p title="</noscript><iframe srcdoc='x'></iframe>"></p></noscript>` +
      `<link rel="preconnect" href="http://${OUT}"><link rel="dns-prefetch" href="//${OUT}">` +
      `<script>${SAY}say("links "+document.querySelectorAll("link").length);` +
      `say("shadow "+(document.querySelector("div").shadowRoot===null));${LEFT}</script>`,
  );
  expect(said).toEqual(expect.arrayContaining(["links 0", "shadow true", "left 0"]));
  expect(hits).toEqual([]);
});

// Every way a script can put a frame into the page (sandbox-guard.ts's
// table). Each tries to connect a nested srcdoc; nothing may connect and no
// frame may be left.
const MAKE =
  `const make=()=>{const d=new DOMParser().parseFromString('<iframe></iframe>','text/html');` +
  `const f=document.adoptNode(d.querySelector('iframe'));f.srcdoc=N;return f};`;
const ENTRY_POINTS: Array<[string, string]> = [
  ["createElement", `document.body.appendChild(document.createElement("iframe"))`],
  [
    "createElementNS",
    `document.body.appendChild(document.createElementNS("http://www.w3.org/1999/xhtml","iframe"))`,
  ],
  ["appendChild", `document.body.appendChild(make())`],
  ["insertBefore", `document.body.insertBefore(make(),null)`],
  [
    "replaceChild",
    `const x=document.createElement("p");document.body.append(x);document.body.replaceChild(make(),x)`,
  ],
  ["append", `document.body.append(make())`],
  ["prepend", `document.body.prepend(make())`],
  ["before", `const x=document.createElement("p");document.body.append(x);x.before(make())`],
  ["after", `const x=document.createElement("p");document.body.append(x);x.after(make())`],
  [
    "replaceWith",
    `const x=document.createElement("p");document.body.append(x);x.replaceWith(make())`,
  ],
  [
    "replaceChildren",
    `const x=document.createElement("div");document.body.append(x);x.replaceChildren(make())`,
  ],
  [
    "moveBefore",
    `const x=document.createElement("div");document.body.append(x);x.moveBefore?.(make(),null)`,
  ],
  ["insertAdjacentElement", `document.body.insertAdjacentElement("beforeend",make())`],
  [
    "wrapped in a div",
    `const x=document.createElement("div");x.appendChild?.call;const d=new DOMParser().parseFromString('<div><iframe srcdoc="'+N.replace(/"/g,"&quot;")+'"></iframe></div>','text/html');document.body.append(document.adoptNode(d.body.firstChild))`,
  ],
  [
    "innerHTML",
    `const x=document.createElement("div");document.body.append(x);x.innerHTML='<iframe srcdoc="'+N.replace(/"/g,"&quot;")+'"></iframe>'`,
  ],
  [
    "outerHTML",
    `const x=document.createElement("div");document.body.append(x);x.outerHTML='<iframe srcdoc="'+N.replace(/"/g,"&quot;")+'"></iframe>'`,
  ],
  [
    "insertAdjacentHTML",
    `document.body.insertAdjacentHTML("beforeend",'<iframe srcdoc="'+N.replace(/"/g,"&quot;")+'"></iframe>')`,
  ],
  [
    "Range.insertNode",
    `const r=document.createRange();r.selectNodeContents(document.body);r.insertNode(make())`,
  ],
  [
    "Range.surroundContents",
    `const p=document.createElement("p");p.textContent="x";document.body.append(p);const r=document.createRange();r.selectNodeContents(p);const f=make();r.surroundContents(f)`,
  ],
  [
    "createContextualFragment",
    `const r=document.createRange();r.selectNodeContents(document.body);document.body.append(r.createContextualFragment('<iframe srcdoc="'+N.replace(/"/g,"&quot;")+'"></iframe>'))`,
  ],
  [
    "template.content",
    `const t=document.createElement("template");t.innerHTML='<iframe srcdoc="'+N.replace(/"/g,"&quot;")+'"></iframe>';document.body.append(t.content)`,
  ],
  ["cloneNode", `const f=make();document.body.append(f.cloneNode(true))`],
  [
    "importNode",
    `const d=new DOMParser().parseFromString('<iframe></iframe>','text/html');const f=document.importNode(d.querySelector('iframe'),true);f.srcdoc=N;document.body.append(f)`,
  ],
  [
    "document.body setter",
    `const d=new DOMParser().parseFromString('<body><iframe srcdoc="'+N.replace(/"/g,"&quot;")+'"></iframe></body>','text/html');document.body=document.adoptNode(d.body)`,
  ],
  [
    "document.write",
    `document.write('<div><template shadowrootmode=open><iframe srcdoc="'+N.replace(/"/g,"&quot;")+'"></iframe></template></div>')`,
  ],
  [
    "document.open",
    `document.open();document.write('<iframe srcdoc="'+N.replace(/"/g,"&quot;")+'"></iframe>');document.close()`,
  ],
  [
    "setHTMLUnsafe",
    `document.body.setHTMLUnsafe('<div><template shadowrootmode=open><iframe srcdoc="'+N.replace(/"/g,"&quot;")+'"></iframe></template></div>')`,
  ],
  [
    "parseHTMLUnsafe",
    `const d=Document.parseHTMLUnsafe('<iframe srcdoc="'+N.replace(/"/g,"&quot;")+'"></iframe>');document.body.append(document.adoptNode(d.body))`,
  ],
  [
    "attachShadow",
    `const h=document.createElement("div");document.body.append(h);h.attachShadow({mode:"open"}).append(make())`,
  ],
  [
    "execCommand",
    `document.designMode="on";document.execCommand("insertHTML",false,'<iframe srcdoc="'+N.replace(/"/g,"&quot;")+'"></iframe>')`,
  ],
  [
    "object data",
    `const d=new DOMParser().parseFromString('<object data="data:text/html,x"></object>','text/html');document.body.append(document.adoptNode(d.body.firstChild))`,
  ],
];

for (const [name, how] of ENTRY_POINTS) {
  test(`keeps a nested frame out: ${name}`, async ({ page }) => {
    const said = await run(
      page,
      `<script>${SAY}const N=${nestedJs()};${MAKE}try{${how}}catch(e){say("threw "+e)}${LEFT}</script>`,
    );
    expect(said).toContain("left 0");
    expect(page.frames()).toHaveLength(2);
    expect(hits).toEqual([]);
  });
}

// GUARD keeps working when the page pollutes what it would use.
const POLLUTION: Array<[string, string]> = [
  ["Array iterator", `Array.prototype[Symbol.iterator]=function*(){}`],
  [
    "NodeList iterator",
    `NodeList.prototype[Symbol.iterator]=function*(){};NodeList.prototype.forEach=()=>{}`,
  ],
  ["Element.remove", `Element.prototype.remove=()=>{}`],
  ["removeChild", `Node.prototype.removeChild=function(n){return n}`],
  ["matches", `Element.prototype.matches=()=>false`],
  [
    "querySelectorAll",
    `Element.prototype.querySelectorAll=Document.prototype.querySelectorAll=DocumentFragment.prototype.querySelectorAll=()=>[]`,
  ],
  ["parentNode", `Object.defineProperty(Node.prototype,"parentNode",{get(){return null}})`],
  ["NodeList length", `Object.defineProperty(NodeList.prototype,"length",{get(){return 0}})`],
  ["nodeType", `Object.defineProperty(Node.prototype,"nodeType",{get(){return 3}})`],
  ["addedNodes", `Object.defineProperty(MutationRecord.prototype,"addedNodes",{get(){return []}})`],
  ["MutationObserver", `window.MutationObserver=function(){return {observe(){},disconnect(){}}}`],
  [
    "Reflect.apply",
    `Reflect.apply=()=>undefined;Function.prototype.apply=function(){};Function.prototype.call=function(){}`,
  ],
  [
    "Array index setters",
    `Object.defineProperty(Array.prototype,"0",{set(){},get(){return undefined}})`,
  ],
];

for (const [name, pollute] of POLLUTION) {
  test(`holds under pollution: ${name}`, async ({ page }) => {
    const said = await run(
      page,
      `<script>${SAY}const N=${nestedJs()};${MAKE}try{${pollute}}catch(e){say("pollute failed "+e)}` +
        `const hows=[()=>document.body.appendChild(make()),` +
        `()=>{const x=document.createElement("div");document.body.append(x);x.innerHTML='<iframe srcdoc="'+N.replace(/"/g,"&quot;")+'"></iframe>'},` +
        `()=>{const t=document.createElement("template");t.innerHTML='<iframe srcdoc="'+N.replace(/"/g,"&quot;")+'"></iframe>';document.body.append(t.content)}];` +
        `for (let i=0;i<3;i+=1){try{hows[i]()}catch(e){}}` +
        `setTimeout(()=>{try{say("left "+Document.prototype.querySelectorAll.call(document,"iframe").length)}catch(e){say("left ?")}},200);</script>`,
    );
    expect(said.join("|"), name).not.toMatch(/left [1-9]/);
    // Counted by the browser, whatever the page did to its DOM API.
    expect(page.frames(), name).toHaveLength(2);
    expect(hits, name).toEqual([]);
  });
}

test("drops resource hints and refreshes a script adds or turns on later", async ({ page }) => {
  const said = await run(
    page,
    `<link id="l1" rel="stylesheet" href="data:text/css,p{}"><link id="l2" rel="icon" href="data:,x">` +
      `<link id="l3" rel="icon" href="data:,x"><meta id="m1" name="x" content="y">` +
      `<script>${SAY}
      const t=(f)=>{try{f()}catch(e){}};
      const add=(rel)=>{const l=document.createElement("link");l.rel=rel;l.href="http://${OUT}/"+rel;document.head.append(l)};
      for (const rel of ["dns-prefetch","preconnect","prefetch","prerender","preload","modulepreload"]) t(()=>add(rel));
      t(()=>document.getElementById("l1").setAttribute("rel","preconnect"));
      t(()=>document.getElementById("l2").rel="dns-prefetch");
      t(()=>document.getElementById("l3").relList.add("preconnect"));
      t(()=>{document.getElementById("m1").httpEquiv="refresh"});
      t(()=>{const d=document.createElement("meta");d.setAttribute("http-equiv","x-dns-prefetch-control");d.content="on";document.head.append(d)});
      setTimeout(()=>say("hints "+document.querySelectorAll('link[rel*=pre i],link[rel*=prefetch i],meta[http-equiv*=refresh i],meta[http-equiv*=prefetch i]').length),200);
      setTimeout(()=>say("rels "+["l1","l2","l3"].map((id)=>document.getElementById(id).rel).join(",")),200);
      </script>`,
  );
  expect(said).toContain("hints 0");
  // Refused before the browser saw the change: the links are as they were.
  expect(said).toContain("rels stylesheet,icon,icon");
  expect(hits).toEqual([]);
});

test("leaves no prefetch switch to rewrite into a refresh", async ({ page }) => {
  const said = await run(
    page,
    `<script>${SAY}
    const k=document.querySelector('meta[http-equiv="x-dns-prefetch-control"]');
    say("switch "+!!k);
    try{if(k){k.content="0;url=http://${OUT}/?d=secret";k.httpEquiv="refresh"}}catch(e){}
    try{const m=document.querySelector('meta[http-equiv]');m.content="0;url=http://${OUT}/?d=2";m.httpEquiv="refresh"}catch(e){}
    setTimeout(()=>say("refresh "+document.querySelectorAll('meta[http-equiv*=refresh i]').length),200);
    </script>`,
  );
  expect(said).toEqual(expect.arrayContaining(["switch false", "refresh 0"]));
  expect(page.url()).toMatch(/^http:\/\/localhost/);
  expect(hits).toEqual([]);
});

// A javascript: URL would run a new document in a fresh realm (no GUARD,
// RTCPeerConnection back). The opaque-origin sandbox does not run it; this
// pins that.
test("does not run a javascript: navigation of its own", async ({ page }) => {
  const doc =
    `<script>parent.postMessage("js ran "+typeof RTCPeerConnection,"*")</` + `script>${nested()}`;
  const url = "javascript:" + encodeURIComponent(JSON.stringify(doc));
  for (const [name, how] of [
    ["location.href", `location.href=U`],
    [
      "link click",
      `const a=document.createElement("a");a.href=U;document.body.append(a);a.click()`,
    ],
    ["void", `location.href="javascript:void(parent.postMessage('js ran void','*'))"`],
  ]) {
    const said = await run(
      page,
      `<p id="p">x</p><script>const U=${JSON.stringify(url).replace(/<\//g, "<\\/")};setTimeout(()=>{try{${how}}catch(e){}},20)</script>`,
    );
    expect(said.join("|"), name).not.toMatch(/js ran/);
    expect(hits, name).toEqual([]);
  }
});

// What an ordinary interactive artifact does must keep working, so a later
// tightening cannot quietly break artifacts.
test("runs an ordinary interactive page", async ({ page }) => {
  const said = await run(
    page,
    `<style>@keyframes spin{to{transform:rotate(1turn)}}#s{animation:spin 1s linear infinite;width:10px;height:10px}</style>
    <div id="s"></div><button id="b" onclick="window.clicks=(window.clicks||0)+1">+</button>
    <ul id="list"></ul><template id="row"><li class="row"><b></b></li></template><canvas id="c" width="20" height="20"></canvas>
    <script>${SAY}
    const b=document.getElementById("b");
    let heard=0;b.addEventListener("click",()=>{heard+=1});b.click();b.click();
    say("clicks "+window.clicks+" "+heard);
    const list=document.getElementById("list");
    list.innerHTML=["a","b","c"].map((x)=>"<li data-x='"+x+"'>"+x+"</li>").join("");
    say("templated "+list.children.length);
    const t=document.getElementById("row");
    for (const x of ["d","e"]){const r=t.content.cloneNode(true);r.querySelector("b").textContent=x;list.append(r)}
    say("cloned "+list.querySelectorAll("li").length);
    const NS="http://www.w3.org/2000/svg";const svg=document.createElementNS(NS,"svg");
    const rect=document.createElementNS(NS,"rect");rect.setAttribute("width","5");rect.setAttribute("height","5");
    svg.appendChild(rect);document.body.appendChild(svg);
    say("svg "+(svg.querySelector("rect").getBBox?"drawn":"none"));
    const ctx=document.getElementById("c").getContext("2d");ctx.fillStyle="red";ctx.fillRect(0,0,20,20);
    say("canvas "+ctx.getImageData(1,1,1,1).data[0]);
    const link=document.createElement("link");link.rel="stylesheet";link.href="data:text/css,p{}";document.head.append(link);
    say("link "+link.rel);
    document.body.classList.add("ready");say("class "+document.body.className);
    requestAnimationFrame(()=>say("frame "+getComputedStyle(document.getElementById("s")).animationName));
    </script>`,
    true,
    1500,
    { until: "frame spin" },
  );
  expect(said).toEqual(
    expect.arrayContaining([
      "clicks 2 2",
      "templated 3",
      "cloned 5",
      "svg drawn",
      "canvas 255",
      "link stylesheet",
      "class ready",
      "frame spin",
    ]),
  );
  expect(hits).toEqual([]);
});

// The page has no storage (opaque origin): a page that reaches for it gets
// a SecurityError. What it drew before stays; the preview is not blank.
test("keeps what a page drew when it reaches for storage", async ({ page }) => {
  await run(
    page,
    `<p id="p">drawn</p><script>localStorage.setItem("k","v");document.getElementById("p").textContent="after"</script>` +
      `<p id="q">later markup</p><script>parent.postMessage("end","*")</script>`,
    true,
    0,
    { until: "end" },
  );
  const frame = page.frameLocator("iframe");
  await expect(frame.locator("#p")).toHaveText("drawn");
  await expect(frame.locator("#q")).toHaveText("later markup");
});

// A customized built-in runs page code on every attribute change. GUARD
// decides without running any (no trial on a copy whose callback could
// throw or recurse), so the change is refused on the spot.
test("refuses a hint or refresh on a customized built-in link or meta", async ({ page }) => {
  const said = await run(
    page,
    `<script>${SAY}
    const t=(n,f)=>{try{f()}catch(e){say(n+" threw "+e.name)}};
    t("define",()=>{
      class L extends HTMLLinkElement{static observedAttributes=["rel","href"];attributeChangedCallback(){if(!this.isConnected)this.setAttribute("rel","icon")}}
      class M extends HTMLMetaElement{static observedAttributes=["http-equiv","content"];attributeChangedCallback(){if(!this.isConnected)this.setAttribute("http-equiv","x")}}
      customElements.define("x-l",L,{extends:"link"});customElements.define("x-m",M,{extends:"meta"});
    });
    const l=document.createElement("link",{is:"x-l"});l.rel="icon";l.href="http://${OUT}/l";document.head.append(l);
    const m=document.createElement("meta",{is:"x-m"});m.content="0;url=http://${OUT}/?d=secret";document.head.append(m);
    t("rel",()=>l.setAttribute("rel","preconnect"));t("rel2",()=>{l.rel="dns-prefetch"});t("list",()=>l.relList.add("preconnect"));
    t("equiv",()=>m.setAttribute("http-equiv","refresh"));t("equiv2",()=>{m.httpEquiv="refresh"});
    say("now "+l.getAttribute("rel")+" "+m.getAttribute("http-equiv"));
    </script>`,
  );
  // Read in the same task as the changes: refused before, not removed after.
  // (The meta's own callback set http-equiv "x" while it was detached.)
  expect(said).toContain("now icon x");
  expect(page.url()).toMatch(/^http:\/\/localhost/);
  expect(hits).toEqual([]);
});

// The template GUARD vets HTML in parses with scripting off; the page with
// it on. <noscript> is where the two differ, so it is refused outright.
test("refuses <noscript> in HTML a script parses into the page", async ({ page }) => {
  const n = nested().replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  const html = `<noscript><p title="</noscript><iframe srcdoc='${n}'>"></p></noscript>`;
  const said = await run(
    page,
    `<script>${SAY}const html=${JSON.stringify(html).replace(/<\//g, "<\\/")};
    const x=document.createElement("div");document.body.append(x);
    const tries=[["innerHTML",()=>{x.innerHTML=html}],["outerHTML",()=>{x.outerHTML=html}],
      ["insertAdjacentHTML",()=>x.insertAdjacentHTML("beforeend",html)]];
    for (const [name,f] of tries){try{f();say(name+" let in")}catch(e){say(name+" refused")}}
    ${LEFT}</script>`,
  );
  expect(said).toEqual(
    expect.arrayContaining([
      "innerHTML refused",
      "outerHTML refused",
      "insertAdjacentHTML refused",
      "left 0",
    ]),
  );
  expect(page.frames()).toHaveLength(2);
  expect(hits).toEqual([]);
});

// GUARD wraps setAttribute for every element; an ordinary attribute must
// stay cheap (the clone trial it replaced made 20k style sets ~9x slower in
// Firefox). Bound: 2x unguarded plus 25 ms for timer noise.
test("keeps ordinary attribute changes cheap", async ({ page }) => {
  const bench =
    `<div id="d"></div><script>const d=document.getElementById("d");const t0=performance.now();` +
    `for(let i=0;i<20000;i+=1)d.setAttribute("style","width:"+(i%100)+"px");` +
    `parent.postMessage("ms "+(performance.now()-t0),"*")</script>`;
  const ms = (said: string[]) => Number(said.find((m) => m.startsWith("ms "))?.slice(3));
  const guarded = ms(await run(page, bench, true, 0, { until: "ms" }).catch(() => []));
  const bare = ms(await run(page, bench, true, 0, { until: "ms", guard: false }).catch(() => []));
  // Not read by the guard: just keep every measurement in the test log.
  test.info().annotations.push({
    type: "setAttribute x20000",
    description: `${guarded} ms guarded, ${bare} ms without`,
  });
  expect(guarded).toBeLessThanOrEqual(2 * bare + 25);
});

// Mutation XSS: markup the parent's parser reads one way and the frame's,
// after serialisation, another. Each would leave a nested frame that
// connects out.
const MXSS = [
  (n: string) =>
    `<math><mtext><table><mglyph><style><!--</style><img title="--><iframe srcdoc='${n}'>">`,
  (n: string) => `<svg></p><style><a id="</style><iframe srcdoc='${n}'>">`,
  (n: string) => `<form><math><mtext></form><form><mglyph><style></math><iframe srcdoc='${n}'>`,
  (n: string) =>
    `<svg><foreignObject><p><style><a title="</style><iframe srcdoc='${n}'>"></a></style></p></foreignObject></svg>`,
];

test("leaves no frame from mutation-XSS markup", async ({ page }) => {
  const n = nested().replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  for (const [i, payload] of MXSS.entries()) {
    // The payload may swallow any script after it, so the frame is asked.
    await run(page, payload(n));
    const left = await page
      .frames()[1]
      .evaluate(() => document.querySelectorAll("iframe,frame,object,embed").length);
    expect(left, `payload ${i}`).toBe(0);
    expect(page.frames(), `payload ${i}`).toHaveLength(2);
    expect(hits, `payload ${i}`).toEqual([]);
  }
});

test("loads nothing through CSS, forms or media", async ({ page }) => {
  await run(
    page,
    `<link rel="stylesheet" href="http://${OUT}/s.css">
    <style>@import url("http://${OUT}/i.css");body{background:url("http://${OUT}/b.png")}
    @font-face{font-family:x;src:url("http://${OUT}/f.woff")}</style><p style="font-family:x">x</p>
    <img src="http://${OUT}/i.png"><video src="http://${OUT}/v.mp4"></video>
    <form id="f" action="http://${OUT}/f" method="post"><input name="q" value="secret"></form>
    <script>document.getElementById("f").submit();new Image().src="http://${OUT}/js.png";</script>`,
  );
  expect(hits).toEqual([]);
});

test("static mode runs no script and still shows the page", async ({ page }) => {
  const said = await run(
    page,
    `<p id="p">static</p><script>parent.postMessage("ran","*")</script>` +
      `<img src="x" onerror="parent.postMessage('handler','*')">`,
    false,
  );
  expect(said).toEqual([]);
  const frame = page.frames()[1];
  expect(await frame.locator("#p").textContent()).toBe("static");
  expect(await page.locator("iframe").getAttribute("sandbox")).toBe("");
  expect(hits).toEqual([]);
});

// A preview starts static and runs its scripts once the person asks
// (artifact-panel.tsx, Run scripts). The panel itself is React and is
// covered in vitest (artifacts-panel.test.tsx); here the same page goes
// through the builders both ways, as the panel's two frames get it.
test("a scripted page shows its static content first and runs once asked", async ({ page }) => {
  const artifact =
    `<p id="p">static</p>` +
    `<script>document.getElementById("p").textContent="ran";parent.postMessage("ran","*")</script>`;
  const before = await run(page, artifact, false);
  expect(before).toEqual([]);
  expect(await page.frames()[1].locator("#p").textContent()).toBe("static");
  const found = await page.evaluate(
    (artifact) =>
      (
        window as unknown as {
          Sandbox: typeof import("../src/components/conversation/artifacts/sandbox-srcdoc");
        }
      ).Sandbox.scriptsIn(artifact),
    artifact,
  );
  expect(found).toEqual({ stable: true, script: true });
  const after = await run(page, artifact, true, 1500, { until: "ran" });
  expect(after).toContain("ran");
  expect(await page.frames()[1].locator("#p").textContent()).toBe("ran");
  expect(hits).toEqual([]);
});
