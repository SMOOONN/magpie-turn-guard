import errno
import os
import subprocess
import sys
import json
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


runner = runpy.run_path(str(Path(__file__).with_name("pirten-auto.py")))


def setUpModule():
    runner["use_utf8_stdio"]()


class DesktopTests(unittest.TestCase):
    def test_handoff_effort_is_per_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            path = project / "rollout.jsonl"
            for level in ("persistent", "medium", None, "unknown"):
                records = []

                def add(kind, **payload):
                    records.append(json.dumps(dict(type=kind, payload=payload,
                                                   timestamp=f"1970-01-01T00:00:0{len(records)}Z")))

                add("session_meta", cwd=directory, source="vscode", model_provider="magpie")
                add("event_msg", type="task_started", turn_id="old")
                add("turn_context", cwd=directory, model="pirten/model", effort="ultra", turn_id="old")
                add("event_msg", type="turn_aborted", turn_id="old")
                add("event_msg", type="task_started", turn_id="new")
                add("turn_context", cwd=directory, model="pirten/model", effort=level, turn_id="new")
                add("event_msg", type="task_complete", turn_id="new",
                    last_agent_message="已到交接点，请新开会话，阅读 HANDOFF.md 继续执行")
                path.write_text("\n".join(records) + "\n")
                result = runner["completed_session"](path, project, 5.5)
                self.assertEqual(result, ("magpie", "pirten/model", None if level == "unknown" else level))

    def test_open_same_thread_once_without_resubmitting(self):
        thread_id = "12345678-1234-1234-1234-123456789abc"
        for show, failure in ((False, None), (True, None), (True, OSError())):
            with patch("subprocess.Popen") as spawn, patch("subprocess.run", side_effect=failure) as opener:
                process = spawn.return_value.__enter__.return_value
                process.wait.return_value = 0
                process.stdout = [json.dumps({"type": kind, "thread_id": thread_id}) for kind in
                                  ("thread.started", "turn.started", "item.started", "turn.completed")]
                runner["launch"]("codex", "/tmp/demo", "magpie", "pirten/model", "persistent", managed=True, show=show)
                command = spawn.call_args.args[0]
                self.assertEqual(command[command.index("--effort") + 1], "persistent")
                spawn.assert_called_once()
                if show:
                    opener.assert_called_once()
                    self.assertEqual(opener.call_args.args[0][-1], "codex://threads/" + thread_id)
                else:
                    opener.assert_not_called()

    def test_invalid_thread_id_never_opens_url(self):
        with patch("subprocess.run") as opener:
            runner["show_thread"]("new?prompt=unexpected")
            opener.assert_not_called()


class WindowsCompatTests(unittest.TestCase):
    def test_stdin_pipe_detects_host_shutdown(self):
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as reader, patch("sys.stdin", reader):
            with os.fdopen(write_fd, "wb"):
                disconnected = runner["watch_stdin"]()
                self.assertFalse(disconnected(0))
            self.assertTrue(disconnected(5))
            self.assertTrue(disconnected(0))

    def test_invalid_project_exits_with_stdin_open(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(__file__).with_name("pirten-auto.py")
            env = dict(os.environ, CODEX_HOME=directory)
            fake = Path(directory) / ("codex.exe" if os.name == "nt" else "codex")
            fake.touch(mode=0o755)
            env["PATH"] = directory
            with subprocess.Popen([sys.executable, "-I", "-u", str(script), "--managed", directory],
                                  env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as proc:
                try:
                    self.assertEqual(proc.wait(timeout=10), 1)
                    self.assertIn("Git 项目", proc.stdout.read().decode("utf-8"))
                    self.assertNotIn(b"Fatal Python error", proc.stderr.read())
                finally:
                    if proc.poll() is None:
                        proc.kill()

    def test_lock_contention_and_release(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lock"
            with path.open("a+") as second:
                with path.open("a+") as first:
                    runner["lock_file"](first)
                    with self.assertRaises(BlockingIOError):
                        runner["lock_file"](second)
                runner["lock_file"](second)

    def test_io_error_is_not_lock_contention(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / "sessions").mkdir()
            error = OSError(errno.EIO, "disk error")
            with patch.dict(runner["watch"].__globals__, lock_file=Mock(side_effect=error)):
                with self.assertRaises(OSError) as raised:
                    runner["watch"](project, project, "codex")
                self.assertEqual(raised.exception.errno, errno.EIO)

    def test_launch_decodes_child_stdout_as_utf8(self):
        with patch("subprocess.Popen") as spawn:
            process = spawn.return_value.__enter__.return_value
            process.wait.return_value = 0
            process.stdout = [json.dumps({"type": "turn.completed"})]
            runner["launch"]("codex", "/tmp/demo", "magpie", "pirten/model", managed=True)
            self.assertEqual(spawn.call_args.kwargs.get("encoding"), "utf-8")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.project = Path(folder.name)
        self.path = self.project / 'state.json'
        self.lock = self.project / 'lock'
        self.lock.touch()
        self.target = self.project / 'HANDOFF.md'
        self.target.write_text('目标 已完成 验证 下一步 约束', encoding='utf-8')
        self.current = runner['handoff'](self.target)
        self.digest = self.current[1]

    def history(self):
        with self.lock.open() as lock:
            return runner['load_history'](self.path, lock)

    def resume(self, wait=lambda seconds: False):
        runner['resume_once'](self.path, self.history(), self.current, self.project, 'codex',
                              ('pirten', 'model', None), True, False, False, wait)

    def test_start_failure_retries_once_and_records_success(self):
        with patch('subprocess.Popen') as spawn:
            child = spawn.return_value
            proc = child.__enter__.return_value
            proc.stdout = [json.dumps({'type': 'turn.completed'})]
            proc.wait.return_value = 0
            spawn.side_effect = [OSError(), child]
            self.resume()
            self.resume()
            self.assertEqual(spawn.call_count, 2)
            self.assertEqual(self.history()[self.digest], 'completed')

    def test_bounded_retry_and_changed_file(self):
        with patch('subprocess.Popen', side_effect=OSError()) as spawn:
            self.resume()
            self.assertEqual(spawn.call_count, 2)
            self.assertEqual(self.history()[self.digest], 'failed')
            self.resume(lambda seconds: self.target.unlink())
            self.assertEqual(spawn.call_count, 3)

    def test_no_replay_after_uncertain_execution_or_old_digest(self):
        with patch('subprocess.Popen') as spawn:
            self.lock.write_text(self.digest)
            self.resume()
            spawn.assert_not_called()
            self.lock.write_text('')
            proc = spawn.return_value.__enter__.return_value
            proc.stdout = [json.dumps({'type': 'thread.started', 'thread_id': 'demo'})]
            proc.wait.return_value = 1
            self.resume()
            self.resume()
            self.assertEqual(self.history()[self.digest], 'uncertain')
            spawn.assert_called_once()

    def test_atomic_failure_preserves_last_record(self):
        history = {}
        runner['record_status'](self.path, history, self.digest, 'starting')
        with patch('os.replace', side_effect=OSError()), self.assertRaises(OSError):
            runner['record_status'](self.path, history, self.digest, 'completed')
        self.assertEqual(history, self.history())
        self.assertEqual(history[self.digest], 'starting')
        with patch('subprocess.Popen') as spawn:
            self.resume()
            spawn.assert_not_called()
        self.assertEqual(set(self.project.iterdir()), {self.path, self.lock, self.target})

    def test_corrupt_record_is_not_overwritten(self):
        for data in ('{', '[]', '{"bad": "completed"}'):
            self.path.write_text(data)
            with self.assertRaises(ValueError):
                self.resume()
            self.assertEqual(self.path.read_text(), data)
class LimitRecoveryTests(unittest.TestCase):
    def setUp(self):
        import time
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / 'project'
        self.project.mkdir()
        (self.project / ".git").mkdir()
        self.sessions = self.root / 'sessions/2026/12/30'
        self.sessions.mkdir(parents=True)
        self.file = self.sessions / 'rollout-current.jsonl'
        self.now = time.time()
        self.records = []
        self.add('session_meta', cwd=str(self.project), source='vscode', model_provider='magpie', id='primary')
        self.add('event_msg', type='task_started', turn_id='a')
        self.add('turn_context', model='pirten/demo', cwd=str(self.project), turn_id='a', effort='high')
        self.add('response_item', type='message', role='user', content='继续验证手机页面')
        self.add('response_item', type='custom_tool_call', call_id='tool')
        self.add('response_item', type='custom_tool_call_output', call_id='tool', output='ignored output')
        for _ in range(100):
            self.add('event_msg', type='token_count')
        self.add('event_msg', type='task_complete', turn_id='a', error={
            'message': 'Pirten 开发者计划: 本会话累计调用已达 100 次上限，HTTP 400, invalid_request_error'})

    def add(self, category, **payload):
        from datetime import datetime, timezone
        stamp = datetime.fromtimestamp(self.now - 10, timezone.utc).isoformat()
        self.records.append({'type': category, 'timestamp': stamp, 'payload': payload})

    def save(self, path=None):
        (path or self.file).write_text(''.join(json.dumps(r) + '\n' for r in self.records), encoding='utf-8')

    def read(self):
        self.save()
        session = runner['Session'](self.file, self.project)
        session.read()
        return session

    def test_usage_rebuild_partial_write_and_preemptive_notification(self):
        end = self.records.pop()
        session = self.read()
        with patch.dict(runner['progress'].__globals__, notify=Mock()) as scope:
            runner['progress'](session)
            runner['progress'](session)
            scope['notify'].assert_called_once_with(3)
        with self.file.open('ab') as stream:
            stream.write(json.dumps(end).encode())
        session.read()
        self.assertFalse(session.complete)
        with self.file.open('ab') as stream:
            stream.write(b'\n')
        session.read()
        self.assertEqual(session.calls, 100)
        self.assertTrue(session.limited)
        self.records.append(end)
        self.assertEqual(self.read().calls, 100)

    def test_stop_sensitive_missing_output_and_unrelated_errors(self):
        for text in ('停止当前操作', '密码需要确认', 'https://example.org'):
            self.records[3]['payload']['content'] = text
            self.assertIsNone(self.read().recovery()[1])
        self.records[3]['payload']['content'] = '验证页面'
        self.records.pop(5)
        self.assertEqual(self.read().recovery(), (10, None))
        self.records[-1]['payload']['error']['message'] = '429 retry later'
        self.assertFalse(self.read().limited)

    def test_stale_file_never_overwritten_and_launch_once(self):
        stale = self.project / 'HANDOFF.md'
        stale.write_text('目标 已完成 验证 下一步 约束', encoding='utf-8')
        self.save()
        sleeps = Mock(side_effect=[False, False, False, True])
        launch = Mock()
        with patch.dict(runner['watch'].__globals__, launch=launch), patch('time.sleep', sleeps), patch('time.time', side_effect=[self.now - 20] + [self.now] * 20):
            runner['watch'](self.project, self.root, 'mock')
        launch.assert_called_once()
        prompt = launch.call_args.kwargs['recovery']
        self.assertIn('继续验证手机页面', prompt)
        self.assertNotIn('ignored output', prompt)
        self.assertEqual(stale.read_text(encoding='utf-8'), '目标 已完成 验证 下一步 约束')
        with patch.dict(runner['watch'].__globals__, launch=launch), patch('time.sleep', side_effect=[False, True]):
            runner['watch'](self.project, self.root, 'mock')
        launch.assert_called_once()

    def test_consecutive_limits_preserve_original_task_without_nesting(self):
        original = self.read().recovery()[1]
        self.records[0]['payload']['source'] = 'exec'
        self.records[3]['payload']['content'] = original
        child = self.read()
        self.assertEqual(child.recovery(), (9, original))
        child.calls = 0
        self.assertEqual(child.recovery(), (11, None))
        self.records[3]['payload']['content'] += ' tampered'
        self.assertIsNone(self.read().recovery()[1])

    def test_trusted_handoff_can_continue_after_limit(self):
        self.records[3]['payload']['content'] = runner['PROMPT']
        child = self.read()
        current = (child.started - 1, 'abc')
        self.assertEqual(child.recovery(current, {'abc': 'completed'}), (9, runner['PROMPT']))
        self.assertIsNone(child.recovery(current, {})[1])
        self.assertIsNone(child.recovery((child.started + 1, 'abc'), {'abc': 'completed'})[1])

    def test_newer_session_blocks_auto_start(self):
        self.save()
        self.records = self.records[:4]
        self.records[0]['payload']['id'] = 'other'
        self.save(self.sessions / 'rollout-other.jsonl')
        with patch.dict(runner['watch'].__globals__, launch=Mock()) as scope, patch('time.sleep', side_effect=[False, True]), \
                patch('time.time', side_effect=[self.now - 20] + [self.now] * 20):
            with self.assertRaises(SystemExit):
                runner['watch'](self.project, self.root, 'mock')
            scope['launch'].assert_not_called()
