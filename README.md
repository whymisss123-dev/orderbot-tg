# OrderRunnersVerify — Telegram-бот верификации (хостинг, только Telegram)

Верификация участников Discord через Telegram: заявка → карточка админу → подтверждение (выдача роли в Discord) или отклонение (бан в Discord и в боте).

## Запуск

```bash
pip install -r requirements.txt
python tg_bot.py
```

## Переменные окружения

| Ключ | Значение |
|---|---|
| `TELEGRAM_TOKEN` | токен Telegram-бота (@BotFather) |
| `DISCORD_TOKEN` | токен Discord-бота (тот же, что у Discord-хоста) |
| `DISCORD_GUILD_ID` | ID сервера Discord |
| `VERIFIED_ROLE_ID` | роль, выдаваемая после подтверждения |
| `TG_ADMIN_IDS` | Telegram ID админов через запятую |
| `TG_ADMIN_CHAT_ID` | общий чат для карточек, `0` — карточки в ЛС каждому админу |
| `TG_BAN_CHAT_ID` | чат для бана отклонённых, `0` — бан только в боте |
| `VERIFY_DB_PATH` | путь к SQLite, по умолчанию `verify.db` рядом (опционально) |
| `LOG_LEVEL` | `INFO` |

Токены в `config.json` намеренно пустые — задаются только через переменные окружения.

## Права Discord-бота на сервере

- `Manage Roles` (роль бота выше выдаваемой);
- `Ban Members`.

## Примечание

Бот держит свою базу `verify.db`: заявки, коды, баны. Вход по кнопке панели: Discord-бот присылает персональную подписанную ссылку `?start=v1...` (HMAC от Discord ID и времени), этот бот проверяет подпись секретом `VERIFY_SECRET` (если не задан — `DISCORD_TOKEN`, он есть на обоих хостах) и сразу создаёт заявку без ввода ID/username. Срок жизни ссылки — `verification_code_ttl_minutes` (30 мин). Ручной ввод Discord ID / @username в боте тоже работает как запасной вариант. Не запускай одновременно с локальным `bot.py` на одном `TELEGRAM_TOKEN` — будет `Conflict`.
