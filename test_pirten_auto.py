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


class RateLimitRetryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / 'project'
        self.project.mkdir()
        (self.project / '.git').mkdir()
        self.sessions = self.root / 'sessions/2026/12/30'
        self.sessions.mkdir(parents=True)
        self.state_dir = self.root / 'magpie-turn-guard'
        self.now = 1798625000.0
        self.thread_id = '22222222-2222-4222-8222-222222222222'
        self.thread_id_2 = '33333333-3333-4333-8333-333333333333'
        self.source_file = self.sessions / 'rollout-2026-12-30T17-27-29-11111111-1111-4111-8111-111111111111.jsonl'
        self.write_limit_source()

    def iso(self, ts):
        from datetime import datetime, timezone
        return datetime.fromtimestamp(ts, timezone.utc).isoformat()

    def make_record(self, ts, category, **payload):
        return {'type': category, 'timestamp': self.iso(ts), 'payload': payload}

    def write_jsonl(self, path, records, mtime=None):
        path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in records), encoding='utf-8')
        if mtime is not None:
            os.utime(path, (mtime, mtime))

    def write_limit_source(self):
        records = [
            self.make_record(self.now - 30, 'session_meta', cwd=str(self.project), source='vscode',
                             model_provider='magpie', id='11111111-1111-4111-8111-111111111111'),
            self.make_record(self.now - 30, 'event_msg', type='task_started', turn_id='turn-source'),
            self.make_record(self.now - 29, 'turn_context', model='pirten/demo', cwd=str(self.project),
                             turn_id='turn-source', effort='high'),
            self.make_record(self.now - 29, 'response_item', type='message', role='user', content='继续验证手机页面'),
        ]
        for idx in range(100):
            records.append(self.make_record(self.now - 25 + idx * 0.1, 'event_msg', type='token_count'))
        records.append(self.make_record(self.now - 10, 'event_msg', type='task_complete', turn_id='turn-source', error={
            'message': 'Pirten 开发者计划: 当前会话已达 100 轮上限，请新开会话继续 (HTTP 400, invalid_request_error)',
            'codex_error_info': 'other',
        }))
        self.write_jsonl(self.source_file, records, mtime=self.now - 10)

    def child_path(self, tid=None):
        return self.sessions / f'rollout-2026-12-30T18-00-00-{tid or self.thread_id}.jsonl'

    def state_paths(self):
        import hashlib
        key = hashlib.sha256(os.fsencode(self.project)).hexdigest()
        return self.state_dir / (key + '.json'), self.state_dir / (key + '.retry.json')

    def test_rate_limit_error_classification(self):
        classify = runner['rate_limit_error']
        for positive in (
            {'message': "exceeded retry limit, last status: 429 Too Many Requests. Try again later."},
            {'message': 'other', 'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}}},
            {'message': 'stream disconnected before completion: Concurrency limit exceeded for account, please retry later'},
            {'message': 'Pirten 开发者计划: 你今日的免费额度已用完，北京时间零点恢复'},
            {'message': 'Quota exceeded. Check your plan and billing details.', 'codex_error_info': 'usage_limit_exceeded'},
            {'code': 'rate_limit_exceeded', 'message': 'slow down'},
            {'http_status_code': 429, 'message': 'throttled'},
            {'message': 'rate limit exceeded: Pirten 开发者计划: 你今日的免费额度已用完，北京时间零点恢复 (HTTP 429, rate_limit_error)'},
            {'message': json.dumps({'error': {'type': 'rate_limit_error', 'message': 'Pirten 开发者计划: 你今日的免费额度已用完'}})},
        ):
            self.assertTrue(classify(positive), positive)
        for negative in (
            None,
            {'message': 'Pirten 开发者计划: 本会话累计调用已达 100 次上限 (HTTP 400, invalid_request_error)'},
            {'message': 'unexpected status 401 Unauthorized: invalid api key'},
            {'message': 'unexpected status 403 Forbidden: 百轮守护：发现需核实授权的内容'},
            {'message': 'stream disconnected: insufficient balance (HTTP 403, billing_error)'},
            {'message': 'unexpected status 403 Forbidden: 429 rate_limit_exceeded',
             'codex_error_info': {'http_connection_failed': {'http_status_code': 403}}},
            {'message': 'unexpected status 500 Internal Server Error'},
            {'message': 'response_too_many_failed_attempts without 429'},
            {'message': 'ordinary task failure'},
        ):
            self.assertFalse(classify(negative), negative)
        self.assertTrue(runner['limit_error']({
            'message': json.dumps({'error': {'type': 'invalid_request_error',
                                             'message': 'Pirten 开发者计划: 当前会话已达 100 轮上限'}}),
        }))

    def test_429_backoff_resumes_same_thread_and_survives_restart(self):
        clock = [self.now - 15]
        calls = []
        child_file = self.child_path()
        child_records = []

        def fake_popen(command, **kwargs):
            proc = Mock()
            proc.__enter__ = Mock(return_value=proc)
            proc.__exit__ = Mock(return_value=False)
            written = []
            proc.stdin = Mock()
            proc.stdin.__enter__ = Mock(return_value=proc.stdin)
            proc.stdin.__exit__ = Mock(return_value=False)
            proc.stdin.write.side_effect = written.append
            attempt_no = len(calls) + 1
            calls.append((list(command), written))

            def write_child_turn(ok):
                ts = clock[0]
                if not child_records:
                    child_records.append(self.make_record(ts, 'session_meta', cwd=str(self.project), source='exec',
                                                          model_provider='magpie', id=self.thread_id))
                turn_id = f'turn-{attempt_no}'
                child_records.append(self.make_record(ts, 'event_msg', type='task_started', turn_id=turn_id))
                child_records.append(self.make_record(ts, 'turn_context', model='pirten/demo', cwd=str(self.project),
                                                      turn_id=turn_id, effort='high'))
                prompt_text = ''.join(written).strip() or runner['PROMPT']
                child_records.append(self.make_record(ts, 'response_item', type='message', role='user', content=prompt_text))
                if ok:
                    child_records.append(self.make_record(ts + 1, 'event_msg', type='token_count'))
                    child_records.append(self.make_record(ts + 1, 'event_msg', type='task_complete', turn_id=turn_id,
                                                          last_agent_message='done'))
                else:
                    child_records.append(self.make_record(ts + 1, 'event_msg', type='task_complete', turn_id=turn_id, error={
                        'message': 'exceeded retry limit, last status: 429 Too Many Requests. Try again later.',
                        'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
                    }))
                self.write_jsonl(child_file, child_records, mtime=ts + 1)

            if attempt_no <= 2:
                proc.stdout = [
                    json.dumps({'type': 'thread.started', 'thread_id': self.thread_id}),
                    json.dumps({'type': 'turn.started'}),
                    json.dumps({'type': 'error', 'message': 'exceeded retry limit, last status: 429 Too Many Requests. Try again later.'}),
                    json.dumps({'type': 'turn.failed', 'error': {'message': 'exceeded retry limit, last status: 429 Too Many Requests. Try again later.'}}),
                ]
                proc.wait.side_effect = lambda: (write_child_turn(False), 1)[1]
            else:
                proc.stdout = [
                    json.dumps({'type': 'thread.started', 'thread_id': self.thread_id}),
                    json.dumps({'type': 'turn.started'}),
                    json.dumps({'type': 'turn.completed'}),
                ]
                proc.wait.side_effect = lambda: (write_child_turn(True), 0)[1]
            return proc

        # First watcher run: triggers limit -> attempt 1 hits 429 -> desktop appends metadata -> waits 15s -> attempt 2 hits 429 -> stops.
        step = [0]

        def disconnect_first(timeout):
            if timeout == 0:
                return False
            step[0] += 1
            if step[0] == 1:
                clock[0] = self.now
                return False
            if step[0] == 2:
                # Simulate Codex Desktop appending thread_settings_applied after opening the thread.
                child_records.append(self.make_record(self.now + 1.2, 'event_msg', type='thread_settings_applied',
                                                      thread_id=self.thread_id))
                self.write_jsonl(child_file, child_records, mtime=self.now + 1.2)
                clock[0] = self.now + 10
                return False
            if step[0] == 3:
                clock[0] = self.now + 16
                return False
            return True

        with patch('subprocess.Popen', side_effect=fake_popen), \
                patch.dict(runner['watch'].__globals__, watch_stdin=lambda: disconnect_first,
                           show_thread=Mock()) as scope, \
                patch('shutil.which', return_value=None), \
                patch('time.time', side_effect=lambda: clock[0]):
            runner['watch'](self.project, self.root, 'mock', managed=True, desktop=False, show=True)
            scope['show_thread'].assert_called_once_with(self.thread_id)

        self.assertEqual(len(calls), 2)
        self.assertNotIn('resume', calls[0][0])
        self.assertIn('resume', calls[1][0])
        self.assertEqual(calls[1][0][-2:], [self.thread_id, '-'])
        self.assertEqual(''.join(calls[1][1]).strip(), runner['RETRY_PROMPT'])

        state_path, retry_path = self.state_paths()
        history = json.loads(state_path.read_text(encoding='utf-8'))
        retry_data = json.loads(retry_path.read_text(encoding='utf-8'))
        self.assertEqual(list(history.values()), ['retrying'])
        self.assertEqual(retry_data['attempts'], 2)
        self.assertEqual(retry_data['thread_id'], self.thread_id)
        self.assertTrue(retry_data['opened'])
        self.assertNotIn('继续验证手机页面', retry_path.read_text(encoding='utf-8'))
        self.assertGreaterEqual(retry_data['next_retry_at'] - (self.now + 16), 30)

        # Second watcher run (simulated restart): waits until 30s backoff elapses, resumes same thread and completes.
        step2 = [0]

        def disconnect_second(timeout):
            if timeout == 0:
                return False
            step2[0] += 1
            if step2[0] == 1:
                clock[0] = self.now + 30
                return False
            if step2[0] == 2:
                clock[0] = self.now + 50
                return False
            return True

        with patch('subprocess.Popen', side_effect=fake_popen), \
                patch.dict(runner['watch'].__globals__, watch_stdin=lambda: disconnect_second,
                           show_thread=Mock()) as scope, \
                patch('shutil.which', return_value=None), \
                patch('time.time', side_effect=lambda: clock[0]):
            runner['watch'](self.project, self.root, 'mock', managed=True, desktop=False, show=True)
            scope['show_thread'].assert_not_called()

        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[2][0][-2:], [self.thread_id, '-'])
        self.assertFalse(retry_path.exists())
        self.assertEqual(list(json.loads(state_path.read_text(encoding='utf-8')).values()), ['completed'])

    def test_resumed_thread_hitting_limit_chains_without_nesting(self):
        source = runner['Session'](self.source_file, self.project)
        source.read()
        initial_prompt = source.recovery()[1]
        child_file = self.child_path()
        records = [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project),
                             turn_id='t1', effort='high'),
            self.make_record(self.now, 'response_item', type='message', role='user', content=initial_prompt),
            self.make_record(self.now + 1, 'event_msg', type='task_complete', turn_id='t1', error={
                'message': 'exceeded retry limit, last status: 429 Too Many Requests',
                'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
            }),
        ]
        self.write_jsonl(child_file, records, mtime=self.now + 1)
        incremental = runner['Session'](child_file, self.project)
        incremental.read()
        self.assertTrue(incremental.rate_limited)
        self.assertFalse(incremental.limited)

        # Append Turn 2 (resume after 429) which reaches 100 calls and hits Pirten limit.
        records.extend([
            self.make_record(self.now + 20, 'event_msg', type='task_started', turn_id='t2'),
            self.make_record(self.now + 20, 'turn_context', model='pirten/demo', cwd=str(self.project),
                             turn_id='t2', effort='high'),
            self.make_record(self.now + 20, 'response_item', type='message', role='user', content=runner['RETRY_PROMPT']),
        ])
        for idx in range(100):
            records.append(self.make_record(self.now + 21 + idx * 0.1, 'event_msg', type='token_count'))
        records.append(self.make_record(self.now + 40, 'event_msg', type='task_complete', turn_id='t2', error={
            'message': 'Pirten 开发者计划: 本会话累计调用已达 100 次上限 (HTTP 400, invalid_request_error)',
            'codex_error_info': 'other',
        }))
        self.write_jsonl(child_file, records, mtime=self.now + 40)
        incremental.read()
        fresh = runner['Session'](child_file, self.project)
        fresh.read()
        for parsed in (incremental, fresh):
            self.assertTrue(parsed.limited)
            self.assertTrue(parsed.retried)
            self.assertEqual(parsed.requests, ['继续验证手机页面'])
            self.assertEqual(parsed.recovery(), (9, initial_prompt))

    def test_mid_session_429_resets_backoff_and_pending_tool_stops(self):
        state_path, retry_path = self.state_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        source = runner['Session'](self.source_file, self.project)
        source.read()
        digest = runner['recovery_id'](source)
        history = {}
        child_file = self.child_path()
        records = [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project),
                             turn_id='t1', effort='high'),
            self.make_record(self.now, 'response_item', type='message', role='user', content=source.recovery()[1]),
            self.make_record(self.now + 1, 'event_msg', type='token_count'),
            self.make_record(self.now + 2, 'event_msg', type='task_complete', turn_id='t1', error={
                'message': 'exceeded retry limit, last status: 429 Too Many Requests',
                'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
            }),
        ]
        self.write_jsonl(child_file, records, mtime=self.now + 2)
        prev_retry = {
            'version': 1, 'digest': digest, 'kind': 'limit', 'provider': 'magpie', 'model': 'pirten/demo',
            'effort': 'high', 'thread_id': self.thread_id, 'thread_relpath': None, 'thread_state': None,
            'thread_calls': 0, 'source_session_id': source.session_id, 'source_relpath': None, 'source_state': None,
            'handoff_mtime': None, 'guard_since': source.started, 'attempts': 4,
            'first_failed_at': self.now - 500, 'next_retry_at': self.now, 'opened': True,
        }
        with patch('time.time', return_value=self.now + 3):
            next_retry = runner['schedule_rate_limit_retry'](
                state_path, retry_path, history, (source.finished, digest), self.project,
                ('magpie', 'pirten/demo', 'high'), True, source, self.root / 'sessions', prev_retry, 'limit',
                runner['RateLimit'](self.thread_id, True))
        self.assertIsNotNone(next_retry)
        self.assertEqual(next_retry['attempts'], 1)
        self.assertEqual(next_retry['thread_calls'], 1)
        self.assertEqual(next_retry['next_retry_at'], self.now + 18)

        # Pending unreturned tool call must NOT auto-retry.
        records.insert(4, self.make_record(self.now + 0.5, 'response_item', type='custom_tool_call', call_id='orphan'))
        self.write_jsonl(child_file, records, mtime=self.now + 4)
        runner['clear_retry'](retry_path)
        with patch('time.time', return_value=self.now + 5):
            blocked = runner['schedule_rate_limit_retry'](
                state_path, retry_path, history, (source.finished, digest), self.project,
                ('magpie', 'pirten/demo', 'high'), True, source, self.root / 'sessions', None, 'limit',
                runner['RateLimit'](self.thread_id, False))
        self.assertIsNone(blocked)
        self.assertEqual(history[digest], 'uncertain')
        self.assertFalse(retry_path.exists())

    def test_user_takeover_or_newer_session_cancels_retry(self):
        state_path, retry_path = self.state_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        source = runner['Session'](self.source_file, self.project)
        source.read()
        digest = runner['recovery_id'](source)
        child_file = self.child_path()
        child_records = [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project),
                             turn_id='t1', effort='high'),
            self.make_record(self.now, 'response_item', type='message', role='user', content=source.recovery()[1]),
            self.make_record(self.now + 1, 'event_msg', type='task_complete', turn_id='t1', error={
                'message': 'exceeded retry limit, last status: 429 Too Many Requests',
                'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
            }),
        ]
        self.write_jsonl(child_file, child_records, mtime=self.now + 1)
        history = {}
        with patch('time.time', return_value=self.now + 2):
            saved = runner['schedule_rate_limit_retry'](
                state_path, retry_path, history, (source.finished, digest), self.project,
                ('magpie', 'pirten/demo', 'high'), True, source, self.root / 'sessions', None, 'limit',
                runner['RateLimit'](self.thread_id, True))
        self.assertIsNotNone(saved)

        # Case A: User starts a newer manual session while watcher was offline (> 1h before restart).
        manual_file = self.sessions / 'rollout-2026-12-30T19-30-00-manual.jsonl'
        manual_records = [
            self.make_record(self.now + 600, 'session_meta', cwd=str(self.project), source='vscode',
                             model_provider='magpie', id='manual-session'),
            self.make_record(self.now + 600, 'event_msg', type='task_started', turn_id='m1'),
            self.make_record(self.now + 601, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='m1'),
            self.make_record(self.now + 605, 'event_msg', type='task_complete', turn_id='m1', last_agent_message='ok'),
        ]
        self.write_jsonl(manual_file, manual_records, mtime=self.now + 605)
        restart_now = self.now + 5000
        launch = Mock()
        def one_poll():
            polls = [0]
            def _disc(timeout):
                if timeout == 0:
                    return False
                polls[0] += 1
                return polls[0] > 1
            return _disc
        with patch.dict(runner['watch'].__globals__, launch=launch,
                        watch_stdin=one_poll), \
                patch('shutil.which', return_value=None), \
                patch('time.time', return_value=restart_now):
            runner['watch'](self.project, self.root, 'mock', managed=True)
        launch.assert_not_called()
        self.assertFalse(retry_path.exists())
        self.assertEqual(json.loads(state_path.read_text(encoding='utf-8'))[digest], 'uncertain')

        # Case B: User manually sends a follow-up turn inside the retried thread itself.
        manual_file.unlink()
        history = {}
        with patch('time.time', return_value=self.now + 2):
            runner['schedule_rate_limit_retry'](
                state_path, retry_path, history, (source.finished, digest), self.project,
                ('magpie', 'pirten/demo', 'high'), True, source, self.root / 'sessions', None, 'limit',
                runner['RateLimit'](self.thread_id, True))
        child_records.extend([
            self.make_record(self.now + 5, 'event_msg', type='task_started', turn_id='manual-turn'),
            self.make_record(self.now + 5, 'response_item', type='message', role='user', content='我手动继续'),
        ])
        self.write_jsonl(child_file, child_records, mtime=self.now + 5)
        with patch.dict(runner['watch'].__globals__, launch=launch,
                        watch_stdin=one_poll), \
                patch('shutil.which', return_value=None), \
                patch('time.time', return_value=self.now + 30):
            runner['watch'](self.project, self.root, 'mock', managed=True)
        launch.assert_not_called()
        self.assertFalse(retry_path.exists())
        self.assertEqual(json.loads(state_path.read_text(encoding='utf-8'))[digest], 'completed')

    def test_non_transient_errors_window_expiry_and_corrupt_retry_state(self):
        state_path, retry_path = self.state_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        source = runner['Session'](self.source_file, self.project)
        source.read()
        digest = runner['recovery_id'](source)

        # Non-transient 401 stops immediately without scheduling retry.
        with patch('subprocess.Popen') as spawn:
            proc = spawn.return_value.__enter__.return_value
            proc.stdout = [
                json.dumps({'type': 'thread.started', 'thread_id': self.thread_id}),
                json.dumps({'type': 'turn.failed', 'error': {'message': 'unexpected status 401 Unauthorized: invalid api key'}}),
            ]
            proc.wait.return_value = 1
            history = {}
            pending = runner['resume_once'](
                state_path, history, (source.finished, digest), self.project, 'codex',
                ('magpie', 'pirten/demo', 'high'), True, False, False, lambda _: False,
                recovery=source.recovery()[1], session=source, sessions=self.root / 'sessions',
                retry_path=retry_path, kind='limit')
        self.assertIsNone(pending)
        self.assertEqual(history[digest], 'uncertain')
        self.assertFalse(retry_path.exists())

        # Rollout-only usage_limit_exceeded falls back to rollout inspection and schedules retry.
        child_file = self.child_path()
        self.write_jsonl(child_file, [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='t1'),
            self.make_record(self.now, 'response_item', type='message', role='user', content=source.recovery()[1]),
            self.make_record(self.now + 1, 'event_msg', type='task_complete', turn_id='t1', error={
                'message': 'Quota exceeded. Check your plan and billing details.',
                'codex_error_info': 'usage_limit_exceeded',
            }),
        ], mtime=self.now + 1)
        with patch('subprocess.Popen') as spawn, patch('time.time', return_value=self.now + 2):
            proc = spawn.return_value.__enter__.return_value
            proc.stdout = [
                json.dumps({'type': 'thread.started', 'thread_id': self.thread_id}),
                json.dumps({'type': 'turn.failed', 'error': {'message': 'Quota exceeded. Check your plan and billing details.'}}),
            ]
            proc.wait.return_value = 1
            history = {}
            pending = runner['resume_once'](
                state_path, history, (source.finished, digest), self.project, 'codex',
                ('magpie', 'pirten/demo', 'high'), True, False, False, lambda _: False,
                recovery=source.recovery()[1], session=source, sessions=self.root / 'sessions',
                retry_path=retry_path, kind='limit')
        self.assertIsNotNone(pending)
        self.assertEqual(history[digest], 'retrying')

        # Exceeding MAX_RETRY_WINDOW stops cleanly.
        with patch('time.time', return_value=self.now + runner['MAX_RETRY_WINDOW'] + 100):
            expired = runner['schedule_rate_limit_retry'](
                state_path, retry_path, history, (source.finished, digest), self.project,
                ('magpie', 'pirten/demo', 'high'), True, source, self.root / 'sessions', pending, 'limit',
                runner['RateLimit'](self.thread_id, False))
        self.assertIsNone(expired)
        self.assertEqual(history[digest], 'uncertain')

        # Corrupt retry state is rejected and never overwritten.
        for bad in ('{', '{"version": 2}', json.dumps({'version': 1, 'digest': 'bad'})):
            retry_path.write_text(bad, encoding='utf-8')
            with self.assertRaises(ValueError):
                runner['load_retry'](retry_path)
            self.assertEqual(retry_path.read_text(encoding='utf-8'), bad)

    def test_handoff_429_resumes_same_thread_and_chains_on_limit(self):
        target = self.project / 'HANDOFF.md'
        target.write_text('目标 已完成 验证 下一步 约束', encoding='utf-8')
        os.utime(target, (self.now - 5, self.now - 5))
        current = runner['handoff'](target)
        child_file = self.child_path()
        records = [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='t1'),
            self.make_record(self.now, 'response_item', type='message', role='user', content=runner['PROMPT']),
            self.make_record(self.now + 1, 'event_msg', type='task_complete', turn_id='t1', error={
                'message': 'exceeded retry limit, last status: 429 Too Many Requests',
                'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
            }),
            self.make_record(self.now + 20, 'event_msg', type='task_started', turn_id='t2'),
            self.make_record(self.now + 20, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='t2'),
            self.make_record(self.now + 20, 'response_item', type='message', role='user', content=runner['RETRY_PROMPT']),
        ]
        for idx in range(100):
            records.append(self.make_record(self.now + 21 + idx * 0.1, 'event_msg', type='token_count'))
        records.append(self.make_record(self.now + 40, 'event_msg', type='task_complete', turn_id='t2', error={
            'message': 'Pirten 开发者计划: 本会话累计调用已达 100 次上限 (HTTP 400, invalid_request_error)',
            'codex_error_info': 'other',
        }))
        self.write_jsonl(child_file, records, mtime=self.now + 40)
        parsed = runner['Session'](child_file, self.project)
        parsed.read()
        self.assertEqual(parsed.recovery(current, {current[1]: 'completed'}), (9, runner['PROMPT']))

    def test_concurrent_watchers_respect_lock_on_persisted_retry(self):
        import time
        script = Path(__file__).with_name('pirten-auto.py')
        fake_codex = self.root / ('codex.cmd' if os.name == 'nt' else 'codex')
        calls_file = self.root / 'calls.log'
        if os.name == 'nt':
            fake_codex.write_text(
                f'@echo off\r\necho %*>>"{calls_file}"\r\n'
                f'echo {{"type":"thread.started","thread_id":"{self.thread_id}"}}\r\n'
                f'echo {{"type":"turn.completed"}}\r\n', encoding='utf-8')
        else:
            fake_codex.write_text(
                '#!/bin/sh\n'
                f'printf "%s\\n" "$*" >> "{calls_file}"\n'
                f'printf \'{{"type":"thread.started","thread_id":"{self.thread_id}"}}\\n\'\n'
                'printf \'{"type":"turn.completed"}\\n\'\n', encoding='utf-8')
            fake_codex.chmod(0o755)

        state_path, retry_path = self.state_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        source = runner['Session'](self.source_file, self.project)
        source.read()
        digest = runner['recovery_id'](source)
        now = time.time()
        runner['save_retry'](retry_path, {
            'version': 1, 'digest': digest, 'kind': 'limit', 'provider': 'magpie', 'model': 'pirten/demo',
            'effort': 'high', 'thread_id': self.thread_id, 'thread_relpath': None, 'thread_state': None,
            'thread_calls': 0, 'source_session_id': source.session_id, 'source_relpath': None, 'source_state': None,
            'handoff_mtime': None, 'guard_since': now - 20, 'attempts': 1,
            'first_failed_at': now - 5, 'next_retry_at': now + 0.5, 'opened': True,
        })
        history = {}
        runner['record_status'](state_path, history, digest, 'retrying')

        env = dict(os.environ, CODEX_HOME=str(self.root), PATH=str(self.root) + os.pathsep + os.environ.get('PATH', ''))
        cmd = [sys.executable, '-I', '-u', str(script), '--managed', str(self.project)]
        p1 = subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p2 = subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.time() + 15
            while time.time() < deadline and not calls_file.exists():
                time.sleep(0.1)
            self.assertTrue(calls_file.exists(), 'expected persisted retry to run')
            time.sleep(0.6)
            p1.stdin.close()
            p1.wait(timeout=10)
            time.sleep(1.5)
            p2.stdin.close()
            p2.wait(timeout=10)
        finally:
            for proc in (p1, p2):
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
        lines = calls_file.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(f'resume {self.thread_id} -', lines[0])
        self.assertFalse(retry_path.exists())
        self.assertEqual(json.loads(state_path.read_text(encoding='utf-8'))[digest], 'completed')

    def test_legacy_uncertain_429_migration_and_guards(self):
        state_path, retry_path = self.state_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        source = runner['Session'](self.source_file, self.project)
        source.read()
        digest = runner['recovery_id'](source)
        prompt = source.recovery()[1]
        child_file = self.child_path()
        base_child = [
            self.make_record(self.now - 4, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now - 4, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now - 4, 'turn_context', model='pirten/demo', cwd=str(self.project),
                             turn_id='t1', effort='persistent'),
            self.make_record(self.now - 4, 'response_item', type='message', role='user', content=prompt),
            self.make_record(self.now - 3, 'event_msg', type='task_complete', turn_id='t1', error={
                'message': 'exceeded retry limit, last status: 429 Too Many Requests. Try again later.',
                'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
            }),
            self.make_record(self.now - 2.8, 'event_msg', type='thread_settings_applied', thread_id=self.thread_id),
        ]
        self.write_jsonl(child_file, base_child, mtime=self.now - 2.8)

        def try_recover(now_ts):
            runner['clear_retry'](retry_path)
            hist = {digest: 'uncertain'}
            runner['write_json_atomic'](state_path, hist)
            return runner['recover_legacy_rate_limit_retry'](
                state_path, retry_path, hist, self.root / 'sessions', self.project,
                self.project / 'HANDOFF.md', now_ts), hist

        # Expired (> 26h) must not migrate.
        rec, hist = try_recover(self.now - 3 + runner['MAX_RETRY_WINDOW'] + 10)
        self.assertIsNone(rec)
        self.assertEqual(hist[digest], 'uncertain')
        self.assertFalse(retry_path.exists())

        # Non-exec (manual) session must not migrate.
        manual_child = [dict(r) for r in base_child]
        manual_child[0] = dict(base_child[0], payload=dict(base_child[0]['payload'], source='vscode'))
        self.write_jsonl(child_file, manual_child, mtime=self.now - 2.8)
        rec, _ = try_recover(self.now + 3600)
        self.assertIsNone(rec)

        # Nonzero calls (potential side effects) must not migrate.
        with_calls = list(base_child)
        with_calls.insert(4, self.make_record(self.now - 3.5, 'event_msg', type='token_count'))
        self.write_jsonl(child_file, with_calls, mtime=self.now - 2.8)
        rec, _ = try_recover(self.now + 3600)
        self.assertIsNone(rec)

        # Newer session in project must block migration.
        self.write_jsonl(child_file, base_child, mtime=self.now - 2.8)
        newer_file = self.sessions / 'rollout-2026-12-30T19-00-00-newer.jsonl'
        self.write_jsonl(newer_file, [
            self.make_record(self.now + 100, 'session_meta', cwd=str(self.project), source='vscode',
                             model_provider='magpie', id='newer-manual'),
            self.make_record(self.now + 100, 'event_msg', type='task_started', turn_id='n1'),
            self.make_record(self.now + 101, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='n1'),
            self.make_record(self.now + 102, 'event_msg', type='task_complete', turn_id='n1', last_agent_message='done'),
        ], mtime=self.now + 102)
        rec, _ = try_recover(self.now + 3600)
        self.assertIsNone(rec)
        newer_file.unlink()

        # Desktop draft mode must not migrate inside watch().
        hist = {digest: 'uncertain'}
        runner['write_json_atomic'](state_path, hist)
        runner['clear_retry'](retry_path)
        launch = Mock()
        with patch.dict(runner['watch'].__globals__, launch=launch,
                        watch_stdin=lambda: lambda timeout: timeout > 0), \
                patch('shutil.which', return_value=None), \
                patch('time.time', return_value=self.now + 3600):
            runner['watch'](self.project, self.root, 'mock', managed=True, desktop=True)
        launch.assert_not_called()
        self.assertFalse(retry_path.exists())
        self.assertEqual(json.loads(state_path.read_text(encoding='utf-8'))[digest], 'uncertain')

        # Eligible legacy v1.5.2 incident migrates cleanly in watch() and resumes the exact same thread.
        clock = [self.now + 10800]
        polls = [0]
        def step_disc(timeout):
            if timeout == 0:
                return False
            polls[0] += 1
            if polls[0] == 1:
                clock[0] += 20
                return False
            return True
        with patch.dict(runner['watch'].__globals__, launch=launch,
                        watch_stdin=lambda: step_disc), \
                patch('shutil.which', return_value=None), \
                patch('time.time', side_effect=lambda: clock[0]):
            runner['watch'](self.project, self.root, 'mock', managed=True, desktop=False, show=True)
        launch.assert_called_once()
        self.assertEqual(launch.call_args.kwargs['resume_thread'], self.thread_id)
        self.assertEqual(launch.call_args.kwargs['recovery'], runner['RETRY_PROMPT'])
        self.assertFalse(launch.call_args.kwargs['show'])
        self.assertEqual(launch.call_args.args[4], 'persistent')
        self.assertFalse(retry_path.exists())
        self.assertEqual(json.loads(state_path.read_text(encoding='utf-8'))[digest], 'completed')

        # Legacy HANDOFF.md 429 incident also migrates cleanly and preserves handoff kind.
        handoff_file = self.project / 'HANDOFF.md'
        handoff_file.write_text('目标 已完成 验证 下一步 约束', encoding='utf-8')
        handoff_mtime = self.now + 50
        os.utime(handoff_file, (handoff_mtime, handoff_mtime))
        handoff_cur = runner['handoff'](handoff_file)
        handoff_source = self.sessions / 'rollout-2026-12-30T18-05-00-44444444-4444-4444-8444-444444444444.jsonl'
        self.write_jsonl(handoff_source, [
            self.make_record(self.now + 40, 'session_meta', cwd=str(self.project), source='vscode',
                             model_provider='magpie', id='44444444-4444-4444-8444-444444444444'),
            self.make_record(self.now + 40, 'event_msg', type='task_started', turn_id='h1'),
            self.make_record(self.now + 41, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='h1'),
            self.make_record(self.now + 60, 'event_msg', type='task_complete', turn_id='h1',
                             last_agent_message='已到交接点，请新开会话，阅读 HANDOFF.md 继续执行'),
        ], mtime=self.now + 60)
        handoff_child = self.child_path(self.thread_id_2)
        self.write_jsonl(handoff_child, [
            self.make_record(self.now + 62, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id_2),
            self.make_record(self.now + 62, 'event_msg', type='task_started', turn_id='hc1'),
            self.make_record(self.now + 62, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='hc1'),
            self.make_record(self.now + 62, 'response_item', type='message', role='user', content=runner['PROMPT']),
            self.make_record(self.now + 63, 'event_msg', type='task_complete', turn_id='hc1', error={
                'message': 'exceeded retry limit, last status: 429 Too Many Requests',
                'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
            }),
        ], mtime=self.now + 63)
        hist_h = {digest: 'completed', handoff_cur[1]: 'uncertain'}
        runner['write_json_atomic'](state_path, hist_h)
        rec_h = runner['recover_legacy_rate_limit_retry'](
            state_path, retry_path, hist_h, self.root / 'sessions', self.project,
            handoff_file, self.now + 200)
        self.assertIsNotNone(rec_h)
        self.assertEqual(rec_h['kind'], 'handoff')
        self.assertEqual(rec_h['digest'], handoff_cur[1])
        self.assertEqual(rec_h['thread_id'], self.thread_id_2)
        self.assertEqual(hist_h[handoff_cur[1]], 'retrying')

    def test_stale_rollout_does_not_loop_on_non_429_resume_failure(self):
        state_path, retry_path = self.state_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        source = runner['Session'](self.source_file, self.project)
        source.read()
        digest = runner['recovery_id'](source)
        child_file = self.child_path()
        self.write_jsonl(child_file, [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='t1'),
            self.make_record(self.now, 'response_item', type='message', role='user', content=source.recovery()[1]),
            self.make_record(self.now + 1, 'event_msg', type='task_complete', turn_id='t1', error={
                'message': 'exceeded retry limit, last status: 429 Too Many Requests',
                'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
            }),
        ], mtime=self.now + 1)
        history = {}
        with patch('time.time', return_value=self.now + 2):
            saved = runner['schedule_rate_limit_retry'](
                state_path, retry_path, history, (source.finished, digest), self.project,
                ('magpie', 'pirten/demo', 'high'), True, source, self.root / 'sessions', None, 'limit',
                runner['RateLimit'](self.thread_id, True))
        self.assertIsNotNone(saved)

        # Retry crashes with exit code 2 without writing a new turn to child rollout.
        with patch('subprocess.Popen') as spawn:
            proc = spawn.return_value.__enter__.return_value
            proc.stdout = []
            proc.wait.return_value = 2
            res = runner['resume_once'](
                state_path, history, (source.finished, digest), self.project, 'codex',
                ('magpie', 'pirten/demo', 'high'), True, False, False, lambda _: False,
                recovery=runner['RETRY_PROMPT'], sessions=self.root / 'sessions',
                retry_path=retry_path, retry=saved, kind='limit')
        self.assertIsNone(res)
        self.assertEqual(history[digest], 'uncertain')
        self.assertFalse(retry_path.exists())

    def test_late_source_teardown_and_untracked_child_takeover(self):
        state_path, retry_path = self.state_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        source = runner['Session'](self.source_file, self.project)
        source.read()
        digest = runner['recovery_id'](source)
        history = {}
        # 429 before thread.started (thread_id=None).
        with patch('time.time', return_value=self.now):
            saved = runner['schedule_rate_limit_retry'](
                state_path, retry_path, history, (source.finished, digest), self.project,
                ('magpie', 'pirten/demo', 'high'), True, source, self.root / 'sessions', None, 'limit',
                runner['RateLimit'](None, False))
        self.assertIsNotNone(saved)
        # Append harmless late CommandExecution item_completed after task_complete (as seen in real rollout).
        with self.source_file.open('a', encoding='utf-8') as f:
            f.write(json.dumps(self.make_record(self.now + 5, 'event_msg', type='item_completed',
                                                item={'type': 'CommandExecution', 'id': 'bg-1'})) + '\n')
        action, prompt, src_obj, _ = runner['check_pending_retry'](
            saved, self.now + 20, [source], self.root / 'sessions', self.project,
            self.project / 'HANDOFF.md', None, history, False)
        self.assertEqual(action, 'ready')
        self.assertIn('继续验证手机页面', prompt)
        self.assertIsNotNone(src_obj)

        # Untracked child (thread_state=None) later completes manually -> must cancel retry.
        child_file = self.child_path()
        self.write_jsonl(child_file, [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='t1'),
            self.make_record(self.now, 'response_item', type='message', role='user', content=source.recovery()[1]),
            self.make_record(self.now + 5, 'event_msg', type='task_complete', turn_id='t1', last_agent_message='done'),
        ], mtime=self.now + 5)
        untracked = dict(saved, thread_id=self.thread_id, thread_relpath=None, thread_state=None)
        action, code, status, _ = runner['check_pending_retry'](
            untracked, self.now + 20, [source], self.root / 'sessions', self.project,
            self.project / 'HANDOFF.md', None, history, False)
        self.assertEqual(action, 'cancel')
        self.assertEqual(code, 12)
        self.assertEqual(status, 'completed')

        # Updated HANDOFF.md cancels handoff retry even when thread_id is set and calls == 0.
        handoff_retry = dict(saved, kind='handoff', thread_id=self.thread_id, thread_state=None,
                             thread_calls=0, handoff_mtime=self.now - 5, digest='a' * 64)
        action, code, status, _ = runner['check_pending_retry'](
            handoff_retry, self.now + 2, [source], self.root / 'sessions', self.project,
            self.project / 'HANDOFF.md', (self.now + 1, 'b' * 64), history, False)
        self.assertEqual((action, code, status), ('cancel', 12, 'failed'))
