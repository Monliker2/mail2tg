"""Email provider presets + human setup instructions (bot UI).

Presets prefill IMAP host/port so the wizard skips straight to login.
Instructions are step-by-step app-password guides (each provider blocks
plain passwords for IMAP clients).
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Provider:
    key: str
    name: str
    imap_host: str | None = None   # None = no public IMAP (see note)
    imap_port: int = 993
    needs_app_password: bool = True
    note: str = ""                 # one-line extra for the wizard
    instructions: str = ""         # multi-line guide (plain text)


PROVIDERS: dict[str, Provider] = {
    "gmail": Provider(
        key="gmail",
        name="Google / Gmail",
        imap_host="imap.gmail.com",
        imap_port=993,
        instructions=(
            "🟢 <b>Gmail</b> — настройка (5 минут)\n\n"
            "1. Открой <a href=\"https://myaccount.google.com/signinoptions/two-step-verification\" target=\"_blank\">2FA</a> — включи, если выключен (обойти нельзя).\n"
            "2. Там же внизу — <b>Приложения-пароли</b> (App passwords) → выбери устройство «Mail» → назови «mail2tg» → создать.\n"
            "3. Получишь пароль из 16 символов — это и есть пароль для бота (не основной).\n"
            "4. Вернись к боту и отправь его как ответ на «Шаг 2. Пароль».\n\n"
            "Сервер: <code>imap.gmail.com:993</code>, логин — полный e-mail.\n"
            "IMAP в Gmail включён по умолчанию."
        ),
    ),
    "yandex": Provider(
        key="yandex",
        name="Yandex",
        imap_host="imap.yandex.ru",
        imap_port=993,
        instructions=(
            "🟢 <b>Яндекс</b> — настройка (3 минуты)\n\n"
            "1. Открой <a href=\"https://id.yandex.ru/profile/>безопасность\" target=\"_blank\">Профиль → Безопасность</a>.\n"
            "2. Включи <b>двухэтапную верификацию</b>, если выключена.\n"
            "3. Там же — <b>Пароли приложений</b> → создать пароль для «Мобильных и почтовых клиентов».\n"
            "4. Скопируй сгенерированный 8-символьный пароль (покажута один раз) — это пароль для бота.\n\n"
            "Сервер: <code>imap.yandex.ru:993</code>, логин — полный e-mail (например you@yandex.ru)."
        ),
    ),
    "mailru": Provider(
        key="mailru",
        name="Mail.ru / Инкognito",
        imap_host="imap.mail.ru",
        imap_port=993,
        instructions=(
            "🟢 <b>Mail.ru</b> — настройка (3 минуты)\n\n"
            "1. Войди на <a href=\"https://mail.ru\" target=\"_blank\">mail.ru</a> в браузере.\n"
            "2. В левом меню — <b>Настройки → Безопасность</b>.\n"
            "3. Если нет 2FA — включи (смс/приложение).\n"
            "4. Ниже — <b>Пароль для приложений</b> / «Доступ сторонних приложений» → создать пароль.\n"
            "5. Скопируй его — это пароль для бота.\n\n"
            "Сервер: <code>imap.mail.ru:993</code>, логин — полный e-mail.\n"
            "Inkognito-ящики (ink.in) — сервер тот же, паролем служит пароль из настроек ящика."
        ),
    ),
    "icloud": Provider(
        key="icloud",
        name="iCloud (Apple)",
        imap_host="imap.mail.me.com",
        imap_port=993,
        instructions=(
            "🟢 <b>iCloud Mail</b> — настройка (3 минуты)\n\n"
            "1. Открой <a href=\"https://appleid.apple.com\" target=\"_blank\">appleid.apple.com</a> → войди.\n"
            "2. <b>Вход и безопасность → Пароли-приложения</b> (App-Specific Passwords).\n"
            "3. Сгенерируй новый (название — «mail2tg») → скопируй.\n"
            "4. Это пароль для бота (главный пароль Apple в IMAP не принимает).\n\n"
            "Сервер: <code>imap.mail.me.com:993</code>, логин — полный e-mail iCloud."
        ),
    ),
    "proton": Provider(
        key="proton",
        name="Proton Mail",
        imap_host=None,
        needs_app_password=False,
        instructions=(
            "🔵 <b>Proton Mail</b> — без публичного IMAP\n\n"
            "Proton не даёт внешнего IMAP-доступа из соображений приватности. Варианты:\n\n"
            "1. <b>Proton Bridge</b> (реcommended): установи на свой компьютер/сервер — он поднимает локальный IMAP на <code>127.0.0.1:1143</code>. Тогда в боте: хост = IP твоей машины + открытая на ней 1143, логин/пароль — те, что заданы в настройках Bridge.\n"
            "2. Проще: используй другой ящик (Gmail/Яндекс/Mail.ru) — Proton синдицируй туда форвардами.\n\n"
            "Bot сейчас Proton напрямую не поддерживает."
        ),
    ),
    "other": Provider(
        key="other",
        name="Другой / свой провайдер",
        imap_host=None,
        instructions=(
            "🟢 <b>Свой провайдер</b>\n\n"
            "Нужны: IMAP-хост, порт (обычно 993/SSL), логин, пароль (лучше пароль приложения, "
            "если провайдер поддерживает). Если нет IMAP — только POP3 → бот не поддержит.\n\n"
            "Подсказка для поддержки: у админского хостинга — хостинг-провайдер всегда даёт "
            "таблицу SMTP/IMAP в панели."
        ),
    ),
}

ORDER: tuple[str, ...] = ("gmail", "yandex", "mailru", "icloud", "proton", "other")


def by_key(key: str) -> Provider:
    if key not in PROVIDERS:
        return PROVIDERS["other"]
    return PROVIDERS[key]


def is_public_imap(key: str) -> bool:
    """True when the preset can drive the wizard immediately."""
    return PROVIDERS[key].imap_host is not None
