# mail2tg

Публичный Telegram-бот: подключаешь IMAP-ящик(и), входящие письма доставляются
в чат/группу/канал. Пересылка вложений, разбор HTML/multipart, доступ к исходнику
`.eml`. Письма >50 МБ не пересылаются — присылается уведомление.

- Импорт (приём) — **IMAP**. Отправка ответов (SMTP) — не в этой версии.
- Web-админка (FastAPI в том же процессе): лимиты, пользователи, approve, статус воркеров, логи.
- Один контейнер, SQLite в volume.

См. `PLAN.md` и `app/` — структура в одном корне.

## Быстрый старт (dev)
```bash
cd mail2tg
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

# сгенерить ключ шифрования паролей ящиков
python3 -c 'from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())'

cp .env.example .env   # заполнить BOT_TOKEN, ADMIN_*, ENCRYPTION_KEY
python -m app.main
```

## Продакшен (docker)
```bash
cp .env.example .env   # заполнить
docker compose up -d --build
docker compose logs -f
```

## Тест
```bash
python -m pytest -q        # см. tests/
pytest -q -k format        # только форматтер
```
