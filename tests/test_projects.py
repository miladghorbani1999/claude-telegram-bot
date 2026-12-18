from copy import deepcopy
from functools import partial
import json
from pathlib import Path
import signal
import tempfile
import unittest
from unittest.mock import Mock, patch

from claude_tg_bot import bot
from claude_tg_bot.bot_jobs import State, claude_command
from claude_tg_bot.bot_project_failure import ProjectFailure, build_prompt
from claude_tg_bot.bot_project_profiles import load_profiles, ordered_parts, resolve_env, validate_profiles
from claude_tg_bot.bot_project_runtime import (
    CONTAINER_DOWN, ProcessIdentity, ProjectState, project_env, reachable, spawn, stop_group, tail,
    tunnel_log, write_json,
)
from claude_tg_bot.bot_projects import Projects, RestartNeeded, down_selection, result_text

RELEASE_ROOT = str(Path(__file__).resolve().parents[1])
EXAMPLE_FILE = Path(RELEASE_ROOT) / "projects.example.json"
EXAMPLE_PROFILES = json.loads(EXAMPLE_FILE.read_text(encoding="utf-8"))
KEY = "example-app"
TUNNEL_DOMAIN = "try" "cloudflare.com"
BACK_URL = f"https://back-12.{TUNNEL_DOMAIN}"
WS_URL = f"https://ws-34.{TUNNEL_DOMAIN}"
FRONT_URL = f"https://front-56.{TUNNEL_DOMAIN}"
OWNED_CONTAINER = "a" * 64
OTHER_CONTAINER = "b" * 64
COMPOSE_SCOPE = "claude-bot-" + "b" * 32


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.data = deepcopy(EXAMPLE_PROFILES)

    def test_create_when_missing_and_reload_from_disk(self):
        with tempfile.TemporaryDirectory(dir=RELEASE_ROOT) as directory:
            self.assertEqual(load_profiles(directory), {})
            self.data[KEY]["name"] = "نام دیگر"
            path = Path(directory) / "projects.json"
            write_json(path, self.data)
            self.assertEqual(load_profiles(directory), self.data)
            path.write_text("{", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "projects.json"):
                load_profiles(directory)

    def test_checked_in_example_is_valid(self):
        self.assertEqual(set(validate_profiles(self.data)), {KEY})

    def test_project_paths_support_configured_root_and_absolute_paths(self):
        part = self.data[KEY]["parts"][0]
        manager = Projects(RELEASE_ROOT)
        with patch.dict("os.environ", {"PROJECTS_ROOT": "/example/projects"}):
            self.assertEqual(manager.step(KEY, part).cwd, "/example/projects/example-app/backend")
            self.assertEqual(manager.step(KEY, part | {"dir": "/example/standalone"}).cwd, "/example/standalone")

    def test_invalid_profiles(self):
        def parts(profile):
            return profile[KEY]["parts"]

        edits = {
            "invalid id": lambda profile: profile.update({"../bad": profile[KEY]}),
            "invalid port": lambda profile: parts(profile)[0]["health"].update(port=True),
            "nonloopback address": lambda profile: parts(profile)[0]["health"].update(host_candidates=["192.0.2.1"]),
            "invalid path": lambda profile: parts(profile)[0]["health"].update(path="//example.test"),
            "invalid timeout": lambda profile: parts(profile)[0]["health"].update(timeout=-1),
            "unknown dependency": lambda profile: parts(profile)[1].update(start_after=["missing"]),
            "cycle": lambda profile: parts(profile)[0].update(start_after=["front"]),
            "unknown exposure": lambda profile: parts(profile)[1]["env_from_tunnels"].update(A="{backend.other.url}"),
            "unknown placeholder": lambda profile: parts(profile)[1]["env_from_tunnels"].update(A="{backend.http.x}"),
            "secret key": lambda profile: parts(profile)[1]["env_from_tunnels"].update(TELEGRAM_BOT_TOKEN="secret"),
            "nonloopback tunnel": lambda profile: parts(profile)[1]["expose"]["http"].update(host="192.0.2.1"),
            "disabled tunnel": lambda profile: parts(profile)[0]["expose"]["http"].update(tunnel=False),
        }
        for label, edit in edits.items():
            with self.subTest(label=label):
                data = deepcopy(self.data)
                edit(data)
                with self.assertRaisesRegex(ValueError, "projects.json"):
                    validate_profiles(data)

    def test_dependency_order_and_env_expansion(self):
        project = self.data[KEY]
        project["parts"].reverse()
        validate_profiles(self.data)
        backend, front = ordered_parts(project)
        self.assertEqual((backend["id"], front["id"]), ("backend", "front"))
        urls = {("backend", "http"): BACK_URL, ("backend", "ws"): WS_URL}
        self.assertEqual(resolve_env(front, urls), {
            "VITE_API_URL": BACK_URL + "/api", "VITE_WS_HOST": f"ws-34.{TUNNEL_DOMAIN}",
            "VITE_WS_PORT": "443", "VITE_WS_SCHEME": "https",
        })
        for value in (f"http://back.{TUNNEL_DOMAIN}", BACK_URL + "/api", BACK_URL + "\n;whoami",
                      f"https://-bad.{TUNNEL_DOMAIN}", "https://" + "a" * 64 + f".{TUNNEL_DOMAIN}", None, ""):
            with self.subTest(value=value), self.assertRaises(ValueError):
                resolve_env(front, urls | {("backend", "http"): value})


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.project = deepcopy(EXAMPLE_PROFILES[KEY])

    def test_reconcile_removes_dead_and_reused_pids(self):
        with tempfile.TemporaryDirectory(dir=RELEASE_ROOT) as directory:
            identities = {70: ProcessIdentity(70, "earlier", 70), 72: ProcessIdentity(72, "reused", 72)}
            state = ProjectState(directory, lookup=identities.get)
            state.replace("a/front", {"project": "a", "part": "front", "kind": "cmd", "role": "front",
                                      "pid": 70, "started": "earlier"})
            for name, pid in (("gone", 71), ("reused", 72)):
                state.replace("a/front/" + name, {"project": "a", "part": "front", "kind": "tunnel",
                                                 "exposure": name, "pid": pid, "started": "earlier",
                                                 "url": FRONT_URL, "argv": ["/fake/cloudflared"]})
            state.replace("a/backend", {"project": "a", "part": "backend", "kind": "docker", "role": "backend",
                                        "cwd": "/fake", "down": "docker compose down"})
            self.assertEqual(set(state.live(persist=True)), {"a/front", "a/backend"})
            self.assertEqual(state.read(), state.live())

    def test_tunnel_parse_requires_https_hostname_and_log_registration(self):
        self.assertEqual(tunnel_log(f"2026-03-03 INF | {BACK_URL} |"), (BACK_URL, False))
        self.assertEqual(tunnel_log("Registered tunnel connection connIndex=0"), (None, True))
        self.assertEqual(tunnel_log(f"| {BACK_URL} |\n2026 INF Registered tunnel connection"), (BACK_URL, True))
        self.assertEqual(tunnel_log(f"{BACK_URL}.example.test {FRONT_URL}/path"), (None, False))
        self.assertEqual(tunnel_log(f"| https://evil.example/?{FRONT_URL} |"), (None, False))

    def test_health_probe_tries_ipv6_and_checks_http_without_redirect(self):
        connect = Mock(side_effect=[False, True])
        request = Mock(return_value=(302, None))
        self.assertEqual(reachable(["127.0.0.1", "::1"], 5173, "/ok", connect=connect, request=request), "::1")
        request.assert_called_once_with("::1", 5173, "/ok")
        self.assertIsNone(reachable(["::1"], 5173, "/ok", connect=Mock(return_value=True),
                                    request=Mock(return_value=(503, None))))

    def test_project_children_only_inherit_allowlisted_environment(self):
        with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "unused-secret", "PATH": "/bin",
                                       "ANTHROPIC_API_KEY": "unused", "CUSTOM_VALUE": "unused"}, clear=True):
            self.assertEqual(project_env({"TELEGRAM_BOT_TOKEN": "ignored", "VITE_API_URL": BACK_URL,
                                          "AWS_SECRET_ACCESS_KEY": "ignored"}),
                             {"PATH": "/bin:/opt/homebrew/bin:/usr/local/bin", "VITE_API_URL": BACK_URL})

    def test_logs_reject_linked_directories_and_linked_inputs(self):
        with tempfile.TemporaryDirectory(dir=RELEASE_ROOT) as directory:
            root = Path(directory)
            target = root / "target"
            target.mkdir()
            alias = root / "alias"
            alias.symlink_to(target, target_is_directory=True)
            protected = target / "project.log"
            protected.write_text("sentinel", encoding="utf-8")
            linked_log = root / "hardlink.log"
            linked_log.hardlink_to(protected)
            with patch("claude_tg_bot.bot_project_runtime.subprocess.Popen") as run:
                with self.assertRaises(OSError):
                    spawn(["fake"], directory, alias / "project.log")
                run.assert_not_called()
            self.assertNotIn("sentinel", tail(alias / "project.log"))
            self.assertNotIn("sentinel", tail(linked_log))
            self.assertEqual(protected.read_text(encoding="utf-8"), "sentinel")
        manager = Projects(RELEASE_ROOT)
        with self.assertRaises(ValueError):
            manager.step("../outside", self.project["parts"][0])

    def test_stop_group_escalates_after_five_seconds(self):
        with (patch("claude_tg_bot.bot_project_runtime.signal_group") as send,
              patch("claude_tg_bot.bot_project_runtime.group_exists", side_effect=[True, False]),
              patch("claude_tg_bot.bot_project_runtime.time.monotonic", side_effect=[0, 5, 5]),
              patch("claude_tg_bot.bot_project_runtime.time.sleep") as sleep):
            stop_group(72, still_owned=lambda: True, poll=Mock())
        self.assertEqual([c.args for c in send.call_args_list],
                         [(72, signal.SIGTERM), (72, signal.SIGKILL)])
        sleep.assert_not_called()

    def test_stop_group_rechecks_ownership_before_escalation(self):
        with (patch("claude_tg_bot.bot_project_runtime.signal_group") as send,
              patch("claude_tg_bot.bot_project_runtime.group_exists", return_value=True),
              patch("claude_tg_bot.bot_project_runtime.time.monotonic", side_effect=[0, 5])):
            self.assertFalse(stop_group(72, still_owned=lambda: False, poll=Mock()))
            send.assert_not_called()
            with self.assertRaises(OSError):
                stop_group(72, still_owned=Mock(side_effect=[True, False]), poll=Mock())
            send.assert_called_once_with(72, signal.SIGTERM)

    def test_failure_prompt_uses_context_and_redacts_values(self):
        manager = Projects(RELEASE_ROOT, state=Mock(), logs="/fake-logs")
        step = manager.step(KEY, self.project["parts"][0])
        diagnostic = Mock(side_effect=["lsof output", "docker compose ps output\nAPI_KEY=some-secret",
                                       "docker ps output"])
        logs = Mock(return_value='normal\nPASSWORD: hunter2\n{"api_token": "private-token"}\nlast line')
        prompt = build_prompt(self.project, ProjectFailure(step, "exit code 23"),
                              capture=diagnostic, log_tail=logs)
        for expected in (KEY, "backend", "docker compose up -d", step.cwd, "exit code 23", "8080",
                         "lsof output", "docker compose ps output", "docker ps output", "Part profile JSON",
                         "Fix the root cause", "last line", "PASSWORD=***", "api_token\"=***"):
            self.assertIn(expected, prompt)
        for secret in ("some-secret", "hunter2", "private-token"):
            self.assertNotIn(secret, prompt)

    def test_down_scopes_and_full_confirmation(self):
        self.project["parts"][0]["dir"] = RELEASE_ROOT
        records = {
            "a/backend": {"project": "a", "part": "backend", "kind": "docker",
                          "cwd": RELEASE_ROOT, "scope": COMPOSE_SCOPE, "containers": [OWNED_CONTAINER],
                          "down": "untrusted command"},
            "a/front": {"project": "a", "part": "front", "kind": "cmd", "role": "front"},
            "a/service": {"project": "a", "part": "service", "kind": "cmd", "role": "service"},
            "a/front/http": {"project": "a", "part": "front", "kind": "tunnel"},
            "b/front/http": {"project": "b", "part": "front", "kind": "tunnel"},
        }
        def keys(choice):
            return [key for key, _ in down_selection(records, "a", choice)]

        self.assertEqual(keys("tunnels"), ["a/front/http"])
        self.assertEqual(keys("front"), ["a/front/http", "a/front"])
        self.assertEqual(keys("all"), ["a/front/http", "a/service", "a/front", "a/backend"])
        manager = Projects(RELEASE_ROOT, state=Mock(), logs="/fake-logs")
        manager.state.live.return_value = records
        with (patch.object(manager, "blocking_command") as compose_down,
              patch.object(manager, "compose_containers", return_value={OWNED_CONTAINER, OTHER_CONTAINER}),
              patch("claude_tg_bot.bot_projects.stop_owned") as stop):
            with self.assertRaises(ValueError):
                manager.down("a", "all")
            with self.assertRaises(ValueError):
                manager.down("a", "all", [])
            compose_down.assert_not_called()
            selected = down_selection(records, "a", "all")
            manager.down("a", "all", selected, project=self.project)
            self.assertEqual(compose_down.call_args.args[0].command, [*CONTAINER_DOWN.split(), OWNED_CONTAINER])
            self.assertEqual([call.args[0] for call in manager.state.replace.call_args_list], keys("all"))
            self.assertEqual(manager.state.replace.call_args.args[1]["scope"], COMPOSE_SCOPE)
            self.assertEqual(manager.state.replace.call_args.args[1]["containers"], [])
            stop.assert_not_called()


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.project = deepcopy(EXAMPLE_PROFILES[KEY])
        self.backend, self.front = self.project["parts"]
        state = Mock()
        state.live.return_value = {}
        probe = Mock(side_effect=lambda hosts, port, path: "::1" if port == 5173 else "127.0.0.1")
        self.manager = Projects(RELEASE_ROOT, state=state, logs="/fake-logs", probe=probe)

    def test_skip_when_healthy_for_cmd_and_docker(self):
        for part in (self.backend, self.front | {"env_from_tunnels": {}}):
            step = self.manager.step(KEY, part)
            with (patch.object(self.manager, "start_docker") as docker,
                  patch.object(self.manager, "start_detached") as cmd):
                self.assertIn(self.manager.ensure_part(KEY, step, {}, {}, []), ("127.0.0.1", "::1"))
                docker.assert_not_called()
                cmd.assert_not_called()
        front_step = self.manager.step(KEY, self.front)
        request = self.manager.ensure_part(KEY, front_step, {"VITE_API_URL": BACK_URL}, {}, [])
        self.assertIsInstance(request, RestartNeeded)
        self.assertIsNone(request.owner)
        notes = []
        self.assertEqual(self.manager.ensure_part(KEY, front_step, {"VITE_API_URL": BACK_URL},
                                                  {"front": request}, notes), "::1")
        self.assertIn("localhost", notes[0])

    def test_backend_tunnels_precede_front_start_and_cors_is_local(self):
        activity = []
        self.manager.probe.side_effect = lambda hosts, port, path: (
            ("::1" if "front" in activity else None) if port == 5173 else "127.0.0.1")
        urls = iter([BACK_URL, WS_URL, FRONT_URL])

        def tunnel(key, step, host, name, exposure):
            activity.append(name)
            return next(urls), host

        def start(step, key, record, *, shell, overrides):
            activity.append("front")
            self.assertEqual(overrides["VITE_API_URL"], BACK_URL + "/api")
            self.assertEqual(overrides["VITE_WS_HOST"], f"ws-34.{TUNNEL_DOMAIN}")
            return Mock(poll=Mock(return_value=None)), None

        request = Mock(return_value=(204, None))
        with (patch.object(self.manager, "ensure_tunnel", side_effect=tunnel),
              patch.object(self.manager, "start_detached", side_effect=start),
              patch("claude_tg_bot.bot_projects.result_text", new=partial(result_text, request=request))):
            message = self.manager.up(KEY, self.project, Mock())
        self.assertEqual(activity, ["http", "ws", "front", "http"])
        self.assertEqual(message.splitlines()[0], FRONT_URL)
        self.assertIn("⚠️ ممکن است CORS اجازه ندهد", message)
        request.assert_called_once_with("127.0.0.1", 8080, "/api", "OPTIONS",
                                        {"Origin": FRONT_URL, "Access-Control-Request-Method": "GET"})

    def test_tunnel_reuse_requires_live_state_and_preserves_ipv6_host_header(self):
        step = self.manager.step(KEY, self.front)
        argv = ["/opt/homebrew/bin/cloudflared", "tunnel", "--no-autoupdate", "--http-host-header", "localhost:5173",
                "--url", "http://[::1]:5173"]
        self.manager.state.live.return_value = {f"{KEY}/front/http": {"url": FRONT_URL, "argv": argv}}
        with patch.object(self.manager, "start_detached") as start:
            self.assertEqual(self.manager.ensure_tunnel(KEY, step, "127.0.0.1", "http", self.front["expose"]["http"]),
                             (FRONT_URL, "::1"))
        start.assert_not_called()
        self.manager.probe.assert_called_once_with(("::1",), 5173, None)

    def test_cors_warning_when_preflight_returns_error_with_allowed_origin(self):
        request = Mock(return_value=(403, FRONT_URL))
        message = result_text(self.project, {("front", "http"): FRONT_URL}, {"backend": "127.0.0.1"},
                              [], request=request)
        self.assertIn("CORS", message)
        self.assertEqual(message.splitlines()[0], FRONT_URL)

    def test_ports_shows_service_and_exposure_health(self):
        self.manager.probe.side_effect = lambda hosts, port, path: hosts[0] if port == 8080 else None
        self.manager.state.live.return_value = {f"{KEY}/backend/http": {"url": BACK_URL}}
        [message] = list(self.manager.status({KEY: self.project}))
        self.assertIn("✅ بالا · backend:8080", message)
        self.assertIn(f"http:8080 · {BACK_URL}", message)
        self.assertIn("❌ ws:6001", message)
        self.assertIn("❌ پایین · front:5173", message)

    def test_tunnel_waits_for_both_log_signals(self):
        step = self.manager.step(KEY, self.front)
        owner = ProcessIdentity(81, "today", 81)
        proc = Mock(poll=Mock(return_value=None))
        logs = [f"cloudflared INF | {FRONT_URL} |", "Registered tunnel connection"]
        with (patch.object(self.manager, "start_detached", return_value=(proc, owner)),
              patch("claude_tg_bot.bot_projects.identity", return_value=owner),
              patch("claude_tg_bot.bot_projects.tail", side_effect=logs) as log_tail,
              patch("claude_tg_bot.bot_projects.time.sleep")):
            url, host = self.manager.ensure_tunnel(KEY, step, "::1", "http", self.front["expose"]["http"])
        self.assertEqual((url, host), (FRONT_URL, "::1"))
        self.assertEqual(log_tail.call_count, 2)
        self.assertEqual(self.manager.state.replace.call_args.args[1]["url"], FRONT_URL)

    def test_tunnel_resumes_pending_registration_after_reopening_state(self):
        with tempfile.TemporaryDirectory(dir=RELEASE_ROOT) as directory:
            owner = ProcessIdentity(81, "1000000000.000000", 81)
            state = ProjectState(directory, lookup={81: owner}.get)
            key = f"{KEY}/front/http"
            argv = ["/opt/homebrew/bin/cloudflared", "tunnel", "--no-autoupdate", "--http-host-header",
                    "localhost:5173", "--url", "http://[::1]:5173"]
            state.replace(key, {"project": KEY, "part": "front", "kind": "tunnel", "exposure": "http",
                                "url": None, "argv": argv, "pid": owner.pid, "pgid": owner.group,
                                "started": owner.started})
            self.manager.state = ProjectState(directory, lookup={81: owner}.get)
            step = self.manager.step(KEY, self.front)
            with (patch.object(self.manager, "start_detached") as start,
                  patch("claude_tg_bot.bot_projects.identity", return_value=owner),
                  patch("claude_tg_bot.bot_projects.tail", return_value=f"| {FRONT_URL} |\nRegistered tunnel connection")):
                self.assertEqual(self.manager.ensure_tunnel(KEY, step, "::1", "http", self.front["expose"]["http"]),
                                 (FRONT_URL, "::1"))
            start.assert_not_called()
            self.assertEqual(self.manager.state.read()[key]["url"], FRONT_URL)

    def test_preexisting_compose_containers_do_not_grant_down_ownership(self):
        step = self.manager.step(KEY, self.backend)
        record = {"project": KEY, "part": "backend", "role": "backend", "kind": "docker"}
        notes = []
        with (patch("claude_tg_bot.bot_projects.run_capture", return_value=Mock(returncode=0, stdout=OTHER_CONTAINER)),
              patch.object(self.manager, "blocking_command") as run):
            self.manager.start_docker(step, f"{KEY}/backend", record, None, {}, notes)
        run.assert_called_once_with(step, overrides={})
        self.manager.state.replace.assert_not_called()
        self.assertEqual(len(notes), 1)

    def test_docker_starts_when_websocket_is_missing_and_records_created_ids(self):
        step = self.manager.step(KEY, self.backend)
        self.manager.probe.side_effect = ["127.0.0.1", None, "127.0.0.1", "127.0.0.1", "127.0.0.1"]
        with (patch.object(self.manager, "compose_containers", side_effect=[set(), {OWNED_CONTAINER}]) as inspect,
              patch("claude_tg_bot.bot_projects.secrets.token_hex", return_value="b" * 32),
              patch.object(self.manager, "blocking_command") as run):
            self.assertEqual(self.manager.ensure_part(KEY, step, {}, {}, []), "127.0.0.1")
        self.assertEqual(run.call_args.args[0].command,
                         ["docker", "compose", "-p", COMPOSE_SCOPE, "up", "-d", "--no-recreate"])
        self.assertEqual(inspect.call_args.args[1], COMPOSE_SCOPE)
        self.assertEqual(self.manager.state.replace.call_args_list[0].args[1]["scope"], COMPOSE_SCOPE)
        self.assertEqual(self.manager.state.replace.call_args.args[1]["containers"], [OWNED_CONTAINER])

    def test_external_restart_requires_second_confirmation(self):
        with patch.object(State, "_load"):
            remote = bot.Bot(RELEASE_ROOT)
        remote.send, remote.edit = Mock(return_value=4), Mock()
        ui = remote.project_ui
        ui.projects = self.manager
        self.manager.profiles = Mock(return_value={KEY: self.project})
        step = self.manager.step(KEY, self.front)
        self.manager.up = Mock(return_value=RestartNeeded(step, "hash", None))
        remote.background = lambda chat, work, *args: work(*args)
        listener = (ProcessIdentity(81, "today", 81), "node dev")
        with (patch("claude_tg_bot.bot_project_ui.listening_process", return_value=listener), patch("os.kill") as kill,
              patch("claude_tg_bot.bot_projects.stop_owned") as stop):
            ui.run_up(7, KEY)
            button = remote.edit.call_args.args[-1]["inline_keyboard"][0][0]["callback_data"]
            remote.handle_callback(7, button)
            self.assertIn("node dev", remote.edit.call_args.args[2])
            self.assertIsNone(self.manager.up.call_args.kwargs["confirmed"])
            kill.assert_not_called()
            confirmation = remote.edit.call_args.args[-1]["inline_keyboard"][0][0]["callback_data"]
            remote.handle_callback(8, confirmation)
            self.assertIsNone(self.manager.up.call_args.kwargs["confirmed"])
            remote.handle_callback(7, confirmation)
            self.manager.up.assert_called_once()
            self.assertIn("Ctrl+C", remote.edit.call_args.args[2])
            self.assertEqual(remote.edit.call_args.args[-1]["inline_keyboard"][0][0]["text"], "🔁 دوباره /up")
            with self.assertRaises(ProjectFailure):
                self.manager.restart(KEY, RestartNeeded(step, "hash", None), listener)
            kill.assert_not_called()
            stop.assert_not_called()
        self.assertEqual(remote.send.call_args_list[0].args[0], 7)

    def test_repair_uses_new_session_current_settings_and_retry_button(self):
        with patch.object(State, "_load"):
            remote = bot.Bot(RELEASE_ROOT)
        remote.state.mode = "plan"
        remote.send, remote.submit = Mock(), Mock(return_value=1)
        remote.project_ui.projects = self.manager
        self.manager.profiles = Mock(return_value={KEY: self.project})
        self.backend["dir"] = RELEASE_ROOT
        step = self.manager.step(KEY, self.backend)
        self.assertEqual(remote.project_ui.repair(7, KEY, step, "full prompt"), 1)
        (turn,) = remote.submit.call_args.args
        self.assertEqual((turn.session.id, turn.required_cwd, turn.mode), (None, RELEASE_ROOT, "plan"))
        argv = claude_command("claude", "inbox", turn, turn.text, False)
        self.assertNotIn("--resume", argv)
        self.assertEqual(argv[-1], "full prompt")
        turn.on_finish()
        markup = remote.send.call_args.args[-1]
        self.assertEqual(markup["inline_keyboard"][0][0]["text"], "🔁 دوباره /up")

    def test_failed_up_offers_repair_and_submits_log_context_through_job_queue(self):
        with patch.object(State, "_load"):
            remote = bot.Bot(RELEASE_ROOT)
        remote.send, remote.edit, remote.submit = Mock(return_value=4), Mock(), Mock(return_value=1)
        remote.project_ui.projects = self.manager
        self.manager.profiles = Mock(return_value={KEY: self.project})
        self.backend["dir"] = RELEASE_ROOT
        step = self.manager.step(KEY, self.backend)
        self.manager.up = Mock(side_effect=ProjectFailure(step, "exit 23"))
        with patch("claude_tg_bot.bot_project_ui.build_prompt",
                   side_effect=partial(build_prompt, capture=Mock(return_value="diagnostic"),
                                       log_tail=Mock(return_value="last log line"))):
            remote.project_ui.run_up(7, KEY)
        message = remote.edit.call_args.args[2]
        self.assertIn("ناموفق بود", message)
        button = remote.edit.call_args.args[-1]["inline_keyboard"][0][0]
        self.assertEqual(button["text"], "🛠 بده به Claude تا درست کند")
        remote.handle_callback(7, button["callback_data"])
        remote.handle_callback(7, button["callback_data"])
        remote.submit.assert_called_once()
        turn = remote.submit.call_args.args[0]
        self.assertIn("last log line", turn.text)
        self.assertIn("exit 23", turn.text)

    def test_failed_down_offers_repair_and_returns_to_down_confirmation(self):
        with patch.object(State, "_load"):
            remote = bot.Bot(RELEASE_ROOT)
        remote.send, remote.edit, remote.submit = Mock(return_value=4), Mock(), Mock(return_value=1)
        remote.project_ui.projects = self.manager
        self.manager.profiles = Mock(return_value={KEY: self.project})
        self.backend["dir"] = RELEASE_ROOT
        step = self.manager.step(KEY, self.backend)
        self.manager.down = Mock(side_effect=ProjectFailure(step, "exit 23"))
        with patch("claude_tg_bot.bot_project_ui.build_prompt",
                   side_effect=partial(build_prompt, capture=Mock(return_value="diagnostic"),
                                       log_tail=Mock(return_value="stop log"))):
            remote.project_ui.run_down(7, KEY, "all")
        self.assertIn("متوقف کردن", remote.edit.call_args.args[2])
        button = remote.edit.call_args.args[-1]["inline_keyboard"][0][0]
        remote.handle_callback(7, button["callback_data"])
        turn = remote.submit.call_args.args[0]
        self.assertIn("stop log", turn.text)
        turn.on_finish()
        self.assertEqual(remote.send.call_args.args[-1]["inline_keyboard"][0][0]["text"], "🔁 دوباره /down")

    def test_new_routes_require_allowed_sender_and_chat(self):
        with patch.object(State, "_load"):
            remote = bot.Bot(RELEASE_ROOT)
        remote.project_ui = Mock()
        with patch.object(bot, "ALLOWED", "7"), patch.object(bot, "tg") as telegram:
            for cmd in ("/up", "/down", "/ports"):
                remote.dispatch({"message": {"chat": {"id": 7}, "from": {"id": 8}, "text": cmd}})
            remote.dispatch({"callback_query": {"id": "stolen", "from": {"id": 7},
                                                "message": {"chat": {"id": 8}}, "data": "pj:token"}})
            remote.project_ui.command.assert_not_called()
            remote.project_ui.callback.assert_not_called()
            telegram.assert_not_called()
            remote.dispatch({"message": {"chat": {"id": 7}, "from": {"id": 7},
                                         "text": "/up ../../bogus && arbitrary-command"}})
        remote.project_ui.command.assert_called_once_with(7, "up")


if __name__ == "__main__":
    unittest.main()
