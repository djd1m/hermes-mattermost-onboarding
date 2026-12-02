# Адаптер локальной команды Desktop для Mattermost

`dz_team_dispatch` — новый явно разрешаемый оператором вход к **существующим локальным**
canonical Bot Chat коллег. Он не включает встроенный `message_agent` в произвольной сессии,
не меняет заголовки сессий и не переопределяет встроенные инструменты.

Состояние исходников: тестируемый кандидат. Установка файлов, доступность инструментов,
реальное выполнение коллегой и возврат в правильный тред — разные этапы приёмки.

## Контракт

* `dz_team_dispatch(target, task)` принимает коллегу из явно настроенного списка и задачу до 12 000 символов.
* `dz_team_status(delivery_id, wait_seconds=0)` читает результат; ожидание ограничено 30 секундами.
* `queued`, `claimed`, `dispatching`, `ambiguous` не означают выполнение.
* Успешный ответ: `state=settled`, `completed=true`, непустой `reply` без ошибки.
* Повтор того же задания тому же коллеге из того же входящего сообщения сохраняет ID и не вызывает отправку снова.
* Новое сообщение владельца с такой же задачей — новый запрос. Это ограниченная идемпотентность постановки,
  а не гарантия однократности любых внешних действий коллеги.
* При неоднозначном RPC исходный ID остаётся `ambiguous`; проверяется квитанция. Автоматического повторного
  выполнения или запуска запасного CLI нет. Сбой до admission тоже консервативно требует проверки оператором.
* Ответ максимум 16 000 символов; при усечении `truncated=true`. Артефакты коллеги не копируются автоматически.
* В первой версии нет автоматического пробуждения координатора после окончания его хода.
  Результат читается инструментом в текущем ходе либо после следующего сообщения пользователя.

## Разрешение и границы

Профиль координатора, разрешённые каналы и локальные коллеги явно выбираются оператором
при установке и фиксируются в настройках плагина. Значений по умолчанию для идентичности нет.
Наш пример команды вынесен в `example-policy.json`, он не применяется автоматически.
Любой тред выбранного канала допустим, другие каналы/DM/профили — нет. Caller identity берётся из:

1. неизменяемого home менеджера плагина и активного `hermes_scope.current_state().home`;
2. `bound_session_env`, **без fallback к os.environ**;
3. реально привязанного `MessageEvent`: класс native runtime, `internal=False`, разрешённая
   платформа/канал и единственный совпадающий actor;
4. действующего native admission: `executing_admission=True`, `TurnScope` выбранного профиля,
   запись текущего claim в его authority со статусом `started`, совпадающими fence/session и
   `native_text_v1` с исходными channel/thread/profile/actor/post/route, `is_bot=False` и разрешением
   control. Viewer/local/API/automation admission не заменяют этот контракт;
5. запрета cron, delegated child, detached fork и отсутствия одиночного доверенного actor.

Общий gateway восстанавливает событие из native envelope перед выполнением. Поэтому в нём
законно отсутствует `raw_message`, а процессный `_gateway_accepted` снова равен False: они
не являются доказательством выполнения. Проверяется текущий claim authoritative storage,
а не эти поля и не сведения от модели. Если исходный post ещё присутствует, его
`id/user_id/channel_id` дополнительно сверяются; `props.from_bot` и source.is_bot запрещены.
Диагностика admission-отказов содержит только ограниченные boolean-факты, без текста сообщений,
путей, account ID, токенов или медицинских данных.

В tool schema нет profile/path/author/channel/thread/source/owner/ID параметров. Отправитель и ID
создаются адаптером. Чтение квитанции разрешено тому же пользователю в той же сессии/треде.
После `/new`, сжатия с изменением session_id либо смены пользователя квитанция может потребовать
ручного восстановления оператором: автоматического ослабления ownership нет.

Прямой вызов `bot_live_delivery` обходит **поверхность** canonical `message_agent`, поэтому плагин
является отдельно авторизованным транспортным адаптером с собственным fail-closed admission.
Используются штатная authority, ticket, owner routing и durable receipt. Права самого коллеги
не уменьшаются. Это доверенный Python-код внутри gateway, а не sandbox против root/других плагинов.

Глубина 1 и запрет повторного ответа обеспечиваются для пути **этого адаптера**: коллеги не получают
его инструменты, callback не отправляет backmessage, дочерние контексты отказываются.
Коллеги сохраняют собственный `message_agent` и другие инструменты. Запрет дальнейшего делегирования
в тексте задачи — инструкция, не техническая изоляция. Отправляется честный native `author.hops=1`;
штатный `gateway.bot_loop_guard` остаётся действовать. Не обещать hard depth=1 для всех механизмов Hermes.
Не включать глобальный приём ботов Mattermost. Максимум 3 незавершённых задачи адаптера и 8 задач
на одно исходное сообщение. Другие native лимиты независимы.

## Установка оператором / интеграция мастера

Предварительно: зафиксировать версию Hermes, проверить API и сохранить конфигурацию/папки до изменения.
При активном ходе дождаться его окончания. Транспорт использует внутренний Python API установленного
Hermes: совместимость проверяется при запуске и после обновлений. Нет заявленной совместимости со всеми версиями.

1. Скопировать `dz_team_dispatch/` в `<profile-home>/plugins/dz_team_dispatch/` без `__pycache__`.
2. Скопировать `skill/SKILL.md` в `<profile-home>/skills/dz-team-dispatch/SKILL.md`.
3. Установить настройки **только** профиля координатора, сохраняя остальные поля:

```yaml
plugins:
  entries:
    dz_team_dispatch:
      enabled: true
      settings:
        enabled: true
        coordinator_profile: выбранный-профиль
        allowed_channel_ids: [точный-id-канала-mattermost]
        targets: [локальный-профиль-исследователя, локальный-профиль-рецензента]
        max_pending: 3
```

4. Включить плагин штатным `hermes -p <профиль> plugins enable dz_team_dispatch` от владельца
   профиля. `plugins.entries.<id>.enabled` само по себе **не** добавляет standalone-плагин в
   native `plugins.enabled`: без штатного admission он будет показан в discovery, но tools=0.
   Не править allowlist напрямую в обход PM: native команда проверяет совместимость/зависимости
   и сохраняет selection транзакционно. Автоматический installer делает тот же native вызов.
5. К эффективному `platform_toolsets.mattermost` добавить `dz_team_dispatch`, сохранив все прежние
   инструменты и defaults. Не заменять дефолтный список единственным новым toolset.
6. Нужен запуск Python-плагина внутри gateway. При `plugins.isolation: host` привязанный контекст
   не передаётся автоматически: адаптер откажет; не отключать изоляцию всего профиля вслепую.
   Если установка использует host isolation, сначала согласовать интеграцию либо использовать canonical handoff.
7. Файлы должны принадлежать UID/GID Hermes, не быть доступны на запись другим пользователям.
   Леджер `<profile-home>/runtime/dz_team_dispatch/` создаётся с 0700, записи 0600.
8. Перечитать плагины штатным control socket выбранного профиля по команде ниже.
   Контейнер и общий gateway перезапускать не требуется. Новые инструменты и prompt намеренно
   применяются со следующей сессии: проверять в новом MM-треде, а не в уже выполняющемся ходе.

Read-only проверка внутри контейнера, в каталоге репозитория:

```bash
/opt/hermes/.venv/bin/python scripts/team_bridge/selfcheck.py --profile-home /opt/data/profiles/my-coordinator --profile my-coordinator --channel aaaaaaaaaaaaaaaaaaaaaaaaaa --targets team-product,team-research,team-engineer,team-reviewer,team-knowledge,team-publisher,team-ops --discover
```

Она не отправляет задачи и не запускает отсутствующие authority. Вызов извне рабочего MM-хода
намеренно не может подтвердить caller admission. Для этого необходима настоящая сквозная проверка.

Тесты на хабе:

```bash
python3 -m unittest discover -s scripts/tests -p test_team_bridge.py -v
```

## Автоматический installer / API мастера

Исполнять установленным Python Hermes, от владельца профиля либо root с сохранением UID/GID.
Не запускает и не перезапускает gateway, не отправляет сообщения, не исполняет задания коллег;
после сохранения конфигурации пробует штатную горячую активацию выбранного профиля:

```bash
/opt/hermes/.venv/bin/python scripts/team_bridge/install.py --home /opt/data/profiles/my-coordinator --profile my-coordinator --channel aaaaaaaaaaaaaaaaaaaaaaaaaa --targets team-product,team-research,team-engineer,team-reviewer,team-knowledge,team-publisher,team-ops
```

Это синтетический пример; явно укажите существующие профиль, канал и адресатов своей команды.
`--channel` можно повторить до 8 раз. Максимум 8 локальных адресатов; пути, URL, self-target и дубликаты запрещены.
Профили коллег должны существовать рядом с выбранным профилем. `--source` задаёт каталог исходников плагина.
`--hermes-root` по умолчанию равен `/opt/hermes`; CLI добавляет этот каталог в Python path
и выполняет штатный bootstrap перед импортом Hermes. Одного запуска Python из venv для этого недостаточно.
Installer сохраняет backup, проверяет native API и isolation, копирует только собственный пакет и skill,
добавляет toolset к существующим эффективным MM toolsets и пишет конфигурацию native atomic writer.
Затем вызывает штатный PM admission `_activate_key(..., enable=True)` установленной версии,
чтобы standalone-плагин попал в native selection. Возвращает `native_plugin_admitted=true`,
но это ещё не подтверждение live registration. Факт включения проверяется через gateway RPC
`plugins.list`: для этого плагина должны быть `enabled=true`, `tools=2`, `error=""` и его toolset.
При ошибке возвращает предыдущие plugin/skill, а конфигурацию откатывает, если она не изменена третьей стороной.
Не перезаписывает одновременно изменённую чужую конфигурацию; сохранённый backup нужен для ручного разбора.
Если PM уже успел изменить selection, а общий исход неоднозначен, сохраняет установленный пакет
и backup для ручного восстановления: не удаляет код потенциально активного плагина.

API для общего мастера:

```python
install(
    home=Path("/opt/data/profiles/selected-coordinator"),
    source=Path("scripts/team_bridge/dz_team_dispatch"),
    policy={"caller_profile": "selected-coordinator", "channel_ids": ["actual-channel-id"],
            "targets": ["selected-researcher", "selected-reviewer"], "max_pending": 3},
    package_files=None,
)
```

При передаче пакета через доверенный stdin `package_files` — словарь текстов с четырьмя ключами:
`__init__.py`, `bridge.py`, `plugin.yaml`, `skill/SKILL.md`. Чужие ключи/пути отклоняются.
После успешной записи installer пробует штатный hot reload только выбранного профиля и читает
`plugins.list` из живого gateway. Если там `enabled=true`, ровно два tools, пустая ошибка и
присутствует toolset, возвращает **`plugin_active_tools_next_session`**. При отсутствии gateway,
неподдерживаемом API, отказе reload или неоднозначном RPC возвращает **`configured_activation_pending`**
с полями `activation` и ограниченной причиной. При таком исходе конфигурация остаётся сохранённой;
installer не откатывает потенциально уже загруженный код и не запускает запасной gateway.
Ни один статус установки не подтверждает выполнение коллегой: `live_task_tested=false`.
После успешной активации проверить настоящий MM-ход в новом треде. При pending оператор сначала
проверяет живой gateway, затем при необходимости использует ручную команду ниже; не повторять
создание конфигурации без выяснения результата первой попытки.

## Активация без перезапуска контейнера

Для проверенной установленной версии с multiplex gateway есть штатная функция
`gateway.control_socket.reload_gateway_plugins`. Она отправляет verb `reload-plugins`
общему gateway, но передаёт home только выбранного профиля. Указанный home должен уже
обслуживаться этим gateway. Выполнить на VPS от оператора Docker:

```bash
docker exec -u 10000:10000 -i hermes-desktop /opt/hermes/.venv/bin/python - <<'PY'
import json
import sys
from pathlib import Path
sys.path.insert(0, '/opt/hermes')
import hermes_bootstrap
from gateway.control_socket import reload_gateway_plugins
answer = reload_gateway_plugins(
    Path('/opt/data'),
    profile_home=Path('/opt/data/profiles/my-coordinator'),
    timeout=30,
)
print(json.dumps(answer, ensure_ascii=False))
assert answer and answer.get('reloaded') is True
assert 'dz_team_dispatch' in answer.get('plugins', [])
PY
```

Имя контейнера, UID/GID, root home и profile home здесь условные; определите их диагностикой для своей установки.
Для другой установки взять её фактические значения; не угадывать UID и путь control socket.
Ответ `reloaded=true` подтверждает rediscovery, а не выполнение задания коллегой. Проверить
`activations` на `load_error`/отсутствующие зависимости и начать новый тред разрешённого канала.
Штатный ответ честно откладывает tools/prompt до следующей сессии; platform handlers он
переподключает сразу. Отказ/отсутствие ответа не заменять вторым gateway или слепым рестартом.

## Приёмка рабочего пути

Из нового треда разрешённого канала попросить координатора вызвать `dz_team_dispatch` для team-research:
«Техническая проверка без инструментов и изменений: ответь точно DZ_TEAM_LOCAL_OK».
Затем вызвать `dz_team_status` с полученным ID до терминального результата. Проверить:

* постановка разрешена настоящему человеку; target authority действительно приняла ID;
* ответ именно `DZ_TEAM_LOCAL_OK`, а не только `queued`;
* возврат пользователю в том же MM-треде; лишних backmessage в Bot Chat координатора нет;
* повтор одного tool call не создаёт вторую delivery;
* другой тред, актор, канал и дочерний агент не читают квитанцию;
* после рестарта повторное чтение того же ID сохраняет результат;
* после тайм-аута нет повторной постановки с новым ID.

Отдельно проверить доступность текущих инструментов и ответа профиля после применения. Развёртывание
файлов без этой проверки не означает готовность делегирования. Полезные задачи с записью/публикацией
не использовать как первый тест. Remote Cloud.ru/A2A в этот адаптер не входят.

## Откат

Сохранить `plugins.entries.dz_team_dispatch.settings.enabled=false`, отключить plugin entry
и убрать только этот toolset из Mattermost, сохранив остальные. Затем обязательно выполнить
штатный `reload_gateway_plugins` для выбранного профиля и проверить успешный ответ: изменение
файла само по себе не является подтверждением немедленного отключения работающего плагина.
Handler проверяет `settings.enabled` при каждом вызове, но policy/allowlist заморожены при
регистрации и новые policy вступают в силу только после rediscovery. Не полагаться на один
флаг в файле как аварийное ограждение без подтверждённого применения в runtime.
Native selection отключать штатным `hermes -p <профиль> plugins disable dz_team_dispatch`,
сохраняя другие плагины; не ограничиваться только полем `entries`.
Вернуть прежнюю конфигурацию/папки из предварительной копии и снова перечитать выбранный профиль.
Не удалять runtime ledger и native receipts: уже принятые задачи могут продолжать выполняться.
Отключение адаптера не отменяет их. Проверить их состояние отдельно; исходящие сообщения повторно не посылать.
