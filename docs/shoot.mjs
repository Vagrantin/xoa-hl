#!/usr/bin/env node
// Documentation pictures: numbered outlines on a screenshot, short explanations below it.
// Usage: node shoot.mjs <config.mjs> [--out dir] [--lang en,ja] [--only name,name] [--chrome exe]
// See ../references/config.md for the configuration format.
import { spawn } from 'node:child_process'; import fs from 'node:fs'; import os from 'node:os'; import path from 'node:path'; import { pathToFileURL } from 'node:url';

const opt = {}, rest = [], argv = process.argv.slice(2);
for (let i = 0; i < argv.length; i++) argv[i].startsWith('--') ? opt[argv[i].slice(2)] = argv[++i] : rest.push(argv[i]);
if (!rest[0]) { console.error('usage: node shoot.mjs <config.mjs> [--out dir] [--lang en,ja] [--only name,name] [--chrome exe]'); process.exit(2); }
const configFile = path.resolve(rest[0]), dir = path.dirname(configFile);
let cfg = (await import(pathToFileURL(configFile).href)).default;
if (typeof cfg === 'function') cfg = await cfg();
const languages = cfg.languages || { en: 'en-GB' }, langs = opt.lang ? opt.lang.split(',') : Object.keys(languages);
const figures = cfg.figures.filter(f => !opt.only || opt.only.split(',').includes(f.name));
const outDir = opt.out ? path.resolve(opt.out) : path.resolve(dir, cfg.out || 'images');
const SCALE = cfg.scale || 1.5, settle = cfg.settle ?? 500, sleep = ms => new Promise(r => setTimeout(r, ms));
const toUrl = u => /^[a-z][a-z0-9+.-]+:/i.test(u) ? u : pathToFileURL(path.resolve(dir, u)).href;
const esc = s => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

function findChrome() {
  if (opt.chrome || process.env.CHROME) return opt.chrome || process.env.CHROME;
  const pw = path.join(os.homedir(), '.cache', 'ms-playwright');
  const cached = fs.existsSync(pw) ? fs.readdirSync(pw).filter(d => /^chromium-\d+$/.test(d)).sort((a, b) => b.slice(9) - a.slice(9))
    .flatMap(d => ['chrome-linux64', 'chrome-linux'].map(s => path.join(pw, d, s, 'chrome'))) : [];
  const usual = ['/usr/bin/chromium', '/usr/bin/chromium-browser', '/usr/bin/google-chrome', '/usr/bin/google-chrome-stable',
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
    'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'];
  const exe = [...cached, ...usual].find(f => fs.existsSync(f));
  if (!exe) throw new Error('no Chrome found: pass --chrome <executable> or set CHROME');
  return exe;
}

// --- Browser, driven through the DevTools protocol ------------------------------
const work = fs.mkdtempSync(path.join(os.tmpdir(), 'shoot-'));
let cmd, close, events = {};
async function open(locale) {
  const chrome = spawn(findChrome(), ['--headless', '--remote-debugging-port=0', '--no-sandbox', '--allow-file-access-from-files', '--hide-scrollbars',
    '--lang=' + locale, `--user-data-dir=${path.join(work, 'profile-' + locale)}`, 'about:blank'],
    { stdio: ['ignore', 'ignore', 'pipe'], env: { ...process.env, TMPDIR: work, LANGUAGE: locale.replace('-', '_') } });
  const port = await new Promise((ok, bad) => { let s = ''; chrome.stderr.on('data', d => { const m = /127\.0\.0\.1:(\d+)/.exec(s += d); if (m) ok(m[1]); }); chrome.on('exit', () => bad(new Error('browser did not start: ' + s))); });
  const target = (await (await fetch(`http://127.0.0.1:${port}/json`)).json()).find(x => x.type === 'page');
  const ws = new WebSocket(target.webSocketDebuggerUrl); await new Promise(r => ws.onopen = r);
  let id = 0; const wait = {};
  ws.onmessage = m => { const d = JSON.parse(m.data); if (d.id) wait[d.id](d); else events[d.method]?.(d.params); };
  cmd = (method, params = {}) => new Promise((ok, bad) => { wait[++id] = d => d.error ? bad(new Error(method + ': ' + d.error.message)) : ok(d.result); ws.send(JSON.stringify({ id, method, params })); });
  close = async () => { if (chrome.exitCode !== null || chrome.signalCode) return; chrome.removeAllListeners('exit'); const gone = new Promise(r => chrome.on('exit', r)); chrome.kill(); await gone; };
  await cmd('Page.enable');
  await cmd('Emulation.setTimezoneOverride', { timezoneId: cfg.timezone || 'UTC' });
  await cmd('Emulation.setLocaleOverride', { locale });
  // The page language (navigator.language), which --lang alone does not set in headless mode.
  const { userAgent } = await cmd('Browser.getVersion');
  await cmd('Emulation.setUserAgentOverride', { userAgent: userAgent.replace('HeadlessChrome', 'Chrome'), acceptLanguage: locale });
}
const loaded = () => new Promise(r => events['Page.loadEventFired'] = () => { delete events['Page.loadEventFired']; r(); });
let viewHeight = 0;
const size = (width, height, scale = SCALE) => cmd('Emulation.setDeviceMetricsOverride', { width: Math.ceil(width), height: viewHeight = Math.ceil(height), deviceScaleFactor: scale, mobile: false });
// Growing the window for a capture moves the mouse off hovered elements, so only grow when needed.
const shot = async clip => Buffer.from((await cmd('Page.captureScreenshot', { format: 'png', captureBeyondViewport: !clip || clip.y + clip.height > viewHeight, ...(clip && { clip: { ...clip, scale: 1 } }) })).data, 'base64');

// Helpers given to the load and steps hooks of the configuration.
const page = {
  async js(code, ...args) {
    const expression = typeof code === 'function' ? `(${code})(...${JSON.stringify(args)})` : code;
    const r = await cmd('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
    if (r.exceptionDetails) throw new Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text);
    return r.result.value;
  },
  wait: sleep,
  async goto(url) { const l = loaded(); await cmd('Page.navigate', { url: toUrl(url) }); await l; await sleep(settle); },
  async reload() { const l = loaded(); await cmd('Page.reload'); await l; await sleep(settle); },
  css: text => page.js(t => { const s = document.createElement('style'); s.textContent = t; document.head.append(s); }, text),
  async click(selector, text) {
    await page.js((s, t) => { const e = [...document.querySelectorAll(s)].find(e => !t || e.textContent.includes(t)); if (!e) throw new Error('nothing to click: ' + s + ' ' + (t || '')); e.click(); }, selector, text);
    await sleep(settle);
  },
  async type(selector, value) {
    await page.js((s, v) => { const e = document.querySelector(s); if (!e) throw new Error('missing ' + s); e.value = v; e.dispatchEvent(new Event('input', { bubbles: true })); e.dispatchEvent(new Event('change', { bubbles: true })); }, selector, value);
    await sleep(settle);
  },
  // Moves the mouse over an element; x and y are fractions of its box.
  async hover(selector, x = 0.5, y = 0.5) {
    const b = await page.js(s => { const e = document.querySelector(s); if (!e) throw new Error('missing ' + s); const r = e.getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; }, selector);
    await cmd('Input.dispatchMouseEvent', { type: 'mouseMoved', x: b[0] + b[2] * x, y: b[1] + b[3] * y }); await sleep(300);
  },
  async waitFor(selector, ms = 10000) {
    for (const end = Date.now() + ms; Date.now() < end; await sleep(100)) if (await page.js(s => !!document.querySelector(s), selector)) return;
    throw new Error('timed out waiting for ' + selector);
  }
};

// Page box around all the elements of a selector. "~" measures the text instead of the box.
const rect = s => page.js(s => {
  const text = s[0] === '~', list = [...document.querySelectorAll(s.replace(/^~/, ''))];
  if (!list.length) throw new Error('missing ' + s);
  const r = list.map(e => { if (!text) return e.getBoundingClientRect(); const g = document.createRange(); g.selectNodeContents(e); return g.getBoundingClientRect(); });
  const x = Math.min(...r.map(v => v.left)), y = Math.min(...r.map(v => v.top));
  return { x: x + scrollX, y: y + scrollY, width: Math.max(...r.map(v => v.right)) - x, height: Math.max(...r.map(v => v.bottom)) - y };
}, s);

// --- Picture: the screenshot with numbered outlines, the notes in a grid below ---
function compose(fig, lang, img, clip, rects) {
  // Wide pictures are shown smaller in documents, so marks and notes grow with the width.
  const f = Math.max(1, clip.width / 1000), outlines = [], notes = [];
  fig.notes.forEach((n, i) => {
    const t = n[lang]; if (!t) throw new Error(`${fig.name}: note ${i + 1} has no "${lang}" text`);
    const [title, text] = Array.isArray(t) ? t : [t], r = rects[i], p = 3, x = r.x - clip.x - p, y = r.y - clip.y - p;
    const side = n.badge === 'left' || (n.badge !== 'corner' && fig.beside && r.height < 45);
    const left = Math.max(0, x - (side ? 23 : fig.shift || 15) * f), top = Math.max(0, side ? y + p + r.height / 2 - 10.5 * f : y - 12 * f);
    outlines.push(`<div class="o" style="left:${x}px;top:${y}px;width:${r.width + 2 * p}px;height:${r.height + 2 * p}px"></div><i style="left:${left}px;top:${top}px">${i + 1}</i>`);
    notes.push(`<div class="n"><i>${i + 1}</i><div><b>${esc(title)}</b>${text ? '<br>' + esc(text) : ''}</div></div>`);
  });
  return `<!doctype html><html lang="${lang}"><meta charset="utf-8"><style>*{box-sizing:border-box}body{margin:0;padding:14px;background:#fff;width:${clip.width + 28}px;word-break:auto-phrase;font:${14 * f}px/1.35 "Segoe UI","Noto Sans","Noto Sans CJK JP",sans-serif;color:#0b0b0b}
.p{position:relative;width:${clip.width}px;height:${clip.height}px;outline:1px solid #c9c8c2}.p img{width:100%;display:block}
.o{position:absolute;border:2px solid #c2410c;border-radius:6px}.p i{position:absolute}
i{flex:none;min-width:${21 * f}px;height:${21 * f}px;border-radius:${11 * f}px;background:#c2410c;color:#fff;font:600 ${13 * f}px/${21 * f}px sans-serif;text-align:center}
.g{display:grid;grid-template-columns:repeat(${fig.cols || 3},1fr);gap:${9 * f}px;margin-top:${14 * f}px}
.n{display:flex;gap:${9 * f}px;padding:${8 * f}px ${10 * f}px;background:#fff7ed;border:1px solid #f0b58f;border-radius:8px}</style>
<div class="p"><img src="${img}">${outlines.join('')}</div>${notes.length ? `<div class="g">${notes.join('')}</div>` : ''}`;
}

try {
  fs.mkdirSync(outDir, { recursive: true });
  for (const lang of langs) {
    const locale = languages[lang] || lang, ctx = { lang, locale, work, dir };
    const base = (await cfg.prepare?.(ctx)) || cfg.url;
    await open(locale);
    for (const fig of figures) {
      ctx.fig = fig; fig.notes ||= [];
      const out = path.join(outDir, `${fig.name}.${lang}.png`);
      let img, clip, rects, scale = fig.scale || SCALE;
      if (fig.image) {
        // A supplied picture: boxes are [x, y, width, height] in its pixels.
        const file = path.resolve(dir, typeof fig.image === 'object' ? fig.image[lang] : fig.image);
        scale = fig.imageScale || 1;
        await size(800, 600, 1); await page.goto(file);
        const [w, h] = await page.js(() => [document.images[0].naturalWidth, document.images[0].naturalHeight]);
        img = pathToFileURL(file).href; clip = { x: 0, y: 0, width: w / scale, height: h / scale };
        rects = fig.notes.map(n => ({ x: n.at[0] / scale, y: n.at[1] / scale, width: n.at[2] / scale, height: n.at[3] / scale }));
      } else {
        const width = fig.width || 1200, m = fig.margin ?? 10;
        await size(width, fig.height || 1600, scale);
        await page.goto((typeof fig.url === 'object' ? fig.url[lang] : fig.url) || base);
        // "load: false" skips the shared setup, for pages such as a diagram.
        if (fig.load !== false) { await cfg.load?.(page, ctx); if (cfg.css) await page.css(cfg.css); }
        if (fig.css) await page.css(fig.css);
        await fig.steps?.(page, ctx);
        rects = []; for (const n of fig.notes) rects.push(await rect(n.at));
        const a = await rect(fig.from || 'body'), b = await rect(fig.to || fig.from || 'body'), y = Math.max(0, a.y - m);
        clip = fig.crop === 'box' ? { x: Math.max(0, Math.min(a.x, b.x) - m), y } : { x: 8, y, width: width - 16 };
        clip.width ??= Math.max(a.x + a.width, b.x + b.width) + m - clip.x;
        clip.height = b.y + b.height + m - y;
        const png = await shot(clip);
        if (fig.plain) { fs.writeFileSync(out, png); console.log(path.relative(process.cwd(), out)); continue; }
        img = 'data:image/png;base64,' + png.toString('base64');
      }
      const file = path.join(work, 'compose.html');
      fs.writeFileSync(file, compose(fig, lang, img, clip, rects));
      await size(clip.width + 28, 400, scale); await page.goto(file);
      await size(clip.width + 28, await page.js(() => Math.ceil(document.body.getBoundingClientRect().height)), scale); await sleep(200);
      fs.writeFileSync(out, await shot());
      console.log(path.relative(process.cwd(), out));
    }
    await close();
  }
} finally { if (close) await close().catch(() => { }); fs.rmSync(work, { recursive: true, force: true }); }
process.exit(0);
