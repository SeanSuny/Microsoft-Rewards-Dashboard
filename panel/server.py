#!/usr/bin/env python3
"""Microsoft Rewards 控制面板 —— 静态 UI + API 反向代理 + 计划任务
只用标准库，无第三方依赖。监听 0.0.0.0:5310。
"""
import base64
import datetime
import hashlib
import hmac
import json
import os
import socket
import platform
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote, quote

BASE = os.path.dirname(os.path.abspath(__file__))
CONF = os.path.join(BASE, "panel.conf")
SCHED = os.path.join(BASE, "schedule.json")
VERSION = "2.7.1"
BUILD_DATE = "2026-11-07"
# v4-china 的控制 API 不落盘运行历史（/history 只在内存里，容器重启即丢）。面板周期性把
# /history 拉回来，按 run-history.json 的结构存到面板数据目录，重建容器后历史不丢。
RUNHIST = os.path.join(BASE, "run-history.json")
# 奖励中心「今日已赚」快照：手动在 rewards.bing.com 做的任务不会写脚本日志，
# 查/领奖励时把站点读数按日期落盘，stats.py 再并入当天统计（取较大值，不重复计）。
REWARDS_TODAY = os.path.join(BASE, "rewards-today.json")
# 定时自动领取的完整读数：奖励中心进页面/切账号时直接展示，不必再开浏览器刷新
REWARDS_LATEST = os.path.join(BASE, "rewards-latest.json")
PORT = int(os.environ.get("PANEL_PORT", "5310"))


RUNHIST_TTL_LOCK = threading.Lock()
REWARDS_TODAY_LOCK = threading.Lock()


def _iso_to_epoch(value):
    """ISO 时间（UTC，可带 Z/小数）→ 本地 epoch 秒；解析不了返回 None。"""
    import datetime as _dt
    try:
        s = str(value or "").strip().replace("Z", "+00:00")
        if not s:
            return None
        if "+" not in s[10:] and not s[10:].count("-"):
            s += "+00:00"          # v4 API 写的是 UTC 且不带时区后缀
        return _dt.datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def sync_history():
    """把 v4-china 控制 API 的 /history 合并进面板自己的 run-history.json。
    接口内存态、重启清零，所以只增不改：按 startedAt 去重，新条目插到最前面。"""
    code, body = api_call("GET", "/history?limit=50", timeout=15)
    if code != 200:
        return 0
    try:
        runs = json.loads(body).get("runs") or []
    except Exception:
        return 0
    if not isinstance(runs, list):
        return 0
    with RUNHIST_TTL_LOCK:
        data = load_json(RUNHIST, [])
        if not isinstance(data, list):
            data = []
        seen = {str(e.get("startedAt") or "") for e in data if isinstance(e, dict)}
        added = []
        for e in runs:
            if not isinstance(e, dict):
                continue
            key = str(e.get("startedAt") or "")
            if not key or key in seen:
                continue
            seen.add(key)
            started = _iso_to_epoch(e.get("startedAt"))
            ended = _iso_to_epoch(e.get("endedAt"))
            # 分钟数保留 6 位小数：之后要乘回秒显示，两位小数会把 3.4 秒算成 4 秒
            minutes = round((ended - started) / 60.0, 6) if started and ended and ended > started else 0
            accs = []
            for a in e.get("accounts") or []:
                ok = a.get("success")
                accs.append({
                    "email": a.get("email"),
                    "collectedPoints": a.get("collected"),
                    "initialPoints": None,     # v4 的 /history 不带余额快照
                    "finalPoints": None,
                    "success": ok,
                    "error": a.get("error"),
                    "status": "failed" if ok is False else "completed",
                })
            added.append({
                "startedAt": e.get("startedAt"),
                "endedAt": e.get("endedAt"),
                "exit": e.get("exit") or {},
                "version": e.get("version"),
                "run": {
                    "accounts": accs,
                    "collected": e.get("collected"),
                    # v4 的 /history 不带 status：有账号失败或退出码非 0（例如被手动停止）都算 failed
                    "status": "failed" if (any(a["success"] is False for a in accs)
                                           or (e.get("exit") or {}).get("code") not in (0, None)) else "completed",
                    "totals": {"runtimeMinutes": minutes, "collected": e.get("collected")},
                },
            })
        if added:
            save_json(RUNHIST, (added + data)[:500])
        return len(added)


_LAST_SYNC = {"at": 0.0}


def sync_history_throttled(min_interval=5.0):
    """给请求线程用的节流版：页面每几秒轮询一次，没必要每次都打 /history。"""
    if time.time() - _LAST_SYNC["at"] < min_interval:
        return 0
    _LAST_SYNC["at"] = time.time()
    return sync_history()


def run_history_today():
    """从面板落盘的 run-history.json 汇总「当天」每账号：余额、当日得分、状态、最后运行时间。
    v4-china 的 /history 不带积分余额字段（initialPoints/finalPoints），所以余额/当日得分主要
    仍由 stats.py 从日志算；这里补的是状态与最后运行时间。"""
    path = RUNHIST
    out = {}
    try:
        runs = json.load(open(path, encoding="utf-8"))
    except Exception:
        return out
    if isinstance(runs, dict):
        runs = runs.get("runs") or []
    today = time.strftime("%Y-%m-%d")
    for r in runs:
        ts = str(r.get("endedAt") or r.get("startedAt") or "")
        try:
            dt = datetime.datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
        except Exception:
            continue
        if dt.astimezone().strftime("%Y-%m-%d") != today:
            continue
        for acc in (r.get("run") or {}).get("accounts") or []:
            email = str(acc.get("email") or "").strip()
            if "@" not in email:
                continue
            k = email.split("@")[0]
            it = out.setdefault(k, {"initial": None, "balance": None, "status": "", "lastRunAt": ""})
            init, final = acc.get("initialPoints"), acc.get("finalPoints")
            if isinstance(init, int) and (it["initial"] is None or ts < it.get("firstTs", "9")):
                it["initial"] = init
                it["firstTs"] = ts
            if isinstance(final, int):
                it["balance"] = final
            # 状态与最后运行时间不依赖余额快照（v4-china 的历史没有余额字段）
            if ts >= it.get("lastTs", ""):
                it["lastTs"] = ts
                it["status"] = str(acc.get("status") or "")
                it["lastRunAt"] = ts
    for it in out.values():
        if it["initial"] is not None and it["balance"] is not None:
            it["today"] = max(0, it["balance"] - it["initial"])
    return out


def sh(cmd, timeout=60, env=None):
    """跑一条只读 shell 命令，返回 (rc, stdout+stderr)。env 为空时继承当前环境。"""
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, errors="replace",
                           timeout=timeout, env=env)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return 1, str(e)


# ---------------------------------------------------------------- v4-china 对接层
# 本面板构建对接的是 chiihero/Microsoft-Rewards-Script（V4-china），脚本跑在另一个容器里。
# 面板只读/写它的三类文件（均为 compose 挂载进来的宿主机目录），其余一切走它的控制 API：
#   config/config.json  —— 任务配置（挂载点 /script/config）
#   sessions/sessions.db —— 登录会话（只读，奖励中心导出 cookie 用；挂载点 /script/sessions）
#   .env                —— 账号（ACCOUNT_N_*）。就是 chiihero 仓库根目录那个 .env，原地不动：
#                          脚本容器只读挂到项目根（挂载点 /usr/src/microsoft-rewards-script/.env），
#                          面板容器读写挂载（挂载点 /script/.env）
# 上游面板把这些路径硬编码成它自己一体化镜像里的位置，这里全部改为可配置，默认值取 compose 的挂载点；
# 不走 compose、直接 python3 server.py 运行时用环境变量指到脚本的目录即可。

SCRIPT_LABEL = os.environ.get("SCRIPT_LABEL", "chiihero V4-china")
SCRIPT_WORKDIR = os.environ.get("SCRIPT_WORKDIR", "/usr/src/microsoft-rewards-script")
SCRIPT_CONFIG_DIR = os.environ.get("SCRIPT_CONFIG_DIR") or "/script/config"
SCRIPT_SESSIONS_DIR = os.environ.get("SCRIPT_SESSIONS_DIR") or "/script/sessions"
# 脚本容器名：奖励中心要 docker exec 进去跑 rewards-center.js 时用
SCRIPT_CONTAINER = os.environ.get("SCRIPT_CONTAINER", "microsoft-rewards-script")

SESS_DB = os.path.join(SCRIPT_SESSIONS_DIR, "sessions.db")
# 奖励中心用的 rewards-center.js 随面板代码走（entrypoint 每次启动从镜像刷新到 BASE）；
# 导出的 cookie 临时文件写在 BASE/tmp。
IN_CONTAINER = os.environ.get("PANEL_IN_CONTAINER", "").lower() in ("1", "true", "yes") or os.path.exists("/.dockerenv")
RC_SCRIPT = os.environ.get("RC_SCRIPT") or os.path.join(BASE, "rewards-center.js")
RC_EXPORT_SCRIPT = os.environ.get("RC_EXPORT_SCRIPT") or os.path.join(BASE, "rc-export-cookies.js")
# 登录助手：login-driver.js 同样随面板代码走，docker cp 进脚本容器运行（不修改脚本任何文件）。
# 宿主机模式直接用 node 跑驱动时，用 LOGIN_SCRIPT_ROOT 指到脚本目录。
LOGIN_DRIVER = os.environ.get("LOGIN_DRIVER") or os.path.join(BASE, "login-driver.js")
SCRIPT_ROOT = os.environ.get("LOGIN_SCRIPT_ROOT") or ""
# 脚本容器里 sessions.db 的路径（与 compose 里 volumes 的挂载目标一致）
SESS_DB_IN_CONTAINER = os.environ.get("SCRIPT_SESS_DB_IN_CONTAINER") or os.path.join(
    SCRIPT_WORKDIR, "sessions", "sessions.db")
RC_DIR = os.environ.get("RC_DIR") or os.path.join(BASE, "tmp")
RC_LOCK = threading.Lock()
_DOCKER_OK = {"at": 0, "val": None}


def docker_ok(ttl=120):
    """容器内是否真的能操作 docker（需要 CLI + docker.sock）。宿主机模式恒为 True。"""
    if not IN_CONTAINER:
        return True
    if time.time() - _DOCKER_OK["at"] < ttl and _DOCKER_OK["val"] is not None:
        return _DOCKER_OK["val"]
    rc, _ = sh("docker info", 12)   # 输出已被 sh() 捕获，不靠 shell 重定向（Windows 上也可用）
    _DOCKER_OK.update(at=time.time(), val=(rc == 0))
    return rc == 0


def _write_cookie_file(st, email):
    """把 storage_state 归一化为 Playwright cookies 格式，写到面板自己的临时目录。"""
    out = []
    for c in st.get("cookies") or []:
        if not isinstance(c, dict):
            continue
        ss = c.get("sameSite")
        item = {
            "name": c["name"], "value": c["value"], "domain": c["domain"],
            "path": c.get("path") or "/", "secure": bool(c.get("secure")),
            "httpOnly": bool(c.get("httpOnly")),
            "sameSite": ss if ss in ("Strict", "Lax", "None") else "Lax",
        }
        if isinstance(c.get("expires"), (int, float)) and c["expires"] > 0:
            item["expires"] = float(c["expires"])
        out.append(item)
    local = str(email).split("@")[0]
    path = os.path.join(RC_DIR, f"cookies_{local}.json")
    os.makedirs(RC_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f)
    return path


def export_cookies(email):
    """宿主机模式：直接读本地 sessions.db。WAL 库跨容器共享时可能报 disk I/O error。"""
    import sqlite3
    try:
        con = sqlite3.connect(f"file:{SESS_DB}?mode=ro", uri=True)
        try:
            row = con.execute(
                "select storage_state from sessions where email=? and platform='desktop'", (email,)
            ).fetchone()
        finally:
            con.close()
    except Exception as e:
        raise RuntimeError(f"读取会话库 {SESS_DB} 失败：{e}")
    if not row:
        raise RuntimeError(f"{email} 没有 desktop 会话（可能需先跑一次登录）")
    return _write_cookie_file(json.loads(row[0]), email)


def export_cookies_in_container(email):
    """在脚本容器里读 WAL 会话库，避免面板容器通过另一条 bind mount 读时触发 SQLite 锁错误。"""
    rc, out = sh(f"docker cp {shlex.quote(RC_EXPORT_SCRIPT)} "
                 f"{SCRIPT_CONTAINER}:/tmp/rc-export-cookies.js", timeout=20)
    if rc:
        raise RuntimeError("把 cookie 导出脚本送进脚本容器失败：" + (out.strip()[-300:] or f"退出码 {rc}"))
    rc, out = sh(
        f"docker exec {SCRIPT_CONTAINER} node /tmp/rc-export-cookies.js "
        f"{shlex.quote(SESS_DB_IN_CONTAINER)} {shlex.quote(email)}", timeout=40)
    if "NO_SESSION" in out:
        raise RuntimeError(f"{email} 没有 desktop 会话（请先跑一次登录）")
    if rc:
        raise RuntimeError("脚本容器内读取会话库失败：" + (out.strip()[-300:] or f"退出码 {rc}"))
    cookies = parse_cookie_output(out)
    if cookies is None:
        raise RuntimeError(f"解析会话库导出的 cookies 失败；原始输出：{out.strip()[-200:]}")
    return _write_cookie_file({"cookies": cookies}, email)


def parse_cookie_output(out):
    """从导出脚本的输出里取出 cookies 数组；取不到返回 None。

    导出脚本把 JSON 写在标记 @@RC_COOKIES 之后。sh() 把 stderr 也并进 stdout，node 的警告
    可能直接接在 JSON 后面，所以不能用"最后一行"。
    旧版脚本没有标记，只能从后往前找能解析的 JSON 数组——但某个账号的 cookie 值里恰好带
    "[12]" 这样的片段时，会先撞上它、解析出一个整数数组，后面按 dict 取字段就报
    'int' object has no attribute 'get'（线上两个账号只有一个中招就是这个原因）。
    所以兜底路径只接受"每一项都是对象"的数组，而且从前往后找：真正的数组一定排在
    cookie 值里的那些 "[" 前面。"""
    marker = "@@RC_COOKIES"
    pos = out.find(marker)
    if pos >= 0:
        try:
            value, _ = json.JSONDecoder().raw_decode(out[pos + len(marker):].lstrip())
            if _is_cookie_list(value):
                return value
        except Exception:
            pass
    decoder = json.JSONDecoder()
    pos = out.find("[")
    while pos >= 0:
        try:
            value, _ = decoder.raw_decode(out[pos:])
            if _is_cookie_list(value):
                return value
        except Exception:
            pass
        pos = out.find("[", pos + 1)
    return None


def _is_cookie_list(value):
    return isinstance(value, list) and all(isinstance(c, dict) for c in value)


def record_rewards_today(email, data):
    """把奖励中心读到的「今日已赚」记到面板数据目录，供 stats.py 并入当天统计。

    只有站点明确返回非负整数才记；同一天重复读取取较大值，避免 2 分钟缓存里的旧读数
    把刚赚到的新分数改小。余额取最近一次读数。"""
    pts = data.get("todayPoints")
    if not data.get("ok") or not isinstance(pts, int) or isinstance(pts, bool) or pts < 0:
        return False
    local = str(email or "").split("@")[0].strip()
    if not local:
        return False
    day = time.strftime("%Y-%m-%d")
    bal = data.get("points")
    if not isinstance(bal, int) or isinstance(bal, bool) or bal < 0:
        bal = None
    with REWARDS_TODAY_LOCK:
        all_days = load_json(REWARDS_TODAY, {})
        if not isinstance(all_days, dict):
            all_days = {}
        # 只留最近 14 天，和面板统计的历史窗口一致，避免文件无限增长
        oldest = (datetime.date.today() - datetime.timedelta(days=14)).isoformat()
        for k in list(all_days):
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", k) or k < oldest:
                all_days.pop(k, None)
        cur = ((all_days.get(day) or {}).get(local) or {})
        if not isinstance(cur, dict):
            cur = {}
        entry = {"points": max(int(cur.get("points") or 0), pts),
                 "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        if bal is not None:
            entry["balance"] = bal
        elif isinstance(cur.get("balance"), int):
            entry["balance"] = cur["balance"]
        all_days.setdefault(day, {})[local] = entry
        save_json(REWARDS_TODAY, all_days)
    return True


def rewards_run(email, claim=False):
    """在脚本容器里跑 rewards-center.js，返回结构化 dict。单账号约 25 秒。
    对接 v4-china 时脚本和面板是两个容器：把 cookie 与脚本 docker cp 进脚本容器再 docker exec。
    这需要给面板容器挂 docker.sock；没挂就明确报错，而不是静默失败。

    每次调用都真的跑一遍浏览器、不缓存：页面的「刷新」按钮是唯一的读取入口（进入页面、
    切换账号都不自动读），点了就该读到最新的，而不是 2 分钟内的旧结果。"""
    with RC_LOCK:
        if not docker_ok():
            return {"ok": False, "errors": [
                "奖励中心需要在脚本容器里跑浏览器：请给面板容器挂载 /var/run/docker.sock "
                "（compose 里已留好注释），或直接在脚本容器里手动领取"]}
        try:
            if IN_CONTAINER:
                # compose 部署：会话库是 WAL 模式，脚本容器一直开着它。面板从自己的挂载读
                # 会因跨挂载文件锁报 disk I/O error，所以让脚本容器自己导出。
                ck = export_cookies_in_container(email)
            else:
                try:
                    ck = export_cookies(email)
                except Exception as e:
                    if "disk I/O" in str(e) or "database is locked" in str(e):
                        ck = export_cookies_in_container(email)  # 本地也是网络盘时退回容器里读
                    else:
                        raise
        except Exception as e:
            return {"ok": False, "errors": [str(e)]}
        flag = "--claim" if claim else ""
        sh(f"docker cp {shlex.quote(ck)} {SCRIPT_CONTAINER}:/tmp/rc-cookies.json", timeout=20)
        sh(f"docker cp {shlex.quote(RC_SCRIPT)} {SCRIPT_CONTAINER}:/tmp/rewards-center.js", timeout=20)
        rc, out = sh(
            f"docker exec -e PLAYWRIGHT_BROWSERS_PATH={SCRIPT_WORKDIR}/node_modules/"
            f"patchright-core/.local-browsers {SCRIPT_CONTAINER} node /tmp/rewards-center.js /tmp/rc-cookies.json {flag}",
            timeout=240,
        )
    data = {"ok": False, "errors": [out.strip()[-400:] or "无输出"]}
    for line in reversed((out or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                data = json.loads(line)
                break
            except Exception:
                continue
    # 手动在站点做的任务不写脚本日志，只有奖励中心的读数能补上这部分积分
    if data.get("ok"):
        try:
            record_rewards_today(email, data)
        except Exception as e:
            log("[rewards] 今日积分写入统计失败", e)
    return data


def record_rewards_latest(email, data):
    """定时领取跑完保存完整读数，供奖励中心下次进入时直接展示。失败结果不覆盖上次成功的。"""
    local = str(email or "").split("@")[0].strip()
    if not local or not data.get("ok"):
        return False
    entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "data": data}
    with REWARDS_TODAY_LOCK:
        all_data = load_json(REWARDS_LATEST, {})
        if not isinstance(all_data, dict):
            all_data = {}
        all_data[local] = entry
        save_json(REWARDS_LATEST, all_data)
    return True


def rewards_latest(email):
    local = str(email or "").split("@")[0].strip()
    if not local:
        return None
    with REWARDS_TODAY_LOCK:
        all_data = load_json(REWARDS_LATEST, {})
    entry = all_data.get(local) if isinstance(all_data, dict) else None
    return entry if isinstance(entry, dict) else None


def rewards_conf():
    return load_json(os.path.join(BASE, "rewards.json"),
                     {"autoClaim": True, "cron": "10 9 * * *", "accounts": [1, 2]})


def account_email(idx):
    for a in env_accounts():
        if int(a.get("index") or 0) == int(idx):
            return a.get("email")
    return None


def _cron_daily_due(cron):
    """只支持 "M H * * *"：返回今天该触发时刻的时间戳，其他格式返回 None。"""
    parts = (cron or "").split()
    if len(parts) != 5 or parts[2:] != ["*", "*", "*"]:
        return None
    m, h = parts[0], parts[1]
    if not (m.isdigit() and h.isdigit()):
        return None
    now = time.localtime()
    return time.mktime((now.tm_year, now.tm_mon, now.tm_mday, int(h), int(m), 0, 0, 0, -1))


def rewards_loop():
    """每天定时领取：到点触发；若面板在到点后才启动，当天补跑一次（lastRun 记账防重复）。"""
    last = ""
    while True:
        try:
            cfg = rewards_conf()
            cron = (cfg.get("cron") or "").strip()
            if cfg.get("autoClaim") and cron:
                tm = time.localtime()
                today = time.strftime("%Y-%m-%d", tm)
                stamp = time.strftime("%Y%m%d%H%M", tm)
                hit = cron_match(cron, tm) and last != stamp
                due = _cron_daily_due(cron)
                catchup = bool(due and time.time() >= due + 90 and cfg.get("lastRun") != today)
                if hit or catchup:
                    last = stamp
                    cfg["lastRun"] = today
                    save_json(os.path.join(BASE, "rewards.json"), cfg)
                    log(f"[rewards] 开始自动领取 cron={cron} 补跑={'是' if catchup else '否'} 账号={cfg.get('accounts')}")
                    for idx in cfg.get("accounts") or []:
                        email = account_email(idx)
                        if not email:
                            continue
                        d = rewards_run(email, claim=True)
                        log(f"[rewards] {email} 领取={d.get('claimed')} 可领取={d.get('claimable')} 错误={d.get('errors')}")
                        try:
                            record_rewards_latest(email, d)
                        except Exception as e:
                            log("[rewards] 定时读数保存失败", e)
        except Exception as e:
            log("[rewards] 自动领取异常", e)
        time.sleep(30)


def account_sched_loop():
    """账号独立任务：每个账号可配自己的 cron，到点只跑该账号。"""
    fired = {}
    while True:
        try:
            cfg = load_json(SCHED, {})
            tasks = cfg.get("accounts") or {}
            tm = time.localtime()
            stamp = time.strftime("%Y%m%d%H%M", tm)
            for key, t in tasks.items():
                if not isinstance(t, dict) or not t.get("enabled"):
                    continue
                cron = str(t.get("cron") or "").strip()
                if len(cron.split()) != 5:
                    continue
                if not cron_match(cron, tm) or fired.get(str(key)) == stamp:
                    continue
                fired[str(key)] = stamp
                if run_state() == "running":
                    log(f"[sched] 账号 {key} 到点，但已有任务在跑，跳过本次")
                    continue
                code, body = api_call("POST", "/start", {"accountIndex": int(key)}, timeout=30)
                log(f"[sched] 账号 {key} 独立任务触发（cron={cron}, HTTP {code}）")
        except Exception as e:
            log("[sched] 账号独立任务异常", e)
        time.sleep(20)


def load_kv(path):
    out = {}
    # utf-8-sig：数据目录挂到宿主机后，panel.conf 可能被 Windows 记事本存成带 BOM 的 UTF-8，
    # 不去掉 BOM 的话第一行的键名会带上它，这一项就等于没配
    with open(path, "r", encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


try:
    CONF_D = load_kv(CONF)
except Exception as e:
    raise SystemExit(f"读不到 {CONF}：{e}")
for _k in ("API_TOKEN", "PANEL_PASSWORD"):
    if not CONF_D.get(_k):
        raise SystemExit(f"panel.conf 缺少 {_k}，拒绝以空密钥启动")
API_BASE = CONF_D.get("API_BASE", "http://127.0.0.1:3010").rstrip("/")
API_TOKEN = CONF_D["API_TOKEN"]
PASSWORD = CONF_D["PANEL_PASSWORD"]
COOKIE_KEY = hmac.new(API_TOKEN.encode(), b"panel-cookie", hashlib.sha256).digest()
# 浏览器的 Cookie 不区分端口：同一台主机上跑两个面板（比如 5310 和 5311）时，同名 Cookie 会互相
# 覆盖，登录第二个就把第一个顶下线（签名用的 API_TOKEN 不同，第一个面板认不出第二个发的 Cookie）。
# 所以名字带上本实例的签名指纹，两个面板各用各的 Cookie。指纹由 API_TOKEN 决定，重启不变，登录状态不丢。
COOKIE_NAME = "msr_auth_" + hmac.new(COOKIE_KEY, b"cookie-name", hashlib.sha256).hexdigest()[:8]


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------- 计划任务 ----------
def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


CRON_FIELDS = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 6)]


def cron_match(expr, tm):
    """极简 cron：支持 * 数字 列表 范围 /步长。
    非法表达式（*/0、a-b、越界）一律判不匹配，绝不抛异常——否则调度线程会一直进 except。"""
    parts = (expr or "").split()
    if len(parts) != 5:
        return False
    values = [tm.tm_min, tm.tm_hour, tm.tm_mday, tm.tm_mon, (tm.tm_wday + 1) % 7]
    try:
        for part, (lo, hi), val in zip(parts, CRON_FIELDS, values):
            if part == "*":
                continue
            ok = False
            for token in part.split(","):
                step = 1
                if "/" in token:
                    token, s = token.split("/", 1)
                    step = int(s)
                    if step < 1:
                        continue
                if token == "*":
                    start, end = lo, hi
                elif "-" in token:
                    a, b = token.split("-", 1)
                    start, end = int(a), int(b)
                else:
                    start = int(token)
                    end = hi if step > 1 else start
                if start < lo or end > hi or start > end:
                    continue
                if val in range(start, end + 1, step):
                    ok = True
                    break
            if not ok:
                return False
    except (ValueError, ZeroDivisionError, TypeError):
        return False
    return True


def api_call(method, path, body=None, timeout=60):
    url = API_BASE + path
    data = None
    headers = {"Authorization": "Bearer " + API_TOKEN}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        code, raw = e.code, e.read()
        if code == 401:
            # 脚本的控制 API 拒绝了面板 = 两边 API_TOKEN 不一致。把上游的 "Unauthorized" 换成能照着做的话；
            # 状态码先留着（proxy_status 再决定回给浏览器时换不换）。
            return code, json.dumps({
                "error": "脚本容器拒绝了面板的鉴权：两边的 API_TOKEN 不一致",
                "code": "API_AUTH_FAILED",
            }).encode()
        return code, raw
    except Exception as e:
        # 不把 urllib 的原始异常直接甩给用户（带本机编码的系统报错，对使用者毫无意义）。
        # detail 只回给已登录的面板用户，便于排错。
        return 502, json.dumps({
            "error": f"控制 API 不可达（{API_BASE}）：请确认脚本容器正在运行",
            "code": "API_UNREACHABLE",
            "detail": str(e)[:200],
        }).encode()


def proxy_status(code):
    """面板把脚本控制 API 的响应回给浏览器时用的状态码。

    上游 401 必须换成 502：页面只凭 /api/* 的 401 判断“面板登录过期”，原样透传的话，面板密码输对了
    也会立刻弹回登录框，看着就像密码不对（其实两边 API_TOKEN 对不上）。401 只留给面板自己的登录失效。"""
    return 502 if code == 401 else code


def proxy_blocked(target):
    """面板不代理 /config（API_ALLOW_CONFIG_REVEAL=true 时能读出账号明文密码）。
    先做 URL 解码 + 路径规范化，避免 //config、/%63onfig、/x/../config 之类绕过。"""
    from urllib.parse import unquote
    p = (target or "").split("?", 1)[0]
    for _ in range(5):          # 迭代解码到不动点，挡 /%2563onfig 这类多重编码
        q = unquote(p)
        if q == p:
            break
        p = q
    p = "/" + "/".join(seg for seg in p.replace("\\", "/").split("/") if seg and seg != ".")
    parts = []
    for seg in p.split("/"):
        if seg == "..":
            if parts:
                parts.pop()
        elif seg:
            parts.append(seg)
    return bool(parts) and parts[0] == "config"




# ---------- 日志采集 → 统计 ----------
RUNLOG = os.path.join(BASE, "runlog.jsonl")
_SEEN_PATH = os.path.join(BASE, "runlog.seen")


def _load_seen():
    """游标 = {"id": 最后采集的日志 id, "t": 最后采集条目的 receivedAt}。
    兼容旧的纯数字格式。"""
    try:
        with open(_SEEN_PATH, "r", encoding="utf-8") as f:
            raw = f.read().strip()
        if not raw:
            return {"id": 0, "t": ""}
        if raw.startswith("{"):
            d = json.loads(raw)
            return {"id": int(d.get("id") or 0), "t": str(d.get("t") or "")}
        return {"id": int(raw), "t": ""}
    except Exception:
        return {"id": 0, "t": ""}


def _save_seen(v):
    """原子写游标：掉电/崩溃时不会留下半截文件（否则游标归零会重复落盘）。"""
    tmp = _SEEN_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(v))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, _SEEN_PATH)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass


def collector_loop():
    """把控制 API 的日志落盘（API 日志是内存态，容器重启就丢），并刷新统计。"""
    import stats as statsmod
    seen = _load_seen()
    last_id = seen["id"]
    last_t = seen["t"]
    last_refresh = 0
    while True:
        try:
            code, body = api_call("GET", "/logs?limit=1000", timeout=20)
            if code == 200:
                try:
                    data = json.loads(body)
                except Exception:
                    data = {}
                entries = data.get("logs") or []
                # 控制 API 重启后日志 id 从 1 重新计数，会用 last_id 永远过滤掉所有新日志。
                # 用 latestLogId < last_id 判定“日志流已重置”，把游标归零重新采集。
                try:
                    latest = int(data.get("latestLogId") or 0)
                except Exception:
                    latest = 0
                first_t = str((entries[0] or {}).get("receivedAt") or "") if entries else ""
                epoch_reset = bool((latest and latest < last_id) or
                                   (last_id and last_t and first_t and first_t > last_t))
                if epoch_reset:
                    # 控制 API 重启后日志 id 从 1 重新计数：游标归零，但保留 last_t
                    # 作为水位线，避免把整个缓冲区重新落盘导致统计重复计数。
                    log(f"[collector] 日志流重置（latest={latest} / 游标={last_id}），按时间水位线续采")
                    last_id = 0
                new_lines = []
                for e in entries:
                    if not isinstance(e, dict):
                        continue
                    eid = e.get("id") or 0
                    et = str(e.get("receivedAt") or e.get("ts") or "")
                    if eid <= last_id:
                        continue
                    if last_t and et:
                        # 只有新周期的第一轮才允许丢弃“同一时间戳”的条目（防重复落盘）；
                        # 平时必须用严格小于，否则同一秒内的第 2 条日志会被永久丢弃。
                        if et < last_t or (epoch_reset and et == last_t):
                            continue
                    raw = e.get("raw") or e.get("message")
                    if raw:
                        item = {"id": eid, "t": et, "raw": raw}
                        # 控制 API 给的是结构化日志：把归一等价字段一并落盘，
                        # stats.py 优先按结构化解析（raw 只作兜底）
                        if e.get("title"):
                            item.update({
                                "ti": str(e.get("title") or ""),
                                "msg": str(e.get("message") or ""),
                                "u": str(e.get("user") or ""),
                                "p": str(e.get("platform") or ""),
                                "lv": str(e.get("level") or ""),
                                "ts": str(e.get("ts") or ""),
                            })
                        new_lines.append(item)
                    if eid > last_id:
                        last_id = eid
                    if et > last_t:
                        last_t = et
                if new_lines:
                    with open(RUNLOG, "a", encoding="utf-8") as f:
                        for item in new_lines:
                            f.write(json.dumps(item, ensure_ascii=False) + "\n")
                if new_lines or last_id:
                    _save_seen({"id": last_id, "t": last_t})
            # v4-china 的运行历史只在控制 API 内存里，顺手落盘到面板侧
            try:
                sync_history()
            except Exception as e:
                log("[collector] 运行历史同步失败", e)
            if time.time() - last_refresh > 120:
                statsmod.refresh(14)
                last_refresh = time.time()
        except Exception as e:
            log("[collector] 异常", e)
        time.sleep(30)



# ---------- 账号管理（.env） ----------
# 对接 v4-china：账号写在脚本项目自己的 .env 里（ACCOUNT_N_*，和脚本自己的 env.example 完全一致），
# 文件位置不变，仍在 chiihero 仓库根目录。compose 把它所在目录挂给面板（可写），面板直接编辑；
# 脚本容器则把同一个文件挂到项目根，由控制 API 在启动时读取（见 scripts/api/lib.js 的 loadEnvFile，
# 它只填充「环境变量里还没有」的键）。
ENVFILE = os.environ.get("SCRIPT_ENV_FILE") or "/script/.env"

# 账号有两个来源，可以同时存在：
#   file —— 写在上面那个 .env 里的账号。面板可以增删、改密码、绑代理（写文件后让脚本容器重载）。
#   env  —— 只存在于脚本容器环境变量里的账号（写在 docker-compose.yml 的 environment 里）。
#           环境变量优先于文件，而且只在创建容器时读一次，面板改不了：只读展示，改动要去改 compose。
#           注意不要给脚本容器再配 env_file 指向同一个 .env：那样文件里的值会在创建容器时被固化成
#           环境变量，面板之后改了文件、重启容器也不生效（环境变量优先），必须 docker compose up -d。
ENV_ONLY_MSG = ("账号 #{index}（{email}）写在 docker-compose.yml 的环境变量里，面板改不了它。"
                "要修改请编辑 docker-compose.yml 后执行 docker compose up -d script；"
                "想在面板里改，就把它从 compose 挪到脚本的 .env 文件里。")
_API_ACC_CACHE = {"at": 0.0, "rows": [], "ok": False}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def env_lines():
    if not os.path.exists(ENVFILE):
        return []
    with open(ENVFILE, "r", encoding="utf-8", newline="") as f:
        # 同时去掉 \r：.env 可能是在 Windows 上手改过的（CRLF），不处理的话会把 \r 原样写回去
        return [ln.rstrip("\r\n") for ln in f]


def api_accounts():
    """脚本「实际加载」的账号，以控制 API 的 /accounts 为准（.env 文件 + 容器环境变量合并后的结果）。
    API 不返回「有没有密码」，所以 hasPassword 为 None（未知）。结果缓存 5 秒，避免一个请求里反复打 API。"""
    if time.time() - _API_ACC_CACHE["at"] < 5:
        return json.loads(json.dumps(_API_ACC_CACHE["rows"]))
    code, body = api_call("GET", "/accounts", timeout=10)
    rows = []
    if code == 200:
        try:
            lst = json.loads(body).get("accounts") or []
        except Exception:
            lst = []
        for i, a in enumerate(lst):
            if not isinstance(a, dict) or not a.get("email"):
                continue
            pr = a.get("proxy") or None
            url = (pr or {}).get("url") or ""
            rows.append({
                "index": int(a.get("index") or i + 1),
                "email": str(a["email"]),
                "geoLocale": a.get("geoLocale") or "",
                "hasPassword": None,
                "hasTotp": bool(a.get("hasTotp")),
                "proxy": ({
                    "type": (url.split("://")[0] or "http") if url else "http",
                    "host": url.split("://")[-1].split("/")[0] if url else "",
                    "port": (pr or {}).get("port") or "",
                    "username": "",
                } if pr else None),
            })
    _API_ACC_CACHE.update(at=time.time(), rows=rows, ok=(code == 200))
    return json.loads(json.dumps(rows))


def file_accounts():
    """账号文件（.env）里的账号，每行一个 source=file：这些是面板能改的。"""
    rows = {}
    for line in env_lines():
        m = re.match(r"^ACCOUNT_(\d+)_([A-Z0-9_]+)=(.*)$", line)
        if not m:
            continue
        idx, key, val = int(m.group(1)), m.group(2), m.group(3)
        rows.setdefault(idx, {})[key] = val
    out = []
    for idx in sorted(rows):
        d = rows[idx]
        if not d.get("EMAIL"):
            continue
        out.append({
            "index": idx,
            "source": "file",
            "email": d["EMAIL"],
            "geoLocale": d.get("GEO_LOCALE", ""),
            "hasPassword": bool(d.get("PASSWORD")),
            "hasTotp": bool(d.get("TOTP_SECRET")),
            "proxy": ({
                "type": (d.get("PROXY_URL", "").split("://")[0] or "http"),
                "host": d.get("PROXY_URL", "").split("://")[-1].split("/")[0],
                "port": d.get("PROXY_PORT", ""),
                "username": d.get("PROXY_USERNAME", ""),
            } if d.get("PROXY_URL") else None),
        })
    return out


def _merged_accounts():
    """返回 (账号表, 提示列表)。

    账号表 = 文件里的账号（source=file，可编辑）+ 只存在于环境变量里的账号（source=env，只读）。
    提示列表是「文件」和「脚本实际加载」对不上的地方，给用户看。"""
    warns = []
    out = {}
    for a in file_accounts():
        out[a["index"]] = a
    api_rows = api_accounts()
    if not _API_ACC_CACHE["ok"]:
        return [out[k] for k in sorted(out)], warns      # 控制 API 不通：只展示文件，不下结论
    loaded = {str(a["email"]).lower() for a in api_rows}
    conflict = set()
    for a in api_rows:
        f = out.get(a["index"])
        if f is None:
            a["source"] = "env"
            out[a["index"]] = a
        elif str(f["email"]).lower() != str(a["email"]).lower():
            conflict.add(a["index"])
            warns.append(f"编号 {a['index']} 冲突：.env 里是 {f['email']}，脚本实际加载的是 {a['email']}"
                         "（来自 docker-compose.yml 的环境变量，环境变量优先）。请改掉其中一个。")
    for a in list(out.values()):
        # 编号冲突的已经在上面说过原因，这里不再重复报“没被加载”
        if a.get("source") == "file" and a["index"] not in conflict \
                and str(a["email"]).lower() not in loaded:
            warns.append(f".env 里的 {a['email']} 没有被脚本加载：可能被同编号的环境变量覆盖，"
                         "或脚本容器还没重载完（稍等几秒刷新）。")
    return [out[k] for k in sorted(out)], warns


def env_accounts():
    """面板视角的账号表（文件账号 + 环境变量账号），每行带 source（file / env）。"""
    return _merged_accounts()[0]


def _env_only_error(idx):
    """idx 是「只在环境变量里」的账号时返回给用户的错误；否则 None。"""
    for a in env_accounts():
        if a["index"] == int(idx) and a.get("source") == "env":
            return {"error": ENV_ONLY_MSG.format(index=a["index"], email=a["email"]), "code": "ENV_DEFINED"}
    return None


def accounts_file_state():
    """账号文件在不在、能不能写。不能写时页面照常显示表单，提交会把原因返回。"""
    if os.path.isdir(ENVFILE):
        return {"path": ENVFILE, "ok": False,
                "error": f"{ENVFILE} 是个目录：宿主机上的 .env 文件不存在，被建成了目录（Docker 对不存在的挂载源会这样）。"
                         "请删掉它并创建 .env 文件（可执行 bash init.sh）后重新 up -d。"}
    if not os.path.isfile(ENVFILE):
        return {"path": ENVFILE, "ok": False,
                "error": f"账号文件 {ENVFILE} 不存在：请检查 docker-compose.yml 是否把脚本目录挂到了 /script。"}
    if not os.access(ENVFILE, os.W_OK):
        return {"path": ENVFILE, "ok": False,
                "error": f"账号文件 {ENVFILE} 不可写：挂载时不要加 :ro，并确认宿主机文件权限。"}
    return {"path": ENVFILE, "ok": True}


def _backup_env():
    if os.path.exists(ENVFILE):
        bak = ENVFILE + ".bak." + time.strftime("%Y%m%d_%H%M%S")
        with open(ENVFILE, "rb") as src, open(bak, "wb") as dst:
            dst.write(src.read())


def _write_env(lines):
    # 统一写 LF：脚本容器的 loadEnvFile 虽然兼容 CRLF，但 Windows 上手改、容器里读的混用容易出诡异问题
    tmp = ENVFILE + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines).rstrip("\n") + "\n")
    try:
        os.replace(tmp, ENVFILE)
    except OSError:
        # 正常布局下挂的是目录，rename 没问题。若有人改成单文件 bind mount（-v x/.env:/script/.env），
        # rename 覆盖挂载点会报 EBUSY；此时退一步原地覆写（写之前已经 _backup_env 留过备份）。
        # 注意单文件挂载绑的是 inode：宿主机上用 vim 等工具改过 .env 后，容器里看到的仍是旧文件。
        with open(ENVFILE, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines).rstrip("\n") + "\n")
        try:
            os.unlink(tmp)
        except Exception:
            pass


def add_account(payload):
    email = str(payload.get("email", "")).strip()
    password = str(payload.get("password", ""))
    geo = str(payload.get("geoLocale", "") or "cn").strip()
    totp = str(payload.get("totp", "")).strip()
    recovery = str(payload.get("recoveryEmail", "")).strip()
    if not EMAIL_RE.match(email):
        return {"error": "邮箱格式不对"}
    if not password:
        return {"error": "密码不能为空"}
    if any(a["email"].lower() == email.lower() for a in env_accounts()):
        return {"error": "该邮箱已在账号列表里"}
    # 编号接着现有最大的往后排；env_accounts() 里也含 compose 环境变量定义的账号，
    # 这样不会撞上它们的编号（同编号时环境变量优先，新账号会被悄悄盖掉）。
    idx = max([a["index"] for a in env_accounts()] or [0]) + 1
    lines = env_lines()
    while lines and lines[-1].strip() == "":
        lines.pop()
    lines += [
        f"ACCOUNT_{idx}_EMAIL={email}",
        f"ACCOUNT_{idx}_PASSWORD={password}",
        f"ACCOUNT_{idx}_GEO_LOCALE={geo}",
    ]
    if geo.lower() == "cn":
        # chiihero 的推荐：国内账号 GEO_LOCALE=CN + LANG_CODE=zh-CN（配合中国热搜源）
        lines.append(f"ACCOUNT_{idx}_LANG_CODE=zh-CN")
    if totp:
        lines.append(f"ACCOUNT_{idx}_TOTP_SECRET={totp}")
    if recovery:
        lines.append(f"ACCOUNT_{idx}_RECOVERY_EMAIL={recovery}")
    _backup_env()
    _write_env(lines)
    return {"ok": True, "index": idx, "email": email}


def remove_account(idx):
    accs = {a["index"]: a for a in file_accounts()}
    if idx not in accs:
        return _env_only_error(idx) or {"error": f"没有序号 {idx} 的账号"}
    if len(accs) <= 1:
        return {"error": "至少保留一个账号"}
    keep = [ln for ln in env_lines() if not re.match(rf"^ACCOUNT_{idx}_", ln)]
    _backup_env()
    _write_env(keep)
    return {"ok": True, "removed": accs[idx]["email"]}


# ---------- 代理管理（仅长效/静态 socks5 + http，按账号绑定） ----------
PROXIES = os.path.join(BASE, "proxies.json")
PROXY_ENV_RE = r"^ACCOUNT_{}_PROXY_(?:URL|PORT|USERNAME|PASSWORD|HTTP|AXIOS)="


def proxies_all():
    data = load_json(PROXIES, {"proxies": []})
    if isinstance(data, dict):
        return data.get("proxies") or []
    return data or []


def proxies_write(lst):
    save_json(PROXIES, {"proxies": lst})


def _proxy_public(p):
    return {
        "id": p["id"], "name": p.get("name") or p["host"],
        "type": p.get("type", "http"), "host": p.get("host"), "port": p.get("port"),
        "username": p.get("username") or "", "hasPassword": bool(p.get("password")),
        "note": p.get("note") or "", "createdAt": p.get("createdAt", ""),
    }


def account_proxy(idx):
    """读账号文件（.env）里该账号当前代理，返回 {url, port, username, hasPassword, type, host} 或 None。"""
    url = port = user = pwd = ""
    for line in env_lines():
        m = re.match(rf"^ACCOUNT_{idx}_PROXY_(URL|PORT|USERNAME|PASSWORD)=(.*)$", line)
        if not m:
            continue
        k, v = m.group(1), m.group(2).strip()
        if k == "URL":
            url = v
        elif k == "PORT":
            port = v
        elif k == "USERNAME":
            user = v
        elif k == "PASSWORD":
            pwd = v
    if not url:
        return None
    scheme = url.split("://")[0] if "://" in url else "http"
    host = url.split("://")[-1].split("/")[0]
    return {"type": scheme, "host": host, "port": port or "", "username": user,
            "hasPassword": bool(pwd), "url": url}


def _put_account_key(lines, idx, key, val):
    """把 ACCOUNT_{idx}_{key}=val 写回行列表并返回新列表。

    .env 留在 chiihero 原位、用户会手改，所以要尽量不挪动别的行：
    · 这个键原来就有 → 原位替换（val 为空表示删除这一行）；
    · 原来没有 → 插到该账号最后一行的后面，让同一个账号的键始终连成一块。"""
    pat = re.compile(rf"^ACCOUNT_{idx}_{key}=")
    hit = [i for i, ln in enumerate(lines) if pat.match(ln)]
    if hit:
        at = hit[-1]
        out = [ln for ln in lines if not pat.match(ln)]
        if val:
            out.insert(at, f"ACCOUNT_{idx}_{key}={val}")
        return out
    if not val:
        return lines
    last = max([i for i, ln in enumerate(lines) if re.match(rf"^ACCOUNT_{idx}_", ln)] or [-1])
    return lines[:last + 1] + [f"ACCOUNT_{idx}_{key}={val}"] + lines[last + 1:]


def set_account_proxy(idx, proxy):
    """把代理写进/清出账号文件（ACCOUNT_N_PROXY_*）；proxy=None 表示解除绑定。"""
    lines = [ln for ln in env_lines() if not re.match(PROXY_ENV_RE.format(idx), ln)]
    if proxy:
        scheme = proxy.get("type") or "http"
        # proxyHttp：让 HTTP 请求（axios/查询引擎）也走代理；socks5 只作用于浏览器
        kv = [("PROXY_URL", f"{scheme}://{proxy['host']}"),
              ("PROXY_PORT", str(proxy.get("port") or "")),
              ("PROXY_HTTP", "true" if scheme in ("http", "https") else "false")]
        if proxy.get("username"):
            kv += [("PROXY_USERNAME", proxy["username"]),
                   ("PROXY_PASSWORD", proxy.get("password") or "")]
        for key, val in kv:
            if val != "":
                lines = _put_account_key(lines, idx, key, val)
    _backup_env()
    _write_env(lines)


PROXY_URL_RE = re.compile(
    r"^(?:(?P<scheme>https?|socks5h?|socks4a?)://)?"
    r"(?:(?P<user>[^:@/\s]+)(?::(?P<pwd>[^@/\s]*))?@)?"
    r"(?P<host>\[[0-9a-fA-F:]+\]|[^:@/\s]+)"
    r":(?P<port>\d{1,5})/?$",
    re.I,
)


def parse_proxy_url(raw):
    """把一整串代理地址拆成 {type,host,port,username,password}。识别失败返回 None。

    支持 socks5://user:pass@host:port、http://host:port、host:port 等写法。
    """
    raw = str(raw or "").strip()
    if not raw:
        return None
    m = PROXY_URL_RE.match(raw)
    if not m:
        return None
    scheme = (m.group("scheme") or "http").lower()
    if scheme in ("socks5h", "socks5"):
        ptype = "socks5"
    elif scheme in ("socks4a", "socks4"):
        ptype = "socks4"
    elif scheme.startswith("http"):
        ptype = "http"
    else:
        ptype = "http"
    host = (m.group("host") or "").strip("[]")
    try:
        port = int(m.group("port"))
    except (TypeError, ValueError):
        return None
    return {"type": ptype, "host": host, "port": port,
            "username": m.group("user") or "", "password": m.group("pwd") or ""}


def add_proxy(payload):
    name = str(payload.get("name", "")).strip()
    ptype = str(payload.get("type", "http")).strip().lower()
    host = str(payload.get("host", "")).strip()
    user = str(payload.get("username", "")).strip()
    pwd = str(payload.get("password", ""))
    note = str(payload.get("note", "")).strip()
    try:
        port = int(str(payload.get("port", "")).strip())
    except Exception:
        port = None

    # 整串地址优先级最高：填了就直接覆盖上面的分字段
    raw_url = str(payload.get("url") or payload.get("proxy") or "").strip()
    if raw_url:
        parsed = parse_proxy_url(raw_url)
        if not parsed:
            return {"error": "代理地址格式不对，示例：socks5://user:pass@1.2.3.4:1080"}
        ptype = parsed["type"]
        host = parsed["host"]
        port = parsed["port"]
        user = parsed["username"]
        pwd = parsed["password"]
    if port is None:
        return {"error": "端口必须是数字"}
    if ptype not in ("http", "socks5", "socks4"):
        return {"error": "只支持 http / socks5（socks4 仅限不带认证）"}
    if not host or re.search(r"\s", host):
        return {"error": "代理地址不合法"}
    if not (1 <= port <= 65535):
        return {"error": "端口要在 1–65535"}
    if ptype == "socks5" and user:
        return {"error": "Patchright 不支持 SOCKS5 账号密码认证，请改用 IP 白名单授权的长效 SOCKS5"}
    lst = proxies_all()
    if any(p.get("host") == host and str(p.get("port")) == str(port) and p.get("type") == ptype for p in lst):
        return {"error": "这个代理已经在列表里"}
    p = {
        "id": f"p{int(time.time() * 1000) % 10 ** 9}",
        "name": name or f"{ptype}://{host}:{port}",
        "type": ptype, "host": host, "port": port,
        "username": user, "password": pwd, "note": note,
        "createdAt": time.strftime("%Y-%m-%d %H:%M"),
    }
    lst.append(p)
    proxies_write(lst)
    return {"ok": True, "proxy": _proxy_public(p)}


def del_proxy(pid):
    lst = proxies_all()
    keep = [p for p in lst if p.get("id") != pid]
    if len(keep) == len(lst):
        return {"error": "没有这个代理"}
    proxies_write(keep)
    # 顺带解绑所有指向它的账号
    dead = next((p for p in lst if p.get("id") == pid), None)
    if dead:
        for a in env_accounts():
            cur = account_proxy(a["index"])
            if cur and cur["host"] == dead["host"] and str(cur["port"]) == str(dead["port"]):
                set_account_proxy(a["index"], None)
    return {"ok": True}


def test_proxy(p, timeout=18):
    raw_url = str((p or {}).get("url") or (p or {}).get("proxy") or "").strip()
    if raw_url:
        parsed = parse_proxy_url(raw_url)
        if not parsed:
            return {"ok": False, "detail": "代理地址格式不对"}
        p = dict(p or {})
        p.update(parsed)
    scheme = "socks5h" if p.get("type") == "socks5" else p.get("type", "http")
    auth = ""
    if p.get("username"):
        auth = f"{p['username']}:{p.get('password') or ''}@"
    url = f"{scheme}://{auth}{p['host']}:{p['port']}"
    cmd = ("curl -s -o /dev/null -m %d -w '%%{http_code} %%{time_total}' -x %s "
           "--proxy-anyauth https://www.bing.com/") % (timeout, "'" + url + "'")
    rc, out = sh(cmd, timeout=timeout + 8)
    out = (out or "").strip()
    code = out.split()[0] if out else "000"
    return {"ok": code not in ("000", "") and code.startswith(("2", "3")),
            "httpCode": code, "detail": out[:120], "proxy": url.replace(auth, "***@") if auth else url}


CONFIG_JSON = os.path.join(SCRIPT_CONFIG_DIR, "config.json")


def config_clusters():
    """并发数 clusters 读 config.json（v4-china 的 Docker 部署里，除非显式设置 CONFIG_CLUSTERS
    环境变量，否则以 config.json 为准）。读不到按 1。"""
    try:
        n = int(config_read().get("clusters") or 1)
    except Exception:
        n = 1
    return max(1, min(4, n))


def config_read():
    """直接读脚本容器挂载过来的 config.json（不经过 API：面板明确不代理 /config，因为里面有账号密码）。"""
    with open(CONFIG_JSON, "r", encoding="utf-8") as f:
        return json.load(f)


def config_redacted(cfg):
    """回传前把账号密码/TOTP 打码，前端只需要结构。"""
    out = json.loads(json.dumps(cfg))
    for a in out.get("accounts") or []:
        if a.get("password"):
            a["password"] = "******"
        if a.get("totpSecret"):
            a["totpSecret"] = "******"
        if a.get("recoveryEmail"):
            a["recoveryEmail"] = "******"
    return out


def config_patch(patch):
    """合并写回 config.json（保留密码等未传字段），成功后备份。

    顶层键必须已存在于 config.json：手滑写错的键、或上游改名后的旧键一旦合并进去，脚本每次启动
    都会读到。新版脚本新增的配置项会在脚本容器启动时自动补齐进文件，所以不会挡住合法的新字段。"""
    if not isinstance(patch, dict) or not patch:
        return {"error": "空 patch"}
    cfg = config_read()
    unknown = [k for k in patch if k != "accounts" and k not in cfg]
    if unknown:
        return {"error": "config.json 里没有这些配置项，未保存：" + "、".join(map(str, unknown))
                        + "（只改已存在的项；新增项由脚本容器启动时自动补齐）",
                "unknown": unknown}
    for k, v in patch.items():
        if k == "accounts":
            continue  # 账号信息只走账号文件 / 面板账号页，避免 JSON 编辑器把密码写坏
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    bak = CONFIG_JSON + ".bak"
    try:
        with open(bak, "w", encoding="utf-8") as f:
            json.dump(config_read(), f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    tmp = CONFIG_JSON + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, CONFIG_JSON)
    except Exception as e:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return {"error": f"写入 config.json 失败：{e}"}
    return {"ok": True, "config": config_redacted(cfg)}




def cron_state():
    """对接 v4-china：真实生效的调度在脚本容器里，以它控制 API 的 GET /schedule 为准。
    返回 {"cron", "on", "writable", "source"}；API 不通时回退到空计划（界面显示关闭）。"""
    code, body = api_call("GET", "/schedule", timeout=10)
    if code == 200:
        try:
            d = json.loads(body)
            return {"cron": d.get("cron") or "",
                    "on": bool(d.get("enabled")) and bool(d.get("cron")),
                    "writable": bool(d.get("writable")),
                    "source": d.get("source") or "",
                    "error": ""}
        except Exception:
            pass
    try:
        err = json.loads(body).get("error") if body else ""
    except Exception:
        err = ""
    return {"cron": "", "on": False, "writable": False, "source": "",
            "error": err or f"控制 API 不可达（HTTP {code}）"}


def apply_cron_remote(cron, enabled):
    """把全局计划写进脚本容器：PUT /schedule → 脚本落盘 config/schedule.json 并立即重载 cron。
    需要脚本容器开启 API_ALLOW_SCHEDULE_WRITE=true，否则 API 返回 403。"""
    code, body = api_call("PUT", "/schedule", {"enabled": bool(enabled), "cron": cron}, timeout=30)
    try:
        d = json.loads(body) if body else {}
    except Exception:
        d = {}
    if code == 200:
        return {"ok": True, "cron": d.get("cron"), "enabled": d.get("enabled")}
    err = (d.get("error") if isinstance(d, dict) else "") or f"HTTP {code}"
    if code == 403:
        err = "脚本容器未开启调度写入：请在脚本容器的环境变量里设置 API_ALLOW_SCHEDULE_WRITE=true"
    return {"ok": False, "err": err}


def restart_script_via_api(timeout=15):
    """账号/.env 改动后让脚本容器重新加载环境。

    Docker 的 env_file 只在创建容器时读一次，docker restart 不会重读——所以本方案改成把 .env
    以文件挂进脚本容器，控制 API 启动时自己读（loadEnvFile）。于是"应用改动"只需让 API 进程退出：
    POST /shutdown → 容器退出 → restart: unless-stopped 自动拉起 → 重新读到新的 .env。
    不需要挂 docker.sock，容器也仍然归 compose 管理。"""
    code, body = api_call("POST", "/shutdown", {}, timeout=timeout)
    if code in (200, 202):
        return {"code": 0,
                "out": "已通知脚本容器重载（约 10–20 秒后恢复），期间任务配置页暂时不可用"}
    try:
        detail = json.loads(body).get("error")
    except Exception:
        detail = None
    detail = str(detail or "")
    if code == 502 or not detail or "urlopen" in detail or "HTTPConnection" in detail or "Connection" in detail:
        detail = "控制 API 不可达"
    return {"code": code, "err": f"{detail}，无法自动通知脚本容器重载。账号文件已保存；"
                                  "脚本容器恢复后执行 docker compose restart script 即可生效"}


def run_rebuild(timeout=300):
    """上游这里会重建面板自己所在的容器；对接 v4-china 时脚本与面板是两个容器，
    要重载的是脚本容器，所以改成通过控制 API 让它退出后由 Docker 自动拉起。"""
    return restart_script_via_api()


def run_state():
    code, body = api_call("GET", "/status", timeout=10)
    if code != 200:
        return "unknown"
    try:
        return json.loads(body).get("state", "unknown")
    except Exception:
        return "unknown"


def login_assist_mod():
    """登录助手模块；把本模块注入进去（它要用 sh / docker_ok / run_state / 路径常量 / log）。"""
    import login_assist
    login_assist.init(sys.modules[__name__])
    return login_assist


# ---------- 推送 ----------
MEDALS = ("\U0001F947", "\U0001F948", "\U0001F949")


def _fmt_num(n):
    try:
        return f"{int(n):,}"
    except (TypeError, ValueError):
        return str(n)


def stats_settle(max_wait=90, quiet=8):
    """等统计数据落稳：今日账号数齐、每个号都带余额、总分连续 quiet 秒不变。

    跑完瞬间 stats 还没聚合第二个号（余额为空、总分偏小），直接 build_summary
    会推出「本轮 +201 · 余额 15,792」这种半截数据。返回 True=已稳定，False=超时。
    """
    import stats as statsmod
    deadline = time.time() + max_wait
    last_total, stable_since = None, None
    while True:
        try:
            data = statsmod.refresh(2)
        except Exception:
            data = {}
        days = data.get("days") or []
        today = days[-1] if days else {}
        accts = today.get("accounts") or {}
        total = int(today.get("total") or 0)
        missing = [k for k, v in accts.items() if not v.get("balance")]
        if total != last_total:
            last_total, stable_since = total, time.time()
        ready = bool(accts) and not missing and stable_since and (time.time() - stable_since) >= quiet
        if ready:
            return True
        if time.time() >= deadline:
            log(f"[notify] 统计未在 {max_wait}s 内落稳（总分 {total}，缺余额 {len(missing)} 个），按当前数据推送")
            return False
        time.sleep(5)


def _account_order():
    """邮箱（小写）→ 脚本里的账号编号（.env 的 ACCOUNT_N 顺序）。拿不到账号表时返回空表。"""
    try:
        return {str(a.get("email") or "").lower(): int(a.get("index") or 0)
                for a in env_accounts() if a.get("email")}
    except Exception:
        return {}


def _summary_rows(accts, order):
    """通知正文的账号顺序：按脚本里的账号编号排（账号表里没有的排在最后），和脚本运行顺序一致。

    奖牌仍按今日得分发：得分为 0 的拿不到奖牌，只用小方块。"""
    def pos(item):
        acct, v = item
        idx = order.get(str(v.get("email") or acct).lower())
        return (idx if idx is not None else 10 ** 6, acct)

    rows = sorted(accts.items(), key=pos)
    scored = [int(v.get("total") or 0) for _, v in rows]
    out = []
    for acct, v in rows:
        got = int(v.get("total") or 0)
        rank = sum(1 for s in scored if s > got)
        badge = MEDALS[rank] if got > 0 and rank < len(MEDALS) else "\u25aa\ufe0f"
        out.append((acct, v, got, badge))
    return out


def build_summary():
    """从统计里拼当天收益摘要，返回 (分数, 正文)。正文用 Telegram HTML。"""
    import stats as statsmod
    data = statsmod.refresh(2)
    days = data.get("days") or []
    if not days:
        return 0, "暂无统计数据"
    today = days[-1]
    yest = days[-2] if len(days) > 1 else {"total": 0}
    accts = today.get("accounts") or {}
    total = int(today.get("total") or 0)
    yest_total = int(yest.get("total") or 0)
    rows = _summary_rows(accts, _account_order())

    lines = [f"\U0001F4C5 <b>{time.strftime('%Y-%m-%d')}</b> \u00b7 {len(rows)} \u4e2a\u8d26\u53f7\u5df2\u5b8c\u6210",
             "\u2501" * 12]
    for acct, v, got, badge in rows:
        bal = v.get("balance")
        head = f"{badge} <b>{acct}</b>"
        if not got:
            head += "  <i>\u4eca\u65e5 0 \u5206</i>"
        lines.append(head)
        bits = [f"\u4eca\u65e5 <b>+{got}</b> \u5206"]
        if bal:
            bits.append(f"\u4f59\u989d <code>{_fmt_num(bal)}</code>")
        lines.append("    " + " \u00b7 ".join(bits))

    total_bal = sum((v.get("balance") or 0) for v in accts.values())
    missing_bal = [k for k, v in accts.items() if not v.get("balance")]
    lines.append("\u2501" * 12)
    tail = f"\U0001F4B0 \u5408\u8ba1 <b>+{total}</b> \u5206"
    if total_bal and not missing_bal:
        tail += f" \u00b7 \u4f59\u989d <b>{_fmt_num(total_bal)}</b>"
    elif total_bal and missing_bal:
        tail += f" \u00b7 \u4f59\u989d <b>{_fmt_num(total_bal)}</b>+（{len(missing_bal)} \u4e2a\u53f7\u672a\u62c9\u5230\uff09"
    lines.append(tail)
    if yest_total:
        diff = total - yest_total
        arrow = "\U0001F4C8" if diff > 0 else ("\U0001F4C9" if diff < 0 else "\u2796")
        sign = f"+{diff}" if diff > 0 else str(diff)
        lines.append(f"{arrow} \u5bf9\u6bd4\u6628\u65e5 {yest_total} \u5206\uff1a<b>{sign}</b>")
    return total, "\n".join(lines)


def notify_loop():
    """监听运行状态变化 → 推送；另管每日汇总。"""
    import notify as notifymod
    prev = None
    daily_sent = ""
    while True:
        try:
            cfg = notifymod.load()
            ev = cfg.get("events") or {}
            code, body = api_call("GET", "/status", timeout=10)
            st = json.loads(body) if code == 200 else {}
            state = st.get("state")
            if prev == "running" and state in ("idle", "failed", "error", "stopped"):
                last = st.get("lastExit") or {}
                code_exit = last.get("code")
                # 先等 stats 聚合完（否则会推出半截账号/余额）
                try:
                    stats_settle()
                except Exception as _se:
                    log("[notify] stats_settle 异常", _se)
                score, text = build_summary()
                # —— 连续失败 / 连续 0 分告警（状态落盘，重启不清零） ——
                try:
                    as_ = load_json(ALERT_FILE, {"fails": 0, "zeros": 0, "failAlerted": False, "zeroAlerted": False})
                    bad = code_exit not in (0, None, 143)
                    as_["fails"] = as_.get("fails", 0) + 1 if bad else 0
                    as_["zeros"] = as_.get("zeros", 0) + 1 if (score or 0) == 0 else 0
                    if bad and as_["fails"] >= 2 and not as_.get("failAlerted"):
                        notifymod.broadcast(f"🚨 微软积分 · 连续 {as_['fails']} 次异常退出",
                                            f"已连续 {as_['fails']} 次异常退出（最近退出码 {code_exit}）\n{text}")
                        as_["failAlerted"] = True
                        log(f"[notify] 连续失败告警（{as_['fails']} 次）")
                    if as_["fails"] == 0:
                        as_["failAlerted"] = False
                    if (score or 0) == 0 and as_["zeros"] >= 2 and not as_.get("zeroAlerted"):
                        notifymod.broadcast(f"🟡 微软积分 · 连续 {as_['zeros']} 次 0 分",
                                            f"已连续 {as_['zeros']} 次运行没有得分，检查登录/地区/配额\n{text}")
                        as_["zeroAlerted"] = True
                        log(f"[notify] 连续 0 分告警（{as_['zeros']} 次）")
                    if (score or 0) > 0:
                        as_["zeroAlerted"] = False
                    save_json(ALERT_FILE, as_)
                except Exception as _e:
                    log("[notify] 告警状态处理异常", _e)
                if code_exit not in (0, None, 143):
                    if ev.get("on_error", True):
                        t = f"⚠️ 微软积分 · 运行异常（退出码 {code_exit}）"
                        res = notifymod.broadcast(t, text)
                        log(f"[notify] 异常通知渠道 {len(res or [])} 个" if res else "[notify] 未配置渠道，异常未外发")
                elif ev.get("on_finish", True):
                    res = notifymod.broadcast(f"✅ 微软积分 · 本轮 +{score} 分", text)
                    if res:
                        okn = sum(1 for r in res if r.get("ok"))
                        log(f"[notify] 完成通知已发送 {okn}/{len(res)} 个渠道")
                    else:
                        log("[notify] 未配置推送渠道，跳过完成通知（每日汇总由下面的 daily_summary 单独发）")
            if ev.get("daily_summary"):
                now = time.strftime("%H:%M")
                stamp = time.strftime("%Y%m%d") + now
                if now == (ev.get("daily_time") or "10:00") and daily_sent != stamp:
                    score, text = build_summary()
                    notifymod.broadcast(f"📅 微软积分 · 今日汇总 {score} 分", text)
                    daily_sent = stamp
                    log("[notify] 已推送每日汇总")
            prev = state
        except Exception as e:
            log("[notify] 异常", e)
        time.sleep(15)


# ---------- HTTP ----------
def sign_cookie(ts):
    msg = str(ts).encode()
    return hmac.new(COOKIE_KEY, msg, hashlib.sha256).hexdigest()


def make_cookie():
    ts = int(time.time())
    return f"{COOKIE_NAME}={ts}.{sign_cookie(ts)}; Path=/; HttpOnly; SameSite=Lax; Max-Age=604800"


def check_cookie(header):
    if not header:
        return False
    for part in header.split(";"):
        part = part.strip()
        if part.startswith(COOKIE_NAME + "="):
            raw = part.split("=", 1)[1]
            try:
                ts, sig = raw.split(".", 1)
                if int(ts) + 604800 < time.time():
                    return False
                return hmac.compare_digest(sig, sign_cookie(ts))
            except Exception:
                return False
    return False


# ---------- 登录限速（防局域网爆破） ----------
_LOGIN_FAILS = {}
_LOGIN_LOCK = threading.Lock()
LOGIN_MAX_FAIL = 5
LOGIN_LOCK_SEC = 300


def _login_state(ip):
    now = time.time()
    with _LOGIN_LOCK:
        n, until = _LOGIN_FAILS.get(ip, (0, 0))
        if until and now > until:
            _LOGIN_FAILS.pop(ip, None)
            return 0, 0
        return n, until


def _login_fail(ip):
    with _LOGIN_LOCK:
        now = time.time()
        if len(_LOGIN_FAILS) > 500:          # 扫描器伪造来源时防止内存无界增长
            for k in [k for k, (_n, u) in _LOGIN_FAILS.items() if not u or u < now][:400]:
                _LOGIN_FAILS.pop(k, None)
        n, until = _LOGIN_FAILS.get(ip, (0, 0))
        n += 1
        until = time.time() + LOGIN_LOCK_SEC if n >= LOGIN_MAX_FAIL else until
        _LOGIN_FAILS[ip] = (n, until)
        return n, until


def _login_ok(ip):
    with _LOGIN_LOCK:
        _LOGIN_FAILS.pop(ip, None)


MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


# ---------------------------------------------------------------- 系统状态 / 运行历史 / 备份
# 通用小工具：跑一条命令（失败返回 None）、把字节数格式化成人能读的大小
def _sh(cmd, timeout=20):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
        return r.stdout.strip() if r.returncode == 0 else None
    except Exception:
        return None


def _fmt_size(n):
    try:
        n = float(n)
    except Exception:
        return "—"


RUNS_FILE = os.path.join(BASE, "runs.json")
NOTES_FILE = os.path.join(BASE, "accounts.json")
ALERT_FILE = os.path.join(BASE, "alert-state.json")


def notes_load():
    try:
        d = json.load(open(NOTES_FILE))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def notes_save(d):
    tmp = NOTES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, NOTES_FILE)

BACKUP_DIR = os.path.join(BASE, "backups")
_runs_lock = threading.Lock()
_cpu_prev = {"t": 0.0, "busy": 0, "total": 0}


def _rd(path):
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except Exception:
        return ""


def _cpu_pct():
    try:
        parts = _rd("/proc/stat").splitlines()[0].split()[1:]
        v = [int(x) for x in parts[:8]]
        busy = sum(v[:3]) + v[5] + v[6] + v[7]
        total = sum(v)
        pt, pb, ptt = _cpu_prev["t"], _cpu_prev["busy"], _cpu_prev["total"]
        _cpu_prev.update(t=time.time(), busy=busy, total=total)
        if pt and total > ptt:
            return round(100.0 * (busy - pb) / (total - ptt), 1)
    except Exception:
        pass
    return None


def _temp_c():
    """温度：不同机器传感器路径不一样（x86 走 hwmon、ARM 走 thermal_zone），全部扫一遍。"""
    import glob
    cands = sorted(glob.glob("/sys/class/thermal/thermal_zone*/temp")) + \
            sorted(glob.glob("/sys/class/hwmon/hwmon*/temp*_input"))
    for p in cands:
        t = _rd(p).strip()
        if t.isdigit():
            c = int(t) / 1000.0
            if 1 < c < 130:      # 过滤掉 0 和明显异常的读数
                return round(c, 1)
    return None


def _host_info():
    """这台机器的身份：换机器打开面板时，一眼看出数据来自哪台设备。"""
    osrel = {}
    for ln in _rd("/etc/os-release").splitlines():
        if "=" in ln:
            k, v = ln.split("=", 1)
            osrel[k] = v.strip().strip('"')
    return {
        "name": socket.gethostname(),
        "kernel": platform.release(),
        "os": osrel.get("PRETTY_NAME") or osrel.get("NAME") or "",
        "arch": platform.machine(),
    }


def _fmt_mb(kb):
    return round(kb / 1024.0)


def sys_info():
    mem = {}
    for ln in _rd("/proc/meminfo").splitlines():
        if ":" in ln:
            k, rest = ln.split(":", 1)
            try:
                mem[k.strip()] = int(rest.split()[0])
            except Exception:
                pass
    total_kb = mem.get("MemTotal", 0)
    avail_kb = mem.get("MemAvailable", 0)
    du = {"total": 0, "used": 0, "free": 0, "percent": 0}
    try:
        u = shutil.disk_usage("/")
        du = {"total": round(u.total / 2**30, 1), "used": round(u.used / 2**30, 1),
              "free": round(u.free / 2**30, 1),
              "percent": round(100.0 * u.used / u.total, 1)}
    except Exception:
        pass
    cname = SCRIPT_CONTAINER
    fmt = "{{.State.Status}}|{{.State.StartedAt}}|{{.Config.Image}}|{{.HostConfig.Memory}}"
    raw = _sh(["docker", "inspect", cname, "--format", fmt], 10) or ""
    if not raw:
        # 容器名可能被用户改过，按镜像名兜底找
        listing = _sh(["docker", "ps", "-a", "--format", "{{.Names}}|{{.Image}}"], 10) or ""
        for line in listing.splitlines():
            n, _, img = line.partition("|")
            if "microsoft-rewards" in img or img.startswith("ms-rewards"):
                cname = n
                raw = _sh(["docker", "inspect", cname, "--format", fmt], 10) or ""
                break
    parts = (raw.split("|") + ["", "", "", ""])[:4]
    cont = {"name": cname, "status": parts[0] or "未运行", "since": parts[1][:19].replace("T", " "),
            "image": parts[2], "memLimit": parts[3] not in ("", "0")}
    if not raw:
        # 面板没挂 docker.sock 时拿不到容器状态：改用脚本控制 API 的 /health 判断脚本是否在线
        hc, hb = api_call("GET", "/health", timeout=8)
        if hc == 200:
            try:
                h = json.loads(hb)
            except Exception:
                h = {}
            cont = {"name": SCRIPT_CONTAINER, "status": "运行中（控制 API 在线）", "since": "",
                    "image": f"{SCRIPT_LABEL} v{h.get('version') or ''}".strip(), "memLimit": False}
        else:
            cont = {"name": SCRIPT_CONTAINER, "status": "未运行 / 控制 API 不可达", "since": "",
                    "image": "", "memLimit": False}
    up = float((_rd("/proc/uptime").split() or ["0"])[0] or 0)
    return {
        "cpu": {"load1": round(os.getloadavg()[0], 2), "load5": round(os.getloadavg()[1], 2),
                "pct": _cpu_pct(), "cores": os.cpu_count()},
        "mem": {"total": _fmt_mb(total_kb), "used": _fmt_mb(total_kb - avail_kb),
                "avail": _fmt_mb(avail_kb),
                "percent": round(100.0 * (total_kb - avail_kb) / total_kb, 1) if total_kb else 0},
        "disk": du,
        "temp": _temp_c(),
        "uptime": f"{int(up // 86400)}天{int(up % 86400 // 3600)}h",
        "container": cont,
        "host": _host_info(),
        "at": time.strftime("%H:%M:%S"),
    }


def runs_load():
    try:
        with open(RUNS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def runs_append(rec):
    with _runs_lock:
        data = runs_load()
        data.append(rec)
        data = data[-300:]
        tmp = RUNS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, RUNS_FILE)


def runs_loop():
    """轮询 API 状态，自动记录每次运行（cron 触发和手动触发都能记）。"""
    prev = None
    started = None
    while True:
        try:
            code, body = api_call("GET", "/status", timeout=8)
            st = json.loads(body) if code == 200 else {}
            state = st.get("state")
            if prev != "running" and state == "running":
                started = time.time()
            elif prev == "running" and state != "running" and started:
                last = st.get("lastExit") or {}
                dur = int(time.time() - started)
                try:
                    score = build_summary()[0]
                except Exception:
                    score = None
                runs_append({
                    "start": time.strftime("%Y-%m-%d %H:%M", time.localtime(started)),
                    "dur": dur,
                    "exit": last.get("code"),
                    "state": state,
                    "score": score,
                })
                started = None
            prev = state
        except Exception:
            pass
        time.sleep(15)



def run_account_failed(a):
    """账号这次算不算失败：脚本明确报了失败，或者没说成功却带着错误信息
    （和页面上的 runAccountFailed 判定一致）。"""
    return a.get("success") is False or (a.get("success") is None and bool(a.get("error")))


def runs_container(days=3, account=None):
    """从面板落盘的 run-history.json 读运行记录（含每账号收集分），默认最近 3 天。
    对接 v4-china：这份文件由 sync_history() 从控制 API /history 同步而来（见文件顶部 RUNHIST）。"""
    import datetime as _dt
    try:
        with open(RUNHIST, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            data = []
    except Exception:
        data = []
    cutoff = time.time() - days * 86400
    rows = []
    unfinished = []          # (运行开始, 运行结束, 账号明细)：没跑到「账户完成」的账号，得分要按日志重算
    for e in data:
        try:
            ts = _dt.datetime.strptime(str(e.get("startedAt"))[:19], "%Y-%m-%dT%H:%M:%S").replace(
                tzinfo=_dt.timezone.utc).astimezone().timestamp()
        except Exception:
            continue
        if ts < cutoff:
            continue
        run = e.get("run") or {}
        totals = run.get("totals") or {}
        exitinfo = e.get("exit") or {}
        accs = []
        pending = []             # 这次运行里没跑完的账号，等行建好再登记
        for a in (run.get("accounts") or []):
            acc = {"email": a.get("email"),
                   "collected": a.get("collectedPoints"),
                   "before": a.get("initialPoints"),
                   "after": a.get("finalPoints"),
                   # 账号为什么算失败：success=False 或带着错误信息（见 sync_history 的判定）
                   "success": a.get("success"),
                   "error": a.get("error")}
            # 运行结束了，账号却既没说成功也没报错：它没跑到「账户完成」（多半是整轮运行被强制结束）
            if a.get("success") is None and not a.get("error"):
                acc["unfinished"] = True
                end = _iso_to_epoch(e.get("endedAt")) or (ts + round(float(totals.get("runtimeMinutes") or 0) * 60))
                pending.append((ts, end, acc))
            accs.append(acc)
        collected = totals.get("collected")
        row = {
            "ts": ts,
            "start": time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)),
            # 前端按「秒」渲染耗时；文件里存的是分钟
            "dur": round(float(totals.get("runtimeMinutes") or 0) * 60),
            "status": exitinfo.get("status") or run.get("status") or "",
            "code": exitinfo.get("code"),
            "signal": exitinfo.get("signal"),
            "collected": collected,
            "accounts": accs,
        }
        rows.append(row)
        unfinished.extend(p + (row,) for p in pending)
    if unfinished:
        _fix_unfinished(unfinished)
    # 先在当天的完整记录上叠加差额，再按账号筛选：每个账号的"最后一次运行"和差额
    # 在筛选前后才是同一个，不会因为别的运行被筛掉而变
    rows.sort(key=lambda r: r["ts"], reverse=True)
    rows = _overlay_rewards(rows)
    if account:
        want = str(account).lower()
        out = []
        for r in rows:
            hit = [x for x in r["accounts"] if (x.get("email") or "").lower() == want]
            if not hit:
                continue
            # 筛选视图的行合计 = 所选账号的得分（含他自己的差额），别的账号不计入
            r["collected"] = hit[0].get("collected")
            r["manual"] = hit[0].get("manual")
            # 账号明细也只留所选账号。状态同样只看所选账号：别的账号失败不拖累这一行
            # （退出码仍然算——进程异常退出、被手动停止，对所选账号这一行一样成立）
            r["accounts"] = hit
            r["status"] = "failed" if run_account_failed(hit[0]) else "completed"
            out.append(r)
        rows = out
    return rows


def _fix_unfinished(unfinished, slack=300):
    """没跑到「账户完成」的账号：把控制 API 给的得分换成按运行日志算出来的值（只改显示，不动落盘数据）。

    控制 API 的 /history 在这种情况下给的是它自己的实时计数（collectedPoints ?? live.gained），
    读文每个阶段的三种日志各算一次、搜索又只认收尾汇总：实际 90 分会记成 120。
    日志里找不到这个账号在这段时间的记录（被裁剪、面板当时没在线采集）就保留原值。"""
    import stats as statsmod
    try:
        events = statsmod.cached_events()
    except Exception as e:
        log("[runs] 读运行日志失败，未跑完的账号沿用控制 API 的得分", e)
        return
    for start, end, acc, row in unfinished:
        pts = statsmod.account_run_points(acc.get("email"), start - slack, end + slack, events=events)
        if pts is None:
            continue
        old = acc.get("collected")
        acc["collected"] = pts
        # 行合计是控制 API 按旧值算的，跟着改
        if row.get("collected") is not None and old is not None:
            row["collected"] += pts - int(old)


def _overlay_rewards(rows):
    """把奖励中心读到的「今日已赚」并进运行历史的得分列（只改显示，不动落盘数据）。

    口径与总览统计一致：某账号当天各次运行的脚本得分之和，比站点读数低时，差额算
    「手动完成」，加到该账号当天最后一次运行的那一行（rows 按开始时间倒序，第一条就是
    最后一次）。当天没有运行就不加——不凭空造一行运行记录，站点读数看奖励中心和总览。

    每个账号各算各的差额，落在各自最后一次运行上；几个账号的"最后一次"可以不是同一行。"""
    import stats as statsmod
    by_day = {}
    for r in rows:
        day = time.strftime("%Y-%m-%d", time.localtime(r["ts"]))
        for a in r.get("accounts") or []:
            local = str(a.get("email") or "").split("@")[0].lower()
            if local:
                by_day.setdefault((day, local), []).append((r, a))
    for (day, local), items in by_day.items():
        try:
            snap = statsmod.rewards_today(day).get(local) or {}
            site = int(snap.get("points") or 0)
        except Exception:
            continue
        script_sum = sum(int(a.get("collected") or 0) for _, a in items)
        delta = site - script_sum
        if delta <= 0:
            continue
        row, acc = items[0]          # 当天最后一次运行
        acc["collected"] = int(acc.get("collected") or 0) + delta
        acc["manual"] = delta
        row["collected"] = int(row.get("collected") or 0) + delta
        row["manual"] = int(row.get("manual") or 0) + delta
    return rows


def runs_fallback(days=3, account=None):
    cutoff = time.time() - days * 86400
    out = []
    for r in runs_load()[::-1]:
        try:
            ts = time.mktime(time.strptime(r.get("start") + ":00", "%Y-%m-%d %H:%M:%S"))
        except Exception:
            continue
        if ts < cutoff:
            continue
        # 这是面板自己轮询 /status 记下的运行（控制 API 不可达、拿不到 /history 时才有），
        # 没有每账号明细；score 是累计总分而非本次得分，所以不当作 collected 展示。
        out.append({"start": r.get("start"), "ts": ts, "dur": r.get("dur"), "status": r.get("state") or "",
                    "code": r.get("exit"), "collected": None, "accounts": []})
    return out


def runs_merged(days=3, account=None):
    """运行历史 = 控制 API 的 /history 落盘记录 + 面板自己轮询记下的运行（仅当 API 历史没覆盖到）。

    轮询记录的开始时间只有分钟精度（面板每 15 秒才看一次状态，记的是"看到在跑"的那一刻），
    所以判断两条记录是不是同一次运行，不能拿开始时间硬对，要看时间段有没有重叠：
    轮询记录的时间段 [分钟起点, 分钟起点+60] 与 API 记录的 [开始, 开始+耗时] 有交集就算同一次。
    早先把"开始时间"限制在 API 开始前 20 秒内，运行在第 21 秒之后发起时就会漏判，同一次运行显示两行。"""
    rows = runs_container(days, account)
    if not account:
        extra = [r for r in runs_fallback(days)
                 if not any(_runs_overlap(r, h) for h in rows)]
        rows = sorted(rows + extra, key=lambda r: r["ts"], reverse=True)
    if not rows:
        rows = runs_fallback(days, account)
    return rows


def _runs_overlap(poll_row, api_row):
    """poll_row：面板轮询记录（ts 为分钟起点）；api_row：/history 记录。"""
    dur = max(float(api_row.get("dur") or 0), 0)
    return (poll_row["ts"] + 60 >= api_row["ts"] - 20        # 轮询看到的这一分钟不早于运行开始
            and poll_row["ts"] <= api_row["ts"] + dur + 60)  # 也不晚于运行结束


def backup_create(note=""):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    name = "panel-" + time.strftime("%Y%m%d-%H%M%S") + ".zip"
    path = os.path.join(BACKUP_DIR, name)
    files = [".env", "config.json", "schedule.json", "proxies.json", "rewards.json", "notify.json"]
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for f in files:
            src = ENVFILE if f == ".env" else (CONFIG_JSON if f == "config.json" else os.path.join(BASE, f))
            if os.path.isfile(src):
                z.write(src, f)
    return {"name": name, "size": _fmt_size(os.path.getsize(path)),
            "note": note, "at": time.strftime("%Y-%m-%d %H:%M")}


def backup_list():
    os.makedirs(BACKUP_DIR, exist_ok=True)
    out = []
    for f in sorted(os.listdir(BACKUP_DIR), reverse=True):
        if f.endswith(".zip"):
            p = os.path.join(BACKUP_DIR, f)
            out.append({"name": f, "size": _fmt_size(os.path.getsize(p)),
                        "at": time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(p)))})
    return out[:30]


def backup_restore(name):
    if not re.fullmatch(r"panel-\d{8}-\d{6}\.zip", name or ""):
        return {"error": "非法备份名"}
    path = os.path.join(BACKUP_DIR, name)
    if not os.path.exists(path):
        return {"error": "备份不存在"}
    bak = os.path.join(BASE, "restore-before-" + time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(bak, exist_ok=True)
    for f in ("config.json", "schedule.json", "proxies.json", "rewards.json", "notify.json"):
        src = CONFIG_JSON if f == "config.json" else os.path.join(BASE, f)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(bak, f))
    if os.path.exists(ENVFILE):
        shutil.copy2(ENVFILE, os.path.join(bak, ".env"))
    env_restored = False
    with zipfile.ZipFile(path) as z:
        for member in z.namelist():
            if ".." in member or member.startswith("/"):
                continue
            if member == "config.json":
                z.extract(member, os.path.dirname(CONFIG_JSON))
            elif member == ".env" and os.path.isfile(ENVFILE):
                # 账号文件在挂载进来的 .env（ENVFILE），正常布局下挂的是目录，直接覆写即可
                # （当前文件已在上面另存到 restore-before-*/）。
                # 文件没挂进来时不要凭空建出一个文件：那样什么也不会生效，只是误导。
                with open(ENVFILE, "w", encoding="utf-8", newline="\n") as f:
                    f.write(z.read(member).decode("utf-8"))
                env_restored = True
            else:
                z.extract(member, BASE)
    return {"ok": True, "restored": name, "before": os.path.basename(bak),
            "envRestored": env_restored}


def set_account_secret(idx, password=None, totp=None):
    idx = int(idx)
    if not any(a["index"] == idx for a in env_accounts()):
        return {"error": f"账号 {idx} 不存在"}
    env_only = _env_only_error(idx)
    if env_only:
        return env_only
    lines = env_lines()
    if password is not None:
        lines = _put_account_key(lines, idx, "PASSWORD", password)
    if totp is not None:
        lines = _put_account_key(lines, idx, "TOTP_SECRET", totp.replace(" ", "").upper())
    _backup_env()
    _write_env(lines)
    return {"ok": True, "index": idx, "rebuild": run_rebuild()}




class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30          # 单连接读写超时，防 slowloris 占线程

    def log_message(self, fmt, *a):
        pass

    def handle_one_request(self):
        # 手机/浏览器随手关页面会 reset 连接，别让 traceback 刷满 journal
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError):
            self.close_connection = True

    # --- helpers ---
    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, rel):
        root = os.path.realpath(BASE)
        path = os.path.realpath(os.path.join(root, rel.lstrip("/")))
        # 只允许两种目标：BASE/index.html 与 BASE/static/ 下的静态资源。
        # 仅做「在根目录内」判断不够——panel.conf / notify.json / runlog.seen 都在根目录里，
        # /static/../panel.conf 会直接读到密钥。
        static_dir = os.path.join(root, "static")
        allowed = path == os.path.join(root, "index.html") or path.startswith(static_dir + os.sep)
        ext = os.path.splitext(path)[1].lower()
        if not allowed or ext not in MIME or not os.path.isfile(path):
            self.send_json(404, {"error": "not found"})
            return
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", MIME.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        # 面板更新很勤：index.html 必须 no-store，否则手机上一直加载旧版 UI（版本号显示上一版就是这个原因）
        if ext == ".html":
            self.send_header("Cache-Control", "no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(data)

    def authed(self):
        return check_cookie(self.headers.get("Cookie"))

    def _login_post(self, p, body):
        """登录助手的三个接口：start / answer / cancel。答案只在内存里转一手，不写日志。"""
        la = login_assist_mod()
        try:
            payload = json.loads(body or b"{}")
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return self.send_json(400, {"ok": False, "error": "请求格式不对"})
        if p == "/panel/login/start":
            try:
                idx = int(payload.get("index") or 0)
            except Exception:
                idx = 0
            email = account_email(idx)
            if not email:
                return self.send_json(404, {"ok": False, "error": f"账号 {idx} 不存在"})
            r = la.start(idx, email, bool(payload.get("fresh")))
            return self.send_json(200 if r.get("ok") else 409, r)
        if p == "/panel/login/answer":
            value = str(payload.get("value") or "").strip()
            if not value or len(value) > 200:
                return self.send_json(400, {"ok": False, "error": "输入为空或过长"})
            r = la.answer(value)
            return self.send_json(200 if r.get("ok") else 409, r)
        if p == "/panel/login/cancel":
            return self.send_json(200, la.cancel())
        return self.send_json(404, {"ok": False, "error": "接口不存在"})

    def read_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            n = 0
        if n > 1_048_576:          # 面板最大 1MB，别被超大 body 拖死线程
            return b""
        return self.rfile.read(n) if n else b""

    # --- routes ---
    def do_GET(self):
        u = urlparse(self.path)
        p = u.path

        if p in ("/", "/index.html"):
            return self.send_file("index.html")
        if p.startswith("/static/"):
            return self.send_file(p)

        if p == "/login":
            return self.send_file("index.html")

        if not self.authed():
            return self.send_json(401, {"error": "unauthorized"})

        if p == "/panel/proxies":
            lst = proxies_all()
            accs = env_accounts()
            binds = {}
            for a in accs:
                if not a.get("proxy"):
                    continue
                hit = next((x for x in lst
                            if x["host"] == a["proxy"]["host"] and str(x["port"]) == str(a["proxy"]["port"])
                            and x["type"] == a["proxy"]["type"]), None)
                binds[str(a["index"])] = hit["id"] if hit else "__unmanaged__"
            return self.send_json(200, {"proxies": [_proxy_public(x) for x in lst],
                                        "accounts": accs, "bindings": binds,
                                        "accountsFile": accounts_file_state()})

        if p == "/panel/rewards":
            qs = parse_qs(u.query)
            idx = int((qs.get("account") or ["1"])[0])
            email = account_email(idx)
            if not email:
                return self.send_json(404, {"error": f"账号 {idx} 不存在"})
            d = rewards_run(email)
            return self.send_json(200, {"email": email, "account": idx, "data": d,
                                        "synced": bool(d.get("ok") and isinstance(d.get("todayPoints"), int))})

        if p == "/panel/rewards/latest":
            qs = parse_qs(u.query)
            idx = int((qs.get("account") or ["1"])[0])
            email = account_email(idx)
            if not email:
                return self.send_json(404, {"error": f"账号 {idx} 不存在"})
            return self.send_json(200, {"email": email, "account": idx, "entry": rewards_latest(email)})

        if p == "/panel/login/status":
            return self.send_json(200, login_assist_mod().status())

        if p == "/panel/rewards/config":
            return self.send_json(200, rewards_conf())

        if p == "/panel/schedule":
            d = load_json(SCHED, {"enabled": False, "cron": "0 7 * * *"})
            if isinstance(d, dict):
                # 回显必须取「真实生效」的调度——以脚本容器控制 API 的 /schedule 为准，否则保存后刷新还是旧值
                st = cron_state()
                d["cron"] = st["cron"] or (d.get("cron") if st["on"] else "")
                d["cronOn"] = st["on"]
                d["enabled"] = st["on"]
                d["writable"] = st["writable"]
                d["source"] = st["source"]
                d["scheduleError"] = st["error"]
            return self.send_json(200, d)

        if p == "/panel/version":
            # schedule：真实生效的计划在脚本容器里，以它控制 API 的 /schedule 为准
            return self.send_json(200, {"version": VERSION, "build": BUILD_DATE,
                                        "target": SCRIPT_LABEL,
                                        "accountsFile": accounts_file_state(),
                                        "schedule": cron_state()})

        if p == "/panel/system":
            try:
                return self.send_json(200, sys_info())
            except Exception as e:
                return self.send_json(500, {"error": f"读取系统状态失败: {e}"})

        if p == "/panel/runs":
            q = parse_qs(u.query)
            try:
                days = int((q.get("days") or ["3"])[0])
            except Exception:
                days = 3
            days = max(1, min(days, 30))
            account = (q.get("account") or [""])[0].strip() or None
            # 运行刚结束时采集器（30 秒一轮）可能还没把 /history 同步落盘，这里按需同步一次，
            # 否则会回退到 runs.json 里没有账号明细的轮询记录。
            try:
                sync_history_throttled()
            except Exception:
                pass
            try:
                return self.send_json(200, {"runs": runs_merged(days, account), "days": days, "account": account})
            except Exception as e:
                return self.send_json(500, {"error": f"读取运行历史失败: {e}"})

        if p == "/panel/backup/list":
            return self.send_json(200, {"backups": backup_list()})

        if p == "/panel/backup/download":
            name = (parse_qs(u.query).get("name") or [""])[0]
            if not re.fullmatch(r"panel-\d{8}-\d{6}\.zip", name):
                return self.send_json(400, {"error": "非法备份名"})
            path = os.path.join(BACKUP_DIR, name)
            if not os.path.exists(path):
                return self.send_json(404, {"error": "备份不存在"})
            data = open(path, "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if p == "/panel/config":
            try:
                return self.send_json(200, {"config": config_redacted(config_read()), "path": CONFIG_JSON})
            except Exception as e:
                return self.send_json(500, {"error": f"读取 config.json 失败: {e}"})

        if p == "/panel/clusters":
            return self.send_json(200, {"clusters": config_clusters(),
                                        "accounts": len(env_accounts())})

        if p == "/panel/notify":
            import notify as notifymod
            safe = notifymod.load()
            # 不回传密码类字段的明文
            out = {"events": safe.get("events"), "channels": []}
            for ch in safe.get("channels", []):
                meta = notifymod.TYPES.get(ch.get("type"), {})
                secret_keys = {f[0] for f in meta.get("fields", []) if len(f) > 4 and f[4]}
                cfg = {}
                for k, v in (ch.get("config") or {}).items():
                    cfg[k] = ("******" if (k in secret_keys and v) else v)
                out["channels"].append({"id": ch.get("id"), "type": ch.get("type"),
                                        "name": ch.get("name"), "enabled": ch.get("enabled", True),
                                        "config": cfg})
            out["types"] = {k: {"label": v["label"], "hint": v["hint"], "fields": v["fields"]}
                            for k, v in notifymod.TYPES.items()}
            return self.send_json(200, out)

        if p == "/panel/accounts":
            # API 的账号运行状态是内存态，容器重建后就归零（累计积分/连续成功全变 0）。
            # 这里用面板自己落盘的统计补齐「累计余额 / 今日 / 近7日」，前端不再依赖内存态。
            accs, warns = _merged_accounts()
            try:
                import stats as statsmod
                data = statsmod.build(7)
                days = data.get("days") or []
                today = days[-1].get("accounts", {}) if days else {}
                per = {}
                for d in days:
                    for name, v in (d.get("accounts") or {}).items():
                        k = str(name).split("@")[0]
                        e = per.setdefault(k, {"d7": 0, "balance": None})
                        e["d7"] += int(v.get("total") or 0)
                        if v.get("balance") is not None:
                            e["balance"] = v["balance"]
                today_norm = {str(k).split("@")[0]: v for k, v in (today or {}).items()}
                try:
                    sync_history_throttled()
                except Exception:
                    pass
                rh = run_history_today()
                for a in accs:
                    key = str(a.get("email") or "").split("@")[0]
                    info = per.get(key) or {}
                    a["balance"] = info.get("balance")
                    a["todayPoints"] = int((today_norm.get(key) or {}).get("total") or 0)
                    a["points7d"] = info.get("d7", 0)
                    # run-history.json 是权威汇总：容器重建/日志被冲后依然准确，优先覆盖
                    h = rh.get(key) or {}
                    if h.get("balance") is not None:
                        a["balance"] = h["balance"]
                    if h.get("today") is not None:
                        a["todayPoints"] = max(int(a.get("todayPoints") or 0), int(h["today"]))
                    if h.get("status"):
                        a["lastStatus"] = h["status"]
                    if h.get("lastRunAt"):
                        a["lastRunAt"] = h["lastRunAt"]
            except Exception as e:
                log("[panel] 账号统计补全失败", e)
            _notes = notes_load()
            for a in accs:
                a["note"] = _notes.get(str(a.get("index")), "")
            return self.send_json(200, {"accounts": accs, "state": run_state(),
                                        "warnings": warns,
                                        "accountsFile": accounts_file_state()})

        if p == "/panel/stats":
            import stats as statsmod
            data = statsmod.refresh(14)
            try:
                n = int((parse_qs(u.query).get("days") or ["7"])[0])
            except Exception:
                n = 7
            n = max(1, min(14, n))
            return self.send_json(200, {
                "generatedAt": data["generatedAt"],
                "days": data["days"][-n:],
                "categories": data["categories"],
                "accounts": data["accounts"],
            })

        if p.startswith("/api/"):
            target = p[4:] or "/"
            if proxy_blocked(target):
                return self.send_json(403, {"error": "面板不代理 /config（含账号密码）"})
            qs = ("?" + u.query) if u.query else ""
            code, body = api_call("GET", target + qs, timeout=30)
            self.send_response(proxy_status(code))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        return self.send_json(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        p = u.path
        body = self.read_body()

        if p == "/login":
            ip = self.client_address[0]
            n, until = _login_state(ip)
            if until and time.time() < until:
                return self.send_json(429, {"ok": False, "error": f"尝试过多，请 {int((until - time.time()) / 60) + 1} 分钟后再试"})
            try:
                data = json.loads(body or b"{}")
            except Exception:
                data = {}
            if hmac.compare_digest(str(data.get("password", "")), PASSWORD):
                _login_ok(ip)
                self.send_response(200)
                self.send_header("Set-Cookie", make_cookie())
                payload = b'{"ok":true}'
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            else:
                fails, lock_until = _login_fail(ip)
                if lock_until and time.time() < lock_until:
                    log(f"[login] {ip} 连续失败 {fails} 次，锁定 {LOGIN_LOCK_SEC}s")
                time.sleep(0.6)
                self.send_json(401, {"ok": False, "error": "密码错误"})
            return

        if p == "/logout":
            self.send_response(200)
            self.send_header("Set-Cookie", f"{COOKIE_NAME}=; Path=/; Max-Age=0")
            payload = b'{"ok":true}'
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        if not self.authed():
            return self.send_json(401, {"error": "unauthorized"})

        if p == "/panel/config":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            # 允许两种：{patch:{...}} 增量，或直接给完整对象
            patch = payload.get("patch") if isinstance(payload.get("patch"), dict) else payload
            res = config_patch(patch)
            if res.get("error"):
                return self.send_json(400, res)
            return self.send_json(200, res)

        if p == "/panel/clusters":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            if run_state() == "running":
                return self.send_json(409, {"error": "任务正在运行，先停止再改并发"})
            try:
                n = int(payload.get("clusters") or 1)
            except Exception:
                return self.send_json(400, {"error": "并发数需要是 1–4"})
            n = max(1, min(4, n))
            # 写进脚本的 config.json（下次运行生效，不用重启容器）。
            # 注意：若脚本容器显式设置了 CONFIG_CLUSTERS 环境变量，它每次启动都会覆盖 config.json。
            res = config_patch({"clusters": n})
            if res.get("error"):
                return self.send_json(400, res)
            return self.send_json(200, {"ok": True, "clusters": n,
                                        "message": "已写入 config.json，下次运行生效"})

        if p.startswith("/panel/login/"):
            return self._login_post(p, body)

        if p == "/panel/run":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                payload = {}
            acc = payload.get("account")
            body_obj = {"accountIndex": int(acc)} if acc else {}
            code, resp = api_call("POST", "/start", body_obj, timeout=30)
            if code not in (200, 202):
                msg = "启动失败"
                if isinstance(resp, dict):
                    msg = resp.get("error") or msg
                elif isinstance(resp, (bytes, bytearray)):
                    # 控制 API 的错误是 JSON；取出 error 字段给用户看，别把整串 JSON 原样甩到页面上
                    raw = resp.decode("utf-8", "replace").strip()
                    try:
                        msg = json.loads(raw).get("error") or raw[:200] or msg
                    except Exception:
                        msg = raw[:200] or msg
                return self.send_json(code if isinstance(code, int) and code >= 400 else 502,
                                      {"ok": False, "error": msg})
            return self.send_json(200, {"ok": True, "account": acc or "all",
                                        "message": "已启动" + (f"（账号 {acc}）" if acc else "（全部账号）")})

        if p == "/panel/backup":
            try:
                return self.send_json(200, backup_create("手动备份"))
            except Exception as e:
                return self.send_json(500, {"error": f"备份失败: {e}"})

        if p == "/panel/backup/restore":
            try:
                _pl = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            if run_state() == "running":
                return self.send_json(409, {"error": "任务运行中，先停下再恢复配置"})
            res = backup_restore(str(_pl.get("name") or ""))
            if res.get("error"):
                return self.send_json(400, res)
            # .env 被恢复后脚本容器要重新读一遍：POST /shutdown 让它自重启
            if res.get("envRestored"):
                res["restart"] = restart_script_via_api()
            return self.send_json(200, {"ok": True, "note": "已恢复文件；脚本容器正在重载 .env", **res})

        if p == "/panel/accounts/note":
            try:
                _pl = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            idx = str(int(_pl.get("index") or 0))
            if not any(str(a["index"]) == idx for a in env_accounts()):
                return self.send_json(400, {"error": f"账号 {idx} 不存在"})
            note = str(_pl.get("note") or "").strip()[:40]
            d = notes_load()
            if note:
                d[idx] = note
            else:
                d.pop(idx, None)
            notes_save(d)
            return self.send_json(200, {"ok": True, "index": int(idx), "note": note})

        if p == "/panel/accounts/secret":
            try:
                _pl = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            if run_state() == "running":
                return self.send_json(409, {"error": "任务运行中，先停下再改账号密码"})
            res = set_account_secret(_pl.get("index") or 0, _pl.get("password"), _pl.get("totp"))
            if res.get("error"):
                return self.send_json(409 if res.get("code") == "ENV_DEFINED" else 400, res)
            return self.send_json(200, res)

        if p == "/panel/proxies":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            res = add_proxy(payload)
            if res.get("error"):
                return self.send_json(400, res)
            if payload.get("test"):
                res["test"] = test_proxy(next(x for x in proxies_all() if x["id"] == res["proxy"]["id"]))
            return self.send_json(200, res)

        if p == "/panel/proxies/delete":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            res = del_proxy(str(payload.get("id", "")))
            if res.get("error"):
                return self.send_json(400, res)
            res["rebuild"] = run_rebuild()
            return self.send_json(200, res)

        if p == "/panel/proxies/test":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            pid = str(payload.get("id", ""))
            if pid:
                tgt = next((x for x in proxies_all() if x["id"] == pid), None)
            else:
                tgt = {"type": payload.get("type", "http"), "host": payload.get("host"),
                       "port": payload.get("port"), "username": payload.get("username", ""),
                       "password": payload.get("password", "")}
            if not tgt or not tgt.get("host"):
                return self.send_json(400, {"error": "缺少代理地址"})
            return self.send_json(200, test_proxy(tgt))

        if p == "/panel/accounts/proxy":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            idx = int(payload.get("account") or 0)
            pid = str(payload.get("proxyId") or "")
            if not idx:
                return self.send_json(400, {"error": "缺少 account"})
            env_only = _env_only_error(idx)
            if env_only:
                return self.send_json(409, {"ok": False, **env_only})
            if not any(a["index"] == idx for a in file_accounts()):
                return self.send_json(404, {"error": f"账号 {idx} 不存在"})
            if run_state() == "running":
                return self.send_json(409, {"error": "任务正在运行，先停止再改代理"})
            if pid and pid != "none":
                tgt = next((x for x in proxies_all() if x["id"] == pid), None)
                if not tgt:
                    return self.send_json(404, {"error": "代理不存在"})
                set_account_proxy(idx, tgt)
                bound = _proxy_public(tgt)
            else:
                set_account_proxy(idx, None)
                bound = None
            return self.send_json(200, {"ok": True, "account": idx, "proxy": bound, "rebuild": run_rebuild()})

        if p == "/panel/rewards/claim":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                payload = {}
            idx = int(payload.get("account") or 1)
            email = account_email(idx)
            if not email:
                return self.send_json(404, {"error": f"账号 {idx} 不存在"})
            d = rewards_run(email, claim=True)
            return self.send_json(200, {"email": email, "data": d,
                                        "synced": bool(d.get("ok") and isinstance(d.get("todayPoints"), int))})

        if p == "/panel/rewards/config":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            cfg = rewards_conf()
            if "autoClaim" in payload:
                cfg["autoClaim"] = bool(payload.get("autoClaim"))
            if str(payload.get("cron") or "").strip():
                if len(str(payload["cron"]).split()) != 5:
                    return self.send_json(400, {"error": "cron 需要 5 段，例如 10 9 * * *"})
                cfg["cron"] = str(payload["cron"]).strip()
            save_json(os.path.join(BASE, "rewards.json"), cfg)
            return self.send_json(200, cfg)

        if p == "/panel/notify/test":
            import notify as notifymod
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            cid = payload.get("id")
            results = notifymod.broadcast("🔔 微软积分 · 测试推送", "这是一条来自控制台的测试推送。\n如果收到说明渠道配置可用。",
                                          only=[cid] if cid else None)
            if not results:
                return self.send_json(400, {"error": "没有启用的渠道"})
            return self.send_json(200, {"results": results})

        if p == "/panel/accounts":
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            if run_state() == "running":
                return self.send_json(409, {"error": "任务正在运行，先停止再加账号"})
            res = add_account(payload)
            if res.get("error"):
                return self.send_json(400, res)
            res["rebuild"] = run_rebuild()
            return self.send_json(200, res)

        if p.startswith("/api/"):
            target = p[4:] or "/"
            if proxy_blocked(target):
                return self.send_json(403, {"error": "面板不代理 /config（含账号密码）"})
            try:
                payload = json.loads(body) if body else {}
            except Exception:
                payload = {}
            code, resp = api_call("POST", target, payload, timeout=120)
            self.send_response(proxy_status(code))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
            return

        return self.send_json(404, {"error": "not found"})

    def do_PUT(self):
        self._write("PUT")

    def do_PATCH(self):
        self._write("PATCH")

    def do_DELETE(self):
        self._write("DELETE")

    def _write(self, method):
        u = urlparse(self.path)
        p = u.path
        body = self.read_body()

        if not self.authed():
            return self.send_json(401, {"error": "unauthorized"})

        if p == "/panel/schedule" and method == "PUT":
            try:
                data = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            cron = str(data.get("cron", "")).strip()
            if cron and len(cron.split()) != 5:
                return self.send_json(400, {"error": "cron 需要 5 段，例如 0 7 * * *"})
            cfg = load_json(SCHED, {})
            cfg["enabled"] = bool(data.get("enabled"))
            cfg["cron"] = cron or "0 7 * * *"
            if isinstance(data.get("accounts"), dict):
                clean = {}
                for k, v in data["accounts"].items():
                    if not isinstance(v, dict):
                        continue
                    c = str(v.get("cron") or "").strip()
                    if c and len(c.split()) != 5:
                        return self.send_json(400, {"error": f"账号 {k} 的 cron 需要 5 段"})
                    clean[str(int(k))] = {"enabled": bool(v.get("enabled")), "cron": c}
                cfg["accounts"] = clean
            save_json(SCHED, cfg)
            # 全局计划写进脚本容器：PUT /schedule → 脚本落盘 config/schedule.json 并立即重载 cron，
            # 不重启容器、不中断运行（账号级计划存在面板这边，由 account_sched_loop 执行）。
            applied = apply_cron_remote(cfg["cron"], cfg["enabled"])
            if not applied.get("ok"):
                return self.send_json(200, {
                    "error": f"全局计划未生效：{applied.get('err')}（账号级计划已保存）",
                    "schedule": cfg})
            return self.send_json(200, {"ok": True, "schedule": cfg, "applied": applied,
                                        "message": "计划已保存并立即生效"})

        if p == "/panel/notify" and method == "PUT":
            import notify as notifymod
            try:
                data = json.loads(body or b"{}")
            except Exception:
                return self.send_json(400, {"error": "bad json"})
            old = notifymod.load()
            old_by_id = {c.get("id"): c for c in old.get("channels", [])}
            channels = []
            for ch in (data.get("channels") or []):
                t = ch.get("type")
                if t not in notifymod.TYPES:
                    return self.send_json(400, {"error": f"未知渠道类型 {t}"})
                conf = ch.get("config") or {}
                # ****** 表示沿用旧值
                prev_conf = (old_by_id.get(ch.get("id")) or {}).get("config") or {}
                for k, v in list(conf.items()):
                    if v == "******":
                        conf[k] = prev_conf.get(k, "")
                for f in notifymod.TYPES[t]["fields"]:
                    if f[2] and not str(conf.get(f[0], "")).strip():
                        return self.send_json(400, {"error": f"{notifymod.TYPES[t]['label']} 缺少 {f[1]}"})
                channels.append({"id": ch.get("id") or str(int(time.time() * 1000)),
                                 "type": t, "name": ch.get("name") or notifymod.TYPES[t]["label"],
                                 "enabled": bool(ch.get("enabled", True)), "config": conf})
            notifymod.save({"events": data.get("events") or old.get("events"), "channels": channels})
            return self.send_json(200, {"ok": True, "count": len(channels)})

        if p == "/panel/accounts" and method == "DELETE":
            qs = parse_qs(u.query)
            try:
                idx = int((qs.get("index") or ["0"])[0])
            except Exception:
                return self.send_json(400, {"error": "index 参数错误"})
            if run_state() == "running":
                return self.send_json(409, {"error": "任务正在运行，先停止再删账号"})
            res = remove_account(idx)
            if res.get("error"):
                return self.send_json(409 if res.get("code") == "ENV_DEFINED" else 400, res)
            res["rebuild"] = run_rebuild()
            return self.send_json(200, res)

        if method == "DELETE" and p.startswith("/api/sessions/"):
            # 前端 URL 可能带 ?platform=xxx；控制 API 没有按平台删除的接口，这里丢掉该参数并统一走整号删除。
            email = unquote(p[len("/api/sessions/"):]).strip()
            if not email:
                return self.send_json(400, {"error": "缺少邮箱"})
            code, resp = api_call("DELETE", "/sessions/" + quote(email, safe=""), None, timeout=30)
            try:
                data = json.loads(resp) if resp else {}
            except Exception:
                data = {"raw": resp.decode("utf-8", "replace") if isinstance(resp, bytes) else str(resp)}
            if code < 400 and isinstance(data, dict):
                data["note"] = "按账号整删：该号的桌面与移动会话都已清除"
            out = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        if p.startswith("/api/"):
            target = p[4:] + (("?" + u.query) if u.query else "")
            if proxy_blocked(target):
                return self.send_json(403, {"error": "面板不代理 /config（含账号密码）"})
            payload = None
            if body:
                try:
                    payload = json.loads(body)
                except Exception:
                    payload = {}
            code, resp = api_call(method, target, payload, timeout=120)
            self.send_response(proxy_status(code))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
            return

        return self.send_json(404, {"error": "not found"})


def _rotate_runlog(max_bytes=20 * 1024 * 1024, keep_lines=50000):
    """runlog.jsonl 无上限增长会拖慢统计解析，超阈值时只保留最近 keep_lines 行。"""
    try:
        if not os.path.exists(RUNLOG) or os.path.getsize(RUNLOG) < max_bytes:
            return
        with open(RUNLOG, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        with open(RUNLOG, "w", encoding="utf-8") as f:
            f.writelines(lines[-keep_lines:])
        log(f"[collector] runlog 已裁剪：{len(lines)} → {min(len(lines), keep_lines)} 行")
    except Exception as e:
        log("[collector] runlog 裁剪失败", e)


def main():
    _rotate_runlog()
    if not os.path.exists(SCHED):
        save_json(SCHED, {"enabled": True, "cron": "0 7 * * *"})
    threading.Thread(target=account_sched_loop, daemon=True).start()
    threading.Thread(target=rewards_loop, daemon=True).start()
    threading.Thread(target=runs_loop, daemon=True).start()
    threading.Thread(target=collector_loop, daemon=True).start()
    threading.Thread(target=notify_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    srv.timeout = 30          # 慢连接（slowloris）超时断开
    log(f"面板已启动 http://0.0.0.0:{PORT}  → {API_BASE}")
    _fs = accounts_file_state()
    log(f"账号文件：{_fs['path']}" + ("（可在网页里增删账号）" if _fs["ok"] else f" —— 不可用：{_fs.get('error')}"))
    srv.serve_forever()


if __name__ == "__main__":
    main()
