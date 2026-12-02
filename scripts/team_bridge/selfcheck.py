#!/usr/bin/env python3
"""Read-only installed Hermes API/authority discovery; no task submission."""
import argparse
import json
from pathlib import Path
import sys

from dz_team_dispatch.bridge import NativeTransport, Policy


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--profile-home", required=True, type=Path)
    p.add_argument("--hermes-root", type=Path, default=Path("/opt/hermes"))
    p.add_argument("--profile", required=True)
    p.add_argument("--channel", required=True, action="append")
    p.add_argument("--targets", required=True, help="Explicit comma-separated local profile names")
    p.add_argument("--discover", action="store_true", help="Discover explicitly selected canonical authorities without submitting work")
    args = p.parse_args()
    sys.path.insert(0, str(args.hermes_root))
    import hermes_bootstrap  # noqa: F401
    try:
        policy = Policy(args.profile, tuple(args.channel), tuple(args.targets.split(",")))
        if args.profile_home.name != policy.caller_profile:
            raise ValueError("profile home mismatch")
        transport = NativeTransport(args.profile_home, policy)
        result = transport.selfcheck()
        if args.discover:
            result["authorities"] = []
            for name in sorted(policy.targets):
                try:
                    owner = transport.owner(name)
                    result["authorities"].append({"target": name, "ready": True, "canonical": owner.get("canonical") is True})
                except Exception:
                    result["authorities"].append({"target": name, "ready": False})
            result["ok"] = all(r["ready"] for r in result["authorities"])
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result["ok"] else 2
    except Exception:
        print(json.dumps({"ok": False, "error": "native_api_or_runtime_incompatible"}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
