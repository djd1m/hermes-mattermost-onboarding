#!/usr/bin/env python3
"""Мастер подключения существующего Hermes к Mattermost на текущем хосте."""

import argparse
import getpass
import json
import os
import pathlib
import pwd
import shutil
import stat
import subprocess
import sys

from mm_api import SafeError, entity_id, server_url
import runtime_probe

HERE = pathlib.Path(__file__).resolve().parent


def command(args, *, data=None, timeout=40, env=None, preexec_fn=None):
    try:
        p = subprocess.run(args, input=data, capture_output=True, text=True, timeout=timeout,
                           env=env, preexec_fn=preexec_fn)
    except (OSError, subprocess.TimeoutExpired):
        raise SafeError("Не удалось выполнить локальную команду или истёк тайм-аут. Проверьте Docker/Python/права.") from None
    if p.returncode:
        # stderr может содержать сторонние секреты/аргументы — не включаем его в отчёт.
        raise SafeError("Локальная команда завершилась ошибкой. Проверьте доступ к Docker и выбранному Python; секретные детали не выводятся.")
    return p.stdout


def docker_containers():
    if not shutil.which("docker"):
        return []
    try:
        ids = command(["docker", "ps", "--format", "{{.ID}}"], timeout=15).split()
        if not ids:
            return []
        containers = json.loads(command(["docker", "inspect", *ids], timeout=20))
    except SafeError:
        raise SafeError("Docker установлен, но его контейнеры недоступны. Проверьте права Docker; для явной native-среды укажите --home. Мастер не выбирает другой Hermes молча.") from None
    found = []
    for c in containers:
        cfg = c.get("Config", {})
        # inspect содержит secrets. Из него наружу извлекаем только разрешённые поля.
        name, image = c.get("Name", "").lstrip("/"), cfg.get("Image", "")
        env = {}
        for item in cfg.get("Env") or []:
            key, sep, value = item.partition("=")
            if sep and key in ("HERMES_HOME", "HERMES_SOURCE"):
                env[key] = value
        hint = "hermes" in (name + " " + image).lower() or bool(env)
        if hint:
            found.append({"container": name, "image": image, "home_hint": env.get("HERMES_HOME"),
                          "source_hint": env.get("HERMES_SOURCE")})
    return found


def runtime_program():
    # Код не содержит runtime payload/token. Все значения, включая токен, идут только в stdin.
    api_source = (HERE / "mm_api.py").read_text()
    probe_source = (HERE / "runtime_probe.py").read_text()
    return ("import sys,types\n"
            "m=types.ModuleType('mm_api');sys.modules['mm_api']=m\n"
            "exec(compile(" + repr(api_source) + ",'mm_api.py','exec'),m.__dict__)\n"
            "exec(compile(" + repr(probe_source) + ",'runtime_probe.py','exec'),{'__name__':'__main__'})\n")


def run_runtime(candidate, request, *, inventory=False):
    container = candidate.get("container")
    python = candidate.get("python") or "python3"
    uid, gid = candidate.get("uid"), candidate.get("gid")
    env, preexec = None, None
    if container:
        args = ["docker", "exec", "-i"]
        if not inventory and uid is not None:
            args += ["-u", str(uid) + ":" + str(gid)]
        args += [container, python, "-c", runtime_program()]
    else:
        args = [python, "-c", runtime_program()]
        if not inventory and uid is not None and os.geteuid() != uid:
            if os.geteuid() != 0:
                raise SafeError("Выбранный Hermes принадлежит другому пользователю. Запустите мастер под владельцем или через sudo.")
            owner = pwd.getpwuid(uid)
            env = os.environ.copy()
            env.update({"HOME": owner.pw_dir, "USER": owner.pw_name, "LOGNAME": owner.pw_name})
            def drop_owner():
                os.initgroups(owner.pw_name, gid)
                os.setgid(gid)
                os.setuid(uid)
            preexec = drop_owner
    text = command(args, data=json.dumps(request), timeout=70, env=env, preexec_fn=preexec)
    results = [line[len(runtime_probe.MARKER):] for line in text.splitlines() if line.startswith(runtime_probe.MARKER)]
    if len(results) != 1:
        raise SafeError("Среда не вернула единственный проверяемый отчёт. Возможно, выбран неполный Python Hermes.")
    try:
        result = json.loads(results[0])
    except ValueError:
        raise SafeError("Некорректный диагностический отчёт.") from None
    if result.get("status") == "BLOCKED":
        raise SafeError(result.get("error", "Среда заблокировала действие."))
    return result


def choose(candidates, profile=None, interactive=False):
    if profile:
        candidates = [c for c in candidates if c["profile"] == profile]
    if not candidates:
        raise SafeError("Hermes/профиль не найден. Укажите --container либо --home, при необходимости --source и --python.")
    if len(candidates) == 1:
        return candidates[0]
    if not interactive:
        raise SafeError("Найдено несколько Hermes-профилей. Укажите --container/--home и --profile; автоматический выбор запрещён.")
    print("Найдено несколько сред. Выберите нужного агента:")
    for i, c in enumerate(candidates, 1):
        print(str(i) + ": " + (c.get("container") or "native") + " / " + c["profile"] + " / " + c["home"])
    try:
        index = int(input("Номер: ")) - 1
    except (ValueError, EOFError):
        raise SafeError("Не выбран корректный номер среды.") from None
    if index < 0 or index >= len(candidates):
        raise SafeError("Номер среды вне списка.")
    return candidates[index]


def discover(args, interactive):
    candidates = []
    environments = []
    if args.container:
        environments.append({"container": args.container})
    elif args.home:
        environments.append({"container": None})
    else:
        environments.extend(docker_containers())
        # --home выбирает native home, если --container не указан. Иначе независимая native диагностика.
        environments.append({"container": None})
    discovery_errors = 0
    for e in environments:
        if args.home and not args.container and e.get("container"):
            continue
        initial = {"container": e.get("container"), "python": "python3" if e.get("container") else sys.executable}
        request = {"action": "inventory", "home": args.home or e.get("home_hint"),
                   "source": args.source or e.get("source_hint")}
        try:
            result = run_runtime(initial, request, inventory=True)
        except SafeError:
            discovery_errors += 1
            continue
        for c in result.get("candidates", []):
            if args.home and c["home"] != args.home and args.profile is None:
                continue
            c["container"] = e.get("container")
            if args.source:
                c["source"] = args.source
            if args.python:
                c["python"] = args.python
            candidates.append(c)
    if discovery_errors and not (args.container or args.home):
        raise SafeError("Не все найденные среды удалось обследовать. Укажите --container либо --home явно: выбор другой среды по умолчанию запрещён.")
    selected = choose(candidates, args.profile, interactive)
    if not selected.get("source") or not selected.get("python"):
        raise SafeError("Не найден полный runtime Hermes. Укажите --source и --python, не устанавливайте случайные зависимости поверх агента.")
    return selected, discovery_errors


def private_token(path):
    p = pathlib.Path(path).expanduser()
    try:
        fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        raise SafeError("Файл токена недоступен либо является symlink.") from None
    with os.fdopen(fd, "r") as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600 or st.st_uid not in (os.geteuid(), 0):
            raise SafeError("Файл токена должен быть обычным файлом с правами 0600 и принадлежать текущему пользователю либо root.")
        value = stream.read(16385).strip()
        if len(value) > 16384:
            raise SafeError("Файл токена превышает допустимый размер.")
    if not value:
        raise SafeError("Файл токена пуст.")
    return value


def bridge_bundle():
    root = HERE / "team_bridge"
    installer = root / "install.py"
    package = root / "dz_team_dispatch"
    if not installer.is_file() or not (package / "plugin.yaml").is_file():
        raise SafeError("В этой копии репозитория нет полного установщика team bridge. Обновите репозиторий; частичная установка не выполняется.")
    files = {}
    for p in package.rglob("*"):
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc":
            if p.is_symlink():
                raise SafeError("В пакете team bridge обнаружен symlink.")
            files[str(p.relative_to(package))] = p.read_text()
    if sum(len(s) for s in files.values()) > 1_000_000:
        raise SafeError("Пакет team bridge превышает допустимый размер.")
    return {"installer_source": installer.read_text(), "package_files": files}


def write_report(path, report):
    p = pathlib.Path(path).expanduser()
    if p.is_symlink():
        raise SafeError("Путь отчёта является symlink.")
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write("\n")
    p.chmod(0o600)


def idle_confirmed(report):
    # False == 0 в Python, но boolean не является подтверждением счётчика.
    value = report.get("active_turns")
    return type(value) is int and value == 0


def parser():
    p = argparse.ArgumentParser(description="Подключение существующего Hermes к Mattermost. По умолчанию только диагностика на этом хосте.")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--diagnose", action="store_true", help="Только проверка, без изменения конфигурации и сообщений")
    mode.add_argument("--apply", action="store_true", help="Проверить и сохранить настройки выделенного канала и тредов")
    for name, text in (("profile", "Точное имя профиля Hermes"), ("container", "Точное имя Docker-контейнера"),
                       ("home", "Каталог Hermes home внутри выбранной среды"), ("source", "Каталог исходников Hermes внутри среды"),
                       ("python", "Полный Python Hermes внутри среды"), ("channel", "ID выделенного канала Mattermost"),
                       ("url", "Корневой HTTPS URL Mattermost"), ("bot-username", "Ожидаемый username бота без @"),
                       ("token-file", "Файл токена на этом хосте, права 0600; токен не передавать аргументом"),
                       ("output", "Путь отчёта JSON без секретов, сохраняется с правами 0600")):
        p.add_argument("--" + name, help=text)
    p.add_argument("--json", action="store_true", help="Выводить только JSON; без интерактивного выбора")
    p.add_argument("--enable-team-delegation", action="store_true", help="С --apply установить адресный мост координатора к выбранным локальным профилям")
    p.add_argument("--targets", help="Точные имена локальных профилей-коллег через запятую; без внешних ботов")
    p.add_argument("--restart-gracefully", action="store_true", help="Штатный restart только native gateway, после проверки отсутствия активных ходов")
    p.add_argument("--gateway-scope", choices=("system", "user"), help="Тип systemd-сервиса для явного native restart")
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    interactive = sys.stdin.isatty() and not args.json
    report = {}
    try:
        if args.restart_gracefully and not args.apply:
            raise SafeError("--restart-gracefully допустим только с --apply.")
        if args.targets and not args.enable_team_delegation:
            raise SafeError("--targets требует явного --enable-team-delegation.")
        selected, discovery_errors = discover(args, interactive)
        if interactive:
            print("Среда:", selected.get("container") or "native", "профиль:", selected["profile"], "home:", selected["home"])
            if args.apply:
                args.url = args.url or input("HTTPS URL Mattermost (Enter — существующий): ").strip() or None
                args.channel = args.channel or input("ID выделенного канала: ").strip()
                args.bot_username = args.bot_username or input("Ожидаемый username бота без @: ").strip()
        if args.url:
            server_url(args.url)
        if args.channel:
            entity_id(args.channel)
        request = {**{k: selected[k] for k in ("home", "source", "profile")},
                   "action": "apply" if args.apply else "diagnose", "url": args.url,
                   "channel": args.channel, "bot_username": args.bot_username}
        if args.token_file:
            request["token"] = private_token(args.token_file)
        elif interactive and args.apply:
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                try:
                    value = getpass.getpass("Токен бота (скрыто; Enter — существующий): ")
                except getpass.GetPassWarning:
                    raise SafeError("Безопасный скрытый ввод недоступен. Используйте --token-file с правами 0600.") from None
            if value:
                request["token"] = value
        if args.apply and (not args.channel or not args.bot_username):
            raise SafeError("Для записи укажите --channel и --bot-username либо запустите интерактивный мастер.")
        if interactive and args.apply and not args.enable_team_delegation:
            answer = input("Включить адресную передачу задач локальным ботам-коллегам? [y/N]: ").strip().lower()
            args.enable_team_delegation = answer in ("y", "yes", "д", "да")
            if args.enable_team_delegation and not args.targets:
                args.targets = input("Точные имена уже созданных профилей-коллег через запятую: ").strip()
        if args.enable_team_delegation:
            targets = list(dict.fromkeys(x.strip() for x in (args.targets or "").split(",") if x.strip()))
            import re
            if not targets or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name) for name in targets):
                raise SafeError("Для делегирования нужны --targets с точными именами существующих локальных профилей.")
            if selected["profile"] in targets:
                raise SafeError("Координатор не может быть собственным адресатом.")
            if not args.channel:
                raise SafeError("Для адресного моста нужен --channel.")
            request["team_policy"] = {"caller_profile": selected["profile"], "channel_ids": [args.channel], "targets": targets}
            if args.apply:
                request["team_bridge_bundle"] = bridge_bundle()
        report = run_runtime(selected, request)
        # Удаляем явный токен из памяти request перед всеми последующими операциями.
        request.pop("token", None)
        report["environment"] = {"kind": "docker" if selected.get("container") else "native",
                                 "container": selected.get("container"), "discovery_errors": discovery_errors}
        report["activation"] = "saved_only" if args.apply else "not_requested"
        if args.apply:
            report["activation_next"] = "Новые сборки Hermes перечитывают .env автоматически. connected из файла состояния может быть старым: подтвердите свежий reconnect и выполните проверку нового треда."
        if args.restart_gracefully:
            if selected.get("container"):
                raise SafeError("Настройки сохранены. Автоперезапуск общего Docker gateway запрещён; дождитесь hot reconcile или примените штатную команду выбранного профиля вручную.")
            if not idle_confirmed(report):
                raise SafeError("Настройки сохранены. Нельзя подтвердить отсутствие активных ходов; restart не выполнялся.")
            if not args.gateway_scope:
                raise SafeError("Настройки сохранены. Для native restart явно укажите --gateway-scope system или user.")
            if selected["profile"] != "default":
                raise SafeError("Настройки сохранены. Named profile может обслуживаться общим gateway; примените профильный hot reconcile, restart всего gateway не выполняется.")
            if args.gateway_scope == "user" and os.geteuid() != selected["uid"]:
                raise SafeError("Настройки сохранены. User gateway можно перезапускать только под владельцем Hermes; чужой user-service не затрагивается.")
            if args.gateway_scope == "system" and os.geteuid() != 0:
                raise SafeError("Настройки сохранены. System gateway требует запуска мастера через sudo; автоматическое повышение привилегий запрещено.")
            source = pathlib.Path(selected["source"])
            cli = next((p for p in (source / ".hermes/bin/hermes", source / ".venv/bin/hermes") if p.is_file()), None)
            if cli is None:
                raise SafeError("Настройки сохранены. Не найден штатный launcher Hermes; restart не выполнен.")
            env = os.environ.copy()
            env["HERMES_HOME"] = selected["home"]
            restart_cmd = [str(cli), "gateway", "restart"] + (["--system"] if args.gateway_scope == "system" else [])
            command(restart_cmd, timeout=60, env=env)
            report["activation"] = "graceful_restart_command_completed"
            # Не считаем перезапуск доказательством end-to-end доставки.
            report["connected"] = None
            report["activation_next"] = "Повторите --diagnose и проверьте свежий gateway_runtime.updated_at; затем новый тред Mattermost."
        if args.output:
            write_report(args.output, report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if report.get("status") == "PARTIAL_CONFIGURED_DELEGATION_BLOCKED":
            return 3
        return 0 if report.get("configured") else 2
    except (SafeError, EOFError, KeyboardInterrupt) as e:
        message = str(e) if isinstance(e, SafeError) else "Действие отменено оператором."
        result = {"status": "BLOCKED", "error": message}
        if report:
            result["partial_report"] = report
        if args.output:
            try:
                write_report(args.output, result)
            except (SafeError, OSError):
                pass
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 3
    except Exception:
        # Никаких непредвиденных traceback: сторонний runtime/файл может включать secret values.
        print(json.dumps({"status": "BLOCKED", "error": "Непредвиденная ошибка локальной среды. Проверьте права, Python и пути; секретные детали не выводятся."}, ensure_ascii=False))
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
