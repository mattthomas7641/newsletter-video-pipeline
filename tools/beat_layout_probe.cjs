// Measures the deep-dive template at the end of every chapter: text running out of its box, text overlapping
// other text, and the headline running into the window. Used by beat_layout_audit.py (which writes pages.json).
const fs = require("fs");
const path = require("path");
const os = require("os");

function findPuppeteer() {
  const roots = [process.env.PUPPETEER_DIR, path.join(os.homedir(), ".npm/_npx")].filter(Boolean);
  for (const root of roots) {
    if (!fs.existsSync(root)) continue;
    for (const d of fs.readdirSync(root)) {
      for (const name of ["puppeteer", "puppeteer-core"]) {
        const p = path.join(root, d, "node_modules", name);
        if (fs.existsSync(path.join(p, "package.json"))) return require(p);
      }
    }
  }
  throw new Error("puppeteer not found (run any hyperframes render once, or set PUPPETEER_DIR)");
}

const CHROME = [
  process.env.CHROME_PATH,
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  "/usr/bin/chromium", "/usr/bin/google-chrome",
].find((p) => p && fs.existsSync(p));

async function main() {
  const pages = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
  const puppeteer = findPuppeteer();
  const browser = await puppeteer.launch({ headless: true, executablePath: CHROME, args: ["--allow-file-access-from-files"] });
  let problems = 0;
  for (const pg of pages) {
    const page = await browser.newPage();
    await page.setViewport({ width: 1080, height: 1920 });
    await page.evaluateOnNewDocument(() => {
      window.__timelines = {};
      window.__hyperframes = {
        getVariables() {
          const spec = JSON.parse(document.querySelector("[data-composition-variables]").getAttribute("data-composition-variables"));
          const out = {};
          spec.forEach((v) => (out[v.id] = v.default));
          return out;
        },
      };
    });
    await page.goto("file://" + pg.index, { waitUntil: "load" });
    await page.evaluate(() => document.fonts.ready.then(() => true));
    await page.waitForFunction(() => !!(window.__timelines && window.__timelines.main), { timeout: 15000, polling: 200 });
    for (let i = 0; i < pg.times.length; i++) {
      const found = await page.evaluate((i, t) => {
        const tl = window.__timelines.main;
        tl.seek(t, false);
        const out = [];
        const R = (el) => el.getBoundingClientRect();
        const textRect = (el) => {
          const r = document.createRange();
          r.selectNodeContents(el);
          return r.getBoundingClientRect();
        };
        const visible = (el) => {
          for (let e = el; e && e !== document.body; e = e.parentElement) {
            const cs = getComputedStyle(e);
            if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity) < 0.3) return false;
          }
          return true;
        };
        const ownText = (el) => [...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim());
        const name = (el) => (el.className || el.tagName).toString().split(" ")[0] + ' "' + el.textContent.trim().slice(0, 40) + '"';
        const chap = document.querySelectorAll("#chapters .chap")[i];
        const isOutro = chap.classList.contains("is-outro");
        // the window's set for this chapter (the outro has none)
        const nonOutro = [...document.querySelectorAll("#chapters .chap")].slice(0, i + 1).filter((c) => !c.classList.contains("is-outro")).length;
        const set = isOutro ? null : document.querySelectorAll("#win .wset")[nonOutro - 1];
        const win = R(document.getElementById("win"));
        // 1. the headline must stay above the window (or the comment box on the outro)
        chap.querySelectorAll(".phrase").forEach((ph) => {
          if (!visible(ph)) return;
          const r = textRect(ph);
          const limit = isOutro ? R(document.getElementById("outro")).top : win.top;
          if (r.bottom > limit - 4) out.push(`headline runs into the ${isOutro ? "comment box" : "window"} by ${Math.round(r.bottom - limit + 4)}px: "${ph.textContent.trim().slice(0, 60)}"`);
          if (r.right > 1080 - 40) out.push(`headline runs off the right edge: "${ph.textContent.trim().slice(0, 60)}"`);
        });
        // 2. props stay on screen
        chap.querySelectorAll(".prop").forEach((p) => {
          if (!visible(p)) return;
          const r = R(p);
          if (r.right > 1080 || r.left < 0) out.push(`prop off screen: ${name(p)}`);
        });
        if (!set) return out;
        // 3. every text in the window stays inside its card and the window, and no two texts overlap
        const BOX = ".row, .ecard, .qcard, .kchip, .cal, .rcpt, .shop, .bub, .check, .dcap, .tlab, .wbar, .foot, .elink, .dnote, .plabel";
        const leaves = [...set.querySelectorAll("*")].filter((el) => ownText(el) && visible(el) && !el.matches(".qmark"));
        const rects = [];
        leaves.forEach((el) => {
          const r = textRect(el);
          if (!r.width) return;
          rects.push([el, r]);
          const box = el.parentElement.closest(BOX) || (el.matches(BOX) ? el : null);
          const pad = 2;
          if (box && box !== el) {
            const b = R(box);
            if (r.right > b.right + pad || r.left < b.left - pad || r.bottom > b.bottom + pad)
              out.push(`text runs out of its ${box.className.split(" ")[0]}: ${name(el)}`);
          }
          if (getComputedStyle(el).whiteSpace === "nowrap" && getComputedStyle(el).overflow !== "visible" && el.scrollWidth > el.clientWidth + pad)
            out.push(`text too wide for its ${el.className.split(" ")[0]}: ${name(el)}`);
          if (r.right > win.right - pad || r.bottom > win.bottom - pad || r.left < win.left + pad)
            out.push(`text runs out of the window: ${name(el)}`);
        });
        for (let a = 0; a < rects.length; a++)
          for (let b = a + 1; b < rects.length; b++) {
            const [ea, ra] = rects[a], [eb, rb] = rects[b];
            if (ea.contains(eb) || eb.contains(ea)) continue;
            const w = Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left);
            const h = Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top);
            if (w > 3 && h > 3) out.push(`overlap: ${name(ea)} and ${name(eb)}`);
          }
        return out;
      }, i, pg.times[i]);
      if (process.env.SHOTS_DIR) {
        fs.mkdirSync(process.env.SHOTS_DIR, { recursive: true });
        await page.screenshot({ path: path.join(process.env.SHOTS_DIR, `${pg.name.slice(0, 2)}_ch${i + 1}.png`) });
      }
      [...new Set(found)].forEach((f) => {
        problems++;
        console.log(`${pg.name} ch${i + 1} (${pg.labels[i]}): ${f}`);
      });
    }
    await page.close();
  }
  await browser.close();
  process.exit(problems ? 1 : 0);
}

main().catch((e) => {
  console.error(e);
  process.exit(2);
});
