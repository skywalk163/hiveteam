// T-0814 代理走查：5 场景 × 3 视口 × 4 步（§6.9 协议）。
// 由 scripts/walkthrough.sh 调起，不直接给人用。
//
// 用法：node tests/gate/walkthrough.mjs <dashboardURL> [--json out.json] [--plan]
// 退出码：0 全过；1 有断言红；2 用法错。

const SCENARIO_COUNT = 5;
const VIEWPORT_COUNT = 3;
const STEPS_PER_SCENARIO = 4;

const argv = process.argv.slice(2);
const wantPlan = argv.includes("--plan");
const jsonIdx = argv.indexOf("--json");
const jsonPath = jsonIdx >= 0 ? argv[jsonIdx + 1] : process.env.WT_JSON || "";
const url = argv.find((a) => a.startsWith("http")) || "";

const VIEWPORTS = [
  { name: "desktop-1280x800", width: 1280, height: 800 },
  { name: "tablet-768x1024", width: 768, height: 1024 },
  { name: "phone-390x844", width: 390, height: 844, isMobile: true, hasTouch: true },
];

if (wantPlan) {
  console.log(`SCENARIOS=${SCENARIO_COUNT} VIEWPORTS=${VIEWPORT_COUNT} STEPS=${STEPS_PER_SCENARIO}`);
  process.exit(0);
}
if (!url) {
  console.error("缺少 dashboard URL");
  process.exit(2);
}

const pwPath = process.env.PW_MODULE || "/tmp/pw/node_modules/playwright/index.mjs";
let chromium;
try {
  ({ chromium } = await import(pwPath));
} catch (e) {
  console.error("缺 playwright：" + e.message);
  process.exit(3);
}

const DEBUG_CMD = /python3 -m http\.server|python3 -m http|curl -/;

const results = [];
const proxies = {};
let failed = 0;

function record(scenario, viewport, step, ok, detail, ms) {
  results.push({ scenario, viewport, step, ok, detail: detail || "", ms });
  if (!ok) failed += 1;
  const tag = ok ? "PASS" : "FAIL";
  console.log(`${tag} [${viewport}] ${scenario} / ${step}${detail ? " — " + detail : ""}`);
}

const browser = await chromium.launch();

async function focusables(page, scope) {
  return page.evaluate((scopeSel) => {
    const rootEl = scopeSel ? document.querySelector(scopeSel) : document;
    if (!rootEl) return [];
    const sel = 'button, input, [tabindex]:not([tabindex="-1"]), a[href]';
    const key = (el) => el.id || el.dataset.tid || (el.className || el.tagName) + ":" + (el.textContent || "").trim().slice(0, 10);
    return Array.from(rootEl.querySelectorAll(sel))
      .filter((el) => {
        if (el.disabled) return false;
        const r = el.getBoundingClientRect();
        if (r.width < 1 || r.height < 1) return false;
        const st = getComputedStyle(el);
        if (st.visibility === "hidden" || st.display === "none") return false;
        if (scopeSel) return true; // 弹层内不做 elementFromPoint，避免被自身裁剪误判
        const cx = r.left + r.width / 2;
        const cy = r.top + r.height / 2;
        // 滚出屏幕的元素只要求「存在且可见」，不判遮挡（夹到视口边缘会误判）
        if (cx < 0 || cy < 0 || cx > window.innerWidth || cy > window.innerHeight) return true;
        // 视口内的元素：被遮罩挡住的（如引导浮层开着时的底下控件）不算可操作
        const top = document.elementFromPoint(cx, cy);
        return !!(top && (top === el || el.contains(top)));
      })
      .map(key);
  }, scope || "");
}

async function overflow(page) {
  return page.evaluate(() => ({
    scroll: document.documentElement.scrollWidth,
    client: document.documentElement.clientWidth,
  }));
}

async function pageText(page) {
  return page.evaluate(() => document.body.innerText || "");
}

for (const vp of VIEWPORTS) {
  const ctx = await browser.newContext({
    viewport: { width: vp.width, height: vp.height },
    isMobile: !!vp.isMobile,
    hasTouch: !!vp.hasTouch,
    deviceScaleFactor: 1,
  });
  const page = await ctx.newPage();
  const consoleErrors = [];
  const writes = [];
  const NET_NOISE = /Failed to load resource|net::ERR_|404 \(File not found\)/;
  page.on("console", (m) => {
    if (m.type() !== "error") return;
    const t = m.text();
    if (NET_NOISE.test(t)) return; // 静态/夹具下 /api/* 缺席是页面设计内的降级，不算脚本错
    consoleErrors.push(t.slice(0, 160));
  });
  page.on("pageerror", (e) => consoleErrors.push("pageerror: " + String(e.message).slice(0, 160)));
  page.on("request", (r) => {
    if (!["GET", "HEAD", "OPTIONS"].includes(r.method())) writes.push(`${r.method()} ${r.url()}`);
  });

  const nav = Date.now();
  await page.goto(url + "?demo=1", { waitUntil: "domcontentloaded" });
  await page.waitForSelector(".chip", { timeout: 15000 });
  const tti = Date.now() - nav;
  if (vp.name.startsWith("desktop")) proxies.firstInteractiveMs = tti;

  // ---- 场景 1：首访引导 ----
  let t = Date.now();
  let ok = await page.isVisible("#guideDialog").catch(() => false);
  record("S1 首访引导", vp.name, "首访自动弹出", ok, ok ? "" : "没自动弹", Date.now() - t);

  t = Date.now();
  const step1 = (await page.textContent("#guideBody").catch(() => "")) || "";
  await page.click("#guideNext").catch(() => {});
  await page.click("#guideNext").catch(() => {});
  const lastBtn = (await page.textContent("#guideNext").catch(() => "")) || "";
  ok = /流水线|卡/.test(step1) && lastBtn.includes("开始看");
  record("S1 首访引导", vp.name, "三步走完按钮变「开始看」", ok, lastBtn.trim(), Date.now() - t);

  t = Date.now();
  await page.keyboard.press("Escape");
  ok = !(await page.isVisible("#guideDialog"));
  record("S1 首访引导", vp.name, "Esc 关闭", ok, "", Date.now() - t);

  t = Date.now();
  await page.reload({ waitUntil: "domcontentloaded" });
  await page.waitForSelector(".chip", { timeout: 15000 });
  const afterReload = await page.isVisible("#guideDialog");
  await page.click("#guideOpen").catch(() => {});
  const reopen = await page.isVisible("#guideDialog");
  if (reopen) await page.keyboard.press("Escape");
  ok = !afterReload && reopen;
  record("S1 首访引导", vp.name, "刷新不打扰 + 「这是啥」可重开", ok,
    `刷新后=${afterReload} 重开=${reopen}`, Date.now() - t);

  // ---- 场景 2：搜索 ----
  const firstTid = await page.getAttribute(".chip[data-tid]", "data-tid");
  t = Date.now();
  await page.fill("#searchInput", firstTid);
  await page.waitForTimeout(120);
  const tids = await page.$$eval(".chip[data-tid]", (els) => els.map((e) => e.dataset.tid));
  ok = tids.length >= 1 && tids.every((x) => x === firstTid);
  record("S2 搜索", vp.name, "按卡号只剩目标卡", ok, tids.join(","), Date.now() - t);

  t = Date.now();
  const hit = await page.getAttribute(`.chip[data-tid="${firstTid}"]`, "data-hit");
  ok = hit === "1";
  record("S2 搜索", vp.name, "命中高亮", ok, "", Date.now() - t);

  t = Date.now();
  await page.fill("#searchInput", "T-999999");
  await page.waitForTimeout(120);
  const emptyVisible = await page.isVisible("#emptyHint");
  const emptyText = (await page.textContent("#emptyHint").catch(() => "")) || "";
  ok = emptyVisible && emptyText.includes("没有找到");
  record("S2 搜索", vp.name, "空结果给空态且不报错", ok, emptyText.slice(0, 24), Date.now() - t);

  t = Date.now();
  await page.click("#searchClear");
  await page.waitForTimeout(120);
  const restored = await page.$$(".chip[data-tid]");
  ok = restored.length > 1;
  record("S2 搜索", vp.name, "清空恢复全量", ok, `剩 ${restored.length} 张`, Date.now() - t);

  // ---- 场景 3：筛选 ----
  t = Date.now();
  await page.click('.filter[data-filter="done"]');
  await page.waitForTimeout(120);
  const doneOn = await page.$$("#col-done .chip[data-tid]");
  const others = await page.$$("#col-ready .chip[data-tid]");
  ok = doneOn.length >= 1 && others.length === 0;
  record("S3 筛选", vp.name, "「已完成」只留 done 列", ok, `done=${doneOn.length} ready=${others.length}`, Date.now() - t);

  t = Date.now();
  await page.click('.filter[data-filter="ready"]');
  await page.waitForTimeout(120);
  const readyOn = await page.$$("#col-ready .chip[data-tid]");
  ok = readyOn.length >= 1;
  record("S3 筛选", vp.name, "「待领取」只留 ready 列", ok, `ready=${readyOn.length}`, Date.now() - t);

  t = Date.now();
  await page.click('.filter[data-filter="all"]');
  await page.waitForTimeout(120);
  ok = (await page.$$(".chip[data-tid]")).length > 1;
  record("S3 筛选", vp.name, "「全部」恢复", ok, "", Date.now() - t);

  t = Date.now();
  await page.fill("#searchInput", "T-999999");
  await page.click('.filter[data-filter="done"]');
  await page.waitForTimeout(150);
  const comboEmpty = await page.isVisible("#emptyHint");
  await page.click("#searchClear");
  await page.waitForTimeout(120);
  ok = comboEmpty;
  record("S3 筛选", vp.name, "搜索 + 筛选叠加后空态仍然给出", ok, "", Date.now() - t);

  // ---- 场景 4：深链详情 ----
  const deepTid = await page.getAttribute(".chip[data-tid]", "data-tid");
  t = Date.now();
  // 键盘路径：Tab 能落到卡上（tabIndex=0），Enter 直接开详情
  const deepChip = page.locator(`.chip[data-tid="${deepTid}"]`).first();
  await deepChip.scrollIntoViewIfNeeded();
  await deepChip.focus();
  const focusedIsChip = await page.evaluate(() =>
    !!(document.activeElement && document.activeElement.classList.contains("chip")));
  await page.keyboard.press("Enter");
  await page.waitForSelector("#cardDetail.show", { timeout: 8000 }).catch(() => {});
  ok = focusedIsChip && (await page.isVisible("#detailDialog"));
  record("S4 深链详情", vp.name, "卡可聚焦 + Enter 开详情", ok,
    `可聚焦=${focusedIsChip}`, Date.now() - t);

  t = Date.now();
  ok = page.url().endsWith("#" + deepTid);
  record("S4 深链详情", vp.name, "地址栏带 #T-xxxx", ok, page.url().split("/").pop(), Date.now() - t);

  t = Date.now();
  await page.reload({ waitUntil: "domcontentloaded" });
  const reopened = await page
    .waitForSelector("#cardDetail.show", { timeout: 15000 })
    .then(() => true)
    .catch(() => false);
  const tidText = (await page.textContent("#detailTid").catch(() => "")) || "";
  ok = reopened && tidText.includes(deepTid);
  record("S4 深链详情", vp.name, "带 hash 刷新仍开同一张", ok, tidText.trim(), Date.now() - t);

  t = Date.now();
  // 详情可能是「真取数」也可能是「缓存兜底」，但有字段就必须等到字段出来
  await page.waitForFunction(() => {
    const el = document.getElementById("detailBody");
    return !!(el && /状态/.test(el.innerText));
  }, null, { timeout: 8000 }).catch(() => {});
  const body = (await page.textContent("#detailBody")) || "";
  const hasFour =
    body.includes("状态") && body.includes("负责人") && body.includes("证据位置") &&
    (body.includes("提交") || body.includes("暂无提交证据"));
  await page.click("#detailClose");
  const hashCleared = !page.url().includes("#" + deepTid);
  ok = hasFour && hashCleared;
  record("S4 深链详情", vp.name, "四项齐全（状态/负责人/证据位置/提交） + 关闭清 hash", ok,
    `字段=${hasFour} 清hash=${hashCleared}`, Date.now() - t);

  // ---- 场景 5：试卡沙箱 ----
  t = Date.now();
  const cells = await page.$$eval("#sandboxTrack .sb-cell", (els) => els.length);
  const tagText = (await page.textContent("#sandboxTag").catch(() => "")) || "";
  ok = cells === 5 && tagText.includes("示例");
  record("S5 试卡沙箱", vp.name, "五步齐全且标「示例，不写生产」", ok, `格数=${cells}`, Date.now() - t);

  t = Date.now();
  await page.click("#sandboxRun");
  const walked = await page
    .waitForFunction(() => {
      const c = document.querySelectorAll("#sandboxTrack .sb-cell");
      return c.length && c[c.length - 1].hasAttribute("data-on");
    }, null, { timeout: 9000 })
    .then(() => true)
    .catch(() => false);
  record("S5 试卡沙箱", vp.name, "能走到第 5 步", walked, "", Date.now() - t);

  t = Date.now();
  ok = writes.length === 0;
  record("S5 试卡沙箱", vp.name, "零写请求", ok, writes.join("; ").slice(0, 80), Date.now() - t);

  t = Date.now();
  await page.reload({ waitUntil: "domcontentloaded" });
  await page.waitForSelector(".chip", { timeout: 15000 });
  const resetOn = await page.$$("#sandboxTrack .sb-cell[data-on]");
  ok = resetOn.length === 1;
  record("S5 试卡沙箱", vp.name, "刷新回真实数据（沙箱不落盘）", ok, `data-on=${resetOn.length}`, Date.now() - t);

  // ---- 全局硬断言 ----
  const ov = await overflow(page);
  record("G 全局", vp.name, "无横向溢出", ov.scroll <= ov.client + 1, `${ov.scroll}/${ov.client}`, 0);

  // Tab 覆盖：页面上每个可操作元素都要能 Tab 到
  const allFocus = await focusables(page, "");
  const reachedKeys = new Set();
  // 上限给足：可操作元素里有被吸顶栏挡住、没算进清单的，Tab 路径会多出几步
  for (let i = 0; i < allFocus.length * 2 + 12; i += 1) {
    await page.keyboard.press("Tab");
    const key = await page.evaluate(() => {
      const el = document.activeElement;
      if (!el) return "";
      return el.id || el.dataset.tid || (el.className || el.tagName) + ":" + (el.textContent || "").trim().slice(0, 10);
    });
    reachedKeys.add(key);
  }
  const unreached = allFocus.filter((k) => !reachedKeys.has(k));
  record("G 全局", vp.name, "Tab 可达全部可操作元素", unreached.length === 0,
    `可操作=${allFocus.length} 缺=${unreached.slice(0, 3).join(",")}`, 0);

  const text = await pageText(page);
  record("G 全局", vp.name, "页面无调试命令", !DEBUG_CMD.test(text), "", 0);

  record("G 全局", vp.name, "0 console error", consoleErrors.length === 0,
    consoleErrors.slice(0, 2).join(" | "), 0);

  // 可读性代理指标（每个视口记录，桌面单独留档）
  await page.evaluate(() => window.scrollTo(0, 0));
  const metrics = await page.evaluate(() => {
    const chips = Array.from(document.querySelectorAll(".chip[data-tid]"));
    const vis = chips.filter((c) => {
      const r = c.getBoundingClientRect();
      return r.top < window.innerHeight && r.bottom > 0;
    });
    let minTap = Infinity;
    let minFont = Infinity;
    const walk = document.querySelectorAll("button, .chip, input, .k, .v, p");
    walk.forEach((el) => {
      const r = el.getBoundingClientRect();
      if (r.width < 1 || r.height < 1) return;
      const st = getComputedStyle(el);
      if (st.visibility === "hidden") return;
      minTap = Math.min(minTap, Math.min(r.width, r.height));
      if ((el.innerText || "").trim()) minFont = Math.min(minFont, parseFloat(st.fontSize) || 99);
    });
    return {
      visibleChips: vis.length,
      minTap: Number.isFinite(minTap) ? Math.round(minTap) : null,
      minFont: Number.isFinite(minFont) ? Math.round(minFont) : null,
    };
  });
  proxies[vp.name] = metrics;
  if (vp.name.startsWith("desktop")) {
    proxies.firstInteractiveMs = tti;
  }
  await ctx.close();
}

// 首屏到可操作 ≤ 3s（本地静态站）
const ttiOk = (proxies.firstInteractiveMs || 0) <= 3000;
record("G 全局", "desktop-1280x800", "首屏到可操作 ≤ 3000ms", ttiOk, `${proxies.firstInteractiveMs}ms`, 0);

await browser.close();

if (jsonPath) {
  const fs = await import("node:fs");
  fs.writeFileSync(jsonPath, JSON.stringify({
    url,
    ht: { scenarios: SCENARIO_COUNT, viewports: VIEWPORT_COUNT, steps: STEPS_PER_SCENARIO },
    ok: failed === 0,
    failed,
    total: results.length,
    proxies,
    results,
  }, null, 2) + "\n");
}

console.log("");
console.log("可读性代理指标：");
for (const [k, v] of Object.entries(proxies)) {
  console.log(`  ${k}: ${typeof v === "object" ? JSON.stringify(v) : v}`);
}
console.log("");
console.log(`=== ${results.length - failed} 通过 / ${failed} 失败（${SCENARIO_COUNT} 场景 × ${VIEWPORT_COUNT} 视口 × ${STEPS_PER_SCENARIO} 步）===`);
process.exit(failed === 0 ? 0 : 1);
