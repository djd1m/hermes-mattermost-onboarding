#!/usr/bin/env python3
"""Install the optional local-team adapter in one explicitly selected Hermes profile.

Run with the installed Hermes Python, as the profile owner (root may preserve owner UID/GID).
Attempts native profile hot activation, never restart/message/task/secret read/core modification.
New routes need live acceptance.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import fcntl
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
import uuid

FILES = frozenset({"__init__.py", "bridge.py", "plugin.yaml", "skill/SKILL.md"})
PROFILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
CHANNEL = re.compile(r"[a-z0-9]{26}\Z")


def validate_policy(home, policy):
    if not isinstance(policy, dict) or set(policy) - {"caller_profile", "channel_ids", "targets", "max_pending"}:
        raise ValueError("explicit_policy_required")
    profile, channels, targets = policy.get("caller_profile"), policy.get("channel_ids"), policy.get("targets")
    if not isinstance(profile, str) or not PROFILE.fullmatch(profile) or home.name != profile:
        raise ValueError("profile_home_mismatch")
    if (not isinstance(channels, list) or not 1 <= len(channels) <= 8 or not all(isinstance(v, str) and CHANNEL.fullmatch(v) for v in channels)
            or len(set(channels)) != len(channels)):
        raise ValueError("invalid_channel_ids")
    if (not isinstance(targets, list) or not 1 <= len(targets) <= 8 or not all(isinstance(v, str) and PROFILE.fullmatch(v) for v in targets)
            or len(set(targets)) != len(targets) or profile in targets):
        raise ValueError("invalid_local_targets")
    pending = policy.get("max_pending", 3)
    if isinstance(pending, bool) or not isinstance(pending, int) or not 1 <= pending <= 3:
        raise ValueError("invalid_pending_budget")
    for target in targets:
        directory = home.parent / target
        if directory.is_symlink() or not directory.is_dir() or directory.resolve().parent != home.parent:
            raise ValueError("target_profile_missing_or_unsafe:" + target)
    return {"coordinator_profile": profile, "allowed_channel_ids": channels,
            "targets": targets, "max_pending": pending, "enabled": True}


def _package(source, package_files):
    if package_files is None:
        source = Path(source)
        package_files = {name: (source / name).read_text() for name in FILES}
    if not isinstance(package_files, dict) or set(package_files) != FILES:
        raise ValueError("invalid_package_files")
    if not all(isinstance(v, str) for v in package_files.values()) or sum(len(v.encode()) for v in package_files.values()) > 1024 * 1024:
        raise ValueError("invalid_package_payload")
    for name in ["bridge.py", "__init__.py"]:
        compile(package_files[name], name, "exec")
    return package_files


def _compatibility():
    from tools import bot_live_delivery as api
    from gateway.session_context import bound_session_env, _SESSION_TURN_EVENT
    from hermes_cli.plugin_session import in_delegated_child, fork_origin, _turn_authority
    from hermes_scope import current_state, current_scope, TurnScope
    from gateway.session_ingress import executing_admission
    from persistence.authority.admissions import AdmissionRecord
    if not {"payload", "target_session_id", "status", "owner_epoch", "generation"} <= set(AdmissionRecord.__dataclass_fields__):
        raise ValueError("native_admission_api_incompatible")
    from hermes_cli.plugins_cmd import _activate_key
    if not {"key", "enable"} <= set(inspect.signature(_activate_key).parameters):
        raise ValueError("native_plugin_admission_incompatible")
    for name, needed in {"find_canonical_live_owner": {"profile_home"},
                         "deliver_to_live_owner": {"profile_home", "owner", "message", "delivery_id", "author"},
                         "read_delivery_result": {"profile_home", "delivery_id"},
                         "await_delivery": {"profile_home", "delivery_id", "timeout"}}.items():
        if not needed <= set(inspect.signature(getattr(api, name)).parameters):
            raise ValueError("native_api_incompatible:" + name)


def _safe_copy(src, dst, uid, gid):
    shutil.copytree(src, dst, symlinks=False)
    for directory, _, filenames in os.walk(dst):
        os.chmod(directory, 0o700)
        if os.geteuid() == 0:
            os.chown(directory, uid, gid)
        for name in filenames:
            path = Path(directory) / name
            os.chmod(path, 0o600)
            if os.geteuid() == 0:
                os.chown(path, uid, gid)


def activate_selected_profile(home):
    """Best-effort native hot activation; no restart, task, fallback worker or rollback.

    Must run inside the selected Hermes home scope. RPC failure is an unknown runtime outcome,
    not permission to undo code already loaded by the gateway or start another gateway.
    """
    result = {"gateway_reload_requested": False, "gateway_reloaded": False,
              "gateway_registration_verified": False, "tools_next_session": False}
    try:
        from hermes_cli.plugins_activation import reload_running_gateway
        result["gateway_reload_requested"] = True
        # Native helper tries the selected profile, then only its serving root multiplexer.
        answer = reload_running_gateway()
        result["gateway_reloaded"] = bool(answer and answer.get("reloaded") is True)
        if not result["gateway_reloaded"]:
            return {**result, "state": "configured_activation_pending", "reason": "gateway_unavailable_or_reload_refused"}
        from tools.bot_live_delivery import _authority_rpc
        inventory = _authority_rpc(home, "plugins.list", {})
        row = next((p for p in inventory.get("plugins", []) if p.get("key") == "dz_team_dispatch"), {})
        toolset = any(p.get("key") == "dz_team_dispatch" for p in inventory.get("toolsets", []))
        verified = row.get("enabled") is True and row.get("tools") == 2 and not row.get("error") and toolset
        result["gateway_registration_verified"] = bool(verified)
        result["tools_next_session"] = bool(verified)
        if not verified:
            return {**result, "state": "configured_activation_pending", "reason": "gateway_registration_not_verified"}
        return {**result, "state": "plugin_active_tools_next_session", "reason": "new_session_and_live_mattermost_acceptance_required"}
    except Exception:
        return {**result, "state": "configured_activation_pending", "reason": "activation_result_unknown_check_gateway"}


def install(home: Path, source: Path, policy: dict, package_files: dict[str, str] | None = None):
    """Wizard API: explicit policy, optional embedded own-repository package. Returns no secrets.

    policy = {caller_profile, channel_ids: [MM_ID], targets: [local_profile], max_pending?: 1..3}
    Files/config restore on pre-admission failure; backup retained. Native hot activation is attempted
    after publication. Its failure is pending, never rollback/restart. Live MM E2E remains required.
    """
    home_input = Path(home)
    if home_input.is_symlink() or not home_input.is_dir():
        raise ValueError("profile_home_missing_or_symlink")
    home = home_input.resolve()
    settings = validate_policy(home, policy)
    package_files = _package(source, package_files)
    _compatibility()
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override
    from hermes_cli.config import (read_user_config_raw, load_config_readonly, atomic_config_write, get_config_path)
    from hermes_cli.tools_config import _get_platform_tools
    from hermes_cli.plugins_cmd import _activate_key
    token = set_hermes_home_override(home)
    try:
        if get_config_path().resolve() != home / "config.yaml":
            raise ValueError("config_scope_mismatch")
        cfg_path = home / "config.yaml"
        if cfg_path.is_symlink() or not cfg_path.is_file():
            raise ValueError("existing_parseable_config_required")
        raw = read_user_config_raw(cfg_path)
        merged = load_config_readonly()
        if (merged.get("plugins") or {}).get("isolation") == "host":
            raise ValueError("host_isolation_caller_context_unavailable")
        # Freeze the existing effective toolsets, then append only the new one.
        toolsets = _get_platform_tools(merged, "mattermost", include_default_mcp_servers=False)
        if not isinstance(toolsets, (list, tuple, set, frozenset)) or not all(isinstance(t, str) for t in toolsets):
            raise ValueError("toolset_resolution_incompatible")
        if isinstance(toolsets, (set, frozenset)):
            toolsets = sorted(toolsets)
        next_cfg = copy.deepcopy(raw)
        entry = next_cfg.setdefault("plugins", {}).setdefault("entries", {}).setdefault("dz_team_dispatch", {})
        entry["enabled"] = True
        entry.setdefault("settings", {}).update(settings)
        next_cfg.setdefault("platform_toolsets", {})["mattermost"] = list(dict.fromkeys([*toolsets, "dz_team_dispatch"]))
        runtime = home / "runtime"
        if runtime.is_symlink():
            raise ValueError("unsafe_runtime_path")
        runtime.mkdir(mode=0o700, exist_ok=True)
        owner = home.stat()
        uid, gid = owner.st_uid, owner.st_gid
        lockfd = os.open(runtime / ".dz-team-install.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        if os.geteuid() == 0:
            os.fchown(lockfd, uid, gid)
        with os.fdopen(lockfd, "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            # Recheck before any mutation: another config writer must not be overwritten.
            if read_user_config_raw(cfg_path) != raw:
                raise ValueError("config_changed_retry_install")
            backup = runtime / ("dz-team-install-backup-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:8])
            backup.mkdir(mode=0o700)
            if os.geteuid() == 0:
                os.chown(runtime, uid, gid)
                os.chown(backup, uid, gid)
            shutil.copy2(cfg_path, backup / "config.yaml")
            os.chmod(backup / "config.yaml", 0o600)
            if os.geteuid() == 0:
                os.chown(backup / "config.yaml", uid, gid)
            plugin = home / "plugins" / "dz_team_dispatch"
            skill = home / "skills" / "dz-team-dispatch"
            for dest in [home / "plugins", home / "skills", plugin, skill]:
                if dest.is_symlink():
                    raise ValueError("unsafe_install_destination")
            if plugin.exists():
                _safe_copy(plugin, backup / "plugin", uid, gid)
            if skill.exists():
                _safe_copy(skill, backup / "skill", uid, gid)
            config_before = cfg_path.read_bytes()
            try:
                with tempfile.TemporaryDirectory(prefix="dz-team-stage-", dir=runtime) as temp:
                    stage = Path(temp) / "plugin"
                    stage.mkdir(mode=0o700)
                    for name, content in package_files.items():
                        path = stage / name
                        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                        path.write_text(content)
                        os.chmod(path, 0o600)
                    plugin.parent.mkdir(mode=0o700, exist_ok=True)
                    skill.parent.mkdir(mode=0o700, exist_ok=True)
                    if plugin.exists():
                        shutil.rmtree(plugin)
                    _safe_copy(stage, plugin, uid, gid)
                    if skill.exists():
                        shutil.rmtree(skill)
                    skill.mkdir(mode=0o700)
                    shutil.copy2(stage / "skill/SKILL.md", skill / "SKILL.md")
                    os.chmod(skill / "SKILL.md", 0o600)
                    if os.geteuid() == 0:
                        for directory in [runtime, backup, plugin.parent, skill.parent, skill]:
                            os.chown(directory, uid, gid)
                        os.chown(skill / "SKILL.md", uid, gid)
                        os.chown(backup / "config.yaml", uid, gid)
                    atomic_config_write(cfg_path, next_cfg)
                    os.chmod(cfg_path, 0o600)
                    if os.geteuid() == 0:
                        os.chown(cfg_path, uid, gid)
                    # Standalone plugins require native plugins.enabled admission. entry.enabled is
                    # only plugin settings; writing it alone leaves discovery/tools disabled.
                    # This is the same PM transaction used by `hermes plugins enable`, without its
                    # console output or implicit live reload. Never edit the allow-list directly.
                    selection_changed = _activate_key("dz_team_dispatch", enable=True)
            except Exception:
                current = read_user_config_raw(cfg_path)
                if current != next_cfg and cfg_path.read_bytes() != config_before:
                    # PM may have published a selection or another writer intervened. Preserve the
                    # installed package and backup: deleting code for an admitted plugin is unsafe.
                    raise RuntimeError("install_failed_config_changed_manual_rollback_backup:" + str(backup))
                for dest, old in [(plugin, backup / "plugin"), (skill, backup / "skill")]:
                    if dest.exists():
                        shutil.rmtree(dest)
                    if old.exists():
                        _safe_copy(old, dest, uid, gid)
                # Only revert config if this attempt changed it and no unrelated writer intervened.
                # Current writer is atomic; before failure it either wrote next_cfg or did not write.
                if current == next_cfg:
                    from hermes_cli.config import atomic_config_replace
                    atomic_config_replace(cfg_path, raw)
                elif cfg_path.read_bytes() != config_before:
                    raise RuntimeError("install_failed_config_changed_manual_rollback_backup:" + str(backup))
                raise
            activation = activate_selected_profile(home)
            return {"ok": True, "state": activation["state"], "activation": activation, "profile": policy["caller_profile"],
                    "channel_ids": policy["channel_ids"], "targets": policy["targets"], "backup": str(backup),
                    "plugin_path": str(plugin), "live_task_tested": False,
                    "native_plugin_admitted": True, "native_selection_changed": bool(selection_changed),
                    "package_sha256": hashlib.sha256(json.dumps(package_files, sort_keys=True).encode()).hexdigest()}
    finally:
        reset_hermes_home_override(token)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--home", required=True, type=Path)
    p.add_argument("--profile", required=True)
    p.add_argument("--channel", required=True, action="append")
    p.add_argument("--targets", required=True)
    p.add_argument("--source", type=Path, default=Path(__file__).parent / "dz_team_dispatch")
    p.add_argument("--hermes-root", type=Path, default=Path("/opt/hermes"))
    args = p.parse_args()
    try:
        # A standalone script's sys.path starts at its own directory, even with Hermes's Python.
        # The embedding wizard already bootstraps Hermes; only this CLI entry point must do so.
        sys.path.insert(0, str(args.hermes_root.resolve()))
        import hermes_bootstrap  # noqa: F401
        result = install(args.home, args.source, {"caller_profile": args.profile, "channel_ids": args.channel,
                                               "targets": args.targets.split(",")})
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception:
        # Detailed exception can contain operator paths; keep CLI output bounded and secret-free.
        print(json.dumps({"ok": False, "state": "install_failed", "error": "check_configuration_and_retained_backup"}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
