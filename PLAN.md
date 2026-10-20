# mail2tg — IMAP → Telegram relay bot (План, v1)

## 1. Цели
- Публичный Telegram-бот: пользователь подключает IMAP-ящик(и), входящие письма доставляются в чат/канал/группу.
- Только приём (IMAP). Отправка ответов (SMTP) — не сейчас, архитектура не ломает добавление потом.
- Пересылка вложений (до 50 МБ лимит Bot API), корректный разбор HTML/multipart писем, доступ к исходнику .eml по кнопке.
- Письма >50 МБ — не пересылаем, шлём уведомление «письмо пропущено: размер N МБ».
- Анти-абьюз + квоты (бот публичный), approval новых ящиков.
- Web-админка: лимиты, пользователи, approve/reject, статус воркеров, логи доставки.
- Готовность к подпискам/оплате: модель тарифов уже в БД, биллинг прикручивается позже.

## 2. Стек и модель процессов
- Python 3.12, один контейнер:
  - FastAPI (uvicorn) — web-админка + (опц.) API статистики
  - aiogram 3 — бот, poller-режим, запуск как asyncio-таск внутри lifespan того же приложения
  - imapclient — IMAP (IDLE + fallback poll, reconnect-логика)
  - email (stdlib) — парсинг MIME, html2text — HTML→markdown, aiosqlite/SQLAlchemy 2 — БД
  - cryptography (Fernet) — шифрование паролей ящиков в БД
- SQLite в volume (единая БД у бота и админки) — достаточно для публичного бота на moderate-аудитории; переход на Postgres будет безболезненным (SQLAlchemy).
- Один процесс = одна точка отказа, простой деплой, общие очереди.

## 3. Структура (одна каталоговая корка)
```
/root/mail2tg/
├── PLAN.md                  # этот файл
├── README.md
├── .env.example
├── docker-compose.yml
├── Dockerfile
├── requirements.txt
└── app/
    ├── main.py              # lifespan: бд + uvicorn + aiogram + worker pool
    ├── config.py            # pydantic-settings (.env)
    ├── db/                  # модели, сессия, миграции (простые, без alembic на старте)
    ├── imap/                # worker pool, IDLE/poll, крипто, валидация подключения
    ├── mail/                # форматтер (html/text), вложения, .eml-экспорт
    ├── bot/                 # aiogram handlers, FSM, middlewares (квоты/rate-limit), keyboards
    └── admin/               # FastAPI: auth, routes, jinja2-шаблоны, static
```

## 4. Модель данных
- users — tg_id PK, is_admin, status(active/banned), plan_id, created_at
- plans — id, name, max_mailboxes, approval_required, created_at (по умолчанию: `free` = 1 ящик)
- mailboxes — id, user_id, name, host, port, use_ssl, imap_user, pass_encrypted(Fernet), folder(INBOX), status(pending/active/error/stopped), created_at, last_check, last_error
- routes — mailbox_id → chat_id (человек/группа/канал), 1 ящик → N точек доставки
- delivered — (mailbox_id, message_id) dedup, chat_id, status(delivered/skipped_oversize/failed), created_at
- settings — key/value: global_max_mailboxes, per_user_override (по tg_id), approval_required
- rate_events — (tg_id, action, ts) для rate-limit
- billing (заготовка): subscriptions — user_id, plan_id, activated_at, expires_at

## 5. Конвейер доставки
1. Worker (asyncio-таск на активный ящик): IDLE; при новых UID → fetch
2. Размеровая проверка: total payload > 50 МБ → запись skipped_oversize, уведомление, дальше
3. Форматтер: subject + From + Date → шапка; тело: text/plain как есть; HTML → html2text → markdown; split по 4096 знаков Bot API
4. Пакет сообщений в каждый route-чат:
   - `📩 Тема` | `от: name <mail>` | `дата`
   - тело (markdown)
   - вложения файлами (каждое ≤50 МБ), именованные как в письме
   - inline-кнопки: `📄 Исходник .eml` | `📝 HTML-версия` (html-файл)
5. dedup по Message-ID (fallback: hash(envelope+subject+date)) — ретраи/ITIP-дубли не затапливают чат

## 6. Пользовательский флоу (бот)
- `/start` — онбординг
- `/mailbox add` — FSM: host, port, SSL, login, password → live-валидация IMAP-логина → проверка квот (global + user) → статус:
  - approval_required=ON → `pending`, уведомление «ждёт одобрения админа»
  - OFF → `active`, старт воркера сразу
- `/mailbox list`, `/mailbox del`, `/mailbox stop|start`
- `/routes add <chat>` — привязка чата под ящиком (личный/группа/канал; проверка, что бот там)
- Ошибки (auth, conn, quota) — человекочитаемое, с причиной из last_error
- Rate-limit: ≤N попыток add/час с 1 TG-id (N из settings)

## 7. Web-админка (FastAPI + Jinja2, без сборки frontend)
Auth: одиночный admin-пароль из .env → сессионный cookie (HS256 валидный ~12ч), позже — TOTP.
- Dashboard: всего юзеров / активных ящиков / pending / ошибок за час, живые воркеры
- Users: список, статус (ban/active), лимит по юзеру (override), plan
- Mailboxes: таблица, статусы, принудительный recheck, kill, удаление
- Approvals: pending-очередь, approve / reject (с причиной в /mailbox list пользователя)
- Settings: global_max_mailboxes, approval_required, rate-limit, per-user overrides
- Logs: delivered (последние 500, фильтр по юзеру/статусу)

## 8. Безопасность
- Пароли IMAP: Fernet (ключ из env, хранится в том БД-сторонами)
- Rate-limit на add/mailbox, бан юзера — immediate stop всех воркеров юзера
- Admin API: только с cookie-сессионным, CSRF-token на формух, rate-limit логина
- .eml/html отдаётся только юзеру владельца ящика (проверка владельца)
- Никаких публичных сетевых портов кроме: 80/443 (admin — по желанию, можно internal-only + reverse-proxy/tailnet)

## 9. Тест-план (до деплоя)
- Локальная связка: контейнер `maildev` (IMAP+SMTP тестовый) → скрипт шлёт письма (plain, html, multipart, большое вложение) → бот в dev-боте → проверка: форматы, вложения, dedup (дубль), oversize-skip
- Unit: форматтер (html-edge-cases), квоты, rate-limit
- Man: approval-флоу, переполнение лимитов, ban

## 10. Фазы
- Ф1 (MVP, согласуется): каркас + db + worker + форматтер + delivery + dedup + oversize-skip
- Ф2 (public-readiness): add-mailbox FSM, routes, квоты + rate-limit + approval gate, web-админка (auth+users+approvals+mailboxes+settings+logs)
- Ф3 (deploy): docker-compose, .env, деплой на бэкенд, мониторинг (health-endpoint + simple log metrics)
- Ф4 (позже): тарифы + billling-интегратор, SMTP-ответы, статистика/поиск в истории

## 11. Открытые вопросы
1. Деплой-хост: какой (docker-vl / lab / другой VPS)? Нужда: docker, домен (опц. для admin-web), свободный порт
2. Bot token: есть или создаём через BotFather
3. Admin-web: наружу (reverse proxy) или только internal/tailnet?
4. Название бота для BotFather (заглушка: `@m2tg_inbox_bot`)
5. Стартовый default: approval ON + 1 ящик/юзер — ок?
