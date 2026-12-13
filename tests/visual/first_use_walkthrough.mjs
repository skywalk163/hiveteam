// T-0813 首访体验走查：真实浏览器里点一遍，把结论落到 stdout。
// 用法：node tests/visual/first_use_walkthrough.mjs <baseURL>
// 依赖：本地 playwright（本机 /tmp/pw/node_modules），浏览器用 playwright 自带 chromium。
const pw = process.env.PW_MODULE || "/tmp/pw/node_modules/playwright/index.mjs";
let chromium;
try {
  ({ chromium } = await import(pw));
} catch (e) {
  console.error("跳过：没找到 playwright（设置 PW_MODULE 指向本地 playwright）", e.message);
  process.exit(0);
}

const base = process.argv[2] || "http://127.0.0.1:8765/dashboard.html";
const results = [];
function check(name, ok, detail = "") {
  results.push({ name, ok, detail });
  console.log(`${ok ? "PASS" : "FAIL"} ${name}${detail ? " — " + detail : ""}`);
}

const browser = await chromium.launch();
const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
const page = await ctx.newPage();
const writes = [];
page.on("request", (r) => {
  const m = r.method();
  if (m !== "GET" && m !== "HEAD" && m !== "OPTIONS") writes.push(`${m} ${r.url()}`);
});

// 1. 首访：引导自动出现、可关、记住、可从右上角再开
await page.goto(base + "?demo=1");
await page.waitForSelector(".chip", { timeout: 15000 });
const guideVisible = await page.isVisible("#guideDialog");
check("首访自动出现 3 步引导", guideVisible);
const stepText = await page.textContent("#guideBody");
check("第一步在讲「这是什么」", /流水线|一张卡/.test(stepText || ""), (stepText || "").slice(0, 24));
await page.click("#guideNext");
await page.click("#guideNext");
check("第三步按钮变成「开始看」", (await page.textContent("#guideNext")).includes("开始看"));
await page.click("#guideNext");
check("走完自动关闭", !(await page.isVisible("#guideDialog")));
await page.reload();
await page.waitForSelector(".chip");
check("刷新后不再打扰", !(await page.isVisible("#guideDialog")));
await page.click("#guideOpen");
check("右上角「这是啥」能再打开", await page.isVisible("#guideDialog"));
await page.keyboard.press("Escape");
check("Esc 能关", !(await page.isVisible("#guideDialog")));

// 2. 搜索：卡号 / 标题 / 空态
const tid = "T-0671";
await page.fill("#searchInput", tid);
await page.waitForTimeout(150);
const visibleTids = await page.$$eval('.chip[data-tid]', (els) => els.map((e) => e.dataset.tid));
check("搜卡号只留下目标卡", visibleTids.length >= 1 && visibleTids.every((t) => t === tid), visibleTids.join(","));
check("命中卡高亮", (await page.getAttribute(`.chip[data-tid="${tid}"]`, "data-hit")) === "1");
await page.fill("#searchInput", "LightPrism");
await page.waitForTimeout(150);
check("按标题也能搜到", (await page.$$('.chip[data-tid]')).length >= 1);
await page.fill("#searchInput", "T-999999");
await page.waitForTimeout(150);
check("空结果给明确空态", await page.isVisible("#emptyHint"));
check("空结果不报错", (await page.textContent("#emptyHint")).includes("没有找到"));
await page.click("#searchClear");
check("清空后恢复全量", (await page.$$('.chip[data-tid]')).length > 1);

// 3. 筛选
await page.click('.filter[data-filter="done"]');
await page.waitForTimeout(150);
check("「已完成」筛选生效", (await page.$$('#col-done .chip[data-tid]')).length >= 1);
await page.click('.filter[data-filter="all"]');

// 4. 详情与深链：点开写 hash、刷新仍开同一张
await page.click(`.chip[data-tid="${tid}"]`);
await page.waitForSelector("#cardDetail.show");
check("点卡打开详情", await page.isVisible("#detailDialog"));
check("打开详情后地址带 #T-xxxx", page.url().endsWith("#" + tid), page.url());
await page.reload();
await page.waitForSelector("#cardDetail.show", { timeout: 15000 });
check("带 hash 刷新仍打开同一张", (await page.textContent("#detailTid")).includes(tid));
await page.click("#detailClose");
check("关闭详情后 hash 清掉", !page.url().includes("#" + tid));

// 5. 试卡沙箱：只动前端，无写请求
const before = await page.$$eval("#sandboxTrack .sb-cell", (els) => els.length);
check("沙箱是 5 步", before === 5);
check("沙箱有「示例，不写生产」标注", (await page.textContent("#sandboxTag")).includes("示例"));
await page.click("#sandboxRun");
await page.waitForFunction(() => {
  const cells = document.querySelectorAll("#sandboxTrack .sb-cell");
  return cells.length && cells[cells.length - 1].hasAttribute("data-on");
}, null, { timeout: 8000 });
check("试跑能走到第 5 步", (await page.getAttribute('#sandboxTrack .sb-cell[data-step="done"]', "data-on")) === "1");
check("沙箱没发写请求", writes.length === 0, writes.join("; "));
await page.reload();
await page.waitForSelector(".chip");
check("刷新回到真实/示例数据（沙箱不落盘）", (await page.$$('#sandboxTrack .sb-cell[data-on]')).length === 1);

// 5b. 接口不在时降级示例数据，文案是观众话术、不含调试命令
const off = await ctx.newPage();
await off.goto(base);
await off.waitForSelector("#banner:not([hidden])", { timeout: 15000 });
const banner = await off.textContent("#banner");
check("断网降级有观众话术", /示例数据/.test(banner) && /恢复/.test(banner), banner.trim().slice(0, 40));
check("断网文案不含调试命令", !/http\.server|python3|curl/.test(await off.innerHTML("#banner")));
await off.close();

// 6. 390×844 可点中
const mobile = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
const mp = await mobile.newPage();
await mp.goto(base + "?demo=1");
await mp.waitForSelector(".chip");
await mp.evaluate(() => localStorage.setItem("hiveteam.guide.v1", "1"));
await mp.reload();
await mp.waitForSelector(".chip");
const firstChip = mp.locator('.chip[data-tid]').first();
await firstChip.scrollIntoViewIfNeeded();
const box = await firstChip.boundingBox();
const hit = await mp.evaluate(({ x, y }) => {
  const el = document.elementFromPoint(x, y);
  return !!(el && el.closest(".chip"));
}, { x: box.x + box.width / 2, y: box.y + box.height / 2 });
check("390×844 卡片可点中", hit === true);
await mp.tap('.chip[data-tid]');
await mp.waitForSelector("#cardDetail.show");
check("手机端点卡能开详情", await mp.isVisible("#detailDialog"));

// 7. Tab / Enter 可达
await page.keyboard.press("Escape");
const order = await page.evaluate(() => {
  const focusables = Array.from(document.querySelectorAll("button, input, [tabindex]"))
    .filter((el) => !el.disabled && el.offsetParent !== null);
  return focusables.slice(0, 8).map((el) => el.id || el.className);
});
check("Tab 顺序里能走到搜索框与按钮", order.some((x) => x === "searchInput") && order.some((x) => /filter/.test(x)), order.join(" > "));

await browser.close();
const failed = results.filter((r) => !r.ok);
console.log(`\n=== ${results.length - failed.length} 通过 / ${failed.length} 失败 ===`);
if (failed.length) process.exit(1);