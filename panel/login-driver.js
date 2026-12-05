// 面板登录驱动 —— 在【脚本容器内部】运行，复用脚本自己的登录代码，实现"后台交互登录"。
// 脚本端一个文件都不改。
//
// 原理：脚本的登录流程在需要人工输入时，会先判断 process.stdin.isTTY，不是终端就直接放弃
// （控制 API 启动脚本时把 stdin 丢掉了，所以在面板里发起的运行一遇验证就失败）。
// 本驱动在进程内把 stdin 换成一个带 isTTY 的流，脚本的提问就会正常发出；
// 驱动从 stdout 上识别出提问内容，转给面板，再把面板送来的答案写进那个流。
// 页面上的每一步（填账号密码、TOTP、恢复邮箱…）都由脚本自己的 Login 类完成，面板不碰页面。
//
// 用法: node /tmp/panel-login.js --root <脚本项目根> --email <邮箱> [--fresh] [--platforms mobile,desktop]
// 输入 (stdin，每行一个 JSON): {"type":"answer","value":"..."} | {"type":"cancel"}
// 输出 (stdout，每行一条):   @@PANEL_LOGIN {json}
//   ready / stage / log / prompt / prompt_end / notice / done
// 退出码: 0 成功；1 失败；2 用户取消
const fs = require('fs')
const path = require('path')
const readline = require('readline')
const { PassThrough } = require('stream')
const { createRequire } = require('module')

const PREFIX = '@@PANEL_LOGIN '
const realStdout = process.stdout
const realStdin = process.stdin
// 运行期状态（取消信号、SIGTERM 处理都要从这里拿到当前浏览器与旧会话备份）
const RUN = { state: null, browser: null, fakeIn: null, backup: null, sessionPath: null }

// 脚本的提问文字写在 stdout 上时没有换行，所以协议行一律以换行开头，保证自己独占一行
function emit(obj) {
  realStdout.write('\n' + PREFIX + JSON.stringify(obj) + '\n')
}

// 结束消息：等它真正写进管道再退出，否则管道输出可能被 process.exit 截断
function emitDone(code, obj) {
  emit({ type: 'done', ...obj })
  realStdout.write('', () => process.exit(code))
  setTimeout(() => process.exit(code), 3000)
}

function parseArgs(argv) {
  const out = { platforms: 'mobile,desktop', fresh: false }
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i]
    if (a === '--fresh') out.fresh = true
    else if (a.startsWith('--')) out[a.slice(2)] = argv[++i]
  }
  return out
}

// ---------------------------------------------------------------- 提问识别
// 脚本各处的提问文本（promptInput 的 question），每条后面都带 "(waiting Ns): "。
const PROMPT_RULES = [
  { test: /Recovery email \(waiting/, kind: 'recovery_email' },
  { test: /Enter the full email address for "([^"]+)"/, kind: 'email', hint: m => m[1] },
  { test: /Enter the email address to send the code to/, kind: 'email' },
  { test: /TOTP code/, kind: 'totp' },
  { test: /Enter the 6-digit code/, kind: 'code' }
]

function matchPrompt(text) {
  const s = String(text)
  const m = /\(waiting (\d+)s\):\s*$/.exec(s)
  if (!m) return null
  for (const rule of PROMPT_RULES) {
    const hit = rule.test.exec(s)
    if (hit) return { kind: rule.kind, hint: rule.hint ? rule.hint(hit) : null, seconds: Number(m[1]), question: s.trim() }
  }
  return { kind: 'text', hint: null, seconds: Number(m[1]), question: s.trim() }
}

// ---------------------------------------------------------------- 主流程
async function main() {
  const args = parseArgs(process.argv.slice(2))
  const fail = error => emitDone(1, { ok: false, error })
  if (!args.root || !args.email) return fail('用法: --root <脚本项目根> --email <邮箱>')
  const root = path.resolve(args.root)
  const email = String(args.email).trim()
  const platforms = String(args.platforms).split(',').map(s => s.trim()).filter(Boolean)
  if (!platforms.length || platforms.some(p => p !== 'mobile' && p !== 'desktop')) {
    return fail('--platforms 只能是 mobile、desktop 或两者')
  }
  if (!fs.existsSync(path.join(root, 'dist'))) {
    return fail(`脚本目录 ${root} 下没有 dist（需要带编译产物的脚本镜像）`)
  }
  const r = createRequire(path.join(root, 'package.json'))

  // ---- 账号：密码、TOTP 密钥、恢复邮箱都只在脚本容器里读取，不经过面板
  loadEnvFile(path.join(root, '.env'))
  const account = findAccount(email)
  if (!account) return fail(`脚本配置里没有账号 ${email}`)

  // ---- 配置：沿用脚本的 config.json；容器没有显示器，强制无头
  const cfg = readConfig(root)
  if (!cfg.sessionPath) return fail('脚本 config.json 缺少 sessionPath')
  cfg.headless = true
  cfg.errorDiagnostics = false
  cfg.experimental = cfg.experimental || {}
  cfg.proxy = { ...(cfg.proxy || {}) }
  cfg.globalTimeout = cfg.globalTimeout || 30000

  const Browser = r('./dist/browser/Browser.js').default
  const Login = r('./dist/browser/auth/Login.js').Login
  const BrowserUtils = r('./dist/browser/BrowserUtils.js').default
  const Store = r('./dist/util/SessionStore.js')
  const Locale = r('./dist/util/Locale.js')
  // 登录收尾（finalizeLogin）会先取一次"奖励上下文"再保存会话，这一步要用脚本自己的 BrowserFunc / ReactFunc。
  // 模块在镜像里缺失或接口对不上时也不挡登录：退回"跳过上下文"的精简实现，会话照样保存。
  const contextFuncs = loadContextFuncs(r, root)

  // ---- 进程内替换 stdin / stdout
  const state = { cancelled: false, finished: false, active: null, timer: null }
  RUN.state = state
  RUN.sessionPath = cfg.sessionPath
  const fakeIn = new PassThrough()
  fakeIn.isTTY = true
  RUN.fakeIn = fakeIn
  Object.defineProperty(process, 'stdin', { value: fakeIn, configurable: true, writable: true })

  const tap = new PassThrough()
  const origWrite = tap.write.bind(tap)
  tap.write = (chunk, enc, cb) => {
    try { onOutput(String(chunk), state) } catch {}
    return origWrite(chunk, enc, cb)
  }
  tap.pipe(realStdout)
  Object.defineProperty(process, 'stdout', { value: tap, configurable: true, writable: true })

  const commands = readline.createInterface({ input: realStdin, terminal: false })
  commands.on('line', line => onCommand(line, state, fakeIn))
  commands.on('close', () => requestCancel(state))
  process.on('SIGTERM', () => requestCancel(state))
  process.on('SIGINT', () => requestCancel(state))

  const bot = makeBot({ cfg, BrowserUtils, Locale, account, ms: r('ms'), contextFuncs })
  emit({ type: 'ready', email, platforms, fresh: !!args.fresh, hasPassword: !!account.password })

  let browser = null
  const done = []
  try {
    if (args.fresh) RUN.backup = dropSessions(cfg.sessionPath, email)
    bot.accountLocale = Locale.resolveAccountLocale(account, Store.loadResolvedRegion(cfg.sessionPath, email))

    for (const platform of platforms) {
      if (state.cancelled) break
      bot.isMobile = platform === 'mobile'
      emit({ type: 'stage', platform })

      // 与脚本正常运行时完全相同的建上下文方式（启动参数、指纹、会话恢复、代理）
      const session = await new Browser(bot).createBrowser(account)
      browser = session.context.browser()
      RUN.browser = browser
      if (state.cancelled) throw new Error('已取消')
      await session.context.addInitScript({ content: CONSENT_GUARD }).catch(() => {})
      const page = await session.context.newPage()
      await loginWithConsentWatch(page, bot, account, state, Login)
      if (state.cancelled) throw new Error('已取消')
      await browser.close().catch(() => {})
      browser = null
      RUN.browser = null
      done.push(platform)
      emit({ type: 'platform_done', platform })

      // 桌面端接着登时带上移动端刚拿到的会话，通常不必再验一次
      if (platform === 'mobile' && platforms.includes('desktop')) seedDesktopFromMobile(Store, cfg.sessionPath, email)
    }
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error)
    // 取消时浏览器可能已被关掉（requestCancel 里会清掉 RUN.browser），不要重复关
    if (RUN.browser) await RUN.browser.close().catch(() => {})
    RUN.browser = null
    state.finished = true
    restoreBackup()
    endPrompt(state, 'closed')
    try { Store.closeSessionStore() } catch {}
    if (state.cancelled) {
      emitDone(2, { ok: false, cancelled: true, error: '已取消', platforms: done })
      return
    }
    emitDone(1, { ok: false, error: consentHint(message), platforms: done })
    return
  }
  state.finished = true
  endPrompt(state, 'closed')
  try { Store.closeSessionStore() } catch {}
  if (state.cancelled) {
    restoreBackup()   // 没登完，把强制重登前清掉的旧会话放回去
    emitDone(2, { ok: false, cancelled: true, error: '已取消', platforms: done })
    return
  }
  // 登录成功：旧会话的备份直接丢弃，用新会话
  RUN.backup = null
  emitDone(0, { ok: true, platforms: done })
}

// ---------------------------------------------------------------- Cookie 授权横幅
// login.live.com 在部分地区 / IP 上会弹"我们使用可选的 Cookie…接受 拒绝"横幅，它是个 div[role="alert"]。
// 脚本的登录循环把 login.live.com 上任何带文字的 role=alert 都当成登录错误直接抛出
// （Login.ts 的 ERROR_ALERT 分支），脚本自己没处理这个横幅。脚本不改，所以在页面里注入一段脚本：
// 横幅一插进 DOM 就把它摘掉。只摘"Cookie 授权"这一种，真正的错误提示（密码错误等）原样保留。
const CONSENT_GUARD = `(() => {
  if (globalThis.__panelLoginConsentGuard) return
  globalThis.__panelLoginConsentGuard = true
  const COOKIE = /cookie/i
  const ACTION = /接受|拒绝|accept|reject|manage|管理|akzeptieren|zulassen|accepter|refuser/i
  const isBanner = el => {
    if (!el || el.getAttribute('role') !== 'alert') return false
    const text = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim()
    return text.length > 40 && COOKIE.test(text) && ACTION.test(text)
  }
  const take = el => {
    el.remove()
    globalThis.__panelLoginConsent = (globalThis.__panelLoginConsent || 0) + 1
  }
  const sweep = node => {
    if (!node || node.nodeType !== 1) return
    if (isBanner(node)) return take(node)
    if (!node.querySelectorAll) return
    for (const el of node.querySelectorAll('div[role="alert"]')) if (isBanner(el)) take(el)
  }
  const observe = () => {
    sweep(document.documentElement)
    new MutationObserver(records => {
      for (const r of records) {
        if (r.type === 'attributes') sweep(r.target)
        else for (const n of r.addedNodes) sweep(n)
      }
    }).observe(document, { childList: true, subtree: true, attributes: true, attributeFilter: ['role'] })
  }
  if (document.documentElement) observe()
  else document.addEventListener('DOMContentLoaded', observe, { once: true })
})()`

// 脚本的登录循环跑起来后，定时看一眼页面里摘掉了几个横幅：摘掉过就在面板日志里说明一声
async function loginWithConsentWatch(page, bot, account, state, Login) {
  let seen = 0
  const watch = setInterval(() => {
    try {
      page.evaluate(() => globalThis.__panelLoginConsent || 0)
        .then(count => {
          if (count > seen) {
            seen = count
            emit({ type: 'notice', code: 'consent_hidden', error: `登录页弹出了 Cookie 授权横幅（脚本会把它当成登录错误），已在页面里自动隐藏（${count} 次）` })
          }
        })
        .catch(() => {})
    } catch {}   // 页面已关闭等情况：不看就是了
  }, 800)
  try {
    await new Login(bot).login(page, account)
  } finally {
    clearInterval(watch)
  }
}

// 万一自动隐藏没生效：脚本会把横幅原文当错误抛出来，这里补一句说明
function consentHint(message) {
  const m = String(message)
  if (!/cookie/i.test(m) || !/接受|拒绝|accept|reject/i.test(m)) return m
  return `${m}\n（这是登录页的 Cookie 授权横幅，脚本把它当成了登录错误，自动隐藏没有生效。请再点一次「登录」；仍然失败就把这条日志发出来）`
}

// 取消：唤醒正在等待的提问、关掉浏览器，让脚本自己的登录循环尽快抛错退出。
// 但有的流程（恢复邮箱收不到输入）会原地重试、全程不碰页面，关浏览器拦不住，
// 所以留 4 秒宽限，到点还没退出就由驱动自己收尾退出。
async function requestCancel(state) {
  if (!state || state.finished || state.cancelled) return
  state.cancelled = true
  endPrompt(state, 'cancelled')
  try { RUN.fakeIn.write('\n') } catch {}
  const browser = RUN.browser
  if (browser) {
    RUN.browser = null
    await browser.close().catch(() => {})
  }
  setTimeout(() => {
    if (state.finished) return
    state.finished = true
    restoreBackup()
    endPrompt(state, 'closed')
    emitDone(2, { ok: false, cancelled: true, error: '已取消', platforms: [] })
  }, 4000).unref()
}

function restoreBackup() {
  if (RUN.backup) {
    restoreSessions(RUN.sessionPath, RUN.backup)
    RUN.backup = null
  }
}

// ---------------------------------------------------------------- 提问与指令
function onOutput(text, state) {
  const prompt = matchPrompt(text)
  if (!prompt) return
  if (state.active) endPrompt(state, 'replaced')
  const deadline = Date.now() + prompt.seconds * 1000
  state.active = { ...prompt, deadline, answered: false }
  state.timer = setTimeout(() => endPrompt(state, 'timeout'), prompt.seconds * 1000 + 1500)
  emit({ type: 'prompt', kind: prompt.kind, hint: prompt.hint, question: prompt.question, seconds: prompt.seconds, deadline })
}

function endPrompt(state, reason) {
  if (state.timer) { clearTimeout(state.timer); state.timer = null }
  const was = state.active
  state.active = null
  if (was && reason !== 'closed') emit({ type: 'prompt_end', reason, kind: was.kind })
}

function onCommand(line, state, fakeIn) {
  const raw = String(line).trim()
  if (!raw) return
  let cmd
  try { cmd = JSON.parse(raw) } catch { return }
  if (cmd.type === 'cancel') return requestCancel(state)
  if (cmd.type === 'answer') {
    const value = String(cmd.value == null ? '' : cmd.value)
    if (!state.active || state.active.answered || Date.now() > state.active.deadline + 1000) {
      emit({ type: 'notice', code: 'no_prompt', error: '当前没有等待回答的提问' })
      return
    }
    state.active.answered = true
    endPrompt(state, 'answered')
    fakeIn.write(value + '\n')
  }
}

// ---------------------------------------------------------------- 账号与配置
function loadEnvFile(file) {
  if (!fs.existsSync(file)) return
  for (const line of fs.readFileSync(file, 'utf8').split(/\r?\n/)) {
    const t = line.trim()
    if (!t || t.startsWith('#')) continue
    const eq = t.indexOf('=')
    if (eq === -1) continue
    const key = t.slice(0, eq).trim()
    let value = t.slice(eq + 1).trim()
    if ((value.startsWith('"') && value.endsWith('"')) || (value.startsWith("'") && value.endsWith("'"))) value = value.slice(1, -1)
    if (process.env[key] === undefined) process.env[key] = value
  }
}

function env(k) {
  const v = process.env[k]
  return v === undefined || v === '' ? undefined : v
}
function envBool(v, fallback) {
  if (v === undefined) return fallback
  return ['1', 'true', 'yes', 'on'].includes(String(v).toLowerCase())
}

// 与脚本 scripts/utils.js 的 loadAccountsFromEnv 字段一致（那份文件不在运行时镜像里，这里照着读）
function findAccount(email) {
  for (let i = 1; i <= 500; i++) {
    const p = `ACCOUNT_${i}_`
    const e = env(p + 'EMAIL')
    if (!e) continue
    if (e.toLowerCase() !== email.toLowerCase()) continue
    return {
      email: e,
      password: env(p + 'PASSWORD') || '',
      totpSecret: env(p + 'TOTP_SECRET'),
      recoveryEmail: env(p + 'RECOVERY_EMAIL') || '',
      geoLocale: env(p + 'GEO_LOCALE') || 'auto',
      langCode: env(p + 'LANG_CODE') || 'en',
      proxy: { url: env(p + 'PROXY_URL') || '', port: Number(env(p + 'PROXY_PORT') || 0),
               username: env(p + 'PROXY_USERNAME') || '', password: env(p + 'PROXY_PASSWORD') || '' },
      saveFingerprint: { mobile: envBool(env(p + 'SAVE_FINGERPRINT_MOBILE'), false),
                          desktop: envBool(env(p + 'SAVE_FINGERPRINT_DESKTOP'), false) }
    }
  }
  return null
}

function readConfig(root) {
  for (const f of [path.join(root, 'config.json'), path.join(root, 'dist', 'config.json')]) {
    if (fs.existsSync(f)) return JSON.parse(fs.readFileSync(f, 'utf8'))
  }
  throw new Error(`找不到脚本的 config.json（${root}）`)
}

// 脚本的 BrowserFunc / ReactFunc：登录收尾时"取奖励上下文"（bootstrap）要用。
// 这两个模块只 import 类型自 ../index，不会把脚本主程序带起来。
// 返回 null 表示镜像里没有或接口对不上，调用方退回精简实现。
function loadContextFuncs(r, root) {
  try {
    const Func = r('./dist/browser/BrowserFunc.js').default
    const React = r('./dist/browser/ReactFunc.js').default
    if (typeof Func !== 'function' || typeof React !== 'function') return null
    return { Func, React }
  } catch (e) {
    emit({
      type: 'notice', code: 'context_unavailable',
      error: `脚本镜像里找不到 BrowserFunc / ReactFunc，登录收尾将跳过"取奖励上下文"（${root}）：${e instanceof Error ? e.message : String(e)}`
    })
    return null
  }
}

// 精简版 bot：登录模块只会用到这些成员（Logger / Browser / Login / BrowserUtils 里对 this.bot 的全部引用）。
// 不用脚本自带的 Util 类，是因为它的 wait() 还会按"静默时段"挂起，登录不该被挂起。
function makeBot({ cfg, BrowserUtils, Locale, account, ms, contextFuncs }) {
  const logger = {}
  // 签名与脚本 Logger 一致：(isMobile, title, message, color?)；颜色参数在这里没有意义，丢弃
  for (const level of ['debug', 'info', 'warn', 'error']) {
    logger[level] = (isMobile, tag, message) => {
      const msg = message instanceof Error ? message.message : typeof message === 'string' ? message : JSON.stringify(message ?? '')
      emit({ type: 'log', level, tag: String(tag), msg, mobile: isMobile === true })
    }
  }
  const bot = {
    isMobile: true,
    logger,
    config: cfg,
    accountLocale: Locale.resolveAccountLocale(account),
    utils: {
      wait: async ms_ => new Promise(res => setTimeout(res, ms_)),
      // 与脚本 Util.stringToNumber 相同：用 ms 包解析 "30s" / "1 min" 这类写法
      stringToNumber: v => (typeof v === 'number' ? v : ms(String(v).trim()) || 0)
    },
    http: { request: async () => { throw new Error('面板登录不提供 HTTP 客户端') } },
    // 奖励上下文相关的成员（脚本 index.ts 的 MicrosoftRewardsBot 上同名字段）
    reactSnapshot: null,
    reactSnapshots: { mobile: null, desktop: null },
    nextRouterStateTree: '',
    nextActions: {}
  }
  bot.browser = { utils: new BrowserUtils(bot) }
  if (contextFuncs) {
    bot.browser.react = new contextFuncs.React(bot)
    const func = new contextFuncs.Func(bot)
    const realBootstrap = func.bootstrap.bind(func)
    // 登录收尾里的 bootstrap 只是顺带取一遍 /earn 的活动数据；取不到（页面没渲染出 dailyset、地区跳转、
    // 网络问题…）不代表登录失败——会话 Cookie 是有效的，脚本下次运行会自己再取一次。
    // 所以这里不让它的错误冒出去，否则脚本会在"保存会话"之前就中断，等于白登一次。
    bot.browser.func = {
      bootstrap: async page => {
        try {
          await realBootstrap(page)
        } catch (e) {
          const msg = e instanceof Error ? e.message : String(e)
          emit({ type: 'notice', code: 'context_warning', error: `奖励上下文未取到（不影响登录会话保存）：${msg}` })
        }
      }
    }
  } else {
    bot.browser.func = { bootstrap: async () => {} }
  }
  return bot
}

// ---------------------------------------------------------------- 会话
function openDb(sessionPath) {
  const { DatabaseSync } = require('node:sqlite')
  const file = path.resolve(process.cwd(), sessionPath, 'sessions.db')
  if (!fs.existsSync(file)) return null
  const db = new DatabaseSync(file)
  db.exec('PRAGMA busy_timeout = 5000')
  return db
}

// 强制重登：先备份该账号的会话行再删除；登录失败时由调用方还原
function dropSessions(sessionPath, email) {
  const db = openDb(sessionPath)
  if (!db) return null
  try {
    const rows = db.prepare('SELECT email, platform, storage_state, fingerprint, updated_at FROM sessions WHERE LOWER(email) = LOWER(?)').all(email)
    db.prepare('DELETE FROM sessions WHERE LOWER(email) = LOWER(?)').run(email)
    return rows
  } catch (e) {
    throw new Error(`清除旧会话失败：${e instanceof Error ? e.message : String(e)}`)
  } finally {
    try { db.close() } catch {}
  }
}

function restoreSessions(sessionPath, rows) {
  if (!rows || !rows.length) return
  const db = openDb(sessionPath)
  if (!db) return
  try {
    const stmt = db.prepare('INSERT OR REPLACE INTO sessions (email, platform, storage_state, fingerprint, updated_at) VALUES (?, ?, ?, ?, ?)')
    for (const row of rows) stmt.run(row.email, row.platform, row.storage_state, row.fingerprint, row.updated_at)
  } catch {
    // 还原失败不改变"登录失败"的结论；旧会话仍可能已被清掉
  } finally {
    try { db.close() } catch {}
  }
}

function seedDesktopFromMobile(Store, sessionPath, email) {
  try {
    const mobile = Store.loadSession(sessionPath, email, true)
    const desktop = Store.loadSession(sessionPath, email, false)
    if (mobile?.storageState && !desktop?.storageState) Store.saveStorageState(sessionPath, email, false, mobile.storageState)
  } catch {}
}

main().catch(e => emitDone(1, { ok: false, error: e instanceof Error ? e.message : String(e) }))
process.on('unhandledRejection', e => emitDone(1, { ok: false, error: `未处理的异常：${e instanceof Error ? e.message : String(e)}` }))
