mail2tg — self-hosted Telegram-бот для получения писем из IMAP-ящиков и ответа на них через SMTP. Приложение регулярно проверяет подключённые почтовые ящики (с поддержкой IMAP IDLE), пересылает новые письма и вложения в Telegram и предоставляет веб-панель администратора.
Проект не является почтовым сервером: для работы нужен существующий IMAP-ящик. SMTP требуется только для ответа на письма. POP3 не поддерживается.

Возможности
- Подключение почты через мастер в Telegram: Gmail, Яндекс, Mail.ru, iCloud или собственный IMAP-сервер.
- Регистрация пользователей при первом обращении к боту; управление блокировками и лимитами ящиков.
- Подтверждение новых почтовых ящиков администратором (по умолчанию включено).
- Пересылка новых писем, HTML-текста и вложений в личные чаты, группы или темы Telegram.
- Маршруты доставки нескольких чатов для одного ящика, выбор IMAP-папок.
- Ответ на письмо непосредственно в Telegram через настроенный SMTP-аккаунт.
- Загрузка оригинала письма .eml по кнопке «Исходник» (для недавно полученных писем).
- Защита паролей шифрованием Fernet, защита от дублей, лимиты запросов и размера писем.
- Веб-админка с пользователями, ящиками, настройками и журналом доставки.
Требования
- Docker Engine + Docker Compose plugin (docker compose).
- Telegram-бот и токен от @BotFather.
- Доступ контейнера к Telegram Bot API (api.telegram.org:443) и к вашему IMAP-серверу.
- IMAP-учётная запись (чаще всего требуется отдельный пароль приложения).
- Для исходящих ответов — доступ к SMTP-серверу.
Быстрый запуск (Docker Compose)
git clone https://github.com/Monliker2/mail2tg.git
cd mail2tg
cp .env.example .env

# Сгенерируйте ключ шифрования IMAP/SMTP-паролей:
python3 -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'

# И отдельно сгенерируйте секрет веб-сессий:
python3 -c 'import secrets; print(secrets.token_urlsafe(48))'
Если Python-модуль cryptography на хосте отсутствует, ключ можно получить одноразовым контейнером:
docker run --rm python:3.12-slim sh -c 'pip -q install cryptography && python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'
Откройте .env и обязательно задайте:
BOT_TOKEN=123456:your-real-bot-token
ADMIN_TG_IDS=123456789
ADMIN_USER=admin
ADMIN_PASSWORD=replace-with-long-random-password
ADMIN_COOKIE_SECRET=replace-with-generated-random-secret
ENCRYPTION_KEY=replace-with-generated-fernet-key
ADMIN_TG_IDS — ваш числовой Telegram ID (можно несколько, через запятую). ADMIN_USER / ADMIN_PASSWORD — отдельная пара для входа в веб-админку. Не оставляйте примерные значения из .env.example.
docker compose up -d --build
docker compose ps
docker compose logs -f mail2tg
По умолчанию веб-панель доступна на http://localhost:8080/admin/login (либо http://SERVER_IP:8080/admin/login при доступе с другой машины). Порт хоста можно поменять через WEB_PORT=8081 в .env.

Важно: существующий docker-compose.yml публикует порт на всех интерфейсах. Для доступа только с этого компьютера замените строку порта на 127.0.0.1:${WEB_PORT:-8080}:8080, а для удалённого доступа настройте HTTPS через reverse proxy и ограничьте доступ к /admin (VPN, IP allowlist или внешний SSO). Не выставляйте админку в интернет по HTTP.

При первом запуске создаётся SQLite-база в именованном томе mail2tg-data; парольные секреты хранятся в ней в зашифрованном виде. Сохраните ENCRYPTION_KEY вместе с резервной копией базы: смена ключа сделает ранее сохранённые пароли нечитаемыми.
Как пользоваться ботом
1. Откройте своего бота и отправьте /start: пользователь автоматически создастся в базе данных.
2. Отправьте /mailbox add (либо нажмите «Подключить почту»). Выберите провайдера или ручное подключение.
3. Укажите IMAP-хост, порт, TLS, логин и пароль приложения. Для стандартного защищённого IMAP обычно используются 993 / SSL.
4. Бот проверит IMAP-авторизацию. Если включено APPROVAL_REQUIRED=true, администратор должен одобрить новый ящик в веб-панели или командой /admin approve <id>.
5. После активации новые сообщения начнут приходить в ваш личный чат. Письма, существовавшие в папке INBOX на момент подключения, по умолчанию не пересылаются: приложение сохраняет текущий IMAP UID.
Команды:
Команда	Назначение
/start, /help	Начало работы и справка
/mailbox add	Добавить IMAP-ящик
/mailbox list	Просмотреть подключённые ящики и их ID
/mailbox stop <id> / /mailbox start <id>	Остановить / возобновить обработку
/mailbox del <id>	Удалить ящик
/mailbox imap <id>	Изменить IMAP-настройки
/mailbox smtp <id>	Настроить SMTP для ответов
/route add <id>	Направить письма ящика в текущий чат/тему
/route list	Просмотреть маршруты доставки
/me	Проверить статус и доступный лимит
/cancel	Отменить текущий мастер
/admin approve <id> / /admin reject <id>	Одобрить / отклонить ящик (только администратор)


При подключении в личном чате маршрут создаётся автоматически. Для отправки писем в другой чат добавьте бота в этот чат и выполните там /route add <id>. Не подключайте к сторонним чатам личные почтовые ящики без согласия получателей.
Ответы по электронной почте
Один раз выполните /mailbox smtp <id>: укажите SMTP-хост, порт, тип TLS (ssl, starttls или off), логин и пароль. Обычно используют 465/SSL либо 587/STARTTLS. Затем ответьте в Telegram непосредственно на сообщение с письмом — текст будет отправлен как email от вашего имени. Для сопоставления ответа с исходным письмом нужна внутренняя метка, содержащаяся в новых сообщениях от бота. SMTP-ответы включены по умолчанию и могут отключаться администратором.

Безопасность: вводите пароль почты только в личном чате с ботом. Бот предупреждает о том, что введённый пароль остаётся в истории Telegram, даже если его зашифрованная копия в SQLite защищена Fernet. Используйте отдельные пароли приложений с минимальными разрешениями.
Настройки .env
Переменная	Назначение / значение по умолчанию
BOT_TOKEN	Токен Telegram-бота; без него бот не запускается
ADMIN_TG_IDS	ID Telegram-администраторов через запятую
ADMIN_USER, ADMIN_PASSWORD	Учётные данные веб-админки
ADMIN_COOKIE_SECRET	Секрет подписи сессионной cookie
ENCRYPTION_KEY	Ключ Fernet для сохранённых IMAP/SMTP-паролей
WEB_PORT	Опубликованный на хосте порт веб-панели, по умолчанию 8080
APPROVAL_REQUIRED	Подтверждать новые ящики, по умолчанию true
PER_USER_MAX_MAILBOXES	Лимит ящиков пользователя, по умолчанию 1
GLOBAL_MAX_MAILBOXES	Общий лимит активных/ожидающих ящиков, по умолчанию 100
RATE_ADD_PER_HOUR	Лимит попыток добавления в час, по умолчанию 10
SMTP_REPLIES_ENABLED	Разрешение исходящих SMTP-ответов, по умолчанию true
ATTACHMENT_MAX_BYTES	Ограничение размера, по умолчанию 52428800 (50 МиБ)
POLL_INTERVAL_SECONDS	Интервал опроса без IMAP IDLE, по умолчанию 60
MAIL_HOST_ALLOWLIST	Допустимые хосты/CIDR для IMAP/SMTP, пустая строка = без ограничений
HEALTHZ_ALLOWED_IPS	Доступ к /healthz, по умолчанию только 127.0.0.1,::1
DB_PATH	Путь к SQLite, в контейнере /data/mail2tg.db


Полный перечень актуальных настроек находится в [config.py](app/config.py). В .env.example также есть исторические переменные платёжного модуля; текущий код приложения не реализует платёжные операции.
Администрирование и эксплуатация
Войдите на /admin/login. В панели доступны пользователи (бан/разбан, лимиты), почтовые ящики (подтверждение, запуск, остановка), настройки и журнал.
# Состояние и логи
docker compose ps
docker compose logs --tail=100 -f mail2tg

# Обновление
git pull
docker compose up -d --build

# Резервная копия SQLite (остановка исключает запись в БД)
docker compose stop mail2tg
docker run --rm -v mail2tg_mail2tg-data:/data:ro -v "$PWD":/backup alpine \
  tar czf /backup/mail2tg-data-backup.tar.gz -C /data .
docker compose start mail2tg
Имя Docker-тома проверьте через docker volume ls (зависит от проекта и версии Compose). Не выкладывайте .env, базу и бэкапы в публичный Git. Для полноценного восстановления нужны и данные тома, и исходный ENCRYPTION_KEY.

/healthz по умолчанию закрыт для внешних адресов, включая хост за Docker NAT. Это нормально: docker compose ps показывает внутренний Docker healthcheck, а запрос с внешнего IP может возвращать 403.
Автоматические тесты
Три уровня тестов не требуют реального Telegram-аккаунта или рабочего почтового ящика.
Уровень	Что запускается	Зависимости
Unit	Форматирование, криптография, проверка cookie	Python
Smoke	Запуск FastAPI с настоящим lifecycle, /healthz, вход/выход из админки	Python + временная SQLite
Integration	Регистрация пользователей, лимиты, подтверждение IMAP-ящика, SMTP → IMAP → Telegram mock, защита от дублей, SMTP-ответ	Python + GreenMail в Docker


Один запуск всего набора (Docker)
docker compose -f docker-compose.test.yml up --build --abort-on-container-exit --exit-code-from tests
docker compose -f docker-compose.test.yml down -v
Контейнеры не публикуют почтовые порты на хосте. Тестовые сообщения остаются внутри GreenMail; Telegram API подменён. down -v удаляет только тома тестового Compose-проекта.
Запуск конкретной группы (локально)
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt -r requirements-test.txt

python -m pytest -v -m 'not integration and not smoke'  # Unit
python -m pytest -v -m smoke                            # Smoke
Для интеграционных проверок необходим GreenMail. В Compose можно запускать только integration:
PYTEST_ADDOPTS='-m integration' docker compose -f docker-compose.test.yml up \
  --build --abort-on-container-exit --exit-code-from tests
docker compose -f docker-compose.test.yml down -v
GitHub Actions
Workflow .github/workflows/tests.yml содержит три независимых задания unit, smoke, integration, запускается на push, pull_request и вручную (workflow_dispatch). Unit-проверки создают coverage.xml и прикладывают его как artifact; падение любого задания обозначает ошибку CI. Для обязательного контроля перед merge добавьте эти три status check в branch protection rules.
Безопасность
Smoke создаёт отдельную временную базу SQLite и отключает запуск Telegram polling (BOT_TOKEN=''). Тестовый Compose передаёт DB_PATH=/tmp/mail2tg-tests.sqlite3, использует только фиктивные ключи и не монтирует production volumes.
