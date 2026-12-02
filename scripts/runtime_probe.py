"""Запускается внутри выбранной среды Hermes; JSON только через stdin/stdout.

Файл не печатает содержимое .env, токены, текст сообщений и трассировки.
"""

import contextlib
import datetime
import inspect
import io
import json
import os
import pathlib
import shutil
import shlex
import stat
import sys

from mm_api import Mattermost, SafeError, server_url

MARKER = "HMO_RESULT:"


def merge_channels(old, selected):
    values = [x.strip() for x in str(old or "").split(",") if x.strip()]
    return ",".join(dict.fromkeys([*values, selected]))


def resolve_credentials(request, scope):
    """Сохранённый токен никогда не переносится на новый endpoint неявно."""
    supplied_token = request.get("token")
    token = supplied_token or scope.get("MATTERMOST_TOKEN")
    saved_url = scope.get("MATTERMOST_URL")
    url = request.get("url") or saved_url
    if token and not supplied_token:
        if not saved_url:
            raise SafeError("У сохранённого токена нет известного URL. Укажите новый токен явно; отправка существующего на неизвестный сервер запрещена.")
        if url and server_url(url) != server_url(saved_url):
            raise SafeError("URL отличается от сервера сохранённого токена. Укажите отдельный токен через защищённый ввод; существующий токен не отправлен.")
    return url, token


def select_python(home, source):
    """Разбираем доверенный launcher как текст; не запускаем shell/подстановки."""
    if source:
        launchers = [source / ".hermes/bin/hermes", source / ".venv/bin/hermes", source / "bin/hermes"]
        for launcher in launchers:
            if not launcher.is_file():
                continue
            try:
                lines = launcher.read_text()[:16384].splitlines()
            except (OSError, UnicodeError):
                continue
            for line in lines:
                line = line.strip()
                if line.startswith("#!"):
                    command = line[2:]
                elif line.startswith("exec "):
                    command = line[5:]
                else:
                    continue
                # -c payload в штатном launcher бывает многострочной shell-строкой.
                # Нам нужен только первый токен пути, не полный синтаксис остальной команды.
                lexer = shlex.shlex(command, posix=True)
                lexer.whitespace_split = True
                lexer.commenters = ""
                try:
                    first = next(lexer, None)
                except ValueError:
                    continue
                if not first:
                    continue
                binary = pathlib.Path(first)
                if binary.is_absolute() and binary.name.startswith("python") and binary.is_file():
                    return str(binary)
        for binary in (source / ".venv/bin/python", source / ".hermes/bin/python"):
            if binary.is_file():
                return str(binary)
    managed = sorted((home / "tools").glob("python*/bin/python3"))
    managed = [p for p in managed if p.is_file()]
    if len(managed) == 1:
        return str(managed[0])
    if len(managed) > 1:
        return None  # Не угадываем между несколькими установленными Python.
    return sys.executable


def inventory(home_override=None, source_override=None):
    roots = []
    if home_override:
        roots.append(pathlib.Path(home_override).expanduser())
    else:
        for value in (os.getenv("HERMES_HOME"), "/opt/data", str(pathlib.Path.home() / ".hermes")):
            if value:
                roots.append(pathlib.Path(value))
        roots.extend(pathlib.Path("/home").glob("*/.hermes"))
    result, seen = [], set()
    for root in roots:
        for home in [root, *sorted((root / "profiles").glob("*"))]:
            if not home.is_dir() or str(home) in seen:
                continue
            if not any((home / n).exists() for n in ("config.yaml", ".env", "auth.json")):
                continue
            seen.add(str(home))
            st = home.stat()
            name = home.name if home.parent.name == "profiles" else "default"
            sources = [pathlib.Path(source_override)] if source_override else []
            sources += [pathlib.Path("/opt/hermes"), home / "hermes-agent", home.parent.parent / "hermes-agent",
                        pathlib.Path.home() / ".local/share/hermes/hermes-agent", pathlib.Path("/opt/hermes-agent")]
            source = next((p for p in sources if (p / "hermes_bootstrap.py").is_file()), None)
            py = select_python(home, source)
            result.append({"profile": name, "home": str(home), "uid": st.st_uid, "gid": st.st_gid,
                           "source": str(source) if source else None, "python": py})
    return result


def prepare(request):
    home = pathlib.Path(request["home"]).expanduser()
    source = pathlib.Path(request["source"]).expanduser()
    if not home.is_dir() or not (source / "hermes_bootstrap.py").is_file():
        raise SafeError("Не найдено выбранное Hermes home или исходники Hermes; укажите --home и --source.")
    os.environ["HERMES_HOME"] = str(home)
    sys.path.insert(0, str(source))
    import hermes_bootstrap  # noqa: F401
    from hermes_cli import config
    from agent.secret_scope import build_profile_secret_scope
    scope = build_profile_secret_scope(home)
    return home, source, config, scope


def active_turn_count(path):
    """Считаем записи entries, а не поля обёртки. Неизвестная схема — unknown."""
    try:
        value = pathlib.Path(path).read_text()
        data = json.loads(value)
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(data, dict) or "entries" not in data:
        return None
    entries = data["entries"]
    if isinstance(entries, list):
        return len(entries) if all(isinstance(item, dict) for item in entries) else None
    if isinstance(entries, dict):
        return len(entries) if all(isinstance(item, dict) for item in entries.values()) else None
    return None


def delegation_config_state(raw_config, bridge_files=False):
    """Конфигурация PM и policy — разные условия, ни одно не доказывает live RPC."""
    plugins = raw_config.get("plugins", {}) if isinstance(raw_config, dict) else {}
    plugins = plugins if isinstance(plugins, dict) else {}
    entries = plugins.get("entries", {})
    entry = entries.get("dz_team_dispatch", {}) if isinstance(entries, dict) else {}
    entry = entry if isinstance(entry, dict) else {}
    settings = entry.get("settings", {})
    settings = settings if isinstance(settings, dict) else {}
    enabled = plugins.get("enabled")
    disabled = plugins.get("disabled", [])
    allowlisted = isinstance(enabled, list) and "dz_team_dispatch" in enabled
    explicitly_disabled = isinstance(disabled, list) and "dz_team_dispatch" in disabled
    entry_enabled = entry.get("enabled") is True
    policy_enabled = settings.get("enabled") is True
    return {"local_children": "separate_mechanism",
            "team_bridge_files_present": bool(bridge_files),
            "team_bridge_entry_enabled": entry_enabled,
            "team_bridge_policy_enabled": policy_enabled,
            "team_bridge_native_allowlisted": allowlisted,
            "team_bridge_native_explicitly_disabled": explicitly_disabled,
            "team_bridge_config_enabled": entry_enabled and policy_enabled and allowlisted and not explicitly_disabled,
            "live_registration": "not_verified",
            "authority_rpc": "not_verified",
            "cross_bot_acceptance": "not_verified"}


def safe_config(home, config, scope):
    # Читаем только явно разрешённые поля, не возвращаем общий конфиг/extra.
    from gateway.config import load_gateway_config, Platform
    from agent.secret_scope import set_secret_scope, reset_secret_scope
    from plugins.platforms.mattermost.adapter import MattermostAdapter
    token = set_secret_scope(scope, profile_home=str(home))
    try:
        gateway = load_gateway_config()
        platform = gateway.platforms.get(Platform.MATTERMOST)
        mode = MattermostAdapter(platform)._reply_mode if platform else None
    finally:
        reset_secret_scope(token)
    state = {}
    p = home / "gateway_state.json"
    if p.exists():
        try:
            raw = json.loads(p.read_text()).get("platforms", {}).get("mattermost", {})
            state = {k: raw.get(k) for k in ("state", "updated_at", "writer_pid")}
        except (OSError, ValueError, TypeError):
            pass
    p = home / "runtime/active_sessions.json"
    active = active_turn_count(p)
    raw_config = config.load_config()
    bridge_files = (home / "plugins/dz_team_dispatch").is_dir()
    return {"reply_mode": mode, "free_response_channels": scope.get("MATTERMOST_FREE_RESPONSE_CHANNELS", ""),
            "token_present": bool(scope.get("MATTERMOST_TOKEN")), "gateway_runtime": state,
            "active_turns": active, "pairing_policy_preserved": True,
            "sender_authorization": {"allowed_users_configured": bool(scope.get("MATTERMOST_ALLOWED_USERS")),
                                     "allow_all_users_existing": str(scope.get("MATTERMOST_ALLOW_ALL_USERS", "")).lower() in ("true", "1", "yes"),
                                     "owner_pairing_acceptance": "not_verified",
                                     "next": "Если бот получает сообщение, но не отвечает, подтвердите владельца штатным pairing в Hermes. Мастер не отключает проверку отправителя."},
            "delegation": delegation_config_state(raw_config, bridge_files)}


def set_values(config, home, values):
    """Поддержка старого setter(key,value) и нового setter(...,env_path=...)."""
    env_path = home / ".env"
    if env_path.is_symlink():
        raise SafeError(".env является symlink. Автоматическое изменение заблокировано.")
    lock = getattr(config, "_env_write_lock", None)
    if lock is None:
        raise SafeError("В этой версии Hermes нет штатной блокировки записи .env; обновление вручную.")
    with lock(env_path):
        directory = home / ".mattermost-onboarding-backups"
        if directory.is_symlink():
            raise SafeError("Каталог резервных копий является symlink.")
        directory.mkdir(mode=0o700, exist_ok=True)
        directory.chmod(0o700)
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        backup = directory / (stamp + ".env")
        existed = env_path.exists()
        if existed:
            shutil.copy2(env_path, backup)
        else:
            backup.touch(mode=0o600)
        backup.chmod(0o600)
        setter = config.save_env_value
        supports_path = "env_path" in inspect.signature(setter).parameters
        try:
            for key, value in values.items():
                if supports_path:
                    setter(key, value, env_path=env_path)
                else:
                    if pathlib.Path(config.get_env_path()) != env_path:
                        raise SafeError("Штатный setter указывает на другой профиль; запись заблокирована.")
                    setter(key, value)
            env_path.chmod(0o600)
        except Exception:
            # Не оставляем частичную замену нескольких переменных.
            if existed:
                tmp = directory / (stamp + ".rollback")
                shutil.copy2(backup, tmp)
                os.replace(tmp, env_path)
            elif env_path.exists():
                env_path.unlink()
            raise SafeError("Запись .env не завершилась; исходный файл восстановлен.") from None
    return {"backup": str(backup), "env_mode": oct(stat.S_IMODE(env_path.stat().st_mode)),
            "env_uid": env_path.stat().st_uid, "env_gid": env_path.stat().st_gid}


def handle(request):
    action = request.get("action", "inventory")
    if action == "inventory":
        return {"candidates": inventory(request.get("home"), request.get("source"))}
    home, source, config, scope = prepare(request)
    home_stat = home.stat()
    env_file = home / ".env"
    env_stat = env_file.stat() if env_file.exists() else None
    report = {"profile": request.get("profile"), "home": str(home), "source": str(source),
              "environment_checked": True, "configured": False, "connected": None,
              "runtime_identity": {"python": sys.executable, "effective_uid": os.geteuid(), "effective_gid": os.getegid(),
                                   "home_uid": home_stat.st_uid, "home_gid": home_stat.st_gid,
                                   "env_uid": env_stat.st_uid if env_stat else None,
                                   "env_gid": env_stat.st_gid if env_stat else None,
                                   "env_mode": oct(stat.S_IMODE(env_stat.st_mode)) if env_stat else None},
              "threads_e2e": "pending_human_test", "delivery_test_sent": False}
    report.update(safe_config(home, config, scope))
    url, token = resolve_credentials(request, scope)
    channel = request.get("channel")
    if not channel:
        return {**report, "status": "NEEDS_CHANNEL", "next": "Укажите --channel с точным ID выделенного канала."}
    if not url or not token:
        return {**report, "status": "NEEDS_CREDENTIALS", "next": "Укажите URL и сохраните токен в закрытом файле либо введите скрыто в мастере."}
    api = Mattermost(url, token)
    identity = api.identity(request.get("bot_username"))
    if action == "apply" and not request.get("bot_username"):
        raise SafeError("Для записи требуется подтверждённое --bot-username. Сначала выполните диагностику.")
    membership = api.channel_membership(channel, identity["id"], apply=action == "apply")
    report.update({"server": server_url(url), "bot": identity, "channel": membership})
    if not membership["member"]:
        return {**report, "status": "NEEDS_CHANNEL_MEMBERSHIP", "next": "Добавьте бота в выделенный канал и повторите проверку."}
    if action == "apply":
        values = {"MATTERMOST_URL": api.url, "MATTERMOST_TOKEN": token,
                  "MATTERMOST_FREE_RESPONSE_CHANNELS": merge_channels(scope.get("MATTERMOST_FREE_RESPONSE_CHANNELS"), channel),
                  "MATTERMOST_REPLY_MODE": "thread"}
        report.update(set_values(config, home, values))
        after = (home / ".env").stat()
        report["runtime_identity"].update({"env_uid": after.st_uid, "env_gid": after.st_gid,
                                           "env_mode": oct(stat.S_IMODE(after.st_mode))})
        from agent.secret_scope import build_profile_secret_scope
        scope = build_profile_secret_scope(home)
        report.update(safe_config(home, config, scope))
        if report["reply_mode"] != "thread" or channel not in report["free_response_channels"].split(","):
            raise SafeError("Запись выполнена, но повторное чтение настроек не подтвердило результат. Проверьте конфигурационные overrides.")
    report["configured"] = report["reply_mode"] == "thread" and channel in report["free_response_channels"].split(",")
    state = report["gateway_runtime"].get("state")
    report["connected"] = state == "connected" if state is not None else None
    report["status"] = "CONFIGURED_ACCEPTANCE_PENDING" if report["configured"] else "CHANGES_NEEDED"
    report["delegation"]["next"] = "Проверьте scripts/team_bridge: наличие файлов и настройка не доказывают делегирование. Нужны admission, receipt и реальный ответ коллеги."
    if request.get("team_policy"):
        report["delegation"]["requested_policy"] = request["team_policy"]
        if action == "apply":
            bundle = request.get("team_bridge_bundle") or {}
            if not bundle.get("installer_source") or not bundle.get("package_files"):
                report["status"] = "PARTIAL_CONFIGURED_DELEGATION_BLOCKED"
                report["delegation"]["error"] = "Настройки Mattermost сохранены, но установщик моста не передан. Делегирование не включено."
                return report
            try:
                # Код берётся из локальной доверенной копии репозитория, НЕ из сообщения модели/Mattermost.
                namespace = {"__name__": "hmo_team_installer"}
                exec(compile(bundle["installer_source"], "team_bridge/install.py", "exec"), namespace)
                result = namespace["install"](home, source, request["team_policy"], bundle["package_files"])
                report["delegation"].update(safe_config(home, config, scope)["delegation"])
                report["delegation"]["installation"] = result
                report["delegation"]["next"] = "Дождитесь штатного подключения плагина; в новой сессии проверьте реальную передачу задачи и квитанцию результата."
            except Exception:
                report["status"] = "PARTIAL_CONFIGURED_DELEGATION_BLOCKED"
                report["delegation"]["error"] = "Настройки Mattermost сохранены. Установка адресного моста не завершилась; делегирование не объявлено готовым."
    return report


def main():
    try:
        request = json.load(sys.stdin)
        # Импорты Hermes могут печатать диагностику; она не должна раскрыть secret scope.
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            result = handle(request)
    except SafeError as e:
        result = {"status": "BLOCKED", "error": str(e)}
    except Exception:
        result = {"status": "BLOCKED", "error": "Среда Hermes несовместима или недоступна; проверьте профиль, исходники, Python и права. Детали с секретами не выводятся."}
    print(MARKER + json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
