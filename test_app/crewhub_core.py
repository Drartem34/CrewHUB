"""CrewHub (тестова версія): облік змін з перевіркою робочого Wi-Fi за IP.

Один файл логіки: база SQLite, годинник зміни, контроль Wi-Fi, табелі, запити,
журнали аудиту, payroll. Сторінки лежать у templates/.
"""
import base64
import csv
import functools
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import math
import os
import random
import re
import secrets
import socket
import sqlite3
import sys
import zipfile
import threading
import time
from datetime import date, datetime, timedelta
from functools import wraps
import urllib.error
import urllib.request
from urllib.parse import urlencode, urlsplit

from flask import (Flask, Response, abort, flash, g, has_app_context, has_request_context, jsonify, redirect, render_template, send_file,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _setup_timezone():
    """Години роботи, ніч, вихідні й табелі рахуються в місцевому часі сервера. На VPS він зазвичай UTC —
    тоді нічна надбавка й робочий час з'їхали б на 2–3 години. CREWHUB_TZ задає пояс явно; без нього
    сервер з UTC переходить на Europe/Kyiv, а звичайний ПК лишає свій (він і так налаштований правильно)."""
    want = os.environ.get("CREWHUB_TZ")
    if not want and time.timezone == 0 and time.daylight == 0:
        want = "Europe/Kyiv"
    if not want or not hasattr(time, "tzset"):  # Windows: пояс задається в системі
        return None
    for name in ((want, "Europe/Kiev") if want == "Europe/Kyiv" else (want,)):  # стара tzdata знає лише Kiev
        if os.path.exists(os.path.join("/usr/share/zoneinfo", name)):
            os.environ["TZ"] = name
            time.tzset()
            return name
    return None


SERVER_TZ = _setup_timezone() or (time.tzname[0] if time.tzname else "")


def _default_data_dir():
    home = os.path.expanduser("~")
    if home.startswith("~") or not os.path.isabs(home):  # служба без домашньої папки
        return os.path.join(os.path.dirname(BASE_DIR), "CrewHub-data")
    return os.path.join(home, "CrewHub-data")


# Папка даних: база, особові папки, копії, журнали, settings.ini і server_id. Лежить ОКРЕМО від коду
# (за замовчуванням ~/CrewHub-data): нову версію програми можна розпакувати поверх старої чи в будь-яку іншу
# папку — люди, зміни, правила й точки лишаються. CREWHUB_DATA задає інше місце (флешка, другий диск).
DATA_DIR = os.path.abspath(os.path.expanduser(os.environ.get("CREWHUB_DATA") or _default_data_dir()))
LEGACY_DB = os.path.join(BASE_DIR, "crewhub_test.db")  # до версії 17 база лежала поруч з кодом
DB_PATH = os.environ.get("CREWHUB_DB", os.path.join(DATA_DIR, "crewhub.db"))
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.ini")  # правила, точки й Wi-Fi текстом (див. settings_file.py)
LOG_DIR = os.path.join(DATA_DIR, "logs")
# Через тунель (Pinggy, ngrok) справжній IP клієнта лежить у X-Forwarded-For. Заголовку віримо лише тоді,
# коли його дописує наш тунель (start.py вмикає це сам для pinggy з xff, або CREWHUB_TRUST_PROXY=1),
# і лише для з'єднань з цього ж комп'ютера. Беремо ОСТАННЮ адресу: її дописав тунель, усе лівіше
# міг написати сам клієнт. Телефон у Wi-Fi не зможе підробити свій IP, дописавши заголовок.
TRUST_PROXY = os.environ.get("CREWHUB_TRUST_PROXY", "0") == "1"

app = Flask(__name__, template_folder=os.path.join(BASE_DIR, "templates"),
            static_folder=os.path.join(BASE_DIR, "static"))
app.secret_key = os.environ.get("CREWHUB_SECRET", "crewhub-test-secret-change-me")
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024  # фото до 5 МБ
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)  # телефон не перелогінюється щоранку
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 86400  # css/js кешуються телефоном (версія в ?v=)
# Захист від CSRF: кука сесії не їде на чужі сайти; явно, не покладаючись на дефолт браузера.
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_HTTPONLY"] = True
CSRF_ON = os.environ.get("CREWHUB_CSRF", "1") != "0"  # вимикається лише в автотестах
UPLOAD_DIR = os.path.join(BASE_DIR, "static", "uploads")
PHOTO_EXT = {"jpg", "jpeg", "png", "webp", "gif"}
APK_PATH = os.path.join(BASE_DIR, "static", "CrewHub.apk")  # Android-застосунок, роздається з сервера

DEFAULT_SETTINGS = {
    "company_name": "CrewHub Test",
    "currency": "грн",
    "wifi_grace_minutes": "2",       # скільки хвилин без пінгу з робочої мережі допускається (браузер)
    "sleep_grace_minutes": "20",     # те саме для застосунку: телефон, який ніхто не чіпає, засинає і пінгує рідше
    "soft_check_minutes": "0",       # м'який облік: 0 — вимкнено; N — телефон зміни перевіряють у випадковий момент
                                     # кожних N хв, і пауза лише після ~2N хв без жодної ознаки (з останньої ознаки)
    "browser_phone_grace_minutes": "10",  # браузер на телефоні без застосунку (напр. iPhone): у кишені сторінка засинає
                                     # і мовчить; пауза — лише після стількох хвилин тиші (і з останнього пінгу)
    "nat_grace_minutes": "45",       # 17.22: телефон за другим роутером/NAT (спільний MAC) — сервер не бачить його сам; поки
                                     # роутер живий, пауза лише після стількох хвилин тиші (і все одно з останнього пінгу)
    "silence_forgive_minutes": "45",  # застосунок «мовчав» (телефон спав), але знову озвався з робочого Wi-Fi —
                                     # цей час рахується. Лише для застосунку: браузер не спить
    "wifi_loss_action": "pause",     # pause | close
    "offline_keeps_counting": "0",   # 1 = втрата зв'язку не ставить зміну на паузу: вона рахується далі до кінця робочого часу
    "wifi_pause_close_minutes": "30",
    "heartbeat_seconds": "20",
    "lunch_enabled": "1",            # показувати працівникам кнопку «Обід»
    "lunch_is_paid": "0",            # 1 = обід не ставить лічильник на паузу
    "lunch_rate_pct": "100",         # оплата обіду у % від ставки (якщо оплачується)
    "rest_enabled": "1",
    "rest_is_paid": "1",
    "rest_rate_pct": "100",
    "weekend_multiplier": "2",       # множник оплати за суботу і неділю (1 = вимкнено)
    "night_multiplier": "3",         # множник за нічні години (1 = вимкнено)
    "night_start": "22:00",
    "night_end": "06:00",
    "sick_auto_approve": "1",
    "auto_start": "1",
    "device_lock": "1",               # зміна починається сама, коли телефон з'являється в робочому Wi-Fi
    "suspicious_failed_logins": "5",  # стільки невдалих входів з одного пристрою за 15 хв — «підбір пароля» (17.11)
    "suspicious_accounts_hour": "3",  # у стільки різних акаунтів за годину з одного пристрою — «вхід у різні акаунти»
    "whatsapp_verify": "0",          # підтверджувати номер при реєстрації кодом у WhatsApp (WhatsApp Cloud API)
    "whatsapp_phone_id": "",         # Phone number ID з кабінету Meta (токен — окремо, не в settings.ini)
    "whatsapp_template": "crewhub_code",  # назва шаблону «Authentication» з кодом
    "whatsapp_lang": "uk",           # мова шаблону
    "telegram_verify": "0",          # підтверджувати номер через Telegram-бота — безкоштовно (17.16; токен — не в settings.ini)
    "https_enabled": "0",            # 17.18: шифрування — HTTPS з безкоштовною назвою DuckDNS і сертифікатом Let's Encrypt (tls.py)
    "https_domain": "",              # назва DuckDNS: crewhub або crewhub.duckdns.org (токен — не в settings.ini)
    "https_port": "443",             # порт HTTPS; зайнятий чи без прав — 5443
    "foreign_phone_action": "flag",  # чужий акаунт (телефон іншої людини): flag — позначати й повідомляти (як у v17); block_shift — не дати почати / вести зміну; block_login — ще й не пустити в акаунт
    "work_start": "09:00",           # звичайні години зміни (якщо в «Графіку» на цей день нічого немає)
    "work_end": "18:00",             # кінець раніше за початок = нічна зміна через північ
    "work_weekends": "0",            # автостарт і в суботу/неділю
    "auto_early_minutes": "30",      # прийшов раніше: зміна все одно рахується з початку робочого часу
    "auto_close_minutes": "90",      # після кінця зміни: стільки без робочого Wi-Fi — зміна закривається
    "end_checks": "3",               # 17.17: після кінця зміни сервер сам перевіряє телефон у Wi-Fi стільки разів (раз на 2 хв);
                                     # немає в усіх — зміна закривається часом, коли телефон бачили востаннє. 0 — вимкнено
        # лікарняний діє одразу, дей-офф і відпустку погоджує модератор
    "late_threshold_minutes": "10",
    "max_shift_hours": "16",
    "default_hourly_rate": "100",    # загальна ставка: для нових працівників і масового оновлення
    "dayoff_per_day": "1",           # скільки людей максимум можуть мати дей-офф в один день (0 = без обмеження)
    "dayoff_per_month": "1",         # скільки дей-оффів на людину за місяць (0 = без обмеження)
    "dayoff_paid": "1",              # дей-офф оплачується як повний робочий день за ставкою людини
    "registration_open": "1",        # чи можна зареєструватися самому (акаунт чекає підтвердження)
    "lan_scan": "1",                 # шукати всі пристрої в мережі сервера (блок «Пристрої в мережі» в «Огляді»)
    "lan_presence": "1",             # зміна йде, поки телефон у робочому Wi-Fi, навіть якщо браузер заснув (за MAC)
    "battery_dead_pct": "5",         # телефон замовк із зарядом ≤ стільки % і не на зарядці — вважаємо, що розрядився
    "battery_keep_minutes": "240",   # розряджений телефон: зміна рахується до кінця робочого часу, але не довше (0 — вимкнено)
    "outage_credit": "1",            # сервер не працював (немає світла): зміни тривають, цей час зараховується
}

# Правила для кожного налаштування: (тип, межі, назва для повідомлень). Неприпустиме значення не зберігається,
# а зіпсоване в базі (стара версія, ручна правка) читається як стандартне — сервер не падає ні від чого в «Правилах».
SETTING_RULES = {
    "company_name": ("text", 80, "Назва компанії"),
    "currency": ("text", 10, "Валюта"),
    "wifi_grace_minutes": ("int", 1, 120, "Допустима втрата Wi-Fi"),
    "sleep_grace_minutes": ("int", 1, 240, "Допустима тиша застосунку"),
    "browser_phone_grace_minutes": ("int", 0, 120, "Допустима тиша браузера на телефоні"),
    "nat_grace_minutes": ("int", 0, 240, "Допустима тиша телефона за другим роутером (NAT)"),
    "soft_check_minutes": ("int", 0, 60, "М'який облік: перевірка раз на N хв"),
    "silence_forgive_minutes": ("int", 0, 240, "Поблажка за сон телефона"),
    "wifi_loss_action": ("choice", ("pause", "close"), "Дія при втраті Wi-Fi"),
    "offline_keeps_counting": ("bool", "Зміна рахується без зв'язку"),
    "wifi_pause_close_minutes": ("int", 1, 1440, "Закрити паузу через"),
    "heartbeat_seconds": ("int", 5, 600, "Інтервал пінгу"),
    "lunch_enabled": ("bool", "Обід"),
    "lunch_is_paid": ("bool", "Оплачуваний обід"),
    "lunch_rate_pct": ("float", 0, 500, "Оплата обіду, %"),
    "rest_enabled": ("bool", "Пауза"),
    "rest_is_paid": ("bool", "Оплачувана пауза"),
    "rest_rate_pct": ("float", 0, 500, "Оплата паузи, %"),
    "weekend_multiplier": ("float", 0, 10, "Множник вихідних"),
    "night_multiplier": ("float", 0, 10, "Множник нічних годин"),
    "night_start": ("time", "Початок ночі"),
    "night_end": ("time", "Кінець ночі"),
    "sick_auto_approve": ("bool", "Автопогодження лікарняного"),
    "auto_start": ("bool", "Автостарт"),
    "device_lock": ("bool", "Лише свій телефон"),
    "foreign_phone_action": ("choice", ("flag", "block_shift", "block_login"), "Чужий акаунт (телефон іншої людини)"),
    "suspicious_failed_logins": ("int", 2, 100, "Підбір пароля: невдалих входів за 15 хв"),
    "suspicious_accounts_hour": ("int", 2, 50, "Різних акаунтів з одного пристрою за годину"),
    "whatsapp_verify": ("bool", "Підтвердження номера в WhatsApp"),
    "whatsapp_phone_id": ("text", 40, "WhatsApp: Phone number ID"),
    "whatsapp_template": ("text", 60, "WhatsApp: назва шаблону"),
    "whatsapp_lang": ("text", 10, "WhatsApp: мова шаблону"),
    "telegram_verify": ("bool", "Підтвердження номера в Telegram"),
    "https_enabled": ("bool", "Шифрування (HTTPS)"),
    "https_domain": ("text", 80, "HTTPS: назва DuckDNS"),
    "https_port": ("int", 1, 65535, "HTTPS: порт"),
    "work_start": ("time", "Початок робочого дня"),
    "work_end": ("time", "Кінець робочого дня"),
    "work_weekends": ("bool", "Робочі вихідні"),
    "auto_early_minutes": ("int", 0, 240, "Ранній прихід"),
    "auto_close_minutes": ("int", 1, 1440, "Закрити після кінця зміни через"),
    "end_checks": ("int", 0, 10, "Перевірок телефона після кінця зміни"),
    "late_threshold_minutes": ("int", 0, 240, "Поріг запізнення"),
    "max_shift_hours": ("int", 1, 48, "Максимальна зміна"),
    "default_hourly_rate": ("float", 0, 1000000, "Загальна ставка"),
    "dayoff_per_day": ("int", 0, 1000, "Дей-оффів на день"),
    "dayoff_per_month": ("int", 0, 31, "Дей-оффів на місяць"),
    "dayoff_paid": ("bool", "Оплачуваний дей-офф"),
    "registration_open": ("bool", "Відкрита реєстрація"),
    "lan_scan": ("bool", "Пошук пристроїв у мережі"),
    "lan_presence": ("bool", "Бачити телефон у Wi-Fi без застосунку"),
    "battery_dead_pct": ("int", 0, 50, "Телефон розрядився, якщо заряд не більше, %"),
    "battery_keep_minutes": ("int", 0, 1440, "Розряджений телефон: зміна рахується ще"),
    "outage_credit": ("bool", "Зараховувати час, коли сервер не працював (немає світла)"),
}


def _number(v):
    """Скінченне число з рядка (кома теж підходить) або None. nan, inf, «2 хв» — None."""
    try:
        x = float(str(v).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def clean_setting(key, raw):
    """Перевірене значення налаштування (рядок у тому вигляді, як воно лежить у базі) або None, якщо воно неприпустиме."""
    rule = SETTING_RULES.get(key)
    v = str(raw if raw is not None else "").strip()
    if rule is None:
        return v
    kind = rule[0]
    if kind == "bool":
        return v if v in ("0", "1") else None
    if kind == "choice":
        return v if v in rule[1] else None
    if kind == "text":
        v = re.sub(r"[\x00-\x1f]", "", v)[:rule[1]].strip()
        return v or None
    if kind == "time":
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", v)
        if not m or int(m[1]) > 23 or int(m[2]) > 59:
            return None
        return f"{int(m[1]):02d}:{m[2]}"
    if key == "auto_close_minutes" and (m := re.fullmatch(r"(\d{1,2}):(\d{2})", v)):  # вводиться і як 1:30
        v = str(int(m[1]) * 60 + int(m[2]))
    x = _number(v)
    lo, hi = rule[1], rule[2]
    if x is None or not lo <= x <= hi:
        return None
    return str(int(x)) if kind == "int" else num_text(x)


def num_text(x):
    """12345.67 → «12345.67», 1000000 → «1000000», 2.0 → «2» (без 6-значного округлення й e+06, як у :g)."""
    return f"{round(x, 6):.6f}".rstrip("0").rstrip(".")


def setting_label(key):
    return SETTING_RULES.get(key, (key,))[-1]


ROLES = {"employee": "Працівник", "teamlead": "Тімлід", "moderator": "Модератор", "admin": "Адміністратор"}
STAFF_ROLES = ("moderator", "admin")                # повне керування (вкладки «Керування»)
DAYOFF_ROLES = ("teamlead", "moderator", "admin")   # дають і редагують дей-оффи
VERSION = "17.23"  # версія сервера — видно в «Правилах» і у вікні сервера (щоб знати, чи оновлення справді запустилось)
DAYOFF_PICK_DAYS = 3                                # стільки днів після дозволу людина може обрати день
STATUSES = {"active": "Активний", "vacation": "У відпустці", "sick_leave": "На лікарняному", "dismissed": "Звільнений",
            "pending": "Чекає підтвердження"}
REQUEST_TYPES = {"day_off": "Дей-офф", "vacation": "Відпустка", "sick_leave": "Лікарняний",
                 "shift_swap": "Обмін змінами", "time_edit": "Редагування часу",
                 "shift_add": "Пропущена зміна"}
REQUEST_STATUSES = {"pending": "Очікує", "approved": "Схвалено", "rejected": "Відхилено", "cancelled": "Скасовано",
                    "granted": "Оберіть день", "expired": "Строк минув"}
ABSENCE_TYPES = ("day_off", "vacation", "sick_leave")
LIVE_STATES = ("on_site", "on_break", "wifi_lost", "idle_wifi", "late", "scheduled", "absent", "off")
EVENTS = {"start": "Почав зміну", "stop": "Закрив зміну", "break_start": "Почав перерву",
          "break_end": "Завершив перерву", "heartbeat_foreign_ip": "Пінг з чужої мережі",
          "wifi_lost": "Втрата Wi-Fi", "wifi_restored": "Wi-Fi відновлено", "denied": "Відмова",
          "server_downtime": "Сервер не працював", "auto_start": "Зміна почалась автоматично",
          "auto_close": "Зміна закрилась автоматично", "login_other_device": "Вхід у чужий акаунт",
          "login_new_device": "Вхід з нового пристрою", "shift_other_device": "Зміна в чужому акаунті (чужий телефон)",
          "device_recognised": "Свій телефон упізнано", "battery_dead": "Телефон розрядився",
          "outage_credit": "Сервер не працював: час зараховано", "shift_new_device": "Зміна з нового пристрою",
          "login_failed": "Невдалий вхід", "brute_force": "Підбір пароля", "account_hopping": "Вхід у різні акаунти",
          "blocked_device": "Заблокований пристрій", "phone_verified": "Номер підтверджено в WhatsApp",
          "shared_mac": "Спільний MAC: кілька телефонів", "mac_changed": "Телефон змінив адресу Wi-Fi (MAC)",
          "phone_verified_tg": "Номер підтверджено в Telegram", "network_downtime": "Роутер не працював: мережа впала",
          "presence_kept": "Зміну втримала ознака присутності", "presence_wake": "Push «прокинься» на телефон",
          "on_duty_set": "Керівник: працівник на роботі", "on_duty_unset": "Керівник зняв «на роботі»"}
# Підозрілі входи й зміни (див. foreign_device): у журналі червоні, рахуються в «Безпека сьогодні».
# 17.11: підбір пароля, вхід у різні акаунти з одного пристрою, спроба із заблокованого пристрою
SUSPICIOUS_EVENTS = ("login_other_device", "login_new_device", "shift_other_device", "shift_new_device",
                     "brute_force", "account_hopping", "blocked_device")

SCHEMA = """
create table if not exists settings (key text primary key, value text not null);
create table if not exists locations (id integer primary key, name text not null unique, address text,
  is_active integer not null default 1, wifi_ssid text, wifi_password text);
create table if not exists networks (id integer primary key, location_id integer not null references locations(id) on delete cascade,
  cidr text not null, label text, unique(location_id, cidr));
create table if not exists users (id integer primary key, username text not null unique, password_hash text not null,
  full_name text not null, role text not null default 'employee', job_title text, department text,
  location_id integer references locations(id), phone text, telegram text, whatsapp text, photo_url text,
  hourly_rate real not null default 0, hire_date text, status text not null default 'active',
  must_change_password integer not null default 0);
create table if not exists schedule (id integer primary key, user_id integer not null references users(id) on delete cascade,
  location_id integer references locations(id), starts_at integer not null, ends_at integer not null, note text);
create table if not exists shifts (id integer primary key, user_id integer not null references users(id) on delete cascade,
  location_id integer references locations(id), started_at integer not null, ended_at integer,
  status text not null default 'active', close_reason text, hourly_rate real not null,
  last_seen_at integer not null, last_seen_ip text, start_ip text, end_ip text, device text,
  is_edited integer not null default 0, note text, bg_ok integer not null default 0);
create table if not exists breaks (id integer primary key, shift_id integer not null references shifts(id) on delete cascade,
  kind text not null, is_paid integer not null, started_at integer not null, ended_at integer,
  rate_pct real not null default 100, reason text, notified integer not null default 0);
create table if not exists adjustments (id integer primary key, user_id integer not null references users(id) on delete cascade,
  amount real not null, reason text not null, day text not null, created_by integer, created_at integer not null);
create table if not exists requests (id integer primary key, user_id integer not null references users(id) on delete cascade,
  type text not null, status text not null default 'pending', starts_on text, ends_on text,
  shift_id integer references shifts(id) on delete cascade, proposed_start integer, proposed_end integer,
  schedule_id integer references schedule(id) on delete cascade, swap_with_id integer references users(id),
  swap_accepted integer, comment text, reviewer_id integer, review_comment text, created_at integer not null,
  grant_until integer);
create table if not exists conn_log (id integer primary key, user_id integer, shift_id integer, event text not null,
  ip text, location_id integer, allowed integer not null, device text, details text, created_at integer not null);
create table if not exists audit (id integer primary key, actor_id integer, action text not null, entity text not null,
  entity_id integer, target_user_id integer, changes text, created_at integer not null);
create table if not exists notifications (id integer primary key, user_id integer not null, title text not null,
  body text, created_at integer not null, is_read integer not null default 0);
create table if not exists meta (key text primary key, value text not null);
-- Web Push (17.19): браузери/iPhone, де людина натиснула «Увімкнути сповіщення» (див. push.py)
create table if not exists push_subscriptions (id integer primary key, user_id integer not null references users(id) on delete cascade,
  endpoint text not null unique, p256dh text not null, auth text not null, ua text, created_at integer not null, last_ok_at integer);
create index if not exists push_subscriptions_user on push_subscriptions(user_id);
-- Телефони людей: запам'ятовуються під час реєстрації (або перший, з якого прийшов автопінг).
-- Автозміна вмикається лише з телефона, прив'язаного до людини. IP у Wi-Fi змінюється, тож ключ — ідентифікатор пристрою
create table if not exists devices (id integer primary key, user_id integer not null references users(id) on delete cascade,
  device_key text not null, name text, first_ip text, last_ip text, created_at integer not null, last_seen_at integer,
  unique(user_id, device_key));
-- Хто з якого пристрою заходив (вхід, реєстрація, пінги). Не стирається при виході з акаунта: за нею сервер
-- знає, чий це телефон, навіть якщо його ніде не прив'язано. phone = 1 — телефон (застосунок чи мобільний браузер)
create table if not exists device_history (id integer primary key, user_id integer not null references users(id) on delete cascade,
  device_key text not null, mac text, fingerprint text, phone integer not null default 0, last_ip text,
  first_at integer not null, last_at integer not null, unique(user_id, device_key));
create index if not exists device_history_key on device_history(device_key);
create index if not exists device_history_mac on device_history(mac);
-- Заблоковані адміном пристрої (17.11): «по залізу» — за MAC (адреса Wi-Fi-чипа) і кодом пристрою. Відбиток сам не
-- блокує: в однакових телефонів він однаковий. Такий пристрій не увійде, не зареєструється і не почне зміну
create table if not exists blocked_devices (id integer primary key, device_key text, mac text, fingerprint text,
  label text, reason text, user_id integer, created_by integer, created_at integer not null);
-- Старі короткі коди браузера (web- + 8 hex, 32 біти) → новий 128-бітний (17.21): код переноситься в усіх таблицях,
-- а старий, якщо його надішле ще не оновлена вкладка, впізнається як той самий пристрій
create table if not exists device_aliases (old text primary key, new text not null, created_at integer not null);
-- Спільні MAC (17.13): за одним MAC кілька телефонів — підсилювач Wi-Fi підміняє MAC телефонів своїм, або другий
-- роутер на точці ховає всі телефони за своїм IP і MAC. Такий MAC не впізнає телефон — людей розрізняємо за кодом
-- пристрою, відбитком і акаунтом
create table if not exists shared_macs (mac text primary key, first_at integer not null, last_at integer not null, note text);
-- Підтвердження номера через Telegram-бота (17.16): одноразовий код у посиланні t.me/бот?start=код, чат, результат
create table if not exists tg_links (token text primary key, user_id integer not null references users(id) on delete cascade,
  created_at integer not null, expires_at integer not null, chat_id integer, verified_at integer, result text);
-- Коди підтвердження номера через WhatsApp (17.11): хеш коду, термін, спроби
create table if not exists phone_codes (user_id integer primary key references users(id) on delete cascade,
  code_hash text not null, sent_at integer not null, expires_at integer not null, attempts integer not null default 0,
  sends integer not null default 1);
-- Довгоживучий токен «запам'ятати мене»: видається після входу, лежить у cookie на телефоні/в браузері.
-- За ним людина входить автоматично, навіть якщо IP телефона чи сервера змінився. Не прив'язаний до IP (IP ненадійний).
create table if not exists remember_tokens (id integer primary key, user_id integer not null references users(id) on delete cascade,
  selector text not null unique, validator_hash text not null, name text, device text,
  created_at integer not null, last_used_at integer, last_ip text, expires_at integer not null);
-- Аватарки лежать у базі (єдине джерело правди): переживають видалення чи відтворення особової папки.
-- Копія avatar.jpg у папці — лише для зручності перегляду, сервер роздає зображення саме з бази.
create table if not exists avatars (user_id integer primary key references users(id) on delete cascade,
  data blob not null, mime text not null, ext text not null, updated_at integer not null);
-- Чия особова папка застаріла. Тригери нижче ловлять будь-яку зміну даних людини,
-- фоновий потік profiles.py переписує її папку (пінги last_seen_at не рахуються)
create table if not exists dirty_users (user_id integer primary key);
-- Усі пристрої в мережі сервера (і незареєстровані): заповнює lan.py. Ключ — MAC
-- Коли сервер не працював (вимкнули світло, перезапуск, сон комп'ютера): з точністю до 15 с (alive_at)
create table if not exists outages (id integer primary key, started_at integer not null, ended_at integer not null);
create table if not exists lan_devices (mac text primary key, ip text not null, name text, model text, vendor text,
  user_id integer references users(id) on delete set null, first_seen integer not null, last_seen integer not null);
create trigger if not exists dirty_users_ins after insert on users begin insert or ignore into dirty_users values (new.id); end;
create trigger if not exists dirty_users_upd after update on users begin insert or ignore into dirty_users values (new.id); end;
create trigger if not exists dirty_shifts_ins after insert on shifts begin insert or ignore into dirty_users values (new.user_id); end;
create trigger if not exists dirty_shifts_upd after update of user_id, location_id, started_at, ended_at, status, close_reason,
  hourly_rate, is_edited, note on shifts begin insert or ignore into dirty_users values (new.user_id); insert or ignore into dirty_users values (old.user_id); end;
create trigger if not exists dirty_shifts_del after delete on shifts begin insert or ignore into dirty_users values (old.user_id); end;
create trigger if not exists dirty_breaks_ins after insert on breaks begin
  insert or ignore into dirty_users select user_id from shifts where id = new.shift_id; end;
create trigger if not exists dirty_breaks_upd after update on breaks begin
  insert or ignore into dirty_users select user_id from shifts where id = new.shift_id; end;
create trigger if not exists dirty_breaks_del after delete on breaks begin
  insert or ignore into dirty_users select user_id from shifts where id = old.shift_id; end;
create trigger if not exists dirty_requests_ins after insert on requests begin insert or ignore into dirty_users values (new.user_id); end;
create trigger if not exists dirty_requests_upd after update on requests begin insert or ignore into dirty_users values (new.user_id); end;
create trigger if not exists dirty_requests_del after delete on requests begin insert or ignore into dirty_users values (old.user_id); end;
create trigger if not exists dirty_adj_ins after insert on adjustments begin insert or ignore into dirty_users values (new.user_id); end;
create trigger if not exists dirty_adj_upd after update on adjustments begin insert or ignore into dirty_users values (new.user_id); end;
create trigger if not exists dirty_adj_del after delete on adjustments begin insert or ignore into dirty_users values (old.user_id); end;
create trigger if not exists dirty_sched_ins after insert on schedule begin insert or ignore into dirty_users values (new.user_id); end;
create trigger if not exists dirty_sched_upd after update on schedule begin
  insert or ignore into dirty_users values (new.user_id); insert or ignore into dirty_users values (old.user_id); end;
create trigger if not exists dirty_sched_del after delete on schedule begin insert or ignore into dirty_users values (old.user_id); end;
-- Індекси: без них кожен пінг і кожна сторінка перебирають усі зміни за всі роки
create index if not exists shifts_user_start on shifts(user_id, started_at);
create index if not exists shifts_start on shifts(started_at);
create index if not exists shifts_open on shifts(status) where status != 'closed';
create index if not exists breaks_shift on breaks(shift_id);
create index if not exists schedule_user_start on schedule(user_id, starts_at);
create index if not exists schedule_start on schedule(starts_at);
create index if not exists requests_user on requests(user_id, type, status);
create index if not exists requests_status on requests(status);
create index if not exists adjustments_user_day on adjustments(user_id, day);
create index if not exists conn_log_created on conn_log(created_at);
create index if not exists conn_log_user on conn_log(user_id, id);
create index if not exists notifications_user on notifications(user_id, is_read);
create index if not exists audit_target on audit(target_user_id, id);
"""

BACKUP_DIR = os.environ.get("CREWHUB_BACKUP_DIR", os.path.join(DATA_DIR, "backups"))
# Особові папки: people/<Ім'я>/ з профілем, змінами, відсутностями, аватаркою. Синхронізує profiles.py
PEOPLE_DIR = os.environ.get("CREWHUB_PEOPLE_DIR", os.path.join(DATA_DIR, "people"))
RECOVERED = {"from_backup": False}  # check_db відновив базу з копії: profiles.py підтягне свіжі дані з папок
BACKUP_KEEP = int(os.environ.get("CREWHUB_BACKUP_KEEP", "30"))
# «Завантажити копію» в «Правилах» кладе файл окремо: скільки б разів не натиснули, щоденні копії не витісняються
MANUAL_BACKUP_DIR = os.path.join(BACKUP_DIR, "manual")
MANUAL_KEEP = 3
LOG_KEEP_DAYS = int(os.environ.get("CREWHUB_LOG_KEEP_DAYS", "180"))  # журнал підключень; зміни і зарплата не видаляються

log = logging.getLogger("crewhub")  # куди писати — налаштовує start.py (logs/crewhub.log з ротацією)
_lock = threading.RLock()  # SQLite + фоновий потік: серіалізуємо записи
# Перевірка пароля (scrypt) бере ~32 МБ пам'яті і ~0,1 с процесора. 200 входів одночасно з'їли б кілька ГБ,
# тому одночасно перевіряємо не більше 4 паролів, решта чекає в черзі.
_people_lock = threading.RLock()  # запис особових папок і їх бекап не перетинаються
_hash_slots = threading.BoundedSemaphore(int(os.environ.get("CREWHUB_HASH_SLOTS", "4")))


class Throttle:
    """Обмеження спроб (вхід, реєстрація, перевірка пароля) без сторонніх бібліотек: ковзне вікно в пам'яті.
    Перезапуск сервера скидає лічильники — це прийнятно, перебір однаково впреться в ліміт знову."""

    def __init__(self):
        self.lock = threading.Lock()
        self.hits = {}

    def recent(self, key, window):
        """Скільки спроб за останні window секунд і через скільки секунд найстаріша з них «згорить»."""
        t = time.time()
        with self.lock:
            q = [x for x in self.hits.get(key, ()) if t - x < window]
            if q:
                self.hits[key] = q
            else:
                self.hits.pop(key, None)
            return len(q), (int(window - (t - q[0])) + 1 if q else 0)

    def add(self, key):
        t = time.time()
        with self.lock:
            self.hits.setdefault(key, []).append(t)
            if len(self.hits) > 20000:  # не даємо лічильникам з'їсти пам'ять: прибираємо тих, хто давно мовчить
                for k in [k for k, q in self.hits.items() if t - q[-1] > 3600]:
                    del self.hits[k]

    def clear(self, key):
        with self.lock:
            self.hits.pop(key, None)

    def reset(self):
        with self.lock:
            self.hits.clear()


_throttle = Throttle()
# (ключ, кількість, вікно в секундах): перевищив хоч одне — чекає, пароль навіть не перевіряється.
# Загального ліміту «на акаунт з будь-яких IP» навмисно немає: інакше будь-хто, набравши чужий номер
# 50 разів, заблокував би людині (чи єдиному адміну) вхід. Перебір з одного IP обмежують два ліміти нижче.
LOGIN_LIMITS = (("acct-ip", 5, 900), ("ip", 20, 900))


def _shared_ip(ip):
    """IP, за яким стоїть невідомо скільки людей (тунель без X-Forwarded-For — усі з 127.0.0.1): ліміт «на IP»
    тут покарав би всіх за чужі помилки, тож його не рахуємо (ліміт «акаунт + IP» лишається)."""
    addr = work_ip(ip)
    return addr is None


def login_blocked(acct, ip):
    """Секунд до наступної дозволеної спроби входу, або 0."""
    keys = {"acct-ip": f"login:{acct}:{ip}", "ip": f"login-ip:{ip}"}
    wait = 0
    for kind, limit, window in LOGIN_LIMITS:
        if kind == "ip" and _shared_ip(ip):
            continue
        n, left = _throttle.recent(keys[kind], window)
        if n >= limit:
            wait = max(wait, left)
    return wait


def login_failed(acct, ip):
    _throttle.add(f"login:{acct}:{ip}")
    if not _shared_ip(ip):
        _throttle.add(f"login-ip:{ip}")


def wait_text(seconds):
    m = max(1, (seconds + 59) // 60)
    return f"Забагато невдалих спроб. Спробуйте через {m} хв"


def verify_password(pw_hash, password):
    with _hash_slots:
        return check_password_hash(pw_hash, password)


def hash_password(password):
    with _hash_slots:
        return generate_password_hash(password)


def meta_get(conn, key, default=None):
    row = conn.execute("select value from meta where key = ?", (key,)).fetchone()
    return row[0] if row else default


def meta_set(conn, key, value):
    conn.execute("insert into meta(key, value) values (?, ?) on conflict(key) do update set value = excluded.value", (key, str(value)))


# ---------------------------------------------------------------------------
# База
# ---------------------------------------------------------------------------
def connect():
    conn = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma foreign_keys = on")
    # WAL: читання не блокують запис, тож одночасні пінги 100 телефонів не ловлять «database is locked»;
    # busy_timeout: другий запис в ту саму мить чекає до 15 с замість помилки «database is locked»
    conn.execute("pragma journal_mode = wal")
    conn.execute("pragma busy_timeout = 15000")
    conn.execute("pragma synchronous = normal")
    return conn


def db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def _close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def now():
    return int(time.time())


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def local_ips():
    """Усі приватні IPv4 цього комп'ютера (Wi-Fi, кабель, VPN), основна першою."""
    found = [get_local_ip()]
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(info[4][0])
    except OSError:
        pass
    out = []
    for ip in found:
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if addr.is_private and not addr.is_loopback and not addr.is_link_local and ip not in out:
            out.append(ip)
    return out or ["127.0.0.1"]


# CREWHUB_DEMO: "1" — тестові акаунти й історія змін (демо-застосунок), "users" — лише тестові акаунти (автотести),
# інакше — робоча версія: тільки адміністратор.
DEMO_MODE = os.environ.get("CREWHUB_DEMO", "0")
DEFAULT_ADMIN_PASSWORD = "admin123"  # лише для першого входу: далі система вимагає свій пароль
DEMO_ACCOUNTS = DEMO_MODE in ("1", "users")
DEMO_PEOPLE = [
    ("moder", "moder123", "Марія Модератор", "moderator", "Менеджер зміни", 180, "2024-09-01", "+380500000002"),
    ("ivan", "1234", "Іван Петренко", "employee", "Оператор", 120, "2025-05-01", "+380671234567"),
    ("olha", "1234", "Ольга Коваль", "employee", "Спеціаліст", 110, "2026-02-10", "+380937654321"),
]


def init_db(seed=True):
    """Створює таблиці і, якщо база порожня, тестові дані: акаунти, точку і Wi-Fi зону вашої локальної мережі."""
    try:
        # Будь-який вхід (сервер, recover_admin.py, profiles.py) спершу забирає стару базу з папки програми:
        # інакше тут створилась би порожня нова, і перенесення вже ніколи б не відбулось
        moved = migrate_legacy_data()
        if moved:
            log.warning(moved)
    except Exception:  # noqa: BLE001 — стара база лишається на місці, сервер стартує з новою
        log.exception("Перенесення даних зі старої папки")
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    # Кеші, що віддзеркалюють базу (спільні MAC, заблоковані пристрої): з новою базою — заново
    _shared.update(at=0.0, set=set())
    _mac_seen.clear()
    _mac_pending.clear()
    _mac_ips.clear()
    _end_miss.clear()
    _net.update(gw=None, fails=0, first_fail=None, down_since=None, checked=0.0, recovered=None)
    _blocked["at"] = 0.0
    conn = connect()
    conn.executescript(SCHEMA)
    SYNC.setup(conn)  # 17.23: журнал змін для інших офісів (тригери) і таблиця чужих записів
    cols =[r[1] for r in conn.execute("pragma table_info(users)")]
    if "must_change_password" not in cols:  # база від попередньої версії
        conn.execute("alter table users add column must_change_password integer not null default 0")
    if "folder" not in cols:
        conn.execute("alter table users add column folder text")
    if "whatsapp" not in cols:
        conn.execute("alter table users add column whatsapp text")
    if "model" not in [r[1] for r in conn.execute("pragma table_info(device_history)")]:
        # модель пристрою з його власного User-Agent (17.14): «iPhone», «samsung SM-A515F» — не з того, хто заходив з того ж IP
        conn.execute("alter table device_history add column model text")
    if "phone_verified_at" not in cols:  # коли номер підтверджено кодом у WhatsApp (17.11)
        conn.execute("alter table users add column phone_verified_at integer")
    if "how" not in [r[1] for r in conn.execute("pragma table_info(lan_devices)")]:
        # як пристрій у мережі приписано людині без відкритого CrewHub (17.15): «вручну» (адмін), «за назвою в мережі»
        conn.execute("alter table lan_devices add column how text")
    if "why" not in [r[1] for r in conn.execute("pragma table_info(shared_macs)")]:
        # Чому MAC спільний (17.15): «iPhone і Android», «різні моделі Android»… Позначки без причини — з 17.13–17.14,
        # коли спільним міг стати й MAC одного iPhone з двома браузерами: вони діють лише SHARED_LEGACY_KEEP
        conn.execute("alter table shared_macs add column why text")
    if "grant_until" not in [r[1] for r in conn.execute("pragma table_info(requests)")]:
        conn.execute("alter table requests add column grant_until integer")
    bcols = [r[1] for r in conn.execute("pragma table_info(breaks)")]
    if "rate_pct" not in bcols:
        conn.execute("alter table breaks add column rate_pct real not null default 100")
    if "reason" not in bcols:  # для wifi_loss: 'silence' — телефон замовк (міг заснути), 'left' — справді вийшов з Wi-Fi
        conn.execute("alter table breaks add column reason text")
    if "notified" not in bcols:  # для wifi_loss: 1 — людині й модераторам уже повідомили (пауза не коротка)
        conn.execute("alter table breaks add column notified integer not null default 0")
    scols = [r[1] for r in conn.execute("pragma table_info(shifts)")]
    if "mac" not in scols:
        # MAC телефона в робочому Wi-Fi (версія 17.2): за ним сервер бачить, що телефон на точці, коли браузер спить
        conn.execute("alter table shifts add column mac text")
    if "device_flag" not in scols:  # «other:Ім'я» — зміну почали / вели з телефона іншої людини, «new» — з нового пристрою (17.6)
        conn.execute("alter table shifts add column device_flag text")
    if "device_name" not in scols:  # з якого пристрою почали зміну: «Galaxy S23 (samsung SM-S911B)» — для адмінки (17.6)
        conn.execute("alter table shifts add column device_name text")
    for c in ("battery", "charging", "battery_at", "power_lost_at"):
        if c not in scols:  # заряд телефона з останнього пінгу і коли він розрядився (версія 17.3)
            conn.execute(f"alter table shifts add column {c} integer")
    if "bg_ok" not in [r[1] for r in conn.execute("pragma table_info(shifts)")]:
        # 1 = застосунок працює без обмежень батареї і пінгує щохвилини навіть у сні: тиша = справжня втрата Wi-Fi
        conn.execute("alter table shifts add column bg_ok integer not null default 0")
    for c in ("confirmed_by", "confirmed_at", "confirmed_until"):
        if c not in scols:  # галочка «Працівник на роботі» (17.22): хто й коли поставив, до котрої зміна йде без перевірки зв'язку
            conn.execute(f"alter table shifts add column {c} integer")
    # Відбиток пристрою і MAC (версія 17): сервер упізнає «свій» телефон людини, навіть якщо браузер очистили
    for table in ("devices", "remember_tokens"):
        tcols = [r[1] for r in conn.execute(f"pragma table_info({table})")]
        for c in ("fingerprint", "mac"):
            if c not in tcols:
                conn.execute(f"alter table {table} add column {c} text")
    if not conn.execute("select 1 from device_history limit 1").fetchone() and not meta_get(conn, "device_history_seeded"):
        # Версія 17.5: історія пристроїв з того, що вже відомо — прив'язані телефони і токени входу
        conn.execute("insert or ignore into device_history(user_id, device_key, mac, fingerprint, phone, first_at, last_at)"
                     " select user_id, device_key, mac, fingerprint, 1, created_at, coalesce(last_seen_at, created_at) from devices")
        conn.execute("insert or ignore into device_history(user_id, device_key, mac, fingerprint, phone, first_at, last_at)"
                     " select user_id, device, mac, fingerprint, device like 'app-%', created_at, coalesce(last_used_at, created_at)"
                     " from remember_tokens where device is not null")
        meta_set(conn, "device_history_seeded", 1)
    lcols = [r[1] for r in conn.execute("pragma table_info(locations)")]
    for c in ("wifi_ssid", "wifi_password"):  # Wi-Fi, прикріплений до точки (назва й пароль для QR підключення)
        if c not in lcols:
            conn.execute(f"alter table locations add column {c} text")
    # Старі аватарки лежали лише файлом у папці — переносимо їх у базу, щоб вони не зникали разом з папкою.
    # Усе в try: міграція аватарок ніколи не має завадити запуску сервера.
    try:
        for row in conn.execute("select id, folder from users where photo_url is not null and photo_url != ''"
                                " and id not in (select user_id from avatars)").fetchall():
            f = avatar_file(os.path.join(PEOPLE_DIR, row["folder"])) if row["folder"] else None
            if not f:
                continue
            try:
                with open(f, "rb") as fh:
                    blob = fh.read()
                ext = f.rsplit(".", 1)[-1].lower()
                if blob and ext in PHOTO_MIME:
                    conn.execute("insert or ignore into avatars(user_id, data, mime, ext, updated_at) values (?, ?, ?, ?, ?)",
                                 (row["id"], blob, PHOTO_MIME[ext], "jpg" if ext == "jpeg" else ext, now()))
            except OSError:
                pass
    except sqlite3.Error:
        pass
    # Одна відкрита зміна на людину — правило самої бази (а не лише коду): навіть другий процес сервера
    # чи ручна правка не створять дубль. Дублі зі старих версій закриваються часом останнього пінгу.
    for d in conn.execute("select id, last_seen_at from shifts s where status != 'closed' and exists (select 1 from shifts x"
                          " where x.user_id = s.user_id and x.status != 'closed' and x.id > s.id)").fetchall():
        close_shift(conn, d["id"], d["last_seen_at"], "duplicate")
    conn.execute("create unique index if not exists shifts_one_open on shifts(user_id) where status != 'closed'")
    try:
        # Номер телефону — це логін, тому двох однакових бути не може
        conn.execute("create unique index if not exists users_phone_uq on users(phone) where phone is not null and phone != ''")
    except sqlite3.IntegrityError:
        print("Увага: у базі є однакові номери телефону, вхід за номером для них не працюватиме")
    # Старі версії додавали 127.0.0.0/8 («Цей комп'ютер») як робочу мережу: через тунель це робило «робочим»
    # будь-який запит з інтернету. Такі адреси більше ніколи не вважаються робочими — прибираємо і запис.
    conn.execute("delete from networks where cidr in ('127.0.0.0/8', '127.0.0.1/32', '::1/128')")
    for k, v in DEFAULT_SETTINGS.items():
        conn.execute("insert or ignore into settings(key, value) values (?, ?)", (k, v))
    if not meta_get(conn, "forgive_v2"):
        # Стара поблажка (4 год) дозволяла піти з роботи на кілька годин і отримати за них оплату
        conn.execute("update settings set value = ? where key = 'silence_forgive_minutes' and value = '240'",
                     (DEFAULT_SETTINGS["silence_forgive_minutes"],))
        meta_set(conn, "forgive_v2", 1)
    if not meta_get(conn, "profiles_v2"):
        # Старі особові папки містили хеш пароля: переписуємо всі папки один раз уже без нього
        conn.execute("insert or ignore into dirty_users select id from users")
        meta_set(conn, "profiles_v2", 1)
    # Постійний ідентифікатор цього сервера: застосунок звіряє його, перш ніж віддати cookie входу
    # (у чужій Wi-Fi за тим самим 192.168.x.x може відповідати зовсім інший пристрій). Лежить і в базі,
    # і у файлі поруч: база загубилась чи її створено наново — телефони все одно впізнають сервер
    sid_file = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "server_id.txt")
    sid = meta_get(conn, "server_id")
    if not sid:
        try:
            with open(sid_file, encoding="utf-8") as f:
                saved = f.read(64).strip()
            sid = saved if re.fullmatch(r"[0-9a-f]{16}", saved) else None
        except OSError:
            sid = None
        sid = sid or secrets.token_hex(8)
        meta_set(conn, "server_id", sid)
    try:
        if not os.path.exists(sid_file):
            with open(sid_file, "w", encoding="utf-8") as f:
                f.write(sid)
    except OSError:
        pass
    if not os.environ.get("CREWHUB_SECRET"):
        # Свій випадковий ключ сесій для кожної інсталяції; зберігається в базі, тож після перезапуску
        # сервера ніхто не вилітає з акаунта
        if not meta_get(conn, "secret_key"):
            meta_set(conn, "secret_key", secrets.token_hex(32))
        app.secret_key = meta_get(conn, "secret_key")
    if seed and not conn.execute("select 1 from users").fetchone():
        lan = ipaddress.ip_network(f"{get_local_ip()}/24", strict=False)
        conn.execute("insert into locations(id, name, address) values (1, 'Тестова точка', 'Ваша локальна мережа')")
        conn.execute("insert into networks(location_id, cidr, label) values (1, ?, 'Локальна мережа цього ПК')", (str(lan),))
        people = [("admin", DEFAULT_ADMIN_PASSWORD, "Адмін Адмінович", "admin", "Директор", 0, "2024-01-15", "+380500000001")]
        if DEMO_ACCOUNTS:
            people += DEMO_PEOPLE
        for u, p, name, role, title, rate, hired, phone in people:
            conn.execute(
                "insert into users(username, password_hash, full_name, role, job_title, department, location_id, hourly_rate,"
                " hire_date, phone) values (?, ?, ?, ?, ?, 'Основний відділ', 1, ?, ?, ?)",
                (u, hash_password(p), name, role, title, rate, hired, phone))
        if not DEMO_ACCOUNTS:
            # Стандартний пароль надруковано в README і в консолі: при першому вході адмін задає свій
            conn.execute("update users set must_change_password = 1 where username = 'admin'")
        if DEMO_ACCOUNTS:
            # Ольга за графіком мала вийти 20 хв тому: в моніторингу вона буде «спізнюється».
            olha = conn.execute("select id from users where username = 'olha'").fetchone()[0]
            conn.execute("insert into schedule(user_id, location_id, starts_at, ends_at) values (?, 1, ?, ?)",
                         (olha, now() - 20 * 60, now() + 7 * 3600))
        if DEMO_MODE == "1":
            seed_demo_history(conn)
    elif not DEMO_ACCOUNTS and not meta_get(conn, "demo_removed"):
        # Робоча версія: тестові акаунти з попередніх версій прибираються один раз (папки переїжджають у backups/видалені)
        meta_set(conn, "demo_removed", now())
        conn.commit()
        for username, *_rest, phone in DEMO_PEOPLE:
            u = conn.execute("select * from users where username = ? and phone = ?", (username, phone)).fetchone()
            if u:
                delete_user(conn, u, None)
    if not DEMO_ACCOUNTS:
        # База від старої версії: адмін досі з паролем admin123 — при наступному вході система попросить змінити
        a = conn.execute("select id, password_hash from users where username = 'admin' and must_change_password = 0").fetchone()
        if a and verify_password(a["password_hash"], DEFAULT_ADMIN_PASSWORD):
            conn.execute("update users set must_change_password = 1 where id = ?", (a["id"],))
    conn.commit()
    conn.close()
    setup_push()


def _push_subject():
    try:
        import tls
        return tls.https_url()
    except Exception:  # noqa: BLE001
        return None


def setup_push():
    """Web Push (17.19): ключі VAPID лежать поруч із базою; без pywebpush пуші просто вимкнено."""
    try:
        import push
        push.setup(os.path.dirname(os.path.abspath(DB_PATH)), connect, _lock, _push_subject)
    except Exception:  # noqa: BLE001 — пуші ніколи не заважають запуску сервера
        log.exception("Пуші не налаштовано")


def seed_demo_history(conn):
    """Демо-історія, щоб графіки, табель і зарплата не були порожні: 2 тижні змін і графік на тиждень вперед."""
    rnd = random.Random(7)
    ids = {r["username"]: (r["id"], r["hourly_rate"]) for r in conn.execute("select id, username, hourly_rate from users")}
    plan = {"ivan": (9, 18), "olha": (14, 22), "moder": (10, 19)}
    today = date.today()
    for name, (h_from, h_to) in plan.items():
        uid, rate = ids[name]
        for back in range(13, 0, -1):
            d = today - timedelta(days=back)
            if (d.weekday() + uid) % 7 in (5, 6):  # два вихідні на тиждень у кожного свої
                continue
            start = int(datetime.combine(d, datetime.min.time()).timestamp()) + h_from * 3600 + rnd.randint(-10, 12) * 60
            end = int(datetime.combine(d, datetime.min.time()).timestamp()) + h_to * 3600 + rnd.randint(-15, 25) * 60
            cur = conn.execute("insert into shifts(user_id, location_id, started_at, ended_at, status, close_reason, hourly_rate,"
                               " last_seen_at, last_seen_ip, start_ip, end_ip, device) values (?, 1, ?, ?, 'closed', 'manual', ?, ?,"
                               " '192.168.1.23', '192.168.1.23', '192.168.1.23', 'демо')", (uid, start, end, rate, end))
            day0 = int(datetime.combine(d, datetime.min.time()).timestamp())
            conn.execute("insert into schedule(user_id, location_id, starts_at, ends_at) values (?, 1, ?, ?)",
                         (uid, day0 + h_from * 3600, day0 + h_to * 3600))
            lunch = start + 4 * 3600
            conn.execute("insert into breaks(shift_id, kind, started_at, ended_at, is_paid) values (?, 'lunch', ?, ?, 0)",
                         (cur.lastrowid, lunch, lunch + rnd.choice([30, 40, 45]) * 60))
        for fwd in range(1, 8):
            d = today + timedelta(days=fwd)
            if (d.weekday() + uid) % 7 in (5, 6):
                continue
            base = int(datetime.combine(d, datetime.min.time()).timestamp())
            conn.execute("insert into schedule(user_id, location_id, starts_at, ends_at) values (?, 1, ?, ?)",
                         (uid, base + h_from * 3600, base + h_to * 3600))
    conn.execute("insert into adjustments(user_id, amount, reason, day, created_by, created_at) values (?, 500, ?, ?, ?, ?)",
                 (ids["ivan"][0], "Найкращі відгуки гостей", (today - timedelta(days=3)).isoformat(), ids["admin"][0], now()))


def setting(key, conn=None):
    if conn is None and has_app_context():
        # Сторінка (шаблони, |money на кожну суму) читає налаштування сотні разів — з бази лише раз на запит
        cache = g.get("settings_cache")
        if cache is None:
            cache = g.settings_cache = {r[0]: r[1] for r in db().execute("select key, value from settings")}
        raw = cache.get(key)
    else:
        row = (conn or db()).execute("select value from settings where key = ?", (key,)).fetchone()
        raw = row[0] if row else None
    v = clean_setting(key, raw) if raw is not None else None
    return v if v is not None else DEFAULT_SETTINGS[key]


def setting_int(key, conn=None):
    return int(float(setting(key, conn)))


def setting_float(key, conn=None):
    return float(setting(key, conn))


def audit(conn, actor_id, action, entity, entity_id, target_user_id, changes):
    conn.execute("insert into audit(actor_id, action, entity, entity_id, target_user_id, changes, created_at)"
                 " values (?, ?, ?, ?, ?, ?, ?)",
                 (actor_id, action, entity, entity_id, target_user_id, json.dumps(changes, ensure_ascii=False), now()))


def diff(old, new):
    """Лише змінені поля: {'hourly_rate': [120, 150]}"""
    return {k: [old.get(k), v] for k, v in new.items() if str(old.get(k)) != str(v)}


def notify(conn, user_id, title, body="", url=None):
    """Сповіщення в дзвіночку застосунку + системний пуш на пристрої людини, де ввімкнено сповіщення (17.19).
    Пуш лише стає в чергу фонового потоку — запит не чекає."""
    conn.execute("insert into notifications(user_id, title, body, created_at) values (?, ?, ?, ?)",
                 (user_id, title, body, now()))
    try:
        import push
        push.send(user_id, title, body, url or "/", conn=conn)
    except Exception:  # noqa: BLE001 — пуш ніколи не ламає основну дію
        log.exception("Пуш не поставлено в чергу")


def fmt_day_range(a, b=None):
    """«12.11.2026» чи «12.11–14.11.2026» для тексту сповіщень."""
    try:
        x, y = date.fromisoformat(a), date.fromisoformat(b or a)
    except (TypeError, ValueError):
        return " – ".join(v for v in (a, b) if v)
    if x == y:
        return f"{x:%d.%m.%Y}"
    return f"{x:%d.%m}–{y:%d.%m.%Y}" if x.year == y.year else f"{x:%d.%m.%Y}–{y:%d.%m.%Y}"


def notify_staff(conn, title, body="", roles=STAFF_ROLES):
    for r in conn.execute(f"select id from users where role in ({','.join('?' * len(roles))}) and status not in ('dismissed', 'pending')",
                          roles):
        notify(conn, r[0], title, body)


def expire_grants(conn):
    """Дозволи на дей-офф, за які людина не обрала день вчасно, згорають."""
    if conn.execute("update requests set status = 'expired' where status = 'granted' and grant_until < ?", (now(),)).rowcount:
        conn.commit()


def dayoff_campaign_until(conn):
    """Відкритий збір заявок на дей-офф: поки не мине цей час, у кожного на головному екрані є кнопка «Запросити дей-офф». 0 = збір закрито."""
    try:
        until = int(meta_get(conn, "dayoff_open_until", "0") or "0")
    except (TypeError, ValueError):
        until = 0
    return until if until > now() else 0


def dayoff_campaign_month(conn):
    """Місяць, на який відкрито збір дей-оффів (перший день місяця). Без збору — поточний місяць, а з 20-го — наступний."""
    m = parse_month(meta_get(conn, "dayoff_campaign_month") or "") if meta_get(conn, "dayoff_campaign_month") else None
    if m:
        return m
    today = date.today()
    return (today.replace(day=28) + timedelta(days=4)).replace(day=1) if today.day >= 20 else today.replace(day=1)


def dayoff_pick_ctx(conn, u):
    """Для картки «Дей-офф» під час збору: місяць, межі дат, уже обраний день цього місяця."""
    month = dayoff_campaign_month(conn)
    first, last = month_range(month.strftime("%Y-%m"))
    mine = conn.execute("select starts_on from requests where user_id = ? and type = 'day_off' and status = 'approved'"
                        " and starts_on <= ? and ends_on >= ? order by starts_on limit 1",
                        (u["id"], last.isoformat(), first.isoformat())).fetchone()
    return {"dayoff_month_name": MONTHS_NOM[month.month - 1].lower(), "dayoff_min": max(first, date.today()).isoformat(),
            "dayoff_max": last.isoformat(), "dayoff_mine": mine[0] if mine else None}


def dayoff_missing(conn, month_first):
    """Хто ще без дей-оффу в цьому місяці й не надіслав заявку (працівники, тімліди, модератори — не адміни): не встиг
    обрати під час збору — день ставить керівник (17.17). Надіслав заявку — її погоджує чи відхиляє керівник."""
    first, last = month_range(month_first.strftime("%Y-%m"))
    return conn.execute(
        "select id, full_name from users u where status = 'active' and role != 'admin' and not exists (select 1 from requests r"
        " where r.user_id = u.id and r.type = 'day_off' and (r.status = 'approved' and r.starts_on <= ? and r.ends_on >= ?"
        " or r.status in ('pending', 'granted')))"
        " order by full_name", (last.isoformat(), first.isoformat())).fetchall()


def set_dayoff(conn, uid, day, actor_id, comment=None):
    """Дей-офф одразу затверджено (людина обрала під час збору чи керівник поставив сам). Повертає id запиту."""
    cur = conn.execute("insert into requests(user_id, type, status, starts_on, ends_on, comment, reviewer_id, created_at)"
                       " values (?, 'day_off', 'approved', ?, ?, ?, ?, ?)", (uid, day, day, comment, actor_id, now()))
    apply_absence(conn, conn.execute("select * from requests where id = ?", (cur.lastrowid,)).fetchone())
    audit(conn, actor_id, "INSERT", "requests", cur.lastrowid, uid, {"day_off": [None, day]})
    return cur.lastrowid


def auto_dayoffs(conn, month_first, actor):
    """«Розставити автоматично» (17.17): кожному, хто ще без дей-оффу в місяці, — день, коли він працює (за графіком чи
    загальними годинами), без відсутностей, і так, щоб в один день було не більше dayoff_per_day людей. Обирає найменш
    зайнятий день (рівно розкладає людей по місяцю). Повертає ([(ім'я, день)], [ім'я — не вистачило днів])."""
    first, last = month_range(month_first.strftime("%Y-%m"))
    days, d = [], max(first, date.today() + timedelta(days=1))
    while d <= last:
        if d.weekday() < 5:  # лише будні (17.22)
            days.append(d)
        d += timedelta(days=1)
    per_day = setting_int("dayoff_per_day", conn)
    taken = {x: len(conn.execute("select 1 from requests where type = 'day_off' and status = 'approved' and starts_on <= ? and ends_on >= ?",
                                  (x.isoformat(), x.isoformat())).fetchall()) for x in days}
    done, skipped = [], []
    for u in dayoff_missing(conn, first):
        cands = [x for x in days if (not per_day or taken[x] < per_day)
                 and work_window(conn, u["id"], int(datetime.combine(x, datetime.min.time()).timestamp()) + 13 * 3600)
                 and not dayoff_limit_error(conn, u["id"], x)]
        if not cands:
            skipped.append(u["full_name"])
            continue
        x = min(cands, key=lambda c: (taken[c], hashlib.md5(f"{u['id']}:{c}".encode()).hexdigest()))
        set_dayoff(conn, u["id"], x.isoformat(), actor["id"], "розставлено автоматично")
        taken[x] += 1
        notify(conn, u["id"], "Вам поставлено дей-офф", f"{x:%d.%m.%Y} — розставлено автоматично. Інший день — попросіть керівника")
        done.append((u["full_name"], x))
    return done, skipped


def bulk_dayoffs(conn, month_first, actor, per_day):
    """«Розставити дей-оффи всім на місяць»: кожному активному (не адміну) добирає дей-оффи до норми dayoff_per_month
    лише в будні, не більше per_day людей на день (0 = без обмеження), рівномірно. Без work_window; дні відсутностей
    людини пропускає; поточний місяць — від сьогодні. Повторний виклик не дублює. Повертає (done: {ім'я: [дні]}, short: [ім'я])."""
    first, last = month_range(month_first.strftime("%Y-%m"))
    days, d = [], max(first, date.today())
    while d <= last:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    norm = setting_int("dayoff_per_month", conn) or 1
    taken = {x: 0 for x in days}
    for r in conn.execute("select starts_on, ends_on from requests where type = 'day_off' and status = 'approved'"
                          " and starts_on <= ? and ends_on >= ?", (last.isoformat(), first.isoformat())):
        a, b = parse_day(r[0]), parse_day(r[1])
        if not a or not b:
            continue
        for x in days:
            if a <= x <= b:
                taken[x] += 1
    done, short = {}, []
    for u in conn.execute("select id, full_name from users where status = 'active' and role != 'admin' order by full_name").fetchall():
        have = len(dayoff_days(conn, u["id"], first, last))
        need = norm - have
        if need <= 0:
            continue
        away = set()
        for r in conn.execute("select starts_on, ends_on from requests where user_id = ? and status = 'approved' and type != 'day_off'"
                              " and type in ('vacation', 'sick_leave') and starts_on <= ? and ends_on >= ?",
                              (u["id"], last.isoformat(), first.isoformat())):
            a, b = parse_day(r[0]), parse_day(r[1])
            if a and b:
                away |= {x for x in days if a <= x <= b}
        mine = set(dayoff_days(conn, u["id"], first, last))
        got = []
        for _ in range(need):
            cands = [x for x in days if x not in away and x not in mine and (not per_day or taken[x] < per_day)]
            if not cands:
                break
            x = min(cands, key=lambda c: (taken[c], hashlib.md5(f"{u['id']}:{c}".encode()).hexdigest()))
            set_dayoff(conn, u["id"], x.isoformat(), actor["id"], "розставлено адміном на місяць")
            taken[x] += 1
            mine.add(x)
            got.append(x)
        if got:
            done[u["full_name"]] = sorted(got)
            notify(conn, u["id"], "Вам поставлено дей-офф", ", ".join(f"{x:%d.%m.%Y}" for x in sorted(got))
                   + " — розставлено адміном. Інший день — попросіть керівника")
        if len(got) < need:
            short.append(u["full_name"])
    return done, short


def grant_dayoff(conn, r, actor, comment=None):
    """Схвалений запит на дей-офф без дати = дозвіл: людина сама обирає день протягом DAYOFF_PICK_DAYS днів."""
    until = now() + DAYOFF_PICK_DAYS * 86400
    conn.execute("update requests set status = 'granted', grant_until = ?, reviewer_id = ?, review_comment = ? where id = ?",
                 (until, actor["id"], comment, r["id"]))
    audit(conn, actor["id"], "UPDATE", "requests", r["id"], r["user_id"], {"status": [r["status"], "granted"]})
    notify(conn, r["user_id"], "Дей-офф дозволено", f"Оберіть день до {fmt_dt(until)} у «Мій графік»")


def log_clock(conn, user_id, shift_id, event, ip, location_id, allowed, device=None, details=None):
    conn.execute("insert into conn_log(user_id, shift_id, event, ip, location_id, allowed, device, details, created_at)"
                 " values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (user_id, shift_id, event, ip, location_id, int(allowed), device,
                  json.dumps(details, ensure_ascii=False) if details else None, now()))


# ---------------------------------------------------------------------------
# IP і Wi-Fi зони
# ---------------------------------------------------------------------------
def client_ip():
    ip = (request.remote_addr or "").removeprefix("::ffff:")
    if TRUST_PROXY and ip in ("127.0.0.1", "::1"):
        last = (request.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
        if last:
            ip = last
    return ip.removeprefix("::ffff:")


def work_ip(ip):
    """Адреса, яка взагалі може бути робочою мережею. Сам сервер (127.x, ::1) — ні: через тунель без
    X-Forwarded-For усі запити приходять з localhost, і тоді будь-хто з інтернету був би «на точці»."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if addr.is_loopback or addr.is_unspecified:
        return None
    return addr


def zone_error(net):
    """Чому цю підмережу не можна зробити робочою зоною (None — можна)."""
    if net.prefixlen == 0 or any(net.overlaps(ipaddress.ip_network(x)) for x in ("127.0.0.0/8", "::1/128")):
        return "Адреси самого сервера (127.x) і «увесь інтернет» не можуть бути робочою мережею"
    if net.version == 4 and (net.prefixlen < 8 or (not net.is_private and net.prefixlen < 16)):
        return "Надто широка мережа: вкажіть IP роутера точки або її локальну підмережу"
    if net.version == 6 and net.prefixlen < 32:
        return "Надто широка мережа: вкажіть префікс точки"
    return None


def device_key(sent=None, alias=True):
    """Стабільний ідентифікатор телефона. Застосунок CrewHub додає його до User-Agent (CrewHubDevice/...),
    браузер — випадковий id з localStorage. IP для цього не годиться: у Wi-Fi він щоразу інший.
    Старий короткий код браузера, уже перенесений на новий (device_aliases), повертається новим (17.21)."""
    ua = request.headers.get("User-Agent") or ""
    m = re.search(r"CrewHubDevice/([\w-]{6,64})", ua)
    if m:
        return "app-" + m.group(1)
    sent = (sent or "").strip()
    # Браузер: «web-1a2b3c4d» (старі сторінки слали ще « · Win32» — платформу відкидаємо, ключ той самий,
    # що запам'ятала реєстрація; інакше автозміна в браузері ніколи не впізнавала «свій» телефон)
    if m := re.match(r"(web-[0-9a-f]{4,32})(?![0-9a-f])", sent):
        return device_alias(db(), m.group(1)) if alias else m.group(1)
    return sent[:80] if re.fullmatch(r"[\w .:-]{4,80}", sent) else None


# Де лежить код пристрою: усі місця, куди переноситься старий код браузера (17.21)
DEVICE_COLUMNS = (("devices", "device_key"), ("device_history", "device_key"), ("remember_tokens", "device"),
                  ("shifts", "device"), ("blocked_devices", "device_key"), ("conn_log", "device"))


MIGRATE_WEB_CODES = True  # тести з короткими кодами-фікстурами вимикають (крім тестів самої міграції)


def old_web_key(key):
    """Старий код браузера: «web-» + 4…31 hex (до 17.20 — 8 hex, 32 біти). Новий — «web-» + 32 hex. Застосунок
    («app-…», код з User-Agent) не мігрує: його код задає сам застосунок."""
    return MIGRATE_WEB_CODES and bool(key) and bool(re.fullmatch(r"web-[0-9a-f]{4,31}", key))


def device_alias(conn, key):
    """Новий код для старого вже перенесеного коду браузера, інакше той самий код."""
    if old_web_key(key):
        r = conn.execute("select new from device_aliases where old = ?", (key,)).fetchone()
        if r:
            return r[0]
    return key


def migrate_device(conn, old):
    """Старий короткий код браузера → новий 128-бітний: переносить його в усіх таблицях (DEVICE_COLUMNS) однією
    транзакцією (комітить викликач, під _lock) і запам'ятовує old→new. Повертає новий код (або той самий, якщо
    код не старий). Повторний виклик зі старим кодом повертає вже виданий новий."""
    if not old_web_key(old):
        return old
    if (new := device_alias(conn, old)) != old:
        return new
    new = "web-" + secrets.token_hex(16)
    for table, col in DEVICE_COLUMNS:
        conn.execute(f"update {table} set {col} = ? where {col} = ?", (new, old))
    conn.execute("insert into device_aliases(old, new, created_at) values (?, ?, ?)", (old, new, now()))
    _blocked["at"] = 0.0  # кеш заблокованих — з новим кодом
    for ip, v in list(_mac_pending.items()):
        if v[1] == old:
            _mac_pending[ip] = (v[0], new, v[2])
    return new


FP_RE = re.compile(r"[0-9a-f]{8,32}")


def clean_fp(v):
    """Відбиток пристрою, який рахує сторінка (app.js crewFingerprint): 16 шістнадцяткових символів, або None."""
    v = (v or "").strip().lower()
    return v if FP_RE.fullmatch(v) else None


_mac_cache = {"at": 0.0, "table": {}}


MAC_TTL = 20  # с: таблицю сусідів перечитуємо не рідше (IP міг перейти до іншого телефона)
MAC_TRUSTED = ("REACHABLE", "PERMANENT", "NOARP")  # стани запису, яким віримо: щойно підтверджений або статичний


def client_mac(ip, cached_only=False):
    """MAC, за яким можна впізнавати телефон: з таблиці сусідів (neighbour_mac), але не спільний (shared_macs) —
    за спільним MAC кілька телефонів, тож він нікого не впізнає (17.13)."""
    mac = neighbour_mac(ip, cached_only)
    return None if mac and mac in shared_macs() else mac


_shared = {"at": 0.0, "set": set()}
_mac_seen = {}  # MAC → {код пристрою: (відбиток, коли, хто, система, браузер)} за 15 хв — щоб помітити кілька пристроїв за одним MAC
SHARED_WINDOW = 900     # с: два різні пристрої з одного MAC за цей час — MAC спільний
SHARED_KEEP = 7 * 86400  # с: без нових доказів MAC перестає вважатись спільним
# с: позначка 17.13–17.14 без причини, де за MAC була одна людина (її iPhone з двома браузерами — помилкова), діє лише
# годину без нових доказів. Позначки, де за MAC різні люди («Іван, Ольга»), — як і раніше, 7 днів: це справжній роутер
SHARED_LEGACY_KEEP = 3600
SHARED_ACTIVE = "last_at > ? and (why is not null or note like '%, %' or last_at > ?)"  # умова SQL «MAC зараз спільний»


def shared_args():
    return now() - SHARED_KEEP, now() - SHARED_LEGACY_KEEP


def shared_macs():
    """Спільні MAC (кеш на 30 с)."""
    if time.time() - _shared["at"] > 30:
        try:
            c = connect()
            try:
                rows = c.execute(f"select mac from shared_macs where {SHARED_ACTIVE}", shared_args()).fetchall()
            finally:
                c.close()
            _shared.update(at=time.time(), set={r[0] for r in rows})
        except sqlite3.Error:
            pass
    return _shared["set"]


def ua_platform(ua):
    """(система, модель) з User-Agent: ("ios", None), ("android", "SM-A515F"), ("windows", None)… Модель Android —
    лише справжня (Chrome з урізаним User-Agent пише «K» — тоді None). Невідомо — None."""
    ua = ua or ""
    if re.search(r"iPhone|iPad|iPod", ua):
        return ("ios", None)
    if "Android" in ua:
        import lan
        model = lan.ua_info(ua)[0]
        return ("android", model if model and model != "Android" else None)
    for k, v in (("Windows", "windows"), ("Macintosh", "mac"), ("CrOS", "chromeos"), ("Linux", "linux")):
        if k in ua:
            return (v, None)
    return None


def same_model(a, b):
    """«samsung SM-A515F» (від застосунку) і «SM-A515F» (з Chrome) — одна модель."""
    a, b = a.lower().strip(), b.lower().strip()
    return a == b or a.endswith(" " + b) or b.endswith(" " + a)


def browser_sig(ua):
    """Браузер без версій (як у відбитку): Chrome і Samsung Internet, Safari і вбудований браузер Viber — різні."""
    return re.sub(r"\d+(\.\d+)+", "", re.sub(r"CrewHub\S*", "", ua or "")).strip() or None


def different_devices(k1, fp1, k2, fp2, p1=None, p2=None, b1=None, b2=None, u1=None, u2=None):
    """Чи це точно два різні фізичні пристрої — причина («iPhone і Android») або None. Різні системи (iPhone і
    Android) чи різні моделі Android — так. Два різні коди застосунку — так (код — одна установка на телефоні). Два
    браузери з різними відбитками — так, але лише той самий браузер не на iPhone (17.15): один телефон буває з двома
    браузерами (Chrome і Samsung Internet, Safari і браузер усередині Viber) — у кожного свій код і свій відбиток, а
    Safari в нових iOS сам трохи змінює відбиток, захищаючи від стеження. Застосунок і браузер однієї моделі — не
    відомо: це може бути один телефон (у WebView і Chrome відбитки різні). Без відбитка й моделі — не відомо.
    Два браузери з різними відбитками в акаунтах різних людей — так, і на iPhone (як у 17.13): інакше другий роутер, за
    яким лише iPhone, не ставав би спільним — і тримав би зміни людей, які вже пішли (17.15)."""
    if k1 == k2:
        return None
    if p1 and p2 and {p1[0], p2[0]} == {"ios", "android"}:
        return "iPhone і Android"  # (Linux чи Mac не порівнюємо: так себе показує телефон у режимі «версія для ПК»)
    if p1 and p2 and p1[0] == p2[0] == "android" and p1[1] and p2[1] and not same_model(p1[1], p2[1]):
        return f"різні моделі: {p1[1]} і {p2[1]}"
    if k1.startswith("app-") and k2.startswith("app-"):
        return "два застосунки CrewHub"
    if fp1 and fp2 and fp1 != fp2 and k1[:4] == k2[:4]:
        if u1 and u2 and u1 != u2:
            return "телефони різних людей"
        if "ios" in ((p1 or (None,))[0], (p2 or (None,))[0]) or (b1 and b2 and b1 != b2):
            return None  # одна людина: iPhone чи два браузери одного телефона
        return "два браузери з різними відбитками"
    return None


def observe_mac(conn, user_id, key, fp, ip):
    """Запит з пристрою key: якщо з цього ж MAC щойно (15 хв) був інший пристрій — MAC спільний. Тоді MAC
    стирається з усіх записів (він не впізнає жоден телефон) і адмінам — пояснення (раз)."""
    mac = neighbour_mac(ip, cached_only=True)
    if not (mac and key):
        return
    t = time.time()
    ua = request.headers.get("User-Agent") if has_request_context() else None
    plat, sig = ua_platform(ua) if ua else None, browser_sig(ua) if ua else None
    seen = {k: v for k, v in _mac_seen.get(mac, {}).items() if t - v[1] < SHARED_WINDOW}
    old = seen.get(key) or (None,) * 5
    why, other = None, None
    for k, v in seen.items():
        if why := different_devices(key, fp, k, v[0], plat, v[3], sig, v[4] if len(v) > 4 else None, user_id, v[2]):
            other = (k, v)
            break
    seen[key] = (fp or old[0], t, user_id, plat or old[3], sig or (old[4] if len(old) > 4 else None))
    _mac_seen[mac] = seen
    if len(_mac_seen) > 5000:
        _mac_seen.clear()
    if not other:
        # Пам'ять _mac_seen живе лише до перезапуску сервера. Історія пристроїв — у базі: якщо за годину за цим MAC
        # уже були інші люди з інших пристроїв, MAC — роутер/NAT і після перезапуску теж (17.20)
        if user_id and mac not in shared_macs() and router_mac(conn, mac, (user_id, key, fp), history_only=True):
            ids = [r[0] for r in conn.execute("select distinct user_id from device_history where mac = ? and last_at > ?",
                                              (mac, now() - MAC_PEERS_WINDOW))]
            mark_shared(conn, mac, "різні люди з різних пристроїв за одним MAC (роутер чи NAT)",
                        list(dict.fromkeys([user_id, *ids])), ip, key)
        return
    mark_shared(conn, mac, why, [user_id, other[1][2]], ip, key)


def mark_shared(conn, mac, why, user_ids, ip=None, key=None):
    """MAC спільний (за ним кілька телефонів): у shared_macs з причиною; уперше — MAC стирається з усіх записів
    (він не впізнає жоден телефон і не тримає нічию зміну), подія в журнал і пояснення адмінам."""
    names = [r[0] for r in conn.execute(f"select full_name from users where id in ({','.join('?' * len(user_ids))})", user_ids)] \
        or ["телефони за ним"]
    first = mac not in shared_macs()  # нова позначка (або стара 17.13–17.14, що вже не діяла)
    conn.execute("insert into shared_macs(mac, first_at, last_at, note, why) values (?, ?, ?, ?, ?) on conflict(mac) do update"
                 " set last_at = excluded.last_at, why = excluded.why, note = case when ? then excluded.note else note end",
                 (mac, now(), now(), ", ".join(names), why, first))
    _shared.update(at=time.time(), set=_shared["set"] | {mac})  # діє одразу, ще до збереження в базу
    if first:
        for table in ("devices", "device_history", "remember_tokens", "shifts"):  # за ним кілька телефонів — не впізнає жоден
            conn.execute(f"update {table} set mac = null where mac = ?", (mac,))
        conn.execute("update lan_devices set user_id = null where mac = ?", (mac,))
        log_clock(conn, None, None, "shared_mac", ip, None, True, key, {"MAC": mac, "пристрої": ", ".join(names), "чому": why})
        notify_staff(conn, "Спільний MAC: кілька телефонів",
                     f"За MAC {mac} одночасно кілька телефонів ({', '.join(names)}; {why}) — мабуть, підсилювач Wi-Fi чи другий роутер. "
                     "Сервер розрізняє людей за кодом пристрою й відбитком, а цей MAC ігнорує. Щоб бачити MAC кожного телефона, "
                     "переведіть підсилювач чи роутер у режим «точка доступу» / «міст»")


def neighbour_mac(ip, cached_only=False):
    """MAC пристрою з таблиці сусідів (ARP) сервера. Лише в локальній мережі: через роутер чи тунель MAC не видно.
    Таблицю перечитуємо не рідше раз на MAC_TTL с (новий IP — не частіше раз на 5 с). Читання таблиці на Windows —
    окрема програма `arp`, тож під _lock кличемо з cached_only=True, а свіжу таблицю беремо до блокування.
    Телефони у Wi-Fi показують «приватний» MAC — випадковий, але сталий для однієї мережі, тож у мережі точки
    він однозначно вказує на телефон.
    Пастка (17.12): після відключення світла роутер роздає IP наново, і адреса телефона Івана дістається Ользі, а
    таблиця сусідів ще кілька хвилин пам'ятає стару пару «IP → MAC Івана». Тому запис, який система не
    підтвердила щойно (STALE, DELAY, PROBE…) чи з іншим MAC, не беремо: MAC невідомий, ніж чужий. У такий IP
    стукаємо — система перепитає, і наступний запит отримає правильний MAC."""
    try:
        if not ip or not ipaddress.ip_address(ip).is_private or ipaddress.ip_address(ip).is_loopback:
            return None
    except ValueError:
        return None
    t = time.time()
    if not cached_only and (t - _mac_cache["at"] > MAC_TTL or (ip not in _mac_cache["table"] and t - _mac_cache["at"] > 5)):
        import lan
        try:
            table = lan.neighbours()
        except Exception:  # noqa: BLE001 — MAC лише підказка: збій таблиці сусідів не може зламати вхід
            log.exception("Не вдалося прочитати таблицю сусідів (ARP)")
            table = {}
        try:
            states = lan.neighbour_states()  # None — система не дає станів (тоді як раніше: уся таблиця)
        except Exception:  # noqa: BLE001
            states = None
        if states:
            doubtful = [i for i, m in table.items() if i in states and (states[i][0] != m or states[i][1] not in MAC_TRUSTED)]
            for i in doubtful:
                table.pop(i)
            if ip in doubtful:
                lan.knock([ip])
            note_mac_ips({i: m for i, m in table.items() if i in states})  # лише підтверджені: де видно підсилювач
        _mac_cache.update(at=t, table=table)
    return _mac_cache["table"].get(ip)


PHONE_UA = re.compile(r"CrewHubApp/|Android|iPhone|iPad|iPod|Mobile")


def is_phone(ua=None):
    """Телефон (застосунок або мобільний браузер), а не комп'ютер. Спільний ПК в офісі — нічий не «свій телефон»."""
    if ua is None:
        ua = (request.headers.get("User-Agent") or "") if has_request_context() else ""
    return bool(PHONE_UA.search(ua))


def note_usage(conn, user_id, key, fp=None, mac=None, phone=None, ip=None):
    """Цим пристроєм користувався цей акаунт: історія (переживає вихід з акаунта) і MAC з відбитком прив'язаного
    телефона. Кличемо при вході, реєстрації й пінгах; часто однаковий запис не переписуємо (раз на 5 хв)."""
    if not key:
        return
    t = now()
    ip = ip or (client_ip() if has_request_context() else None)
    model = request_model()
    if mac:
        # Той самий пристрій у тій самій мережі точки з новим MAC — телефон змінює «приватну адресу Wi-Fi» (iPhone:
        # «Змінна»): у журнал, а людині — знову підказка «поставте Фіксована» (mac_tip, 17.15)
        prev = conn.execute("select mac, last_ip from device_history where user_id = ? and device_key = ?", (user_id, key)).fetchone()
        if prev and prev["mac"] and prev["mac"] != mac and not {prev["mac"], mac} & shared_macs() and prev["last_ip"] and ip:
            a, b = match_location(conn, prev["last_ip"]), match_location(conn, ip)
            if a and b and a["id"] == b["id"]:
                log_clock(conn, user_id, None, "mac_changed", ip, b["id"], True, key, {"був MAC": prev["mac"], "став": mac})
    conn.execute("insert into device_history(user_id, device_key, mac, fingerprint, phone, last_ip, first_at, last_at, model)"
                 " values (?, ?, ?, ?, ?, ?, ?, ?, ?) on conflict(user_id, device_key) do update set last_at = excluded.last_at,"
                 " last_ip = coalesce(excluded.last_ip, device_history.last_ip),"
                 " mac = coalesce(excluded.mac, device_history.mac), fingerprint = coalesce(excluded.fingerprint, device_history.fingerprint),"
                 " phone = max(device_history.phone, excluded.phone), model = coalesce(excluded.model, device_history.model)"
                 " where device_history.last_at < excluded.last_at - 300 or device_history.mac is not coalesce(excluded.mac, device_history.mac)"
                 " or device_history.fingerprint is not coalesce(excluded.fingerprint, device_history.fingerprint)"
                 " or device_history.phone < excluded.phone or device_history.last_ip is not coalesce(excluded.last_ip, device_history.last_ip)"
                 " or device_history.model is not coalesce(excluded.model, device_history.model)",
                 (user_id, key, mac, fp, int(is_phone() if phone is None else phone), ip, t, t, model))
    note_device(conn, user_id, key, fp, mac)


def _device_where(key, fp, mac):
    """Умова «той самий пристрій» для SQL ({key} — назва колонки коду): той самий код, або (код новий —
    очистили браузер) той самий MAC І той самий відбиток. Головне — код пристрою; MAC лише підказка (17.20):
    за другим роутером чи підсилювачем (NAT) у кількох людей однаковий MAC, і раніше MAC з невідомим відбитком
    робив телефон Віки «телефоном Паші» — чужий акаунт, блок входу, змішані зміни."""
    conds, args = [], []
    if key:
        conds.append("x.{key} = ?")
        args.append(key)
    if mac and fp:
        conds.append("(x.mac = ? and x.fingerprint = ?)")
        args += [mac, fp]
    return " or ".join(conds), args


MAC_PEERS_WINDOW = 3600  # с: за цей час різні люди з різних пристроїв за одним MAC — це роутер/NAT, а не телефон


def router_mac(conn, mac, also=None, history_only=False):
    """Чи MAC належить не телефону, а роутеру/NAT/підсилювачу, за яким кілька людей (17.20): спільний (shared_macs),
    підсилювач (repeater_macs) або в історії пристроїв за годину він є в різних людей з різних пристроїв (різний
    код і не той самий відбиток). Такий MAC нікого не впізнає: ні вхід у різні акаунти, ні підбір пароля, ні
    блокування за ним не рахуються — кожен працює під своїм кодом пристрою. Один пристрій (той самий код) у
    різних акаунтах роутером не робить — це справжня «зміна акаунтів», і її далі ловить check_account_hopping."""
    if not mac:
        return False
    if not history_only and (mac in shared_macs() or mac in repeater_macs()):
        return True
    rows = [dict(r) for r in conn.execute("select user_id, device_key, fingerprint from device_history where mac = ? and last_at > ?",
                                          (mac, now() - MAC_PEERS_WINDOW))]
    if also:  # (хто, код, відбиток) поточного запиту — його ще не записано в історію
        rows.append(dict(zip(("user_id", "device_key", "fingerprint"), also)))
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            # Як different_devices: різні люди, різні коди одного виду (браузер — браузер) і обидва відбитки відомі й різні.
            # Без відбитка чи браузер і застосунок — не відомо (це може бути один телефон: колега в «версії для ПК»)
            if a["user_id"] != b["user_id"] and a["device_key"] and b["device_key"] and a["device_key"] != b["device_key"] \
                    and a["device_key"][:4] == b["device_key"][:4] \
                    and a["fingerprint"] and b["fingerprint"] and a["fingerprint"] != b["fingerprint"]:
                return True
    return False


def id_mac(conn, mac):
    """MAC як допоміжна ознака пристрою: сам MAC або None, якщо за ним роутер (router_mac)."""
    return None if router_mac(conn, mac) else mac


def first_user(conn, key, fp=None, mac=None, staff=True):
    """Хто першим користувався пристроєм (з історії device_history), або None. Звільнені не рахуються: телефон
    звільненого переходить новій людині. staff=False — не рахуються й керівники (як у 17.5): керівник часто
    налаштовує застосунок на телефоні новачка. Якщо ж у людини вже є свій телефон, телефон керівника — чужий (17.6)."""
    where, args = _device_where(key, fp, mac)
    if not where:
        return None
    return conn.execute(f"select u.id, u.full_name from device_history x join users u on u.id = x.user_id"
                        f" where ({where.format(key='device_key')}) and u.status != 'dismissed'"
                        + ("" if staff else " and u.role not in ('moderator', 'admin')")
                        + " order by x.first_at, x.id limit 1", args).fetchone()


def has_own_phone(conn, user_id, key=None):
    """Чи є в людини свій телефон, крім цього пристрою: прив'язаний або телефон з історії входів
    (акаунт зареєстрували чи вели з іншого телефона)."""
    return bool(conn.execute("select 1 from devices where user_id = ? and device_key != ? union all"
                             " select 1 from device_history where user_id = ? and phone = 1 and device_key != ? limit 1",
                             (user_id, key or "", user_id, key or "")).fetchone())


def device_owner(conn, key, fp=None, mac=None, other_than=None):
    """Чий це пристрій (users-рядок id, full_name), якщо не людини other_than; None — її або нічий.
    1) кому прив'язаний («Телефон людини»); 2) людина other_than сама першою ним користувалась — її;
    3) хто зараз увійшов з нього («запам'ятати мене», як у версії 17); 4) хто першим ним користувався
    (історія, яку не стирає вихід з акаунта)."""
    where, args = _device_where(key, fp, mac)
    if not where:
        return None
    skip = other_than if other_than is not None else -1
    bound = conn.execute(f"select u.id, u.full_name from devices x join users u on u.id = x.user_id"
                         f" where ({where.format(key='device_key')}) and u.id != ? order by x.created_at, x.id limit 1",
                         (*args, skip)).fetchone()
    if bound:
        return bound
    # Керівник — власник телефона, лише якщо в людини other_than уже є свій телефон: інакше він, мабуть,
    # налаштовував телефон новачку (17.5), і телефон стає новачка
    first = first_user(conn, key, fp, mac, staff=other_than is None or has_own_phone(conn, other_than, key))
    if first and first["id"] == skip:
        return None
    return conn.execute(f"select u.id, u.full_name from remember_tokens x join users u on u.id = x.user_id"
                        f" where ({where.format(key='device')}) and u.id != ? order by x.last_used_at desc, x.id desc limit 1",
                        (*args, skip)).fetchone() or first


def note_device(conn, user_id, key, fp=None, mac=None):
    """Запам'ятовує відбиток і MAC пристрою людини (лише якщо цей пристрій уже її)."""
    if key and (fp or mac):
        conn.execute("update devices set fingerprint = coalesce(?, fingerprint), mac = coalesce(?, mac)"
                     " where user_id = ? and device_key = ? and (fingerprint is not coalesce(?, fingerprint) or mac is not coalesce(?, mac))",
                     (fp, mac, user_id, key, fp, mac))


def adopt_device(conn, user_id, key, fp, mac, ip=None):
    """Свій телефон з новим кодом (очистили браузер, перевстановили застосунок): MAC і відбиток збіглися з
    прив'язаним телефоном людини — переносимо прив'язку на новий код, щоб автозміна впізнавала телефон і далі.
    Лише після входу з паролем і лише в межах одного виду (застосунок → застосунок, браузер → браузер)."""
    if not (key and fp) or conn.execute("select 1 from devices where device_key = ?", (key,)).fetchone():
        return False
    row = mac and conn.execute("select id, device_key from devices where user_id = ? and fingerprint = ? and mac = ?"
                               " order by last_seen_at desc limit 1", (user_id, fp, mac)).fetchone()
    if not row and (old := own_by_fingerprint(conn, user_id, key, fp)):
        # MAC змінився чи невідомий (iPhone міняє «приватну адресу», інший роутер): той самий відбиток і модель,
        # і відбиток лише в цієї людини (17.14)
        row = conn.execute("select id, device_key from devices where user_id = ? and device_key = ?", (user_id, old)).fetchone()
    if not row or row["device_key"][:4] != key[:4]:
        return False
    conn.execute("update devices set device_key = ?, last_ip = coalesce(?, last_ip), last_seen_at = ? where id = ?",
                 (key, ip, now(), row["id"]))
    log_clock(conn, user_id, None, "device_recognised", ip, None, True, key,
              {"був код": row["device_key"], **({"MAC": mac} if mac else {"упізнано": "за відбитком і моделлю"})})
    return True


def request_model():
    """Модель пристрою, що робить цей запит, з його User-Agent: «iPhone», «samsung SM-A515F», «Android», «Windows ПК»."""
    if not has_request_context():
        return None
    import lan
    return lan.ua_info(request.headers.get("User-Agent"))[0]


def own_by_fingerprint(conn, user_id, key, fp):
    """Свій пристрій, у якого змінились і код (Safari сам чистить дані сайту, перевстановили застосунок), і MAC
    (iPhone міняє «приватну адресу Wi-Fi», роутер — IP): той самий відбиток і та сама модель, що в пристрою цієї
    людини того ж виду (браузер — браузер, застосунок — застосунок). Лише якщо цього відбитка немає в інших людей:
    в однакових телефонів він однаковий, і тоді за ним не відрізнити свій від чужого (17.14). Повертає код того
    пристрою або None."""
    if not (key and fp):
        return None
    if conn.execute("select 1 from device_history where fingerprint = ? and user_id != ? limit 1", (fp, user_id)).fetchone():
        return None
    model = request_model()
    for r in conn.execute("select device_key, model from device_history where user_id = ? and fingerprint = ? and device_key != ?"
                          " order by last_at desc", (user_id, fp, key)):
        if r["device_key"][:4] == key[:4] and (not model or not r["model"] or same_model(model, r["model"])):
            return r["device_key"]
    return None


def device_name():
    """Назва телефона для списку пристроїв людини: «Galaxy S23 Артема (samsung SM-S911B)» від застосунку,
    модель з User-Agent браузера або просто тип пристрою."""
    import lan
    model, name = lan.ua_info(request.headers.get("User-Agent"))
    if name:
        return f"{name} ({model})" if model and model != name else name
    return model or "Пристрій"


def foreign_device(conn, user_id, key, fp=None, mac=None):
    """Чи це пристрій не цієї людини (вхід, старт зміни, пінги). Логіка версії 17, лише доповнена:
    ('other', власник) — пристрій прив'язаний до іншої людини або з нього зараз увійшла інша людина (як у v17),
    або ним першою користувалась інша людина (історія — вихід з акаунта її не стирає);
    ('new', None) — у людини є свій прив'язаний телефон, а цей сервер бачить уперше (як у v17);
    None — свій або порівнювати нема з чим. Свій телефон з новим кодом (очистили браузер) упізнається за
    MAC і відбитком, але лише ПІСЛЯ перевірки на чужий: «свій» ніколи не ховає чужий вхід."""
    if not key and not mac:
        return None
    mine = [r[0] for r in conn.execute("select device_key from devices where user_id = ?", (user_id,))]
    if key and key in mine:
        return None
    if owner := device_owner(conn, key, fp, mac, other_than=user_id):
        return "other", owner
    where, args = _device_where(key, fp, mac)
    for table in ("devices", "device_history"):
        if conn.execute(f"select 1 from {table} x where x.user_id = ? and ({where.format(key='device_key')})", (user_id, *args)).fetchone():
            return None  # свій (у т. ч. той самий телефон з новим кодом після очищення браузера)
    if own_by_fingerprint(conn, user_id, key, fp):
        return None  # свій телефон: новий код і новий MAC, але той самий відбиток і модель (17.14)
    known = mine + [r[0] for r in conn.execute("select device_key from device_history where user_id = ? and phone = 1", (user_id,))]
    if known and key and not (key.startswith("app-") and all(k.startswith("web-") for k in known)):
        return "new", None  # (зареєструвався в браузері, а тепер увійшов у застосунку — це той самий телефон)
    return None


def phone_check(conn, user, device, ip, extra, event):
    """Перевірка пристрою для дій зі зміною (старт, автостарт, пінг). Повертає (позначка для shifts.device_flag
    або None, текст відмови або None). Телефон іншої людини: позначаємо і, якщо foreign_phone_action не «flag»,
    не даємо почати чи вести зміну. Новий пристрій — лише позначаємо (це може бути новий телефон самої людини)."""
    fp, mac = clean_fp((extra or {}).get("fp")), client_mac(ip, cached_only=True)
    what = foreign_device(conn, user["id"], device, fp, mac)
    if not what and device and event != "heartbeat":
        # Вхід з цього пристрою вже записано в історію, тож foreign_device його знає. Але якщо в людини є свій
        # прив'язаний телефон, а зміну почали з іншого (не той самий телефон з новим кодом) — це новий пристрій
        mine = [r[0] for r in conn.execute("select device_key from devices where user_id = ?", (user["id"],))]
        where, args = _device_where(device, fp, mac)
        if mine and not conn.execute(f"select 1 from devices x where x.user_id = ? and ({where.format(key='device_key')})",
                                     (user["id"], *args)).fetchone() \
                and not (device.startswith("app-") and all(k.startswith("web-") for k in mine)):
            what = ("new", None)
    if not what:
        return None, None
    quiet = event in ("heartbeat", "auto_start")  # фонові пінги: у журнал раз на пів години
    if what[0] == "other":
        block = setting("foreign_phone_action", conn) != "flag"
        # Що сталось зі зміною — у журнал, щоб записи «Зміна в чужому акаунті» не виглядали однаковими
        how = "не дозволено" if block else {"start": "почато вручну", "auto_start": "сама не почалась — лише вручну",
                                           "heartbeat": "зміну ведуть з цього телефона"}[event]
        flag_foreign(conn, user, device, ip, "shift_other_device", what, fp, mac, quiet_repeats=quiet, extra={"зміна": how})
        if block:
            return None, foreign_text(user, what[1]) + (". Зміну можна почати лише у своєму акаунті зі свого телефона. "
                                                         "Якщо свій телефон сів чи загубився — попросіть керівника додати зміну")
        return f"other:{what[1]['full_name']}", None
    if event != "heartbeat":
        flag_foreign(conn, user, device, ip, "shift_new_device", what, fp, mac, quiet_repeats=quiet)
    return "new", None


def foreign_text(user, owner):
    """«Ви в чужому акаунті» — для людини, що зайшла не у свій акаунт: чий акаунт і чий телефон."""
    return f"Ви в чужому акаунті ({user['full_name']}): цей телефон належить {owner['full_name']}"


def shift_device(conn, s):
    """З якого пристрою почали зміну — для адмінки. Назва, записана при старті (модель з User-Agent чи
    назва від застосунку); для старих змін і автостарту без запиту — назва цього пристрою з «Пристроїв»
    людини чи з токена входу; інакше лише тип: застосунок чи браузер."""
    key, name = s["device"], s["device_name"] if "device_name" in s.keys() else None
    if not name and key:
        r = conn.execute("select name from devices where device_key = ? and name is not null union all"
                         " select name from remember_tokens where device = ? and name is not null limit 1", (key, key)).fetchone()
        name = r[0] if r else ("застосунок" if key.startswith("app-") else "браузер")
    return name


# ── Підтвердження номера через WhatsApp (17.11) ────────────────────────────────────────────────────
# Офіційний WhatsApp Cloud API (Meta): сервер надсилає шаблон «Authentication» з кодом. Потрібні інтернет на сервері,
# Phone number ID і постійний токен з кабінету Meta (див. docs/13-whatsapp.md). Токен не пишеться в settings.ini і
# в журнал: лежить у базі (meta) або в змінній CREWHUB_WA_TOKEN.
WA_API = os.environ.get("CREWHUB_WA_API", "v23.0")
WA_CODE_TTL = 600     # с: код дійсний 10 хв
WA_ATTEMPTS = 5       # спроб ввести код
WA_RESEND = 60        # с між повторними надсиланнями
WA_SENDS_HOUR = 5     # надсилань на номер за годину


def whatsapp_config(conn):
    """Налаштування для надсилання або None, якщо підтвердження вимкнено чи не налаштовано."""
    token = os.environ.get("CREWHUB_WA_TOKEN") or meta_get(conn, "whatsapp_token")
    pid = setting("whatsapp_phone_id", conn)
    if not (token and pid):
        return None
    return {"token": token, "phone_id": pid, "template": setting("whatsapp_template", conn) or "crewhub_code",
            "lang": setting("whatsapp_lang", conn) or "uk"}


def whatsapp_send_code(cfg, phone, code):
    """Надсилає код шаблоном у WhatsApp. None — надіслано, інакше текст помилки для людини й адміна.
    Мережевий запит — до 10 с, тож викликати поза _lock."""
    body = {"messaging_product": "whatsapp", "to": phone.lstrip("+"), "type": "template",
            "template": {"name": cfg["template"], "language": {"code": cfg["lang"]},
                         "components": [{"type": "body", "parameters": [{"type": "text", "text": code}]},
                                        # кнопка «Скопіювати код» шаблону Authentication
                                        {"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": code}]}]}}
    req = urllib.request.Request(f"https://graph.facebook.com/{WA_API}/{cfg['phone_id']}/messages",
                                 data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {cfg['token']}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
        return None
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode("utf-8", "replace")).get("error", {})
            msg = err.get("error_user_msg") or err.get("message") or f"HTTP {e.code}"
        except (ValueError, AttributeError):
            msg = f"HTTP {e.code}"
        log.warning("WhatsApp: %s", msg)
        return f"WhatsApp відповів помилкою: {msg[:200]}"
    except (urllib.error.URLError, OSError, ValueError) as e:
        log.warning("WhatsApp недоступний: %s", e)
        return "немає зв'язку з WhatsApp (сервер без інтернету?)"


def _code_hash(uid, code):
    return hashlib.sha256(f"{app.secret_key}:{uid}:{code}".encode()).hexdigest()


def new_phone_code(conn, uid):
    """Новий 6-значний код для людини (старий перестає діяти). Повертає (код, None) або (None, причина відмови)."""
    t, row = now(), conn.execute("select * from phone_codes where user_id = ?", (uid,)).fetchone()
    if row and t - row["sent_at"] < WA_RESEND:
        return None, f"Новий код можна надіслати через {WA_RESEND - (t - row['sent_at'])} с"
    sends = (row["sends"] + 1) if row and t - row["sent_at"] < 3600 else 1
    if sends > WA_SENDS_HOUR:
        return None, "Забагато надсилань. Спробуйте за годину або попросіть адміністратора підтвердити заявку"
    code = f"{secrets.randbelow(10 ** 6):06d}"
    conn.execute("insert or replace into phone_codes(user_id, code_hash, sent_at, expires_at, attempts, sends) values (?, ?, ?, ?, 0, ?)",
                 (uid, _code_hash(uid, code), t, t + WA_CODE_TTL, sends))
    return code, None


def check_phone_code(conn, uid, code):
    """None — номер підтверджено; інакше текст помилки."""
    row = conn.execute("select * from phone_codes where user_id = ?", (uid,)).fetchone()
    if not row:
        return "Код не надсилали або він уже використаний — надішліть новий"
    if row["attempts"] >= WA_ATTEMPTS:
        return "Забагато невдалих спроб — надішліть новий код"
    if now() > row["expires_at"]:
        return "Код застарів — надішліть новий"
    if not secrets.compare_digest(row["code_hash"], _code_hash(uid, (code or "").strip())):
        conn.execute("update phone_codes set attempts = attempts + 1 where user_id = ?", (uid,))
        left = WA_ATTEMPTS - row["attempts"] - 1
        return f"Невірний код. Лишилось спроб: {left}" if left else "Невірний код. Спроби скінчились — надішліть новий"
    conn.execute("delete from phone_codes where user_id = ?", (uid,))
    conn.execute("update users set phone_verified_at = ? where id = ?", (now(), uid))
    log_clock(conn, uid, None, "phone_verified", client_ip() if has_request_context() else None, None, True, None, None)
    return None


# ── Підтвердження номера через Telegram (17.16) — безкоштовно ─────────────────────────────────────
# Бот з @BotFather (безкоштовно, хвилина). Людина відкриває бота за посиланням t.me/<бот>?start=<одноразовий код> і
# натискає «Поділитися номером» — Telegram сам надсилає номер її акаунта (його Telegram підтвердив через SMS), і сервер
# звіряє його з номером у CrewHub. Повідомлення бота сервер забирає сам («довге опитування» getUpdates): потрібен
# лише вихід в інтернет, публічна адреса не потрібна. Токен бота — як і WhatsApp: у базі (meta) або змінна
# CREWHUB_TG_TOKEN, не в settings.ini і не в журналі. Див. docs/14-telegram.md.
TG_API = "https://api.telegram.org"
TG_TTL = 1800  # с: посилання на бота діє 30 хв
TG_POLL = 20   # с: довге опитування — запит до Telegram чекає нових повідомлень до стільки
TG_SHARE = "📱 Поділитися номером"


class TelegramError(Exception):
    pass


def tg_api(token, method, payload=None, timeout=10):
    """Виклик Telegram Bot API → result. TelegramError з текстом для адміна, якщо не вийшло."""
    req = urllib.request.Request(f"{TG_API}/bot{token}/{method}", data=json.dumps(payload or {}).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read().decode("utf-8", "replace"))
        except ValueError:
            raise TelegramError(f"Telegram відповів HTTP {e.code}") from None
    except (urllib.error.URLError, OSError, ValueError):
        raise TelegramError("немає зв'язку з Telegram (сервер без інтернету?)") from None
    if not data.get("ok"):
        raise TelegramError(f"Telegram: {(data.get('description') or 'помилка')[:200]}")
    return data.get("result")


def telegram_token(conn):
    return os.environ.get("CREWHUB_TG_TOKEN") or meta_get(conn, "telegram_token")


def telegram_on(conn):
    """Підтвердження через Telegram увімкнено і бот перевірений (відоме його ім'я для посилання)."""
    return setting("telegram_verify", conn) == "1" and bool(telegram_token(conn)) and bool(meta_get(conn, "telegram_bot"))


def telegram_check(token):
    """Перевірка бота (getMe) → ім'я бота. Знімає webhook, якщо його колись ставили: інакше getUpdates не працює."""
    me = tg_api(token, "getMe")
    try:
        tg_api(token, "deleteWebhook")
    except TelegramError:
        pass
    return me.get("username")


def new_tg_link(conn, uid):
    """Нове посилання на бота для людини (старі перестають діяти): (код, посилання)."""
    token = secrets.token_urlsafe(12)
    conn.execute("delete from tg_links where user_id = ? and verified_at is null", (uid,))
    conn.execute("insert into tg_links(token, user_id, created_at, expires_at) values (?, ?, ?, ?)", (token, uid, now(), now() + TG_TTL))
    return token, f"https://t.me/{meta_get(conn, 'telegram_bot')}?start={token}"


def tg_state(conn, token):
    """Стан підтвердження за кодом посилання — для сторінки, що чекає: wait / ok / mismatch / expired."""
    row = conn.execute("select * from tg_links where token = ?", (token,)).fetchone()
    if not row:
        return {"state": "expired"}
    if row["verified_at"]:
        return {"state": "ok"}
    if row["result"]:
        return {"state": "mismatch", "text": row["result"]}
    return {"state": "expired" if now() > row["expires_at"] else "wait"}


def tg_handle(conn, upd):
    """Одне повідомлення боту → [(chat_id, текст, клавіатура)] — що відповісти (надсилаємо поза _lock)."""
    msg = upd.get("message") or {}
    chat, frm = (msg.get("chat") or {}).get("id"), msg.get("from") or {}
    if not chat or msg.get("chat", {}).get("type", "private") != "private":
        return []
    if msg.get("date") and msg["date"] < now() - TG_TTL:
        return []  # давнє повідомлення (бот довго ніхто не слухав) — посилання з нього однаково застаріло
    share = {"keyboard": [[{"text": TG_SHARE, "request_contact": True}]], "resize_keyboard": True, "one_time_keyboard": True}
    t = now()
    text = (msg.get("text") or "").strip()
    if text.startswith("/start"):
        token = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""
        row = token and conn.execute("select l.*, u.full_name from tg_links l join users u on u.id = l.user_id where l.token = ?",
                                     (token,)).fetchone()
        if not row or row["verified_at"] or t > row["expires_at"]:
            return [(chat, "Посилання застаріло або вже використане. Відкрийте нове з CrewHub (після реєстрації чи в «Профілі»).", None)]
        conn.execute("update tg_links set chat_id = ?, result = null where token = ?", (chat, token))
        return [(chat, f"Вітаю, {row['full_name'].split()[0]}! Щоб підтвердити номер у CrewHub, натисніть кнопку «{TG_SHARE}» внизу.", share)]
    row = conn.execute("select l.*, u.phone, u.full_name, u.telegram from tg_links l join users u on u.id = l.user_id where l.chat_id = ?"
                       " and l.verified_at is null and l.expires_at > ? order by l.created_at desc limit 1", (chat, t)).fetchone()
    contact = msg.get("contact")
    if not row:
        return [(chat, "Щоб підтвердити номер, відкрийте посилання з CrewHub (після реєстрації чи в «Профілі»).", None)] if contact or text else []
    if not contact:
        return [(chat, f"Натисніть кнопку «{TG_SHARE}» внизу — вона надішле номер вашого Telegram.", share)]
    if contact.get("user_id") != frm.get("id"):
        return [(chat, f"Це чужий контакт. Натисніть кнопку «{TG_SHARE}» — вона надсилає ваш власний номер.", share)]
    tg_phone = normalize_phone(contact.get("phone_number"))
    if tg_phone != row["phone"]:
        why = (f"Номер вашого Telegram ({format_phone(tg_phone) if tg_phone else contact.get('phone_number')}) не збігається з номером "
               f"у CrewHub ({format_phone(row['phone'])}). Зареєструйтесь з номером, до якого прив'язаний Telegram, або попросіть адміністратора.")
        conn.execute("update tg_links set result = ? where token = ?", (why, row["token"]))
        return [(chat, why, {"remove_keyboard": True})]
    conn.execute("update tg_links set verified_at = ?, result = null where token = ?", (t, row["token"]))
    conn.execute("update users set phone_verified_at = ? where id = ?", (t, row["user_id"]))
    if frm.get("username") and not row["telegram"]:
        conn.execute("update users set telegram = ? where id = ?", ("@" + frm["username"][:64], row["user_id"]))
    log_clock(conn, row["user_id"], None, "phone_verified_tg", None, None, True, None, {"номер": format_phone(tg_phone)})
    return [(chat, f"✓ Номер {format_phone(tg_phone)} підтверджено. Можна повертатися в CrewHub.", {"remove_keyboard": True})]


def telegram_step():
    """Фон: забирає повідомлення бота, поки є посилання, що чекають підтвердження (інакше Telegram не турбуємо)."""
    with _lock:
        conn = connect()
        try:
            token = telegram_token(conn) if telegram_on(conn) else None
            waiting = token and conn.execute("select 1 from tg_links where verified_at is null and expires_at > ? limit 1",
                                             (now(),)).fetchone()
            offset = int(meta_get(conn, "telegram_offset", 0))
        finally:
            conn.close()
    if not waiting:
        return
    updates = tg_api(token, "getUpdates", {"offset": offset, "timeout": TG_POLL, "allowed_updates": ["message"]}, timeout=TG_POLL + 15)
    replies = []
    with _lock:
        conn = connect()
        try:
            for upd in updates or []:
                replies += tg_handle(conn, upd)
                meta_set(conn, "telegram_offset", upd["update_id"] + 1)
            conn.commit()
        finally:
            conn.close()
    for chat, text, kb in replies:
        try:
            tg_api(token, "sendMessage", {"chat_id": chat, "text": text, **({"reply_markup": kb} if kb else {})})
        except TelegramError as e:
            log.warning("Telegram: не надіслано відповідь: %s", e)


def start_telegram(interval=2):
    run_worker("telegram", interval, telegram_step)


# ── Заблоковані пристрої й підозрілі спроби входу (17.11) ─────────────────────────────────────────
_blocked = {"at": 0.0, "rows": []}
MAC_RE = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")


def suspicious_row(conn, r):
    """Підозріла подія для «Безпека сьогодні»: з MAC і назвою пристрою з журналу — для кнопки «Заблокувати»."""
    d = json.loads(r["details"]) if r["details"] else {}
    mac = d.get("MAC")
    return {**dict(r), "mac": mac, "dev_label": d.get("пристрій"), "blocked": bool(device_blocked(conn, r["device"], mac))}


def blocked_rows(conn):
    """Заблоковані пристрої. Перевіряються на кожному запиті, тож кеш на 5 с (і скидається при зміні)."""
    if time.time() - _blocked["at"] > 5:
        _blocked.update(at=time.time(), rows=[dict(r) for r in conn.execute("select * from blocked_devices")])
    return _blocked["rows"]


def device_blocked(conn, key=None, mac=None, fp=None):
    """Рядок blocked_devices, якщо цей пристрій заблоковано — за кодом пристрою або MAC («залізо»), інакше None.
    За MAC — лише якщо це MAC телефона, а не роутера/NAT (router_mac), і пристрій з іншим кодом не має іншого
    відбитка, ніж заблокований: інакше блок одного телефона за другим роутером блокував би всіх колег за ним (17.20).
    Заблокований телефон з очищеним браузером (новий код, той самий відбиток і MAC) — заблокований і далі."""
    rows = blocked_rows(conn)
    for r in rows:
        if key and r["device_key"] == key:
            return r
    hits = [r for r in rows if mac and r["mac"] == mac]
    if not hits:
        return None
    router = router_mac(conn, mac)
    for r in hits:
        known = {r["fingerprint"], *(x[0] for x in conn.execute(
            "select fingerprint from device_history where device_key = ?", (r["device_key"] or "",)))} - {None}
        if router:
            # MAC роутера сам нікого не впізнає — лише разом з відбитком заблокованого пристрою (як _device_where)
            if fp and fp in known:
                return r
            continue
        if fp and key and r["device_key"] and known and fp not in known:
            continue  # інший пристрій (свій код і свій відбиток) за тим самим MAC — не той, що заблокували
        return r
    return None


def blocked_attempt(conn, row, ip, key, mac, what, user_id=None):
    """Заблокований пристрій пробує зайти: у журнал (раз на 10 хв на пристрій), керівникам — раз на годину."""
    t = now()
    dev = device_name() if has_request_context() else (key or "")
    details = {"пристрій": dev, "дія": what, "заблоковано": row["label"] or row["device_key"] or row["mac"]}
    if mac:
        details["MAC"] = mac
    recent = conn.execute("select max(created_at) from conn_log where event = 'blocked_device' and (device = ? or ip = ?)",
                          (key or row["device_key"] or "", ip)).fetchone()[0] or 0
    if t - recent >= 600:
        log_clock(conn, user_id, None, "blocked_device", ip, None, False, key, details)
    if t - recent >= 3600:
        notify_staff(conn, "Заблокований пристрій пробує зайти",
                     f"{dev} (IP {ip}{', MAC ' + mac if mac else ''}): {what}. Розблокувати — «Підключення» → «Заблоковані пристрої»")


def note_failed_login(conn, user, ident, key, mac, ip):
    """Невдалий вхід — у журнал з пристроєм. Забагато з одного пристрою за 15 хв (suspicious_failed_logins) —
    «Підбір пароля»: окремий запис і сповіщення керівникам (раз на 30 хв на пристрій), з якими акаунтами пробували."""
    t, dev = now(), device_name()
    details = {"пристрій": dev, "логін": format_phone(user["phone"]) if user and user["phone"] else (ident or "")[:40]}
    if mac:
        details["MAC"] = mac
    log_clock(conn, user["id"] if user else None, None, "login_failed", ip, None, False, key, details)
    # Той самий пристрій — за кодом пристрою (17.20). MAC і IP — лише для запитів без коду (скрипт, старий клієнт) і
    # лише якщо за ними не роутер/NAT: за другим роутером у всіх колег один MAC і один IP, і чужі помилки входу
    # не роблять «підбір пароля» з телефона людини. IP тунелю (усі з 127.0.0.1) не рахується, як і раніше
    hint = id_mac(conn, mac)
    rows = conn.execute("select details from conn_log where event = 'login_failed' and created_at > ? and"
                        " ((? is not null and device = ?) or ((? is null or device is null) and"
                        " ((? is not null and details like ?) or (? = 0 and ip = ?))))",
                        (t - 900, key, key, key, hint, f'%"MAC": "{hint}"%', int(_shared_ip(ip) or (bool(mac) and not hint)), ip)).fetchall()
    if len(rows) < setting_int("suspicious_failed_logins", conn):
        return
    if conn.execute("select 1 from conn_log where event = 'brute_force' and created_at > ? and"
                    " ((? is not null and device = ?) or (? is null and ip = ?))", (t - 1800, key, key, key, ip)).fetchone():
        return
    tried = []
    for (d,) in rows:
        login = (json.loads(d) if d else {}).get("логін")
        if login and login not in tried:
            tried.append(login)
    details.update({"спроб за 15 хв": len(rows), "акаунти": ", ".join(tried[:8])})
    details.pop("логін", None)
    # Без «хто»: акаунт тут — жертва, а не винуватець; які акаунти пробували — у details
    log_clock(conn, None, None, "brute_force", ip, None, False, key, details)
    notify_staff(conn, "Підозріло: підбір пароля",
                 f"{dev} (IP {ip}{', MAC ' + mac if mac else ''}) — {len(rows)} невдалих спроб входу за 15 хв: "
                 f"{', '.join(tried[:8])}. Заблокувати пристрій можна в «Огляді» → «Безпека сьогодні»")


def check_account_hopping(conn, user, key, mac, ip, fp=None):
    """Після входу: з цього пристрою за годину заходили в suspicious_accounts_hour різних акаунтів — підозріло
    (хтось «перебирає» акаунти чи відмічає колег). У журнал і керівникам, раз на годину на пристрій.
    Пристрій — це код пристрою (17.20); MAC — лише разом з тим самим відбитком (очистили браузер) і лише MAC телефона,
    не роутера: за другим роутером у колег один MAC, але різні коди — це не «вхід у різні акаунти»."""
    t = now()
    hint = id_mac(conn, mac) if (fp or not key) else None
    if not (key or hint):
        return
    rows = conn.execute("select distinct u.id, u.full_name from device_history h join users u on u.id = h.user_id"
                        " where h.last_at > ? and ((? is not null and h.device_key = ?) or"
                        " (? is not null and h.mac = ? and (? is null or h.fingerprint = ?)))",
                        (t - 3600, key, key, hint, hint, fp, fp)).fetchall()
    if len(rows) < setting_int("suspicious_accounts_hour", conn):
        return
    if conn.execute("select 1 from conn_log where event = 'account_hopping' and created_at > ? and"
                    " ((? is not null and device = ?) or (? is null and ip = ?))", (t - 3600, key, key, key, ip)).fetchone():
        return
    dev, names = device_name(), ", ".join(r["full_name"] for r in rows)
    details = {"пристрій": dev, "акаунтів за годину": len(rows), "акаунти": names}
    if mac:
        details["MAC"] = mac
    log_clock(conn, None, None, "account_hopping", ip, None, False, key, details)  # винуватець — пристрій, акаунти в details
    notify_staff(conn, "Підозріло: вхід у різні акаунти",
                 f"З пристрою {dev} (IP {ip}{', MAC ' + mac if mac else ''}) за годину входили в {len(rows)} акаунти: {names}")


def flag_foreign(conn, user, key, ip, event, what, fp=None, mac=None, quiet_repeats=False, extra=None):
    """Пише підозрілий вхід чи зміну в журнал і повідомляє: власнику акаунта — завжди, керівникам — якщо
    акаунт відкрили на телефоні іншої людини. what = foreign_device(...). Сповіщення — не частіше раз на 30 хв."""
    kind, owner = what
    dev = device_name() if has_request_context() else (key or "")
    details = {"пристрій": dev}
    if owner:
        details["чий телефон"] = owner["full_name"]
    if mac:
        details["MAC"] = mac
    details.update(extra or {})
    if fp and not owner:  # однаковий відбиток буває в однакових телефонів — лише підказка, не доказ
        alike = conn.execute("select u.full_name from devices d join users u on u.id = d.user_id"
                             " where d.fingerprint = ? and d.user_id != ? limit 1", (fp, user["id"])).fetchone()
        if alike:
            details["схожий відбиток"] = alike["full_name"]
    loc = match_location(conn, ip)
    recent = conn.execute("select 1 from conn_log where user_id = ? and event = ? and device = ? and created_at > ?",
                          (user["id"], event, key, now() - 1800)).fetchone()
    if recent and quiet_repeats:
        return  # пінги йдуть щохвилини: одного запису за пів години досить
    log_clock(conn, user["id"], None, event, ip, loc["id"] if loc else None, False, key, details)
    if recent:
        return
    where = f"{dev}, IP {ip}"
    if kind == "other":
        what_text = "зміну почали" if event == "shift_other_device" else "увійшли"
        notify(conn, user["id"], "Ваш акаунт відкрили на чужому телефоні",
               f"У ваш акаунт {what_text} з телефона {owner['full_name']} ({where}). Якщо це не ви — змініть пароль і скажіть керівнику")
        notify_staff(conn, "Підозріло: чужий телефон",  # заголовок — як у v17 (на нього спираються тести)
                     f"Чужий акаунт — {user['full_name']}: {what_text} з телефона {owner['full_name']} ({where})"
                     + (" — зміну не дозволено" if (extra or {}).get("зміна") == "не дозволено" else ""))
    else:
        what_text = "зміну почали" if event == "shift_new_device" else "увійшли"
        notify(conn, user["id"], "Вхід з нового пристрою",
               f"У ваш акаунт {what_text} з нового пристрою ({where}). Якщо це не ви — змініть пароль і скажіть керівнику")
        if event == "shift_new_device" or is_phone():  # новий телефон (не ПК вдома) — керівникам теж
            notify_staff(conn, "Новий пристрій", f"{user['full_name']}: {what_text} з пристрою, якого сервер ще не бачив ({where})")


def remember_device(conn, user_id, key, ip, bind=True):
    """Оновлює останній IP пристрою; якщо bind — прив'язує новий пристрій до людини."""
    if not key:
        return False
    t = now()
    cur = conn.execute("update devices set last_ip = ?, last_seen_at = ? where user_id = ? and device_key = ?", (ip, t, user_id, key))
    if cur.rowcount:
        return True
    if bind:
        conn.execute("insert or ignore into devices(user_id, device_key, name, first_ip, last_ip, created_at, last_seen_at)"
                     " values (?, ?, ?, ?, ?, ?, ?)", (user_id, key, device_name() if has_request_context() else None, ip, ip, t, t))
        return True
    return False


def device_allowed(conn, user_id, key, ip):
    """Автозміна лише з телефона людини. Нічого не прив'язано — перший телефон, з якого прийшов пінг, стає її."""
    if setting("device_lock", conn) != "1":
        return True
    keys = [r[0] for r in conn.execute("select device_key from devices where user_id = ?", (user_id,))]
    if not key:
        return not keys  # старий клієнт без id: поки телефон не прив'язано, перевіряти нема з чим
    if keys and key.startswith("app-") and all(k.startswith("web-") for k in keys):
        # Зареєструвався в браузері телефона, а працює в застосунку: застосунок стає «своїм» телефоном
        conn.execute("delete from devices where user_id = ?", (user_id,))
        keys = []
    if not keys and conn.execute("select 1 from devices where device_key = ? and user_id != ?", (key, user_id)).fetchone():
        return False  # «свій» телефон не може бути телефоном, уже прив'язаним до іншої людини
    return remember_device(conn, user_id, key, ip, bind=not keys)


REMEMBER_COOKIE = "crewhub_remember"
REMEMBER_DAYS = 365


def _remember_hash(validator):
    return hashlib.sha256(validator.encode()).hexdigest()


def issue_remember(conn, user_id, device=None, name=None, ip=None, fp=None, mac=None):
    """Створює довгоживучий токен входу і повертає значення для cookie (selector:validator).
    Токен не прив'язаний до IP: IP у Wi-Fi і в мобільній мережі змінюється, тож людина лишається
    в системі, навіть якщо роутер дав інший IP телефону чи серверу."""
    selector, validator = secrets.token_urlsafe(12), secrets.token_urlsafe(32)
    t = now()
    conn.execute("insert into remember_tokens(user_id, selector, validator_hash, name, device, created_at, last_used_at, last_ip, expires_at,"
                 " fingerprint, mac) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (user_id, selector, _remember_hash(validator), name, device, t, t, ip, t + REMEMBER_DAYS * 86400, fp, mac))
    return f"{selector}:{validator}"


def remember_user(conn, cookie_value, ip=None):
    """Перевіряє cookie «запам'ятати мене» (selector:validator). Повертає user_id дійсного токена і
    продовжує його (ковзний термін), або None. Протухлий/невідомий токен видаляється."""
    if not cookie_value or ":" not in cookie_value:
        return None
    selector, validator = cookie_value.split(":", 1)
    row = conn.execute("select * from remember_tokens where selector = ?", (selector,)).fetchone()
    if not row:
        return None
    t = now()
    if row["expires_at"] < t or not secrets.compare_digest(row["validator_hash"], _remember_hash(validator)):
        if row["expires_at"] < t:
            conn.execute("delete from remember_tokens where id = ?", (row["id"],))
        return None
    if not conn.execute("select 1 from users where id = ? and status not in ('dismissed', 'pending')", (row["user_id"],)).fetchone():
        conn.execute("delete from remember_tokens where id = ?", (row["id"],))
        return None
    conn.execute("update remember_tokens set last_used_at = ?, last_ip = ?, expires_at = ? where id = ?",
                 (t, ip or row["last_ip"], t + REMEMBER_DAYS * 86400, row["id"]))
    return row["user_id"]


def forget_remember(conn, cookie_value):
    """Видаляє один токен (вихід на цьому пристрої)."""
    if cookie_value and ":" in cookie_value:
        conn.execute("delete from remember_tokens where selector = ?", (cookie_value.split(":", 1)[0],))


def revoke_remember(conn, user_id):
    """Відкликає всі токени людини (вихід на всіх пристроях)."""
    conn.execute("delete from remember_tokens where user_id = ?", (user_id,))


def set_remember_cookie(resp, value):
    resp.set_cookie(REMEMBER_COOKIE, value, max_age=REMEMBER_DAYS * 86400, httponly=True,
                    samesite="Lax", secure=app.config.get("SESSION_COOKIE_SECURE", False), path="/")
    return resp


def clear_remember_cookie(resp):
    resp.delete_cookie(REMEMBER_COOKIE, path="/")
    return resp


def normalize_phone(raw):
    """Приводить номер до одного вигляду, щоб 067…, 38067… і +38 (067) … були одним логіном.
    Повертає '+380671234567' або None, якщо це не схоже на номер."""
    digits = re.sub(r"\D", "", raw or "")
    if not digits:
        return None
    if len(digits) == 10 and digits.startswith("0"):       # 0671234567
        digits = "38" + digits
    elif len(digits) == 9:                                   # 671234567
        digits = "380" + digits
    if digits.startswith("380") and len(digits) != 12:
        return None
    if not 10 <= len(digits) <= 15:
        return None
    return "+" + digits


def format_phone(p):
    """+380671234567 -> +380 67 123 45 67"""
    if p and p.startswith("+380") and len(p) == 13:
        return f"+380 {p[4:6]} {p[6:9]} {p[9:11]} {p[11:]}"
    return p or ""


def phone_taken(conn, phone, except_id=None):
    return conn.execute("select 1 from users where phone = ? and id != ?", (phone, except_id or 0)).fetchone() is not None


def temp_password():
    """Тимчасовий пароль для скидання: легко продиктувати, працівник змінить його при вході."""
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(alphabet) for _ in range(4)) + "-" + "".join(secrets.choice("23456789") for _ in range(4))


_server_ip = {"at": 0.0, "ip": None}


def server_network(conn):
    """Мережа, у якій зараз сам сервер (основний IP, підмережа /24), і точка, до якої вона прив'язана (або None).
    Сервер стоїть на точці, тож телефони в його мережі — на точці. Перенесли сервер в інше приміщення чи змінили
    роутер, а в «Точки і Wi-Fi» лишилась стара мережа — телефони бачать «Не в робочій мережі»; адмінка й консоль
    сервера нагадують додати нову. None — сервер не в локальній мережі (немає приватного IPv4)."""
    if time.time() - _server_ip["at"] > 30:  # IP — раз на 30 с; точку — щоразу (щойно додали мережу — видно одразу)
        _server_ip.update(at=time.time(), ip=get_local_ip())
    ip = _server_ip["ip"]
    addr = work_ip(ip)
    if addr is None or addr.version != 4 or not addr.is_private:
        return None
    return {"ip": ip, "cidr": suggest_cidr(ip), "location": match_location(conn, ip)}


def suggest_cidr(ip):
    """Яку зону додати для IP: локальна адреса → вся підмережа /24 цього Wi-Fi, публічна → точний IP роутера."""
    addr = work_ip(ip)
    if addr is None:
        return None
    if addr.version == 4 and addr.is_private and not addr.is_loopback:
        return str(ipaddress.ip_network(f"{addr}/24", strict=False))
    return str(ipaddress.ip_network(addr))


# ---------------------------------------------------------------------------
# Швидке підключення телефона: QR-код або код підключення замість IP сервера.
# Працівник бачить у застосунку назву компанії, а адреса сервера в коді перемішана (не читається як 192.168…)
# ---------------------------------------------------------------------------
CONNECT_KEY = b"CrewHub!"
CONNECT_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # без I, L, O, U, щоб не плутати при введенні


def server_url():
    """Адреса сервера для телефонів: якщо адмін відкрив сторінку як localhost, підставляємо IP у локальній мережі."""
    host = request.host
    name, port = (host.rsplit(":", 1) if ":" in host and not host.endswith("]") else (host, ""))
    if name in ("localhost", "127.0.0.1", "[::1]"):
        name = get_local_ip()
    return f"{request.scheme}://{name}{':' + port if port else ''}/"


def connect_code(url):
    """http://192.168.1.23:5000/ → «K7QM2-D9FXA» (IPv4 і порт, перемішані). Для інших адрес коду немає — лише QR."""
    u = urlsplit(url)
    try:
        ip = ipaddress.IPv4Address(u.hostname or "")
    except ValueError:
        return None
    if u.scheme != "http" or u.path not in ("", "/"):
        return None
    raw = bytes(b ^ k for b, k in zip(ip.packed + (u.port or 80).to_bytes(2, "big"), CONNECT_KEY))
    n = int.from_bytes(raw, "big") << 2  # 48 біт → 50 біт = 10 символів
    code = "".join(CONNECT_ALPHABET[(n >> (5 * i)) & 31] for i in range(9, -1, -1))
    return code[:5] + "-" + code[5:]


def connect_link(url, company, loc=None, server_id=None):
    """Вміст QR: адреса сервера (base64), назва компанії, id сервера і, якщо прикріплено, Wi-Fi точки."""
    b64 = lambda v: base64.urlsafe_b64encode(v.encode()).decode().rstrip("=")  # noqa: E731
    q = {"s": b64(url), "n": company}
    if server_id:
        q["i"] = server_id
    if loc is not None and loc["wifi_ssid"]:
        q.update(w=b64(loc["wifi_ssid"]), p=b64(loc["wifi_password"] or ""))
    if loc is not None:
        q["l"] = loc["name"]
    return "crewhub://connect?" + urlencode(q)


def match_location(conn, ip):
    """Точка, до Wi-Fi якої належить IP (найточніша підмережа), або None."""
    addr = work_ip(ip)
    if addr is None:
        return None
    best = None
    for r in conn.execute("select n.cidr, l.id, l.name from networks n join locations l on l.id = n.location_id"
                          " where l.is_active = 1"):
        try:
            net = ipaddress.ip_network(r["cidr"], strict=False)
        except ValueError:
            continue
        if addr.version == net.version and addr in net and (best is None or net.prefixlen > best[0]):
            best = (net.prefixlen, r["id"], r["name"])
    return {"id": best[1], "name": best[2]} if best else None


def ip_in_location(conn, ip, location_id):
    """Чи належить IP до Wi-Fi саме цієї точки (будь-якій з її підмереж).
    Зміну прив'язано до мережі, де її почали: під час пінгу й закриття перевіряємо IP проти
    цієї ж точки, а не будь-якої робочої мережі — щоб зміну не можна було «перенести» в іншу
    мережу чи підмінити IP на чужу робочу точку."""
    addr = work_ip(ip)
    if not location_id or addr is None:
        return False
    for r in conn.execute("select cidr from networks where location_id = ?", (location_id,)):
        try:
            net = ipaddress.ip_network(r["cidr"], strict=False)
        except ValueError:
            continue
        if addr.version == net.version and addr in net:
            return True
    return False


# ---------------------------------------------------------------------------
# Підрахунок годин і грошей
# ---------------------------------------------------------------------------
def pay_rules(conn):
    """Множники оплати з налаштувань: вихідні, нічні години."""
    def num(k):
        return setting_float(k, conn)

    def minutes(k):
        return hhmm_minutes(setting(k, conn), 0) % 1440
    return {"weekend": num("weekend_multiplier"), "night": num("night_multiplier"),
            "night_start": minutes("night_start"), "night_end": minutes("night_end")}


def time_factor(ts, rules):
    """Множник ставки в момент ts. Якщо збігаються вихідний і ніч, береться більший."""
    d = datetime.fromtimestamp(ts)
    f = 1.0
    if d.weekday() >= 5:
        f = max(f, rules["weekend"])
    m, ns, ne = d.hour * 60 + d.minute, rules["night_start"], rules["night_end"]
    if ns != ne and ((ns <= m < ne) if ns < ne else (m >= ns or m < ne)):
        f = max(f, rules["night"])
    return f


@functools.lru_cache(maxsize=8192)
def _day_cuts(ordinal, night_start, night_end):
    """Північ, початок і кінець ночі дня за місцевим часом (мітки часу). Ті самі дні повторюються в тисячах змін,
    а перетворення місцевого часу з урахуванням літнього часу недешеве — рахуємо кожен день один раз."""
    base = datetime.combine(date.fromordinal(ordinal), datetime.min.time())
    return tuple(int((base + timedelta(minutes=m)).timestamp()) for m in (0, night_start, night_end))


def weighted_seconds(a, b, rules):
    """Секунди між a і b, помножені на множник часу: ріжемо інтервал по півночі й межах ночі, кожен шматок —
    зі своїм множником (вихідний, ніч; при збігу більший)."""
    if b <= a:
        return 0.0
    ns, ne = rules["night_start"], rules["night_end"]
    marks = sorted({0, ns, ne, 1440})
    total = 0.0
    d = datetime.fromtimestamp(a).date().toordinal()
    while True:
        cuts = _day_cuts(d, ns, ne)
        if cuts[0] >= b:
            break
        at = {0: cuts[0], ns: cuts[1], ne: cuts[2], 1440: _day_cuts(d + 1, ns, ne)[0]}
        weekend = date.fromordinal(d).weekday() >= 5
        for m1, m2 in zip(marks, marks[1:]):
            lo, hi = max(at[m1], a), min(at[m2], b)
            if hi <= lo:
                continue
            f = max(1.0, rules["weekend"]) if weekend else 1.0
            if ns != ne and ((ns <= m1 < ne) if ns < ne else (m1 >= ns or m1 < ne)):
                f = max(f, rules["night"])
            total += (hi - lo) * f
        d += 1
    return total


def breaks_by_shift(conn, shift_ids):
    """Перерви багатьох змін одним запитом (а не окремим на кожну зміну): {shift_id: [перерви]}."""
    out, ids = {}, list(shift_ids)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for b in conn.execute(f"select * from breaks where shift_id in ({','.join('?' * len(chunk))}) order by started_at", chunk):
            out.setdefault(b["shift_id"], []).append(b)
    return out


def shift_stats(conn, shift, at=None, rules=None, breaks=None):
    """breaks — уже прочитані перерви цієї зміни (з breaks_by_shift), щоб не питати базу на кожну зміну."""
    at = at or now()
    rules = rules or pay_rules(conn)
    end = shift["ended_at"] or at
    gross = max(end - shift["started_at"], 0)
    unpaid = paid_break = 0
    pay_units = weighted_seconds(shift["started_at"], end, rules)
    open_break = None
    for b in (breaks if breaks is not None else conn.execute("select * from breaks where shift_id = ?", (shift["id"],))):
        b_end = b["ended_at"] or end
        dur = max(b_end - b["started_at"], 0)
        w = weighted_seconds(b["started_at"], b_end, rules)
        if b["is_paid"]:
            paid_break += dur
            pay_units -= w * (1 - b["rate_pct"] / 100)  # обід за 50% чи 150% від ставки
        else:
            unpaid += dur
            pay_units -= w
        if b["ended_at"] is None:
            open_break = dict(b)
    worked = max(gross - unpaid, 0)
    rate = shift["hourly_rate"]
    earnings = round(max(pay_units, 0) / 3600 * rate, 2)
    # Скільки зараз нараховується за годину (для живого лічильника на телефоні)
    rate_now = 0.0
    if not shift["ended_at"]:
        if shift["status"] == "active":
            rate_now = rate * time_factor(at, rules)
        elif open_break and open_break["is_paid"]:
            rate_now = rate * time_factor(at, rules) * open_break["rate_pct"] / 100
    return {
        **dict(shift),
        "gross_seconds": gross,
        "unpaid_break_seconds": unpaid,
        "paid_break_seconds": paid_break,
        "worked_seconds": worked,
        "earnings": earnings,
        "base_earnings": round(worked / 3600 * rate, 2),
        "extra_earnings": round(earnings - worked / 3600 * rate, 2),
        "rate_now": round(rate_now, 4),
        "open_break": open_break,
    }


def open_shift(conn, user_id):
    return conn.execute("select * from shifts where user_id = ? and status != 'closed'", (user_id,)).fetchone()


def close_shift(conn, shift_id, end, reason, ip=None):
    row = conn.execute("select started_at from shifts where id = ?", (shift_id,)).fetchone()
    end = max(end, row["started_at"])
    conn.execute("update breaks set ended_at = max(?, started_at) where shift_id = ? and ended_at is null", (end, shift_id))
    conn.execute("update shifts set ended_at = ?, status = 'closed', close_reason = ?, end_ip = coalesce(?, end_ip)"
                 " where id = ?", (end, reason, ip, shift_id))


def day_bounds(d_from, d_to):
    start = int(datetime.combine(d_from, datetime.min.time()).timestamp())
    end = int(datetime.combine(d_to + timedelta(days=1), datetime.min.time()).timestamp())
    return start, end


def payroll(conn, d_from, d_to, user_id=None):
    start, end = day_bounds(d_from, d_to)
    q = "select * from users where (status not in ('dismissed', 'pending') or id in (select user_id from shifts where started_at >= ? and started_at < ?))"
    args = [start, end]
    if user_id:
        q += " and id = ?"
        args.append(user_id)
    rows = []
    rules = pay_rules(conn)
    users = conn.execute(q + " order by full_name", args).fetchall()
    # Зміни, перерви й бонуси всіх людей за період — трьома запитами, а не трьома на кожну людину
    sq, sargs = "select * from shifts where started_at >= ? and started_at < ?", [start, end]
    aq, aargs = "select user_id, amount from adjustments where day between ? and ?", [d_from.isoformat(), d_to.isoformat()]
    if user_id:
        sq, aq = sq + " and user_id = ?", aq + " and user_id = ?"
        sargs.append(user_id)
        aargs.append(user_id)
    by_user, adj_by_user = {}, {}
    for s in conn.execute(sq, sargs):
        by_user.setdefault(s["user_id"], []).append(s)
    for a in conn.execute(aq, aargs):
        adj_by_user.setdefault(a["user_id"], []).append(a["amount"])
    brk = breaks_by_shift(conn, [s["id"] for ss in by_user.values() for s in ss])
    for u in users:
        stats = [shift_stats(conn, s, rules=rules, breaks=brk.get(s["id"], [])) for s in by_user.get(u["id"], [])]
        adj = adj_by_user.get(u["id"], [])
        bonuses = sum(a for a in adj if a > 0)
        penalties = sum(a for a in adj if a < 0)
        earned = round(sum(s["earnings"] for s in stats), 2)
        dpay = dayoff_pay(conn, u, d_from, d_to)
        dayoff = round(sum(x["amount"] for x in dpay), 2)
        rows.append({
            "user": u, "shifts": len(stats),
            "hours": round(sum(s["worked_seconds"] for s in stats) / 3600, 2),
            "earned": earned, "extra": round(sum(s["extra_earnings"] for s in stats), 2), "bonuses": bonuses, "penalties": penalties,
            "dayoffs": len(dpay), "dayoff": dayoff,
            "total": round(earned + dayoff + bonuses + penalties, 2),
        })
    return rows


def dayoff_days(conn, user_id, d_from, d_to, except_rid=0):
    """Дні схвалених дей-оффів людини в періоді."""
    out = set()
    for r in conn.execute("select starts_on, ends_on from requests where user_id = ? and type = 'day_off' and status = 'approved'"
                          " and starts_on <= ? and ends_on >= ? and id != ?",
                          (user_id, d_to.isoformat(), d_from.isoformat(), except_rid or 0)):
        a, b = parse_day(r[0]), parse_day(r[1])
        if not a or not b:
            continue  # зіпсована дата зі старої бази
        d, last = max(a, d_from), min(b, d_to)
        while d <= last:
            out.add(d)
            d += timedelta(days=1)
    return sorted(out)


def dayoff_pay(conn, user, d_from, d_to):
    """Дей-офф оплачується як повний робочий день (робочі години з «Правил») за ставкою людини."""
    if setting("dayoff_paid", conn) != "1":
        return []
    rows = []
    for d in dayoff_days(conn, user["id"], d_from, d_to):
        s0, e0, _ = default_slot(conn, user["id"], d)
        hours = (e0 - s0) / 3600
        rows.append({"day": d, "hours": round(hours, 2), "amount": round(hours * user["hourly_rate"], 2)})
    return rows


def dayoff_full_days(conn, user_id, d_from, d_to):
    """Дні, на які дей-офф уже не взяти: ліміт людей на день вичерпано."""
    per_day = setting_int("dayoff_per_day", conn)
    if not per_day:
        return []
    count = {}
    for r in conn.execute("select user_id, starts_on, ends_on from requests where type = 'day_off' and status = 'approved'"
                          " and starts_on <= ? and ends_on >= ? and user_id != ?", (d_to.isoformat(), d_from.isoformat(), user_id)):
        a, b = parse_day(r[1]), parse_day(r[2])
        if not a or not b:
            continue
        d, last = max(a, d_from), min(b, d_to)
        while d <= last:
            count.setdefault(d, set()).add(r[0])
            d += timedelta(days=1)
    return sorted(d for d, who in count.items() if len(who) >= per_day)


def dayoff_limit_error(conn, user_id, d_from, d_to=None, except_rid=0):
    """Ліміти дей-оффів: не більше N людей в один день і M дей-оффів на людину за місяць. Текст помилки або None."""
    d_to = d_to or d_from
    d = d_from
    while d <= d_to:  # 17.22: дей-офф — лише в будні
        if d.weekday() >= 5:
            return f"На {d:%d.%m} (вихідний) дей-офф не ставиться: оберіть будній день (пн–пт)"
        d += timedelta(days=1)
    per_day, per_month = setting_int("dayoff_per_day", conn), setting_int("dayoff_per_month", conn)
    if per_day:
        for d in dayoff_full_days(conn, user_id, d_from, d_to):
            if not conn.execute("select 1 from requests where id = ? and starts_on <= ? and ends_on >= ?",
                                (except_rid or 0, d.isoformat(), d.isoformat())).fetchone():
                return f"На {d:%d.%m} дей-офф уже взяли інші (максимум {per_day} на день). Оберіть інший день"
    if per_month:
        days = []
        d = d_from
        while d <= d_to:
            days.append(d)
            d += timedelta(days=1)
        for m in sorted({x.replace(day=1) for x in days}):
            first, last = month_range(m.strftime("%Y-%m"))
            used = dayoff_days(conn, user_id, first, last, except_rid)
            new = [x for x in days if first <= x <= last and x not in used]
            if len(used) + len(new) > per_month:
                return (f"У {MONTHS_NOM[m.month - 1].lower()} вже є дей-офф: не більше {per_month} на місяць"
                        if used else f"Не більше {per_month} дей-офф(ів) на місяць")
    return None


# ---------------------------------------------------------------------------
# Годинник зміни
# ---------------------------------------------------------------------------
def hhmm_minutes(v, default):
    try:
        h, m = str(v).split(":")
        return int(h) * 60 + int(m)
    except ValueError:
        return default


def work_window(conn, user_id, t):
    """Робочий час, у який потрапляє мить t (з запасом на ранній прихід): (початок, кінець) або None.
    Спершу особистий «Графік» людини; якщо на цей день графіка немає — загальні години з «Правил» (Пн–Пт)."""
    early = setting_int("auto_early_minutes", conn) * 60
    sc = conn.execute("select starts_at, ends_at from schedule where user_id = ? and starts_at - ? <= ? and ends_at > ?"
                      " order by starts_at limit 1", (user_id, early, t, t)).fetchone()
    if sc:
        return sc["starts_at"], sc["ends_at"]
    ws, we = hhmm_minutes(setting("work_start", conn), 540), hhmm_minutes(setting("work_end", conn), 1080)
    weekends = setting("work_weekends", conn) == "1"
    today = datetime.fromtimestamp(t).date()
    for d in (today, today - timedelta(days=1), today + timedelta(days=1)):  # нічна зміна могла початися вчора
        if d.weekday() >= 5 and not weekends:
            continue
        day0 = datetime.combine(d, datetime.min.time())
        a = int((day0 + timedelta(minutes=ws)).timestamp())
        b = int((day0 + timedelta(minutes=we if we > ws else we + 1440)).timestamp())
        if a - early <= t < b:
            if absence_on(conn, user_id, d):
                return None
            day_start, day_end = day_bounds(d, d)
            if conn.execute("select 1 from schedule where user_id = ? and starts_at >= ? and starts_at < ?",
                            (user_id, day_start, day_end)).fetchone():
                return None  # на цей день є власний графік в інший час
            return a, b
    return None


# Остання присутність людини без зміни: коли телефон пінгував і чому зміна сама не почалась (для «Огляду» адміна)
_presence = {}


def _why(user, ip, loc, t, text):
    _presence[user["id"]] = {"t": t, "ip": ip, "loc": loc["name"] if loc else None, "why": text}
    return None


def next_window_start(conn, user_id, t, horizon_days=7):
    """Коли наступного разу почнеться робочий час людини (уже з запасом на ранній прихід), або None."""
    early = setting_int("auto_early_minutes", conn) * 60
    found = []
    sc = conn.execute("select starts_at from schedule where user_id = ? and starts_at - ? > ? order by starts_at limit 1",
                      (user_id, early, t)).fetchone()
    if sc:
        found.append(sc[0] - early)
    ws = hhmm_minutes(setting("work_start", conn), 540)
    weekends = setting("work_weekends", conn) == "1"
    today = datetime.fromtimestamp(t).date()
    for i in range(horizon_days):
        d = today + timedelta(days=i)
        if (d.weekday() >= 5 and not weekends) or absence_on(conn, user_id, d):
            continue
        d0, d1 = day_bounds(d, d)
        if conn.execute("select 1 from schedule where user_id = ? and starts_at >= ? and starts_at < ?", (user_id, d0, d1)).fetchone():
            continue  # цей день за особистим графіком (уже враховано вище)
        a = int((datetime.combine(d, datetime.min.time()) + timedelta(minutes=ws)).timestamp()) - early
        if a > t:
            found.append(a)
            break
    return min(found) if found else None


def next_check(conn, user, loc, t, res):
    """Через скільки секунд застосунку є сенс знову питати про автозміну (поки зміни немає). Замість пінгу кожні
    2–5 хв цілодобово телефон спить до початку робочого часу; зміну мережі він помічає й так, без пінгів."""
    if res.get("waiting_until"):
        return max(int(res["waiting_until"]) - t, 5)
    if loc is None:
        return 1800       # не робоча мережа: перевіримо, коли зміниться мережа, або за пів години
    if res.get("other_device") or user["status"] != "active" or setting("auto_start", conn) != "1":
        return 3600
    nxt = next_window_start(conn, user["id"], t)
    return min(max((nxt - t) if nxt else 3600, 60), 3600)


def work_hours_text(conn):
    days = "щодня" if setting("work_weekends", conn) == "1" else "Пн–Пт"
    return f"{setting('work_start', conn)}–{setting('work_end', conn)} {days}"


def try_auto_start(conn, user, loc, ip, device, t):
    """Автостарт: людина в робочому Wi-Fi, у свій робочий час, і сьогодні в цьому вікні ще не працювала
    (якщо закрила зміну сама — повторно не відкриваємо). Прийшов раніше — відлік з початку робочого часу."""
    if not loc:
        return _why(user, ip, loc, t, f"телефон у мережі з IP {ip}, а це не робоча мережа: додайте її в «Точки і Wi-Fi»")
    if user["status"] != "active":
        return _why(user, ip, loc, t, "статус не «Активний»")
    if setting("auto_start", conn) != "1":
        return _why(user, ip, loc, t, "автостарт вимкнено в «Правилах»")
    w = work_window(conn, user["id"], t)
    if not w:
        if absence_on(conn, user["id"], datetime.fromtimestamp(t).date()):
            return _why(user, ip, loc, t, "сьогодні відсутність (дей-офф, відпустка чи лікарняний)")
        return _why(user, ip, loc, t, f"зараз не робочий час (загальні години {work_hours_text(conn)}, або за особистим графіком)")
    start, end = w
    early = setting_int("auto_early_minutes", conn) * 60
    if conn.execute("select 1 from shifts where user_id = ? and started_at >= ? and started_at < ?",
                    (user["id"], start - early, end)).fetchone():
        return _why(user, ip, loc, t, "зміну на цей робочий час уже закрито, вдруге сама не починається")
    # Телефон іншої людини — до прив'язки: «своїм» він не стане, а зміна з нього не почнеться (foreign_phone_action)
    flag, refuse = phone_check(conn, user, device, ip, None, "auto_start")
    if refuse:
        return _why(user, ip, loc, t, "чужий акаунт: телефон іншої людини — зміна з нього не починається")
    if flag and flag.startswith("other:"):
        # Телефон іншої людини в мережі — ознака, що на роботі вона, а не власник цього акаунта: сама зміна з нього
        # не починається і телефон не прив'язується до акаунта (інакше чужий телефон ставав би «своїм»).
        # Вручну почати можна — з позначкою «чужий акаунт» (foreign_phone_action = flag)
        return _why(user, ip, loc, t, "чужий акаунт: телефон іншої людини — сама зміна з нього не починається, лише вручну")
    if not device_allowed(conn, user["id"], device, ip):
        _why(user, ip, loc, t, "пінг з іншого телефона, ніж прив'язаний до людини (див. картку працівника)")
        if not conn.execute("select 1 from conn_log where user_id = ? and event = 'denied' and details like '%other_device%'"
                            " and created_at > ?", (user["id"], t - 1800)).fetchone():  # у журнал не частіше раз на 30 хв
            log_clock(conn, user["id"], None, "denied", ip, loc["id"], False, device, {"reason": "other_device"})
        return {"other_device": True}
    if t < start:
        _early_seen[user["id"]] = t  # уже на місці, але робочий час ще не почався
        _why(user, ip, loc, t, f"прийшов раніше, зміна почнеться сама о {datetime.fromtimestamp(start):%H:%M}")
        return {"waiting_until": start}
    _presence.pop(user["id"], None)
    seen = _early_seen.pop(user["id"], 0)
    grace = max(setting_int("wifi_grace_minutes", conn) * 60, 180)
    began = start if seen >= start - early and t - start <= grace else t
    note = "Автостарт по Wi-Fi"
    if began == t and setting("outage_credit", conn) == "1":
        # Світло з'явилось щойно, а робочий час почався, поки його не було: людина могла прийти раніше, але
        # ні роутер, ні сервер не працювали — відлік з початку робочого часу (або з початку відключення)
        o = conn.execute("select started_at, ended_at from outages where ended_at >= ? and ended_at > ?"
                         " order by ended_at desc limit 1", (t - OUTAGE_GRACE, start)).fetchone()
        if o and max(start, o["started_at"]) < t:
            began = max(start, o["started_at"])
            note += " · час без світла зараховано"
    try:
        cur = conn.execute("insert into shifts(user_id, location_id, started_at, hourly_rate, last_seen_at, last_seen_ip, start_ip, device, note,"
                           " device_flag, device_name) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (user["id"], loc["id"], began, user["hourly_rate"], t, ip, ip, device, note, flag,
                            device_name() if has_request_context() and device else None))
    except sqlite3.IntegrityError:  # зміну щойно відкрив інший запит
        return None
    log_clock(conn, user["id"], cur.lastrowid, "auto_start", ip, loc["id"], True, device)
    notify(conn, user["id"], "Зміну розпочато автоматично", f"{loc['name']}, з {datetime.fromtimestamp(began):%H:%M}")
    return {"auto_started": True}


_early_seen = {}


def _away(conn, shift, t, extra):
    """Застосунок повідомив, коли телефон справді втратив робочий Wi-Fi (away_since) — це перерва, навіть якщо
    телефон уже повернувся. Повертає мить початку відсутності або None."""
    try:
        since = int((extra or {}).get("away_since") or 0)
    except (TypeError, ValueError):
        return None
    if not since or since > t or since < shift["started_at"]:
        return None
    if setting("outage_credit", conn) == "1" and conn.execute(
            "select 1 from outages where ? between started_at - 120 and ended_at", (since,)).fetchone():
        return None  # Wi-Fi зник, бо зникло світло (роутер згас разом із сервером), — людина нікуди не йшла
    return since


def clock_action(conn, user, action, ip, device=None, kind=None, extra=None):
    """Усі дії зміни. Повертає dict {ok, error?, ...}; відмови теж пишуться в журнал підключень."""
    loc = match_location(conn, ip)
    shift = open_shift(conn, user["id"])
    t = now()
    # Зміну прив'язано до точки, де її почали: присутність під час зміни перевіряємо проти неї.
    same_net = bool(shift) and ip_in_location(conn, ip, shift["location_id"])

    def state(extra=None):
        s = open_shift(conn, user["id"])
        on_net = ip_in_location(conn, ip, s["location_id"]) if s else (loc is not None)
        return {"ok": True, "on_work_network": on_net, "location": loc["name"] if loc else None,
                "ip": ip, "shift": shift_stats(conn, s) if s else None,
                "heartbeat_seconds": setting_int("heartbeat_seconds", conn), "auto_start": setting("auto_start", conn) == "1",
                "why": None if s or user["id"] not in _presence or _presence[user["id"]]["t"] != t else _presence[user["id"]]["why"],
                "next_check": None if s else next_check(conn, user, loc, t, extra or {}),
                **(extra or {})}

    if action in ("check", "auto", "heartbeat") and not shift:
        res = try_auto_start(conn, user, loc, ip, device, t)
        if action == "heartbeat" and not res:
            return {"ok": False, "error": "Немає відкритої зміни"}
        return state(res)

    if action in ("check", "auto"):
        if action == "auto" and shift:  # фоновий пінг застосунку = звичайний пінг присутності
            action = "heartbeat"
        else:
            return state()

    if action == "start":
        if user["status"] != "active":
            log_clock(conn, user["id"], None, "denied", ip, loc and loc["id"], False, device, {"reason": "status"})
            return {"ok": False, "error": "Ваш статус не дозволяє почати зміну"}
        if loc is None:
            log_clock(conn, user["id"], None, "denied", ip, None, False, device, {"reason": "not_on_work_network"})
            return {"ok": False, "error": f"Ви не в робочій мережі Wi-Fi (ваш IP {ip})", "ip": ip}
        if shift:
            return state({"already": True})  # повторне натискання при лагах не ламає нічого
        flag, refuse = phone_check(conn, user, device, ip, extra, "start")  # відмітив колегу на своєму телефоні?
        if refuse:
            log_clock(conn, user["id"], None, "denied", ip, loc["id"], False, device, {"reason": "other_phone"})
            return {"ok": False, "error": refuse}
        try:
            cur = conn.execute("insert into shifts(user_id, location_id, started_at, hourly_rate, last_seen_at, last_seen_ip, start_ip, device,"
                               " device_flag, device_name) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               (user["id"], loc["id"], t, user["hourly_rate"], t, ip, ip, device, flag,
                                device_name() if has_request_context() else None))
        except sqlite3.IntegrityError:  # зміну щойно відкрив інший запит
            return state({"already": True})
        log_clock(conn, user["id"], cur.lastrowid, "start", ip, loc["id"], True, device)
        return state()

    keep = setting("offline_keeps_counting", conn) == "1"  # втрата зв'язку не зупиняє зміну
    if action == "left":
        # Телефон вийшов з робочого Wi-Fi (застосунок повідомляє через мобільний інтернет): пауза з цієї миті
        since = (_away(conn, shift, t, extra) if shift else None) or t
        if shift and shift["status"] == "active" and not keep and not on_duty(shift):  # «на роботі» — без паузи (17.22)
            start_wifi_pause(conn, shift, max(since, shift["started_at"]), "left", ip)
        return state()

    if not shift:
        if action == "stop":
            return state({"already": True})
        return {"ok": False, "error": "Немає відкритої зміни"}

    if action == "stop":
        # Анти-фрод: поза мережею точки (інша мережа чи підміна IP) зміна закривається часом останнього пінгу з точки.
        end = t if same_net else shift["last_seen_at"]
        close_shift(conn, shift["id"], end, "manual", ip)
        log_clock(conn, user["id"], shift["id"], "stop", ip, shift["location_id"], same_net, device,
                  None if same_net else {"ended_at_last_seen": end})
        closed = shift_stats(conn, conn.execute("select * from shifts where id = ?", (shift["id"],)).fetchone())
        return state({"closed_shift": closed, "off_network": not same_net})

    if action == "break_start":
        if shift["status"] != "active":
            return {"ok": False, "error": "Зміна не активна"}
        kind = "rest" if kind == "rest" else "lunch"
        if setting(kind + "_enabled", conn) != "1":
            return {"ok": False, "error": "Цей вид перерви вимкнено адміністратором"}
        paid = setting_int(kind + "_is_paid", conn)
        pct = setting_float(kind + "_rate_pct", conn)
        conn.execute("insert into breaks(shift_id, kind, is_paid, rate_pct, started_at) values (?, ?, ?, ?, ?)",
                     (shift["id"], kind, paid, pct if paid else 0, t))
        conn.execute("update shifts set status = 'paused' where id = ?", (shift["id"],))
        log_clock(conn, user["id"], shift["id"], "break_start", ip, loc and loc["id"], True, device, {"kind": kind})
        return state()

    if action == "break_end":
        if shift["status"] != "paused":
            return state({"already": True})
        if not same_net:  # продовжити зміну можна лише з мережі своєї точки (консистентно зі stop/heartbeat)
            log_clock(conn, user["id"], shift["id"], "denied", ip, None, False, device, {"reason": "not_on_work_network", "action": "break_end"})
            return {"ok": False, "error": "Щоб продовжити зміну, підключіться до робочого Wi-Fi", "ip": ip}
        conn.execute("update breaks set ended_at = ? where shift_id = ? and ended_at is null", (t, shift["id"]))
        conn.execute("update shifts set status = 'active', last_seen_at = ?, last_seen_ip = ? where id = ?", (t, ip, shift["id"]))
        log_clock(conn, user["id"], shift["id"], "break_end", ip, shift["location_id"], True, device)
        return state()

    if action == "heartbeat":
        if not same_net:
            # Пінг з іншої мережі (зміна прив'язана до своєї точки, IP поза нею або підмінений)
            log_clock(conn, user["id"], shift["id"], "heartbeat_foreign_ip", ip, None, False, device)
            if shift["status"] == "active" and not keep and not on_duty(shift):
                # Людина точно не на своїй точці: пауза з останнього пінгу з точки («на роботі» — керівник каже інше)
                start_wifi_pause(conn, shift, shift["last_seen_at"], "left", ip)
            return state()
        if device:
            # Чужу зміну тримає живою телефон колеги (Ольга почала зміну, а пінгує телефон Івана) — підозріло
            flag, refuse = phone_check(conn, user, device, ip, extra, "heartbeat")
            if refuse:
                return {**state(), "ok": False, "error": refuse}  # такий пінг присутність не продовжує
            if flag and flag.startswith("other:"):
                conn.execute("update shifts set device_flag = ? where id = ? and (device_flag is null or device_flag = 'new')",
                             (flag, shift["id"]))
        away = _away(conn, shift, t, extra)
        b = conn.execute("select * from breaks where shift_id = ? and ended_at is null", (shift["id"],)).fetchone()
        if b and b["kind"] == "wifi_loss":
            forgive = setting_int("silence_forgive_minutes", conn) * 60
            # Простити «мовчання» можна лише застосунку: його телефон справді засинає і пінгує рідше.
            # Браузер не спить — закрита вкладка означає, що людина пішла. Тож і цей пінг має бути від
            # застосунку (а не з браузера під тим самим акаунтом), і зміна — розпочата застосунком.
            sleepy = sleepy_shift(shift) and (device or "").startswith("app-")
            if sleepy and b["reason"] == "silence" and not away and t - b["started_at"] <= forgive:
                # Телефон лише спав (Wi-Fi не втрачав) і знову озвався з точки: людина весь час була тут
                conn.execute("delete from breaks where id = ?", (b["id"],))
                log_clock(conn, user["id"], shift["id"], "wifi_restored", ip, shift["location_id"], True, device, {"slept_seconds": t - b["started_at"]})
            else:
                # Застосунок каже, коли телефон справді вийшов: до цієї миті він спав на точці (в межах тієї ж поблажки)
                since = away if sleepy and away and away - b["started_at"] <= forgive else b["started_at"]
                conn.execute("update breaks set ended_at = ?, started_at = max(started_at, ?), reason = 'left' where id = ?",
                             (t, since, b["id"]))
                log_clock(conn, user["id"], shift["id"], "wifi_restored", ip, shift["location_id"], True, device)
                if b["notified"]:  # про втрату повідомляли — повідомляємо й про повернення
                    notify(conn, user["id"], "Зміну відновлено", "Ви знову в робочій мережі")
                    notify_staff(conn, "Wi-Fi відновлено", f"{user['full_name']} знову на точці")
            conn.execute("update shifts set status = 'active' where id = ?", (shift["id"],))
        elif away and shift["status"] == "active" and t - away >= 60 and not keep and not on_duty(shift):
            # Вийшов і повернувся, поки сервер чекав: відсутність — неоплачувана перерва
            conn.execute("insert into breaks(shift_id, kind, is_paid, rate_pct, started_at, ended_at, reason)"
                         " values (?, 'wifi_loss', 0, 0, ?, ?, 'left')", (shift["id"], away, t))
            log_clock(conn, user["id"], shift["id"], "wifi_lost", ip, shift["location_id"], False, device, {"away_since": away, "back": t})
        app_dev = (device or "").startswith("app-")
        conn.execute("update shifts set last_seen_at = ?, last_seen_ip = ?, device = coalesce(?, device), bg_ok = ? where id = ?",
                     (t, ip, device if app_dev else None,
                      int(bool(extra["unrestricted"])) if app_dev and "unrestricted" in (extra or {}) else shift["bg_ok"], shift["id"]))
        return state()

    return {"ok": False, "error": "Невідома дія"}


def note_battery(conn, shift_id, body):
    """Заряд з пінгу (застосунок шле завжди, браузер — якщо дає navigator.getBattery). Телефон озвався — отже, живий."""
    try:
        pct = int(body.get("battery"))
    except (TypeError, ValueError):
        pct = None
    if pct is not None and 0 <= pct <= 100:
        conn.execute("update shifts set battery = ?, charging = ?, battery_at = ?, power_lost_at = null where id = ?",
                     (pct, int(bool(body.get("charging"))), now(), shift_id))
    else:
        conn.execute("update shifts set power_lost_at = null where id = ? and power_lost_at is not null", (shift_id,))


def battery_dead(conn, s):
    """Телефон замовк, бо розрядився: останній відомий заряд ≤ battery_dead_pct, не на зарядці, і цей заряд
    повідомлено не раніше ніж за 30 хв до останнього зв'язку (старе «5 %» нічого не каже — телефон могли зарядити)."""
    pct = setting_int("battery_dead_pct", conn)
    return bool(pct and s["battery"] is not None and s["battery"] <= pct and not s["charging"]
                and s["battery_at"] and s["battery_at"] >= s["last_seen_at"] - 1800)


def browser_phone(conn, shift):
    """Зміна в браузері телефона (не застосунок і не комп'ютер): пристрій зміни в історії людини позначено телефоном."""
    return bool(shift["device"]) and not shift["device"].startswith("app-") and bool(conn.execute(
        "select 1 from device_history where user_id = ? and device_key = ? and phone = 1", (shift["user_id"], shift["device"])).fetchone())


def net_note(conn, s):
    """Чому сервер може не бачити телефон зміни, коли сторінку закрито (браузер на телефоні — напр., iPhone), — для
    «Огляду» (17.15). None — бачить (за MAC) або це застосунок, який пінгує сам."""
    if not s or not s["last_seen_ip"] or setting("lan_presence", conn) != "1" or not browser_phone(conn, s):
        return None
    if (s["mac"] or neighbour_mac(s["last_seen_ip"], cached_only=True)) in shared_macs():
        return ("телефон за роутером чи підсилювачем (спільний MAC): поки сторінку закрито, сервер його не бачить — "
                "переведіть підсилювач у режим «точка доступу»")
    if not s["mac"]:
        return "MAC телефона ще не підтверджено: поки сторінку закрито, сервер його не бачить (підтвердить сам, щойно телефон відповість у Wi-Fi)"
    return None


def sleepy_shift(shift):
    """Зміна з застосунку: телефон засинає і пінгує рідше (служба не тримає процесор увімкненим — бережемо батарею),
    тож його тишу можна простити. Вихід з Wi-Fi застосунок повідомляє окремо, з точним часом (away_since)."""
    return (shift["device"] or "").startswith("app-")


OUTAGE_GRACE = 600  # с після відновлення світла: поки завантажиться роутер і телефони знову підключаться


def restore_after_outage(conn, start, end, cause="server"):
    """Сервер не працював з start до end (вимкнули світло, перезапуск, сон комп'ютера) — це знаємо з alive_at,
    який фонова перевірка пише кожні 15 с. Телефони весь цей час не могли пінгувати, тож людей не караємо.
    outage_credit = 1 (типово): зміни, що йшли до відключення, тривають, а час без світла зараховується —
    до відновлення, але не далі кінця робочого часу (якщо він скінчився, поки світла не було). Потім сервер
    чекає OUTAGE_GRACE, поки телефони знову в Wi-Fi; хто не озвався — пауза з моменту відновлення.
    outage_credit = 0: пауза з початку відключення (неоплачувана). Повертає кількість змін.
    cause = "network" (17.17): сервер працював, але не відповідав роутер — мережа впала; рахується так само."""
    what = "Роутер не працював" if cause == "network" else "Сервер не працював"
    conn.execute("insert into outages(started_at, ended_at) values (?, ?)", (start, end))
    meta_set(conn, "outage_end", end)
    credit = setting("outage_credit", conn) == "1"
    # Активна зміна = фонова перевірка вважала телефон на зв'язку (застосунок у сні пінгує раз на 5–15 хв)
    quiet = max(setting_int("sleep_grace_minutes", conn), setting_int("wifi_grace_minutes", conn)) * 60
    rows = conn.execute("select s.*, u.full_name from shifts s join users u on u.id = s.user_id where s.status = 'active'"
                        " and s.power_lost_at is null and s.last_seen_at >= ? and s.confirmed_until is null", (start - quiet,)).fetchall()
    hm = lambda x: f"{datetime.fromtimestamp(x):%H:%M}"  # noqa: E731
    span = f"{hm(start)}–{hm(end)} ({fmt_dur(end - start)})"
    for s in rows:
        if not credit:
            start_wifi_pause(conn, s, max(s["last_seen_at"], start), "outage", log=False)
            log_clock(conn, s["user_id"], s["id"], "wifi_lost", None, s["location_id"], False, None, {"reason": "outage", "since": start})
            continue
        until = end
        w = work_window(conn, s["user_id"], s["started_at"])
        if w and w[1] < end:
            until = max(w[1], s["last_seen_at"])  # робочий час скінчився, поки не було світла
        conn.execute("update shifts set last_seen_at = ? where id = ?", (until, s["id"]))
        log_clock(conn, s["user_id"], s["id"], "outage_credit", None, s["location_id"], True, None,
                  {"from": max(start, s["last_seen_at"]), "to": until})
        notify(conn, s["user_id"], f"{what} " + span,
               "Зміну продовжено, цей час зараховано" if until == end else f"Зміну зараховано до кінця робочого часу ({hm(until)})")
    log_clock(conn, None, None, "network_downtime" if cause == "network" else "server_downtime", None, None, True, None,
              {"from": start, "to": end, "seconds": end - start, "shifts": len(rows)})
    if rows or end - start >= 300:
        notify_staff(conn, what, f"{span}. " + (
            (f"Змін, що тривали: {len(rows)} — час зараховано" if credit else f"Змін на паузі: {len(rows)}") if rows else "Відкритих змін не було"))
    return len(rows)


# Сповіщати про втрату Wi-Fi лише якщо пауза триває стільки: короткі збої роутера чи перехід між точками
# доступу не засипають людину й кожного модератора парою «втрачено / відновлено»
WIFI_NOTIFY_AFTER = 180


def start_wifi_pause(conn, shift, since, reason, ip=None, log=True):
    """Пауза через Wi-Fi: 'left' — телефон точно поза точкою, 'silence' — просто довго не озивався.
    Сповіщення надішле sweep(), якщо пауза протримається WIFI_NOTIFY_AFTER секунд."""
    conn.execute("insert into breaks(shift_id, kind, is_paid, rate_pct, started_at, reason) values (?, 'wifi_loss', 0, 0, ?, ?)",
                 (shift["id"], since, reason))
    conn.execute("update shifts set status = 'paused' where id = ?", (shift["id"],))
    if log:
        log_clock(conn, shift["user_id"], shift["id"], "wifi_lost", ip, shift["location_id"], False, None, {"reason": reason, "since": since})


def pause_deadline(conn, b, user_id, shift_start, outage_end, pause_limit, after_end, forgive):
    """Коли sweep закриє зміну на Wi-Fi-паузі b: (пішов після кінця робочого часу, час закриття). Закривається вона
    часом початку паузи — очікування не оплачується."""
    # Пішов після кінця зміни: чекаємо auto_close_minutes (раптом повернеться), у робочий час — wifi_pause_close_minutes.
    w = work_window(conn, user_id, shift_start)
    ended = w is not None and b["started_at"] >= w[1] - 15 * 60
    # Телефон лише замовк (міг заснути) — чекаємо довше: озветься з точки, і час зарахується
    limit = after_end if ended else (max(pause_limit, forgive) if b["reason"] == "silence" and sleepy_shift(b) else pause_limit)
    # Пауза через відключення світла: чекаємо від появи світла, а не від початку відключення —
    # інакше довге відключення одразу закрило б зміну людині, яка нікуди не йшла
    since = max(b["started_at"], outage_end) if b["reason"] == "outage" else b["started_at"]
    if b["reason"] == "nat":  # телефон за NAT (17.22): чекали nat_grace_minutes, лише тоді поставили паузу
        since = b["started_at"] + setting_int("nat_grace_minutes", conn) * 60
    return ended, since + limit


def pause_close_note(conn, s):
    """Для «Огляду»: зміна на Wi-Fi-паузі — коли людина пішла, коли зміну закриє сервер і до котрої її оплачено (17.15)."""
    b = conn.execute("select b.started_at, b.reason, s.device from breaks b join shifts s on s.id = b.shift_id where b.shift_id = ?"
                     " and b.kind = 'wifi_loss' and b.ended_at is null order by b.id desc limit 1", (s["id"],)).fetchone()
    if not b:
        return None
    _ended, at = pause_deadline(conn, b, s["user_id"], s["started_at"], int(meta_get(conn, "outage_end", 0)),
                                setting_int("wifi_pause_close_minutes", conn) * 60, setting_int("auto_close_minutes", conn) * 60,
                                setting_int("silence_forgive_minutes", conn) * 60)
    hm = lambda x: f"{datetime.fromtimestamp(x):%H:%M}"  # noqa: E731
    return f"зв'язку з робочим Wi-Fi немає з {hm(b['started_at'])} — сервер закриє зміну о {hm(at)}, оплата до {hm(b['started_at'])}"


# --- Інші ознаки присутності перед паузою (17.22) ---------------------------------------------------------------
# Зміна мовчить (браузер заснув, перевірка за MAC не вдається — напр., телефон за другим роутером/NAT). Перш ніж
# поставити паузу, сервер дивиться, чи є інша СПРАВЖНЯ ознака людини, а не вигадує присутність:
#   1) запит з будь-якої сторінки чи API з її сесії, з того ж пристрою, з мережі точки — свіжіший за останній пінг;
#   2) телефон за NAT: сам телефон за роутером сервер не бачить (у таблиці сусідів лише MAC роутера, і на стук відповідає
#      роутер, а не телефон). Тож лише якщо роутер живий (відповів на стук) — довший пільговий час nat_grace_minutes
#      від останнього запиту з кодом пристрою зміни. Роутер мовчить — ознаки немає;
#   3) Web Push (якщо людина ввімкнула сповіщення): «прокинься» — service worker телефона сам шле пінг; він дійде, лише
#      якщо телефон у мережі точки (сервер у локальній мережі), і тоді це звичайний пінг з робочого Wi-Fi.
# Пауза, якщо ознаки так і не з'явилось, — як і раніше, з останнього пінгу: час без людини не оплачується.
_activity = {}  # id людини → {"t", "ip", "dev"}: останній запит з її сесії (будь-яка сторінка чи API)
_router_seen = {}  # IP роутера/NAT → (MAC, коли востаннє відповів на стук presence_step)
_wake = {}  # id зміни → коли надіслали push «прокинься»
_kept = {}  # id зміни → (ознака, last_seen_at): що вже записали в журнал (не писати кожні 15 с)
PUSH_WAKE_WAIT = 90  # с: стільки чекаємо пінгу після push «прокинься», перш ніж поставити паузу
PUSH_WAKE_EVERY = 1800  # с: не частіше одного push «прокинься» на зміну
ROUTER_FRESH = 180  # с: роутер відповідав не раніше — живий


def nat_mac(conn, s):
    """MAC роутера/NAT, за яким телефон зміни (спільний MAC), або None — телефон видно напряму."""
    ip = s["last_seen_ip"]
    if not ip:
        return None
    mac = s["mac"] or neighbour_mac(ip, cached_only=True) or (_router_seen.get(ip) or (None,))[0]
    if not mac:
        row = conn.execute("select mac from lan_devices where ip = ? order by last_seen desc limit 1", (ip,)).fetchone()
        mac = row and row[0]
    return mac if mac and (mac in shared_macs() or router_mac(conn, mac)) else None


def router_alive(conn, ip, mac, t):
    """Роутер/NAT на цьому IP щойно відповідав (стук presence_step, підтверджений запис таблиці сусідів чи пошук
    пристроїв у мережі). Живий роутер ще не означає людину — лише що мережа за ним працює."""
    seen = _router_seen.get(ip)
    if seen and seen[0] == mac and t - seen[1] <= ROUTER_FRESH:
        return True
    if neighbour_mac(ip, cached_only=True) == mac and time.time() - _mac_cache["at"] <= ROUTER_FRESH:
        return True
    return bool(conn.execute("select 1 from lan_devices where mac = ? and ip = ? and last_seen >= ?", (mac, ip, t - ROUTER_FRESH)).fetchone())


def note_activity(uid, ip, dev, t=None):
    """Запит з сесії людини (кличе before_request): ознака присутності, якщо зміна мовчить."""
    if not uid:
        return
    _activity[uid] = {"t": t or now(), "ip": ip, "dev": dev}
    if len(_activity) > 5000:
        _activity.clear()


def _own_device(conn, s, dev):
    """Запит з пристрою цієї зміни або з телефона цієї ж людини (а не з чужого ПК під її акаунтом)."""
    if not dev:
        return False
    if s["device"] and dev == s["device"]:
        return True
    return bool(conn.execute("select 1 from device_history where user_id = ? and device_key = ? and phone = 1",
                             (s["user_id"], dev)).fetchone())


def _kept_log(conn, s, kind, details):
    """Ознака втримала зміну — у журнал підключень, раз на ознаку за одну тишу."""
    if _kept.get(s["id"]) == (kind, s["last_seen_at"]):
        return
    _kept[s["id"]] = (kind, s["last_seen_at"])
    if len(_kept) > 5000:
        _kept.clear()
    log_clock(conn, s["user_id"], s["id"], "presence_kept", s["last_seen_ip"], s["location_id"], True, None, {"ознака": kind, **details})


def presence_hold(conn, s, t, grace):
    """Зміна s мовчить довше grace: чи є інша справжня ознака, що людина на точці. Повертає назву ознаки (зміну не
    ставимо на паузу зараз) або None (ознак немає — пауза, як і раніше). Запит сторінки ще й зсуває last_seen_at."""
    hm = lambda x: f"{datetime.fromtimestamp(x):%H:%M:%S}"  # noqa: E731
    a = _activity.get(s["user_id"])
    if a and a["t"] > s["last_seen_at"] and ip_in_location(conn, a["ip"], s["location_id"]) and _own_device(conn, s, a["dev"]):
        conn.execute("update shifts set last_seen_at = ?, last_seen_ip = ? where id = ? and last_seen_at < ?",
                     (a["t"], a["ip"], s["id"], a["t"]))
        _kept_log(conn, s, "запит сторінки", {"запит о": hm(a["t"]), "IP": a["ip"]})
        if t - a["t"] < grace:
            return "запит сторінки"
        s = {**dict(s), "last_seen_at": a["t"], "last_seen_ip": a["ip"]}
    nat_grace = setting_int("nat_grace_minutes", conn) * 60
    mac = nat_mac(conn, s) if nat_grace else None
    if mac and t - s["last_seen_at"] < nat_grace:
        if router_alive(conn, s["last_seen_ip"], mac, t):
            _kept_log(conn, s, "роутер/NAT живий", {"роутер": mac, "останній запит з пристрою": hm(s["last_seen_at"]),
                                                     "чекаємо до": hm(s["last_seen_at"] + nat_grace)})
            return "роутер/NAT живий"
    if sleepy_shift(s):
        return None  # застосунок і так будить себе сам
    import push
    if not push.enabled() or not conn.execute("select 1 from push_subscriptions where user_id = ? limit 1", (s["user_id"],)).fetchone():
        return None
    sent = _wake.get(s["id"])
    if sent and sent > s["last_seen_at"] and t - sent < PUSH_WAKE_WAIT:
        return "push «прокинься»"  # чекаємо відповіді service worker
    if not sent or t - sent >= PUSH_WAKE_EVERY:
        _wake[s["id"]] = t
        push.send(s["user_id"], "CrewHub: зміна триває", "Перевіряємо зв'язок з робочим Wi-Fi", "/me", conn=conn, extra={"wake": 1})
        log_clock(conn, s["user_id"], s["id"], "presence_wake", s["last_seen_ip"], s["location_id"], True, None,
                  {"тиша з": hm(s["last_seen_at"])})
        return "push «прокинься»"
    return None


def on_duty(s):
    """Керівник поставив галочку «Працівник на роботі»: зміна йде без перевірки зв'язку до confirmed_until."""
    return bool(s) and "confirmed_until" in s.keys() and s["confirmed_until"] is not None


def sweep(conn):
    """Фонова перевірка (кожні 15 с): втрата Wi-Fi, затягнута Wi-Fi пауза, забуті зміни."""
    t = now()
    grace = setting_int("wifi_grace_minutes", conn) * 60
    action = setting("wifi_loss_action", conn)
    changed = 0
    # Галочка «Працівник на роботі» (17.22): зміна закривається рівно в кінець робочого часу, який підтвердив керівник
    for s in conn.execute("select * from shifts where status != 'closed' and confirmed_until is not null and confirmed_until <= ?",
                          (t,)).fetchall():
        changed += 1
        close_shift(conn, s["id"], s["confirmed_until"], "auto_close")
        log_clock(conn, s["user_id"], s["id"], "auto_close", s["last_seen_ip"], s["location_id"], True, None,
                  {"ended_at": s["confirmed_until"], "on_duty": True})
        notify(conn, s["user_id"], "Зміну закрито автоматично",
               f"Кінець робочого часу — {datetime.fromtimestamp(s['confirmed_until']):%H:%M} (на роботі — підтверджено керівником)")
    # Роутер не відповідає — впала мережа (17.17): як і без світла, телефони не можуть пінгувати. Нікого не ставимо на
    # паузу і не оновлюємо alive_at — коли мережа повернеться, цей час зарахується так само, як відключення світла
    if network_down():
        conn.commit()
        return 0
    # Якщо сервер не працював (немає світла, перезапуск, сон комп'ютера), телефони не могли пінгувати.
    alive = int(meta_get(conn, "alive_at", 0))
    if alive and t - alive > grace:
        cause, _net["recovered"] = ("network" if _net["recovered"] else "server"), None
        restore_after_outage(conn, alive, t, cause)
    meta_set(conn, "alive_at", t)
    outage_end = int(meta_get(conn, "outage_end", 0))
    sleep = max(setting_int("sleep_grace_minutes", conn) * 60, grace)
    phone_grace = setting_int("browser_phone_grace_minutes", conn) * 60
    soft = setting_int("soft_check_minutes", conn) * 60
    pause_limit = setting_int("wifi_pause_close_minutes", conn) * 60
    after_end = setting_int("auto_close_minutes", conn) * 60
    keep = setting("offline_keeps_counting", conn) == "1"
    for s in conn.execute("select s.*, u.full_name from shifts s join users u on u.id = s.user_id"
                          " where s.status = 'active' and s.last_seen_at < ? and s.confirmed_until is null", (t - grace,)).fetchall():
        if outage_end and t - outage_end < OUTAGE_GRACE and s["last_seen_at"] >= outage_end:
            continue  # світло щойно з'явилось: роутер вантажиться, телефони ще не в Wi-Fi — чекаємо
        if soft and s["last_seen_at"] >= t - soft_grace(soft):
            # М'який облік: телефон перевіряють раз на soft у випадковий момент, тож між двома перевірками буває до
            # 2·soft тиші — це не пауза. Пішов довше — пауза все одно з останньої ознаки (час без людини не оплачується)
            continue
        if sleepy_shift(s) and s["last_seen_at"] >= t - sleep:
            # застосунок: телефон міг просто заснути, у сні Android будить службу раз на 5–15 хв.
            # Вихід з Wi-Fi служба повідомляє сама (away_since), тож тут чекаємо лише на випадок, що телефон вимкнули
            continue
        if not sleepy_shift(s) and phone_grace > grace and s["last_seen_at"] >= t - phone_grace and browser_phone(conn, s):
            # Браузер на телефоні (iPhone чи Android без застосунку): у кишені сторінка засинає і не пінгує, а сонний
            # iPhone не завжди відповідає й на перевірку за MAC — чекаємо довше. Пішов насправді — пауза все одно
            # з останнього пінгу з точки (час не зарахується), а пінг з чужої мережі ставить паузу одразу
            continue
        keep_dead = setting_int("battery_keep_minutes", conn) * 60
        if keep_dead and battery_dead(conn, s):
            # Телефон розрядився — людина ж нікуди не ділась: зміна рахується далі до кінця робочого часу
            # (але не довше battery_keep_minutes від останнього зв'язку), потім закривається сама
            if not s["power_lost_at"]:
                changed += 1
                conn.execute("update shifts set power_lost_at = ? where id = ?", (s["last_seen_at"], s["id"]))
                log_clock(conn, s["user_id"], s["id"], "battery_dead", s["last_seen_ip"], s["location_id"], True, None,
                          {"заряд": f"{s['battery']}%"})
                notify_staff(conn, "Телефон розрядився",
                             f"{s['full_name']}: телефон вимкнувся о {datetime.fromtimestamp(s['last_seen_at']):%H:%M} "
                             f"(заряд {s['battery']}%). Зміна рахується далі до кінця робочого часу")
            w = work_window(conn, s["user_id"], s["started_at"])
            until = s["last_seen_at"] + keep_dead
            if w:
                until = min(until, max(w[1], s["last_seen_at"]))
            if t < until:
                continue
            changed += 1
            close_shift(conn, s["id"], until, "auto_close")
            log_clock(conn, s["user_id"], s["id"], "auto_close", s["last_seen_ip"], s["location_id"], True, None,
                      {"ended_at": until, "battery_dead": True})
            notify(conn, s["user_id"], "Зміну закрито автоматично",
                   f"Телефон розрядився о {datetime.fromtimestamp(s['last_seen_at']):%H:%M}; кінець зміни — {datetime.fromtimestamp(until):%H:%M}")
            continue
        w = work_window(conn, s["user_id"], s["started_at"]) if keep else None
        if w:
            # «Зміна рахується без зв'язку»: не ставимо на паузу, після кінця робочого часу закриваємо кінцем робочого часу
            if t < max(w[1], s["last_seen_at"]) + after_end:
                continue
            changed += 1
            end = max(w[1], s["last_seen_at"])
            close_shift(conn, s["id"], end, "auto_close")
            log_clock(conn, s["user_id"], s["id"], "auto_close", s["last_seen_ip"], s["location_id"], True, None,
                      {"ended_at": end, "offline_keeps_counting": True})
            notify(conn, s["user_id"], "Зміну закрито автоматично", f"Кінець о {datetime.fromtimestamp(end):%H:%M}")
            continue
        if presence_hold(conn, s, t, grace):
            continue  # інша справжня ознака людини (запит сторінки, живий роутер за NAT, відповідь на push) — 17.22
        changed += 1
        if action == "close":
            close_shift(conn, s["id"], s["last_seen_at"], "wifi_lost")
            notify(conn, s["user_id"], "Зміну закрито", "Телефон відключився від робочого Wi-Fi")
            notify_staff(conn, "Зміну закрито: втрата Wi-Fi", s["full_name"])
        else:
            # 'nat': телефон за NAT, пільговий час nat_grace вичерпано — пауза все одно з останнього пінгу, а закриття
            # зміни рахується від кінця пільгового часу (інакше 45 хв тиші одразу закрили б зміну) — 17.22
            nat_grace = setting_int("nat_grace_minutes", conn) * 60
            held = nat_grace and t - s["last_seen_at"] >= nat_grace and nat_mac(conn, s)
            start_wifi_pause(conn, s, s["last_seen_at"], "nat" if held else "silence", s["last_seen_ip"], log=False)
        log_clock(conn, s["user_id"], s["id"], "wifi_lost", s["last_seen_ip"], s["location_id"], False, None,
                  {"action": action})
    for b in conn.execute("select b.id, s.user_id, u.full_name from breaks b join shifts s on s.id = b.shift_id"
                          " join users u on u.id = s.user_id where b.kind = 'wifi_loss' and b.ended_at is null and b.notified = 0"
                          " and s.status = 'paused' and b.started_at <= ?", (t - WIFI_NOTIFY_AFTER,)).fetchall():
        conn.execute("update breaks set notified = 1 where id = ?", (b["id"],))
        notify(conn, b["user_id"], "Зміну поставлено на паузу", "Поверніться в робочий Wi-Fi, щоб продовжити")
        notify_staff(conn, "Втрата Wi-Fi", f"{b['full_name']}: зміна на паузі")
    forgive = setting_int("silence_forgive_minutes", conn) * 60
    for b in conn.execute("select b.id, b.shift_id, b.started_at, b.reason, s.user_id, s.started_at as shift_start, s.last_seen_ip,"
                          " s.location_id, s.device, s.bg_ok from breaks b join shifts s on s.id = b.shift_id"
                          " where b.kind = 'wifi_loss' and b.ended_at is null and s.status = 'paused' and b.started_at < ?"
                          " and s.confirmed_until is null",
                          (t - min(pause_limit, after_end),)).fetchall():
        ended, deadline = pause_deadline(conn, b, b["user_id"], b["shift_start"], outage_end, pause_limit, after_end, forgive)
        if t < deadline:
            continue
        changed += 1
        conn.execute("delete from breaks where id = ?", (b["id"],))
        # Закривається часом, коли телефон востаннє був у робочому Wi-Fi: час очікування не оплачується
        close_shift(conn, b["shift_id"], b["started_at"], "auto_close" if ended else "wifi_lost")
        if ended:
            log_clock(conn, b["user_id"], b["shift_id"], "auto_close", b["last_seen_ip"], b["location_id"], True, None,
                      {"ended_at": b["started_at"]})
            notify(conn, b["user_id"], "Зміну закрито автоматично", f"Кінець о {datetime.fromtimestamp(b['started_at']):%H:%M}, коли телефон вийшов з робочого Wi-Fi")
        else:
            notify(conn, b["user_id"], "Зміну закрито", "Довго не було зв'язку з робочим Wi-Fi")
    # Збір дей-оффів закінчився (17.17): керівникам — хто не обрав (їм день ставить керівник чи «Розставити автоматично»)
    until = int(meta_get(conn, "dayoff_open_until", 0) or 0)
    if until and until <= t and not int(meta_get(conn, "dayoff_campaign_notified", 0) or 0):
        meta_set(conn, "dayoff_campaign_notified", 1)
        missing = dayoff_missing(conn, dayoff_campaign_month(conn))
        if missing:
            notify_staff(conn, "Збір дей-оффів закінчився", "Не обрали: " + ", ".join(m["full_name"] for m in missing)
                         + ". Поставте день самі чи «Розставити автоматично» — «Дей-оффи й обміни»", DAYOFF_ROLES)
    max_len = setting_int("max_shift_hours", conn) * 3600
    for s in conn.execute("select * from shifts where status != 'closed' and started_at < ? and confirmed_until is null",
                          (t - max_len,)).fetchall():
        changed += 1
        close_shift(conn, s["id"], s["last_seen_at"], "auto_max_length")
        notify(conn, s["user_id"], "Зміну закрито автоматично", "Подайте запит на редагування, якщо час неправильний")
    conn.commit()
    return changed


def backup_mirror_dir():
    """Друга папка для копій (Google Диск, флешка). Задається в «Правилах» або змінною CREWHUB_BACKUP_MIRROR."""
    if os.environ.get("CREWHUB_BACKUP_MIRROR"):
        return os.environ["CREWHUB_BACKUP_MIRROR"]
    try:
        conn = connect()
        try:
            return meta_get(conn, "backup_mirror") or None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _prune(folder, keep=None):
    files = sorted(f for f in os.listdir(folder) if f.startswith("crewhub_") and f.endswith((".zip", ".db")))
    for old in files[:-(keep or BACKUP_KEEP)]:
        try:
            os.remove(os.path.join(folder, old))
        except OSError:
            pass


def backup_db(dest=None, manual=False):
    """Повна копія: база (цілісний знімок, працює і під час запису) + усі особові папки, одним zip
    у backups/crewhub_РРРР-ММ-ДД_ГГХХ.zip. Копія дублюється в другу папку (Google Диск), якщо вона задана.
    manual — копія на вимогу адміна: окрема папка backups/manual, своя черга, без другої копії."""
    folder = MANUAL_BACKUP_DIR if manual else BACKUP_DIR
    os.makedirs(folder, exist_ok=True)
    dest = dest or os.path.join(folder, f"crewhub_{datetime.now():%Y-%m-%d_%H%M%S}.zip")
    snap = dest + ".db.tmp"
    src = connect()
    out = sqlite3.connect(snap)
    try:
        src.backup(out)
    finally:
        out.close()
        src.close()
    try:
        with zipfile.ZipFile(dest + ".tmp", "w", zipfile.ZIP_DEFLATED) as z:
            z.write(snap, "crewhub.db")
            if os.path.isdir(PEOPLE_DIR):
                for root, _dirs, files in os.walk(PEOPLE_DIR):
                    for f in files:
                        if not f.endswith(".tmp"):
                            full = os.path.join(root, f)
                            z.write(full, os.path.join("people", os.path.relpath(full, PEOPLE_DIR)))
        os.replace(dest + ".tmp", dest)
    finally:
        if os.path.exists(snap):
            os.remove(snap)
    _prune(os.path.dirname(dest), MANUAL_KEEP if manual else BACKUP_KEEP)
    if manual:
        return dest
    mirror = backup_mirror_dir()
    if mirror:
        try:
            import shutil
            os.makedirs(mirror, exist_ok=True)
            shutil.copyfile(dest, os.path.join(mirror, os.path.basename(dest)))
            _prune(mirror)
            RECOVERED["mirror_error"] = None
        except OSError as e:
            RECOVERED["mirror_error"] = str(e)  # показується в «Правилах»; локальна копія все одно є
    return dest


def maintenance():
    """Раз на добу: чистимо старі журнали, оновлюємо статистику індексів, стискаємо WAL-файл."""
    with _lock:
        conn = connect()
        try:
            conn.execute("delete from conn_log where created_at < ?", (now() - LOG_KEEP_DAYS * 86400,))
            conn.execute("delete from notifications where is_read = 1 and created_at < ?", (now() - 60 * 86400,))
            conn.commit()
            try:
                conn.execute("pragma optimize")
                conn.execute("pragma wal_checkpoint(truncate)")
            except sqlite3.OperationalError as e:
                # Саме в цю мить особові папки записали свою зміну (SQLITE_BUSY без очікування): оптимізація
                # не обов'язкова, зробимо наступного разу. Це не аварія — не червоний банер для адміна.
                log.info("Обслуговування бази відкладено: %s", e)
        finally:
            conn.close()


def check_db():
    """Перевірка бази перед запуском. Пошкоджену відкладає вбік і відновлює з останньої копії.
    Повертає None, якщо все добре, або текст, що сталося."""
    if not os.path.exists(DB_PATH):
        return None
    try:
        conn = sqlite3.connect(DB_PATH)
        ok = conn.execute("pragma quick_check").fetchone()[0] == "ok"
        conn.close()
    except sqlite3.DatabaseError:
        ok = False
    if ok:
        return None
    broken = f"{DB_PATH}.broken-{datetime.now():%Y%m%d_%H%M%S}"
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(DB_PATH + suffix):
            os.replace(DB_PATH + suffix, broken + suffix)
    RECOVERED["from_backup"] = True  # людей і їхні зміни profiles.py візьме з особових папок — вони свіжіші за копію
    import shutil
    tmp = DB_PATH + ".restore"
    skipped = []
    for copy in list_backups():  # від найсвіжішої; пошкоджену копію пропускаємо і пробуємо старшу
        path = os.path.join(BACKUP_DIR, copy["name"])
        try:
            if path.endswith(".zip"):
                with zipfile.ZipFile(path) as z, z.open("crewhub.db") as src, open(tmp, "wb") as out:
                    shutil.copyfileobj(src, out)
            else:
                shutil.copyfile(path, tmp)
            if _db_ok(tmp):
                os.replace(tmp, DB_PATH)
                RECOVERED["backup_at"] = copy["mtime"]  # папки, записані раніше за копію, застарілі
                note = f" (пошкоджені копії пропущено: {', '.join(skipped)})" if skipped else ""
                return (f"База була пошкоджена (збережена як {broken}). Налаштування відновлено з копії {copy['name']}{note}, "
                        "люди — з їхніх папок.")
        except (OSError, KeyError, zipfile.BadZipFile, sqlite3.DatabaseError):
            pass
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        skipped.append(copy["name"])
    return f"База пошкоджена і відкладена в {broken}. Справних копій немає: створено нову базу, люди відновлюються з папок."


def _db_ok(path):
    try:
        conn = sqlite3.connect(path)
        try:
            return conn.execute("pragma quick_check").fetchone()[0] == "ok"
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        return False


def migrate_legacy_data():
    """Версії до 17 тримали базу, особові папки й копії поруч з кодом (test_app/). Один раз переносимо їх
    у папку даних, інакше нова версія стартувала б з порожньою базою. Стара база лишається поруч
    перейменованою (страховка). Повертає текст для консолі або None, якщо переносити нічого; RuntimeError —
    стару базу не вдалося скопіювати цілою (тоді вона лишається на місці, а сервер стартує з новою)."""
    os.makedirs(DATA_DIR, exist_ok=True)
    if "CREWHUB_DB" in os.environ or os.path.exists(DB_PATH) or not os.path.exists(LEGACY_DB):
        return None
    import shutil
    moving = DB_PATH + ".moving"
    src = sqlite3.connect(LEGACY_DB)
    try:
        src.execute("pragma wal_checkpoint(truncate)")  # усе з журналу WAL — у сам файл бази
        dst = sqlite3.connect(moving)
        src.backup(dst)  # цілісна копія навіть з відкритим записом
        dst.close()
    finally:
        src.close()
    if not _db_ok(moving):
        os.remove(moving)
        raise RuntimeError(f"копія старої бази {LEGACY_DB} не пройшла перевірку, вона лишилась на місці")
    os.replace(moving, DB_PATH)
    os.replace(LEGACY_DB, f"{LEGACY_DB}.перенесено-{date.today():%Y-%m-%d}")
    for suffix in ("-wal", "-shm"):
        if os.path.exists(LEGACY_DB + suffix):
            os.remove(LEGACY_DB + suffix)
    for name in ("people", "backups", "server_id.txt"):
        old, new = os.path.join(BASE_DIR, name), os.path.join(DATA_DIR, name)
        if not os.path.exists(old) or os.path.normcase(old) == os.path.normcase(new):
            continue
        if not os.path.exists(new):
            shutil.move(old, new)
        elif os.path.isdir(old):  # частина вже є в новому місці — доносимо те, чого там немає
            for child in os.listdir(old):
                if not os.path.exists(os.path.join(new, child)):
                    shutil.move(os.path.join(old, child), os.path.join(new, child))
    try:
        with open(os.path.join(BASE_DIR, "ДЕ_ДАНІ.txt"), "w", encoding="utf-8") as f:
            f.write(f"Дані CrewHub (база, особові папки, копії, settings.ini) тепер лежать окремо від програми:\n{DATA_DIR}\n")
    except OSError:
        pass
    return f"Дані перенесено з папки програми в {DATA_DIR}"


def list_backups(manual=False):
    """Щоденні копії (від найсвіжішої); manual=True — копії «Завантажити зараз» (окрема папка backups/manual)."""
    folder = MANUAL_BACKUP_DIR if manual else BACKUP_DIR
    if not os.path.isdir(folder):
        return []
    out = []
    for f in sorted(os.listdir(folder), reverse=True):
        if f.startswith("crewhub_") and f.endswith((".zip", ".db")):
            st = os.stat(os.path.join(folder, f))
            out.append({"name": f, "size": f"{st.st_size / 1048576:.1f} МБ" if st.st_size > 1048576 else f"{st.st_size // 1024} КБ",
                        "mtime": int(st.st_mtime), "manual": manual})
    return out


# Фонові потоки звітують про себе: коли востаннє все пройшло добре і яка була помилка.
# /health і банер в адмінці показують, якщо котрийсь замовк чи падає (раніше помилка лише друкувалась у консоль).
WORKERS = {}
WORKER_NAMES = {"sweep": "Контроль Wi-Fi", "backup": "Автобекап", "people": "Особові папки", "config": "Файл settings.ini",
                "lan": "Пристрої в мережі", "presence": "Телефони в Wi-Fi", "telegram": "Telegram-бот", "tls": "Шифрування (HTTPS)",
                "sync": "Синхронізація офісів"}
import sync as _sync_mod  # noqa: E402
SYNC = _sync_mod.Sync(sys.modules[__name__])


def config_changed(conn):
    """Правила, точки чи Wi-Fi змінились в адмінці — одразу переписуємо settings.ini (див. settings_file.py).
    Помилка запису файлу не має зламати збереження: база вже має нові значення, фон повторить запис."""
    try:
        import settings_file
        settings_file.sync(conn)
    except Exception:  # noqa: BLE001
        log.exception("settings.ini не записано")


def run_worker(name, every, step):
    """Запускає step() кожні every секунд у фоновому потоці, який ніколи не падає. Повертає подію зупинки."""
    state = WORKERS[name] = {"every": every, "started": time.time(), "ok_at": 0.0, "error": None}
    stop = threading.Event()

    def loop():
        while not stop.is_set():
            try:
                step()
                state.update(ok_at=time.time(), error=None)
            except Exception as e:  # noqa: BLE001 — фоновий потік не має падати
                state["error"] = f"{type(e).__name__}: {e}"
                log.exception("Фоновий потік «%s» впав", WORKER_NAMES.get(name, name))
            stop.wait(every)
    threading.Thread(target=loop, daemon=True, name=f"crewhub-{name}").start()
    return stop


def workers_problem():
    """Що не так з фоновими потоками (текст для адміна) або None."""
    t = time.time()
    out = []
    for name, w in WORKERS.items():
        title = WORKER_NAMES.get(name, name)
        if w["error"]:
            out.append(f"{title}: {w['error']}")
        elif t - max(w["ok_at"], w["started"]) > max(w["every"] * 4, 180):
            out.append(f"{title}: не працює вже {int(t - max(w['ok_at'], w['started'])) // 60} хв")
    return "; ".join(out) or None


def backup_step():
    today = f"crewhub_{date.today():%Y-%m-%d}"
    if not any(b["name"].startswith(today) for b in list_backups()):
        with _people_lock:
            backup_db()
        maintenance()


# Присутність без пінгу. Браузер на телефоні з вимкненим екраном засинає і не пінгує (так роблять усі браузери,
# і PWA теж — сайт не може працювати у фоні). Але телефон лишається в Wi-Fi і відповідає на ARP. Тож сервер сам
# перевіряє MAC телефона зміни в мережі точки: відповів — це те саме, що пінг з точки.
PRESENCE_EVERY = 30   # с між перевірками
PRESENCE_SWEEP_EVERY = 90  # с: не частіше стукаємо в УСЮ мережу точки, якщо телефона немає на відомих адресах
PRESENCE_SWEEP_MAX = 1024  # адрес за раз (мережа /22 і менша)
_presence_sweep = {"at": 0.0}
_soft_checked = {}  # м'який облік: {id зміни: номер вікна, у якому її вже перевірили}
_soft_missed = set()  # м'який облік: зміни, чий телефон на випадковій перевірці не знайшовся — їх перевіряємо щопівхвилини


def soft_grace(soft):
    """Скільки тиші допускає м'який облік з перевіркою раз на soft секунд. Дві випадкові перевірки сусідніх вікон
    бувають до 2·soft одна від одної, а людина могла вийти одразу після вдалої — тож 3·soft + хвилина (стук і фонова
    перевірка): відлучка до soft хвилин ніколи не стає паузою, а повернення після промаху ловиться за пів хвилини."""
    return 3 * soft + 60


def soft_due(shift_id, t, soft):
    """Чи настав випадковий момент перевірки цієї зміни в поточному вікні soft секунд (і чи її ще не перевіряли в ньому).
    Момент «випадковий», але відтворюваний: хеш (зміна, вікно) — людина не вгадає його, а тест — так."""
    if len(_soft_checked) > 10000:  # старі зміни давно закриті — не тримаємо їх у пам'яті вічно
        _soft_checked.clear()
    w = t // soft
    moment = w * soft + int(hashlib.sha256(f"{shift_id}:{w}".encode()).hexdigest()[:8], 16) % soft
    if shift_id in _soft_missed:
        return True  # минулого разу телефона не було — перевіряємо щопівхвилини, поки не знайдеться
    if t < moment or _soft_checked.get(shift_id) == w:
        return False
    _soft_checked[shift_id] = w
    return True
PRESENCE_SILENT = 40  # с без пінгу, після яких зміну перевіряємо в мережі
# Хто не відповів одразу, того питаємо ще двічі (с очікування): сонний iPhone відповідає не з першого разу. Система
# питає застарілий запис тричі за ~3 с, і якщо Wi-Fi телефона саме дрімав — запис «не відповів»; повторний стук
# починає нове питання (широкомовне — його телефон чує навіть уві сні)
PRESENCE_RETRY = (2, 4)
MAC_PENDING_TTL = 180  # с: стільки чекаємо підтвердження MAC після запиту з телефона
BLIND_MAX_AGE = 600  # с: зміні без MAC шукаємо його за адресою, з якої телефон озивався не раніше
END_CHECK_GAP = 120  # с між перевірками телефона після кінця зміни (end_checks)
NET_DOWN_FAILS = 2  # перевірок поспіль, на які роутер не відповів, — мережа впала
_net = {"gw": None, "fails": 0, "first_fail": None, "down_since": None, "checked": 0.0, "recovered": None}
_end_miss = {}  # id зміни → коли телефона не знайшли на перевірках після кінця зміни (17.17)
MULTI_IP_CONFIRM = 60  # с: стільки один MAC має бути на кількох IP одночасно, щоб стати спільним (підсилювач)
MAC_IPS_KEEP = 1800  # с: стільки пам'ятаємо, на яких IP бачили MAC
_mac_ips = {}  # MAC → {IP: [коли вперше, коли востаннє]} — з підтверджених записів таблиці сусідів (17.15)


def note_mac_ips(table, t=None):
    """Запам'ятовує, на яких IP який MAC (лише підтверджені записи): так видно підсилювач Wi-Fi, що підставляє свій MAC
    за всі телефони за ним, — навіть коли зараз за ним лишився один телефон."""
    t = t or now()
    for ip, mac in table.items():
        span = _mac_ips.setdefault(mac, {}).setdefault(ip, [t, t])
        span[1] = max(span[1], t)
    if len(_mac_ips) > 5000:
        _mac_ips.clear()


def repeater_macs(t=None):
    """MAC, які були на двох IP одночасно довше MULTI_IP_CONFIRM: телефон міняє IP (DHCP) — старий запис живе ще до
    хвилини, а два IP разом довше — це підсилювач Wi-Fi (за ним кілька телефонів)."""
    t = t or now()
    out = set()
    for mac, spans in list(_mac_ips.items()):
        for ip in [ip for ip, (_a, b) in spans.items() if b < t - MAC_IPS_KEEP]:
            spans.pop(ip, None)
        if not spans:
            _mac_ips.pop(mac, None)
            continue
        xs = list(spans.values())
        if any(min(a[1], b[1]) - max(a[0], b[0]) >= MULTI_IP_CONFIRM for i, a in enumerate(xs) for b in xs[i + 1:]):
            out.add(mac)
    return out
_mac_pending = {}  # IP → (хто, код пристрою, коли): запит з цього IP був, а його MAC система ще не підтвердила (17.15)


def want_mac(ip, user_id, key):
    """Запит з телефона пройшов, а таблиця сусідів ще не підтвердила його MAC (запис «застарілий»: iPhone щойно
    прокинувся). Раніше MAC так і лишався невідомим, якщо людина одразу блокувала екран, — і сервер не бачив сонний
    iPhone у мережі. Тепер фонова перевірка за пів хвилини постукає в цей IP і запише MAC цьому пристрою (17.15)."""
    addr = work_ip(ip)
    if not (addr and addr.version == 4 and addr.is_private and user_id and key):
        return
    if len(_mac_pending) > 1000:
        _mac_pending.clear()
    _mac_pending[ip] = (user_id, key, now())


def known_mac(conn, user_id, key):
    """Уже підтверджений MAC цього пристрою людини (з історії чи прив'язки), якщо він не спільний."""
    if not key:
        return None
    for (mac,) in conn.execute("select mac from device_history where user_id = ? and device_key = ? and mac is not null union all"
                               " select mac from devices where user_id = ? and device_key = ? and mac is not null",
                               (user_id, key, user_id, key)):
        if mac not in shared_macs() and not mac_taken(conn, user_id, mac):
            return mac
    return None


def mac_taken(conn, user_id, mac):
    """MAC уже знають як телефон іншої людини (прив'язка, відкрита зміна чи вхід за 3 дні) — не вгадуємо."""
    return bool(conn.execute(
        "select 1 from devices where mac = ? and user_id != ? union all select 1 from shifts where mac = ? and user_id != ?"
        " and status != 'closed' union all select 1 from device_history where mac = ? and user_id != ? and last_at > ? limit 1",
        (mac, user_id, mac, user_id, mac, user_id, now() - 3 * 86400)).fetchone())


def learn_mac(conn, user_id, key, mac, overwrite=False):
    """MAC пристрою, підтверджений фоновою перевіркою: в історію пристрою, прив'язку і відкриту зміну з нього.
    overwrite — пристрій щойно сам робив запит з цього IP: його MAC важливіший за старий (iPhone міг змінити адресу)."""
    if key:
        conn.execute("update device_history set mac = ? where user_id = ? and device_key = ? and mac is not ?", (mac, user_id, key, mac))
        note_device(conn, user_id, key, None, mac)
    conn.execute("update shifts set mac = ? where user_id = ? and status != 'closed' and (device is ? or device is null)"
                 + ("" if overwrite else " and mac is null") + " and mac is not ?", (mac, user_id, key, mac))


def assign_mac(conn, user_id, mac, how, ip=None):
    """Пристрій у мережі (MAC) — телефон цієї людини, хоч вона й не відкривала CrewHub з цим MAC (iPhone змінив «приватну
    адресу Wi-Fi»): адмін вказав у «Пристроях у мережі» або сервер упізнав за назвою в мережі (17.15). MAC переходить на
    її прив'язаний телефон (або останній телефон з історії входів) і відкриту зміну — далі сервер бачить телефон у
    мережі без сайту. Повертає код пристрою або None: людина ще жодного разу не заходила з телефона (коду й відбитка нема)."""
    row = conn.execute("select device_key from devices where user_id = ? order by last_seen_at desc limit 1", (user_id,)).fetchone() \
        or conn.execute("select device_key from device_history where user_id = ? and phone = 1 order by last_at desc limit 1",
                        (user_id,)).fetchone()
    if not row or mac in shared_macs():
        return None
    key = row[0]
    for table in ("devices", "device_history", "remember_tokens"):  # MAC — одного телефона: в інших людей його більше немає
        conn.execute(f"update {table} set mac = null where mac = ? and user_id != ?", (mac, user_id))
    conn.execute("update shifts set mac = null where mac = ? and user_id != ? and status != 'closed'", (mac, user_id))
    old = conn.execute("select mac from device_history where user_id = ? and device_key = ? union all"
                       " select mac from devices where user_id = ? and device_key = ?", (user_id, key, user_id, key)).fetchone()
    learn_mac(conn, user_id, key, mac, overwrite=True)
    conn.execute("update shifts set mac = ? where user_id = ? and status != 'closed'", (mac, user_id))
    conn.execute("update lan_devices set user_id = ?, how = ? where mac = ?", (user_id, how, mac))
    log_clock(conn, user_id, None, "device_recognised", ip, None, True, key,
              {"MAC": mac, "упізнано": how, **({"був MAC": old[0]} if old and old[0] and old[0] != mac else {})})
    return key


def net_gateway():
    """IP роутера, якщо він у мережі якоїсь точки (тоді за ним видно, що мережа впала), інакше None. Сервер в іншій
    підмережі, ніж телефони (чи без шлюзу), — не судимо: як і раніше."""
    import lan
    try:
        gw = lan.gateway() or _net["gw"]  # Wi-Fi сервера відпав разом з роутером — шлюзу в таблиці вже немає
    except Exception:  # noqa: BLE001 — лише підказка
        gw = _net["gw"]
    if not gw:
        return None
    with _lock:
        conn = connect()
        try:
            ok = bool(match_location(conn, gw))
        finally:
            conn.close()
    if ok:
        _net["gw"] = gw
    return gw if ok else None


def note_gateway(up):
    """Результат перевірки роутера. NET_DOWN_FAILS разів поспіль не відповів — мережа впала з першої невдачі (sweep
    тоді нікого не ставить на паузу); відповів знову — мережа повернулась (sweep зарахує цей час, як відключення світла)."""
    t = now()
    _net["checked"] = time.time()
    if up:
        if _net["down_since"]:
            _net["recovered"] = (_net["down_since"], t)
            log.warning("Мережа повернулась: роутер знову відповідає")
        _net.update(fails=0, first_fail=None, down_since=None)
        return
    _net["fails"] += 1
    _net["first_fail"] = _net["first_fail"] or t
    if _net["fails"] >= NET_DOWN_FAILS and not _net["down_since"]:
        _net["down_since"] = _net["first_fail"]
        log.warning("Роутер (%s) не відповідає: мережа впала", _net["gw"])


def network_down():
    """Мережа точки зараз лежить (роутер не відповідає) — за свіжою перевіркою (не старшою за 3 хв)."""
    return bool(_net["down_since"]) and time.time() - _net["checked"] < 180


def end_check_shifts(conn, t):
    """Відкриті зміни, чий робочий час скінчився, з відомим (не спільним) MAC і без власного пінгу за останню хвилину:
    сервер сам перевіряє, чи телефон ще в Wi-Fi (end_checks разів, раз на END_CHECK_GAP), — а не чекає годинами (17.17)."""
    n = setting_int("end_checks", conn)
    if not n:
        return []
    out = []
    for s in conn.execute("select * from shifts where status != 'closed' and mac is not null and last_seen_ip is not null"
                          " and last_seen_at < ? and confirmed_until is null", (t - 60,)).fetchall():
        w = work_window(conn, s["user_id"], s["started_at"])
        if w and t >= w[1] and s["mac"] not in shared_macs():
            out.append({**dict(s), "checks": n, "window_end": w[1]})
    for sid in [k for k in _end_miss if k not in {x["id"] for x in out}]:
        _end_miss.pop(sid, None)
    return out


def end_check_result(conn, x, found):
    """Результат перевірки після кінця зміни: телефон є — лічильник скинуто (людина ще тут, зміна йде); немає —
    промах (не частіше раз на END_CHECK_GAP). x["checks"] промахів поспіль — зміна закрита часом, коли телефон бачили
    востаннє: до нього й оплачено (17.17)."""
    t = now()
    if found:
        _end_miss.pop(x["id"], None)
        return
    misses = _end_miss.setdefault(x["id"], [])
    if misses and t - misses[-1] < END_CHECK_GAP:
        return
    misses.append(t)
    if len(misses) < x["checks"]:
        return
    s = conn.execute("select * from shifts where id = ?", (x["id"],)).fetchone()
    _end_miss.pop(x["id"], None)
    if not s or s["status"] == "closed" or s["last_seen_at"] > x["last_seen_at"]:
        return  # тим часом зміну закрили або телефон озвався сам
    end = s["last_seen_at"]
    conn.execute("delete from breaks where shift_id = ? and kind = 'wifi_loss' and ended_at is null and started_at >= ?", (s["id"], end))
    close_shift(conn, s["id"], end, "auto_close")
    hm = f"{datetime.fromtimestamp(end):%H:%M}"
    log_clock(conn, s["user_id"], s["id"], "auto_close", s["last_seen_ip"], s["location_id"], True, None,
              {"ended_at": end, "перевірок після кінця зміни": x["checks"]})
    notify(conn, s["user_id"], "Зміну закрито", f"Кінець о {hm}: після кінця зміни телефона немає в робочому Wi-Fi")


def mark_repeaters(conn):
    """Підсилювачі Wi-Fi (repeater_macs) — спільні MAC: за ними сервер не тримає нічию зміну."""
    for mac in repeater_macs() - shared_macs():
        ids = [r[0] for r in conn.execute("select distinct user_id from shifts where mac = ? and status != 'closed' union"
                                          " select user_id from device_history where mac = ?", (mac, mac))]
        mark_shared(conn, mac, "один MAC на кількох IP (підсилювач Wi-Fi)", ids or [0])


def presence_step():
    import lan
    with _lock:
        conn = connect()
        try:
            if setting("lan_presence", conn) != "1":
                return
            # Один MAC у відкритих змінах кількох людей — це не телефон, а другий роутер чи підсилювач (він відповідає
            # завжди): за ним сервер вважав би на місці всіх, хто вже пішов. Позначаємо спільним і не беремо (17.15)
            for mac, ids in conn.execute("select mac, group_concat(distinct user_id) from shifts where status != 'closed'"
                                         " and mac is not null group by mac having count(distinct user_id) > 1").fetchall():
                if mac not in shared_macs():
                    mark_shared(conn, mac, "на зміні кілька людей з одним MAC", [int(x) for x in ids.split(",")])
            mark_repeaters(conn)
            # Відкрита зміна лише одна, але за її MAC за годину заходили й інші люди з інших пристроїв — це роутер/NAT:
            # він «на місці» завжди і тримав би зміну людині, яка вже пішла (17.20)
            for mac, uid in conn.execute("select mac, user_id from shifts where status != 'closed' and mac is not null").fetchall():
                if mac not in shared_macs() and router_mac(conn, mac, history_only=True):
                    mark_shared(conn, mac, "різні люди з різних пристроїв за одним MAC (роутер чи NAT)", [uid])
            conn.commit()
            # Відкриті зміни, що мовчать: активні або на паузі через Wi-Fi. Паузу зміни з застосунку не чіпаємо —
            # застосунок сам знає, коли телефон вийшов з мережі, і поверне зміну точніше.
            cands = [dict(s) for s in conn.execute(
                "select s.* from shifts s where s.status != 'closed' and s.mac is not null and s.last_seen_ip is not null"
                " and s.last_seen_at < ? and (s.status = 'active' or exists (select 1 from breaks b where b.shift_id = s.id"
                " and b.ended_at is null and b.kind = 'wifi_loss'))", (now() - PRESENCE_SILENT,))
                if not (s["status"] == "paused" and sleepy_shift(s)) and s["mac"] not in shared_macs()]
            starters = [st for st in presence_starters(conn, now()) if st["mac"] not in shared_macs()]
            # Телефони за другим роутером/NAT (17.22): самі телефони не видно, але стукаємо в роутер — чи живий він
            # (ознака для presence_hold, лише разом із запитами з пристрою зміни)
            nat_ips = {s["last_seen_ip"] for s in conn.execute(
                "select * from shifts where status = 'active' and last_seen_ip is not null and last_seen_at < ? and confirmed_until is null",
                (now() - PRESENCE_SILENT,)) if nat_mac(conn, s)}
            soft = setting_int("soft_check_minutes", conn) * 60
            if soft:
                # М'який облік: активну зміну, що мовчить, перевіряємо не щопівхвилини, а раз на soft у випадковий момент.
                # Зміну на паузі — як і раніше, щопівхвилини: людина повернулась — зміна йде далі одразу
                cands = [c for c in cands if c["status"] != "active" or soft_due(c["id"], now(), soft)]
            # MAC, яких бракує (17.15): запити, чий MAC ще не підтверджено, і відкриті зміни без MAC (його не встигли
            # підтвердити або стерла кнопка «Перезаписати IP і MAC») — з адреси, з якої телефон щойно озивався,
            # і не раніше відновлення світла (тоді роутер міг роздати IP наново)
            t = now()
            for ip in [ip for ip, v in _mac_pending.items() if t - v[2] > MAC_PENDING_TTL]:
                _mac_pending.pop(ip, None)
            pending = dict(_mac_pending)
            blind = [dict(s) for s in conn.execute(
                "select * from shifts where status != 'closed' and mac is null and last_seen_ip is not null and last_seen_at >= ?",
                (max(t - BLIND_MAX_AGE, int(meta_get(conn, "outage_end", 0))),))
                if ip_in_location(conn, s["last_seen_ip"], s["location_id"])]
            ends = end_check_shifts(conn, t)
        finally:
            conn.close()
    # Роутер (шлюз за замовчуванням) у мережі точки: не відповідає — впала мережа, а не пішли люди (17.17)
    gw = net_gateway()
    if not cands and not starters and not pending and not blind and not ends and not nat_ips and not (gw and _net["down_since"]):
        return
    want = {}  # IP → MAC, які там шукаємо
    if gw:
        want[gw] = set()
    for ip in nat_ips:
        want.setdefault(ip, set())
    for x in cands:
        want.setdefault(x["last_seen_ip"], set()).add(x["mac"])
    for st in starters:
        for ip in st["ips"]:
            want.setdefault(ip, set()).add(st["mac"])
    for ip in [*pending, *(b["last_seen_ip"] for b in blind)]:
        want.setdefault(ip, set())
    for x in ends:
        want.setdefault(x["last_seen_ip"], set()).add(x["mac"])
    ips = set(want)
    seen = lan.present(sorted(ips))  # кілька секунд — поза _lock
    where = {}
    for ip, mac in seen.items():
        where.setdefault(mac, ip)
    # Роутер видав телефону новий IP (DHCP: старий учора зайняв хтось інший) — на старій адресі його немає, а
    # загальний пошук пристроїв (lan_scan) ходить раз на 5 хв або вимкнений. Тоді самі стукаємо в усю мережу точки
    # і шукаємо телефон за MAC на будь-якій адресі. Не частіше раз на PRESENCE_SWEEP_EVERY.
    if any(x["mac"] not in where for x in (*starters, *cands)) and time.time() - _presence_sweep["at"] >= PRESENCE_SWEEP_EVERY:
        _presence_sweep["at"] = time.time()
        with _lock:
            conn = connect()
            try:
                rest = [ip for ip in work_subnet_ips(conn) if ip not in ips]
            finally:
                conn.close()
        if rest:
            for ip, mac in lan.present(rest).items():
                seen.setdefault(ip, mac)
                where.setdefault(mac, ip)
    # Хто не відповів, — ще раз (сонний iPhone): адреси, де нікого немає і чиїх телефонів не знайшли деінде (17.15)
    late = [ip for ip in sorted(ips) if ip not in seen and not (want[ip] and want[ip] <= where.keys())]
    for wait in PRESENCE_RETRY:
        if not late:
            break
        for ip, mac in lan.present(late, wait=wait).items():
            seen.setdefault(ip, mac)
            where.setdefault(mac, ip)
        late = [ip for ip in late if ip not in seen]
    # Один MAC зараз на кількох IP — підсилювач Wi-Fi підставляє свій MAC за всі телефони за ним: за таким MAC «на місці»
    # будь-хто з них, тож присутність за ним не рахуємо. Тримається довше хвилини — MAC спільний (на мить так буває, коли
    # телефон щойно отримав новий IP, а старий запис ще не застарів) (17.15)
    if gw:
        note_gateway(gw in seen)
    for ip in nat_ips:
        if ip in seen:
            _router_seen[ip] = (seen[ip], now())
    note_mac_ips(seen)
    ips_of = {}
    for ip, mac in seen.items():
        ips_of.setdefault(mac, set()).add(ip)
    multi = {mac for mac, xs in ips_of.items() if len(xs) > 1} | repeater_macs()
    where = {mac: ip for mac, ip in where.items() if mac not in multi}
    if soft:  # м'який облік: чий телефон не знайшовся — далі щопівхвилини, знайшовся — знову раз на вікно
        for c in cands:
            if c["status"] == "active":
                (_soft_missed.discard if c["mac"] in where else _soft_missed.add)(c["id"])
    with _lock:
        conn = connect()
        try:
            mark_repeaters(conn)
            shared = shared_macs() | multi
            for ip, (uid, key, _t) in pending.items():  # пристрій щойно робив запит з цього IP — це його MAC
                mac = seen.get(ip)
                cur = _mac_pending.get(ip)
                if not mac or mac in shared or (cur and cur[:2] != (uid, key)):
                    continue  # не відповів, роутер чи підсилювач, або з цього IP тим часом прийшов інший пристрій
                v = _visits.get(ip)
                if v and v.get("uid") not in (None, uid):
                    continue  # з цього IP уже заходить інша людина — не вгадуємо
                _mac_pending.pop(ip, None)
                learn_mac(conn, uid, key, mac, overwrite=True)
            for b in blind:  # зміна без MAC: телефон зміни нещодавно озивався з цього IP
                mac = seen.get(b["last_seen_ip"])
                if mac and mac not in shared and not mac_taken(conn, b["user_id"], mac):
                    learn_mac(conn, b["user_id"], b["device"], mac)
            for st in starters:  # телефон з'явився в мережі точки в робочий час — зміна починається сама
                ip = where.get(st["mac"])
                user = conn.execute("select * from users where id = ?", (st["user_id"],)).fetchone()
                if not ip or not user or open_shift(conn, user["id"]):
                    continue
                res = try_auto_start(conn, user, match_location(conn, ip), ip, st["device_key"], now())
                if res and res.get("auto_started"):
                    conn.execute("update shifts set mac = ? where user_id = ? and status != 'closed'", (st["mac"], user["id"]))
            for x in ends:  # після кінця зміни: телефона немає end_checks перевірок поспіль — зміну закрито (17.17)
                found = x["mac"] not in shared and (seen.get(x["last_seen_ip"]) == x["mac"] or x["mac"] in where)
                end_check_result(conn, x, found)
            for c in cands:
                if c["mac"] in shared:
                    continue  # підсилювач чи роутер: за ним «на місці» хтось, а не обов'язково ця людина
                ip = c["last_seen_ip"] if seen.get(c["last_seen_ip"]) == c["mac"] else where.get(c["mac"])
                if not ip or not ip_in_location(conn, ip, c["location_id"]):
                    continue
                s = conn.execute("select last_seen_at, status from shifts where id = ?", (c["id"],)).fetchone()
                if not s or s["status"] == "closed" or s["last_seen_at"] > c["last_seen_at"]:
                    continue  # тим часом зміну закрили або телефон пінганув сам
                user = conn.execute("select * from users where id = ?", (c["user_id"],)).fetchone()
                clock_action(conn, user, "heartbeat", ip, None, None, {"via": "lan"})
                conn.execute("update shifts set power_lost_at = null where id = ?", (c["id"],))  # відповів — отже, живий
            conn.commit()
        finally:
            conn.close()


def work_subnet_ips(conn):
    """Усі адреси робочих мереж активних точок (приватні IPv4, не більші за /22) — куди стукати, коли телефон
    отримав новий IP. Не більше PRESENCE_SWEEP_MAX адрес."""
    out = []
    for (cidr,) in conn.execute("select n.cidr from networks n join locations l on l.id = n.location_id where l.is_active = 1"):
        try:
            net = ipaddress.ip_network(cidr.strip(), strict=False)
        except ValueError:
            continue
        if net.version == 4 and net.is_private and 22 <= net.prefixlen <= 30:
            out += [str(h) for h in net.hosts() if str(h) not in out]
    return out[:PRESENCE_SWEEP_MAX]


def presence_starters(conn, t):
    """Хто може почати зміну сам, без застосунку й відкритої сторінки: автостарт увімкнено, людина активна, зміни
    немає, зараз її робочий час і в цьому вікні вона ще не працювала, а MAC її телефона відомий (свій телефон —
    прив'язаний або той, з якого вона заходила першою). Повертає [{user_id, device_key, mac, ips}] — куди стукати."""
    if setting("auto_start", conn) != "1":
        return []
    early = setting_int("auto_early_minutes", conn) * 60
    out, windows = [], {}
    for d in conn.execute(
            # прив'язані телефони (як у версії 17.3) і телефони з історії входів
            "select d.user_id, d.device_key, d.mac, d.fingerprint, d.last_ip, ld.ip as lan_ip, 1 as bound from devices d"
            " join users u on u.id = d.user_id left join lan_devices ld on ld.mac = d.mac"
            " where d.mac is not null and u.status = 'active'"
            " and not exists (select 1 from shifts s where s.user_id = d.user_id and s.status != 'closed')"
            " union all select h.user_id, h.device_key, h.mac, h.fingerprint, h.last_ip, ld.ip, 0 from device_history h"
            " join users u on u.id = h.user_id left join lan_devices ld on ld.mac = h.mac"
            " where h.mac is not null and h.phone = 1 and u.status = 'active'"
            " and not exists (select 1 from shifts s where s.user_id = h.user_id and s.status != 'closed')"
            " order by bound desc"):
        if d["user_id"] not in windows:
            w = work_window(conn, d["user_id"], t)
            done = w and conn.execute("select 1 from shifts where user_id = ? and started_at >= ? and started_at < ?",
                                      (d["user_id"], w[0] - early, w[1])).fetchone()
            windows[d["user_id"]] = w if w and not done else None
        if not windows[d["user_id"]]:
            continue
        if not d["bound"] and device_owner(conn, d["device_key"], d["fingerprint"], d["mac"], other_than=d["user_id"]):
            continue  # телефон колеги, з якого людина колись заходила, зміну їй не починає
        ips = [ip for ip in {d["last_ip"], d["lan_ip"]} if ip]
        if ips:
            out.append({"user_id": d["user_id"], "device_key": d["device_key"], "mac": d["mac"], "ips": ips})
    return out


def start_presence(interval=PRESENCE_EVERY):
    run_worker("presence", interval, presence_step)


def start_sync(interval=30):
    """Синхронізація з офісами (17.23, sync.py): раз на хвилину перевіряє, чи пора; порожній список офісів — нічого не робить.
    Збій зв'язку не валить потік: помилка лежить у SYNC.state (адмінка, /health), зміни чекають у журналі."""
    run_worker("sync", interval, lambda: SYNC.step())


def sweep_step():
    with _lock:
        conn = connect()
        try:
            sweep(conn)
        finally:
            conn.close()


def start_backups(every_hours=24):
    """Копія при запуску і далі раз на добу (перевіряємо щогодини, чи сьогоднішня вже є)."""
    run_worker("backup", 3600, backup_step)


def start_sweeper(interval=15):
    run_worker("sweep", interval, sweep_step)


def live_monitor(conn):
    t = now()
    late = setting_int("late_threshold_minutes", conn) * 60
    rows = []
    for u in conn.execute("select * from users where status not in ('dismissed', 'pending') order by full_name"):
        s = open_shift(conn, u["id"])
        st = shift_stats(conn, s) if s else None
        sched = None
        if not s:
            sched = conn.execute(
                "select sc.*, l.name as location from schedule sc left join locations l on l.id = sc.location_id"
                " where sc.user_id = ? and ? between sc.starts_at - 3600 and sc.ends_at"
                " and not exists (select 1 from shifts x where x.user_id = sc.user_id and x.started_at >= sc.starts_at - 7200)"
                " order by sc.starts_at limit 1", (u["id"], t)).fetchone()
        if st and st["open_break"] and st["open_break"]["kind"] == "wifi_loss":
            state = "wifi_lost"
        elif st and st["status"] == "paused":
            state = "on_break"
        elif st:
            state = "on_site"
        elif absence_on(conn, u["id"], date.today()):
            state = "absent"
        elif u["id"] in _presence and t - _presence[u["id"]]["t"] < 300 and _presence[u["id"]]["loc"]:
            state = "idle_wifi"  # телефон у робочому Wi-Fi, але зміни немає (причина — у рядку)
        elif sched and t > sched["starts_at"] + late:
            state = "late"
        elif sched:
            state = "scheduled"
        else:
            state = "off"
        loc = None
        if st and st["location_id"]:
            loc = conn.execute("select name from locations where id = ?", (st["location_id"],)).fetchone()[0]
        elif sched:
            loc = sched["location"]
        pr = _presence.get(u["id"]) if not st else None
        if pr and t - pr["t"] > 900:
            pr = None
        if state == "idle_wifi":
            loc = pr["loc"]
        rows.append({"user": u, "state": state, "shift": st, "schedule": sched, "location": loc, "presence": pr})
    order = ["wifi_lost", "late", "idle_wifi", "on_break", "on_site", "scheduled", "absent", "off"]
    rows.sort(key=lambda r: order.index(r["state"]))
    return rows


def absence_on(conn, user_id, day, pending=False):
    """Лікарняний, дей-офф чи відпустка людини на цей день (схвалені; з pending=True і ті, що чекають)."""
    statuses = ("approved", "pending") if pending else ("approved",)
    return conn.execute(
        f"select * from requests where user_id = ? and type in {ABSENCE_TYPES} and status in ({','.join('?' * len(statuses))})"
        " and starts_on <= ? and ends_on >= ? order by id desc limit 1",
        (user_id, *statuses, day.isoformat(), day.isoformat())).fetchone()


def absence_dates(f):
    """Початок і кінець відсутності з форми як ISO-рядки, або (None, None), якщо дати неправильні."""
    s = parse_day(f.get("starts_on"))
    e = parse_day(f.get("ends_on")) if f.get("ends_on") else s
    if not s or not e or e < s or (e - s).days >= MAX_ABSENCE_DAYS:
        return None, None
    return s.isoformat(), e.isoformat()


def apply_absence(conn, r):
    """Схвалена відсутність прибирає заплановані зміни людини на ці дні."""
    a, b = parse_day(r["starts_on"]), parse_day(r["ends_on"])
    if not a or not b:
        return
    start, end = day_bounds(a, b)
    conn.execute("delete from schedule where user_id = ? and starts_at >= ? and starts_at < ?", (r["user_id"], start, end))


DAY_SHORT = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"]
MONTHS_NOM = ["Січень", "Лютий", "Березень", "Квітень", "Травень", "Червень", "Липень", "Серпень",
              "Вересень", "Жовтень", "Листопад", "Грудень"]


def hours_by_day(conn, user_id=None, days=7):
    """Години по днях для міні-графіка (останні N днів, зміни рахуються за днем початку)."""
    today = date.today()
    first = today - timedelta(days=days - 1)
    start, end = day_bounds(first, today)
    q, args = "select * from shifts where started_at >= ? and started_at < ?", [start, end]
    if user_id:
        q += " and user_id = ?"
        args.append(user_id)
    raw = conn.execute(q, args).fetchall()
    brk, rules = breaks_by_shift(conn, [s["id"] for s in raw]), pay_rules(conn)
    per_day = {}
    for x in raw:  # усі зміни тижня одним запитом; години — за днем початку
        d = datetime.fromtimestamp(x["started_at"]).date()
        per_day[d] = per_day.get(d, 0) + shift_stats(conn, x, rules=rules, breaks=brk.get(x["id"], []))["worked_seconds"]
    out = []
    for i in range(days - 1, -1, -1):
        d = today - timedelta(days=i)
        out.append({"label": DAY_SHORT[d.weekday()], "date": d.strftime("%d.%m"), "hours": round(per_day.get(d, 0) / 3600, 1),
                    "today": d == today})
    top = max([x["hours"] for x in out] + [1])
    for x in out:
        x["pct"] = round(x["hours"] / top * 100)
    return out


def month_range(month):
    """'2026-10' -> (date(2026,10,1), date(2026,10,31))"""
    d_from = parse_month(month)
    d_to = (d_from.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    return d_from, d_to


def month_nav(d_from):
    prev = (d_from - timedelta(days=1)).strftime("%Y-%m")
    nxt = (d_from + timedelta(days=32)).strftime("%Y-%m")
    return {"month": d_from.strftime("%Y-%m"), "title": f"{MONTHS_NOM[d_from.month - 1]} {d_from.year}", "prev": prev, "next": nxt}


def timesheet(conn, user_id, month):
    d_from, d_to = month_range(month)
    start, end = day_bounds(d_from, d_to)
    raw = conn.execute("select s.*, l.name as location from shifts s left join locations l on l.id = s.location_id"
                       " where s.user_id = ? and s.started_at >= ? and s.started_at < ? order by s.started_at desc",
                       (user_id, start, end)).fetchall()
    brk, rules = breaks_by_shift(conn, [s["id"] for s in raw]), pay_rules(conn)
    shifts = [{**shift_stats(conn, s, rules=rules, breaks=brk.get(s["id"], [])), "device_label": shift_device(conn, s)} for s in raw]
    adj = conn.execute("select * from adjustments where user_id = ? and day between ? and ? order by day desc",
                       (user_id, d_from.isoformat(), d_to.isoformat())).fetchall()
    totals = {"shifts": len(shifts), "seconds": sum(s["worked_seconds"] for s in shifts),
              "earned": round(sum(s["earnings"] for s in shifts), 2), "adjust": round(sum(a["amount"] for a in adj), 2)}
    u = conn.execute("select * from users where id = ?", (user_id,)).fetchone()
    dayoffs = dayoff_pay(conn, u, d_from, d_to) if u else []
    totals["dayoff"] = round(sum(x["amount"] for x in dayoffs), 2)
    totals["total"] = round(totals["earned"] + totals["dayoff"] + totals["adjust"], 2)
    return {"shifts": shifts, "adjustments": adj, "dayoffs": dayoffs, "totals": totals, "nav": month_nav(d_from)}


def default_week_day():
    """У суботу й неділю графік одразу показує наступний робочий тиждень."""
    today = date.today()
    return today + timedelta(days=7 - today.weekday()) if today.weekday() >= 5 and request.args.get("weekend") != "1" else today


PRIVATE_ABSENCES = ("vacation", "sick_leave")  # бачать лише модератори й адміністратор (і сама людина)


MONTH_DAY_LETTER = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"]


def month_grid(conn, first, viewer=None):
    """Сітка на місяць: люди × дні. Клітинка — зміна за графіком (години) або відсутність; щоб швидко розставити дні всій команді."""
    first = first.replace(day=1)
    nxt = (first + timedelta(days=32)).replace(day=1)
    days = [first + timedelta(days=i) for i in range((nxt - first).days)]
    start, end = day_bounds(days[0], days[-1])
    users = conn.execute("select id, full_name, job_title, photo_url from users where status not in ('dismissed', 'pending') order by full_name").fetchall()
    cells = {}
    for sc in conn.execute("select * from schedule where starts_at >= ? and starts_at < ? order by starts_at", (start, end)):
        d = datetime.fromtimestamp(sc["starts_at"])
        e = datetime.fromtimestamp(sc["ends_at"])
        hm = lambda t: str(t.hour) + (f":{t:%M}" if t.minute else "")  # noqa: E731
        cells[(sc["user_id"], d.date().isoformat())] = f"{hm(d)}–{hm(e)}"
    absences = {}
    for r in conn.execute(f"select * from requests where type in {ABSENCE_TYPES} and status in ('approved', 'pending')"
                          " and starts_on <= ? and ends_on >= ? order by status = 'approved'", (days[-1].isoformat(), days[0].isoformat())):
        if viewer and r["user_id"] != viewer["id"] and r["type"] in PRIVATE_ABSENCES:
            continue
        for d in days:
            if r["starts_on"] <= d.isoformat() <= r["ends_on"]:
                absences[(r["user_id"], d.isoformat())] = r
    count = {u["id"]: sum(1 for (uid, _) in cells if uid == u["id"]) for u in users}
    return {"days": [{"date": d, "iso": d.isoformat(), "n": d.day, "label": MONTH_DAY_LETTER[d.weekday()],
                      "weekend": d.weekday() >= 5, "today": d == date.today()} for d in days],
            "users": users, "cells": cells, "absences": absences, "count": count, "month": first.strftime("%Y-%m"),
            "title": f"{MONTHS_NOM[first.month - 1]} {first.year}",
            "prev": (first - timedelta(days=1)).strftime("%Y-%m"), "next": nxt.strftime("%Y-%m")}


def parse_month(value):
    return parse_day(str(value or "")[:7] + "-01") or date.today().replace(day=1)


def shift_days(ts, days):
    """Та сама година за місцевим часом через days днів (а не +N×86400 с, що зсуває на годину при переході на літній час)."""
    return int((datetime.fromtimestamp(ts) + timedelta(days=days)).timestamp())


def default_slot(conn, user_id, day):
    """Зміна за замовчуванням на день: робочі години з налаштувань, нічна переходить через північ."""
    ws, we = hhmm_minutes(setting("work_start", conn), 540), hhmm_minutes(setting("work_end", conn), 1080)
    # Хвилини від півночі додаємо до дати, а не до секунд: у день переходу на літній/зимовий час доба
    # триває 23 чи 25 год, і «північ + 540 хв у секундах» дало б 08:00 чи 10:00 замість 09:00
    base = datetime.combine(day, datetime.min.time())
    start = int((base + timedelta(minutes=ws)).timestamp())
    end = int((base + timedelta(minutes=we + (1440 if we <= ws else 0))).timestamp())
    u = conn.execute("select location_id from users where id = ?", (user_id,)).fetchone()
    loc = (u and u["location_id"]) or (conn.execute("select id from locations where is_active = 1 order by id limit 1").fetchone() or [None])[0]
    return start, end, loc


def week_grid(conn, monday, weekend=False, viewer=None):
    """viewer — працівник без прав модератора: чужі відпустки й лікарняні йому не показуються, дей-оффи бачать усі."""
    days = [monday + timedelta(days=i) for i in range(7 if weekend else 5)]
    start, end = day_bounds(days[0], days[-1])
    users = conn.execute("select id, full_name, job_title, photo_url from users where status not in ('dismissed', 'pending') order by full_name").fetchall()
    cells = {}
    for sc in conn.execute("select sc.*, l.name as location from schedule sc left join locations l on l.id = sc.location_id"
                           " where sc.starts_at >= ? and sc.starts_at < ? order by sc.starts_at", (start, end)):
        d = datetime.fromtimestamp(sc["starts_at"]).date().isoformat()
        cells.setdefault((sc["user_id"], d), []).append(sc)
    absences = {}
    for r in conn.execute(f"select * from requests where type in {ABSENCE_TYPES} and status in ('approved', 'pending')"
                          " and starts_on <= ? and ends_on >= ? order by status = 'approved'",
                          (days[-1].isoformat(), days[0].isoformat())):
        if viewer and r["user_id"] != viewer["id"] and r["type"] in PRIVATE_ABSENCES:
            continue
        for d in days:
            if r["starts_on"] <= d.isoformat() <= r["ends_on"]:
                absences[(r["user_id"], d.isoformat())] = r
    hours = {u["id"]: round(sum((x["ends_at"] - x["starts_at"]) for (uid, _), xs in cells.items() if uid == u["id"] for x in xs) / 3600, 1)
             for u in users}
    return {"days": [{"date": d, "iso": d.isoformat(), "label": DAY_SHORT[d.weekday()], "today": d == date.today(),
                      "weekend": d.weekday() >= 5} for d in days],
            "users": users, "cells": cells, "hours": hours, "absences": absences, "weekend": weekend,
            "prev": (monday - timedelta(days=7)).isoformat(), "next": (monday + timedelta(days=7)).isoformat(),
            "title": f"{days[0]:%d.%m} – {days[-1]:%d.%m.%Y}"}


def next_scheduled(conn, user_id):
    return conn.execute("select sc.*, l.name as location from schedule sc left join locations l on l.id = sc.location_id"
                        " where sc.user_id = ? and sc.ends_at > ? order by sc.starts_at limit 1", (user_id, now())).fetchone()


def person_dir(conn, uid):
    """Особова папка людини (створюється, якщо її ще немає)."""
    import profiles
    return profiles.ensure_folder(conn, uid)


def avatar_file(folder_path):
    for ext in PHOTO_EXT:
        p = os.path.join(folder_path, f"avatar.{ext}")
        if os.path.exists(p):
            return p
    return None


PHOTO_MIME = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif"}
MAX_PHOTO_BYTES = 8 * 1024 * 1024


def set_avatar_blob(conn, uid, data, ext):
    """Зберегти аватарку в базі (єдине джерело правди) і продублювати файлом у папку людини."""
    ext = "jpg" if ext == "jpeg" else ext
    conn.execute("insert into avatars(user_id, data, mime, ext, updated_at) values (?, ?, ?, ?, ?)"
                 " on conflict(user_id) do update set data = excluded.data, mime = excluded.mime, ext = excluded.ext, updated_at = excluded.updated_at",
                 (uid, data, PHOTO_MIME[ext], ext, now()))
    try:
        folder = person_dir(conn, uid)
        for old in (avatar_file(folder),) if avatar_file(folder) else ():
            os.remove(old)
        with open(os.path.join(folder, f"avatar.{ext}"), "wb") as f:
            f.write(data)
    except OSError:
        pass  # копія у папці не критична — база лишається джерелом правди


def save_photo(conn, actor, uid, file):
    ext = (file.filename or "").rsplit(".", 1)[-1].lower()
    if ext not in PHOTO_EXT:
        return "Підтримуються JPG, PNG, WEBP або GIF"
    data = file.read()
    if not data:
        return "Порожній файл"
    if len(data) > MAX_PHOTO_BYTES:
        return "Файл завеликий (до 8 МБ)"
    set_avatar_blob(conn, uid, data, ext)
    url = f"/avatar/{uid}?v={now()}"
    old = conn.execute("select photo_url from users where id = ?", (uid,)).fetchone()
    conn.execute("update users set photo_url = ? where id = ?", (url, uid))
    audit(conn, actor["id"], "UPDATE", "users", uid, uid, {"photo_url": [old[0] if old else None, url]})
    return None


# ---------------------------------------------------------------------------
# Форматування для шаблонів
# ---------------------------------------------------------------------------
MONTHS_GEN = ["січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня", "вересня", "жовтня", "листопада", "грудня"]


def _plural(n, one, few, many):
    if 11 <= n % 100 <= 14:
        return many
    return one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many


def tenure_text(hire_iso, today=None):
    """«В команді з травня 2025 (1 рік 5 міс.)»"""
    h = parse_day(hire_iso)
    if not h:
        return ""
    today = today or date.today()
    months = max((today.year - h.year) * 12 + today.month - h.month - (1 if today.day < h.day else 0), 0)
    y, m = divmod(months, 12)
    parts = ([f"{y} {_plural(y, 'рік', 'роки', 'років')}"] if y else []) + ([f"{m} міс."] if m or not y else [])
    return f"В команді з {MONTHS_GEN[h.month - 1]} {h.year} ({' '.join(parts)})"


@app.template_filter("dt")
def fmt_dt(ts):
    return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M") if ts else "—"


@app.template_filter("tm")
def fmt_tm(ts):
    return datetime.fromtimestamp(ts).strftime("%H:%M") if ts else "…"


@app.template_filter("dtinput")
def fmt_dtinput(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%dT%H:%M") if ts else ""


@app.template_filter("dur")
def fmt_dur(secs):
    secs = int(secs or 0)
    return f"{secs // 3600} год {secs % 3600 // 60:02d} хв"


@app.template_filter("money")
def fmt_money(v):
    return f"{(v or 0):,.2f}".replace(",", " ") + " " + setting("currency")


@app.template_filter("fromjson")
def fmt_fromjson(v):
    return json.loads(v) if v else {}


# Усе, що приходить з форм і запитів, розбираємо тут: сміття чи дата поза розумними межами — None,
# а маршрут показує людині зрозуміле повідомлення замість помилки 500.
DATE_MIN, DATE_MAX = date(2000, 1, 1), date(2100, 12, 31)
MAX_ABSENCE_DAYS = 366


def parse_day(v):
    """'2026-10-24' → date (2000–2100) або None."""
    try:
        d = date.fromisoformat(str(v or "").strip()[:10])
    except ValueError:
        return None
    return d if DATE_MIN <= d <= DATE_MAX else None


def parse_int(v, default=None):
    try:
        x = int(str(v).strip())
    except (TypeError, ValueError):
        return default
    return x if -2**63 <= x < 2**63 else default  # більше SQLite не вміщує


def parse_amount(v, lo=0.0, hi=1_000_000.0):
    """Сума чи ставка: скінченне число в межах або None."""
    x = _number(v)
    return x if x is not None and lo <= x <= hi else None


class SafeCsv:
    """CSV для Excel без «формул з імені»: текст, що починається з = + - @ (ім'я з відкритої реєстрації
    на кшталт =HYPERLINK(...)), отримує апостроф і показується як текст. Числа не чіпаються."""

    def __init__(self, buf):
        self.w = csv.writer(buf, delimiter=";")

    @staticmethod
    def cell(v):
        return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v

    def writerow(self, row):
        self.w.writerow([self.cell(v) for v in row])

    def writerows(self, rows):
        for r in rows:
            self.writerow(r)


def parse_dtinput(v):
    try:
        d = datetime.strptime(str(v or "").strip(), "%Y-%m-%dT%H:%M")
    except ValueError:
        return None
    return int(d.timestamp()) if DATE_MIN <= d.date() <= DATE_MAX else None


def mac_tip():
    """Підказка «щоб сервер бачив телефон у Wi-Fi без сайту — фіксована адреса Wi-Fi для цієї мережі» (17.15). Сайт не
    може сам відкрити налаштування телефона (Apple й Android не дозволяють) — тож інструкція з назвою мережі. iPhone у
    браузері — завжди, поки людина не натисне «Зробив(ла)»; Android у браузері — якщо його адреса вже мінялась; знову —
    коли сервер помітив, що адреса змінилась. Застосунку не треба. None — не показувати."""
    ua = request.headers.get("User-Agent") or ""
    plat = ua_platform(ua)
    if "CrewHubApp" in ua or not plat or plat[0] not in ("ios", "android"):
        return None
    conn = db()
    loc = match_location(conn, client_ip())
    row = loc and conn.execute("select wifi_ssid from locations where id = ?", (loc["id"],)).fetchone()
    ssid = row["wifi_ssid"] if row and row["wifi_ssid"] else None
    if not ssid:  # не в мережі точки (реєструється вдома): якщо точка одна — її Wi-Fi
        rows = conn.execute("select wifi_ssid from locations where is_active = 1 and coalesce(wifi_ssid, '') != ''").fetchall()
        ssid = rows[0][0] if len(rows) == 1 else None
    u = current_user()
    changed = u and conn.execute("select max(created_at) from conn_log where user_id = ? and event = 'mac_changed' and created_at > ?",
                                 (u["id"], now() - 14 * 86400)).fetchone()[0]
    if plat[0] == "android" and not changed:
        return None
    return {"os": plat[0], "ssid": ssid, "changed": changed, "key": f"crewhub_mac_tip:{ssid or ''}:{changed or ''}"}


@app.context_processor
def _globals():
    u = current_user()
    unread = []
    pending = 0
    if u:
        unread = db().execute("select * from notifications where user_id = ? and is_read = 0 order by id desc limit 5",
                              (u["id"],)).fetchall()
        if u["role"] == "teamlead":
            pending = db().execute("select count(*) from requests where status = 'pending' and type = 'day_off'").fetchone()[0]
        elif u["role"] in STAFF_ROLES:
            # Лічильник на «Запитах»: заявки працівників + нові реєстрації, що чекають підтвердження
            pending = db().execute("select (select count(*) from requests where status = 'pending')"
                                   " + (select count(*) from users where status = 'pending')").fetchone()[0]
    return {"me": u, "ROLES": ROLES, "STAFF_ROLES": STAFF_ROLES, "DAYOFF_ROLES": DAYOFF_ROLES, "STATUSES": STATUSES, "REQUEST_TYPES": REQUEST_TYPES,
            "REQUEST_STATUSES": REQUEST_STATUSES, "EVENTS": EVENTS, "tenure_text": tenure_text,
            "company": setting("company_name"), "currency": setting("currency"), "notifications": unread,
            "pending_count": pending, "endpoint": request.endpoint, "now_ts": now(),
            "default_rate": float(setting("default_hourly_rate")),
            "in_app": "CrewHubApp" in (request.headers.get("User-Agent") or ""),
            "apk_ready": os.path.exists(APK_PATH), "demo_accounts": DEMO_ACCOUNTS,
            "system_alert": workers_problem() if u and u["role"] in STAFF_ROLES else None, "mac_tip": mac_tip,
            "tg_verify_on": bool(u) and telegram_on(db()), "https_url": https_probe_url(), "crewhub_version": VERSION,
            "csrf_token": session.get("csrf", "")}


# ---------------------------------------------------------------------------
# Авторизація
# ---------------------------------------------------------------------------
def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    if "user" not in g:
        g.user = db().execute("select * from users where id = ? and status not in ('dismissed', 'pending')", (uid,)).fetchone()
    return g.user


def login_required(staff=False, admin=False):
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            u = current_user()
            if not u:
                if request.path.startswith("/api/"):
                    return jsonify({"ok": False, "error": "Потрібно увійти"}), 401
                return redirect(url_for("login"))
            if staff and u["role"] not in STAFF_ROLES:
                abort(403)
            if admin and u["role"] != "admin":
                abort(403)
            return fn(*a, **kw)
        return wrapper
    return deco


def own_record_blocked(actor, uid):
    """Розділення обов'язків: модератор не змінює власні зміни, ставку, бонуси й не погоджує свої запити —
    це робить адміністратор (або інший модератор щодо нього)."""
    try:
        return actor["role"] != "admin" and int(uid) == actor["id"]
    except (TypeError, ValueError):
        return False


OWN_RECORD_MSG = "Свої зміни, ставку, бонуси й запити погоджує адміністратор"


PHOTO_URL_RE = re.compile(r"/avatar/\d+(\?v=\d+)?")


LOG_WORDS = {"reason": "причина", "not_on_work_network": "не з робочої мережі", "other_device": "інший телефон",
             "status": "статус не дозволяє", "action": "дія", "kind": "вид", "lunch": "обід", "rest": "пауза",
             "since": "з", "away_since": "вийшов о", "back": "повернувся о", "ended_at": "кінець",
             "ended_at_last_seen": "кінець за останнім пінгом", "slept_seconds": "спав, с", "seconds": "секунд",
             "shifts": "змін", "pause": "пауза", "close": "закрито", "silence": "тиша", "nat": "тиша за роутером (NAT)", "left": "вийшов з Wi-Fi",
             "break_end": "завершити перерву", "offline_keeps_counting": "рахувати без зв'язку",
             "from": "з", "to": "до", "outage": "сервер не працював", "battery_dead": "телефон розрядився",
             "other_phone": "телефон іншої людини", "blocked": "не дозволено", "on_duty": "на роботі (підтверджено керівником)"}


@app.template_filter("logdetails")
def log_details(v):
    """Деталі події журналу людською мовою: {"reason": "other_device"} → «причина: інший телефон»."""
    try:
        d = json.loads(v) if v else None
    except (TypeError, ValueError):
        return v or ""
    if not isinstance(d, dict):
        return v or ""
    def word(x):
        if isinstance(x, bool):
            return "так" if x else "ні"
        if isinstance(x, int) and x > 1_000_000_000:
            return fmt_dt(x)
        return LOG_WORDS.get(x, x) if isinstance(x, str) else x
    return " · ".join(f"{LOG_WORDS.get(k, k)}: {word(x)}" for k, x in d.items())


@app.template_filter("photo")
def safe_photo(v):
    """Аватарка лише з нашого /avatar/<id>; будь-що інше в старих базах (чужий сайт, /logout) — без фото."""
    return v if v and PHOTO_URL_RE.fullmatch(v) else None


@app.template_filter("walink")
def wa_link(v):
    """Номер WhatsApp → посилання wa.me (лише цифри). Український 0XX… перетворюємо на 380XX…."""
    digits = re.sub(r"\D", "", v or "")
    if digits.startswith("0"):
        digits = "38" + digits
    return "https://wa.me/" + digits if len(digits) >= 10 else None


@app.template_filter("phone")
def fmt_phone(v):
    return format_phone(v)


def find_login(conn, ident):
    """Вхід за номером телефону; службові логіни (admin, moder) теж працюють."""
    ident = (ident or "").strip()
    phone = normalize_phone(ident) if not ident.isalpha() else None
    if phone:
        u = conn.execute("select * from users where phone = ?", (phone,)).fetchone()
        if u:
            return u
    # Логін-слово (admin) або старий акаунт без номера. Логін у вигляді старого номера людини, якій номер
    # змінили, вже не підходить: цей номер може належати іншому
    u = conn.execute("select * from users where username = ?", (ident,)).fetchone()
    if u and normalize_phone(u["username"]) and u["phone"] and u["phone"] != u["username"]:
        return None
    return u


def free_username(conn, base, except_id=0):
    """Логін base, а якщо він уже чийсь (номер, який раніше був в іншої людини) — base з приміткою."""
    name, n = base, 1
    while conn.execute("select 1 from users where username = ? and id != ?", (name, except_id)).fetchone():
        n += 1
        name = f"{base}#{n}"
    return name


def follow_phone(conn, u, new_phone):
    """Номер — це логін: якщо логін людини був її старим номером, він переходить на новий."""
    if new_phone and u["phone"] and u["username"] == u["phone"] and new_phone != u["phone"]:
        conn.execute("update users set username = ? where id = ?", (free_username(conn, new_phone, u["id"]), u["id"]))


SAFE_METHODS = ("GET", "HEAD", "OPTIONS", "TRACE")
FORM_TYPES = ("application/x-www-form-urlencoded", "multipart/form-data")


@app.before_request
def _csrf_guard():
    """Захист від CSRF. Три рівні:
      1) кука сесії — SameSite=Lax (налаштовано вище), не їде на сторонні сайти;
      2) на кожен небезпечний метод звіряємо Origin/Referer із нашим хостом;
      3) для звичайних HTML-форм ще й перевіряємо токен session['csrf'].
    API застосунку (/api/*, JSON) токен не вимагає: фонова служба телефона не браузер і куку
    чужого сайту не підставить, а свій веб-клієнт шле запити лише зі свого ж Origin."""
    if request.endpoint in ("sync_push", "sync_pull"):
        return  # сервер-до-сервера (17.23): без куки й форм; захищено підписом HMAC, а не CSRF-токеном
    if "csrf" not in session and request.endpoint not in ("hello", "health", "static"):
        session["csrf"] = secrets.token_urlsafe(32)
    if not CSRF_ON or request.method in SAFE_METHODS:
        return
    host = request.host
    origin = request.headers.get("Origin")
    referer = request.headers.get("Referer")
    # Крос-сайтовий POST з браузера завжди несе Origin (а старіші — Referer); нема жодного — це не браузер
    # (застосунок, curl): куку чужого сайту такий клієнт не підставить, тож пропускаємо далі.
    bad = False
    if origin:
        bad = origin == "null" or urlsplit(origin).netloc != host
    elif referer:
        bad = urlsplit(referer).netloc != host
    if bad:
        return _csrf_fail()
    ctype = (request.content_type or "").split(";")[0].strip().lower()
    if not request.path.startswith("/api/") and ctype in FORM_TYPES:
        sent = request.form.get("csrf") or request.headers.get("X-CSRF-Token") or ""
        if not secrets.compare_digest(str(sent), str(session.get("csrf") or "")):
            return _csrf_fail()


def _csrf_fail():
    if request.path.startswith("/api/") or request.headers.get("X-CrewHub-Nav"):
        return jsonify({"ok": False, "error": "Перевірка безпеки не пройдена. Оновіть сторінку."}), 403
    return "Перевірка безпеки не пройдена. Оновіть сторінку і спробуйте ще раз.", 400


# Друга лінія захисту: навіть якщо десь проскочить чужий HTML, сторінка не завантажить скрипт чи картинку
# з іншого сайту, не відправить дані на чужий сервер і не відкриється в чужому iframe (clickjacking)
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                               "img-src 'self' data: blob:; connect-src 'self'; font-src 'self' data:; object-src 'none'; "
                               "base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
}


@app.after_request
def _security_headers(resp):
    for k, v in SECURITY_HEADERS.items():
        resp.headers.setdefault(k, v)
    url = https_probe_url()
    if url and resp.headers.get("Content-Security-Policy"):  # сторінка по http перевіряє, чи відкривається https (17.18)
        resp.headers["Content-Security-Policy"] = resp.headers["Content-Security-Policy"].replace("connect-src 'self'", f"connect-src 'self' {url}")
    return resp


def https_probe_url():
    """Адреса з шифруванням, на яку сторінка, відкрита по звичайному http, сама перейде (якщо вона відкривається з цього
    телефона), — або None: HTTPS не працює, запит уже по https, чи це застосунок (17.18)."""
    if not has_request_context() or request.is_secure or "CrewHubApp" in (request.headers.get("User-Agent") or ""):
        return None
    try:
        import tls
        return tls.https_url()
    except Exception:  # noqa: BLE001
        return None


# Хто з якого IP відкривав CrewHub (User-Agent і акаунт): так «Пристрої в мережі» показують модель телефона
# і чий він. Лише в пам'яті, не більше кількох сотень записів.
_visits = {}
VISITS_MAX = 500


@app.before_request
def _note_visit():
    if request.endpoint == "static":
        return
    ip = client_ip()
    _visits[ip] = {"t": now(), "ua": (request.headers.get("User-Agent") or "")[:400], "uid": session.get("uid")}
    # Будь-який запит з сесії людини — ознака присутності для зміни, що мовчить (17.22): код пристрою — застосунку з
    # User-Agent або браузера, запам'ятований при вході
    m = re.search(r"CrewHubDevice/([\w-]{6,64})", request.headers.get("User-Agent") or "")
    note_activity(session.get("uid"), ip, ("app-" + m.group(1)) if m else session.get("dev"))
    if len(_visits) > VISITS_MAX:
        for k, _v in sorted(_visits.items(), key=lambda kv: kv[1]["t"])[:VISITS_MAX // 5]:
            _visits.pop(k, None)


@app.before_request
def _remember_login():
    # Немає активної сесії, але є cookie «запам'ятати мене» → входимо автоматично (не за IP).
    if session.get("uid") or request.endpoint == "static":
        return
    cookie = request.cookies.get(REMEMBER_COOKIE)
    if not cookie:
        return
    owner = None
    with _lock:
        conn = db()
        uid = remember_user(conn, cookie, client_ip())
        tok = uid and conn.execute("select device, mac, fingerprint from remember_tokens where selector = ?", (cookie.split(":", 1)[0],)).fetchone()
        if tok and device_blocked(conn, tok["device"], client_mac(client_ip(), cached_only=True) or tok["mac"], tok["fingerprint"]):
            uid = None  # заблокований пристрій сам не входить (вхід з паролем покаже, чому)
        if uid:  # токен видали на чужому телефоні — та сама плашка «Ви в чужому акаунті», що й після входу з паролем
            t = conn.execute("select device, fingerprint, mac from remember_tokens where selector = ?", (cookie.split(":", 1)[0],)).fetchone()
            what = t and foreign_device(conn, uid, t["device"], t["fingerprint"], t["mac"])
            owner = what[1]["full_name"] if what and what[0] == "other" else None
        conn.commit()
    if uid:
        session["uid"] = uid
        session.permanent = True
        if tok and (tok["device"] or "").startswith("web-"):
            session["dev"] = tok["device"]  # код пристрою цього браузера: сторінка поверне його, якщо Safari стер сховище сайту
        if tok and tok["fingerprint"]:
            session["fp"] = tok["fingerprint"]  # відбиток: блок за MAC роутера не зачіпає колег (17.20)
        if owner:
            session["foreign_owner"] = owner
        g.pop("user", None)


@app.before_request
def _migrate_session_device():
    """Код браузера, запам'ятований при вході, ще старий короткий — переносимо на новий 128-бітний уже на першій
    сторінці (17.21); base.html запише його в localStorage. Людина лишається в акаунті, зміна триває."""
    dev = session.get("dev")
    if not session.get("uid") or request.endpoint == "static" or not old_web_key(dev):
        return
    with _lock:
        conn = db()
        new = migrate_device(conn, dev)
        conn.commit()
    session["dev"] = new


@app.before_request
def _blocked_guard():
    """Пристрій заблокували, поки людина в акаунті: на наступній же сторінці — вихід і пояснення."""
    if not session.get("uid") or request.endpoint in ("static", "login", "logout", "health", "hello", "service_worker"):
        return
    conn = db()
    if not blocked_rows(conn):
        return
    key = device_key() or session.get("dev")  # застосунок — код у User-Agent, браузер — код, запам'ятований при вході
    mac = client_mac(client_ip(), cached_only=True)
    row = device_blocked(conn, key, mac, session.get("fp"))
    if not row:
        return
    with _lock:
        conn = db()
        blocked_attempt(conn, row, client_ip(), key, mac, "робота в акаунті", session.get("uid"))
        for col, v in (("device", key), ("mac", id_mac(conn, mac))):  # MAC роутера — колег за ним не викидаємо (17.20)
            if v:
                conn.execute(f"delete from remember_tokens where {col} = ?", (v,))
        conn.commit()
    session.clear()
    g.pop("user", None)
    if request.path.startswith("/api/"):
        return clear_remember_cookie(jsonify({"ok": False, "error": "Цей пристрій заблоковано адміністратором"})), 403
    flash("Цей пристрій заблоковано адміністратором")
    return clear_remember_cookie(redirect(url_for("login")))


@app.before_request
def _force_password_change():
    # Після скидання паролю адміном працівник спершу задає свій
    u = current_user() if session.get("uid") else None
    if u and u["must_change_password"] and request.endpoint not in ("password_change", "logout", "static", "service_worker"):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "Спершу змініть тимчасовий пароль"}), 403
        return redirect(url_for("password_change"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        ident = (request.form.get("username") or "").strip()
        u = find_login(db(), ident)
        acct = f"u{u['id']}" if u else (normalize_phone(ident) or ident.lower())[:40]
        ip = client_ip()
        if wait := login_blocked(acct, ip):
            flash(wait_text(wait))
            return render_template("login.html", ip=ip, registration_open=setting("registration_open") == "1"), 429
        key, fp, mac = device_key(request.form.get("device_id")), clean_fp(request.form.get("fp")), client_mac(ip)
        with _lock:
            conn = db()
            if row := device_blocked(conn, key, mac, fp):  # заблокований адміном пристрій не входить ні в який акаунт
                blocked_attempt(conn, row, ip, key, mac, "вхід", u["id"] if u else None)
                conn.commit()
                flash("Цей пристрій заблоковано адміністратором")
                return render_template("login.html", ip=ip, registration_open=setting("registration_open") == "1"), 403
        if not (u and verify_password(u["password_hash"], request.form.get("password", ""))):
            login_failed(acct, ip)
            with _lock:  # у журнал з пристроєм; забагато — «підбір пароля»
                conn = db()
                note_failed_login(conn, u, ident, key, mac, ip)
                conn.commit()
            u = None
        if u:
            _throttle.clear(f"login:{acct}:{ip}")
            if u["status"] == "pending":
                flash("Акаунт ще не підтверджено: заявка чекає на перевірку адміністратора або модератора")
            elif u["status"] == "dismissed":
                flash("Акаунт вимкнено")
            else:
                session.clear()
                session["uid"] = u["id"]
                session["dev"] = key  # код пристрою браузера (він лише у формі): за ним блокування діє на всіх сторінках
                session["fp"] = fp  # і відбиток: за MAC роутера блок не зачіпає колег з іншим відбитком (17.20)
                session.permanent = True
                resp = redirect(url_for("index"))
                # «Запам'ятати мене»: один раз увійшов — далі входить сам, навіть якщо IP зміниться
                with _lock:
                    conn = db()
                    key = migrate_device(conn, key)  # старий короткий код браузера → новий 128-бітний (17.21)
                    session["dev"] = key  # сторінка запише його в localStorage (base.html)
                    observe_mac(conn, u["id"], key, fp, ip)  # кілька телефонів за одним MAC — він більше не впізнає
                    mac = client_mac(ip, cached_only=True)
                    # Пристрій не власника (телефон колеги чи невідомий) — підозріло: у журнал і сповіщення
                    if what := foreign_device(conn, u["id"], key, fp, mac):
                        flag_foreign(conn, u, key, ip, "login_other_device" if what[0] == "other" else "login_new_device", what, fp, mac)
                        if what[0] == "other" and setting("foreign_phone_action", conn) == "block_login" and u["role"] not in STAFF_ROLES:
                            conn.commit()
                            session.clear()
                            flash(foreign_text(u, what[1]) + ". Увійти можна лише у свій акаунт або зі свого телефона")
                            return render_template("login.html", ip=ip, registration_open=setting("registration_open") == "1"), 403
                        if what[0] == "other":  # плашка «Ви в чужому акаунті» на всіх сторінках цього входу
                            session["foreign_owner"] = what[1]["full_name"]
                    else:
                        adopt_device(conn, u["id"], key, fp, mac, ip)
                    note_usage(conn, u["id"], key, fp, mac)
                    if not mac:
                        want_mac(ip, u["id"], key)  # MAC ще не підтверджено — підтвердить фонова перевірка (17.15)
                    check_account_hopping(conn, u, key, mac, ip, fp)
                    val = issue_remember(conn, u["id"], key, device_name(), client_ip(), fp, mac)
                    conn.commit()
                return set_remember_cookie(resp, val)
        else:
            flash("Невірний номер телефону або пароль")
    return render_template("login.html", ip=client_ip(), registration_open=setting("registration_open") == "1")


@app.route("/register", methods=["GET", "POST"])
def register():
    if setting("registration_open") != "1":
        flash("Реєстрацію вимкнено. Акаунт створює адміністратор")
        return redirect(url_for("login"))
    form = request.form
    if request.method == "POST":
        key = f"register:{client_ip()}"
        if _throttle.recent(key, 3600)[0] >= (30 if _shared_ip(client_ip()) else 5):  # через тунель — спільна черга
            flash("Забагато реєстрацій з цієї мережі. Спробуйте пізніше або попросіть адміністратора")
            return render_template("register.html", done=False, form=form), 429
        _throttle.add(key)
        reg_mac = client_mac(client_ip())  # до блокування: читання ARP може тривати
        with _lock:
            conn = db()
            if row := device_blocked(conn, device_key(form.get("device_id")), reg_mac, clean_fp(form.get("fp"))):
                blocked_attempt(conn, row, client_ip(), device_key(form.get("device_id")), reg_mac, "реєстрація")
                conn.commit()
                flash("Цей пристрій заблоковано адміністратором")
                return render_template("register.html", done=False, form=form), 403
        name = " ".join(form.get("full_name", "").split())
        phone = normalize_phone(form.get("phone"))
        pw = form.get("password", "")
        error = None
        if len(name) < 3 or len(name.split()) < 2:
            error = "Вкажіть ім'я і прізвище"
        elif not phone:
            error = "Невірний номер телефону. Приклад: 067 123 45 67"
        elif len(pw) < 6:
            error = "Пароль має бути не коротший за 6 символів"
        elif pw != form.get("password2"):
            error = "Паролі не збігаються"
        with _lock:
            conn = db()
            if not error and phone_taken(conn, phone):
                error = "Цей номер уже зареєстровано. Увійдіть або попросіть адміністратора скинути пароль"
            if not error:
                try:
                    cur = conn.execute("insert into users(username, password_hash, full_name, phone, hourly_rate, status, hire_date)"
                                       " values (?, ?, ?, ?, ?, 'pending', ?)",
                                       (free_username(conn, phone), hash_password(pw), name, phone, float(setting("default_hourly_rate", conn)),
                                        date.today().isoformat()))
                except sqlite3.IntegrityError:
                    error = "Цей номер уже зареєстровано"
                else:
                    audit(conn, None, "INSERT", "users", cur.lastrowid, cur.lastrowid,
                          {"registration": [None, f"{name} {format_phone(phone)}"], "ip": [None, client_ip()]})
                    # Телефон, з якого зареєструвались, стає телефоном людини: з нього вмикається автозміна
                    reg_key, reg_fp = device_key(form.get("device_id")), clean_fp(form.get("fp"))
                    observe_mac(conn, cur.lastrowid, reg_key, reg_fp, client_ip())
                    reg_mac = client_mac(client_ip(), cached_only=True)
                    # Телефон колеги (прив'язаний до неї чи вона з нього заходила) — не прив'язуємо: новачку його лише позичили
                    if not conn.execute("select 1 from devices where device_key = ?", (reg_key,)).fetchone() \
                            and not device_owner(conn, reg_key, reg_fp, reg_mac, other_than=cur.lastrowid):
                        remember_device(conn, cur.lastrowid, reg_key, client_ip())
                    note_usage(conn, cur.lastrowid, reg_key, reg_fp, reg_mac)
                    notify_staff(conn, "Нова реєстрація", f"{name}, {format_phone(phone)} чекає підтвердження")
                    # Підтвердження номера: Telegram (безкоштовно, 17.16) — якщо ввімкнено, інакше код у WhatsApp
                    tg = new_tg_link(conn, cur.lastrowid) if telegram_on(conn) else None
                    cfg = whatsapp_config(conn) if setting("whatsapp_verify", conn) == "1" and not tg else None
                    code = new_phone_code(conn, cur.lastrowid)[0] if cfg else None
                    conn.commit()
                    if tg:
                        return render_template("register.html", tg_verify=tg[1], tg_token=tg[0], name=name, verify_phone=format_phone(phone))
                    if not cfg:
                        return render_template("register.html", done=True, name=name)
                    # Підтвердження номера: код у WhatsApp (запит в інтернет — поза _lock)
                    session["verify_uid"] = cur.lastrowid
                    if err := whatsapp_send_code(cfg, phone, code):
                        return render_template("register.html", done=True, name=name, wa_error=err)
                    return render_template("register.html", verify=True, name=name, verify_phone=format_phone(phone))
        flash(error)
    return render_template("register.html", done=False, form=form)


@app.get("/register/telegram/<token>")
def register_tg_state(token):
    """Сторінка після реєстрації чекає, поки людина поділиться номером у Telegram (опитує раз на 3 с)."""
    with _lock:
        return jsonify(tg_state(db(), token[:40]))


@app.post("/me/phone/telegram")
@login_required()
def me_phone_telegram():
    """«Підтвердити номер через Telegram» у профілі (для тих, хто зареєструвався раніше): посилання на бота."""
    with _lock:
        conn = db()
        if not telegram_on(conn) or current_user()["phone_verified_at"]:
            return redirect(url_for("me", tab="profile"))
        _token, link = new_tg_link(conn, current_user()["id"])
        conn.commit()
    return redirect(link)


@app.post("/admin/https/check")
@login_required(staff=True)
def admin_https_check():
    """«Перевірити зараз»: адреса в DuckDNS і сертифікат — у фоні (отримання сертифіката — до 2 хв)."""
    if current_user()["role"] != "admin":
        abort(403)
    import tls
    threading.Thread(target=tls.step, kwargs={"force": True}, daemon=True).start()
    flash("Перевіряю шифрування: адресу в DuckDNS і сертифікат. Оновіть сторінку за хвилину-дві")
    return redirect(url_for("admin", tab="settings") + "#https")


@app.post("/admin/telegram/test")
@login_required(staff=True)
def admin_telegram_test():
    """«Перевірити бота»: getMe — ім'я бота для посилань (без нього підтвердження через Telegram не вмикається)."""
    if current_user()["role"] != "admin":
        abort(403)
    with _lock:
        token = telegram_token(db())
    if not token:
        flash("Telegram не налаштовано: вставте токен бота від @BotFather і збережіть правила")
        return redirect(url_for("admin", tab="settings") + "#telegram")
    try:
        name = telegram_check(token)
    except TelegramError as e:
        flash(f"Бот не відповідає: {e}")
        return redirect(url_for("admin", tab="settings") + "#telegram")
    with _lock:
        conn = db()
        meta_set(conn, "telegram_bot", name)
        conn.commit()
    flash(f"Бот @{name} працює: люди підтверджуватимуть номер у ньому" + ("" if setting("telegram_verify") == "1"
                                                                          else ". Увімкніть «Підтверджувати номер через Telegram»"))
    return redirect(url_for("admin", tab="settings") + "#telegram")


@app.post("/register/verify")
def register_verify():
    """Код з WhatsApp, введений після реєстрації: номер підтверджено (заявку однаково підтверджує адміністратор)."""
    uid = session.get("verify_uid")
    if not uid:
        return redirect(url_for("register"))
    key = f"verify:{client_ip()}"
    if _throttle.recent(key, 900)[0] >= 30:
        flash("Забагато спроб. Спробуйте пізніше")
        return redirect(url_for("login"))
    _throttle.add(key)
    with _lock:
        conn = db()
        u = conn.execute("select * from users where id = ?", (uid,)).fetchone()
        if not u:
            session.pop("verify_uid", None)
            return redirect(url_for("register"))
        err = check_phone_code(conn, uid, request.form.get("code"))
        conn.commit()
    if err:
        flash(err)
        return render_template("register.html", verify=True, name=u["full_name"], verify_phone=format_phone(u["phone"]))
    session.pop("verify_uid", None)
    return render_template("register.html", done=True, name=u["full_name"], verified=True)


@app.post("/register/resend")
def register_resend():
    uid = session.get("verify_uid")
    if not uid:
        return redirect(url_for("register"))
    with _lock:
        conn = db()
        u = conn.execute("select * from users where id = ?", (uid,)).fetchone()
        cfg = whatsapp_config(conn)
        code, why = new_phone_code(conn, uid) if u and cfg else (None, "Підтвердження через WhatsApp зараз недоступне")
        conn.commit()
    if not u:
        return redirect(url_for("register"))
    err = why or whatsapp_send_code(cfg, u["phone"], code)
    flash(err or "Новий код надіслано у WhatsApp")
    return render_template("register.html", verify=True, name=u["full_name"], verify_phone=format_phone(u["phone"]))


@app.post("/admin/whatsapp/test")
@login_required(staff=True)
def admin_whatsapp_test():
    """Перевірка налаштувань: тестовий код на номер адміна."""
    if current_user()["role"] != "admin":
        abort(403)
    with _lock:
        conn = db()
        cfg = whatsapp_config(conn)
    phone = current_user()["phone"]
    if not cfg:
        flash("WhatsApp не налаштовано: вкажіть Phone number ID і токен")
    elif not phone:
        flash("У вашому акаунті немає номера телефону")
    else:
        err = whatsapp_send_code(cfg, phone, f"{secrets.randbelow(10 ** 6):06d}")
        flash(err or f"Тестовий код надіслано у WhatsApp на {format_phone(phone)}")
    return redirect(url_for("admin", tab="settings") + "#whatsapp")


@app.route("/password", methods=["GET", "POST"])
@login_required()
def password_change():
    u = current_user()
    if request.method == "POST":
        pw = request.form.get("password", "")
        if len(pw) < 6:
            flash("Пароль має бути не коротший за 6 символів")
        elif pw != request.form.get("password2"):
            flash("Паролі не збігаються")
        elif verify_password(u["password_hash"], pw):
            flash("Новий пароль має відрізнятися від тимчасового")
        else:
            with _lock:
                conn = db()
                conn.execute("update users set password_hash = ?, must_change_password = 0 where id = ?",
                             (hash_password(pw), u["id"]))
                revoke_remember(conn, u["id"])
                val = issue_remember(conn, u["id"], device_key(), device_name(), client_ip())
                audit(conn, u["id"], "UPDATE", "users", u["id"], u["id"], {"password": ["тимчасовий", "***"]})
                conn.commit()
            flash("Пароль змінено")
            return set_remember_cookie(redirect(url_for("index")), val)
    return render_template("password.html", guest_page=True)


@app.route("/app")
def download_apk():
    """Сторінка входу дає посилання сюди: телефон завантажує застосунок прямо з сервера."""
    if not os.path.exists(APK_PATH):
        abort(404)
    return send_file(APK_PATH, mimetype="application/vnd.android.package-archive", as_attachment=True,
                     download_name="CrewHub.apk")


@app.route("/app/demo")
def download_demo_apk():
    """Демо-застосунок (без сервера), якщо його поклали поруч: static/CrewHub_Demo.apk."""
    path = os.path.join(BASE_DIR, "static", "CrewHub_Demo.apk")
    if not os.path.exists(path):
        abort(404)
    return send_file(path, mimetype="application/vnd.android.package-archive", as_attachment=True,
                     download_name="CrewHub_Demo.apk")


@app.route("/logout", methods=["GET", "POST"])
def logout():
    # Вихід — лише POST з токеном: GET-посилання на /logout у картинці чи на чужому сайті більше нікого не викидає
    if request.method == "GET":
        return render_template("logout.html", guest_page=True) if current_user() else redirect(url_for("login"))
    resp = redirect(url_for("login"))
    cookie = request.cookies.get(REMEMBER_COOKIE)
    if cookie:
        with _lock:
            conn = db()
            forget_remember(conn, cookie)
            conn.commit()
    session.clear()
    return clear_remember_cookie(resp)


@app.route("/")
@login_required()
def index():
    return redirect(url_for("admin" if current_user()["role"] != "employee" else "me"))


@app.post("/notifications/read")
@login_required()
def notifications_read():
    with _lock:
        db().execute("update notifications set is_read = 1 where user_id = ?", (current_user()["id"],))
        db().commit()
    return redirect(request.referrer or url_for("index"))


# ---------------------------------------------------------------------------
# Web Push (17.19): системні сповіщення в браузер і на iPhone (PWA). Логіка — push.py
# ---------------------------------------------------------------------------
@app.route("/sw.js")
def service_worker():
    """Service worker роздається з кореня, щоб його scope був увесь сайт («/»), а не лише /static/."""
    resp = send_file(os.path.join(BASE_DIR, "static", "sw.js"), mimetype="text/javascript", max_age=0)
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/push/vapid-public-key")
def push_public_key():
    import push
    return jsonify({"ok": True, "enabled": push.enabled(), "key": push.public_key()})


def _push_user():
    u = current_user()
    if not u:
        return None, (jsonify({"ok": False, "error": "Потрібно увійти"}), 401)
    return u, None


@app.post("/push/subscribe")
def push_subscribe():
    import push
    u, err = _push_user()
    if err:
        return err
    if not push.enabled():
        return jsonify({"ok": False, "error": "Сповіщення на сервері вимкнено (немає pywebpush)"}), 503
    data = request.get_json(silent=True) or {}
    with _lock:
        conn = db()
        if not push.save_subscription(conn, u["id"], data.get("subscription", data), now(), request.headers.get("User-Agent")):
            return jsonify({"ok": False, "error": "Неправильна підписка"}), 400
        conn.commit()
    return jsonify({"ok": True})


@app.post("/push/unsubscribe")
def push_unsubscribe():
    import push
    u, err = _push_user()
    if err:
        return err
    data = request.get_json(silent=True) or {}
    endpoint = data.get("endpoint") or (data.get("subscription") or {}).get("endpoint")
    if not isinstance(endpoint, str):
        return jsonify({"ok": False, "error": "Немає адреси підписки"}), 400
    with _lock:
        conn = db()
        n = push.remove_subscription(conn, u["id"], endpoint)
        conn.commit()
    return jsonify({"ok": True, "removed": n})


_push_tests = Throttle()


@app.post("/push/test")
def push_test():
    """Перевірочне сповіщення собі — кнопка «Перевірити» після ввімкнення."""
    import push
    u, err = _push_user()
    if err:
        return err
    if not push.enabled():
        return jsonify({"ok": False, "error": "Сповіщення на сервері вимкнено"}), 503
    if _push_tests.recent(u["id"], 60)[0] >= 5:
        return jsonify({"ok": False, "error": "Забагато перевірок — спробуйте за хвилину"}), 429
    _push_tests.add(u["id"])
    with _lock:
        conn = db()
        has = conn.execute("select count(*) from push_subscriptions where user_id = ?", (u["id"],)).fetchone()[0]
    if not has:
        return jsonify({"ok": False, "error": "На жодному пристрої сповіщення ще не ввімкнено"}), 400
    push.send(u["id"], "CrewHub: перевірка", "Сповіщення працюють. Сюди прийде відповідь на відпустку, дей-офф чи штраф.", "/me?tab=app")
    return jsonify({"ok": True, "devices": has})


# ---------------------------------------------------------------------------
# Працівник
# ---------------------------------------------------------------------------
@app.post("/api/clock/<action>")
@login_required()
def api_clock(action):
    body = request.get_json(silent=True) or {}
    mac = client_mac(client_ip())  # до блокування: читання ARP може тривати
    with _lock:
        conn = db()
        # Старий короткий код браузера → новий 128-бітний (17.21): історія, зміна, блок переносяться, сторінка
        # отримує новий код у відповіді ("device") і далі шле його. Старий код з іншої вкладки — той самий пристрій
        # Пінг від service worker після push «прокинься» (17.22): localStorage там недоступний — код браузера з сесії
        via_push = body.get("via") == "push"
        sent = device_key(body.get("device_id") or (session.get("dev") if via_push else None), alias=False)
        key = migrate_device(conn, sent)
        if key != sent and session.get("dev") in (sent, None):
            session["dev"] = key
        if row := device_blocked(conn, key, mac, clean_fp(body.get("fp")) or session.get("fp")):
            blocked_attempt(conn, row, client_ip(), key, mac, f"зміна ({action})", current_user()["id"])
            conn.commit()
            return jsonify({"ok": False, "error": "Цей пристрій заблоковано адміністратором"}), 403
        observe_mac(conn, current_user()["id"], key, clean_fp(body.get("fp")), client_ip())
        mac = client_mac(client_ip(), cached_only=True)
        res = clock_action(conn, current_user(), action, client_ip(), key, body.get("kind"), body)
        if via_push and res.get("shift") and res.get("on_work_network"):
            log_clock(conn, current_user()["id"], res["shift"]["id"], "presence_kept", client_ip(), res["shift"]["location_id"], True, key,
                      {"ознака": "відповідь на push «прокинься»"})
        note_usage(conn, current_user()["id"], key, clean_fp(body.get("fp")), mac)
        if not mac and neighbour_mac(client_ip(), cached_only=True) not in shared_macs():
            want_mac(client_ip(), current_user()["id"], key)  # MAC ще не підтверджено — підтвердить фонова перевірка (17.15)
        if res.get("shift") and res.get("on_work_network"):  # MAC з мережі точки: за ним presence_step
            if mac:
                conn.execute("update shifts set mac = ? where id = ? and mac is not ?", (mac, res["shift"]["id"], mac))
            elif old := known_mac(conn, current_user()["id"], key):
                # iPhone почав зміну й одразу заблокував екран: MAC ще не підтверджено — беремо вже відомий MAC цього
                # пристрою, інакше сонний телефон зміни сервер не побачив би в мережі (17.15)
                conn.execute("update shifts set mac = ? where id = ? and mac is null", (old, res["shift"]["id"]))
        if res.get("shift"):
            note_battery(conn, res["shift"]["id"], body)
        # Застосунок (2.4) будить людину сповіщенням «відключився від Wi-Fi» лише в її робочий час (17.17)
        res["in_work_time"] = bool(work_window(conn, current_user()["id"], now()))
        if key != sent:
            res["device"] = key  # clock.js запише в localStorage['crewhub_device']
        conn.commit()
    return jsonify(res)


@app.route("/me")
@login_required()
def me():
    conn = db()
    u = current_user()
    tab = request.args.get("tab", "clock")
    today = date.today()
    ctx = {"tab": tab}
    with _lock:
        expire_grants(conn)
    if tab == "clock":
        start, _ = day_bounds(today, today)
        closed = conn.execute("select * from shifts where user_id = ? and status = 'closed' and started_at >= ?",
                              (u["id"], start)).fetchall()
        ctx["today_closed"] = round(sum(shift_stats(conn, s)["earnings"] for s in closed), 2)
        month = payroll(conn, today.replace(day=1), today, u["id"])
        s = open_shift(conn, u["id"])
        ctx["on_duty"] = s if on_duty(s) else None  # «на роботі — підтверджено керівником» (17.22)
        open_earn = shift_stats(conn, s)["earnings"] if s else 0
        ctx["month_closed"] = round((month[0]["total"] if month else 0) - open_earn, 2)
        ctx["week"] = hours_by_day(conn, u["id"])
        ctx["next_shift"] = next_scheduled(conn, u["id"])
        ctx["shift_target"] = 8 * 3600
        if ctx["next_shift"]:
            ctx["shift_target"] = ctx["next_shift"]["ends_at"] - ctx["next_shift"]["starts_at"]
        ctx["absence_today"] = absence_on(conn, u["id"], today)
        if u["role"] == "admin":
            # Телефон адміна в локальній мережі, якої немає в жодній точці: одразу пропонуємо створити точку
            addr = work_ip(client_ip())
            if addr and addr.version == 4 and addr.is_private and not match_location(conn, client_ip()):
                ctx["net_offer"] = {"ip": client_ip(), "cidr": suggest_cidr(client_ip()), "where": "phone"}
                ctx["active_locations"] = conn.execute("select id, name from locations where is_active = 1 order by name").fetchall()
        ctx["break_rules"] = {k: {"enabled": setting(k + "_enabled", conn) == "1", "paid": setting(k + "_is_paid", conn) == "1",
                                  "pct": setting(k + "_rate_pct", conn)} for k in ("lunch", "rest")}
        ctx["pay_rules"] = pay_rules(conn)
        ctx["settings_auto"] = setting("auto_start", conn) == "1"
        ctx["today_iso"] = today.isoformat()
        ctx["dayoff_open_until"] = dayoff_campaign_until(conn)
        ctx["dayoff_req"] = conn.execute("select * from requests where user_id = ? and type = 'day_off' and status in ('pending', 'granted')"
                                         " order by id desc limit 1", (u["id"],)).fetchone()
        ctx.update(dayoff_pick_ctx(conn, u))
    elif tab == "timesheet":
        ctx.update(timesheet(conn, u["id"], request.args.get("month")))
    elif tab == "schedule":
        ref = parse_day(request.args.get("week")) or default_week_day()
        ctx["grid"] = week_grid(conn, ref - timedelta(days=ref.weekday()), weekend=request.args.get("weekend") == "1",
                                viewer=None if u["role"] in STAFF_ROLES else u)
        if request.args.get("view") == "month":
            ctx["mgrid"] = month_grid(conn, parse_month(request.args.get("month")), viewer=None if u["role"] in STAFF_ROLES else u)
        ctx["today_iso"] = today.isoformat()
        ctx["dayoff_full"] = dayoff_full_days(conn, u["id"], today, today + timedelta(days=45))
        ctx["dayoff_open_until"] = dayoff_campaign_until(conn)  # картка «Дей-офф» — лише коли збір відкрито
        ctx["dayoff_limits"] = (setting_int("dayoff_per_day", conn), setting_int("dayoff_per_month", conn), setting("dayoff_paid", conn) == "1")
        ctx["dayoff_req"] = conn.execute("select * from requests where user_id = ? and type = 'day_off' and status in ('pending', 'granted')"
                                         " order by id desc limit 1", (u["id"],)).fetchone()
        ctx.update(dayoff_pick_ctx(conn, u))
        ctx["my_absences"] = conn.execute(
            f"select * from requests where user_id = ? and type in {ABSENCE_TYPES} and status in ('approved', 'pending')"
            " and ends_on >= ? order by starts_on", (u["id"], today.isoformat())).fetchall()
        ctx["schedule"] = [
            {**dict(r), "day": f"{DAY_SHORT[datetime.fromtimestamp(r['starts_at']).weekday()]}, {fmt_dt(r['starts_at'])[:10]}"}
            for r in conn.execute(
                "select sc.*, u.full_name, u.photo_url, l.name as location from schedule sc join users u on u.id = sc.user_id"
                " left join locations l on l.id = sc.location_id where sc.ends_at > ? and sc.starts_at < ? order by sc.starts_at",
                (now() - 12 * 3600, now() + 14 * 86400))]
        ctx["colleagues"] = conn.execute("select id, full_name from users where status not in ('dismissed', 'pending') and id != ? order by full_name",
                                         (u["id"],)).fetchall()
    elif tab == "requests":
        ctx["requests"] = conn.execute(
            "select r.*, u.full_name as author from requests r join users u on u.id = r.user_id"
            " where r.user_id = ? or r.swap_with_id = ? order by r.id desc", (u["id"], u["id"])).fetchall()
    elif tab == "dayoffs" and u["role"] in DAYOFF_ROLES:
        ctx["today_iso"] = today.isoformat()
        ctx["dayoff_open_until"] = dayoff_campaign_until(conn)
        q = ("select r.*, u.full_name as author, u.photo_url from requests r join users u on u.id = r.user_id"
             " where r.type = 'day_off' and r.user_id != ? and ")
        ctx["dayoff_pending"] = conn.execute(q + "r.status = 'pending' order by r.id", (u["id"],)).fetchall()
        ctx["dayoff_granted"] = conn.execute(q + "r.status = 'granted' order by r.grant_until", (u["id"],)).fetchall()
        ctx["dayoff_upcoming"] = conn.execute(q + "r.status = 'approved' and r.ends_on >= ? order by r.starts_on",
                                              (u["id"], today.isoformat())).fetchall()
        # Збір дей-оффів (17.17): місяць збору, хто ще без дей-оффу, скільки людей в один день
        month = dayoff_campaign_month(conn)
        nxt = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
        ctx["dayoff_month"] = month
        ctx["dayoff_months"] = [(m.strftime("%Y-%m"), f"{MONTHS_NOM[m.month - 1]} {m.year}") for m in (today.replace(day=1), nxt)]
        ctx["dayoff_missing"] = dayoff_missing(conn, month)
        ctx["dayoff_month_label"] = f"{MONTHS_NOM[month.month - 1].lower()} {month.year}"
        ctx["dayoff_per_day"] = setting_int("dayoff_per_day", conn)
        ctx["people"] = conn.execute("select id, full_name from users where status not in ('dismissed', 'pending') and id != ?"
                                     " order by full_name", (u["id"],)).fetchall()
        ctx["everyone"] = conn.execute("select id, full_name from users where status not in ('dismissed', 'pending') order by full_name").fetchall()
        ctx["upcoming_shifts"] = conn.execute(
            "select sc.*, u.full_name from schedule sc join users u on u.id = sc.user_id where sc.starts_at > ? and sc.starts_at < ?"
            " order by sc.starts_at", (now(), now() + 21 * 86400)).fetchall()
    elif tab == "team":
        # Акаунт адміна — службовий, не колега: у списку його немає (17.17)
        ctx["team"] = conn.execute("select u.*, l.name as location from users u left join locations l on l.id = u.location_id"
                                   " where u.status not in ('dismissed', 'pending') and u.role != 'admin' order by u.full_name").fetchall()
    return render_template("me.html", **ctx)


@app.post("/me/request")
@login_required()
def me_request():
    u = current_user()
    f = request.form
    rtype = f.get("type")
    with _lock:
        conn = db()
        if rtype == "time_edit":
            shift = conn.execute("select * from shifts where id = ? and user_id = ?", (f.get("shift_id"), u["id"])).fetchone()
            ps, pe = parse_dtinput(f.get("proposed_start")), parse_dtinput(f.get("proposed_end"))
            if not shift or not ps or (pe and pe < ps) or not f.get("comment", "").strip():
                flash("Перевірте час і додайте коментар для модератора")
                return redirect(url_for("me", tab="timesheet"))
            conn.execute("insert into requests(user_id, type, shift_id, proposed_start, proposed_end, comment, created_at)"
                         " values (?, 'time_edit', ?, ?, ?, ?, ?)", (u["id"], shift["id"], ps, pe, f["comment"].strip(), now()))
        elif rtype == "shift_add":
            # Система не помітила, що людина працювала: просить додати зміну, модератор перевіряє
            ps, pe = parse_dtinput(f.get("proposed_start")), parse_dtinput(f.get("proposed_end"))
            comment = f.get("comment", "").strip()
            if not ps or not pe or pe <= ps or pe > now() + 300 or pe - ps > 16 * 3600 or not comment:
                flash("Вкажіть початок і кінець (до 16 год, не в майбутньому) і поясніть, що сталося")
                return redirect(url_for("me", tab="timesheet"))
            if conn.execute("select 1 from shifts where user_id = ? and started_at < ? and coalesce(ended_at, ?) > ?",
                            (u["id"], pe, now(), ps)).fetchone():
                flash("На цей час у вас уже є зміна. Щоб змінити її час, натисніть олівець біля неї")
                return redirect(url_for("me", tab="timesheet"))
            conn.execute("insert into requests(user_id, type, proposed_start, proposed_end, comment, created_at)"
                         " values (?, 'shift_add', ?, ?, ?, ?)", (u["id"], ps, pe, comment, now()))
        elif rtype == "shift_swap":
            if u["role"] not in DAYOFF_ROLES:
                abort(403)  # змінами міняє тімлід через свій акаунт
            sc = conn.execute("select * from schedule where id = ? and user_id = ?", (f.get("schedule_id"), u["id"])).fetchone()
            other = conn.execute("select * from users where id = ? and id != ?", (f.get("swap_with_id"), u["id"])).fetchone()
            if not sc or not other:
                abort(400)
            conn.execute("insert into requests(user_id, type, schedule_id, swap_with_id, comment, created_at)"
                         " values (?, 'shift_swap', ?, ?, ?, ?)", (u["id"], sc["id"], other["id"], f.get("comment"), now()))
            notify(conn, other["id"], "Пропозиція обміну змінами", f"{u['full_name']} пропонує обмін")
        elif rtype == "day_off":
            # Спершу дозвіл від тімліда, потім людина сама обирає день.
            # Під час збору заявок (кампанії) людина одразу вказує бажаний день — тімлід його лише погоджує.
            if conn.execute("select 1 from requests where user_id = ? and type = 'day_off' and status in ('pending', 'granted')",
                            (u["id"],)).fetchone():
                flash("Запит на дей-офф уже є: дочекайтесь дозволу або оберіть день")
                return redirect(url_for("me", tab=f.get("back") or "schedule"))
            day = parse_day(f.get("day"))
            if f.get("day") and not day:
                flash("Невірна дата")
                return redirect(url_for("me", tab=f.get("back") or "clock"))
            if day and dayoff_campaign_until(conn) and (day.year, day.month) != (dayoff_campaign_month(conn).year, dayoff_campaign_month(conn).month):
                # Збір відкрито на конкретний місяць (17.17): день — з нього. Заявка, як і раніше, іде керівнику на погодження
                flash(f"Оберіть день у {MONTHS_NOM[dayoff_campaign_month(conn).month - 1].lower()}")
                return redirect(url_for("me", tab=f.get("back") or "clock"))
            if day and day >= date.today():
                day = day.isoformat()
                if err := dayoff_limit_error(conn, u["id"], date.fromisoformat(day)):
                    flash(err)
                    return redirect(url_for("me", tab=f.get("back") or "clock"))
                conn.execute("insert into requests(user_id, type, starts_on, ends_on, comment, created_at)"
                             " values (?, 'day_off', ?, ?, ?, ?)", (u["id"], day, day, f.get("comment"), now()))
                notify_staff(conn, "Заявка на дей-офф", f"{u['full_name']}: {day}", DAYOFF_ROLES)
                conn.commit()
                flash(f"Заявку на дей-офф {day} надіслано тімліду")
                return redirect(url_for("me", tab=f.get("back") or "clock"))
            conn.execute("insert into requests(user_id, type, comment, created_at) values (?, 'day_off', ?, ?)",
                         (u["id"], f.get("comment"), now()))
            notify_staff(conn, "Запит на дей-офф", u["full_name"], DAYOFF_ROLES)
            conn.commit()
            flash("Запит на дей-офф надіслано тімліду")
            return redirect(url_for("me", tab=f.get("back") or "schedule"))
        elif rtype in ("vacation", "sick_leave"):
            s, e = absence_dates(f)
            if not s:
                flash("Вкажіть правильні дати (не довше року)")
                return redirect(url_for("me", tab=f.get("back") or "requests"))
            # Відсутність працівник лише просить: погоджує, змінює чи знімає тімлід (модератор) або адміністратор
            conn.execute("insert into requests(user_id, type, status, starts_on, ends_on, comment, created_at)"
                         " values (?, ?, 'pending', ?, ?, ?, ?)", (u["id"], rtype, s, e, f.get("comment"), now()))
        else:
            abort(400)
        notify_staff(conn, "Новий запит", f"{u['full_name']}: {REQUEST_TYPES[rtype]}")
        conn.commit()
    flash("Запит надіслано модератору")
    return redirect(url_for("me", tab=f.get("back") or "requests"))


@app.post("/me/dayoff/<int:rid>")
@login_required()
def me_dayoff_pick(rid):
    """Людина з дозволом обирає день дей-оффу (лише протягом DAYOFF_PICK_DAYS днів після дозволу)."""
    u = current_user()
    picked = parse_day(request.form.get("day"))
    day = picked.isoformat() if picked else ""
    with _lock:
        conn = db()
        expire_grants(conn)
        r = conn.execute("select * from requests where id = ? and user_id = ? and type = 'day_off'", (rid, u["id"])).fetchone() or abort(404)
        if r["status"] != "granted":
            flash("Дозвіл на дей-офф уже недійсний: попросіть тімліда ще раз")
        elif not day or day < date.today().isoformat():
            flash("Оберіть сьогоднішній або майбутній день")
        elif err := dayoff_limit_error(conn, u["id"], date.fromisoformat(day), except_rid=rid):
            flash(err)
        else:
            conn.execute("update requests set status = 'approved', starts_on = ?, ends_on = ? where id = ?", (day, day, rid))
            apply_absence(conn, conn.execute("select * from requests where id = ?", (rid,)).fetchone())
            audit(conn, u["id"], "UPDATE", "requests", rid, u["id"], {"day": [None, day]})
            notify_staff(conn, "Дей-офф обрано", f"{u['full_name']}: {day}", DAYOFF_ROLES)
            conn.commit()
            flash(f"Дей-офф на {day} позначено")
    return redirect(url_for("me", tab="schedule"))


@app.post("/admin/employee/<int:uid>/device/<int:did>/delete")
@login_required(staff=True)
def admin_device_delete(uid, did):
    """Відв'язати телефон (людина змінила телефон): наступний телефон, з якого прийде автопінг, прив'яжеться сам."""
    with _lock:
        conn = db()
        d = conn.execute("select * from devices where id = ? and user_id = ?", (did, uid)).fetchone() or abort(404)
        conn.execute("delete from devices where id = ?", (did,))
        # І з історії: цей телефон більше не її (віддала, продала) — новий власник не буде «на чужому телефоні»
        conn.execute("delete from device_history where user_id = ? and (device_key = ? or (mac = ? and fingerprint = ?))",
                     (uid, d["device_key"], d["mac"], d["fingerprint"]))
        audit(conn, current_user()["id"], "DELETE", "devices", did, uid, {"device": [f"{d['name']} ({d['device_key']})", None]})
        conn.commit()
    flash("Телефон відв'язано")
    return redirect(url_for("admin_employee", uid=uid))


@app.post("/admin/employee/<int:uid>/device/rewrite")
@login_required(staff=True)
def admin_device_rewrite(uid):
    """Перезаписати код пристрою: у людини новий телефон. Код — з «Пристроїв, з яких заходив(ла)» (pick) або
    введений вручну з «Налаштувань додатку» нового телефона (code). Старі прив'язки знімаються, як «Відв'язати»
    (і з історії: старий телефон більше не її), новий код стає «Телефоном людини» — з нього вмикається автозміна."""
    key = (request.form.get("code") or "").strip() or (request.form.get("pick") or "").strip()
    if not re.fullmatch(r"(app|web)-[\w-]{4,64}", key):
        flash("Вкажіть код пристрою: app-… (застосунок) або web-… (браузер) — він є в «Налаштуваннях додатку» на телефоні людини")
        return redirect(url_for("admin_employee", uid=uid))
    with _lock:
        conn = db()
        key = device_alias(conn, key)  # старий код, уже перенесений на новий (17.21)
        conn.execute("select 1 from users where id = ?", (uid,)).fetchone() or abort(404)
        other = conn.execute("select u.full_name from devices d join users u on u.id = d.user_id where d.device_key = ? and d.user_id != ?",
                             (key, uid)).fetchone()
        if other:
            flash(f"Код {key} прив'язаний до {other['full_name']}. Спершу відв'яжіть його в картці {other['full_name']}")
            return redirect(url_for("admin_employee", uid=uid))
        old = conn.execute("select * from devices where user_id = ?", (uid,)).fetchall()
        if [d["device_key"] for d in old] == [key]:
            flash("Цей код уже прив'язаний до людини")
            return redirect(url_for("admin_employee", uid=uid))
        for d in old:
            conn.execute("delete from devices where id = ?", (d["id"],))
            if d["device_key"] != key:
                conn.execute("delete from device_history where user_id = ? and (device_key = ? or (mac = ? and fingerprint = ?))",
                             (uid, d["device_key"], d["mac"], d["fingerprint"]))
        h = conn.execute("select * from device_history where device_key = ? order by user_id != ?, last_at desc limit 1", (key, uid)).fetchone()
        name = conn.execute("select name from remember_tokens where device = ? and name is not null order by last_used_at desc limit 1",
                            (key,)).fetchone()
        t = now()
        conn.execute("insert into devices(user_id, device_key, name, first_ip, last_ip, created_at, last_seen_at, mac, fingerprint)"
                     " values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (uid, key, name[0] if name else "Новий телефон (код перезаписав керівник)", h["last_ip"] if h else None,
                      h["last_ip"] if h else None, t, h["last_at"] if h else None, h["mac"] if h else None, h["fingerprint"] if h else None))
        audit(conn, current_user()["id"], "UPDATE", "devices", None, uid,
              {"device": [", ".join(d["device_key"] for d in old) or None, key]})
        conn.commit()
    flash(f"Код пристрою перезаписано: тепер телефон людини — {key}")
    return redirect(url_for("admin_employee", uid=uid))


@app.post("/admin/employee/<int:uid>/history/<int:hid>/<action>")
@login_required(staff=True)
def admin_device_history(uid, hid, action):
    """Пристрій з історії входів людини: «bind» — прив'язати як її телефон (напр., керівник налаштовував його
    працівнику й сервер вважав телефон керівника), «forget» — забути (не її пристрій, позичала)."""
    if action not in ("bind", "forget"):
        abort(404)
    with _lock:
        conn = db()
        h = conn.execute("select * from device_history where id = ? and user_id = ?", (hid, uid)).fetchone() or abort(404)
        if action == "bind":
            conn.execute("insert or ignore into devices(user_id, device_key, name, first_ip, last_ip, created_at, last_seen_at, mac, fingerprint)"
                         " values (?, ?, ?, ?, ?, ?, ?, ?, ?)", (uid, h["device_key"], "Прив'язано керівником", h["last_ip"], h["last_ip"],
                                                                 now(), h["last_at"], h["mac"], h["fingerprint"]))
            audit(conn, current_user()["id"], "INSERT", "devices", None, uid, {"device": [None, h["device_key"]]})
            flash("Пристрій прив'язано як телефон людини")
        else:
            conn.execute("delete from device_history where id = ?", (hid,))
            audit(conn, current_user()["id"], "DELETE", "device_history", hid, uid, {"device": [h["device_key"], None]})
            flash("Пристрій забуто")
        conn.commit()
    return redirect(url_for("admin_employee", uid=uid))


def _safe_back(default):
    """Куди повернутись після дії: лише свій шлях (/admin?tab=…), не чужий сайт."""
    back = request.form.get("back") or ""
    return back if back.startswith("/") and not back.startswith("//") else default


@app.post("/admin/devices/block")
@login_required(staff=True)
def admin_device_block():
    """Заблокувати пристрій «по залізу»: за MAC (адреса Wi-Fi-чипа) і кодом пристрою. З нього не можна увійти в жоден
    акаунт, зареєструватись чи почати зміну; хто вже в акаунті з нього — вилітає на наступній сторінці."""
    f = request.form
    back = _safe_back(url_for("admin", tab="logs"))
    pick = (f.get("pick") or "").split("|", 3) if f.get("pick") else None  # зі списку: код|MAC|людина|назва
    if pick and len(pick) == 4:
        f = {**f.to_dict(), "device_key": pick[0], "mac": pick[1], "user_id": pick[2], "label": pick[3]}
    key = (f.get("device_key") or "").strip()[:80] or None
    key = device_alias(db(), key) if key and re.fullmatch(r"[\w .:-]{4,80}", key) else None  # старий код → новий (17.21)
    mac = (f.get("mac") or "").strip().lower().replace("-", ":") or None
    mac = mac if mac and MAC_RE.fullmatch(mac) else None
    if not key and not mac:
        flash("Немає ні коду пристрою, ні MAC — блокувати нічого")
        return redirect(back)
    if mac and router_mac(db(), mac):
        flash(f"MAC {mac} спільний для кількох телефонів (підсилювач чи роутер) — блокую лише за кодом пристрою")
        mac = None
        if not key:
            return redirect(back)
    mine_key, mine_mac = device_key() or session.get("dev"), client_mac(client_ip(), cached_only=True)
    if (key and key == mine_key) or (mac and mac == mine_mac):
        flash("Це пристрій, з якого ви зараз працюєте, — його не можна заблокувати")
        return redirect(back)
    with _lock:
        conn = db()
        if device_blocked(conn, key, mac):
            flash("Цей пристрій уже заблоковано")
            return redirect(back)
        label = " ".join((f.get("label") or "").split())[:80] or None
        cur = conn.execute("insert into blocked_devices(device_key, mac, fingerprint, label, reason, user_id, created_by, created_at)"
                           " values (?, ?, ?, ?, ?, ?, ?, ?)",
                           (key, mac, clean_fp(f.get("fingerprint")), label, " ".join((f.get("reason") or "").split())[:200] or None,
                            parse_int(f.get("user_id")), current_user()["id"], now()))
        for col, v in (("device", key), ("mac", id_mac(conn, mac))):  # MAC роутера — колег за ним не викидаємо (17.20)  # «запам'ятати мене» на цьому пристрої — більше не діє
            if v:
                conn.execute(f"delete from remember_tokens where {col} = ?", (v,))
        audit(conn, current_user()["id"], "INSERT", "blocked_devices", cur.lastrowid, parse_int(f.get("user_id")),
              {"заблоковано": [None, " · ".join(x for x in (label, key, mac) if x)]})
        conn.commit()
        _blocked["at"] = 0.0
    flash(f"Пристрій заблоковано: {label or key or mac}")
    return redirect(back)


@app.post("/admin/devices/relearn")
@login_required(staff=True)
def admin_devices_relearn():
    """«Перезаписати IP і MAC»: сервер забуває IP і MAC пристроїв (усіх або однієї людини) і записує їх наново з
    наступних запитів телефонів. Коди пристроїв, відбитки й прив'язки «Телефон людини» лишаються. Для випадку, коли
    після відключення світла роутер перемішав IP і стара пара IP-MAC дісталась не тій людині."""
    uid = parse_int(request.form.get("user_id"))
    who = "user_id = ?" if uid else "1 = 1"
    args = (uid,) if uid else ()
    with _lock:
        conn = db()
        conn.execute(f"update devices set mac = null, last_ip = null where {who}", args)
        conn.execute(f"update device_history set mac = null, last_ip = null where {who}", args)
        conn.execute(f"update remember_tokens set mac = null where {who}", args)
        conn.execute(f"update shifts set mac = null where status != 'closed' and {who}", args)
        if uid:
            conn.execute("update lan_devices set user_id = null where user_id = ?", (uid,))
        else:
            conn.execute("delete from lan_devices")
        u = conn.execute("select full_name from users where id = ?", (uid,)).fetchone() if uid else None
        audit(conn, current_user()["id"], "UPDATE", "devices", None, uid, {"IP і MAC": ["записані", "перезаписуються наново"]})
        conn.commit()
    _mac_cache.update(at=0.0, table={})
    for ip in [ip for ip, v in _visits.items() if not uid or v.get("uid") == uid]:
        _visits.pop(ip, None)
    if not uid and setting("lan_scan") == "1":
        import lan
        threading.Thread(target=lan.scan, daemon=True).start()  # «Пристрої в мережі» — одразу заново
    flash(f"IP і MAC {'пристроїв ' + u['full_name'] if u else 'усіх пристроїв'} перезаписуються: сервер запише їх наново, "
          "щойно телефони озвуться (зазвичай за хвилину). Зміни, що йдуть, сервер перевірить сам за пів хвилини")
    return redirect(_safe_back(url_for("admin", tab="live") + "#lan"))


@app.post("/admin/devices/unshare")
@login_required(staff=True)
def admin_devices_unshare():
    """«Це не роутер»: MAC помилково вважався спільним (напр., один iPhone з двома браузерами) — знову впізнає свій
    телефон і за ним сервер бачить його в мережі. Якщо за MAC справді кілька телефонів, сервер помітить це знову (17.15)."""
    mac = (request.form.get("mac") or "").strip().lower().replace("-", ":")
    if MAC_RE.fullmatch(mac):
        with _lock:
            conn = db()
            row = conn.execute("select note from shared_macs where mac = ?", (mac,)).fetchone()
            conn.execute("delete from shared_macs where mac = ?", (mac,))
            audit(conn, current_user()["id"], "DELETE", "shared_macs", None, None,
                  {"спільний MAC": [f"{mac} ({row['note']})" if row else mac, None]})
            conn.commit()
        _mac_seen.pop(mac, None)
        _shared.update(at=0.0)
        flash(f"MAC {mac} більше не вважається спільним: телефон знову видно за ним (перевірка — за пів хвилини)")
    return redirect(_safe_back(url_for("admin", tab="live") + "#lan"))


def block_candidates(conn):
    """Список «виберіть пристрій» для блокування: спершу підозрілі за 3 дні (підбір пароля, різні акаунти), далі
    пристрої людей за 30 днів — з ім'ям, моделлю, кодом і MAC. Уже заблоковані не показуємо."""
    out, seen, t = [], set(), now()
    shared = shared_macs()

    routers = {}

    def add(key, mac, uid, label):
        if mac and mac not in routers:
            routers[mac] = mac in shared or router_mac(conn, mac)
        mac = mac if mac and not routers[mac] else None
        if (not key and not mac) or (key, mac) in seen or device_blocked(conn, key, mac):
            return
        seen.add((key, mac))
        tail = " · ".join(x for x in (f"код {key}" if key else None, f"MAC {mac}" if mac else None) if x)
        out.append({"value": f"{key or ''}|{mac or ''}|{uid or ''}|{label.replace('|', '/')[:80]}", "label": f"{label} · {tail}"})
    for r in conn.execute("select event, device, details, ip, created_at from conn_log where event in ('brute_force', 'account_hopping')"
                          " and created_at > ? order by id desc limit 30", (t - 3 * 86400,)):
        d = json.loads(r["details"]) if r["details"] else {}
        add(r["device"], d.get("MAC"), None, f"⚠ {EVENTS[r['event']]}: {d.get('пристрій') or 'пристрій'} (IP {r['ip']})")
    for r in conn.execute("select h.device_key, h.mac, h.model, h.phone, h.user_id, u.full_name from device_history h"
                          " join users u on u.id = h.user_id where h.last_at > ? order by u.full_name, h.last_at desc limit 300", (t - 30 * 86400,)):
        add(r["device_key"], r["mac"], r["user_id"], f"{r['full_name']} — {r['model'] or ('телефон' if r['phone'] else 'комп' + chr(39) + 'ютер')}")
    return out


def mac_conflicts(conn):
    """MAC, прив'язаний як «Телефон людини» до кількох різних людей: так не буває (один MAC — один телефон), отже
    стара пара IP-MAC дісталась не тій людині. [{mac, names, ids}] — підказка натиснути «Перезаписати IP і MAC»."""
    return [{"mac": r["mac"], "names": r["names"], "ids": [int(x) for x in r["ids"].split(",")]} for r in conn.execute(
        "select d.mac, group_concat(distinct u.full_name) as names, group_concat(distinct u.id) as ids from devices d"
        " join users u on u.id = d.user_id where d.mac is not null and u.status != 'dismissed'"
        " group by d.mac having count(distinct d.user_id) > 1") if r["mac"] not in shared_macs()]


@app.post("/admin/security/clear")
@login_required(admin=True)
def admin_security_clear():
    """«Очистити» в «Безпека сьогодні»: ховає поточні відмови й підозрілі події. Журнал підключень не чіпаємо —
    лише позначка часу в meta, яку враховує dashboard_stats."""
    with _lock:
        conn = db()
        meta_set(conn, "security_cleared_at", now() + 1)
        audit(conn, current_user()["id"], "UPDATE", "meta", 0, None, {"безпека сьогодні": ["показано", "очищено"]})
        conn.commit()
    flash("«Безпека сьогодні» очищено (журнал підключень збережено)")
    return redirect(_safe_back(url_for("admin", tab="live")))


@app.post("/admin/devices/unblock/<int:bid>")
@login_required(staff=True)
def admin_device_unblock(bid):
    with _lock:
        conn = db()
        row = conn.execute("select * from blocked_devices where id = ?", (bid,)).fetchone() or abort(404)
        conn.execute("delete from blocked_devices where id = ?", (bid,))
        audit(conn, current_user()["id"], "DELETE", "blocked_devices", bid, row["user_id"],
              {"заблоковано": [" · ".join(x for x in (row["label"], row["device_key"], row["mac"]) if x), None]})
        conn.commit()
        _blocked["at"] = 0.0
    flash(f"Пристрій розблоковано: {row['label'] or row['device_key'] or row['mac']}")
    return redirect(_safe_back(url_for("admin", tab="logs")))


@app.post("/admin/employee/<int:uid>/logout_all")
@login_required(staff=True)
def admin_logout_all(uid):
    """Відкликати постійний вхід на всіх пристроях людини: наступного разу знадобиться логін і пароль."""
    with _lock:
        conn = db()
        u = conn.execute("select full_name from users where id = ?", (uid,)).fetchone() or abort(404)
        n = conn.execute("select count(*) from remember_tokens where user_id = ?", (uid,)).fetchone()[0]
        revoke_remember(conn, uid)
        audit(conn, current_user()["id"], "DELETE", "remember_tokens", uid, uid, {"sessions": [f"{n} пристр.", "відкликано"]})
        conn.commit()
    flash(f"Вихід виконано на всіх пристроях: {u['full_name']}")
    return redirect(url_for("admin_employee", uid=uid))


@app.post("/team/swap")
@login_required()
def team_swap():
    """Тімлід передає зміну за графіком іншій людині (працівники самі не міняються)."""
    actor = current_user()
    if actor["role"] not in DAYOFF_ROLES:
        abort(403)
    with _lock:
        conn = db()
        sc = conn.execute("select * from schedule where id = ?", (request.form.get("schedule_id"),)).fetchone() or abort(404)
        to = conn.execute("select * from users where id = ? and status not in ('dismissed', 'pending')",
                          (request.form.get("user_id"),)).fetchone() or abort(400)
        if to["id"] != sc["user_id"]:
            conn.execute("update schedule set user_id = ? where id = ?", (to["id"], sc["id"]))
            audit(conn, actor["id"], "UPDATE", "schedule", sc["id"], sc["user_id"], {"user_id": [sc["user_id"], to["id"]]})
            when = fmt_dt(sc["starts_at"])
            notify(conn, sc["user_id"], "Зміну передано", f"{when} → {to['full_name']}")
            notify(conn, to["id"], "Вам передали зміну", when)
            conn.commit()
            flash(f"Зміну {when} передано: {to['full_name']}")
    return redirect(url_for("me", tab="dayoffs"))


@app.post("/schedule/toggle")
@login_required()
def schedule_toggle():
    """Клітинка місячної сітки: є зміна в цей день — прибрати, немає — поставити стандартну."""
    actor = current_user()
    if actor["role"] not in DAYOFF_ROLES:
        abort(403)
    data = request.get_json(silent=True) or request.form
    try:
        uid, day = int(data.get("user_id")), parse_day(data.get("day"))
    except (TypeError, ValueError):
        abort(400)
    if not day:
        abort(400)
    start, end = day_bounds(day, day)
    with _lock:
        conn = db()
        conn.execute("select id from users where id = ?", (uid,)).fetchone() or abort(404)
        old = conn.execute("select * from schedule where user_id = ? and starts_at >= ? and starts_at < ?", (uid, start, end)).fetchall()
        if old:
            for o in old:
                conn.execute("delete from schedule where id = ?", (o["id"],))
                audit(conn, actor["id"], "DELETE", "schedule", o["id"], uid, {"starts_at": [o["starts_at"], None]})
            label = ""
        else:
            s0, e0, loc = default_slot(conn, uid, day)
            cur = conn.execute("insert into schedule(user_id, location_id, starts_at, ends_at) values (?, ?, ?, ?)", (uid, loc, s0, e0))
            audit(conn, actor["id"], "INSERT", "schedule", cur.lastrowid, uid, {"starts_at": [None, s0], "ends_at": [None, e0]})
            label = month_grid(conn, day)["cells"].get((uid, day.isoformat()), "")
        conn.commit()
    if request.is_json:
        return jsonify(ok=True, on=bool(label), label=label)
    return redirect(request.referrer or url_for("me", tab="schedule", view="month", month=day.strftime("%Y-%m")))


@app.post("/schedule/dayoff")
@login_required()
def schedule_dayoff():
    """Клітинка місячної сітки в режимі «Дей-офи»: поставити або зняти дей-офф людині на день (тімлід ставить одразу, без заявки)."""
    actor = current_user()
    if actor["role"] not in DAYOFF_ROLES:
        abort(403)
    data = request.get_json(silent=True) or request.form
    try:
        uid, day = int(data.get("user_id")), parse_day(data.get("day"))
    except (TypeError, ValueError):
        abort(400)
    if not day:
        abort(400)
    with _lock:
        conn = db()
        conn.execute("select id from users where id = ?", (uid,)).fetchone() or abort(404)
        if own_record_blocked(actor, uid):
            return jsonify(ok=False, error="Свій дей-офф попросіть через «Мій графік»: погоджує інша людина")
        iso = day.isoformat()
        existing = conn.execute("select * from requests where user_id = ? and type = 'day_off'"
                                " and status in ('approved', 'pending', 'granted') and starts_on = ? and ends_on = ?",
                                (uid, iso, iso)).fetchone()
        if existing:
            conn.execute("update requests set status = 'cancelled', reviewer_id = ? where id = ?", (actor["id"], existing["id"]))
            audit(conn, actor["id"], "UPDATE", "requests", existing["id"], uid, {"status": [existing["status"], "cancelled"]})
            conn.commit()
            return jsonify(ok=True, off=True)
        other = absence_on(conn, uid, day, pending=True)
        if other:
            return jsonify(ok=False, error=f"Цей день уже зайнято: {REQUEST_TYPES[other['type']]}")
        if err := dayoff_limit_error(conn, uid, day):
            return jsonify(ok=False, error=err)
        cur = conn.execute("insert into requests(user_id, type, status, starts_on, ends_on, reviewer_id, created_at)"
                           " values (?, 'day_off', 'approved', ?, ?, ?, ?)", (uid, iso, iso, actor["id"], now()))
        apply_absence(conn, conn.execute("select * from requests where id = ?", (cur.lastrowid,)).fetchone())
        audit(conn, actor["id"], "INSERT", "requests", cur.lastrowid, uid, {"day_off": [None, iso]})
        notify(conn, uid, "Вам поставили дей-офф", iso)
        conn.commit()
    return jsonify(ok=True, off=False)


@app.post("/schedule/fill")
@login_required()
def schedule_fill():
    """Розставити всім робочі дні місяця (Пн–Пт, або й вихідні, якщо так у правилах), крім днів відсутності і вже заповнених."""
    actor = current_user()
    if actor["role"] not in DAYOFF_ROLES:
        abort(403)
    first = parse_month(request.form.get("month"))
    added = 0
    with _lock:
        conn = db()
        mg = month_grid(conn, first)
        weekends = setting("work_weekends", conn) == "1"
        for u in mg["users"]:
            for d in mg["days"]:
                if d["date"] < date.today() or (d["weekend"] and not weekends):
                    continue
                if (u["id"], d["iso"]) in mg["cells"] or (u["id"], d["iso"]) in mg["absences"]:
                    continue
                s0, e0, loc = default_slot(conn, u["id"], d["date"])
                conn.execute("insert into schedule(user_id, location_id, starts_at, ends_at) values (?, ?, ?, ?)", (u["id"], loc, s0, e0))
                added += 1
        audit(conn, actor["id"], "INSERT", "schedule", None, None, {"fill_month": [None, f"{mg['month']} ({added})"]})
        conn.commit()
    flash(f"Розставлено змін: {added}")
    return redirect(request.referrer or url_for("me", tab="schedule", view="month", month=first.strftime("%Y-%m")))


@app.post("/team/dayoff")
@login_required()
def team_dayoff():
    """Тімлід (і модератор/адмін): дозволити чи відхилити запит, дати дозвіл сам, перенести або зняти дей-офф."""
    actor = current_user()
    if actor["role"] not in DAYOFF_ROLES:
        abort(403)
    f = request.form
    action = f.get("action")
    with _lock:
        conn = db()
        expire_grants(conn)
        r = None
        if f.get("rid"):
            r = conn.execute("select * from requests where id = ? and type = 'day_off' and user_id != ?",
                             (f["rid"], actor["id"])).fetchone() or abort(404)
        if action in ("approve", "reject") and r and r["status"] == "pending":
            if action == "approve" and r["starts_on"]:
                # Заявка з конкретним днем (із кампанії) — погоджуємо саме цей день
                if not parse_day(r["starts_on"]):
                    flash("У заявці неправильна дата: відхиліть її")
                elif err := dayoff_limit_error(conn, r["user_id"], parse_day(r["starts_on"]), except_rid=r["id"]):
                    flash(err)
                else:
                    conn.execute("update requests set status = 'approved', reviewer_id = ? where id = ?", (actor["id"], r["id"]))
                    apply_absence(conn, conn.execute("select * from requests where id = ?", (r["id"],)).fetchone())
                    audit(conn, actor["id"], "UPDATE", "requests", r["id"], r["user_id"], {"status": ["pending", "approved"]})
                    notify(conn, r["user_id"], "Дей-офф погоджено", fmt_day_range(r["starts_on"]), url="/me?tab=schedule")
            elif action == "approve":
                grant_dayoff(conn, r, actor)
            else:
                conn.execute("update requests set status = 'rejected', reviewer_id = ? where id = ?", (actor["id"], r["id"]))
                audit(conn, actor["id"], "UPDATE", "requests", r["id"], r["user_id"], {"status": ["pending", "rejected"]})
                notify(conn, r["user_id"], "Дей-офф не дозволено", f.get("comment") or "", url="/me?tab=requests")
        elif action == "grant":
            uid = conn.execute("select id from users where id = ? and id != ? and status not in ('dismissed', 'pending')",
                               (f.get("user_id"), actor["id"])).fetchone() or abort(400)
            if conn.execute("select 1 from requests where user_id = ? and type = 'day_off' and status in ('pending', 'granted')",
                            (uid[0],)).fetchone():
                flash("У людини вже є запит або дозвіл на дей-офф")
            else:
                cur = conn.execute("insert into requests(user_id, type, comment, created_at) values (?, 'day_off', ?, ?)",
                                   (uid[0], f.get("comment") or None, now()))
                grant_dayoff(conn, conn.execute("select * from requests where id = ?", (cur.lastrowid,)).fetchone(), actor)
        elif action == "move" and r and r["status"] == "approved" and (move_to := parse_day(f.get("day"))) \
                and move_to >= date.today() and (err := dayoff_limit_error(conn, r["user_id"], move_to, except_rid=r["id"])):
            flash(err)
        elif action == "move" and r and r["status"] == "approved" and (move_to := parse_day(f.get("day"))) and move_to >= date.today():
            day = move_to.isoformat()
            conn.execute("update requests set starts_on = ?, ends_on = ?, reviewer_id = ? where id = ?", (day, day, actor["id"], r["id"]))
            apply_absence(conn, conn.execute("select * from requests where id = ?", (r["id"],)).fetchone())
            audit(conn, actor["id"], "UPDATE", "requests", r["id"], r["user_id"], {"day": [r["starts_on"], day]})
            notify(conn, r["user_id"], "Дей-офф перенесено", f"{r['starts_on']} → {day}")
        elif action == "set" and not r:
            # Не встиг обрати під час збору — день ставить керівник сам (17.17)
            uid = conn.execute("select id from users where id = ? and status not in ('dismissed', 'pending')", (f.get("user_id"),)).fetchone()
            day = parse_day(f.get("day"))
            if not uid or not day or day < date.today():
                flash("Оберіть людину і сьогоднішній чи майбутній день")
            elif err := dayoff_limit_error(conn, uid[0], day):
                flash(err)
            else:
                set_dayoff(conn, uid[0], day.isoformat(), actor["id"], "поставив керівник")
                notify(conn, uid[0], "Вам поставлено дей-офф", f"{day:%d.%m.%Y}")
                flash(f"Дей-офф поставлено: {day:%d.%m.%Y}")
        elif action == "cancel" and r and r["status"] in ("approved", "granted"):
            conn.execute("update requests set status = 'cancelled', reviewer_id = ? where id = ?", (actor["id"], r["id"]))
            audit(conn, actor["id"], "UPDATE", "requests", r["id"], r["user_id"], {"status": [r["status"], "cancelled"]})
            notify(conn, r["user_id"], "Дей-офф скасовано", r["starts_on"] or "дозвіл знято")
        else:
            flash("Не вдалося: перевірте дату чи стан запиту")
        conn.commit()
    return redirect(url_for("me", tab="dayoffs"))


@app.post("/dayoffs/campaign")
@login_required()
def dayoff_campaign():
    """Модератор відкриває збір заявок на дей-офф: у всіх на головному екрані з'являється кнопка «Запросити дей-офф» на DAYOFF_PICK_DAYS днів."""
    actor = current_user()
    if actor["role"] not in DAYOFF_ROLES:
        abort(403)
    with _lock:
        conn = db()
        if request.form.get("action") == "open":
            until = now() + DAYOFF_PICK_DAYS * 86400
            meta_set(conn, "dayoff_open_until", until)
            month = parse_month(request.form.get("month") or "") if request.form.get("month") else None
            meta_set(conn, "dayoff_campaign_month", (month or dayoff_campaign_month(conn)).strftime("%Y-%m"))
            meta_set(conn, "dayoff_campaign_notified", 0)
            for row in conn.execute("select id from users where status not in ('dismissed', 'pending') and id != ?", (actor["id"],)):
                notify(conn, row[0], "Збір заявок на дей-офф", f"Оберіть бажаний день до {fmt_dt(until)} на головному екрані")
            audit(conn, actor["id"], "UPDATE", "meta", None, None, {"dayoff_open_until": [None, until]})
            flash(f"Збір заявок відкрито до {fmt_dt(until)}")
        else:
            meta_set(conn, "dayoff_open_until", 0)
            audit(conn, actor["id"], "UPDATE", "meta", None, None, {"dayoff_open_until": ["open", None]})
            flash("Збір заявок закрито")
        conn.commit()
    return redirect(url_for("me", tab="dayoffs"))


@app.post("/team/dayoff/auto")
@login_required()
def team_dayoff_auto():
    """«Розставити дей-офи автоматично» (17.17): усім, хто ще без дей-оффу в місяці, без перетинів. Скільки людей
    максимум в один день — налаштування dayoff_per_day; змінює лише адмін (тут же, поруч із кнопкою)."""
    actor = current_user()
    if actor["role"] not in DAYOFF_ROLES:
        abort(403)
    month = parse_month(request.form.get("month") or "") if request.form.get("month") else None
    with _lock:
        conn = db()
        if actor["role"] == "admin" and request.form.get("per_day", "").strip():
            v = clean_setting("dayoff_per_day", request.form["per_day"])
            if v is not None and v != setting("dayoff_per_day", conn):
                audit(conn, actor["id"], "UPDATE", "settings", None, None, {"dayoff_per_day": [setting("dayoff_per_day", conn), v]})
                conn.execute("update settings set value = ? where key = 'dayoff_per_day'", (v,))
                g.pop("settings_cache", None)
                config_changed(conn)
        done, skipped = auto_dayoffs(conn, month or dayoff_campaign_month(conn), actor)
        conn.commit()
    msg = f"Поставлено дей-оффів: {len(done)}" + (": " + ", ".join(f"{n} — {d:%d.%m}" for n, d in done) if done else "")
    if skipped:
        msg += ". Не вистачило вільних днів: " + ", ".join(skipped) + " — збільште «людей в один день» або поставте вручну"
    flash(msg if done or skipped else "Усі вже мають дей-офф у цьому місяці")
    return redirect(url_for("me", tab="dayoffs"))


@app.post("/team/dayoff/bulk")
@login_required()
def team_dayoff_bulk():
    """«Розставити дей-оффи всім» на місяць (адмін): будні, не більше N людей на день, добирає до норми, не дублює."""
    actor = current_user()
    if actor["role"] != "admin":
        abort(403)
    month = parse_month(request.form.get("month") or "") if request.form.get("month") else None
    try:
        per_day = max(0, min(1000, int(request.form.get("per_day") or 2)))
    except ValueError:
        per_day = 2
    today = date.today()
    default = (today.replace(day=28) + timedelta(days=4)).replace(day=1) if today.day >= 20 else today.replace(day=1)
    with _lock:
        conn = db()
        done, short = bulk_dayoffs(conn, month or default, actor, per_day)
        conn.commit()
    ndays = sum(len(v) for v in done.values())
    msg = f"Дей-оффи розставлено: людей — {len(done)}, днів — {ndays}" if done else "Нікого розставляти: усі вже мають дей-офф у цьому місяці"
    if short:
        msg += ". Не вмістилось (немає вільних днів): " + ", ".join(short)
    flash(msg)
    return redirect(url_for("admin", tab="schedule"))


@app.post("/me/request/<int:rid>/<action>")
@login_required()
def me_request_action(rid, action):
    u = current_user()
    with _lock:
        conn = db()
        r = conn.execute("select * from requests where id = ? and status = 'pending'", (rid,)).fetchone()
        if not r:
            abort(404)
        if action == "cancel" and r["user_id"] == u["id"] and r["type"] not in ABSENCE_TYPES:
            conn.execute("update requests set status = 'cancelled' where id = ?", (rid,))
        elif action in ("accept", "decline") and r["swap_with_id"] == u["id"]:
            if action == "accept":
                conn.execute("update requests set swap_accepted = 1 where id = ?", (rid,))
                notify_staff(conn, "Обмін змінами готовий до розгляду", u["full_name"])
            else:
                conn.execute("update requests set swap_accepted = 0, status = 'rejected' where id = ?", (rid,))
            notify(conn, r["user_id"], "Колега " + ("погодився на обмін" if action == "accept" else "відмовився від обміну"))
        else:
            abort(403)
        conn.commit()
    return redirect(url_for("me", tab="requests"))


@app.post("/me/profile")
@login_required()
def me_profile():
    u = current_user()
    # Номер телефону — це логін, його змінює адміністратор
    new = {"telegram": request.form.get("telegram", "").strip(), "whatsapp": request.form.get("whatsapp", "").strip()}
    with _lock:
        conn = db()
        conn.execute("update users set telegram = ?, whatsapp = ? where id = ?", (new["telegram"], new["whatsapp"], u["id"]))
        audit(conn, u["id"], "UPDATE", "users", u["id"], u["id"], diff(dict(u), new))
        conn.commit()
    flash("Контакти збережено")
    return redirect(url_for("me", tab="profile"))


@app.post("/me/password")
@login_required()
def me_password():
    u = current_user()
    new = request.form.get("new", "")
    key = f"pw:{u['id']}"
    if _throttle.recent(key, 900)[0] >= 5:
        flash(wait_text(_throttle.recent(key, 900)[1]))
    elif not verify_password(u["password_hash"], request.form.get("current", "")):
        _throttle.add(key)
        flash("Поточний пароль неправильний")
    elif len(new) < 6:
        flash("Новий пароль закороткий (мінімум 6 символів)")
    else:
        with _lock:
            conn = db()
            conn.execute("update users set password_hash = ? where id = ?", (hash_password(new), u["id"]))
            revoke_remember(conn, u["id"])  # зміна пароля вихід на інших пристроях
            val = issue_remember(conn, u["id"], device_key(), device_name(), client_ip())
            audit(conn, u["id"], "UPDATE", "users", u["id"], u["id"], {"password": ["***", "***"]})
            conn.commit()
        flash("Пароль змінено. На інших пристроях знадобиться новий вхід")
        return set_remember_cookie(redirect(url_for("me", tab="profile")), val)
    return redirect(url_for("me", tab="profile"))


# ---------------------------------------------------------------------------
# Адмінка
# ---------------------------------------------------------------------------
# Години за сьогодні й фонд за місяць — найважча частина «Огляду» (зарплата всіх людей). Панель у терміналі
# питає їх кожні 2 с, live-сторінка — кожні 3 с: рахуємо не частіше ніж раз на 30 с, для огляду цього досить.
STATS_TTL = 30
_stats_cache = {"at": 0.0, "data": None}


def dashboard_stats(conn):
    today = date.today()
    start, end = day_bounds(today, today)
    heavy = _stats_cache["data"]
    if not heavy or time.time() - _stats_cache["at"] >= STATS_TTL:
        raw = conn.execute("select * from shifts where started_at >= ? and started_at < ?", (start, end)).fetchall()
        brk, rules = breaks_by_shift(conn, [s["id"] for s in raw]), pay_rules(conn)
        today_secs = sum(shift_stats(conn, s, rules=rules, breaks=brk.get(s["id"], []))["worked_seconds"] for s in raw)
        month = payroll(conn, today.replace(day=1), today)
        heavy = {"today_hours": round(today_secs / 3600, 1),
                 "month_total": round(sum(r["total"] for r in month), 2),
                 "month_hours": round(sum(r["hours"] for r in month), 1)}
        _stats_cache.update(at=time.time(), data=heavy)
    start = max(start, parse_int(meta_get(conn, "security_cleared_at")) or 0)  # «Очистити» (17.22): раніше — не показуємо
    return {
        **heavy,
        # лічильники для значків — завжди свіжі (вони дешеві)
        "pending": conn.execute("select count(*) from requests where status = 'pending'").fetchone()[0],
        "denied_today": conn.execute("select count(*) from conn_log where allowed = 0 and created_at >= ?", (start,)).fetchone()[0],
        "suspicious": [suspicious_row(conn, r) for r in conn.execute(
            f"select c.event, c.details, c.created_at, c.device, c.ip, u.full_name from conn_log c left join users u on u.id = c.user_id"
            f" where c.event in ({','.join('?' * len(SUSPICIOUS_EVENTS))}) and c.created_at >= ? order by c.id desc limit 5",
            (*SUSPICIOUS_EVENTS, start)).fetchall()],
    }


_live_cache = {"at": 0.0, "data": None}
_live_lock = threading.Lock()


@app.route("/api/hello")
def hello():
    """Хто тут: застосунок звіряє server_id, перш ніж надіслати cookie входу. Без входу і без сесії.
    З n (випадкове число від застосунку) і s (selector його токена «запам'ятати мене») сервер ще й доводить,
    що він справжній: proof = HMAC-SHA256(ключ — хеш токена з бази, «n:server_id»). Хеш знає лише справжній
    сервер і сам застосунок (він рахує його з токена), тож пристрій, який лише назвався тим самим server_id
    (його видно в QR), токен не отримає. Так застосунок знаходить сервер на новому IP і входить без пароля."""
    conn = db()
    sid = meta_get(conn, "server_id")
    out = {"app": "crewhub", "server_id": sid, "company": setting("company_name", conn)}
    n, sel = request.args.get("n", ""), request.args.get("s", "")
    if re.fullmatch(r"[0-9a-f]{16,64}", n) and re.fullmatch(r"[\w-]{8,64}", sel):
        row = conn.execute("select validator_hash from remember_tokens where selector = ? and expires_at > ?", (sel, now())).fetchone()
        if row:
            out["proof"] = hmac.new(row["validator_hash"].encode(), f"{n}:{sid}".encode(), hashlib.sha256).hexdigest()
    return jsonify(out)


@app.route("/health")
def health():
    """Для моніторингу і скрипта автозапуску: сервер живий, база відповідає, фонові потоки працюють."""
    try:
        db().execute("select 1").fetchone()
    except sqlite3.Error as e:
        return jsonify({"ok": False, "error": str(e)}), 503
    workers = {k: {"ok_at": int(w["ok_at"]), "error": w["error"]} for k, w in WORKERS.items()}
    problem = workers_problem()
    # Інші офіси недоступні — не привід для 503 (локальна робота не страждає), але видно тут
    sync = SYNC.status(db())
    if problem:
        return jsonify({"ok": False, "error": problem, "workers": workers, "sync": sync, "time": now()}), 503
    return jsonify({"ok": True, "time": now(), "workers": workers, "sync": sync})


def _sync_auth():
    """Спільна перевірка підпису для /sync/*: повертає (відповідь-помилка, id відправника)."""
    if request.content_length and request.content_length > _sync_mod.MAX_BODY:
        return (jsonify({"ok": False, "error": "Завеликий запит"}), 413), None
    body = request.get_data(cache=True)
    bad = SYNC.verify(db(), request.method, _sync_mod.target_of(request), body, request.headers, client_ip())
    if bad:
        return (jsonify({"ok": False, "error": bad[1]}), bad[0]), None
    return None, request.headers["X-Sync-Id"]


@app.route("/sync/push", methods=["POST"])
def sync_push():
    """Інший офіс надсилає свої зміни (17.23). Лише з підписом; записує у foreign_records, свої дані не чіпає."""
    err, sender = _sync_auth()
    if err:
        return err
    try:
        recs = (request.get_json(force=True, silent=True) or {}).get("records")
    except AttributeError:
        recs = None
    if not isinstance(recs, list):
        return jsonify({"ok": False, "error": "Немає records"}), 400
    with _lock:
        conn = db()
        ok, skipped = SYNC.apply(conn, sender, recs)
        conn.commit()
    return jsonify({"ok": True, "accepted": ok, "skipped": skipped})


@app.route("/sync/pull")
def sync_pull():
    """Інший офіс забирає наші зміни після курсора since (17.23)."""
    err, _sender = _sync_auth()
    if err:
        return err
    conn = db()
    recs, cursor, more = SYNC.changes_since(conn, max(parse_int(request.args.get("since"), 0) or 0, 0))
    return jsonify({"ok": True, "server_id": meta_get(conn, "server_id"), "records": recs, "cursor": cursor, "more": more})


@app.route("/admin/sync", methods=["POST"])
@login_required(admin=True)
def admin_sync_save():
    conn = db()
    f = request.form
    peers = [p for p in re.split(r"[\s,;]+", f.get("peers") or "") if p]
    bad = [p for p in peers if not _sync_mod.url_allowed(p.rstrip("/"))]
    if bad:
        flash("Адреса має починатися з https:// (http — лише для локальної мережі): " + ", ".join(bad[:3]))
        return redirect(url_for("admin", tab="offices"))
    secret = (f.get("secret") or "").strip()
    if secret and len(secret) < 12:
        flash("Секрет має бути не коротший за 12 символів")
        return redirect(url_for("admin", tab="offices"))
    with _lock:
        SYNC.save_conf(conn, secret=secret or None, peers=peers, every=parse_int(f.get("every"), 5) or 5, office=f.get("office") or "")
        audit(conn, current_user()["id"], "UPDATE", "sync", None, None, {"peers": [None, len(peers)]})
        conn.commit()
    if f.get("now"):
        threading.Thread(target=lambda: SYNC.step(force=True), daemon=True).start()
        flash("Синхронізацію запущено")
    else:
        flash("Налаштування синхронізації збережено")
    return redirect(url_for("admin", tab="offices"))


@app.errorhandler(OverflowError)
def _too_big(_e):
    # /admin/employee/99999999999999999999: такого id не буває, SQLite не вміщує число — це «не знайдено», а не збій
    if request.path.startswith("/api/") or request.is_json:
        return jsonify({"ok": False, "error": "Не знайдено"}), 404
    return render_template("error.html"), 404


@app.errorhandler(403)
def _forbidden(_e):
    if request.path.startswith("/api/") or request.is_json:
        return jsonify({"ok": False, "error": "Немає доступу"}), 403
    return render_template("error.html"), 403


@app.errorhandler(500)
def _server_error(e):
    # Помилка в одному запиті не валить сервер; людина бачить зрозумілий текст замість трасування
    app.logger.exception(e)
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "Помилка сервера, спробуйте ще раз"}), 500
    return render_template("error.html"), 500


@app.route("/api/live")
@login_required(staff=True)
def api_live():
    """Дані для live-моніторингу без перезавантаження сторінки. Кешуємо на 3 с: скільки б модераторів
    не тримали відкритий «Огляд», база рахує його не частіше."""
    with _live_lock:
        if time.time() - _live_cache["at"] < 3 and _live_cache["data"]:
            return jsonify(_live_cache["data"])
        data = _live_payload(db())
        _live_cache.update(at=time.time(), data=data)
    return jsonify(data)


def _live_payload(conn):
    rows = live_monitor(conn)
    out = []
    for r in rows:
        s, sc = r["shift"], r["schedule"]
        out.append({
            "id": r["user"]["id"], "name": r["user"]["full_name"], "job": r["user"]["job_title"], "photo": safe_photo(r["user"]["photo_url"]),
            "state": r["state"], "location": r["location"],
            "started_at": s["started_at"] if s else None, "worked": s["worked_seconds"] if s else None,
            "status": s["status"] if s else None, "break_paid": bool(s["open_break"]["is_paid"]) if s and s["open_break"] else False,
            "last_seen": s["last_seen_at"] if s else None, "ip": s["last_seen_ip"] if s else None,
            "sched_start": sc["starts_at"] if sc else None, "sched_end": sc["ends_at"] if sc else None,
            "seen": r["presence"]["t"] if r.get("presence") else None, "seen_ip": r["presence"]["ip"] if r.get("presence") else None,
            "why": r["presence"]["why"] if r.get("presence") else None,
            "battery": s["battery"] if s else None, "charging": bool(s["charging"]) if s else False,
            "power_lost": s["power_lost_at"] if s else None,
            "device_flag": s["device_flag"] if s else None,
            "device": shift_device(conn, s) if s else None, "start_ip": s["start_ip"] if s else None,
            "net_note": net_note(conn, s) if s else None,
            "close_note": pause_close_note(conn, s) if s and r["state"] == "wifi_lost" else None,
            "on_duty_until": s["confirmed_until"] if s else None,  # галочка «на роботі» (17.22)
        })
    counts = {k: sum(1 for r in rows if r["state"] == k) for k in LIVE_STATES}
    return {"rows": out, "counts": counts, "stats": dashboard_stats(conn), "now": now()}


@app.post("/photo/<int:uid>")
@login_required()
def upload_photo(uid):
    actor = current_user()
    if uid != actor["id"] and actor["role"] == "employee":
        abort(403)
    f = request.files.get("photo")
    if not f or not f.filename:
        flash("Оберіть фото")
    else:
        with _lock:
            conn = db()
            err = save_photo(conn, actor, uid, f)
            conn.commit()
        flash(err or "Фото оновлено")
    return redirect(request.referrer or url_for("index"))


@app.route("/avatar/<int:uid>")
@login_required()
def avatar(uid):
    # Спершу з бази (джерело правди), далі — старий файл у папці (сумісність зі старими аватарками)
    row = db().execute("select data, mime, ext from avatars where user_id = ?", (uid,)).fetchone()
    if row:
        return send_file(io.BytesIO(row["data"]), mimetype=row["mime"], max_age=86400,
                         download_name=f"avatar-{uid}.{row['ext']}")
    u = db().execute("select folder from users where id = ?", (uid,)).fetchone()
    path = avatar_file(os.path.join(PEOPLE_DIR, u["folder"])) if u and u["folder"] else None
    if not path:
        abort(404)
    return send_file(path, max_age=86400)


@app.route("/admin/employee/<int:uid>/folder.zip")
@login_required(staff=True)
def admin_employee_folder(uid):
    """Особова папка людини одним архівом."""
    import profiles
    with _lock:
        conn = db()
        u = conn.execute("select * from users where id = ?", (uid,)).fetchone() or abort(404)
        profiles.export_user(conn, uid)
        conn.commit()
        u = conn.execute("select * from users where id = ?", (uid,)).fetchone()
    buf = io.BytesIO()
    root = os.path.join(PEOPLE_DIR, u["folder"])
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in sorted(os.listdir(root)):
            if os.path.isfile(os.path.join(root, name)):
                z.write(os.path.join(root, name), f"{u['folder']}/{name}")
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"{u['folder']}.zip", mimetype="application/zip")


@app.route("/admin")
@login_required(staff=True)
def admin():
    conn = db()
    tab = request.args.get("tab", "live")
    ctx = {"tab": tab, "wa_verify": setting("whatsapp_verify", conn) == "1"}
    ctx["pending_users"] = conn.execute(
        "select u.*, (select d.name || ' · IP ' || coalesce(d.first_ip, '?') from devices d where d.user_id = u.id order by d.id limit 1)"
        " as device from users u where u.status = 'pending' order by u.id").fetchall()
    if tab in ("live", "zones") and current_user()["role"] == "admin":
        ctx["server_net"] = server_network(conn)
        ctx["active_locations"] = conn.execute("select id, name from locations where is_active = 1 order by name").fetchall()
    if tab == "live":
        ctx["blocked_count"] = len(blocked_rows(conn))
        ctx["mac_conflicts"] = mac_conflicts(conn)
        ctx["shared_macs"] = conn.execute(f"select * from shared_macs where {SHARED_ACTIVE} order by last_at desc",
                                          shared_args()).fetchall()
        ctx["rows"] = live_monitor(conn)
        ctx["counts"] = {k: sum(1 for r in ctx["rows"] if r["state"] == k)
                         for k in LIVE_STATES}
        ctx["stats"] = dashboard_stats(conn)
        ctx["week"] = hours_by_day(conn)
        if setting("lan_scan") == "1":
            import lan
            ctx["lan"] = lan.summary(conn)
            # «Це телефон…»: люди, які хоч раз заходили з телефона (є код пристрою, до якого прив'язати MAC)
            ctx["lan_people"] = conn.execute(
                "select id, full_name from users u where status not in ('dismissed', 'pending') and (exists (select 1 from devices d"
                " where d.user_id = u.id) or exists (select 1 from device_history h where h.user_id = u.id and h.phone = 1))"
                " order by full_name").fetchall()
    elif tab == "employees":
        archive = request.args.get("archive") == "1"
        ctx["archive"] = archive
        ctx["users"] = conn.execute("select u.*, l.name as location from users u left join locations l on l.id = u.location_id"
                                    " where (u.status = 'dismissed') = ? and u.status != 'pending' order by u.full_name",
                                    (archive,)).fetchall()
        ctx["locations"] = conn.execute("select * from locations order by name").fetchall()
    elif tab == "requests":
        ctx["locations"] = conn.execute("select * from locations order by name").fetchall()
        ctx["requests"] = conn.execute(
            "select r.*, u.full_name as author, w.full_name as swap_name, s.started_at as s_start, s.ended_at as s_end,"
            " sc.starts_at as sc_start, sc.ends_at as sc_end from requests r join users u on u.id = r.user_id"
            " left join users w on w.id = r.swap_with_id left join shifts s on s.id = r.shift_id"
            " left join schedule sc on sc.id = r.schedule_id"
            " order by (r.status = 'pending') desc, r.id desc limit 200").fetchall()
    elif tab == "schedule":
        ref = parse_day(request.args.get("week")) or default_week_day()
        ctx["grid"] = week_grid(conn, ref - timedelta(days=ref.weekday()), weekend=request.args.get("weekend") == "1")
        if request.args.get("view") == "month":
            ctx["mgrid"] = month_grid(conn, parse_month(request.args.get("month")))
        ctx["users"] = conn.execute("select id, full_name from users where status not in ('dismissed', 'pending') order by full_name").fetchall()
        ctx["locations"] = conn.execute("select * from locations where is_active = 1 order by name").fetchall()
    elif tab == "zones":
        locs = conn.execute("select * from locations order by name").fetchall()
        ctx["zones"] = [(l, conn.execute("select * from networks where location_id = ?", (l["id"],)).fetchall()) for l in locs]
        ctx["your_ip"] = client_ip()
        ctx["server_ip"] = get_local_ip()
        ctx["your_zone"] = match_location(conn, ctx["your_ip"])
        ctx["bind_cidr"] = suggest_cidr(ctx["your_ip"])
        url, company = server_url(), setting("company_name", conn)
        ctx["connect"] = {"url": url, "code": connect_code(url), "company": company,
                          "links": {l["id"]: connect_link(url, company, l, meta_get(conn, "server_id")) for l in locs}}
        # Телефони, які пробували почати зміну або пінгували з мереж, яких немає в жодній точці
        unknown = {}
        for c in conn.execute("select c.ip, c.created_at, u.full_name from conn_log c left join users u on u.id = c.user_id"
                              " where c.allowed = 0 and c.event in ('denied', 'heartbeat_foreign_ip') and c.ip is not null"
                              " and c.created_at > ? order by c.id desc",
                              (now() - 3 * 86400,)):
            if match_location(conn, c["ip"]):
                continue
            x = unknown.setdefault(c["ip"], {"ip": c["ip"], "cidr": suggest_cidr(c["ip"]), "who": c["full_name"],
                                             "last": c["created_at"], "count": 0})
            x["count"] += 1
        ctx["unknown"] = list(unknown.values())[:10]
    elif tab == "logs":
        ctx["block_candidates"] = block_candidates(conn)
        ctx["blocked"] = conn.execute(
            "select b.*, x.full_name as actor, o.full_name as owner from blocked_devices b left join users x on x.id = b.created_by"
            " left join users o on o.id = b.user_id order by b.id desc").fetchall()
        ctx["logs"] = conn.execute(
            "select c.*, u.full_name, l.name as location from conn_log c left join users u on u.id = c.user_id"
            " left join locations l on l.id = c.location_id order by c.id desc limit 300").fetchall()
    elif tab == "audit":
        ctx["audit"] = conn.execute(
            "select a.*, x.full_name as actor, t.full_name as target from audit a left join users x on x.id = a.actor_id"
            " left join users t on t.id = a.target_user_id order by a.id desc limit 300").fetchall()
    elif tab == "payroll":
        d_from, d_to = month_range(request.args.get("month"))
        ctx.update(nav=month_nav(d_from), month=d_from.strftime("%Y-%m"), rows=payroll(conn, d_from, d_to), d_from=d_from, d_to=d_to)
    elif tab == "summary":
        smonth, sloc = _summary_args()
        ctx.update(srows=summary_rows(conn, smonth, sloc), smonth=smonth or "", sloc=sloc or "", smonths=summary_months(conn))
    elif tab == "offices":
        om = request.args.get("month") or ""
        om = om if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", om) else date.today().strftime("%Y-%m")
        oo = request.args.get("office") or None
        if oo and not re.fullmatch(r"[0-9a-f]{16}", oo):
            oo = None
        cfg = SYNC.conf(conn)
        ctx.update(offices=SYNC.offices(conn), ooffice=oo or "", omonth=om, opay=SYNC.payroll(conn, om, oo),
                   omonthly=SYNC.monthly(conn, oo), opeople=SYNC.people(conn, oo), oschedule=SYNC.schedule(conn, oo),
                   ostatus=SYNC.status(conn), ocfg={"office": cfg["office"], "every": cfg["every"], "peers": cfg["peers"], "secret": bool(cfg["secret"])})
    elif tab == "settings":
        ctx["settings"] = {k: setting(k) for k in DEFAULT_SETTINGS}
        tok = os.environ.get("CREWHUB_WA_TOKEN") or meta_get(conn, "whatsapp_token")
        ctx["wa_token"] = ("•••• " + tok[-4:] + (" (зі змінної CREWHUB_WA_TOKEN)" if os.environ.get("CREWHUB_WA_TOKEN") else "")) if tok else None
        dd = os.environ.get("CREWHUB_DUCKDNS_TOKEN") or meta_get(conn, "duckdns_token")
        ctx["dd_token"] = ("•••• " + dd[-4:] + (" (зі змінної CREWHUB_DUCKDNS_TOKEN)" if os.environ.get("CREWHUB_DUCKDNS_TOKEN") else "")) if dd else None
        import tls
        ctx["https"] = tls.status()
        tg = telegram_token(conn)
        ctx["tg_token"] = ("•••• " + tg[-4:] + (" (зі змінної CREWHUB_TG_TOKEN)" if os.environ.get("CREWHUB_TG_TOKEN") else "")) if tg else None
        ctx["tg_bot"] = meta_get(conn, "telegram_bot")
        # У списку — і щоденні копії, і зроблені кнопкою «Завантажити зараз» (як в оригінальній версії)
        ctx.update(backups=sorted(list_backups()[:10] + list_backups(manual=True), key=lambda b: -b["mtime"]), backup_dir=BACKUP_DIR, backup_keep=BACKUP_KEEP, people_dir=PEOPLE_DIR,
                   data_dir=DATA_DIR, settings_file=SETTINGS_FILE, db_path=DB_PATH,
                   backup_mirror=backup_mirror_dir() or "", mirror_error=RECOVERED.get("mirror_error"),
                   mirror_env=bool(os.environ.get("CREWHUB_BACKUP_MIRROR")))
        import profiles
        ctx["people_warning"] = profiles.status()["warning"]
    return render_template("admin.html", **ctx)


@app.route("/admin/employee/<int:uid>")
@login_required(staff=True)
def admin_employee(uid):
    conn = db()
    u = conn.execute("select * from users where id = ?", (uid,)).fetchone() or abort(404)
    ts = timesheet(conn, uid, request.args.get("month"))
    locations = conn.execute("select * from locations order by name").fetchall()
    open_s = open_shift(conn, uid)
    temp = session.pop("temp_pw", None)
    return render_template("employee.html", u=u, temp_pw=temp[1] if temp and temp[0] == uid else None, locations=locations, today=date.today().isoformat(),
                           week=hours_by_day(conn, uid), open_shift=shift_stats(conn, open_s) if open_s else None,
                           duty_default=on_duty_until(conn, uid, now()),
                           logs=conn.execute("select * from conn_log where user_id = ? order by id desc limit 15", (uid,)).fetchall(),
                           devices=conn.execute("select * from devices where user_id = ? order by id", (uid,)).fetchall(),
                           blocked_keys={r["device_key"] for r in blocked_rows(conn) if r["device_key"]},
                           mac_conflict=[c for c in mac_conflicts(conn) if uid in c["ids"]],
                           blocked_macs={r["mac"] for r in blocked_rows(conn) if r["mac"]},
                           device_history=[{**dict(h), "owner": device_owner(conn, h["device_key"], h["fingerprint"], h["mac"], other_than=uid)}
                                           for h in conn.execute("select * from device_history h where user_id = ? and not exists"
                                                                 " (select 1 from devices d where d.user_id = h.user_id and d.device_key = h.device_key)"
                                                                 " order by last_at desc limit 20", (uid,))],
                           remember_count=conn.execute("select count(*) from remember_tokens where user_id = ?", (uid,)).fetchone()[0],
                           **ts)


@app.route("/admin/employee/<int:uid>/timesheet.csv")
@login_required(staff=True)
def admin_employee_csv(uid):
    conn = db()
    u = conn.execute("select * from users where id = ?", (uid,)).fetchone() or abort(404)
    ts = timesheet(conn, uid, request.args.get("month"))
    buf = io.StringIO()
    w = SafeCsv(buf)
    w.writerow(["Дата", "Початок", "Кінець", "Точка", "Годин", "Перерви (хв)", "Ставка", "Сума", "Примітка"])
    for s in reversed(ts["shifts"]):
        w.writerow([fmt_dt(s["started_at"])[:10], fmt_tm(s["started_at"]), fmt_tm(s["ended_at"]), s["location"] or "",
                    round(s["worked_seconds"] / 3600, 2), s["unpaid_break_seconds"] // 60, s["hourly_rate"], s["earnings"],
                    ("відредаговано " if s["is_edited"] else "") + (s["note"] or "")])
    for a in ts["adjustments"]:
        w.writerow([a["day"], "", "", "", "", "", "", a["amount"], ("Бонус: " if a["amount"] > 0 else "Штраф: ") + a["reason"]])
    for x in ts["dayoffs"]:
        w.writerow([x["day"].isoformat(), "", "", "", x["hours"], "", u["hourly_rate"], x["amount"], "Дей-офф (оплачується повний день)"])
    t = ts["totals"]
    w.writerow(["Разом", "", "", "", round(t["seconds"] / 3600, 2), "", "", t["total"], ""])
    name = f"timesheet_{u['username']}_{ts['nav']['month']}.csv"
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={name}"})


# photo_url сюди не входить: його ставить лише завантаження фото (інакше в «аватарку» можна вписати /logout
# чи адресу чужого сайту, і кожен, хто бачить список людей, мимоволі туди звертався б)
EDITABLE_USER_FIELDS = ["full_name", "job_title", "department", "location_id", "phone", "telegram", "whatsapp",
                        "hourly_rate", "hire_date", "status"]


@app.post("/admin/employee/<int:uid>")
@login_required(staff=True)
def admin_employee_save(uid):
    actor = current_user()
    f = request.form
    with _lock:
        conn = db()
        u = conn.execute("select * from users where id = ?", (uid,)).fetchone() or abort(404)
        if u["role"] == "admin" and actor["role"] != "admin" and u["id"] != actor["id"]:
            abort(403)
        if own_record_blocked(actor, uid):
            flash(OWN_RECORD_MSG + ". Свої контакти змініть у «Профілі»")
            return redirect(url_for("admin_employee", uid=uid))
        new = {k: (f.get(k, "").strip() or None) for k in EDITABLE_USER_FIELDS}
        new["hourly_rate"] = parse_amount(new["hourly_rate"] or "0")
        new["location_id"] = parse_int(new["location_id"])
        hire = new["hire_date"]
        new["hire_date"] = parse_day(hire).isoformat() if parse_day(hire) else None
        if new["hourly_rate"] is None or (hire and not new["hire_date"]):
            flash("Перевірте ставку (число від 0) і дату початку роботи")
            return redirect(url_for("admin_employee", uid=uid))
        new["full_name"] = new["full_name"] or u["full_name"]
        new["status"] = new["status"] if new["status"] in STATUSES else u["status"]
        if new["phone"]:
            new["phone"] = normalize_phone(new["phone"])
            if not new["phone"]:
                flash("Невірний номер телефону")
                return redirect(url_for("admin_employee", uid=uid))
            if phone_taken(conn, new["phone"], uid):
                flash("Цей номер уже має інший працівник")
                return redirect(url_for("admin_employee", uid=uid))
        if f.get("role") and f["role"] != u["role"]:
            if actor["role"] != "admin":
                flash("Роль змінює лише адміністратор")
                return redirect(url_for("admin_employee", uid=uid))
            new["role"] = f["role"] if f["role"] in ROLES else u["role"]
            if u["role"] == "admin" and new["role"] != "admin" and not admins_left(conn, uid):
                flash("Це єдиний адміністратор. Спершу призначте іншого адміністратора")
                return redirect(url_for("admin_employee", uid=uid))
        if (new.get("role") or u["role"]) == "admin" and new["status"] in ("dismissed", "pending") and not admins_left(conn, uid):
            flash("Це єдиний адміністратор: звільнити його не можна. Спершу призначте іншого адміністратора")
            return redirect(url_for("admin_employee", uid=uid))
        if f.get("password") and len(f["password"]) < 6:
            flash("Пароль має бути не коротший за 6 символів")
            return redirect(url_for("admin_employee", uid=uid))
        if f.get("password"):
            # Пароль, який задав хтось інший, — тимчасовий: при вході людина задасть свій
            conn.execute("update users set password_hash = ?, must_change_password = 1 where id = ?",
                         (hash_password(f["password"]), uid))
        changes = diff(dict(u), new)
        if f.get("password"):
            changes["password"] = ["***", "***"]
        follow_phone(conn, u, new["phone"])
        sets = ", ".join(f"{k} = ?" for k in new)
        conn.execute(f"update users set {sets} where id = ?", (*new.values(), uid))
        if new["status"] == "dismissed" or f.get("password"):
            revoke_remember(conn, uid)  # звільнення чи новий пароль → постійний вхід відкликається
        if new["status"] == "dismissed" and (s_open := open_shift(conn, uid)):
            # Звільнений не працює: відкрита зміна закривається часом останнього підтвердженого пінгу
            close_shift(conn, s_open["id"], s_open["last_seen_at"], "dismissed")
            changes["shift"] = [s_open["id"], "закрито при звільненні"]
        if changes:
            audit(conn, actor["id"], "UPDATE", "users", uid, uid, changes)
        conn.commit()
    flash("Збережено. Зміни записано в журнал аудиту")
    return redirect(url_for("admin_employee", uid=uid))


@app.post("/admin/employee/new")
@login_required(staff=True)
def admin_employee_new():
    f = request.form
    phone = normalize_phone(f.get("phone"))
    if not phone or len(f.get("password", "")) < 6 or not f.get("full_name", "").strip():
        flash("Вкажіть ПІБ, правильний номер телефону і пароль від 6 символів")
        return redirect(url_for("admin", tab="employees"))
    with _lock:
        conn = db()
        if phone_taken(conn, phone):
            flash(f"Номер {format_phone(phone)} уже зареєстровано")
            return redirect(url_for("admin", tab="employees"))
        rate = parse_amount(f.get("hourly_rate") or setting("default_hourly_rate", conn))
        hire = parse_day(f.get("hire_date"))
        if rate is None or (f.get("hire_date") and not hire):
            flash("Перевірте ставку (число від 0) і дату початку роботи")
            return redirect(url_for("admin", tab="employees"))
        try:
            role = f.get("role") if f.get("role") in ROLES and current_user()["role"] == "admin" else "employee"
            cur = conn.execute("insert into users(username, password_hash, full_name, job_title, hourly_rate, hire_date, location_id,"
                               " phone, role, must_change_password) values (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                               (free_username(conn, phone), hash_password(f["password"]), f["full_name"].strip(), f.get("job_title") or None,
                                rate, hire.isoformat() if hire else None, parse_int(f.get("location_id")), phone, role))
        except sqlite3.IntegrityError:
            flash("Цей номер уже зареєстровано")
            return redirect(url_for("admin", tab="employees"))
        username = phone
        audit(conn, current_user()["id"], "INSERT", "users", cur.lastrowid, cur.lastrowid,
              {"username": [None, username], "full_name": [None, f["full_name"].strip()]})
        conn.commit()
    flash(f"Працівника {f['full_name']} додано")
    return redirect(url_for("admin_employee", uid=cur.lastrowid))


def admins_left(conn, except_id):
    """Скільки ще діючих адміністраторів, крім except_id (звільнені й непідтверджені не рахуються)."""
    return conn.execute("select count(*) from users where role = 'admin' and status not in ('dismissed', 'pending') and id != ?",
                        (except_id,)).fetchone()[0]


@app.post("/admin/employee/<int:uid>/role")
@login_required(admin=True)
def admin_employee_role(uid):
    """Адмін сам вирішує, хто адміністратор, модератор чи працівник (швидкий вибір у списку людей)."""
    role = request.form.get("role") or (request.get_json(silent=True) or {}).get("role")
    wants_json = request.is_json or request.headers.get("X-CrewHub-Nav")
    with _lock:
        conn = db()
        u = conn.execute("select * from users where id = ?", (uid,)).fetchone() or abort(404)
        err = None
        if role not in ROLES:
            err = "Невідома роль"
        elif u["role"] == "admin" and role != "admin" and not admins_left(conn, uid):
            err = "Це єдиний адміністратор. Спершу призначте іншого адміністратора"
        if err:
            if wants_json:
                return jsonify({"ok": False, "error": err, "role": u["role"]})
            flash(err)
            return redirect(url_for("admin", tab="employees"))
        if role != u["role"]:
            conn.execute("update users set role = ? where id = ?", (role, uid))
            audit(conn, current_user()["id"], "UPDATE", "users", uid, uid, {"role": [u["role"], role]})
            notify(conn, uid, "Вашу роль змінено", f"Тепер ви: {ROLES[role]}")
            conn.commit()
    msg = f"{u['full_name']}: {ROLES[role]}"
    if wants_json:
        return jsonify({"ok": True, "role": role, "message": msg})
    flash(msg)
    return redirect(url_for("admin", tab="employees"))


@app.post("/admin/registration/<int:uid>/<decision>")
@login_required(staff=True)
def admin_registration(uid, decision):
    actor = current_user()
    with _lock:
        conn = db()
        u = conn.execute("select * from users where id = ? and status = 'pending'", (uid,)).fetchone() or abort(404)
        if decision == "approve":
            f = request.form
            rate = parse_amount(f.get("hourly_rate") or setting("default_hourly_rate", conn))
            if rate is None:
                flash("Ставка має бути числом від 0")
                return redirect(request.referrer or url_for("admin", tab="requests"))
            loc = parse_int(f.get("location_id"))
            role = f.get("role") if f.get("role") in ROLES and actor["role"] == "admin" else "employee"
            conn.execute("update users set status = 'active', hourly_rate = ?, location_id = ?, job_title = ?, hire_date = ?, role = ?"
                         " where id = ?", (rate, loc, f.get("job_title") or None, date.today().isoformat(), role, uid))
            audit(conn, actor["id"], "UPDATE", "users", uid, uid,
                  {"status": ["pending", "active"], "hourly_rate": [None, rate], "role": [None, role]})
            notify(conn, uid, "Акаунт підтверджено", "Ласкаво просимо в команду!")
            flash(f"{u['full_name']} тепер у команді")
        else:
            conn.execute("delete from users where id = ?", (uid,))
            audit(conn, actor["id"], "DELETE", "users", uid, None, {"registration": [f"{u['full_name']} {format_phone(u['phone'])}", None]})
            flash("Реєстрацію відхилено")
        conn.commit()
    return redirect(request.referrer or url_for("admin", tab="requests"))


@app.post("/admin/employee/<int:uid>/reset_password")
@login_required(admin=True)
def admin_reset_password(uid):
    actor = current_user()
    pw = temp_password()
    with _lock:
        conn = db()
        u = conn.execute("select * from users where id = ?", (uid,)).fetchone() or abort(404)
        conn.execute("update users set password_hash = ?, must_change_password = 1 where id = ?", (hash_password(pw), uid))
        revoke_remember(conn, uid)  # старі токени «запам'ятати мене» більше не діють
        audit(conn, actor["id"], "UPDATE", "users", uid, uid, {"password": ["***", "скинуто адміністратором"]})
        conn.commit()
    session["temp_pw"] = [uid, pw]  # покажемо один раз на картці працівника
    return redirect(url_for("admin_employee", uid=uid))


@app.post("/admin/employee/<int:uid>/delete")
@login_required(admin=True)
def admin_employee_delete(uid):
    actor = current_user()
    if uid == actor["id"]:
        flash("Не можна видалити власний акаунт")
        return redirect(url_for("admin_employee", uid=uid))
    with _lock:
        conn = db()
        u = conn.execute("select * from users where id = ?", (uid,)).fetchone() or abort(404)
        if u["role"] == "admin" and not admins_left(conn, uid):
            flash("Це останній адміністратор, його не можна видалити")
            return redirect(url_for("admin_employee", uid=uid))
        shifts = delete_user(conn, u, actor["id"])
        conn.commit()
    flash(f"Акаунт {u['full_name']} видалено разом з {shifts} змінами")
    return redirect(url_for("admin", tab="employees"))


def delete_user(conn, u, actor_id, via_folder=False):
    """Видаляє акаунт з усіма змінами. Особова папка переїжджає в backups/видалені (на випадок помилки);
    якщо людину видалили саме видаленням папки, її вже немає. Повертає кількість змін."""
    uid = u["id"]
    shifts = conn.execute("select count(*) from shifts where user_id = ?", (uid,)).fetchone()[0]
    conn.execute("update requests set swap_with_id = null where swap_with_id = ?", (uid,))
    conn.execute("delete from users where id = ?", (uid,))
    conn.execute("delete from notifications where user_id = ?", (uid,))
    conn.execute("delete from dirty_users where user_id = ?", (uid,))
    audit(conn, actor_id, "DELETE", "users", uid, None,
          {"full_name": [u["full_name"], None], "phone": [format_phone(u["phone"]), None], "shifts": [shifts, None],
           **({"folder": [u["folder"], "папку видалено"]} if via_folder else {})})
    if u["photo_url"] and u["photo_url"].startswith("/static/uploads/"):
        try:
            os.remove(os.path.join(UPLOAD_DIR, os.path.basename(u["photo_url"])))
        except OSError:
            pass
    if not via_folder and u["folder"] and os.path.isdir(os.path.join(PEOPLE_DIR, u["folder"])):
        trash = os.path.join(BACKUP_DIR, "видалені", f"{u['folder']} {datetime.now():%Y-%m-%d %H%M}")
        os.makedirs(os.path.dirname(trash), exist_ok=True)
        import shutil
        shutil.move(os.path.join(PEOPLE_DIR, u["folder"]), trash)
    return shifts


@app.post("/admin/rates")
@login_required(admin=True)
def admin_rates():
    """Загальна ставка: зберігається для нових працівників і за бажанням застосовується до всіх."""
    actor = current_user()
    rate = parse_amount(request.form.get("rate"))
    if rate is None:
        flash("Вкажіть ставку числом від 0")
        return redirect(request.referrer or url_for("admin", tab="employees"))
    rate = round(rate, 2)
    scope = request.form.get("scope", "default")  # default | all | employees
    with _lock:
        conn = db()
        old = setting("default_hourly_rate", conn)
        conn.execute("update settings set value = ? where key = 'default_hourly_rate'", (num_text(rate),))
        g.pop("settings_cache", None)
        audit(conn, actor["id"], "UPDATE", "settings", None, None, {"default_hourly_rate": [old, num_text(rate)]})
        changed = 0
        if scope in ("all", "employees"):
            roles = ("employee", "teamlead") if scope == "employees" else ("employee", "teamlead", "moderator")
            for u in conn.execute(f"select id, hourly_rate from users where role in ({','.join('?' * len(roles))})"
                                  " and status not in ('dismissed', 'pending') and hourly_rate != ?", (*roles, rate)).fetchall():
                conn.execute("update users set hourly_rate = ? where id = ?", (rate, u["id"]))
                audit(conn, actor["id"], "UPDATE", "users", u["id"], u["id"], {"hourly_rate": [u["hourly_rate"], rate]})
                changed += 1
        conn.commit()
        config_changed(conn)
    flash(f"Загальна ставка {rate} {setting('currency')}/год" + (f", оновлено працівників: {changed}. Відкриті зміни дорахуються за старою ставкою"
                                                               if scope != "default" else ". Її отримають нові працівники"))
    return redirect(request.referrer or url_for("admin", tab="employees"))


@app.post("/admin/shift/save")
@login_required(staff=True)
def admin_shift_save():
    """Ручне редагування або додавання зміни модератором (з аудитом)."""
    actor = current_user()
    f = request.form
    uid = parse_int(f.get("user_id")) or abort(400)
    start, end = parse_dtinput(f.get("started_at")), parse_dtinput(f.get("ended_at"))
    if not start or (end is not None and end < start):
        flash("Перевірте початок і кінець зміни")
        return redirect(url_for("admin_employee", uid=uid))
    if own_record_blocked(actor, uid):
        flash(OWN_RECORD_MSG)
        return redirect(url_for("admin_employee", uid=uid))
    with _lock:
        conn = db()
        user = conn.execute("select * from users where id = ?", (uid,)).fetchone() or abort(404)
        rate = parse_amount(f["hourly_rate"]) if f.get("hourly_rate") else user["hourly_rate"]
        if rate is None:
            flash("Ставка має бути числом від 0")
            return redirect(url_for("admin_employee", uid=uid))
        if f.get("shift_id"):
            s = conn.execute("select * from shifts where id = ? and user_id = ?", (f["shift_id"], uid)).fetchone() or abort(404)
            if end is None and s["status"] == "closed":
                flash("Перевірте початок і кінець зміни")
                return redirect(url_for("admin_employee", uid=uid))
            note = f.get("note") or s["note"]
            new = {"started_at": start, "ended_at": end, "hourly_rate": rate, "note": note}
            if end is not None:
                conn.execute("update breaks set ended_at = min(coalesce(ended_at, ?), ?) where shift_id = ?", (end, end, s["id"]))
                conn.execute("update shifts set started_at = ?, ended_at = ?, hourly_rate = ?, note = ?, status = 'closed',"
                             " close_reason = coalesce(close_reason, 'moderator'), is_edited = 1 where id = ?",
                             (start, end, rate, note, s["id"]))
            else:
                conn.execute("update shifts set started_at = ?, hourly_rate = ?, note = ?, is_edited = 1 where id = ?",
                             (start, rate, note, s["id"]))
            audit(conn, actor["id"], "UPDATE", "shifts", s["id"], uid, diff(dict(s), new))
        else:
            if end is None:
                flash("Перевірте початок і кінець зміни")
                return redirect(url_for("admin_employee", uid=uid))
            cur = conn.execute("insert into shifts(user_id, location_id, started_at, ended_at, status, close_reason, hourly_rate,"
                               " last_seen_at, is_edited, note) values (?, ?, ?, ?, 'closed', 'moderator', ?, ?, 1, ?)",
                               (uid, user["location_id"], start, end, rate, end, f.get("note")))
            audit(conn, actor["id"], "INSERT", "shifts", cur.lastrowid, uid,
                  {"started_at": [None, start], "ended_at": [None, end], "hourly_rate": [None, rate]})
        conn.commit()
    flash("Зміну збережено")
    return redirect(url_for("admin_employee", uid=uid))


def on_duty_until(conn, uid, t, raw=None):
    """До котрої діє галочка «на роботі»: час «до котрої» з форми (ГГ:ХХ сьогодні; уже минув — завтра, нічна зміна)
    або кінець робочого часу за графіком людини (work_window). None — графіка зараз немає і час не вказано."""
    raw = (raw or "").strip()
    if raw:
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", raw)
        if not m or int(m[1]) > 23 or int(m[2]) > 59:
            return None
        d = datetime.fromtimestamp(t).replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
        if d.timestamp() <= t:
            d += timedelta(days=1)
        return int(d.timestamp())
    w = work_window(conn, uid, t)
    return w[1] if w and w[1] > t else None


@app.post("/admin/shift/on_duty")
@login_required(staff=True)
def admin_shift_on_duty():
    """Галочка «Працівник на роботі» (17.22): поки стоїть, сервер не ставить зміну на паузу й не закриває через тишу чи
    втрату Wi-Fi, а закриває рівно в кінець робочого часу. Зміни немає — відкриває її з галочкою. Зняти — звичайна логіка."""
    actor = current_user()
    f = request.form
    uid = parse_int(f.get("user_id")) or abort(400)
    back = redirect(_safe_back(url_for("admin_employee", uid=uid)))
    if own_record_blocked(actor, uid):
        flash(OWN_RECORD_MSG)
        return back
    on = f.get("on") == "1"
    t = now()
    hm = lambda x: f"{datetime.fromtimestamp(x):%H:%M}"  # noqa: E731
    with _lock:
        conn = db()
        user = conn.execute("select * from users where id = ?", (uid,)).fetchone() or abort(404)
        s = open_shift(conn, uid)
        if not on:
            if not on_duty(s):
                return back
            conn.execute("update shifts set confirmed_by = null, confirmed_at = null, confirmed_until = null,"
                         " last_seen_at = max(last_seen_at, ?) where id = ?", (t, s["id"]))  # до цієї миті людина була на роботі
            audit(conn, actor["id"], "UPDATE", "shifts", s["id"], uid, {"на роботі": [f"до {hm(s['confirmed_until'])}", None]})
            log_clock(conn, uid, s["id"], "on_duty_unset", None, s["location_id"], True, None, {"керівник": actor["full_name"]})
            conn.commit()
            flash("Галочку «на роботі» знято: далі зміна йде за звичайними правилами Wi-Fi")
            return back
        until = on_duty_until(conn, uid, t, f.get("until"))
        if until is None:
            flash("На сьогодні графіка немає (чи робочий час уже скінчився) — вкажіть, до котрої людина на роботі")
            return back
        start = s["started_at"] if s else t
        if until - start > setting_int("max_shift_hours", conn) * 3600:
            flash(f"Зміна вийде довшою за {setting_int('max_shift_hours', conn)} год — перевірте час «до котрої»")
            return back
        if not s:
            if user["status"] != "active":
                flash("Статус працівника не дозволяє почати зміну")
                return back
            loc = user["location_id"] or (conn.execute("select id from locations where is_active = 1 order by id limit 1").fetchone() or [None])[0]
            try:
                cur = conn.execute("insert into shifts(user_id, location_id, started_at, hourly_rate, last_seen_at, note, is_edited)"
                                   " values (?, ?, ?, ?, ?, ?, 1)", (uid, loc, t, user["hourly_rate"], t, "відкрив керівник: на роботі"))
            except sqlite3.IntegrityError:  # зміну щойно відкрив інший запит
                pass
            else:
                audit(conn, actor["id"], "INSERT", "shifts", cur.lastrowid, uid, {"started_at": [None, t], "на роботі": [None, f"до {hm(until)}"]})
                log_clock(conn, uid, cur.lastrowid, "start", None, loc, True, None, {"керівник": actor["full_name"]})
            s = open_shift(conn, uid)
        # Пауза через Wi-Fi знімається: керівник підтверджує, що людина весь час на роботі (обід чи пауза лишаються)
        gone = conn.execute("select started_at from breaks where shift_id = ? and kind = 'wifi_loss' and ended_at is null", (s["id"],)).fetchone()
        conn.execute("delete from breaks where shift_id = ? and kind = 'wifi_loss' and ended_at is null", (s["id"],))
        if gone and not conn.execute("select 1 from breaks where shift_id = ? and ended_at is null", (s["id"],)).fetchone():
            conn.execute("update shifts set status = 'active' where id = ?", (s["id"],))
        old = f"до {hm(s['confirmed_until'])}" if on_duty(s) else None
        conn.execute("update shifts set confirmed_by = ?, confirmed_at = ?, confirmed_until = ?, power_lost_at = null where id = ?",
                     (actor["id"], t, until, s["id"]))
        audit(conn, actor["id"], "UPDATE", "shifts", s["id"], uid,
              {"на роботі": [old, f"до {hm(until)}"], **({"пауза Wi-Fi з": [hm(gone[0]), None]} if gone else {})})
        log_clock(conn, uid, s["id"], "on_duty_set", None, s["location_id"], True, None,
                  {"керівник": actor["full_name"], "до": hm(until), **({"знято паузу Wi-Fi з": hm(gone[0])} if gone else {})})
        notify(conn, uid, "Керівник підтвердив: ви на роботі", f"Зміна триває до {hm(until)} без перевірки Wi-Fi")
        conn.commit()
    flash(f"Позначено «на роботі» до {hm(until)}: зміна не стане на паузу і закриється сама о {hm(until)}")
    return back


@app.post("/admin/adjustment")
@login_required(staff=True)
def admin_adjustment():
    f = request.form
    uid = parse_int(f.get("user_id")) or abort(400)
    day = (parse_day(f.get("day")) or date.today()).isoformat()
    reason = f.get("reason", "").strip()
    value = abs(_number(f.get("amount") or "0") or 0)
    if value > (1000 if f.get("unit") == "pct" else 10_000_000):
        value = 0
    if not value or not reason:
        flash("Вкажіть суму і причину")
        return redirect(url_for("admin_employee", uid=uid))
    if own_record_blocked(current_user(), uid):
        flash(OWN_RECORD_MSG)
        return redirect(url_for("admin_employee", uid=uid))
    with _lock:
        conn = db()
        conn.execute("select 1 from users where id = ?", (uid,)).fetchone() or abort(404)
        # Відсоток рахується від заробітку людини за той місяць, у якому стоїть бонус (години + дей-офи, без інших бонусів/штрафів).
        if f.get("unit") == "pct":
            md = parse_day(day) or date.today()
            m_end = (md.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(days=1)
            row = payroll(conn, md.replace(day=1), m_end, uid)
            base = round((row[0]["earned"] + row[0]["dayoff"]) if row else 0, 2)
            amount = round(base * value / 100, 2)
            if not amount:
                flash("Відсоток не нараховано: у людини ще немає заробітку за цей місяць")
                return redirect(url_for("admin_employee", uid=uid))
            reason = f"{value:g}% від заробітку ({base:g}): {reason}"
        else:
            amount = value
        if f.get("kind") == "penalty":
            amount = -amount
        cur = conn.execute("insert into adjustments(user_id, amount, reason, day, created_by, created_at) values (?, ?, ?, ?, ?, ?)",
                           (uid, amount, reason, day, current_user()["id"], now()))
        audit(conn, current_user()["id"], "INSERT", "adjustments", cur.lastrowid, uid,
              {"amount": [None, amount], "reason": [None, reason]})
        notify(conn, uid, "Вам виписано штраф" if amount < 0 else "Вам нараховано бонус",
               f"{fmt_money(abs(amount))} за {fmt_day_range(day)}: {reason}", url="/me?tab=timesheet")
        conn.commit()
    return redirect(url_for("admin_employee", uid=uid))


@app.post("/admin/adjustment/<int:aid>/delete")
@login_required(staff=True)
def admin_adjustment_delete(aid):
    """Скасувати (видалити) помилково доданий бонус або штраф."""
    with _lock:
        conn = db()
        a = conn.execute("select * from adjustments where id = ?", (aid,)).fetchone() or abort(404)
        if own_record_blocked(current_user(), a["user_id"]):
            flash(OWN_RECORD_MSG)
            return redirect(url_for("admin_employee", uid=a["user_id"]))
        conn.execute("delete from adjustments where id = ?", (aid,))
        audit(conn, current_user()["id"], "DELETE", "adjustments", aid, a["user_id"],
              {"amount": [a["amount"], None], "reason": [a["reason"], None]})
        notify(conn, a["user_id"], "Штраф скасовано" if a["amount"] < 0 else "Бонус скасовано",
               f"{fmt_money(abs(a['amount']))}: {a['reason']}", url="/me?tab=timesheet")
        conn.commit()
    flash("Скасовано")
    return redirect(url_for("admin_employee", uid=a["user_id"]))


@app.post("/admin/request/<int:rid>/<decision>")
@login_required(staff=True)
def admin_request(rid, decision):
    actor = current_user()
    approve = decision == "approve"
    with _lock:
        conn = db()
        r = conn.execute("select * from requests where id = ? and status = 'pending'", (rid,)).fetchone() or abort(404)
        if own_record_blocked(actor, r["user_id"]):
            flash(OWN_RECORD_MSG)
            return redirect(url_for("admin", tab="requests"))
        if approve:
            if r["type"] == "time_edit":
                s = conn.execute("select * from shifts where id = ?", (r["shift_id"],)).fetchone()
                end = r["proposed_end"] or s["ended_at"]
                if end:
                    conn.execute("update breaks set ended_at = min(coalesce(ended_at, ?), ?) where shift_id = ?", (end, end, s["id"]))
                    conn.execute("update shifts set started_at = ?, ended_at = ?, status = 'closed',"
                                 " close_reason = coalesce(close_reason, 'moderator'), is_edited = 1 where id = ?",
                                 (r["proposed_start"], end, s["id"]))
                else:
                    conn.execute("update shifts set started_at = ?, is_edited = 1 where id = ?", (r["proposed_start"], s["id"]))
                audit(conn, actor["id"], "UPDATE", "shifts", s["id"], r["user_id"],
                      diff(dict(s), {"started_at": r["proposed_start"], "ended_at": end}) | {"request": [None, rid]})
            elif r["type"] == "shift_swap":
                if r["swap_accepted"] != 1:
                    flash("Колега ще не погодився на обмін")
                    return redirect(url_for("admin", tab="requests"))
                conn.execute("update schedule set user_id = ? where id = ?", (r["swap_with_id"], r["schedule_id"]))
                audit(conn, actor["id"], "UPDATE", "schedule", r["schedule_id"], r["user_id"], {"user_id": [r["user_id"], r["swap_with_id"]]})
            elif r["type"] == "shift_add":
                who = conn.execute("select * from users where id = ?", (r["user_id"],)).fetchone()
                cur = conn.execute("insert into shifts(user_id, location_id, started_at, ended_at, status, close_reason, hourly_rate,"
                                   " last_seen_at, is_edited, note) values (?, ?, ?, ?, 'closed', 'moderator', ?, ?, 1, ?)",
                                   (who["id"], who["location_id"], r["proposed_start"], r["proposed_end"], who["hourly_rate"],
                                    r["proposed_end"], "Пропущена зміна: " + (r["comment"] or "")))
                audit(conn, actor["id"], "INSERT", "shifts", cur.lastrowid, who["id"],
                      {"started_at": [None, r["proposed_start"]], "ended_at": [None, r["proposed_end"]], "request": [None, rid]})
            elif r["type"] == "day_off" and not r["starts_on"]:
                grant_dayoff(conn, r, actor, request.form.get("comment", "").strip() or None)
                conn.commit()
                return redirect(request.referrer or url_for("admin", tab="requests"))
            else:
                a, b = parse_day(r["starts_on"]), parse_day(r["ends_on"])
                if not a or not b:
                    flash("У запиті неправильні дати: відхиліть його, людина подасть новий")
                    return redirect(url_for("admin", tab="requests"))
                if r["type"] == "day_off" and (err := dayoff_limit_error(conn, r["user_id"], a, b, except_rid=r["id"])):
                    flash(err)
                    return redirect(url_for("admin", tab="requests"))
                apply_absence(conn, r)
        comment = request.form.get("comment", "").strip() or None
        conn.execute("update requests set status = ?, reviewer_id = ?, review_comment = ? where id = ?",
                     ("approved" if approve else "rejected", actor["id"], comment, rid))
        audit(conn, actor["id"], "UPDATE", "requests", rid, r["user_id"], {"status": ["pending", "approved" if approve else "rejected"]})
        what = REQUEST_TYPES[r["type"]]
        if r["type"] in ABSENCE_TYPES and r["starts_on"]:
            what += f" {fmt_day_range(r['starts_on'], r['ends_on'])}"
        notify(conn, r["user_id"], "Запит схвалено" if approve else "Запит відхилено",
               what + (f". {comment}" if comment else ""), url="/me?tab=requests")
        conn.commit()
    return redirect(url_for("admin", tab="requests"))


@app.post("/admin/absence")
@login_required(staff=True)
def admin_absence():
    """Модератор сам позначає лікарняний, дей-офф чи відпустку (одразу схвалено) або знімає позначку."""
    actor = current_user()
    f = request.form
    back = {"tab": "schedule", "week": f.get("week"), "weekend": f.get("weekend") or None}
    with _lock:
        conn = db()
        if f.get("cancel_id"):
            r = conn.execute(f"select * from requests where id = ? and type in {ABSENCE_TYPES}", (f["cancel_id"],)).fetchone() or abort(404)
            if own_record_blocked(actor, r["user_id"]):
                flash(OWN_RECORD_MSG)
                return redirect(url_for("admin", **back))
            conn.execute("update requests set status = 'cancelled', reviewer_id = ? where id = ?", (actor["id"], r["id"]))
            audit(conn, actor["id"], "UPDATE", "requests", r["id"], r["user_id"], {"status": [r["status"], "cancelled"]})
            notify(conn, r["user_id"], "Відсутність знято", f"{REQUEST_TYPES[r['type']]}: {r['starts_on']} – {r['ends_on']}")
        else:
            s, e = absence_dates(f)
            uid = parse_int(f.get("user_id"))
            if f.get("type") not in ABSENCE_TYPES or not s or not uid:
                flash("Вкажіть тип і правильні дати (не довше року)")
                return redirect(url_for("admin", **back))
            if own_record_blocked(actor, uid):
                flash(OWN_RECORD_MSG)
                return redirect(url_for("admin", **back))
            if f["type"] == "day_off" and (err := dayoff_limit_error(conn, uid, date.fromisoformat(s), date.fromisoformat(e))):
                flash(err)
                return redirect(url_for("admin", **back))
            cur = conn.execute("insert into requests(user_id, type, status, starts_on, ends_on, comment, reviewer_id, created_at)"
                               " values (?, ?, 'approved', ?, ?, ?, ?, ?)", (uid, f["type"], s, e, f.get("comment") or None, actor["id"], now()))
            apply_absence(conn, conn.execute("select * from requests where id = ?", (cur.lastrowid,)).fetchone())
            audit(conn, actor["id"], "INSERT", "requests", cur.lastrowid, uid, {"type": [None, f["type"]], "dates": [None, f"{s} – {e}"]})
            notify(conn, uid, REQUEST_TYPES[f["type"]] + " позначено", f"{s} – {e}")
        conn.commit()
    return redirect(url_for("admin", **back))


@app.post("/admin/schedule")
@login_required(staff=True)
def admin_schedule():
    f = request.form
    with _lock:
        conn = db()
        if f.get("action") == "copy_week":
            # Копіює графік попереднього тижня на поточний (без дублікатів)
            monday = parse_day(f.get("week"))
            if not monday:
                flash("Невірний тиждень")
                return redirect(url_for("admin", tab="schedule"))
            monday -= timedelta(days=monday.weekday())
            start, end = day_bounds(monday - timedelta(days=7), monday - timedelta(days=1))
            copied = 0
            for sc in conn.execute("select * from schedule where starts_at >= ? and starts_at < ?", (start, end)).fetchall():
                ns, ne = shift_days(sc["starts_at"], 7), shift_days(sc["ends_at"], 7)
                if not conn.execute("select 1 from schedule where user_id = ? and starts_at = ?", (sc["user_id"], ns)).fetchone():
                    conn.execute("insert into schedule(user_id, location_id, starts_at, ends_at, note) values (?, ?, ?, ?, ?)",
                                 (sc["user_id"], sc["location_id"], ns, ne, sc["note"]))
                    copied += 1
            audit(conn, current_user()["id"], "INSERT", "schedule", None, None, {"copy_week": [None, f"{monday} ({copied})"]})
            conn.commit()
            flash(f"Скопійовано змін: {copied}")
            return redirect(url_for("admin", tab="schedule", week=f["week"]))
        if f.get("delete_id"):
            old = conn.execute("select * from schedule where id = ?", (f["delete_id"],)).fetchone()
            if old:
                conn.execute("delete from schedule where id = ?", (old["id"],))
                audit(conn, current_user()["id"], "DELETE", "schedule", old["id"], old["user_id"],
                      {"starts_at": [old["starts_at"], None], "ends_at": [old["ends_at"], None]})
        else:
            start, end = parse_dtinput(f.get("starts_at")), parse_dtinput(f.get("ends_at"))
            uid, loc = parse_int(f.get("user_id")), parse_int(f.get("location_id"))
            if not start or not end or end <= start or end - start > 24 * 3600 or not uid:
                flash("Перевірте людину і час зміни (до 24 год)")
                return redirect(url_for("admin", tab="schedule", week=f.get("week")))
            if not conn.execute("select 1 from users where id = ?", (uid,)).fetchone():
                abort(404)
            cur = conn.execute("insert into schedule(user_id, location_id, starts_at, ends_at, note) values (?, ?, ?, ?, ?)",
                               (uid, loc, start, end, f.get("note") or None))
            audit(conn, current_user()["id"], "INSERT", "schedule", cur.lastrowid, uid,
                  {"starts_at": [None, start], "ends_at": [None, end]})
        conn.commit()
    return redirect(url_for("admin", tab="schedule", week=f.get("week")))


@app.post("/admin/lan/assign")
@login_required(staff=True)
def admin_lan_assign():
    """«Це телефон…» у «Пристроях у мережі»: невідомий пристрій — телефон людини (iPhone змінив MAC, а сайт не відкривав).
    Далі сервер бачить його в мережі сам: автозміна і зміна, що йде, — без відкритого CrewHub (17.15)."""
    mac = (request.form.get("mac") or "").strip().lower().replace("-", ":")
    uid = parse_int(request.form.get("user_id"))
    back = url_for("admin", tab="live") + "#lan"
    if not MAC_RE.fullmatch(mac) or not uid:
        flash("Виберіть людину")
        return redirect(back)
    with _lock:
        conn = db()
        u = conn.execute("select full_name from users where id = ? and status != 'dismissed'", (uid,)).fetchone()
        row = conn.execute("select ip from lan_devices where mac = ?", (mac,)).fetchone()
        key = u and assign_mac(conn, uid, mac, "вручну", row["ip"] if row else None)
        if key:
            audit(conn, current_user()["id"], "UPDATE", "devices", None, uid, {"MAC телефона": [None, mac]})
        conn.commit()
    if mac in shared_macs():
        flash(f"MAC {mac} спільний (роутер чи підсилювач) — за ним кілька телефонів, приписати його одній людині не можна")
    elif not key:
        flash("Ця людина ще жодного разу не заходила в CrewHub з телефона — хай увійде один раз, тоді телефон можна вказати")
    else:
        flash(f"Пристрій {mac} — телефон: {u['full_name']}. Сервер бачитиме його в мережі сам, без відкритого CrewHub")
    return redirect(back)


@app.post("/admin/lan/scan")
@login_required(staff=True)
def admin_lan_scan():
    """«Сканувати зараз» у блоці «Пристрої в мережі» (інакше сканування — раз на 5 хв у фоні)."""
    import lan
    found = lan.scan()
    flash(f"У мережі зараз пристроїв: {found}" if not lan._state["error"] else f"Пошук пристроїв: {lan._state['error']}")
    return redirect(url_for("admin", tab="live") + "#lan")


@app.post("/admin/zones")
@login_required(staff=True)
def admin_zones():
    actor = current_user()
    f = request.form
    with _lock:
        conn = db()
        if f.get("action") == "location":
            if not f.get("name", "").strip():
                flash("Вкажіть назву точки")
            else:
                try:
                    cur = conn.execute("insert into locations(name, address) values (?, ?)", (f["name"].strip(), f.get("address")))
                    audit(conn, actor["id"], "INSERT", "locations", cur.lastrowid, None, {"name": [None, f["name"].strip()]})
                except sqlite3.IntegrityError:
                    flash("Така точка вже є")
        elif f.get("action") == "toggle":
            if actor["role"] != "admin":
                abort(403)  # вимкнена точка вимикає всі її Wi-Fi зони, а їх змінює лише адмін
            conn.execute("update locations set is_active = 1 - is_active where id = ?", (parse_int(f.get("location_id")),))
            audit(conn, actor["id"], "UPDATE", "locations", parse_int(f.get("location_id")), None, {"is_active": ["перемкнено", ""]})
        else:
            # Wi-Fi зони змінює лише адмін
            if actor["role"] != "admin":
                abort(403)
            if f.get("action") == "network":
                try:
                    net = ipaddress.ip_network(f.get("cidr", "").strip(), strict=False)
                except ValueError:
                    flash("Невірний формат IP або підмережі")
                    return redirect(url_for("admin", tab="zones"))
                if err := zone_error(net):
                    flash(err)
                    return redirect(url_for("admin", tab="zones"))
                cidr = str(net)
                try:
                    cur = conn.execute("insert into networks(location_id, cidr, label) values (?, ?, ?)",
                                       (parse_int(f.get("location_id")) or abort(400), cidr, f.get("label")))
                    audit(conn, actor["id"], "INSERT", "networks", cur.lastrowid, None, {"cidr": [None, cidr]})
                except sqlite3.IntegrityError:
                    flash("Ця мережа вже додана")
            elif f.get("action") == "new_point":
                # Сервер (чи телефон адміна) у мережі, якої немає в жодній точці: нова точка одразу з цією мережею —
                # телефони в ній можуть почати зміну, щойно точку створено
                name = " ".join(f.get("name", "").split())[:80]
                try:
                    net = ipaddress.ip_network(f.get("cidr", "").strip(), strict=False)
                except ValueError:
                    flash("Невірний формат IP або підмережі")
                    return redirect(_zones_back(f))
                if not name:
                    flash("Вкажіть назву точки")
                    return redirect(_zones_back(f))
                if err := zone_error(net):
                    flash(err)
                    return redirect(_zones_back(f))
                if conn.execute("select 1 from networks where cidr = ?", (str(net),)).fetchone():
                    flash(f"Мережа {net} уже прив'язана до точки")
                    return redirect(_zones_back(f))
                if conn.execute("select 1 from locations where name = ?", (name,)).fetchone():
                    flash(f"Точка «{name}» вже є — виберіть її в «додати до точки» або дайте іншу назву")
                    return redirect(_zones_back(f))
                cur = conn.execute("insert into locations(name, address) values (?, ?)", (name, f.get("address") or None))
                conn.execute("insert into networks(location_id, cidr, label) values (?, ?, ?)", (cur.lastrowid, str(net), "Мережа точки"))
                audit(conn, actor["id"], "INSERT", "locations", cur.lastrowid, None, {"name": [None, name], "cidr": [None, str(net)]})
                flash(f"Точку «{name}» створено з мережею {net}: телефони в цій мережі вже можуть почати зміну")
            elif f.get("action") == "bind_current":
                # Прив'язка мережі, з якої адмін зараз відкрив сторінку: у локальній мережі вся підмережа /24,
                # в інтернеті — точний публічний IP роутера
                cidr = suggest_cidr(client_ip())
                if not cidr:
                    flash("Цю сторінку відкрито на самому сервері. Відкрийте її з телефона чи ПК у Wi-Fi точки")
                    return redirect(url_for("admin", tab="zones"))
                try:
                    cur = conn.execute("insert into networks(location_id, cidr, label) values (?, ?, ?)",
                                       (parse_int(f.get("location_id")) or abort(400), cidr, f.get("label") or "Прив'язано з пристрою адміна"))
                    audit(conn, actor["id"], "INSERT", "networks", cur.lastrowid, None, {"cidr": [None, cidr]})
                    flash(f"Мережу {cidr} прив'язано. Тепер з неї можна вмикати таймер")
                except sqlite3.IntegrityError:
                    flash("Ця мережа вже прив'язана до точки")
            elif f.get("action") == "wifi":
                # Wi-Fi точки: назва й пароль потрапляють у QR, і телефон підключається до мережі сам
                old = conn.execute("select * from locations where id = ?", (f.get("location_id"),)).fetchone() or abort(404)
                ssid = f.get("wifi_ssid", "").strip()[:32] or None
                pwd = (f.get("wifi_password", "") if ssid else "")[:63] or None
                if pwd and len(pwd) < 8:
                    flash("Пароль Wi-Fi має бути щонайменше 8 символів")
                    return redirect(url_for("admin", tab="zones"))
                conn.execute("update locations set wifi_ssid = ?, wifi_password = ? where id = ?", (ssid, pwd, old["id"]))
                audit(conn, actor["id"], "UPDATE", "locations", old["id"], None, {"wifi_ssid": [old["wifi_ssid"], ssid]})
                flash(f"Wi-Fi «{ssid}» прикріплено до точки {old['name']}" if ssid else "Wi-Fi від'єднано від точки")
            elif f.get("action") == "delete_network":
                old = conn.execute("select * from networks where id = ?", (f["network_id"],)).fetchone()
                if old:
                    conn.execute("delete from networks where id = ?", (old["id"],))
                    audit(conn, actor["id"], "DELETE", "networks", old["id"], None, {"cidr": [old["cidr"], None]})
        conn.commit()
        config_changed(conn)
    return redirect(_zones_back(f))


def _zones_back(f):
    """Куди повернутись після дії з точками: пропозиція «створити точку» є і в «Огляді», і на екрані «Зміна»."""
    return {"live": url_for("admin", tab="live"), "clock": url_for("me", tab="clock")}.get(f.get("back"), url_for("admin", tab="zones"))


CHECKBOX_SETTINGS = ("lunch_enabled", "lunch_is_paid", "rest_enabled", "rest_is_paid", "registration_open",
                     "auto_start", "work_weekends", "device_lock",
                     "offline_keeps_counting", "dayoff_paid", "lan_scan", "lan_presence", "outage_credit", "whatsapp_verify",
                     "telegram_verify", "https_enabled")


@app.post("/admin/backup_mirror")
@login_required(admin=True)
def admin_backup_mirror():
    path = request.form.get("path", "").strip().strip('"')
    with _lock:
        conn = db()
        old = meta_get(conn, "backup_mirror") or ""
        if path:
            try:
                os.makedirs(path, exist_ok=True)
                probe = os.path.join(path, ".crewhub_probe")
                with open(probe, "w") as f:
                    f.write("ok")
                os.remove(probe)
            except OSError as e:
                flash(f"Не вдалося записати в «{path}»: {e.strerror or e}")
                return redirect(url_for("admin", tab="settings"))
        meta_set(conn, "backup_mirror", path)
        audit(conn, current_user()["id"], "UPDATE", "settings", None, None, {"backup_mirror": [old, path]})
        conn.commit()
        config_changed(conn)
    if path:
        with _people_lock:
            backup_db()
        flash(f"Друга копія налаштована: {path}. Першу копію вже записано")
    else:
        flash("Другу копію вимкнено")
    return redirect(url_for("admin", tab="settings"))


@app.post("/admin/settings")
@login_required(admin=True)
def admin_settings():
    with _lock:
        conn = db()
        old = {k: setting(k, conn) for k in DEFAULT_SETTINGS}
        new, bad = {}, []
        for k in DEFAULT_SETTINGS:
            if k in CHECKBOX_SETTINGS:
                new[k] = "1" if request.form.get(k) else "0"
            elif k in request.form:
                if not request.form[k].strip():
                    new[k] = old[k]  # порожнє поле — лишаємо як було
                    continue
                v = clean_setting(k, request.form[k])
                if v is None:
                    bad.append(setting_label(k))
                new[k] = old[k] if v is None else v
        for k, v in new.items():
            conn.execute("update settings set value = ? where key = ?", (v, k))
        g.pop("settings_cache", None)
        changes = diff(old, new)
        if (tok := (request.form.get("whatsapp_token_new") or "").strip()) and re.fullmatch(r"[\w.\-]{20,600}", tok):
            meta_set(conn, "whatsapp_token", tok)
            changes["whatsapp_token"] = ["***", "*** (новий)"]
        elif tok:
            bad.append("токен WhatsApp")
        elif request.form.get("whatsapp_token_clear"):
            conn.execute("delete from meta where key = 'whatsapp_token'")
            changes["whatsapp_token"] = ["***", None]
        dd_new = (request.form.get("duckdns_token_new") or "").strip()
        if dd_new and re.fullmatch(r"[0-9a-fA-F-]{20,64}", dd_new):
            meta_set(conn, "duckdns_token", dd_new)
            changes["duckdns_token"] = ["***", "*** (новий)"]
        elif dd_new:
            bad.append("токен DuckDNS")
        elif request.form.get("duckdns_token_clear"):
            conn.execute("delete from meta where key = 'duckdns_token'")
            changes["duckdns_token"] = ["***", None]
        tg_new = (request.form.get("telegram_token_new") or "").strip()
        if tg_new and re.fullmatch(r"\d{5,15}:[\w-]{30,60}", tg_new):
            meta_set(conn, "telegram_token", tg_new)
            conn.execute("delete from meta where key = 'telegram_bot'")  # новий бот — ім'я перевіримо нижче
            changes["telegram_token"] = ["***", "*** (новий)"]
        elif tg_new:
            bad.append("токен Telegram-бота (вигляд 123456789:AA…)")
            tg_new = None
        elif request.form.get("telegram_token_clear"):
            conn.execute("delete from meta where key in ('telegram_token', 'telegram_bot')")
            changes["telegram_token"] = ["***", None]
        if changes:
            audit(conn, current_user()["id"], "UPDATE", "settings", None, None, changes)
        conn.commit()
        config_changed(conn)
    if setting("https_enabled") == "1" or any(k in changes for k in ("https_enabled", "https_domain", "https_port", "duckdns_token")):
        import tls  # шифрування: перевірити налаштування й отримати сертифікат — у фоні (до 2 хв)
        threading.Thread(target=tls.step, kwargs={"force": True}, daemon=True).start()
    if tg_new:  # новий токен бота — одразу перевіряємо (запит в інтернет — поза _lock)
        try:
            name = telegram_check(tg_new)
            with _lock:
                meta_set(db(), "telegram_bot", name)
                db().commit()
            flash(f"Бот @{name} підключено")
        except TelegramError as e:
            flash(f"Токен збережено, але бот не відповідає: {e}. Натисніть «Перевірити бота», коли з'явиться інтернет")
    if bad:
        flash("Збережено, крім неправильних значень (лишились попередні): " + ", ".join(bad))
        return redirect(url_for("admin", tab="settings"))
    flash("Правила збережено")
    return redirect(url_for("admin", tab="settings"))


@app.route("/admin/backup.zip")
@login_required(admin=True)
def admin_backup_download():
    with _people_lock:  # щоб у знімок не потрапила напівзаписана папка
        path = backup_db(manual=True)
    audit(db(), current_user()["id"], "EXPORT", "backup", None, None, {"file": [None, os.path.basename(path)]})
    db().commit()
    return send_file(path, as_attachment=True, download_name=os.path.basename(path))


def summary_months(conn):
    """Усі місяці (від нового до старого), за які є зміни чи бонуси/штрафи."""
    ms = set()
    for (m,) in conn.execute("select distinct strftime('%Y-%m', started_at, 'unixepoch', 'localtime') from shifts"):
        if m:
            ms.add(m)
    for (m,) in conn.execute("select distinct substr(day, 1, 7) from adjustments"):
        if m and re.fullmatch(r"\d{4}-\d{2}", m):
            ms.add(m)
    return sorted(ms, reverse=True)


def summary_rows(conn, month=None, loc=None):
    """Зведення «місяць × точка»: зарплата (за години + дей-офф), бонуси, штрафи, разом. Точка — з картки працівника.
    Для кожного місяця — рядки точок і підсумок (loc_id = 'all'). month/loc — фільтри (None = усі)."""
    months = [month] if month else summary_months(conn)
    names = {r["id"]: r["name"] for r in conn.execute("select id, name from locations")}
    out = []
    for m in months:
        d_from, d_to = month_range(m)
        acc = {}
        for r in payroll(conn, d_from, d_to):
            lid = r["user"]["location_id"]
            a = acc.setdefault(lid, {"pay": 0.0, "bonuses": 0.0, "penalties": 0.0, "total": 0.0})
            a["pay"] += r["earned"] + r["dayoff"]
            a["bonuses"] += r["bonuses"]
            a["penalties"] += r["penalties"]
            a["total"] += r["total"]
        for lid, a in sorted(acc.items(), key=lambda kv: names.get(kv[0], "я")):
            if loc and lid != loc:
                continue
            out.append({"month": m, "loc_id": lid, "loc": names.get(lid, "Без точки"), **{k: round(v, 2) for k, v in a.items()}})
        sel = [a for lid, a in acc.items() if not loc or lid == loc]
        if sel:
            out.append({"month": m, "loc_id": "all", "loc": "Разом", **{k: round(sum(a[k] for a in sel), 2) for k in ("pay", "bonuses", "penalties", "total")}})
    return out


def _summary_args():
    month = request.args.get("month") or None
    if month and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        month = None
    return month, parse_int(request.args.get("loc"))


@app.route("/admin/summary.csv")
@login_required(staff=True)
def admin_summary_csv():
    month, loc = _summary_args()
    buf = io.StringIO()
    w = SafeCsv(buf)
    w.writerow(["Місяць", "Точка", "Зарплата", "Бонуси", "Штрафи", "Разом"])
    for r in summary_rows(db(), month, loc):
        w.writerow([r["month"], r["loc"], r["pay"], r["bonuses"], r["penalties"], r["total"]])
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=summary.csv"})


@app.route("/admin/payroll.csv")
@login_required(staff=True)
def admin_payroll_csv():
    d_from, d_to = month_range(request.args.get("month"))
    month = d_from.strftime("%Y-%m")
    buf = io.StringIO()
    w = SafeCsv(buf)
    w.writerow(["ПІБ", "Посада", "Ставка", "Змін", "Годин", "За години", "У т.ч. надбавки (вихідні, ніч)", "Дей-офф", "Бонуси", "Штрафи", "До виплати"])
    for r in payroll(db(), d_from, d_to):
        w.writerow([r["user"]["full_name"], r["user"]["job_title"] or "", r["user"]["hourly_rate"], r["shifts"],
                    r["hours"], r["earned"], r["extra"], r["dayoff"], r["bonuses"], r["penalties"], r["total"]])
    # BOM, щоб Excel правильно відкрив кирилицю
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=payroll_{month}.csv"})
