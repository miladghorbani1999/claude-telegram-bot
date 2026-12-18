import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from claude_tg_bot import bot
from claude_tg_bot import bot_media as media
from claude_tg_bot import bot_sessions as sessions
from claude_tg_bot.bot_jobs import Job, State, claude_command, limited, run_job, usage_of
from claude_tg_bot.bot_shell import approval_rule, quick_shell

RELEASE_ROOT = str(Path(__file__).resolve().parents[1])
real_load = State._load


class BotTests(unittest.TestCase):
    def setUp(self):
        state = patch.object(State, "_load")
        state.start()
        self.addCleanup(state.stop)

    def test_html_entity_failure_retries_chunk_as_plain(self):
        api = Mock(side_effect=[bot.TelegramError(400, "Bad Request: can't parse entities"),
                                {"message_id": 41}])
        with patch.object(bot, "tg", api):
            self.assertEqual(bot.Bot(RELEASE_ROOT).send(1, "**yes** & <no>", bot.BACK, markdown=True), 41)
        first, second = api.call_args_list
        self.assertEqual(first.kwargs["parse_mode"], "HTML")
        self.assertEqual(first.kwargs["text"], "<b>yes</b> &amp; &lt;no&gt;")
        self.assertNotIn("parse_mode", second.kwargs)
        self.assertEqual(second.kwargs["text"], "yes & <no>")
        self.assertEqual(second.kwargs["reply_markup"], bot.BACK)

    def test_telegram_ip_pin_only_changes_the_api_host_when_configured(self):
        with patch.object(bot, "_orig_getaddrinfo") as resolve:
            with patch.object(bot, "TG_IP", ""):
                bot._getaddrinfo(bot.TG_HOST, 443)
                resolve.assert_called_once_with(bot.TG_HOST, 443)
            resolve.reset_mock()
            with patch.object(bot, "TG_IP", "192.0.2.1"):
                bot._getaddrinfo(bot.TG_HOST, 443)
                bot._getaddrinfo("example.test", 443)
                self.assertEqual([call.args for call in resolve.call_args_list],
                                 [("192.0.2.1", 443), ("example.test", 443)])

    def test_dispatch_requires_matching_chat_and_sender(self):
        remote = bot.Bot(RELEASE_ROOT)
        remote.handle_text, remote.handle_callback, remote.accept_media = Mock(), Mock(), Mock()
        private_msg = {"chat": {"id": 7}, "from": {"id": 7}, "text": "/restart"}
        with patch.object(bot, "ALLOWED", "7"), patch.object(bot, "tg") as api:
            remote.dispatch({"message": {**private_msg, "from": {"id": 8}}})
            remote.dispatch({"message": {**private_msg, "chat": {"id": 8}, "text": "/sh pwd"}})
            remote.dispatch({"callback_query": {"id": "bad", "from": {"id": 8},
                                               "message": private_msg, "data": "m:restart"}})
            remote.dispatch({"message": {"chat": {"id": 7}, "from": {"id": 8}, "document": {}}})
            remote.handle_text.assert_not_called()
            remote.handle_callback.assert_not_called()
            remote.accept_media.assert_not_called()
            api.assert_not_called()
            remote.dispatch({"message": private_msg})
            remote.dispatch({"callback_query": {"id": "good", "from": {"id": 7},
                                               "message": private_msg, "data": "m:status"}})
        remote.handle_text.assert_called_once_with(7, private_msg)
        remote.handle_callback.assert_called_once_with(7, "m:status")

    def test_album_stays_bound_to_original_session_and_uses_one_turn(self):
        remote = bot.Bot(RELEASE_ROOT)
        original = sessions.Session("one", RELEASE_ROOT, "First")
        remote.state.current = original
        remote.send = Mock()
        for file_id in ("a", "b"):
            remote.accept_media(7, {"media_group_id": "album", "photo": [{"file_id": file_id}]})
            remote.state.current = sessions.Session("two", RELEASE_ROOT, "Second")
        self.assertEqual(len(remote.state.queue), 1)
        key, (_, turn) = next(iter(remote.albums.items()))
        remote.albums[key] = (time.monotonic() - 1, turn)
        with patch("claude_tg_bot.bot_jobs.threading.Thread"):
            self.assertEqual(remote.state.submit(remote.state.turn(7, original, text="later")), 2)
            self.assertEqual(remote.state.submit(remote.state.turn(7, remote.state.current, text="parallel")), 0)
            remote.flush_albums()
        self.assertIs(remote.state.jobs[original.key].turn, turn)
        self.assertEqual(remote.state.queue[0].text, "later")
        self.assertIs(turn.session, original)
        self.assertEqual(len(turn.media), 2)

    def test_media_download_and_file_path_safety(self):
        with tempfile.TemporaryDirectory(dir=RELEASE_ROOT) as temp:
            root = Path(temp)
            fake_home = root / "home"
            private = fake_home / ".ssh"
            private.mkdir(parents=True)
            private_file = private / "example.txt"
            private_file.write_text("synthetic", encoding="utf-8")
            alias = root / "alias.txt"
            alias.symlink_to(private_file)
            with patch.object(Path, "home", return_value=fake_home):
                with self.assertRaises(ValueError):
                    media.checked_path("alias.txt", root, root)
            messages = [{"photo": [{"file_id": "a"}]},
                        {"document": {"file_id": "b", "file_name": "sample.pdf"}, "caption": "متن آلبوم"}]
            prompt = media.media_prompt(messages, root, lambda item: {"file_path": item},
                                        lambda path: io.BytesIO(path.encode()))
            self.assertTrue(prompt.startswith("متن آلبوم"))
            self.assertIn("Read for this image", prompt)
            self.assertIn("sample.pdf", prompt)
            self.assertEqual({p.read_bytes() for p in root.glob("telegram-*")}, {b"a", b"b"})

    def test_new_session_promotes_queued_turn_and_keeps_parallel_limit(self):
        state = State("/dev/null/nonexistent", Mock())
        draft = sessions.Session(None, "/tmp", "draft")
        state.draft = draft
        with patch("claude_tg_bot.bot_jobs.threading.Thread"):
            running = state.turn(7, draft, text="first")
            waiting = state.turn(7, draft, text="second")
            self.assertEqual(state.submit(running), 0)
            for i in range(10):
                self.assertEqual(state.submit(waiting if i == 0 else state.turn(7, draft)), i + 1)
            self.assertIsNone(state.submit(state.turn(7, draft)))
            for sid in ("two", "three"):
                self.assertEqual(state.submit(state.turn(7, sessions.Session(sid, "/tmp", sid))), 0)
            self.assertEqual(len(state.jobs), 3)
            initial = state.jobs[draft.key]
            state.identify(initial, "one", "First")
            self.assertEqual(waiting.session.id, "one")
            with state.lock:
                state.jobs.pop(initial.key)
                state._schedule()
            self.assertIs(state.jobs[("id", "one")].turn, waiting)
            self.assertEqual(len(state.queue), 9)

    def test_approval_is_session_bound_single_use_and_scoped(self):
        transport = Mock()
        state = State("/dev/null/nonexistent", transport)
        session = sessions.Session("first", RELEASE_ROOT, "First")
        state.current = session
        state.mode = "default"
        rules = ("Bash(npm run build)",)
        with patch("claude_tg_bot.bot_jobs.threading.Thread"):
            state.submit(state.turn(7, session, text="run it"))
            job = state.jobs[session.key]
            state.offer_approval(job, [], rules, RELEASE_ROOT)
            token = transport.show_approval.call_args.args[4]
            state.current = sessions.Session("second", RELEASE_ROOT, "Second")
            self.assertEqual(state.decide(7, token, True), "در صف (1)")
            self.assertIn("منقضی", state.decide(7, token, True))
            (follow_up,) = state.queue
            argv = claude_command("claude", "inbox", follow_up, follow_up.text, True)
            self.assertEqual(argv[argv.index("--resume") + 1], "first")
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "default")
            self.assertEqual(argv[argv.index("--allowedTools") + 1:-2], list(rules))

    def test_worker_reads_stream_reports_usage_and_offers_written_file(self):
        events = [
            {"type": "system", "subtype": "init", "session_id": "stream-id"},
            {"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Creating a file"},
                {"type": "tool_use", "name": "Write", "id": "tool-1", "input": {"file_path": "note.txt"}},
                {"type": "tool_use", "name": "Edit", "id": "tool-2", "input": {"file_path": "failed.txt"}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "tool-2", "is_error": True}
            ]}},
            {"type": "result", "session_id": "stream-id", "result": "Done",
             "total_cost_usd": 0.31, "duration_ms": 42000, "num_turns": 3},
        ]
        stream = Mock(stdout=io.StringIO("\n".join(map(json.dumps, events))))
        stream.poll.return_value = 0
        process = Mock()
        process.__enter__ = Mock(return_value=stream)
        process.__exit__ = Mock(return_value=False)
        transport = Mock(root=RELEASE_ROOT, inbox=str(Path(RELEASE_ROOT) / "inbox"),
                         claude="claude", effort_supported=True)
        with tempfile.TemporaryDirectory(dir=RELEASE_ROOT) as temp:
            path = str(Path(temp) / "state.json")
            state = State(path, transport)
            session = state.draft = sessions.Session(None, RELEASE_ROOT, "Draft")
            job = Job(state.turn(7, session, text="Create a file"))
            state.jobs[job.key] = job
            with patch("claude_tg_bot.bot_jobs.subprocess.Popen", return_value=process) as popen:
                run_job(transport, state, job)
            self.assertIs(state.current, session)
            restored = State(path, transport)
            # The fixture prevents other tests from loading live bot state.
            with patch.object(State, "_load", real_load):
                restored._load()
            self.assertEqual(restored.current.id, "stream-id")
            self.assertEqual(state.totals()["cost"], 0.31)
            self.assertEqual(popen.call_args.args[0][-2:], ["--", "Create a file"])
        chat, title, result, paths, cwd = transport.send_result.call_args.args
        self.assertEqual((chat, title, cwd), (7, "Create a file", RELEASE_ROOT))
        self.assertIn("⏱ 42s · 💲0.31 · 3 turns", result)
        self.assertEqual(list(paths), ["note.txt"])

    def test_history_skips_non_text_and_search_includes_full_first_message(self):
        with tempfile.TemporaryDirectory(dir=RELEASE_ROOT) as temp:
            root = Path(temp)
            folder = root / "work"
            folder.mkdir()
            path = folder / "first.jsonl"
            lines = [{"type": "user", "cwd": "/tmp/MyProject",
                      "message": {"content": "x" * 95 + " Needle"}},
                     {"type": "custom-title", "customTitle": "Project Meeting"}]
            lines += [{"type": "assistant", "message": {"content": [
                {"type": "tool_use", "text": "hidden"},
                {"type": "text", "text": f"answer {i}"}]}} for i in range(7)]
            lines.extend([{"type": "user", "message": {"content": "<notification>"}},
                          {"type": "user", "message": {"content": [{"type": "tool_result", "text": "skip"}]}}])
            path.write_text("\n".join(map(json.dumps, lines)), encoding="utf-8")
            with patch.multiple(sessions, PROJECTS_DIR=temp, _catalog_until=0.0, _catalog=[], _info_cache={}):
                self.assertEqual(sessions.history("first"), [("assistant", f"answer {i}") for i in range(1, 7)])
                for query in ("NEEDLE", "meeting", "MYPROJECT"):
                    self.assertEqual([item["id"] for item in sessions.search(query)], ["first"])

    def test_quick_shell_and_rules_reject_ambiguous_syntax(self):
        for command in ("ls -la", "git log -10", "git diff --stat", "df -h", "ps aux", "uptime"):
            self.assertIsNotNone(quick_shell(command, RELEASE_ROOT, RELEASE_ROOT), command)
        for command in ("ls; pwd", "ls > test", "ls $(pwd)", "git diff --output=x", "git log | cat", "ps auxe"):
            self.assertIsNone(quick_shell(command, RELEASE_ROOT, RELEASE_ROOT), command)
        for command in ("npm run build*", "ls && pwd", "echo ) Edit(", "VAR=tmp npm run build"):
            self.assertIsNone(approval_rule({"tool_name": "Bash", "tool_input": {"command": command}}, RELEASE_ROOT))
        self.assertEqual(approval_rule({"tool_name": "Bash", "tool_input": {"command": "npm run build"}},
                                       RELEASE_ROOT), "Bash(npm run build)")
        self.assertEqual(approval_rule({"tool_name": "Write", "tool_input": {"file_path": "output.txt"}},
                                       RELEASE_ROOT), f"Edit(/{RELEASE_ROOT}/output.txt)")

    def test_usage_and_limit_fields(self):
        value = {"total_cost_usd": 0.314, "duration_ms": 42001, "num_turns": 3,
                 "usage": {"input_tokens": 2, "output_tokens": 9, "cache_read_input_tokens": 13}}
        self.assertEqual(usage_of(value), {"cost": 0.314, "ms": 42001, "turns": 3,
                                         "input": 2, "output": 9, "cache_read": 13, "cache_create": 0})
        self.assertTrue(limited({"result": "usage limit reached"}, ""))
        self.assertTrue(limited({}, "429 (throttled)"))
        self.assertFalse(limited({"result": "The answer is 429."}, ""))


if __name__ == "__main__":
    unittest.main()
