import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from urllib.parse import quote, urlencode

if sys.platform == "win32":
    import msvcrt
    import threading
else:
    import fcntl
    import select


PROMPT = "请先阅读项目根目录的 HANDOFF.md，核对当前代码与进度后，直接从「下一步」继续完成剩余任务。仅执行原任务授权范围内的工作，遇到需要用户确认的操作请停下说明。"


def use_utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def timestamp(record):
    return datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).timestamp()


def route(provider, model):
    if not isinstance(model, str) or not re.fullmatch(r"(?:pirten/)?[A-Za-z0-9_.-]+", model):
        return False
    return provider == "pirten" or (provider == "magpie" and model.startswith("pirten/"))


def same_project(cwd, project):
    if not isinstance(cwd, str):
        return False
    if sys.platform == "win32":
        path = Path(cwd)
        return path == project or (path.is_absolute() and path.resolve() == project)
    return cwd == str(project)


# The watcher reads new records only. Keep counters separate from gateway estimates.
LIMIT = re.compile(r"(?:本|当前)?会话累计调用(?:次数)?已(?:达到?|超过)\s*100\s*次(?:上限|限制)|(?:本|当前)会话已达\s*100\s*轮(?:上限|限制)")
PRIVATE = re.compile(r"[\x00-\x08\x0e-\x1f]|\x60\x60\x60|://|@|[/\\](?:Users|home|var|private|tmp)[/\\]|"
                     r"[a-z0-9_=-]{24,}|\d{7,}|密码|口令|密钥|凭据|私钥|保密|身份[证證]|手机号|"
                     r"authorization|bearer|cookie|token|passw|secret|api[ _-]?key|pirten_ref|-----BEGIN", re.I)
STOP_REQUEST = re.compile(r"暂停|停止|取消|先别|等我|不要继续|别继续|仅解释|只解释|先确认|\b(?:stop|cancel|pause|wait)\b", re.I)
TOOL_PAIRS = {name + "_call": name + "_call_output" for name in
              ("function", "custom_tool", "local_shell", "computer", "shell", "apply_patch")}
TOOL_PAIRS["tool_search_call"] = "tool_search_output"


def limit_error(error):
    if not isinstance(error, dict):
        return False
    message = error.get("message")
    return isinstance(message, str) and bool(LIMIT.search(message)) and (
        "Pirten" in message or "invalid_request_error" in message or error.get("code") == "invalid_request_error")


class Session:
    def __init__(self, path, project):
        self.path = path
        self.project = project
        self.offset = 0
        self.identity = None
        self.provider = None
        self.turn = self.model = self.effort = None
        self.started = self.finished = self.observed = 0
        self.calls = self.tokens = self.level = 0
        self.pending = {}
        self.requests = []
        self.inherited = self.from_handoff = False
        self.unsafe = self.mixed = self.limited = self.confirmed = False
        self.active = False
        self.complete = False
        self.session_id = ''

    def read(self):
        self.complete = False
        with self.path.open('rb') as stream:
            stat = os.fstat(stream.fileno())
            if self.identity != stat.st_ino or stat.st_size < self.offset:
                self.__init__(self.path, self.project)
                self.identity = stat.st_ino
            stream.seek(self.offset)
            if not self.offset:
                first = stream.readline()
                if not first.endswith(b'\n'):
                    return
                record = json.loads(first)
                meta = record.get('payload') or {}
                if record.get('type') != 'session_meta' or not same_project(meta.get('cwd'), self.project):
                    return
                self.session_id = meta.get('id') or self.path.name
                if meta.get('source') in ('cli', 'vscode', 'exec', 'appServer') and not meta.get('forked_from_id'):
                    self.provider = meta.get('model_provider')
                self.offset = stream.tell()
            for line in stream:
                if not line.endswith(b'\n'):
                    return
                self.consume(json.loads(line))
                self.offset += len(line)
            self.mtime = stat.st_mtime_ns
            self.complete = True

    def consume(self, record):
        data = record.get('payload') or {}
        kind = data.get('type')
        category = record.get('type')
        if category == 'event_msg' and kind == 'task_started':
            self.turn = data.get('turn_id')
            self.started = timestamp(record)
            self.active = bool(self.turn)
            self.finished = 0
            self.model = self.effort = None
            self.limited = self.confirmed = False
            self.failed = self.stopped = False
            self.limit_event = False
            self.unsafe = self.unsafe or bool(self.pending)
            self.request_count = len(self.requests)
            return
        if not self.active:
            if category == 'event_msg' and kind == 'turn_aborted':
                self.limited = self.confirmed = False
            return
        if category == 'turn_context':
            if self.turn != data.get('turn_id'):
                return
            if (not same_project(data.get('cwd'), self.project) or not route(self.provider, data.get('model'))
                    or (self.model and self.model != data['model'])):
                self.mixed = True
                self.model = None
                return
            self.model = data['model']
            if data.get('effort') in ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'persistent'):
                self.effort = data['effort']
        elif category == 'response_item':
            if kind == 'message' and data.get('role') == 'user' and self.provider in ('pirten', 'magpie'):
                self.user_message(data.get('content'))
            elif data.get('execution') != 'server':
                key = data.get('call_id')
                if kind in TOOL_PAIRS:
                    if not key or key in self.pending:
                        self.unsafe = True
                    self.pending[key] = TOOL_PAIRS[kind]
                elif kind in TOOL_PAIRS.values():
                    if not key or self.pending.pop(key, None) != kind:
                        self.unsafe = True
        elif category == 'event_msg':
            if kind == 'token_count' and self.model:
                usage = (data.get('info') or {}).get('last_token_usage') or {}
                self.calls += 1
                self.tokens = int(usage.get('input_tokens') or 0)
                self.observed = timestamp(record)
            elif kind == 'turn_aborted':
                self.active = False
                self.limited = False
            elif kind == 'error':
                if limit_error(data.get('error')) or limit_error(data):
                    self.limit_event = True
                else:
                    self.failed = True
            elif kind == 'task_complete' and self.turn == data.get('turn_id'):
                self.active = False
                self.finished = timestamp(record)
                message = data.get('last_agent_message') or ''
                self.limited = bool(self.model and (limit_error(data.get('error')) or
                                    (self.limit_event and not data.get('error') and not message)))
                self.confirmed = bool(self.model and not data.get('error') and not self.failed and
                                      all(word in message for word in ('HANDOFF.md', '新开', '交接点', '继续执行')))

    def user_message(self, content):
        if isinstance(content, str):
            content = [{'type': 'input_text', 'text': content}]
        if not isinstance(content, list) or not content:
            self.unsafe = True
            return
        parts = [p.get('text', '').strip() for p in content if p.get('type') == 'input_text']
        if parts and all(p.startswith(('# AGENTS.md instructions', '<environment_context>', '<current_time_reminder>')) for p in parts):
            return
        text = ' '.join(parts).strip()
        if self.provider and not self.requests and len(parts) == len(content) == 1:
            if text == PROMPT:
                self.from_handoff = True
                return
            match = re.match(r'原会话因 Pirten 累计调用到限而中断。本地记录 (\d{1,6}) 次', text)
            if match and len(text) <= 6000:
                try:
                    tasks = json.loads(text.partition('\n')[2])
                except (ValueError, RecursionError):
                    tasks = None
                if (isinstance(tasks, list) and 0 < len(tasks) <= 32 and all(isinstance(t, str) for t in tasks)
                        and text == recovery_prompt(int(match[1]), tasks)):
                    self.inherited = True
                    for task in tasks:
                        self.add_request(task)
                    return
        if len(parts) != len(content):
            self.unsafe = True
            return
        self.add_request(text)

    def add_request(self, text):
        # Never trim away a qualification, include tool text or relay a mixed-media request.
        if (not text or len(text) > 400 or PRIVATE.search(text)
                or text.startswith(('<', '#', '原会话因 Pirten', '请先阅读项目根目录的 HANDOFF.md'))):
            self.unsafe = True
            return
        if STOP_REQUEST.search(text):
            self.stopped = True
        if len(self.requests) >= 32:
            self.unsafe = True
            return
        self.requests.append(text)

    def candidate(self, modified):
        if self.complete and self.confirmed and not self.pending and self.started <= modified <= self.finished:
            return self.provider, self.model, self.effort

    def recovery(self, current=None, history=None):
        if self.pending:
            return 10, None
        if (not self.limited or self.failed or self.stopped or self.unsafe or self.mixed or not self.complete
                or not self.model or ((self.inherited or self.from_handoff) and not self.calls)):
            return 11, None
        if self.from_handoff and not self.requests and current and current[0] <= self.started:
            if history and history.get(current[1]) in ('completed', 'uncertain', 'starting'):
                return 9, PROMPT
        if (not self.requests or len(self.requests) == self.request_count or sum(map(len, self.requests)) > 900):
            return 11, None
        return 9, recovery_prompt(self.calls, self.requests)


def recovery_prompt(calls, requests):
    return (f'原会话因 Pirten 累计调用到限而中断。本地记录 {calls} 次用量事件，未发现待返回工具。以下是同项目用户任务记录，按顺序核对目标与授权，'
                   '以最后的纠偏为准。旧 HANDOFF.md 可能过期。先检查当前 Git 状态、已有结果和正在运行的操作。'
                   '仅继续可核实、已授权且未完成的步骤，禁止重放已执行的工具、提交、发布或付款；'
                   '目标、进度或授权不清楚时先请用户确认。\n' + json.dumps(requests, ensure_ascii=False))


def completed_session(path, project, modified):
    session = Session(path, project)
    session.read()
    return session.candidate(modified)


def changed_sessions(root, project, cache, since):
    found = []
    for cached in list(cache):
        if cache[cached][0][2] < since * 1e9:
            del cache[cached]
    for path in root.glob('*/*/*/rollout-*.jsonl'):
        try:
            stat = path.stat()
            if stat.st_mtime < since or path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
                continue
            key = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
            old, session = cache.get(path, (None, None))
            if old != key:
                if not session or old[1] >= stat.st_size:
                    session = Session(path, project)
                session.read()
                cache[path] = (key, session)
            if session.session_id:
                found.append(session)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            cache.pop(path, None)
    return found


def notify(level):
    text = {1: '请整理任务进度，准备交接。', 2: '已到交接点，请现在保存 HANDOFF.md。',
            3: '接近调用上限，请立即保存进度并交接。'}[level]
    print('Pirten 提醒：' + text, flush=True)
    if sys.platform == 'darwin':
        try:
            subprocess.run(['/usr/bin/osascript', '-e', 'display notification "' + text + '" with title "百轮守护"'],
                           timeout=3, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass


def progress(session):
    level = sum(session.calls >= calls or session.tokens >= tokens for calls, tokens in
                ((70, 160000), (78, 180000), (90, 220000)))
    if session.active and level > session.level:
        notify(level)
    session.level = max(level, session.level)
    print('PIRTEN_COUNT', int(session.observed * 1000), session.calls, session.tokens, len(session.pending), flush=True)


def recovery_id(session):
    identity = json.dumps(['limit', session.session_id, session.turn])
    return hashlib.sha256(identity.encode()).hexdigest()


def unchanged(session):
    try:
        stat = session.path.stat()
        return (not session.path.is_symlink() and stat.st_ino == session.identity
                and stat.st_size == session.offset and stat.st_mtime_ns == session.mtime)
    except OSError:
        return False


def handoff(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 131072:
        return None
    content = path.read_bytes()
    text = content.decode("utf-8")
    if not all(word in text for word in ("目标", "已完成", "验证", "下一步", "约束")):
        return None
    return path.stat().st_mtime, hashlib.sha256(content).hexdigest()


def open_desktop(project, model):
    prompt = f"本次交接使用 Pirten 的 {model}。请先核对当前项目。" + PROMPT
    query = urlencode({"path": str(project), "prompt": prompt}, quote_via=quote)
    subprocess.run(["/usr/bin/open", "-b", "com.openai.codex", "codex://threads/new?" + query],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=10, check=True)
    print("已请求打开 Codex 桌面新对话，请核对项目和 Pirten 模型后发送。", flush=True)


def show_thread(thread_id):
    if not isinstance(thread_id, str) or not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", thread_id):
        print("会话 ID 无效，未打开桌面。请勿重复发送。", flush=True)
        return
    try:
        subprocess.run(["/usr/bin/open", "-b", "com.openai.codex", "codex://threads/" + thread_id],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=10, check=True)
    except (OSError, subprocess.SubprocessError):
        print("桌面打开失败，CLI 仍在运行，请勿重复发送。", flush=True)


class SessionLimit(Exception):
    """CLI reached its session cap. The watcher will validate the corresponding rollout."""


class LaunchFailed(OSError):
    """Popen failed before the CLI could accept a task."""


def launch(binary, project, provider, model, effort=None, managed=False, show=False, recovery=None):
    command = [binary, "exec", "--cd", str(project), "--sandbox", "workspace-write",
               "--approvals-reviewer", "user", "-c", 'model_provider="' + provider + '"',
               "--model", model, "--json"]
    if effort:
        command.extend(["--effort", effort])
    command.append('-' if recovery else PROMPT)
    print("已确认 Pirten 交接，正在创建新的 Codex CLI 会话。", flush=True)
    try:
        child = subprocess.Popen(command, stdin=subprocess.PIPE if recovery else subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, text=True,
                                 encoding="utf-8", errors="replace",
                                 stderr=subprocess.DEVNULL if managed else None)
    except OSError as exc:
        raise LaunchFailed("Codex 进程未能启动。") from exc
    with child as process:
        if recovery:
            with process.stdin:
                process.stdin.write(recovery + "\n")
        completed = False
        limited = False
        thread_id = None
        for line in process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "thread.started" and not thread_id:
                thread_id = event.get("thread_id")
                print("新会话", thread_id, flush=True)
            elif show and thread_id and event.get("type") in ("turn.started", "item.started", "item.completed", "turn.completed"):
                show = False
                show_thread(thread_id)
            elif event.get("type") == "item.completed":
                item = event.get("item", {})
                if not managed and item.get("type") == "agent_message":
                    print(item.get("text", ""), flush=True)
            if event.get("type") in ("turn.failed", "error"):
                limited = limited or limit_error(event.get("error")) or limit_error(event)
            if event.get("type") == "turn.completed":
                completed = True
        code = process.wait()
        if limited and not completed:
            raise SessionLimit()
        if code or not completed:
            raise SystemExit("续跑未正常结束，请检查 Codex 输出和项目状态。为避免重复执行，已停止监听。")


def watch_stdin():
    fd = sys.stdin.fileno()
    if sys.platform != "win32":
        return lambda timeout: bool(select.select([fd], [], [], timeout)[0])

    closed = threading.Event()

    def probe():
        # The host only closes this pipe. Avoid holding a buffered reader lock at shutdown.
        try:
            os.read(fd, 1)
        except OSError:
            pass
        finally:
            closed.set()

    threading.Thread(target=probe, daemon=True).start()
    return closed.wait


def lock_file(stream):
    if sys.platform == "win32":
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            # The Windows CRT reports a conflicting byte-range lock as EACCES.
            if exc.errno != errno.EACCES:
                raise
            raise BlockingIOError(errno.EAGAIN, "project locked") from exc
    else:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def load_history(path, lock):
    # Keep the original lock inode stable and import the pre-1.4.4 digest.
    if path.is_symlink():
        raise ValueError("invalid state path")
    if not path.exists():
        lock.seek(0)
        digest = lock.read(65).strip()
        history = {digest: "completed"} if digest else {}
    else:
        if path.stat().st_size > 16384:
            raise ValueError("oversized state")
        history = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(history, dict) or len(history) > 128:
        raise ValueError("invalid state")
    for digest, status in history.items():
        if not re.fullmatch(r"[a-f0-9]{64}", digest) or status not in (
                "starting", "failed", "uncertain", "completed", "draft"):
            raise ValueError("invalid state entry")
    return history


def record_status(path, history, digest, status):
    updated = history.copy()
    updated.pop(digest, None)
    updated[digest] = status
    if len(updated) > 128:
        del updated[next(iter(updated))]
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as stream:
            temp = Path(stream.name)
            json.dump(updated, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    history.clear()
    history.update(updated)


def resume_once(path, history, current, project, binary, candidate, managed, desktop, show, disconnected,
                recovery=None, session=None):
    digest = current[1]
    if history.get(digest) not in (None, "failed"):
        return
    for attempt in range(2):
        record_status(path, history, digest, "starting")
        try:
            if desktop:
                open_desktop(project, candidate[1])
            else:
                launch(binary, project, *candidate, managed=managed, show=show, recovery=recovery)
        except SessionLimit:
            record_status(path, history, digest, "completed")
            print("续接会话到限，正在自动核对下一次交接。", flush=True)
            return
        except LaunchFailed:
            record_status(path, history, digest, "failed")
            if attempt:
                print("Codex 启动失败，请检查安装和权限后手动续接。", flush=True)
                if not managed:
                    raise SystemExit(1)
                return
            print("Codex 进程未启动，2 秒后重试一次。", flush=True)
            if disconnected(2):
                return
            if session is not None:
                if not unchanged(session):
                    return
            elif handoff(project / "HANDOFF.md") != current:
                return
            continue
        except (SystemExit, OSError, subprocess.SubprocessError):
            record_status(path, history, digest, "uncertain")
            print("交接结果待核对，请检查 Codex 会话，避免重复执行。", flush=True)
            if not managed:
                raise SystemExit(1)
            return
        record_status(path, history, digest, "draft" if desktop else "completed")
        if managed and not desktop:
            print("续跑结束，继续等待新交接。", flush=True)
        return


def watch(project, home, binary, managed=False, desktop=False, show=False):
    disconnected = watch_stdin() if managed else time.sleep
    sessions = home / "sessions"
    if not managed and not sessions.is_dir():
        raise SystemExit("找不到本地 Codex 会话目录。")
    state = home / "magpie-turn-guard"
    state.mkdir(mode=0o700, exist_ok=True)
    key = hashlib.sha256(os.fsencode(project)).hexdigest()
    with (state / key).open("a+") as lock:
        while True:
            try:
                lock_file(lock)
                break
            except BlockingIOError:
                if not managed:
                    raise SystemExit("此项目已有交接监听或续跑任务。")
                if disconnected(1):
                    return
        state_path = state / (key + ".json")
        try:
            history = load_history(state_path, lock)
        except (ValueError, OSError):
            print("交接记录损坏或无法读取，请人工核对后恢复记录。", flush=True)
            raise SystemExit(1)
        if any(status in ("starting", "uncertain") for status in history.values()):
            print("存在结果待核对的交接，请在 Codex 检查历史会话。", flush=True)
        if managed:
            if disconnected(0):
                return
            if project == project.parent or not (project / '.git').exists():
                print('请选择已信任的 Git 项目根目录')
                sys.exit(1)
            bash = shutil.which('bash')
            if bash:
                env = {**os.environ, "MAGPIE_PIRTEN_PROJECT_ONLY": "1",
                       "MAGPIE_PIRTEN_PYTHON": Path(sys.executable).as_posix(), "PYTHONIOENCODING": "utf-8"}
                script = Path(__file__).with_name("ctl.sh").as_posix()
                try:
                    subprocess.run([bash, script, "pirten-handoff", "--project", str(project)],
                                   env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=True)
                except (OSError, subprocess.CalledProcessError):
                    print("项目交接规则配置失败，请检查 Bash、Python 和项目写入权限。", flush=True)
                    sys.exit(1)
            else:
                print('未找到 bash，跳过写入项目交接规则；请手动为项目配置 Pirten 交接规则。', flush=True)
        target = project / 'HANDOFF.md'
        since = time.time()
        try:
            previous = handoff(target)
        except (OSError, UnicodeError):
            previous = None
        cache = {}
        reported = None
        print('已开始监听 Pirten 交接。' if managed else '等待本项目下一次 Pirten 交接，Ctrl+C 取消。', flush=True)
        while not disconnected(2):
            # Reconstruct recent sessions on reload, but never start work from old errors.
            recent = changed_sessions(sessions, project, cache, max(since - 3600, time.time() - 3600))
            relevant = [s for s in recent if s.complete and s.model and s.observed]
            if relevant:
                latest = max(relevant, key=lambda s: s.observed)
                snapshot = (latest.observed, latest.calls, len(latest.pending))
                if snapshot != reported:
                    progress(latest)
                    reported = snapshot
            try:
                current = handoff(target)
            except (OSError, UnicodeError):
                current = None
            fresh = current and current[0] >= since and (not previous or previous[1] != current[1])
            candidates = [s for s in recent if fresh and s.candidate(current[0])]
            limits = [s for s in recent if s.complete and s.limited and s.finished >= since
                      and recovery_id(s) not in history]
            if not candidates and not limits:
                if fresh and time.time() - current[0] > 300:
                    previous = current
                    print('未匹配到有效的 Pirten 完成事件，继续等待下一份交接。', flush=True)
                continue
            if len(candidates) + len(limits) > 1:
                print('PIRTEN_RESULT 12', flush=True)
                for session in limits:
                    record_status(state_path, history, recovery_id(session), 'uncertain')
                if fresh:
                    previous = current
                continue
            if candidates:
                if not unchanged(candidates[0]) or handoff(target) != current or disconnected(0):
                    continue
                previous = current
                resume_once(state_path, history, current, project, binary, candidates[0].candidate(current[0]),
                            managed, desktop, show, disconnected)
            else:
                session = limits[0]
                # Wait for late tool results, an abort, or a manual follow-up before claiming the turn.
                if time.time() - session.finished < 5:
                    continue
                digest = recovery_id(session)
                status, prompt = session.recovery(current, history)
                if any(s is not session and (s.started >= session.started or s.finished >= session.started
                       or (s.active and s.observed >= session.started)) for s in recent):
                    status, prompt = 12, None
                if desktop:
                    status, prompt = 13, None
                if not (project / '.git').exists() or project.resolve() != project:
                    status, prompt = 11, None
                if not prompt:
                    record_status(state_path, history, digest, 'uncertain')
                    print('PIRTEN_RESULT', status, flush=True)
                    if not managed:
                        raise SystemExit('达到调用上限，请核对原任务与项目后手动续接。')
                    continue
                if prompt == PROMPT and handoff(target) != current:
                    continue
                if disconnected(0) or not unchanged(session):
                    continue
                print('PIRTEN_RESULT 9', flush=True)
                candidate = (session.provider, session.model, session.effort)
                resume_once(state_path, history, (session.finished, digest), project, binary, candidate,
                            managed, desktop, show, disconnected, prompt, session)
            if not managed:
                return


if __name__ == "__main__":
    use_utf8_stdio()
    parser = argparse.ArgumentParser(description="一次性监听 Pirten 交接并新建 Codex CLI 会话")
    parser.add_argument("project", nargs="?", default=".")
    parser.add_argument("--prompt-project", action="store_true")
    parser.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--desktop", action="store_true", help="在 macOS 打开 Codex 新对话草稿，确认后发送")
    mode.add_argument("--show-thread", action="store_true", help="自动续跑并在 macOS 打开同一会话")
    args = parser.parse_args()
    directory = input("请输入需要续跑的项目根目录：").strip() if args.prompt_project else args.project
    project = Path(directory).expanduser().resolve()
    if not directory or not project.is_dir():
        parser.error("项目目录无效")
    binary = shutil.which("codex")
    if (args.desktop or args.show_thread) and sys.platform != "darwin":
        print("桌面交接需要 macOS。")
        sys.exit(1)
    if not binary and not args.desktop:
        parser.error("请先安装 Codex CLI 并加入 PATH")
    try:
        watch(project, Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex"), binary, args.managed, args.desktop, args.show_thread)
    except KeyboardInterrupt:
        sys.exit(130)
