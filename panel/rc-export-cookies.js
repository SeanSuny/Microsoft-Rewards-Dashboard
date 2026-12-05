// 在【脚本容器内部】读取 sessions.db，输出 Playwright 格式的 cookies JSON。
//
// 为什么不在面板容器里直接用 Python sqlite3 读：
//   chiihero 的 sessions.db 是 WAL 模式，脚本容器一直开着它；面板通过另一条 bind mount
//   访问同一个主机目录时，跨挂载的 WAL/SHM 文件锁在 Docker Desktop（Windows/macOS）上
//   会失败，表现为「disk I/O error」。放到脚本容器里读，和写入方同一个挂载/进程环境，
//   锁语义一致。
//
// 用法: node rc-export-cookies.js <sessions.db 路径> <邮箱>
// 输出: stdout = "@@RC_COOKIES" + JSON 数组；stderr = 错误信息。退出码 3 = 该账号没有 desktop 会话。
// 带标记是为了让面板端能准确找到 JSON 的起点：cookie 值里可能本身就有 "["，只靠"找最后一个 ["会认错。
const { DatabaseSync } = require('node:sqlite')

const [dbPath, email] = process.argv.slice(2)
if (!dbPath || !email) {
  console.error('用法: node rc-export-cookies.js <sessions.db> <email>')
  process.exit(2)
}

let db = null
try {
  // -shm 不存在时只读打开会失败；退回可写打开（本脚本只执行 SELECT，不会写库）。
  try {
    db = new DatabaseSync(dbPath, { readOnly: true })
  } catch {
    db = new DatabaseSync(dbPath)
  }
  const row = db.prepare(
    "select storage_state from sessions where email = ? and platform = 'desktop'"
  ).get(email)
  db.close()
  db = null

  if (!row || !row.storage_state) {
    console.error(`NO_SESSION: ${email} 没有 desktop 会话（请先跑一次登录）`)
    process.exit(3)
  }

  const st = JSON.parse(row.storage_state)
  const out = []
  for (const c of st.cookies || []) {
    const ss = c.sameSite
    const item = {
      name: c.name,
      value: c.value,
      domain: c.domain,
      path: c.path || '/',
      secure: !!c.secure,
      httpOnly: !!c.httpOnly,
      sameSite: ['Strict', 'Lax', 'None'].includes(ss) ? ss : 'Lax'
    }
    if (typeof c.expires === 'number' && c.expires > 0) item.expires = c.expires
    out.push(item)
  }
  process.stdout.write('\n@@RC_COOKIES' + JSON.stringify(out) + '\n')
} catch (e) {
  if (db) { try { db.close() } catch {} }
  console.error(String((e && e.message) || e))
  process.exit(1)
}
