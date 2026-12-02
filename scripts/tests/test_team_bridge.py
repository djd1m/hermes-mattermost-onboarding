"""Meaningful admission/recovery tests; no Hermes installation, network or credentials needed."""
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "team_bridge" / "dz_team_dispatch" / "bridge.py"
spec = importlib.util.spec_from_file_location("tested_team_bridge", SOURCE)
bridge = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = bridge
spec.loader.exec_module(bridge)
CHANNEL = "aaaaaaaaaaaaaaaaaaaaaaaaaa"
TARGETS = ("team-product", "team-research", "team-engineer", "team-reviewer", "team-knowledge", "team-publisher", "team-ops")
POLICY = bridge.Policy("my-coordinator", (CHANNEL,), TARGETS)


class Runtime:
    def __init__(self):
        self.value = bridge.Caller("my-coordinator", CHANNEL, "thread-1", "route-1", "session-1", "human-1", "post-1")

    def caller(self):
        return self.value


class Transport:
    def __init__(self):
        self.sent, self.receipts = [], {}
        self.raise_after_send = False

    def selfcheck(self):
        return {"ok": True}

    def owner(self, target):
        return {"canonical": True, "profile_home": "/profiles/" + target, "session_id": "canonical-1"}

    def send(self, target, owner, message, key, author):
        self.sent.append((target, owner, message, key, author))
        if self.raise_after_send:
            raise TimeoutError("possibly admitted")
        self.receipts[key] = {"status": "queued", "delivery_id": key}
        return self.receipts[key]

    def receipt(self, target, key, wait=0):
        return self.receipts.get(key)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime, self.transport = Runtime(), Transport()
        self.home = Path(self.tmp.name) / "profiles" / "my-coordinator"
        self.subject = bridge.Bridge(self.home, self.runtime, self.transport, POLICY)

    def tearDown(self):
        self.tmp.cleanup()

    def test_submit_once_and_replay_same_id(self):
        first = self.subject.dispatch("team-research", "Read-only task")
        again = self.subject.dispatch("team-research", "Read-only task")
        self.assertEqual(first["delivery_id"], again["delivery_id"])
        self.assertEqual(len(self.transport.sent), 1)
        self.assertFalse(first["ok"])
        self.assertFalse(first["completed"])
        self.assertEqual(first["state"], "queued")
        self.assertEqual(first["return_path"], "receipt_only")

    def test_transport_timeout_never_resends_on_retry_or_restart(self):
        self.transport.raise_after_send = True
        first = self.subject.dispatch("team-research", "Read-only task")
        restarted = bridge.Bridge(self.home, self.runtime, self.transport, POLICY)
        second = restarted.dispatch("team-research", "Read-only task")
        self.assertEqual(first["state"], "ambiguous")
        self.assertEqual(first["delivery_id"], second["delivery_id"])
        self.assertEqual(len(self.transport.sent), 1)

    def test_rephrasing_after_timeout_returns_existing_receipt_without_send(self):
        self.transport.raise_after_send = True
        first = self.subject.dispatch("team-research", "Read-only task")
        again = self.subject.dispatch("team-research", "Rephrased read-only task, please try again")
        self.assertEqual(again["delivery_id"], first["delivery_id"])
        self.assertEqual(again["error"], "pending_target_check_receipt")
        self.assertEqual(len(self.transport.sent), 1)

    def test_real_receipt_after_ambiguous_admission_is_recoverable(self):
        self.transport.raise_after_send = True
        result = self.subject.dispatch("team-research", "Read-only task")
        self.transport.receipts[result["delivery_id"]] = {"status": "settled", "reply": "Actual result"}
        got = self.subject.status(result["delivery_id"])
        self.assertTrue(got["completed"])
        self.assertEqual(got["reply"], "Actual result")
        self.assertEqual(got["error"], "")
        self.assertEqual(len(self.transport.sent), 1)

    def test_different_message_is_new_explicit_request(self):
        first = self.subject.dispatch("team-research", "Same text")
        self.runtime.value = bridge.Caller(**{**bridge.asdict(self.runtime.value), "message_id": "post-2"})
        second = self.subject.dispatch("team-research", "Same text")
        self.assertNotEqual(first["delivery_id"], second["delivery_id"])

    def test_unknown_remote_self_and_path_targets_are_refused(self):
        for target in ["my-coordinator", "cloudru", "../team-research", "remote/team-research", "team-research@host"]:
            with self.subTest(target=target), self.assertRaisesRegex(bridge.Refused, "target_not_allowed"):
                self.subject.dispatch(target, "task")
        self.assertFalse(self.transport.sent)

    def test_status_is_bound_to_original_actor_session_and_thread(self):
        result = self.subject.dispatch("team-research", "task")
        original = self.runtime.value
        for field in ["actor", "thread", "session_id", "session_key", "channel"]:
            self.runtime.value = bridge.Caller(**{**bridge.asdict(original), field: "another"})
            with self.subTest(field=field), self.assertRaisesRegex(bridge.Refused, "receipt_not_owned"):
                self.subject.status(result["delivery_id"])

    def test_later_message_in_same_owned_thread_reads_receipt(self):
        result = self.subject.dispatch("team-reviewer", "task")
        self.runtime.value = bridge.Caller(**{**bridge.asdict(self.runtime.value), "message_id": "newpost"})
        self.assertEqual(self.subject.status(result["delivery_id"])["state"], "queued")

    def test_output_is_bounded_and_not_sent_as_second_message(self):
        result = self.subject.dispatch("team-reviewer", "task")
        self.transport.receipts[result["delivery_id"]] = {"status": "settled", "reply": "x" * (bridge.MAX_REPLY + 1)}
        got = self.subject.status(result["delivery_id"], wait=1)
        self.assertEqual(len(got["reply"]), bridge.MAX_REPLY)
        self.assertTrue(got["truncated"])
        self.assertEqual(len(self.transport.sent), 1)
        self.assertEqual(self.transport.sent[0][-1]["id"], "bot:my-coordinator")

    def test_budget_and_file_permissions(self):
        for i in range(POLICY.max_pending):
            self.subject.dispatch(TARGETS[i], f"task-{i}")
        with self.assertRaisesRegex(bridge.Refused, "dispatch_budget_exhausted"):
            self.subject.dispatch("team-reviewer", "task-over-budget")
        self.assertEqual(self.subject.root.stat().st_mode & 0o777, 0o700)
        for path in self.subject.root.glob("*.json"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_terminal_receipt_releases_pending_budget(self):
        for i in range(POLICY.max_pending):
            got = self.subject.dispatch(TARGETS[i], f"task-{i}")
        self.transport.receipts[got["delivery_id"]] = {"status": "settled", "reply": "ok"}
        self.assertEqual(self.subject.dispatch("team-reviewer", "next")["state"], "queued")

    def test_ledger_symlink_and_invalid_id_refused(self):
        self.home.joinpath("runtime").mkdir(parents=True)
        self.subject.root.symlink_to(self.tmp.name, target_is_directory=True)
        with self.assertRaisesRegex(bridge.Refused, "unsafe_ledger_path"):
            self.subject.dispatch("team-research", "task")

    def test_caller_refusal_has_no_transport_side_effect(self):
        self.runtime.caller = lambda: (_ for _ in ()).throw(bridge.Refused("bad_context"))
        with self.assertRaisesRegex(bridge.Refused, "bad_context"):
            self.subject.dispatch("team-research", "task")
        self.assertFalse(self.transport.sent)
        self.assertFalse(self.subject.root.exists())


class NativeContextTests(unittest.TestCase):
    """Prove identity comes from gateway-owned objects, not tool arguments or env labels."""
    def setUp(self):
        self.home = Path("/opt/data/profiles/my-coordinator")
        self.values = {"HERMES_SESSION_PLATFORM": "mattermost", "HERMES_SESSION_CHAT_ID": CHANNEL,
                       "HERMES_SESSION_PROFILE": "my-coordinator", "HERMES_SESSION_ACTOR_ID": "human-1",
                       "HERMES_SESSION_THREAD_ID": "thread-1", "HERMES_SESSION_KEY": "route-1", "HERMES_SESSION_ID": "sid"}
        self.scope = SimpleNamespace(home=str(self.home))
        class MessageEvent:
            pass
        self.event_class = MessageEvent
        self.event = MessageEvent()
        self.event.internal, self.event._gateway_accepted = False, True
        self.event.source = SimpleNamespace(platform=SimpleNamespace(value="mattermost"), chat_id=CHANNEL,
                                            thread_id="thread-1", user_id="human-1", is_bot=False)
        self.event.user_id, self.event.message_id = "human-1", "actual-post"
        self.event.raw_message = {"id": "actual-post", "user_id": "human-1", "channel_id": CHANNEL}
        self.event.allow_gateway_control, self.event.edit_revision = True, None
        self.child, self.fork = False, ""
        class TurnScope(SimpleNamespace):
            pass
        self.turn_scope = TurnScope(agent=str(self.home), session="sid", turn="native-claim",
                                    fence=SimpleNamespace(epoch=2, generation=3))
        self.native_execution = True
        self.native_source = {"platform": "mattermost", "chat_id": CHANNEL, "thread_id": "thread-1",
                              "user_id": "human-1", "profile": "my-coordinator", "is_bot": False}
        self.native_event = {"user_id": "human-1", "message_id": "actual-post", "allow_gateway_control": True}
        self.envelope = {"route": "route-1", "source": self.native_source, "event": self.native_event}
        self.row = SimpleNamespace(status="started", owner_epoch=2, generation=3, target_session_id="sid",
                                   payload={"native_text_v1": self.envelope})
        self.authority = SimpleNamespace(profile_id=str(self.home), logical_owner=lambda sid: sid,
                persistence=SimpleNamespace(admissions=SimpleNamespace(get=lambda **kw: self.row if kw == {"admission_id": "native-claim"} else None)))
        modules = {name: ModuleType(name) for name in ["hermes_scope", "gateway", "gateway.session_context",
                   "gateway.platforms", "gateway.platforms.event", "hermes_cli", "hermes_cli.plugin_session", "gateway.session_ingress"]}
        modules["hermes_scope"].current_state = lambda: self.scope
        modules["hermes_scope"].current_scope = lambda: self.turn_scope
        modules["hermes_scope"].TurnScope = TurnScope
        modules["gateway.session_ingress"].executing_admission = SimpleNamespace(get=lambda: self.native_execution)
        modules["gateway.session_context"].bound_session_env = lambda key: self.values.get(key, "")
        modules["gateway.session_context"]._SESSION_TURN_EVENT = SimpleNamespace(get=lambda: self.event)
        modules["gateway.platforms.event"].MessageEvent = MessageEvent
        modules["hermes_cli.plugin_session"].in_delegated_child = lambda **kw: self.child
        modules["hermes_cli.plugin_session"].fork_origin = lambda: self.fork
        modules["hermes_cli.plugin_session"]._turn_authority = lambda: self.authority
        self.patch = patch.dict(sys.modules, modules)
        self.patch.start()
        self.runtime = bridge.NativeRuntime(SimpleNamespace(_manager=SimpleNamespace(home_path=self.home)), POLICY)

    def tearDown(self):
        self.patch.stop()

    def test_accept_only_real_admitted_bound_mattermost_event(self):
        got = self.runtime.caller()
        self.assertEqual(got.message_id, "actual-post")
        self.assertEqual(got.actor, "human-1")
        self.assertEqual(got.thread, "thread-1")

    def test_explicit_generic_profile_and_channel_work_without_code_change(self):
        policy = bridge.Policy("coordinator-two", ("x" * 26,), ("research-two",))
        self.home = Path("/opt/data/profiles/coordinator-two")
        self.scope.home = str(self.home)
        self.turn_scope.agent = str(self.home)
        self.authority.profile_id = str(self.home)
        self.native_source.update(profile="coordinator-two", chat_id="x" * 26)
        self.values["HERMES_SESSION_PROFILE"] = "coordinator-two"
        self.values["HERMES_SESSION_CHAT_ID"] = "x" * 26
        self.event.source.chat_id = "x" * 26
        self.event.raw_message["channel_id"] = "x" * 26
        runtime = bridge.NativeRuntime(SimpleNamespace(_manager=SimpleNamespace(home_path=self.home)), policy)
        got = runtime.caller()
        self.assertEqual(got.profile, "coordinator-two")
        self.assertEqual(got.channel, "x" * 26)

    def test_forged_environment_does_not_authorize_unbound_context(self):
        self.values.clear()
        with patch.dict("os.environ", {"HERMES_SESSION_PLATFORM": "mattermost", "HERMES_SESSION_PROFILE": "my-coordinator",
                                       "HERMES_SESSION_CHAT_ID": CHANNEL}):
            with self.assertRaises(bridge.Refused):
                self.runtime.caller()

    def test_wrong_profile_channel_actor_and_platform_refused(self):
        for key in ["HERMES_SESSION_PLATFORM", "HERMES_SESSION_CHAT_ID", "HERMES_SESSION_PROFILE", "HERMES_SESSION_ACTOR_ID"]:
            original = self.values[key]
            self.values[key] = "wrong"
            with self.subTest(key=key), self.assertRaises(bridge.Refused):
                self.runtime.caller()
            self.values[key] = original

    def test_native_mattermost_post_identity_and_bot_props_checked(self):
        original = dict(self.event.raw_message)
        for field in ["id", "user_id", "channel_id"]:
            self.event.raw_message = {**original, field: "forged"}
            with self.subTest(field=field), self.assertRaisesRegex(bridge.Refused, "raw_mattermost_identity_required"):
                self.runtime.caller()
        self.event.raw_message = {**original, "props": {"from_bot": "true"}}
        with self.assertRaisesRegex(bridge.Refused, "bot_event_forbidden"):
            self.runtime.caller()
        self.event.raw_message = original
        self.event.source.is_bot = True
        with self.assertRaisesRegex(bridge.Refused, "bot_event_forbidden"):
            self.runtime.caller()

    def test_synthetic_unadmitted_bot_cron_and_nested_contexts_refused(self):
        for obj, attr, value in [(self.event, "internal", True), (self, "native_execution", False),
                                 (self.event, "raw_message", {"is_bot": True}),
                                 (self.event, "allow_gateway_control", False),
                                 (self, "child", True), (self, "fork", "side_question"),
                                 (self.scope, "home", "/opt/data/profiles/team-ops")]:
            original = getattr(obj, attr)
            setattr(obj, attr, value)
            with self.subTest(attr=attr), self.assertRaises(bridge.Refused):
                self.runtime.caller()
            setattr(obj, attr, original)
        self.values["HERMES_CRON_SESSION"] = "1"
        with self.assertRaises(bridge.Refused):
            self.runtime.caller()

    def test_restored_native_event_has_no_adapter_marker_or_raw_post(self):
        # Regression: execute_admission restores these exact defaults from native_text_v1.
        self.event._gateway_accepted = False
        self.event.raw_message = None
        caller = self.runtime.caller()
        self.assertEqual(caller.actor, "human-1")
        self.assertEqual(caller.message_id, "actual-post")

    def test_real_native_codec_sender_lives_on_source_when_event_user_is_none(self):
        # Observed in the failed live MM turn: the codec preserves event.user_id=None;
        # the authenticated source still carries the human sender, not model input.
        self.event._gateway_accepted = False
        self.event.raw_message = None
        self.event.user_id = None
        self.native_event["user_id"] = None
        self.assertEqual(self.runtime.caller().actor, "human-1")
        self.native_source["user_id"] = "different-human"
        with self.assertRaisesRegex(bridge.Refused, "native_admission_identity_mismatch"):
            self.runtime.caller()
        self.native_source["user_id"] = "human-1"
        self.event.source.user_id = "different-human"
        with self.assertRaisesRegex(bridge.Refused, "trusted_actor_required"):
            self.runtime.caller()

    def test_adapter_marker_and_raw_post_cannot_replace_current_claim(self):
        self.row = None
        with self.assertRaisesRegex(bridge.Refused, "native_admission_claim_required"):
            self.runtime.caller()

    def test_claim_fence_status_owner_and_profile_are_enforced(self):
        cases = [(self.row, "status", "terminal"), (self.row, "owner_epoch", 99),
                 (self.row, "generation", 99), (self.row, "target_session_id", "another-session"),
                 (self.authority, "profile_id", "/another-profile"), (self.turn_scope, "agent", "/another-profile")]
        for obj, key, value in cases:
            old = getattr(obj, key)
            setattr(obj, key, value)
            with self.subTest(field=key), self.assertRaises(bridge.Refused):
                self.runtime.caller()
            setattr(obj, key, old)

    def test_current_row_must_be_native_human_mattermost_with_exact_identity(self):
        cases = [(self.envelope, "route", "another-route"), (self.native_source, "platform", "local"),
                 (self.native_source, "chat_id", "another-channel"), (self.native_source, "thread_id", "another-thread"),
                 (self.native_source, "profile", "another-profile"), (self.native_source, "is_bot", True),
                 (self.native_event, "user_id", "another-human"), (self.native_event, "message_id", "another-post"),
                 (self.native_event, "allow_gateway_control", False)]
        for obj, key, value in cases:
            old = obj[key]
            obj[key] = value
            with self.subTest(field=key), self.assertRaises(bridge.Refused):
                self.runtime.caller()
            obj[key] = old
        self.envelope["automation"] = {}
        with self.assertRaisesRegex(bridge.Refused, "native_mattermost_admission_required"):
            self.runtime.caller()
        self.row.payload = {"text": "viewer input"}
        with self.assertRaisesRegex(bridge.Refused, "native_mattermost_admission_required"):
            self.runtime.caller()

    def test_denial_diagnostics_contain_only_boolean_facts(self):
        self.row.generation = 99
        try:
            self.runtime.caller()
        except bridge.Refused as exc:
            self.assertTrue(exc.diagnostic)
            self.assertTrue(all(isinstance(value, bool) for value in exc.diagnostic.values()))
            self.assertNotIn("human-1", json.dumps(exc.diagnostic))
        else:
            self.fail("stale claim accepted")


class PolicyTests(unittest.TestCase):
    def test_generic_new_coordinator_has_no_builtin_team(self):
        p = bridge.Policy("another-coordinator", ("x" * 26,), ("research-two", "review-two"), 2)
        self.assertEqual(p.caller_profile, "another-coordinator")
        self.assertEqual(p.targets, ("research-two", "review-two"))

    def test_paths_urls_self_duplicates_and_invalid_channels_refused(self):
        for targets in [("../escape",), ("https://host",), ("peer/agent",), ("my-coordinator",), ("a", "a")]:
            with self.subTest(targets=targets), self.assertRaises(bridge.Refused):
                bridge.Policy("my-coordinator", (CHANNEL,), targets)
        for channels in [(), ("not-a-channel-id",), (CHANNEL, CHANNEL)]:
            with self.subTest(channels=channels), self.assertRaises(bridge.Refused):
                bridge.Policy("my-coordinator", channels, ("team-research",))
        for profile in ["../escape", "https://host", "", None]:
            with self.subTest(profile=profile), self.assertRaises(bridge.Refused):
                bridge.Policy(profile, (CHANNEL,), ("team-research",))


class InstallerTests(unittest.TestCase):
    def setUp(self):
        source = SOURCE.parent.parent / "install.py"
        spec = importlib.util.spec_from_file_location("tested_team_installer", source)
        self.installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.installer)
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "profiles/coordinator-two"
        self.home.mkdir(parents=True)
        for name in ["research-two", "review-two"]:
            (self.home.parent / name).mkdir()
        self.original = {"platform_toolsets": {"cli": ["terminal"]}, "agent": {"reasoning_effort": "high"},
                         "plugins": {"entries": {"existing": {"enabled": True}}}}
        self.current = json.loads(json.dumps(self.original))
        self.config = self.home / "config.yaml"
        self.config.write_text(json.dumps(self.current))
        self.policy = {"caller_profile": "coordinator-two", "channel_ids": [CHANNEL], "targets": ["research-two", "review-two"]}
        self.fail_write = False
        modules = {name: ModuleType(name) for name in ["hermes_constants", "hermes_cli", "hermes_cli.config", "hermes_cli.tools_config", "hermes_cli.plugins_cmd"]}
        modules["hermes_constants"].set_hermes_home_override = lambda home: object()
        modules["hermes_constants"].reset_hermes_home_override = lambda token: None
        cfg = modules["hermes_cli.config"]
        cfg.get_config_path = lambda: self.config
        cfg.read_user_config_raw = lambda path: json.loads(json.dumps(self.current))
        cfg.load_config_readonly = lambda: json.loads(json.dumps(self.current))
        def write(path, data):
            if self.fail_write:
                raise ValueError("simulated write refusal")
            self.current = json.loads(json.dumps(data))
            path.write_text(json.dumps(data))
        cfg.atomic_config_write = write
        cfg.atomic_config_replace = write
        self.admissions = []
        self.admission_failure = False
        def activate(key, *, enable):
            self.admissions.append((key, enable))
            if self.admission_failure:
                raise ValueError("simulated PM admission refusal")
            plugins = self.current.setdefault("plugins", {})
            before = list(plugins.get("enabled", []))
            plugins["enabled"] = list(dict.fromkeys([*before, key]))
            plugins["disabled"] = [name for name in plugins.get("disabled", []) if name != key]
            self.config.write_text(json.dumps(self.current))
            return before != plugins["enabled"]
        modules["hermes_cli.plugins_cmd"]._activate_key = activate
        modules["hermes_cli.tools_config"]._get_platform_tools = lambda cfg, platform, **kw: ["terminal", "delegation"]
        self.patch = patch.dict(sys.modules, modules)
        self.patch.start()
        self.compat = patch.object(self.installer, "_compatibility", return_value=None)
        self.compat.start()
        self.activation = patch.object(self.installer, "activate_selected_profile", return_value={"state": "configured_activation_pending", "reason": "test_gateway_absent"})
        self.activation_mock = self.activation.start()

    def tearDown(self):
        self.activation.stop()
        self.compat.stop()
        self.patch.stop()
        self.tmp.cleanup()

    def test_generic_install_preserves_config_and_reports_activation_pending(self):
        result = self.installer.install(self.home, SOURCE.parent, self.policy)
        self.assertEqual(result["state"], "configured_activation_pending")
        self.activation_mock.assert_called_once_with(self.home)
        self.assertFalse(result["live_task_tested"])
        self.assertTrue(result["native_plugin_admitted"])
        self.assertEqual(self.admissions, [("dz_team_dispatch", True)])
        self.assertIn("dz_team_dispatch", self.current["plugins"]["enabled"])
        self.assertEqual(self.current["agent"], self.original["agent"])
        self.assertTrue(self.current["plugins"]["entries"]["existing"]["enabled"])
        settings = self.current["plugins"]["entries"]["dz_team_dispatch"]["settings"]
        self.assertEqual(settings["coordinator_profile"], "coordinator-two")
        self.assertEqual(settings["targets"], self.policy["targets"])
        self.assertEqual(self.current["platform_toolsets"]["mattermost"], ["terminal", "delegation", "dz_team_dispatch"])
        self.assertTrue((Path(result["backup"]) / "config.yaml").is_file())
        self.assertTrue((self.home / "skills/dz-team-dispatch/SKILL.md").is_file())

    def test_config_failure_restores_existing_plugin_and_skill(self):
        plugin = self.home / "plugins/dz_team_dispatch"
        skill = self.home / "skills/dz-team-dispatch"
        for directory in [plugin, skill]:
            directory.mkdir(parents=True)
            (directory / "previous.txt").write_text("old local version")
        self.fail_write = True
        with self.assertRaisesRegex(ValueError, "simulated write refusal"):
            self.installer.install(self.home, SOURCE.parent, self.policy)
        self.assertEqual((plugin / "previous.txt").read_text(), "old local version")
        self.assertEqual((skill / "previous.txt").read_text(), "old local version")
        self.assertEqual(self.current, self.original)

    def test_native_set_toolsets_preserved_in_stable_order(self):
        for container in [set, frozenset]:
            with self.subTest(container=container.__name__):
                sys.modules["hermes_cli.tools_config"]._get_platform_tools = lambda cfg, platform, **kw: container(["terminal", "delegation"])
                self.installer.install(self.home, SOURCE.parent, self.policy)
                self.assertEqual(self.current["platform_toolsets"]["mattermost"], ["delegation", "terminal", "dz_team_dispatch"])

    def test_native_admission_refusal_restores_config_and_package(self):
        self.admission_failure = True
        with self.assertRaisesRegex(ValueError, "PM admission refusal"):
            self.installer.install(self.home, SOURCE.parent, self.policy)
        self.assertEqual(self.current, self.original)
        self.assertFalse((self.home / "plugins/dz_team_dispatch").exists())
        self.assertEqual(self.admissions, [("dz_team_dispatch", True)])

    def test_partial_native_publication_keeps_package_for_manual_recovery(self):
        def partial(key, *, enable):
            self.current["plugins"]["enabled"] = [key]
            self.config.write_text(json.dumps(self.current))
            raise TimeoutError("native outcome ambiguous")
        sys.modules["hermes_cli.plugins_cmd"]._activate_key = partial
        with self.assertRaisesRegex(RuntimeError, "manual_rollback_backup"):
            self.installer.install(self.home, SOURCE.parent, self.policy)
        self.assertIn("dz_team_dispatch", self.current["plugins"]["enabled"])
        self.assertTrue((self.home / "plugins/dz_team_dispatch/bridge.py").is_file())
        self.assertTrue(list((self.home / "runtime").glob("dz-team-install-backup-*/config.yaml")))

    def test_invalid_or_nonlocal_targets_refused_before_mutation(self):
        for target in ["missing-profile", "../escape", "https://host", "coordinator-two"]:
            with self.subTest(target=target), self.assertRaises(ValueError):
                self.installer.install(self.home, SOURCE.parent, {**self.policy, "targets": [target]})
        self.assertFalse((self.home / "runtime").exists())

    def test_host_isolation_fails_closed_before_files(self):
        self.current["plugins"]["isolation"] = "host"
        with self.assertRaisesRegex(ValueError, "host_isolation"):
            self.installer.install(self.home, SOURCE.parent, self.policy)
        self.assertFalse((self.home / "plugins/dz_team_dispatch").exists())


class ActivationTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("tested_activation_installer", SOURCE.parent.parent / "install.py")
        self.installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.installer)
        self.calls = []
        self.answer = {"reloaded": True}
        self.inventory = {"plugins": [{"key": "dz_team_dispatch", "enabled": True, "tools": 2, "error": ""}],
                          "toolsets": [{"key": "dz_team_dispatch"}]}
        self.modules = {name: ModuleType(name) for name in ["hermes_cli", "hermes_cli.plugins_activation", "tools", "tools.bot_live_delivery"]}
        self.modules["hermes_cli.plugins_activation"].reload_running_gateway = lambda: self.answer
        def rpc(home, method, params):
            self.calls.append((home, method, params))
            return self.inventory
        self.modules["tools.bot_live_delivery"]._authority_rpc = rpc
        self.patch = patch.dict(sys.modules, self.modules)
        self.patch.start()
        self.home = Path("/selected/profiles/coordinator")

    def tearDown(self):
        self.patch.stop()

    def test_live_registration_verified_without_task_or_restart(self):
        result = self.installer.activate_selected_profile(self.home)
        self.assertEqual(result["state"], "plugin_active_tools_next_session")
        self.assertTrue(result["gateway_registration_verified"])
        self.assertEqual(self.calls, [(self.home, "plugins.list", {})])

    def test_no_gateway_keeps_saved_configuration_pending(self):
        self.answer = None
        result = self.installer.activate_selected_profile(self.home)
        self.assertEqual(result["state"], "configured_activation_pending")
        self.assertFalse(result["tools_next_session"])
        self.assertFalse(self.calls)

    def test_discovered_but_disabled_plugin_is_not_active(self):
        self.inventory["plugins"][0].update(enabled=False, tools=0, error="not enabled")
        result = self.installer.activate_selected_profile(self.home)
        self.assertEqual(result["state"], "configured_activation_pending")
        self.assertFalse(result["gateway_registration_verified"])

    def test_unknown_rpc_outcome_is_not_rolled_back_or_retried(self):
        self.modules["tools.bot_live_delivery"]._authority_rpc = lambda *a: (_ for _ in ()).throw(TimeoutError())
        result = self.installer.activate_selected_profile(self.home)
        self.assertEqual(result["state"], "configured_activation_pending")
        self.assertTrue(result["gateway_reloaded"])
        self.assertEqual(result["reason"], "activation_result_unknown_check_gateway")


if __name__ == "__main__":
    unittest.main()
