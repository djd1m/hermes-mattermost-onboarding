"""Минимальный клиент Mattermost: HTTPS, без редиректов и вывода секретов."""

import json
import re
import urllib.error
import urllib.parse
import urllib.request


class SafeError(RuntimeError):
    """Сообщение, которое разрешено показывать оператору без очистки."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise SafeError("Mattermost перенаправляет запрос. Укажите окончательный HTTPS URL; токен не переслан.")


def server_url(value):
    p = urllib.parse.urlsplit(value.strip())
    if p.scheme != "https" or not p.hostname or p.username or p.password or p.query or p.fragment:
        raise SafeError("Нужен HTTPS URL Mattermost без логина, пароля, query и fragment.")
    if p.path.rstrip("/"):
        raise SafeError("Укажите корневой URL Mattermost без пути /api или /channels.")
    return urllib.parse.urlunsplit((p.scheme, p.netloc, "", "", ""))


def entity_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9]{26}", value):
        raise SafeError("Нужен точный Mattermost ID из 26 строчных букв/цифр.")
    return value


class Mattermost:
    def __init__(self, url, token, opener=None):
        self.url = server_url(url)
        if not isinstance(token, str) or not token or any(ord(c) < 33 or ord(c) > 126 for c in token):
            raise SafeError("Токен отсутствует или содержит недопустимые символы.")
        self._token = token
        self._opener = opener or urllib.request.build_opener(NoRedirect())

    def request(self, method, path, body=None):
        if not path.startswith("/") or ".." in path or "://" in path:
            raise SafeError("Некорректный путь Mattermost API.")
        raw = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            self.url + "/api/v4" + path, data=raw, method=method,
            headers={"Authorization": "Bearer " + self._token, "Content-Type": "application/json"},
        )
        try:
            with self._opener.open(req, timeout=15) as response:
                # Читаем ограниченный объём; тела ошибок/секреты никогда не включаем в сообщение.
                raw = response.read(2_000_001)
                if len(raw) > 2_000_000:
                    raise SafeError("Ответ Mattermost API превысил допустимый размер.")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raise SafeError("Mattermost API: HTTP " + str(e.code)) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise SafeError("Mattermost API недоступен: проверьте DNS, TLS и сеть.") from None
        except (ValueError, UnicodeError):
            raise SafeError("Mattermost вернул некорректный JSON.") from None

    def identity(self, expected_username=None):
        user = self.request("GET", "/users/me")
        if user.get("is_bot") is not True or user.get("delete_at", 0):
            raise SafeError("Токен принадлежит не активному боту. Настройки не изменены.")
        entity_id(user.get("id"))
        if expected_username and user.get("username") != expected_username:
            raise SafeError("Имя бота не совпало с ожидаемым. Настройки не изменены.")
        return {"id": user["id"], "username": user.get("username"), "is_bot": True}

    def channel_membership(self, channel_id, user_id, apply=False):
        channel_id, user_id = entity_id(channel_id), entity_id(user_id)
        try:
            ch = self.request("GET", "/channels/" + channel_id)
        except SafeError:
            raise SafeError("Бот не видит канал. Добавьте его в нужную команду и выделенный канал через Mattermost UI, затем повторите проверку.") from None
        team_id = ch.get("team_id")
        if not team_id:
            raise SafeError("Нужен выделенный канал команды, а не DM или group DM.")
        team_id = entity_id(team_id)
        try:
            self.request("GET", "/teams/" + team_id + "/members/" + user_id)
        except SafeError:
            raise SafeError("Бот не состоит в команде канала. Mattermost: команда → управление участниками → добавить бота; затем добавить в канал.") from None
        try:
            self.request("GET", "/channels/" + channel_id + "/members/" + user_id)
            member = True
        except SafeError:
            member = False
        joined = False
        if not member and apply:
            try:
                self.request("POST", "/channels/" + channel_id + "/members", {"user_id": user_id})
                self.request("GET", "/channels/" + channel_id + "/members/" + user_id)
                member, joined = True, True
            except SafeError:
                raise SafeError("Токен бота не позволяет добавить его в канал. Добавьте бота вручную через Mattermost UI; административный токен в чат не нужен.") from None
        return {"channel_id": channel_id, "channel_name": ch.get("name"), "channel_type": ch.get("type"),
                "team_id": team_id, "member": member, "joined": joined}
