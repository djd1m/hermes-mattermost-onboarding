"""Profile-scoped optional adapter; importing/registering never submits a task."""
import json
from .bridge import build, Refused


def register(ctx):
    if ctx.get_config("enabled", False) is not True:
        return
    bridge = build(ctx)

    def checked(fn):
        def handler(args, **kwargs):
            try:
                if ctx.get_config("enabled", False) is not True:
                    raise Refused("adapter_disabled")
                if not isinstance(args, dict):
                    raise Refused("invalid_arguments")
                return json.dumps(fn(args), ensure_ascii=False)
            except Refused as exc:
                result = {"ok": False, "error": str(exc)}
                if exc.diagnostic is not None:
                    result["diagnostic"] = exc.diagnostic
                return json.dumps(result)
            except Exception:
                return json.dumps({"ok": False, "error": "adapter_error_check_server_log"})
        return handler

    def dispatch(args):
        if set(args) != {"target", "task"}:
            raise Refused("invalid_arguments")
        return bridge.dispatch(args["target"], args["task"])

    def status(args):
        if set(args) - {"delivery_id", "wait_seconds"} or "delivery_id" not in args:
            raise Refused("invalid_arguments")
        return bridge.status(args["delivery_id"], args.get("wait_seconds", 0))

    tools = [("dz_team_dispatch", dispatch, "Delegate a bounded task to an existing local Desktop teammate. "
              "Only from an authorized human Mattermost turn. queued is not completion; inspect the receipt.",
              {"target": {"type": "string", "enum": sorted(bridge.policy.targets)}, "task": {"type": "string", "maxLength": 12000}},
              ["target", "task"]),
             ("dz_team_status", status, "Read or briefly wait for your own thread's teammate receipt and final answer. "
              "No new task is submitted.",
              {"delivery_id": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
               "wait_seconds": {"type": "number", "minimum": 0, "maximum": 30}}, ["delivery_id"])]
    for name, handler, description, properties, required in tools:
        ctx.register_tool(name=name, toolset="dz_team_dispatch", handler=checked(handler),
                          description=description, schema={"name": name, "description": description,
                          "parameters": {"type": "object", "properties": properties,
                                         "required": required, "additionalProperties": False}}, emoji="🤝")
