"""Проверки границ: отсутствие записей при диагностике, секреты и выбор среды."""

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mm_api
import onboard
import runtime_probe

BOT = "b" * 26
CHANNEL = "c" * 26
TEAM = "t" * 26


class StubAPI(mm_api.Mattermost):
    def __init__(self, replies):
        super().__init__("https://chat.example.test", "SECRET_VALUE")
        self.replies, self.calls = replies, []

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        result = self.replies.get((method, path), mm_api.SafeError("HTTP 403"))
        if isinstance(result, Exception):
            raise result
        return result


class APITests(unittest.TestCase):
    def test_https_only_and_no_url_secrets(self):
        for value in ("http://chat.example.test", "https://user:pass@chat.example.test", "https://chat.example.test/?token=secret", "https://chat.example.test/api"):
            with self.subTest(value=value), self.assertRaises(mm_api.SafeError):
                mm_api.server_url(value)
        self.assertEqual(mm_api.server_url("https://chat.example.test/"), "https://chat.example.test")

    def test_redirect_never_forwards_authorization(self):
        req = urllib.request.Request("https://chat.example.test/api/v4/users/me", headers={"Authorization": "Bearer SECRET"})
        with self.assertRaises(mm_api.SafeError) as e:
            mm_api.NoRedirect().redirect_request(req, None, 302, "Found", {}, "https://evil.test")
        self.assertNotIn("SECRET", str(e.exception))

    def test_http_error_body_is_not_exposed(self):
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.HTTPError("https://chat.example.test", 401, "SECRET_IN_REASON", {}, io.BytesIO(b"SECRET_IN_BODY"))
        with self.assertRaises(mm_api.SafeError) as e:
            mm_api.Mattermost("https://chat.example.test", "SECRET_TOKEN", opener=opener).request("GET", "/users/me")
        self.assertEqual(str(e.exception), "Mattermost API: HTTP 401")

    def test_wrong_bot_identity_fails_before_mutation(self):
        api = StubAPI({("GET", "/users/me"): {"id": BOT, "username": "other", "is_bot": True}})
        with self.assertRaises(mm_api.SafeError):
            api.identity("expected")
        self.assertEqual([x[0] for x in api.calls], ["GET"])

    def test_human_token_rejected(self):
        api = StubAPI({("GET", "/users/me"): {"id": BOT, "username": "human", "is_bot": False}})
        with self.assertRaises(mm_api.SafeError):
            api.identity()

    def test_diagnose_missing_membership_never_posts(self):
        api = StubAPI({("GET", "/channels/" + CHANNEL): {"team_id": TEAM, "name": "dedicated", "type": "P"},
                       ("GET", "/teams/" + TEAM + "/members/" + BOT): {"user_id": BOT}})
        report = api.channel_membership(CHANNEL, BOT, apply=False)
        self.assertFalse(report["member"])
        self.assertTrue(all(call[0] == "GET" for call in api.calls))

    def test_missing_team_never_attempts_elevation(self):
        api = StubAPI({("GET", "/channels/" + CHANNEL): {"team_id": TEAM}})
        with self.assertRaises(mm_api.SafeError):
            api.channel_membership(CHANNEL, BOT, apply=True)
        self.assertTrue(all(call[0] == "GET" for call in api.calls))

    def test_dm_cannot_be_designated_channel(self):
        api = StubAPI({("GET", "/channels/" + CHANNEL): {"team_id": "", "type": "D"}})
        with self.assertRaises(mm_api.SafeError):
            api.channel_membership(CHANNEL, BOT, apply=True)

    def test_apply_adds_only_selected_bot_and_channel(self):
        api = StubAPI({("GET", "/channels/" + CHANNEL): {"team_id": TEAM},
                       ("GET", "/teams/" + TEAM + "/members/" + BOT): {"user_id": BOT},
                       ("POST", "/channels/" + CHANNEL + "/members"): {"user_id": BOT}})
        original = api.request
        def request(method, path, body=None):
            result = original(method, path, body)
            if method == "POST":
                api.replies[("GET", "/channels/" + CHANNEL + "/members/" + BOT)] = {"user_id": BOT}
            return result
        api.request = request
        self.assertTrue(api.channel_membership(CHANNEL, BOT, apply=True)["joined"])
        writes = [c for c in api.calls if c[0] != "GET"]
        self.assertEqual(writes, [("POST", "/channels/" + CHANNEL + "/members", {"user_id": BOT})])


class RuntimeWriteTests(unittest.TestCase):
    def test_plugin_entry_alone_is_not_native_activation(self):
        cfg = {"plugins": {"entries": {"dz_team_dispatch": {"enabled": True, "settings": {"enabled": True}}}}}
        result = runtime_probe.delegation_config_state(cfg, True)
        self.assertTrue(result["team_bridge_entry_enabled"])
        self.assertTrue(result["team_bridge_policy_enabled"])
        self.assertFalse(result["team_bridge_native_allowlisted"])
        self.assertFalse(result["team_bridge_config_enabled"])
        self.assertEqual(result["live_registration"], "not_verified")
        self.assertEqual(result["authority_rpc"], "not_verified")

    def test_native_allowlist_and_policy_still_do_not_prove_live_rpc(self):
        cfg = {"plugins": {"enabled": ["other", "dz_team_dispatch"],
                           "entries": {"dz_team_dispatch": {"enabled": True, "settings": {"enabled": True}}}}}
        result = runtime_probe.delegation_config_state(cfg, True)
        self.assertTrue(result["team_bridge_config_enabled"])
        self.assertTrue(result["team_bridge_native_allowlisted"])
        self.assertEqual(result["authority_rpc"], "not_verified")
        self.assertEqual(result["cross_bot_acceptance"], "not_verified")
        cfg["plugins"]["disabled"] = ["dz_team_dispatch"]
        self.assertFalse(runtime_probe.delegation_config_state(cfg, True)["team_bridge_config_enabled"])

    def test_invalid_or_incomplete_plugin_config_fails_closed(self):
        for cfg in ({}, {"plugins": {"enabled": True}}, {"plugins": {"entries": []}},
                    {"plugins": {"enabled": ["dz_team_dispatch"], "entries": {"dz_team_dispatch": {"enabled": True}}}}):
            with self.subTest(cfg=cfg):
                self.assertFalse(runtime_probe.delegation_config_state(cfg, True)["team_bridge_config_enabled"])

    def test_active_turn_count_uses_entries_not_wrapper_keys(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "active.json"
            for value, expected in (({"entries": []}, 0), ({"entries": {}}, 0),
                                    ({"entries": [{"id": "one"}, {"id": "two"}]}, 2),
                                    ({"entries": {"one": {"id": "one"}}}, 1)):
                with self.subTest(value=value):
                    p.write_text(json.dumps(value))
                    self.assertEqual(runtime_probe.active_turn_count(p), expected)

    def test_unknown_active_turn_schema_is_not_idle(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "active.json"
            self.assertIsNone(runtime_probe.active_turn_count(p))
            for value in ({}, [], {"entries": None}, {"entries": "empty"}, {"entries": [False]}, {"entries": {"one": "unknown"}}):
                with self.subTest(value=value):
                    p.write_text(json.dumps(value))
                    self.assertIsNone(runtime_probe.active_turn_count(p))
            p.write_text("{broken")
            self.assertIsNone(runtime_probe.active_turn_count(p))

    def test_packaged_launcher_absolute_python_is_detected_without_execution(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            source = home / "hermes-agent"
            launcher = source / ".hermes/bin/hermes"
            launcher.parent.mkdir(parents=True)
            managed = home / "tools/python-managed/bin/python3"
            managed.parent.mkdir(parents=True)
            managed.write_text("never execute in inventory")
            launcher.write_text('#!/bin/sh\nexec ' + str(managed) + ' -I -c "trusted bootstrap" "$@"\n')
            self.assertEqual(runtime_probe.select_python(home, source), str(managed))

    def test_shell_variables_in_launcher_are_never_evaluated(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            source = home / "hermes-agent"
            launcher = source / ".hermes/bin/hermes"
            launcher.parent.mkdir(parents=True)
            launcher.write_text('#!/bin/sh\nexec "$UNTRUSTED_PYTHON" -c "whatever"\n')
            managed = home / "tools/python-one/bin/python3"
            managed.parent.mkdir(parents=True)
            managed.touch()
            self.assertEqual(runtime_probe.select_python(home, source), str(managed))

    def test_multiline_shell_c_payload_does_not_break_inventory(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            source = home / "hermes-agent"
            launcher = source / ".hermes/bin/hermes"
            launcher.parent.mkdir(parents=True)
            managed = home / "tools/python-managed/bin/python3"
            managed.parent.mkdir(parents=True)
            managed.touch()
            launcher.write_text('#!/bin/sh\nexec ' + str(managed) + " -I -c '\nimport sys\n' \"$@\"\n")
            self.assertEqual(runtime_probe.select_python(home, source), str(managed))

    def test_unparseable_exec_line_is_skipped_without_guessing(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            source = home / "hermes-agent"
            launcher = source / ".hermes/bin/hermes"
            launcher.parent.mkdir(parents=True)
            launcher.write_text('#!/bin/sh\nexec "unterminated\n')
            self.assertEqual(runtime_probe.select_python(home, source), sys.executable)

    def test_multiple_managed_pythons_are_not_guessed(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            for name in ("one", "two"):
                p = home / ("tools/python-" + name + "/bin/python3")
                p.parent.mkdir(parents=True)
                p.touch()
            self.assertIsNone(runtime_probe.select_python(home, None))

    def test_existing_token_never_sent_to_changed_endpoint(self):
        scope = {"MATTERMOST_URL": "https://trusted.test", "MATTERMOST_TOKEN": "SAVED_SECRET"}
        for request in ({"url": "https://other.test"}, {"url": "https://other.test", "token": ""}):
            with self.assertRaises(mm_api.SafeError) as e:
                runtime_probe.resolve_credentials(request, scope)
            self.assertNotIn("SAVED_SECRET", str(e.exception))
        self.assertEqual(runtime_probe.resolve_credentials({"url": "https://trusted.test/"}, scope), ("https://trusted.test/", "SAVED_SECRET"))
        self.assertEqual(runtime_probe.resolve_credentials({"url": "https://other.test", "token": "NEW"}, scope), ("https://other.test", "NEW"))

    def test_existing_token_unknown_origin_is_not_transmitted(self):
        with self.assertRaises(mm_api.SafeError):
            runtime_probe.resolve_credentials({"url": "https://other.test"}, {"MATTERMOST_TOKEN": "SECRET"})

    def test_merge_preserves_existing_channels_deduplicated(self):
        self.assertEqual(runtime_probe.merge_channels("a,b,a", "b"), "a,b")
        self.assertEqual(runtime_probe.merge_channels("a,b", CHANNEL), "a,b," + CHANNEL)

    def test_new_setter_signature_and_private_backup(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            (home / ".env").write_text("UNRELATED=keep\n")
            calls = []
            class Config:
                _env_write_lock = staticmethod(lambda p: contextlib.nullcontext())
                @staticmethod
                def save_env_value(key, value, env_path=None):
                    calls.append((key, value, env_path))
                    with env_path.open("a") as f:
                        f.write(key + "=" + value + "\n")
            result = runtime_probe.set_values(Config, home, {"MATTERMOST_REPLY_MODE": "thread"})
            self.assertEqual(calls, [("MATTERMOST_REPLY_MODE", "thread", home / ".env")])
            self.assertEqual(Path(result["backup"]).read_text(), "UNRELATED=keep\n")
            self.assertEqual(Path(result["backup"]).stat().st_mode & 0o777, 0o600)
            self.assertEqual((home / ".mattermost-onboarding-backups").stat().st_mode & 0o777, 0o700)

    def test_old_setter_signature_uses_only_selected_profile(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            (home / ".env").write_text("OTHER=value\n")
            calls = []
            class Config:
                _env_write_lock = staticmethod(lambda p: contextlib.nullcontext())
                get_env_path = staticmethod(lambda: home / ".env")
                save_env_value = staticmethod(lambda key, value: calls.append((key, value)))
            runtime_probe.set_values(Config, home, {"MATTERMOST_REPLY_MODE": "thread"})
            self.assertEqual(calls, [("MATTERMOST_REPLY_MODE", "thread")])

    def test_old_setter_wrong_home_refused(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            p = home / ".env"
            p.write_text("SECRET=unchanged\n")
            class Config:
                _env_write_lock = staticmethod(lambda p: contextlib.nullcontext())
                get_env_path = staticmethod(lambda: Path("/wrong/profile/.env"))
                save_env_value = mock.Mock()
            with self.assertRaises(mm_api.SafeError):
                runtime_probe.set_values(Config, home, {"MATTERMOST_REPLY_MODE": "thread"})
            Config.save_env_value.assert_not_called()
            self.assertEqual(p.read_text(), "SECRET=unchanged\n")

    def test_partial_write_restores_original(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            p = home / ".env"
            p.write_text("SECRET=original\n")
            class Config:
                _env_write_lock = staticmethod(lambda p: contextlib.nullcontext())
                @staticmethod
                def save_env_value(key, value, env_path=None):
                    env_path.write_text("PARTIAL=changed\n")
                    if key == "second":
                        raise RuntimeError("SECRET exception")
            with self.assertRaises(mm_api.SafeError) as e:
                runtime_probe.set_values(Config, home, {"first": "1", "second": "2"})
            self.assertEqual(p.read_text(), "SECRET=original\n")
            self.assertNotIn("SECRET", str(e.exception))

    def test_env_symlink_refused(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            target = home / "unrelated"
            target.write_text("preserve")
            (home / ".env").symlink_to(target)
            with self.assertRaises(mm_api.SafeError):
                runtime_probe.set_values(object(), home, {})
            self.assertEqual(target.read_text(), "preserve")


class LauncherTests(unittest.TestCase):
    def test_native_restart_guard_requires_integer_zero(self):
        self.assertTrue(onboard.idle_confirmed({"active_turns": 0}))
        for value in (None, False, True, "0", 1, -1, [], {}):
            with self.subTest(value=value):
                self.assertFalse(onboard.idle_confirmed({"active_turns": value}))
        self.assertFalse(onboard.idle_confirmed({}))
    def test_docker_inaccessible_is_not_silently_ignored(self):
        with mock.patch.object(onboard.shutil, "which", return_value="/bin/docker"), mock.patch.object(onboard, "command", side_effect=mm_api.SafeError("error")):
            with self.assertRaises(mm_api.SafeError):
                onboard.docker_containers()

    def test_ambiguity_fails_closed_noninteractive(self):
        with self.assertRaises(mm_api.SafeError):
            onboard.choose([{"profile": "one"}, {"profile": "two"}], interactive=False)

    def test_profile_selection_is_exact(self):
        one = {"profile": "one", "home": "/one"}
        self.assertEqual(onboard.choose([one, {"profile": "two"}], profile="one"), one)

    def test_default_is_readonly(self):
        args = onboard.parser().parse_args([])
        self.assertFalse(args.apply)
        self.assertFalse(args.restart_gracefully)
        self.assertFalse(args.enable_team_delegation)

    def test_delegation_requires_explicit_targets_and_apply(self):
        candidate = {"profile": "coordinator", "home": "/home", "source": "/source"}
        with mock.patch.object(onboard, "discover", return_value=(candidate, 0)), mock.patch.object(onboard, "run_runtime") as runtime, contextlib.redirect_stdout(io.StringIO()):
            code = onboard.main(["--apply", "--channel", CHANNEL, "--bot-username", "bot", "--enable-team-delegation", "--targets", "coordinator", "--json"])
        self.assertEqual(code, 3)
        runtime.assert_not_called()

    def test_diagnose_delegation_never_builds_installer_bundle(self):
        candidate = {"profile": "coordinator", "home": "/home", "source": "/source"}
        with mock.patch.object(onboard, "discover", return_value=(candidate, 0)), mock.patch.object(onboard, "run_runtime", return_value={"configured": True}) as runtime, mock.patch.object(onboard, "bridge_bundle") as bundle, contextlib.redirect_stdout(io.StringIO()):
            code = onboard.main(["--diagnose", "--channel", CHANNEL, "--enable-team-delegation", "--targets", "reviewer", "--json"])
        self.assertEqual(code, 0)
        bundle.assert_not_called()
        request = runtime.call_args.args[1]
        self.assertEqual(request["team_policy"]["targets"], ["reviewer"])
        self.assertNotIn("team_bridge_bundle", request)

    def test_secret_only_in_stdin_not_argv(self):
        captured = {}
        def run(args, **kw):
            captured.update({"args": args, **kw})
            return "HMO_RESULT:" + json.dumps({"status": "CONFIGURED_ACCEPTANCE_PENDING"})
        with mock.patch.object(onboard, "command", side_effect=run):
            onboard.run_runtime({"container": "hermes", "python": "/python", "uid": 10000, "gid": 10000}, {"token": "SUPER_SECRET"})
        self.assertNotIn("SUPER_SECRET", " ".join(captured["args"]))
        self.assertEqual(json.loads(captured["data"])["token"], "SUPER_SECRET")
        self.assertIn("10000:10000", captured["args"])

    def test_native_runtime_invocation_does_not_depend_on_docker_args(self):
        captured = {}
        def run(args, **kw):
            captured.update({"args": args, **kw})
            return 'HMO_RESULT:{"candidates":[]}'
        with mock.patch.object(onboard, "command", side_effect=run):
            self.assertEqual(onboard.run_runtime({"container": None, "python": "/usr/bin/python3"}, {"action": "inventory"}, inventory=True), {"candidates": []})
        self.assertEqual(captured["args"][0], "/usr/bin/python3")

    def test_explicit_native_home_does_not_probe_docker(self):
        args = onboard.parser().parse_args(["--home", "/native", "--source", "/src", "--python", "/python"])
        c = {"profile": "default", "home": "/native", "source": "/src", "python": "/python", "uid": 1000, "gid": 1000}
        with mock.patch.object(onboard, "docker_containers") as docker, mock.patch.object(onboard, "run_runtime", return_value={"candidates": [c]}):
            selected, _ = onboard.discover(args, False)
        docker.assert_not_called()
        self.assertEqual(selected["home"], "/native")

    def test_token_file_requires_private_mode(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "token"
            p.write_text("TOKEN_VALUE")
            p.chmod(0o644)
            with self.assertRaises(mm_api.SafeError):
                onboard.private_token(p)
            p.chmod(0o600)
            self.assertEqual(onboard.private_token(p), "TOKEN_VALUE")
            alias = Path(t) / "alias"
            alias.symlink_to(p)
            with self.assertRaises(mm_api.SafeError):
                onboard.private_token(alias)

    def test_docker_inspection_never_returns_env_secrets(self):
        inspected = [{"Name": "/hermes", "Config": {"Image": "hermes:local", "Env": ["TOKEN=SUPER_SECRET", "HERMES_HOME=/opt/data"]}}]
        with mock.patch.object(onboard.shutil, "which", return_value="/bin/docker"), mock.patch.object(onboard, "command", side_effect=["abc\n", json.dumps(inspected)]):
            data = onboard.docker_containers()
        self.assertNotIn("SUPER_SECRET", json.dumps(data))
        self.assertEqual(data[0]["home_hint"], "/opt/data")

    def test_report_private_and_symlink_refused(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "report.json"
            onboard.write_report(p, {"status": "pending"})
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
            alias = Path(t) / "alias"
            alias.symlink_to(p)
            with self.assertRaises(mm_api.SafeError):
                onboard.write_report(alias, {})


if __name__ == "__main__":
    unittest.main()
