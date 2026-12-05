"""面板登录助手：在脚本容器里跑 login-driver.js，把脚本的提问转给面板，把用户的答案送回去。

脚本的登录代码需要终端才会提问，而控制 API 启动脚本时丢掉了 stdin，所以在面板里发起的运行
一遇到验证就会失败。这里不改脚本，而是另起一个进程跑它自己的登录流程（见 login-driver.js），
由驱动把"要人输入"的时刻转成结构化事件。会话由脚本自己的代码写进 sessions.db，下次运行直接复用。

约定：
  - 同一时间只允许一个登录任务；脚本正在运行时不许发起（同一账号会开两个浏览器）。
  - 密码、TOTP 密钥只在脚本容器里读取，不经过面板；用户答案只在内存里转一手，不落盘、不写日志。
  - 脚本端一个文件都不改：驱动是面板自带的，用 docker cp 送到容器 /tmp 再 docker exec 运行。
"""
import json
import os
import shlex
import subprocess
import threading
import time
from collections import deque

PREFIX = "@@PANEL_LOGIN "
TERMINAL = {"success", "failed", "cancelled"}
MAX_LOGS = 300          # 界面上最多保留多少条脚本日志
MAX_RUN = 30 * 60       # 整个登录任务的上限（脚本的提问每次 60 秒、最多 5 次）
CANCEL_GRACE = 8        # 发出取消后等驱动自己退出多久，到点再强杀

_HOST = None
_LOCK = threading.Lock()
_JOB = None             # 最近一次任务（结束后保留，供界面取结果）


def init(host):
    """注入 server 模块（用到它的 sh / docker_ok / run_state / 路径常量 / log）。"""
    global _HOST
    _HOST = host


def ensure(fallback):
    if _HOST is None:
        init(fallback)
    return _HOST


def _h(name, default=None):
    host = _HOST
    if host is None:
        return default
    if isinstance(host, dict):
        return host.get(name, default)
    return getattr(host, name, default)


class LoginJob:
    def __init__(self, jid, index, email, fresh, cmd, cwd=None):
        self.id = jid
        self.index = index
        self.email = email
        self.fresh = fresh
        self.cmd = cmd
        self.cwd = cwd
        self.lock = threading.Lock()
        self.state = "starting"
        self.stage = None            # 当前在登哪个平台
        self.prompt = None          # 等待回答的提问
        self.platforms = []         # 已登完的平台
        self.error = None
        self.warning = None         # 不影响登录成功、但需要提醒用户的事（如奖励页数据没取到）
        self.has_password = None
        self.started_at = time.time()
        self.ended_at = None
        self.logs = deque(maxlen=MAX_LOGS)
        self.tail = deque(maxlen=40)   # 驱动的原始输出（出错时给用户看）
        self.proc = None

    # ---- 状态
    def add_log(self, level, tag, msg, mobile=False):
        self.logs.append({"t": time.strftime("%H:%M:%S"), "level": level,
                          "tag": tag, "msg": str(msg), "mobile": bool(mobile)})

    def finish(self, state, error=None, detail=None):
        with self.lock:
            if self.state in TERMINAL:
                return
            self.state = state
            self.prompt = None
            self.error = error
            self.ended_at = time.time()
            if detail:
                self.tail.extend(detail)

    def snapshot(self):
        with self.lock:
            prompt = None
            if self.prompt and self.state == "need_input":
                prompt = dict(self.prompt)
                prompt["left"] = max(0, int(prompt["deadline"] / 1000 - time.time()))
                prompt.pop("deadline", None)
            return {
                "id": self.id, "index": self.index, "email": self.email, "fresh": self.fresh,
                "state": self.state, "stage": self.stage, "prompt": prompt,
                "platforms": list(self.platforms), "error": self.error, "warning": self.warning,
                "hasPassword": self.has_password,
                "startedAt": self.started_at, "endedAt": self.ended_at,
                "logs": list(self.logs), "tail": list(self.tail)[-15:] if self.state in TERMINAL else [],
            }

    # ---- 事件
    def on_event(self, ev):
        t = ev.get("type")
        if t == "log":
            with self.lock:
                self.add_log(ev.get("level", "info"), ev.get("tag", ""), ev.get("msg", ""), ev.get("mobile"))
        elif t == "stage":
            with self.lock:
                self.stage = ev.get("platform")
                self.add_log("info", "PANEL", f"开始登录：{'移动端' if self.stage == 'mobile' else '桌面端'}")
        elif t == "prompt":
            with self.lock:
                self.state = "need_input"
                self.prompt = {k: ev.get(k) for k in ("kind", "hint", "question", "seconds", "deadline")}
                self.prompt["deadline"] = float(ev.get("deadline") or (time.time() + float(ev.get("seconds") or 60)) * 1000)
        elif t == "prompt_end":
            with self.lock:
                self.prompt = None
                if self.state in ("need_input", "submitting"):
                    self.state = "working"
        elif t == "notice":
            with self.lock:
                self.add_log("warn", "PANEL", ev.get("error") or "驱动提示")
                # 登录收尾时"取奖励上下文"没成功：不影响会话保存，但要在结果里提醒用户
                if ev.get("code") in ("context_warning", "context_unavailable"):
                    self.warning = ev.get("error") or ""
                if self.state == "submitting":
                    self.state = "working"
        elif t == "ready":
            with self.lock:
                self.has_password = bool(ev.get("hasPassword"))
                self.state = "working"
        elif t == "platform_done":
            with self.lock:
                if ev.get("platform") not in self.platforms:
                    self.platforms.append(ev.get("platform"))
                self.add_log("info", "PANEL", f"{'移动端' if ev.get('platform') == 'mobile' else '桌面端'}登录完成，会话已保存")
        elif t == "done":
            ok = bool(ev.get("ok"))
            if ok:
                self.finish("success")
            elif ev.get("cancelled"):
                self.finish("cancelled", ev.get("error") or "已取消")
            else:
                self.finish("failed", ev.get("error") or "登录失败")

    # ---- 输入
    def write(self, obj):
        with self.lock:
            proc = self.proc
        if not proc or proc.poll() is not None:
            raise OSError("登录进程已经结束")
        proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        proc.stdin.flush()

    def reader(self):
        proc = self.proc
        raw_tail = deque(maxlen=40)
        try:
            for line in iter(proc.stdout.readline, b""):
                text = line.decode("utf-8", "replace").strip()
                if not text.startswith(PREFIX):
                    if text:
                        raw_tail.append(text[:300])
                    continue
                try:
                    ev = json.loads(text[len(PREFIX):])
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                self.on_event(ev)
                if ev.get("type") == "done":
                    break
        except Exception:
            pass
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
        # 驱动没发 done 就退出了（崩溃、被杀、镜像里缺依赖…）
        self.finish("failed", "登录进程意外结束" + (f"（退出码 {proc.returncode}）" if proc.returncode else ""),
                    detail=raw_tail)
        # 面板是常驻进程：进程结束后把管道关掉，不然每跑一次登录就漏一组句柄
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass


def _driver_path():
    return _h("LOGIN_DRIVER") or ""


def build_cmd(index, email, fresh):
    """返回 (命令行, cwd)。容器里走 docker cp + docker exec；宿主机模式直接 node 跑。"""
    driver = _driver_path()
    flags = ["--fresh"] if fresh else []
    if _h("IN_CONTAINER"):
        container = _h("SCRIPT_CONTAINER", "microsoft-rewards-script")
        workdir = _h("SCRIPT_WORKDIR", "/usr/src/microsoft-rewards-script")
        rc, out = _h("sh")(f"docker cp {shlex.quote(driver)} {shlex.quote(container)}:/tmp/panel-login.js", timeout=20)
        if rc:
            raise RuntimeError("把登录驱动送进脚本容器失败：" + (out.strip()[-300:] or f"退出码 {rc}"))
        browsers = f"{workdir}/node_modules/patchright-core/.local-browsers"
        return (["docker", "exec", "-i", "-w", workdir, "-e", f"PLAYWRIGHT_BROWSERS_PATH={browsers}",
                 container, "node", "/tmp/panel-login.js", "--root", workdir, "--email", email, *flags], None)
    root = _h("SCRIPT_ROOT")
    if not root:
        raise RuntimeError("宿主机模式需要用环境变量 LOGIN_SCRIPT_ROOT 指到脚本目录")
    return (["node", driver, "--root", root, "--email", email, *flags], root)


def start(index, email, fresh=False):
    if _h("IN_CONTAINER") and not _h("docker_ok", lambda: True)():
        return {"ok": False, "error": "登录助手需要进脚本容器跑浏览器：请给面板容器挂载 /var/run/docker.sock"}
    if not _driver_path() or not os.path.exists(_driver_path()):
        return {"ok": False, "error": "面板缺少 login-driver.js"}
    global _JOB
    with _LOCK:
        if _JOB is not None and _JOB.state not in TERMINAL:
            return {"ok": False, "error": f"已有登录任务在进行（{_JOB.email}），等它结束或先取消"}
        state = _h("run_state", lambda: "unknown")()
        if state not in ("idle", "unknown"):
            return {"ok": False, "error": f"脚本正在运行（{state}），等它结束后再登录，避免同一账号开两个浏览器"}
        try:
            cmd, cwd = build_cmd(index, email, fresh)
        except Exception as e:
            return {"ok": False, "error": str(e)}
        job = LoginJob(f"{int(time.time())}-{index}", index, email, fresh, cmd, cwd)
        # stdin 用管道接收答案；stderr 并入 stdout，驱动把协议行以外的内容留给排错
        popen_kw = dict(cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
        try:
            try:
                job.proc = subprocess.Popen(cmd, **popen_kw)
            except FileNotFoundError:
                # Windows 上 docker 可能是 .bat / .cmd 包装（Docker Desktop、联调用的假 docker），交给 shell 找
                cmd_text = subprocess.list2cmdline(cmd) if os.name == "nt" else shlex.join(cmd)
                job.proc = subprocess.Popen(cmd_text, shell=True, **popen_kw)
        except Exception as e:
            return {"ok": False, "error": f"启动登录驱动失败：{e}"}
        _JOB = job
    threading.Thread(target=job.reader, daemon=True).start()
    threading.Thread(target=_watchdog, args=(job,), daemon=True).start()
    _h("log", lambda *a: None)(f"[login-assist] 开始登录 #{index} {'(强制重登)' if fresh else ''}")
    return {"ok": True, "job": job.snapshot()}


def _watchdog(job):
    """超时兜底：整个任务超过上限还没结束，按取消处理。"""
    deadline = job.started_at + MAX_RUN
    while time.time() < deadline:
        if job.state in TERMINAL:
            return
        time.sleep(2)
    if job.state not in TERMINAL:
        job.add_log("warn", "PANEL", f"登录超过 {MAX_RUN // 60} 分钟仍未结束，已自动取消")
        _send_cancel(job)


def status():
    return {"active": bool(_JOB and _JOB.state not in TERMINAL), "job": _JOB.snapshot() if _JOB else None}


def answer(value):
    job = _JOB
    if job is None or job.state not in ("need_input", "submitting"):
        return {"ok": False, "error": "当前没有等待回答的提问"}
    with job.lock:
        if job.state != "need_input" or not job.prompt:
            return {"ok": False, "error": "答案已提交，请等脚本处理"}
        job.state = "submitting"
    try:
        job.write({"type": "answer", "value": str(value)})
    except Exception as e:
        with job.lock:
            job.state = "need_input"
        return {"ok": False, "error": f"发送失败：{e}"}
    return {"ok": True}


def _send_cancel(job):
    try:
        job.write({"type": "cancel"})
    except Exception:
        pass


def cancel():
    job = _JOB
    if job is None or job.state in TERMINAL:
        return {"ok": True, "job": job.snapshot() if job else None, "note": "没有进行中的登录"}
    _send_cancel(job)
    deadline = time.time() + CANCEL_GRACE
    while time.time() < deadline and job.state not in TERMINAL:
        time.sleep(0.2)
    if job.state not in TERMINAL or (job.proc and job.proc.poll() is None):
        _force_kill(job)
        job.finish("cancelled", "已取消")
    return {"ok": True, "job": job.snapshot()}


def _force_kill(job):
    proc = job.proc
    if not proc:
        return
    try:
        proc.kill()
    except Exception:
        pass
    # 容器模式下杀掉的只是 docker 客户端，容器里的进程要另杀
    if _h("IN_CONTAINER"):
        container = _h("SCRIPT_CONTAINER", "microsoft-rewards-script")
        _h("sh", lambda *a, **k: (1, ""))(
            f"docker exec {shlex.quote(container)} sh -c "
            f"\"for p in /proc/[0-9]*; do grep -q panel-login.js $p/cmdline 2>/dev/null && kill ${{p#/proc/}}; done\"",
            timeout=20)
