# mail2tg — установка в Docker

Один контейнер: бот (long-polling) + веб-админка + пул IMAP-воркеров.
Наружу слушает только порт админки (по умолчанию 8080). IMAP — только исходящие.

## Требования
- Docker Engine 24+ и Docker Compose v2
- Свободен порт 8080 (или задайте `WEB_PORT`)

## Установка с нуля (3 минуты)

```bash
cd /root/mail2tg

# 1) Ключ шифрования паролей ящиков (Fernet). Сохраните его!
python3 -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
# (в .venv проекта: .venv/bin/python ...)

# 2) Конфигурация
sed -e "s|^ENCRYPTION_KEY=.*|ENCRYPTION_KEY=<КЛЮЧ_С_ШАГА_1>|" .env.example > .env
#    затем отредактируйте .env:
#      BOT_TOKEN=*** от @BotFather)
#      ADMIN_TG_IDS=<ваш telegram id>
#      ADMIN_USER / ADMIN_PASSWORD — логин веб-админки
#      ADMIN_COOKIE_SECRET — длинная случайная строка (48+ символов)
#    лимиты по умолчанию: GLOBAL_MAX_MAILBOXES=100, PER_USER_MAX_MAILBOXES=1

# 3) Сборка и запуск
docker compose up -d --build

# 4) Проверка
docker compose ps                        # статус healthy
docker compose logs -f --tail 100
curl -fsS http://127.0.0.1:8080/healthz # {"ok":true,...}
# веб-админка: http://<host>:8080/admin/login
```

## Обновление кода

```bash
cd /root/mail2tg
git pull                 # (или перескопируйте app/)
docker compose up -d --build
# данные в volume mail2tg_data — не теряются
```

## Остановка и удаление

```bash
docker compose down            # остановить, volume остаётся (данные на месте)
docker compose down -v         # ПОЛНОЕ удаление: контейнер + volume mail2tg_mail2tg-data
docker rmi mail2tg:latest      # и образом (не обязательно, пересоберётся)
```

Полезно знать:
- В этой версии compose (v5, `name:` в файле) имена артефактов проекта:
  контейнер `mail2tg`, volume `mail2tg_mail2tg-data`, сеть `mail2tg_default`.
  На хосте с чужими проектами это позволяет безопасно чистить только mail2tg,
  не затронув остальные контейнеры:

      docker rm -f mail2tg
      docker volume rm mail2tg_mail2tg-data
      docker network rm mail2tg_default
      docker rmi mail2tg:latest

  (апробировано: после полного удаления namespace пуст, другие проекты целы)
- Данные (SQLite, зашифрованные пароли ящиков, лимиты, логи доставок)
  лежат в `/data` внутри контейнера → этот volume.
- Сменили `ENCRYPTION_KEY`, потеряли его, или переехали между хостами с новым
  ключом — все сохранённые IMAP-пароли станут нечитаемыми (ящики пересоздать).
  Ключ — это «пароль от базы», держите его как пароль.
- `WEB_PORT` (compose override) — смена опубликованного порта:
  `WEB_PORT=18080 docker compose up -d --build`
- Бот без `BOT_TOKEN` поднимется в режиме «только веб-админка»
  (предупреждение в логах) — удобно для проверки деплоя.
