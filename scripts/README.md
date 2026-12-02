# Автоматический мастер

Запускайте на хосте, где работает нужный Hermes, под владельцем native-инсталляции либо пользователем с доступом к Docker. Для system gateway явный перезапуск требует `sudo`; сам мастер права не повышает. Python 3 и стандартная библиотека нужны на хосте. Зависимости Hermes используются из его существующей среды — поверх агента ничего не устанавливается.

```bash
python3 scripts/onboard.py --diagnose
```

Без `--apply` мастер не изменяет конфигурацию, участников каналов и сообщения. Если сред несколько, в терминале предложит выбор; без терминала остановится и попросит точные параметры. Ошибка доступа к Docker не считается отсутствием контейнеров.

Явная диагностика профиля в контейнере:

```bash
python3 scripts/onboard.py --diagnose \
  --container hermes-desktop --profile my-coordinator \
  --channel CHANNEL_ID --bot-username my-coordinator \
  --url https://chat.example.org --json
```

Native-инсталляция:

```bash
python3 scripts/onboard.py --diagnose \
  --home /home/agent/.hermes --profile default \
  --channel CHANNEL_ID --bot-username my-bot --json
```

`CHANNEL_ID` замените точным ID из Mattermost, не именем/URL. В примерах домен и имена условные. При нестандартной упаковке уточните `--source` и `--python` путями **внутри** выбранной среды. Мастер читает launcher как текст и распознаёт managed Python; shell-код launcher при обследовании не исполняется.

Для изменения:

```bash
python3 scripts/onboard.py --apply
```

Мастер запросит агента, канал и ожидаемое имя бота, HTTPS URL и токен скрытым вводом. Enter вместо токена сохраняет существующий. Для замены сервера существующий токен автоматически не переиспользуется: нужен новый явно введённый токен. Командного аргумента `--token` нет.

Неинтерактивный запуск принимает путь `--token-file /private/path/token`, сам файл — обычный, без symlink, права `0600`. Не коммитьте его. Если токен уже сохранён в профиле, `--token-file` не нужен. При `--apply` всегда обязательны точные `--channel` и `--bot-username`.

Проверки перед записью:

1. `/users/me` — активный бот, имя совпадает с ожидаемым.
2. Бот видит выбранный канал и состоит в его команде.
3. Участие в канале проверено; только в режиме `--apply` мастер может добавить **этого** бота в **этот** канал с его текущими полномочиями.
4. Если Mattermost не разрешает добавление, мастер выдаёт действие для администратора в UI. Токен администратора не нужен в переписке.

Сохраняются только `MATTERMOST_URL`, `MATTERMOST_TOKEN`, `MATTERMOST_FREE_RESPONSE_CHANNELS` и `MATTERMOST_REPLY_MODE=thread`. Ранее разрешённые каналы сохраняются. Проверки pairing/allowlist пользователей не отключаются; право владельца ещё нужно проверить реальным сообщением.

Перед записью штатная блокировка Hermes защищает `.env`; резервная копия попадает в `<HERMES_HOME>/.mattermost-onboarding-backups/` (`0700`), файлы `0600`. Используется владелец выбранного Hermes, а не случайный root из `docker exec`. При частичной ошибке записи исходный `.env` восстанавливается. Старый и новый интерфейсы штатного `save_env_value` поддерживаются отдельно.

## Делегирование коллегам

Опционально в интерактивном мастере либо явно:

```bash
python3 scripts/onboard.py --apply \
  --container hermes-desktop --profile my-coordinator \
  --channel CHANNEL_ID --bot-username my-coordinator \
  --enable-team-delegation --targets my-research,my-reviewer
```

Это локальные **постоянные профили**, а не временные `delegate_task` и не удалённые VPS. Установка ограниченного моста зависит от совместимости Hermes и выполняется отдельным установщиком из [team_bridge](team_bridge/README.md). Плагин не объявляется работоспособным только по сохранению файлов. Нужны admission, receipt и реальный ответ коллеги. Если установка не завершилась после сохранения Mattermost-настроек, отчёт имеет `PARTIAL_CONFIGURED_DELEGATION_BLOCKED` и exit code `3`.

## Применение в работающем процессе

Свежие сборки Hermes перечитывают профильный `.env` автоматически. Проверяйте свежий reconnect выбранного адаптера и реальную переписку. Мастер не запускает второй gateway и не делает `docker restart` общего Desktop-контейнера.

Явный native restart допустим только для профиля `default` с подтверждённым отсутствием активных ходов:

```bash
sudo python3 scripts/onboard.py --apply \
  --home /home/agent/.hermes --profile default \
  --channel CHANNEL_ID --bot-username my-bot \
  --restart-gracefully --gateway-scope system
```

Для user gateway запускайте под его владельцем с `--gateway-scope user`. Не используйте эту опцию для named profile в общем gateway. Штатный restart сохраняет свои защитные проверки; `--force`, `--all` и принудительного убийства процессов мастер не использует.

## Чтение отчёта

| Поле | Что означает |
|---|---|
| `configured` | Канал включён в free-response, режим адаптера `thread`, членство проверено |
| `connected` | Состояние из доступного runtime snapshot; `null`, если нет подтверждения. Само по себе не доказывает свежую доставку |
| `gateway_runtime.updated_at` | Время снимка; старый файл не подтверждает применение новых настроек |
| `threads_e2e=pending_human_test` | Приёмка нового сообщения и follow-up в треде ещё нужна |
| `sender_authorization.owner_pairing_acceptance` | Pairing владельца не отменён и ещё не подтверждён этим запуском |
| `delegation.team_bridge_entry_enabled` / `team_bridge_policy_enabled` | Сохранены настройки плагина и его адресной политики; этого недостаточно для допуска плагина Hermes |
| `delegation.team_bridge_native_allowlisted` | Ключ плагина присутствует в штатном `plugins.enabled`; включение выполняет native Plugin Manager |
| `delegation.team_bridge_config_enabled` | Совпали настройки entry, policy и native allowlist; явное выключение в `plugins.disabled` отсутствует |
| `delegation.live_registration` / `authority_rpc` | `not_verified`: чтение конфигурации не доказывает регистрацию инструментов в работающем gateway или доступность коллег |
| `delegation.cross_bot_acceptance` | Результат коллеги надо проверить отдельно от факта установки |

`--output /private/report.json` сохраняет несекретный отчёт с правами `0600`; не размещайте его в Git. Exit `0` — конфигурация подтверждена, **не вся сквозная приёмка**; `2` — нужны данные/изменения; `3` — блокер либо частичная установка.

## Проверки кода

```bash
python3 -m unittest discover -s scripts/tests -v
python3 -m py_compile scripts/onboard.py scripts/runtime_probe.py scripts/mm_api.py
```

Unit-тесты проверяют отказы, дедупликацию каналов, частичный rollback, совместимость setter, безопасный выбор среды, отсутствие токена в argv и запрет переноса сохранённого токена на новый endpoint. Они не заменяют реальный Mattermost и реального коллегу.
