// Microsoft Rewards 奖励中心：读取积分/连胜/邀请/可领取，并可选自动领取
// 用法: node rewards-center.js /tmp/cookies.json [--claim]
// 被 require 时只导出纯函数（测试用），直接运行才起浏览器。
const fs = require('fs');

const ORIGIN = 'https://rewards.bing.com';
const EARN = ORIGIN + '/earn';
const DASH = ORIGIN + '/dashboard';
const num = s => parseInt(String(s || '0').replace(/[^\d]/g, ''), 10) || 0;

// ---------------- 纯函数（不依赖浏览器） ----------------
// 「可领取」是站点的月度奖金（默认搜索、等级奖金等），要调页面的 server action 才能领，
// 和脚本自己的 doClaimBonusPoints 走同一条路：从代码块里找出 reportClaimAllPoints 的
// action id，POST 到 /earn。下面几个解析函数照脚本的 ReactFunc / BrowserFunc 写。

function concatFlightChunks(html) {
  // Next.js 把 RSC 载荷拆成 self.__next_f.push([1,"..."])，拼起来才是完整载荷
  let combined = '';
  for (const m of String(html).matchAll(/self\.__next_f\.push\(\[1,\s*("(?:[^"\\]|\\.)*")\]\)/g)) {
    try { combined += JSON.parse(m[1]); } catch (e) {}
  }
  return combined;
}

function buildId(html) {
  const h = String(html || '');
  const combined = concatFlightChunks(h);
  return h.match(/[?&](?:amp;)?dpl=([A-Za-z0-9._-]+)/i)?.[1]
    || combined.match(/[?&](?:amp;)?dpl=([A-Za-z0-9._-]+)/i)?.[1]
    || combined.match(/"buildId":"([A-Za-z0-9._-]+)"/)?.[1]
    || combined.match(/"b":"([A-Za-z0-9._-]{8,})"/)?.[1]
    || h.match(/\/_next\/static\/([A-Za-z0-9._-]+)\//)?.[1]
    || null;
}

function chunkPaths(html) {
  // 页面 HTML 里直接引用的代码块
  const out = new Set();
  for (const m of String(html || '').matchAll(/(?:\/_next\/)?(static\/(?:chunks|immutable|media)\/[\w\-./()]+?\.js)/g)) {
    out.add('/_next/' + m[1]);
  }
  return out;
}

function dynamicChunkPaths(js) {
  // 代码块里按 webpack 清单再引出来的动态代码块
  const seen = new Set();
  const builder = /static\/chunks\/"\s*\+\s*\w+\s*\+\s*"([-.])"\s*\+\s*\{([\s\S]*?)\}\s*\[/g;
  for (const match of String(js).matchAll(builder)) {
    const sep = match[1];
    for (const [, id, hash] of match[2].matchAll(/(\d+)\s*:\s*"([a-f0-9]+)"/g)) {
      seen.add(`/_next/static/chunks/${id}${sep}${hash}.js`);
    }
  }
  for (const [, id, hash] of String(js).matchAll(/\b(\d{2,6}):"([a-f0-9]{12,})"/g)) {
    seen.add(`/_next/static/chunks/${id}-${hash}.js`);
    seen.add(`/_next/static/chunks/${id}.${hash}.js`);
  }
  for (const m of String(js).matchAll(/"(static\/(?:immutable|chunks|media)\/[\w\-./()]+?\.js)"/g)) {
    seen.add('/_next/' + m[1]);
  }
  return [...seen];
}

function extractActionIds(jsText) {
  const byName = {};
  const all = new Set();
  const HEX = '[a-f0-9]{40,64}';
  const KNOWN_NON_NAMES = new Set(['callServer', 'findSourceMapURL', 'encodeFormAction', 'default']);
  const strLitRe = /"([A-Za-z_$][\w$]*)"/g;
  const processMatches = matches => {
    for (const m of matches) {
      const id = m[1];
      const argsBlock = m[2] || '';
      all.add(id);
      const candidates = [...argsBlock.matchAll(strLitRe)].map(x => x[1]).filter(n => !KNOWN_NON_NAMES.has(n) && n.length > 3);
      if (candidates.length) byName[candidates[candidates.length - 1]] = id;
    }
  };
  const text = String(jsText);
  processMatches(text.matchAll(new RegExp(`createServerReference\\s*\\)?\\s*\\(\\s*"(${HEX})"([\\s\\S]{0,800}?)\\)`, 'g')));
  processMatches(text.matchAll(new RegExp(`registerServerReference\\s*\\)?\\s*\\([^,]+,\\s*"(${HEX})"([\\s\\S]{0,800}?)\\)`, 'g')));
  for (const m of text.matchAll(new RegExp(`createServerReference\\s*\\)?\\s*\\(\\s*"(${HEX})"`, 'g'))) all.add(m[1]);
  for (const m of text.matchAll(new RegExp(`registerServerReference\\s*\\)?\\s*\\([^,]+,\\s*"(${HEX})"`, 'g'))) all.add(m[1]);
  for (const m of text.matchAll(new RegExp(`\\$ACTION_ID_(${HEX})`, 'g'))) all.add(m[1]);
  return { byName, all: [...all] };
}

// server action 请求要带的路由状态树（与浏览器实际发送的一致，照脚本的 routerStateTree）
function routerStateTree(segment) {
  const refreshFlag = 4096;
  const tree = ['', {
    children: ['(nav)', { children: [segment, { children: ['PAGE', {}, null, null, refreshFlag] }, null, null, refreshFlag] }, null, null, refreshFlag]
  }, null, null, refreshFlag + 16];
  return encodeURIComponent(JSON.stringify(tree));
}

// 响应里有一行 "N:true" 就是服务器确认了
function actionAcknowledged(text) { return /^\d+:true\s*$/m.test(String(text || '')); }
function availablePointsFromPayload(payload) {
  const normalized = String(payload || '').replace(/\\"/g, '"');
  const matches = [...normalized.matchAll(/"availablePoints"\s*:\s*(\d+)/g)];
  const value = Number(matches.at(-1)?.[1]);
  return Number.isSafeInteger(value) && value >= 0 ? value : null;
}

module.exports = { concatFlightChunks, buildId, chunkPaths, dynamicChunkPaths, extractActionIds,
                    routerStateTree, actionAcknowledged, availablePointsFromPayload };

// ---------------- 浏览器部分 ----------------
async function getText(page, url) {
  try {
    const res = await page.request.get(url, { timeout: 20000 });
    return res.ok() ? await res.text() : '';
  } catch (e) { return ''; }
}

async function loadChunks(page, paths) {
  const out = new Map();
  await Promise.all([...paths].map(async p => {
    const t = await getText(page, ORIGIN + p);
    if (t) out.set(p, t);
  }));
  return out;
}

// 找出「全部领取」的 server action id 和本次部署 id
async function resolveClaimAction(page) {
  const sources = [await page.content(), await getText(page, EARN), await getText(page, DASH)].filter(Boolean);
  const initial = new Set();
  for (const html of sources) for (const p of chunkPaths(html)) initial.add(p);
  const chunks = await loadChunks(page, initial);
  const dyn = new Set();
  for (const js of chunks.values()) for (const p of dynamicChunkPaths(js)) if (!chunks.has(p)) dyn.add(p);
  if (dyn.size) for (const [p, js] of await loadChunks(page, dyn)) chunks.set(p, js);
  const byName = {};
  for (const js of chunks.values()) Object.assign(byName, extractActionIds(js).byName);
  return { actionId: byName.reportClaimAllPoints || null, names: Object.keys(byName),
           buildId: sources.map(buildId).find(Boolean) || null, chunks: chunks.size };
}

// 在页面里发 server action（用页面自己的 fetch，cookie 和浏览器头都是真实的）
async function postClaimAction(page, act) {
  const r = await page.evaluate(async ({ url, actionId, tree, buildId }) => {
    const headers = { 'Accept': 'text/x-component', 'Content-Type': 'text/plain;charset=UTF-8',
                      'Next-Action': actionId, 'Next-Router-State-Tree': tree };
    if (buildId) headers['X-Deployment-Id'] = buildId;
    const res = await fetch(url, { method: 'POST', headers, body: '[]', credentials: 'include' });
    return { status: res.status, text: await res.text() };
  }, { url: EARN, actionId: act.actionId, tree: routerStateTree('earn'), buildId: act.buildId });
  return { status: r.status, acknowledged: actionAcknowledged(r.text),
           availablePoints: availablePointsFromPayload(r.text) };
}

// ---- 兜底：像人一样点。点右上角「可领取」框打开侧面板，再点里面的领取按钮 ----
const BOX_TEXT = /可领取|ready\s*to\s*claim/i;             // 右上角那个「可领取」框
const isClaimLabel = t => !BOX_TEXT.test(t) && /领取|claim|redeem|collect/i.test(t);   // 侧面板里的领取按钮
const CONFIRM_TEXT = /^(确定|确认|继续|是|好的|知道了|ok|confirm|yes|continue|got it)$/i;

async function listControls(page) {
  return page.evaluate(() => {
    return [...document.querySelectorAll('button,a,[role="button"]')].map(b => {
      const dlg = b.closest('[role="dialog"]');
      return { t: (b.innerText || b.getAttribute('aria-label') || '').trim().replace(/\s+/g, ' ').slice(0, 40),
               off: b.disabled === true || b.getAttribute('aria-disabled') === 'true',
               dlg: !!dlg };
    }).filter(x => x.t);
  });
}
async function clickText(page, re, opts) {
  // last()：同一块区域外层容器和里面的按钮文字相同，取最里层的那个
  const loc = page.locator('button,a,[role="button"]').filter({ hasText: re }).last();
  if (!(await loc.count())) return null;
  const label = (await loc.innerText()).trim().replace(/\s+/g, ' ').slice(0, 40);
  await loc.click({ timeout: 8000, ...(opts || {}) });
  return label;
}

async function claimByClicking(page, out) {
  // 1) 点开「可领取」
  let opened = null;
  try {
    opened = await clickText(page, BOX_TEXT);
  } catch (e) { out.errors.push('claim-open: ' + String(e).slice(0, 100)); }
  if (opened) out.claimInfo.push('界面：已点开「' + opened + '」');
  else {
    // 没有可点的框：直接点文字
    const txt = page.getByText(BOX_TEXT).last();
    if (await txt.count()) {
      try { await txt.click({ timeout: 8000 }); out.claimInfo.push('界面：已点「可领取」文字'); }
      catch (e) { out.errors.push('claim-open: ' + String(e).slice(0, 100)); }
    } else out.claimInfo.push('界面：页面上没找到「可领取」');
  }
  await page.waitForTimeout(4000);
  // 2) 点里面的领取按钮，每点一次重新找，直到没有
  const seen = [];
  for (let i = 0; i < 8; i++) {
    const list = await listControls(page);
    const c = list.find(x => isClaimLabel(x.t) && !x.off && !seen.includes(x.t));
    if (!c) break;
    seen.push(c.t);
    try {
      await clickText(page, new RegExp('^' + c.t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '$'));
      out.claimed.push(c.t);
      await page.waitForTimeout(1500);
      // 领取后可能弹确认框
      const ok = (await listControls(page)).find(x => x.dlg && CONFIRM_TEXT.test(x.t) && !x.off);
      if (ok) await clickText(page, new RegExp('^' + ok.t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '$'));
      await page.waitForTimeout(2500);
    } catch (e) { out.errors.push('claim: ' + String(e).slice(0, 100)); }
  }
  if (!seen.length) {
    const all = (await listControls(page)).map(x => x.t).filter(t => t.length <= 20).slice(0, 25);
    out.claimInfo.push('界面：没找到领取按钮；页面上可点的东西：' + JSON.stringify(all));
  }
}

async function main() {
  const { chromium } = require('/usr/src/microsoft-rewards-script/node_modules/patchright-core');
  const cookieFile = process.argv[2];
  const doClaim = process.argv.includes('--claim');
  const cookies = JSON.parse(fs.readFileSync(cookieFile, 'utf8'));
  const out = { ok: false, points: null, claimable: 0, claimableKnown: false, todayPoints: null, dailyStreak: null,
                streaks: [], upgrade: null, tasks: [], stamps: null,
                refer: { invites: null, earned: null, pending: null },
                claimed: [], claimGained: null, claimInfo: [], errors: [] };

  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  try {
    const ctx = await browser.newContext({ locale: 'zh-CN', userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36 Edg/140.0.0.0' });
    await ctx.addCookies(cookies);
    const page = await ctx.newPage();

    const readDashboard = async () => {
      const dash = (await page.evaluate(() => document.body.innerText)) || '';
      const o = {};
      let m = dash.match(/可用积分\s*[\n\s]*([\d,]+)/);
      if (m) o.points = num(m[1]);
      m = dash.match(/可领取\s*[\n\s]*([\d,]+)/);
      if (m) { o.claimable = num(m[1]); o.claimableKnown = true; }
      return o;
    };

    // ---- 首页：可用积分 / 可领取 ----
    await page.goto(DASH, { waitUntil: 'domcontentloaded', timeout: 60000 });
    await page.waitForTimeout(6000);
    const first = await readDashboard();
    Object.assign(out, first);
    if (out.points === null) {   // 兜底：页头积分
      const dash = (await page.evaluate(() => document.body.innerText)) || '';
      const m = dash.match(/([\d,]{2,})\s*积分/);
      if (m) out.points = num(m[1]);
    }

    // ---- 积分赚取页：今日积分 / 连胜 / 升级活动 / 任务 ----
    await page.goto(EARN, { waitUntil: 'domcontentloaded', timeout: 60000 });
    await page.waitForTimeout(6000);
    const earn = (await page.evaluate(() => document.body.innerText)) || '';
    let m = earn.match(/今日积分\s*[\n\s]*([\d,]+)/);       if (m) out.todayPoints = num(m[1]);
    m = earn.match(/每日连续打卡\s*[\n\s]*([\d,]+)/);       if (m) out.dailyStreak = num(m[1]);
    m = earn.match(/(\d+)\s*\/\s*12/);                      if (m) out.stamps = num(m[1]);

    // 三个连胜任务：名称 + 已完成连续打卡 X 天，共 7 天 + 下一档奖励
    const streakNames = ['必应搜索连续打卡', '每日连续打卡活动', '必应应用连续打卡'];
    for (const name of streakNames) {
      const re = new RegExp(name + '\\s*\\n([\\s\\S]{0,180}?)(?=\\n(?:必应搜索连续打卡|每日连续打卡活动|必应应用连续打卡|升级活动|任务|日常任务|Microsoft Rewards)|$)');
      const mm = earn.match(re);
      if (!mm) continue;
      const block = mm[1];
      const d = block.match(/已完成连续打卡\s*(\d+)\s*天/);
      const rw = block.match(/赚取\s*([\d,]+)\s*积分/);
      const cnt = block.match(/^([\d]+)$/m);
      out.streaks.push({ name, days: d ? num(d[1]) : null, total: 7, nextReward: rw ? num(rw[1]) : null,
                         progress: cnt ? num(cnt[1]) : null });
    }
    m = earn.match(/升级活动\s*\n\s*(\d+)\s*\/\s*(\d+)/);
    if (m) out.upgrade = { done: num(m[1]), need: num(m[2]) };

    // ---- 邀请 ----
    try {
      await page.goto(ORIGIN + '/refer', { waitUntil: 'domcontentloaded', timeout: 45000 });
      await page.waitForTimeout(4000);
      const refer = (await page.evaluate(() => document.body.innerText)) || '';
      const gi = refer.match(/邀请人数\s*[\n\s]*([\d,]+)/);
      const ge = refer.match(/已赚取积分\s*[\n\s]*([\d,]+)/);
      const gp = refer.match(/待定积分\s*[\n\s]*([\d,]+)/);
      out.refer = { invites: gi ? num(gi[1]) : null, earned: ge ? num(ge[1]) : null, pending: gp ? num(gp[1]) : null };
    } catch (e) { out.errors.push('refer: ' + String(e).slice(0, 120)); }

    // ---- 领取 ----
    if (doClaim) {
      if (out.claimableKnown && out.claimable === 0) {
        out.claimInfo.push('没有可领取积分');
      } else {
        const before = { points: out.points };
        // 1) 和脚本自己的 doClaimBonusPoints 同一条路：调页面的 server action「全部领取」
        let done = false;
        try {
          await page.goto(EARN, { waitUntil: 'domcontentloaded', timeout: 60000 });
          await page.waitForTimeout(3000);
          const act = await resolveClaimAction(page);
          if (act.actionId) {
            out.claimInfo.push(`server action: reportClaimAllPoints=${act.actionId.slice(0, 8)}… 代码块 ${act.chunks} 个`);
            const r = await postClaimAction(page, act);
            out.claimInfo.push(`server action: HTTP ${r.status} 确认=${r.acknowledged}`);
            if (r.acknowledged) { out.claimed.push('可领取积分'); done = true; }
          } else {
            out.claimInfo.push(`server action: 代码块 ${act.chunks} 个里没找到 reportClaimAllPoints（具名 action：${act.names.slice(0, 12).join(', ') || '无'}）`);
          }
        } catch (e) { out.errors.push('claim-action: ' + String(e).slice(0, 150)); }
        // 2) server action 没领到：兜底像人一样点
        if (!done) {
          await page.goto(DASH, { waitUntil: 'domcontentloaded', timeout: 60000 });
          await page.waitForTimeout(4000);
          await claimByClicking(page, out);
        }
        // 领取后再读一次（积分到账有几秒延迟）
        await page.waitForTimeout(5000);
        await page.goto(DASH, { waitUntil: 'domcontentloaded', timeout: 60000 });
        await page.waitForTimeout(5000);
        const after = await readDashboard();
        if (after.points != null) out.points = after.points;
        if (after.claimableKnown) out.claimable = after.claimable;
        if (before.points != null && out.points != null) out.claimGained = out.points - before.points;
      }
    }
    out.ok = true;
  } catch (e) {
    out.errors.push(String(e).slice(0, 300));
  } finally {
    await browser.close().catch(() => {});
  }
  console.log(JSON.stringify(out));
}

if (require.main === module) {
  main().catch(e => console.log(JSON.stringify({ ok: false, errors: [String(e).slice(0, 300)] })));
}
