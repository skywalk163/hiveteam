#!/usr/bin/env node
/**
 * T-0810 看板可用性回归：五状态 × 三视口的截图 + 结构断言。
 *
 * 为什么不是「像素零差异」：字体渲染在不同机器上必然有亚像素差，零差异断言只会制造假失败。
 * 这里做的是：
 *   1) 结构断言（真正的语义）：无横向溢出、焦点可见、Tab 能走到卡片、Enter 开详情、
 *      详情含状态/负责人/证据位置、prefers-reduced-motion 下无动画；
 *   2) 截图对比只做「尺寸一致 + 体积在 ±25% 内」的粗筛，配合结构断言定位回归。
 *
 * 用法：
 *   node tests/visual/check_dashboard.mjs --base http://127.0.0.1:8000 [--update-baseline]
 *   node tests/visual/check_dashboard.mjs --selftest        # 不启浏览器，只校验配置
 *
 * 退出码：0 通过；1 断言失败；2 参数/配置错误；3 没有 Playwright（SKIP，由 shell 决定算不算通过）
 */

import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, "../..");
const BASELINE_DIR = path.join(HERE, "baseline");
const OUT_DIR = path.join(HERE, "actual");

const VIEWPORTS = [
  { name: "1440x900", width: 1440, height: 900 },
  { name: "768x1024", width: 768, height: 1024 },
  { name: "390x844", width: 390, height: 844 },
];
const STATES = ["normal", "stale", "cold503", "empty", "offline"];

function parseArgs(argv) {
  const args = { base: "", update: false, selftest: false, only: "" };
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (a === "--base") args.base = argv[++i] || "";
    else if (a === "--update-baseline") args.update = true;
    else if (a === "--selftest") args.selftest = true;
    else if (a === "--only") args.only = argv[++i] || "";
    else if (a === "-h" || a === "--help") {
      console.log("用法: check_dashboard.mjs --base <url> [--update-baseline] [--only state] | --selftest");
      process.exit(0);
    } else {
      console.error(`未知参数：${a}`);
      process.exit(2);
    }
  }
  return args;
}

function loadChromium() {
  const candidates = [
    process.env.PLAYWRIGHT_MODULE,
    path.join(ROOT, "node_modules", "playwright"),
    "/tmp/pw/node_modules/playwright",
  ].filter(Boolean);
  for (const candidate of candidates) {
    try {
      return createRequire(path.join(candidate, "package.json"))(candidate).chromium;
    } catch {
      try {
        return createRequire(import.meta.url)(candidate).chromium;
      } catch {
        /* 试下一个 */
      }
    }
  }
  try {
    return createRequire(import.meta.url)("playwright").chromium;
  } catch {
    return null;
  }
}

function selftest() {
  const problems = [];
  // VISUAL_PAGE 只给测试用：拿一份改坏的页面验证「删样式就会红」
  const pagePath = process.env.VISUAL_PAGE || path.join(ROOT, "web", "dashboard.html");
  const html = fs.readFileSync(pagePath, "utf8");
  for (const selector of ['id="opsBar"', 'id="cardDetail"', 'id="detailClose"', 'data-count="ready"']) {
    if (!html.includes(selector)) problems.push(`页面缺少 ${selector}`);
  }
  if (!/name="hiveteam-build"/.test(html)) problems.push("页面缺少构建戳 meta[name=hiveteam-build]");
  if (!/:focus-visible/.test(html)) problems.push("页面缺少 :focus-visible 样式（键盘焦点会看不见）");
  if (!/prefers-reduced-motion/.test(html)) problems.push("页面缺少 prefers-reduced-motion（减弱动效设置不生效）");
  if (/python3 -m http\.server/.test(html)) problems.push("页面出现开发者话术 python3 -m http.server");
  if (STATES.length !== 5) problems.push("状态数必须是 5");
  if (VIEWPORTS.map((v) => v.name).join(",") !== "1440x900,768x1024,390x844") {
    problems.push("视口必须是 1440x900 / 768x1024 / 390x844");
  }
  if (problems.length) {
    problems.forEach((p) => console.error(`FAIL ${p}`));
    return 1;
  }
  console.log(`visual selftest OK：${STATES.length} 个状态 × ${VIEWPORTS.length} 个视口，选择器与配置齐全`);
  return 0;
}

// --------------------------------------------------------------------------
// 状态夹具
// --------------------------------------------------------------------------
function isoAgo(seconds) {
  return new Date(Date.now() - seconds * 1000).toISOString().replace(/\.\d+Z$/, "Z");
}

function fixtures() {
  const raw = JSON.parse(fs.readFileSync(path.join(ROOT, "web", "sample-summary.json"), "utf8"));
  const normal = JSON.parse(JSON.stringify(raw));
  normal.meta = { data_generated_at: isoAgo(4), data_age_s: 4, data_level: "ok" };

  const stale = JSON.parse(JSON.stringify(raw));
  stale.meta = { data_generated_at: isoAgo(600), data_age_s: 600, data_level: "critical" };

  const empty = {
    generated_at: isoAgo(1),
    source: "hive-status",
    counts: { ready: 0, assigned: 0, running: 0, submitted: 0, done: 0, shelved: 0, blocked: 0, closed: 0, total: 0 },
    today: { done: 0 },
    cards: [],
    agents: [],
    series: [],
    sync: [],
    events: [],
    meta: { data_generated_at: isoAgo(2), data_age_s: 2, data_level: "ok" },
  };

  const metricsOk = {
    data_age_seconds: 4, data_level: "ok", data_warn_s: 30, data_critical_s: 90,
    bridge_state: "ok", bridge_last_cycle_at: isoAgo(10), bridge_lag_seconds: 10,
    bridge_interval_seconds: 60, bridge_clock_skew: false,
    bridge_lag_warn_s: 120, bridge_lag_critical_s: 300,
    contract_violations: 0, sse_clients: 1, provider_failures: 0,
    cache_hit: 3, cache_miss: 0, uptime_seconds: 120,
  };
  const metricsUnknown = {
    data_age_seconds: null, data_level: null, data_warn_s: 30, data_critical_s: 90,
    bridge_state: "missing", bridge_last_cycle_at: null, bridge_lag_seconds: null,
    bridge_interval_seconds: null, bridge_clock_skew: false,
    bridge_lag_warn_s: 120, bridge_lag_critical_s: 300,
    contract_violations: null, sse_clients: 0, provider_failures: 0,
    cache_hit: 0, cache_miss: 1, uptime_seconds: 5,
  };

  return {
    normal: { summary: normal, metrics: metricsOk },
    stale: { summary: stale, metrics: { ...metricsOk, data_age_seconds: 600, data_level: "critical", bridge_lag_seconds: 400 } },
    cold503: { summary: null, metrics: metricsUnknown },
    empty: { summary: empty, metrics: { ...metricsOk, data_age_seconds: 2 } },
    offline: { summary: "abort", metrics: "abort" },
  };
}

async function mount(page, state) {
  await page.route("**/api/summary*", (route) => {
    if (state.summary === "abort") return route.abort();
    if (state.summary === null) {
      return route.fulfill({
        status: 503,
        contentType: "application/json",
        body: JSON.stringify({ error: "warming", detail: "首份快照还没取到，稍后重试" }),
      });
    }
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(state.summary) });
  });
  await page.route("**/api/metrics*", (route) => {
    if (state.metrics === "abort") return route.abort();
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(state.metrics) });
  });
  await page.route("**/api/stream*", (route) => route.abort());
  // 详情浮层靠 /api/card/<tid> 取数；静态站没有后端，这里给一份结构完整的卡
  await page.route("**/api/card/*", (route) => {
    const tid = decodeURIComponent(route.request().url().split("/api/card/")[1] || "").split("?")[0];
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        id: tid,
        title: `回归用样例卡 ${tid}`,
        state: "done",
        owner: "agent-a",
        result_agent: "agent-a",
        repo: "hiveteam",
        head: "abcdef1234567890",
        priority: "P2",
        duration_s: 3720,
        finished_at: isoAgo(60),
        evidence_path: "docs/evidence/" + tid,
        verify: [{ cmd: "bash scripts/verify_all.sh", code: 0, tail: ["PASS 4/4"] }],
        result_summary: "样例卡：用于视觉回归，不含真实业务数据。",
      }),
    });
  });
}

function fail(list, name, detail) {
  list.push(`${name}${detail ? "：" + detail : ""}`);
}

function imageSize(buffer) {
  // PNG：8 字节签名 + 4 长度 + 4 "IHDR" + 宽(4) + 高(4)
  if (buffer.length >= 24 && buffer.toString("ascii", 12, 16) === "IHDR") {
    return { width: buffer.readUInt32BE(16), height: buffer.readUInt32BE(20) };
  }
  // JPEG：扫 SOF0/1/2 段拿宽高
  if (buffer.length >= 4 && buffer[0] === 0xff && buffer[1] === 0xd8) {
    let i = 2;
    while (i + 9 < buffer.length) {
      if (buffer[i] !== 0xff) { i += 1; continue; }
      const marker = buffer[i + 1];
      const len = buffer.readUInt16BE(i + 2);
      if (marker >= 0xc0 && marker <= 0xc3) {
        return { height: buffer.readUInt16BE(i + 5), width: buffer.readUInt16BE(i + 7) };
      }
      i += 2 + len;
    }
  }
  return null;
}

async function assertions(page, viewport, stateName, notes) {
  const problems = [];
  const label = `[${stateName} ${viewport.name}]`;

  // 1) 无横向溢出
  const overflow = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  }));
  if (overflow.scrollWidth > overflow.innerWidth + 1) {
    fail(problems, `${label} 横向溢出`, `scrollWidth=${overflow.scrollWidth} > innerWidth=${overflow.innerWidth}`);
  }

  // 2) 五列都在，且完成列有名字
  const columns = await page.$$eval("[data-count]", (els) => els.length);
  if (columns < 5) fail(problems, `${label} 五列结构`, `只找到 ${columns} 个状态列`);

  // 3) 可见可聚焦元素计数：冷启动/断网时页面本来就没有可操作项，这不算缺陷
  const focusableCount = await page.evaluate(() => {
    const sel = 'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';
    return Array.from(document.querySelectorAll(sel)).filter((el) => {
      const rect = el.getBoundingClientRect();
      const style = getComputedStyle(el);
      return rect.width > 0 && rect.height > 0 && style.visibility !== "hidden" && style.display !== "none";
    }).length;
  });

  if (focusableCount === 0) {
    notes.push(`${label} 没有可操作元素，跳过焦点/Tab 断言`);
  } else {
    // 4) 焦点可见：Tab 后必须有可见轮廓
    await page.evaluate(() => document.body.focus());
    await page.keyboard.press("Tab");
    const focus = await page.evaluate(() => {
      const el = document.activeElement;
      if (!el || el === document.body) return { ok: false, reason: "Tab 后焦点还在 body" };
      const style = getComputedStyle(el);
      const width = parseFloat(style.outlineWidth || "0");
      const shadow = style.boxShadow || "none";
      return {
        ok: (style.outlineStyle !== "none" && width > 0) || shadow !== "none",
        reason: `outline=${style.outlineStyle} ${style.outlineWidth} boxShadow=${shadow}`,
        tag: el.tagName,
      };
    });
    if (!focus.ok) fail(problems, `${label} 焦点不可见`, focus.reason);

    // 5) Tab 顺序：连续 Tab 要落到不同元素上，且不能掉出文档
    const seen = [];
    for (let i = 0; i < Math.min(6, focusableCount + 1); i += 1) {
      await page.keyboard.press("Tab");
      const key = await page.evaluate(() => {
        const el = document.activeElement;
        return el ? el.tagName + ":" + (el.dataset && el.dataset.tid ? el.dataset.tid : el.id || el.textContent.slice(0, 12)) : "";
      });
      seen.push(key);
    }
    const distinct = new Set(seen).size;
    if (distinct < Math.min(3, focusableCount)) {
      fail(problems, `${label} Tab 顺序`, `连续 Tab 只落在 ${distinct} 个元素上：${seen.join(" → ")}`);
    }
  }

  // 5) 卡片可键盘打开详情（仅当这状态有卡）
  const chips = await page.$$(".chip[data-tid]");
  if (chips.length) {
    await page.focus(".chip[data-tid]");
    await page.keyboard.press("Enter");
    // 详情是异步取数的：等结构真出来再断言，别用固定 sleep 赌时序
    await page.waitForSelector("#detailBody .detail-grid", { timeout: 5000 }).catch(() => {});
    const detail = await page.evaluate(() => {
      const mask = document.getElementById("cardDetail");
      const text = mask ? mask.textContent : "";
      const rect = mask ? mask.getBoundingClientRect() : null;
      return {
        open: !!mask && mask.classList.contains("show"),
        firstLine: mask ? mask.textContent.slice(0, 40) : "",
        text,
        inside: rect ? rect.left >= -1 && rect.top >= -1 && rect.right <= window.innerWidth + 1 : false,
        closeFocusable: !!(document.getElementById("detailClose") && document.getElementById("detailClose").tabIndex >= 0),
      };
    });
    if (!detail.open) fail(problems, `${label} Enter 打不开详情`, detail.firstLine);
    for (const word of ["状态", "负责人", "证据位置"]) {
      if (!detail.text.includes(word)) fail(problems, `${label} 详情缺字段`, word);
    }
    if (!detail.inside) fail(problems, `${label} 详情超出视口`);
    if (!detail.closeFocusable) fail(problems, `${label} 关闭按钮不可键盘操作`);
    await page.keyboard.press("Escape");
    await page.waitForTimeout(100);
    const closed = await page.evaluate(() => !document.getElementById("cardDetail").classList.contains("show"));
    if (!closed) fail(problems, `${label} Escape 关不掉详情`);
  }

  // 6) 冷启动文案不能出现开发者话术
  const bodyText = await page.evaluate(() => document.body.innerText);
  for (const banned of ["python3 -m http.server", "http.server", "localhost:8000"]) {
    if (bodyText.includes(banned)) fail(problems, `${label} 冷启动文案出现开发者话术`, banned);
  }

  return problems;
}

async function reducedMotionShot(browser, base) {
  const problems = [];
  process.stderr.write("[visual] reduced-motion\n");
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, reducedMotion: "reduce" });
  const page = await context.newPage();
  await mount(page, fixtures().normal);
  await page.goto(`${base}/dashboard.html`, { waitUntil: "domcontentloaded" });
  await page.waitForSelector(".chip[data-tid]", { timeout: 10000 }).catch(() => {});
  await page.waitForTimeout(300);
  const styles = await page.evaluate(() => {
    const chip = document.querySelector(".chip");
    const kpi = document.querySelector(".kpi");
    const read = (el) => (el ? getComputedStyle(el) : null);
    const c = read(chip);
    const k = read(kpi);
    return {
      chip: c ? `${c.animationName}|${c.animationDuration}|${c.transitionDuration}` : "",
      kpi: k ? `${k.animationName}|${k.animationDuration}` : "",
    };
  });
  for (const [name, value] of Object.entries(styles)) {
    if (!value) {
      fail(problems, `[reduced-motion] 页面上找不到 .${name}`);
      continue;
    }
    if (!value.includes("none") && !/\b0s\b/.test(value)) {
      fail(problems, `[reduced-motion] ${name} 仍在播动画`, value);
    }
  }
  await context.close();
  return problems;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (args.selftest) return selftest();
  if (!args.base) {
    console.error("缺少 --base <url>（或 --selftest）");
    return 2;
  }
  const chromium = loadChromium();
  if (!chromium) {
    console.error("[visual] 没有 Playwright —— 浏览器用例跳过（selftest 仍可跑）");
    return 3;
  }

  const fixtureMap = fixtures();
  const states = args.only ? [args.only] : STATES;
  fs.mkdirSync(OUT_DIR, { recursive: true });
  if (args.update) fs.mkdirSync(BASELINE_DIR, { recursive: true });

  const failures = [];
  const notes = [];
  const shots = [];
  let browser;
  try {
    browser = await chromium.launch({ headless: true });
  } catch (err) {
    console.error(`[visual] 浏览器起不来：${err.message}`);
    return 3;
  }

  for (const viewport of VIEWPORTS) {
    const context = await browser.newContext({ viewport: { width: viewport.width, height: viewport.height } });
    for (const stateName of states) {
      const fixture = fixtureMap[stateName];
      if (!fixture) {
        console.error(`未知状态：${stateName}`);
        await context.close();
        await browser.close();
        return 2;
      }
      const page = await context.newPage();
      page.setDefaultTimeout(15000);
      page.setDefaultNavigationTimeout(15000);
      process.stderr.write(`[visual] ${stateName} @ ${viewport.name}\n`);
      await mount(page, fixture);
      try {
        await page.goto(`${args.base}/dashboard.html`, { waitUntil: "domcontentloaded" });
        await page.waitForTimeout(600);

        const problems = await assertions(page, viewport, stateName, notes);
        failures.push(...problems);

        // JPEG 而非 PNG：整页 PNG 单张 600KB，15 张就 7MB，不该把仓库撑大
        const name = `${stateName}-${viewport.name}.jpg`;
        const actualPath = path.join(OUT_DIR, name);
        const buffer = await page.screenshot({ fullPage: true, type: "jpeg", quality: 65 });
        fs.writeFileSync(actualPath, buffer);
        const size = imageSize(buffer);
        shots.push({ state: stateName, viewport: viewport.name, file: name, bytes: buffer.length });

        if (size && size.width !== viewport.width) {
          failures.push(`[${stateName} ${viewport.name}] 截图宽度 ${size.width}，期望 ${viewport.width}`);
        }

        const baselinePath = path.join(BASELINE_DIR, name);
        if (args.update) {
          fs.writeFileSync(baselinePath, buffer);
        } else if (!fs.existsSync(baselinePath)) {
          failures.push(`[${stateName} ${viewport.name}] 缺基线 ${name}（显式 --update-baseline 生成）`);
        } else {
          const baseline = fs.readFileSync(baselinePath);
          const baseSize = imageSize(baseline);
          if (baseSize && (baseSize.width !== size.width || baseSize.height !== size.height)) {
            failures.push(`[${stateName} ${viewport.name}] 截图尺寸变了：${baseSize.width}x${baseSize.height} → ${size.width}x${size.height}`);
          }
          const ratio = buffer.length / Math.max(1, baseline.length);
          if (ratio < 0.75 || ratio > 1.25) {
            failures.push(`[${stateName} ${viewport.name}] 截图体积变化 ${(ratio * 100 - 100).toFixed(0)}%（阈值 ±25%）`);
          }
        }
      } finally {
        await page.close();
      }
    }
    await context.close();
  }

  failures.push(...(await reducedMotionShot(browser, args.base)));

  if (args.update) {
    const manifest = {
      generated_at: new Date().toISOString(),
      states: STATES,
      viewports: VIEWPORTS.map((v) => v.name),
      shots: shots.map((s) => ({ ...s, file: `baseline/${s.file}` })),
    };
    fs.writeFileSync(path.join(BASELINE_DIR, "manifest.json"), JSON.stringify(manifest, null, 2) + "\n");
    console.log(`已更新基线：${shots.length} 张 → ${BASELINE_DIR}`);
  }

  notes.forEach((note) => console.log(`  SKIP ${note}`));

  if (failures.length) {
    console.error(`\n[visual] ${failures.length} 项失败：`);
    failures.forEach((item) => console.error("  FAIL " + item));
    return 1;
  }
  console.log(`\n[visual] OK：${shots.length} 张截图，${states.length} 个状态 × ${VIEWPORTS.length} 个视口，结构断言全过`);
  return 0;
}

main()
  .then((code) => process.exit(code))
  .catch((err) => {
    console.error("[visual] 未捕获错误：" + (err && err.stack ? err.stack : err));
    process.exit(2);
  });