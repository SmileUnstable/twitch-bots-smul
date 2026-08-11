import os
import re
import ssl
import time
import json
import random
import socket
import requests
from typing import Any, Dict, Optional

"""
✔ Що змінено (коротко):
- Коректний IRC протокол: CRLF (\r\n), TLS:6697, PING/PONG з віддзеркаленням payload.
- Автоперепідключення з backoff + watchdog на мовчання/таймаути.
- Після оновлення ACCESS_TOKEN примусовий реконект (щоб оновився PASS).
- Розбір кількох IRC-повідомлень за один recv (буфер + split по \r\n).
- Команди порівнюються у lower-case.
- Таймаути для HTTP-запитів, м’які помилки зовнішніх API.
- ✅ Автоочистка users_in_chat раз на 10 хвилин за last_activity.
- ✅ !віджати дозволено тільки модераторам або власнику каналу (broadcaster).
- ✅ Мод/стрімер можуть віджати завжди (override), навіть якщо власник активний.
- ♻️ get_chat_users() при успіху оновлює users_in_chat з TMI (снапшот).
"""

# === Конфіг ===
NICK = os.getenv("TWITCH_NICK", "miniasilina")
CLIENT_ID = os.getenv("TWITCH_CLIENT_ID", "")
CLIENT_SECRET = os.getenv("TWITCH_CLIENT_SECRET", "")
REFRESH_TOKEN = os.getenv("TWITCH_REFRESH_TOKEN", "")
CHANNEL = os.getenv("TWITCH_CHANNEL", "#howletmimi")
API_KEY = os.getenv("NINJAS_API_KEY", "")
DEEPL_API_KEY = os.getenv("DEEPL_API_KEY", "")
COMMANDS_FILE = os.getenv("COMMANDS_FILE", "commands.json")
TOKEN_STATE_FILE = os.getenv("TOKEN_STATE_FILE", "/data/token-state.json")

try:
    if os.path.exists(TOKEN_STATE_FILE):
        with open(TOKEN_STATE_FILE, "r", encoding="utf-8") as token_state:
            saved_tokens = json.load(token_state)
        REFRESH_TOKEN = saved_tokens.get("refresh_token", REFRESH_TOKEN)
except Exception as e:
    print(f"Warning: could not load token state: {e}")

# === Параметри стабільності ===
READ_TIMEOUT = 30                # socket timeout (секунди)
RECONNECT_BASE = 3               # базовий backoff (секунди)
RECONNECT_MAX = 60               # макс. пауза між спробами перепідключення
TOKEN_REFRESH_EVERY = 3*3600     # раз на 3 години оновлюємо токен превентивно

# Watchdog на «мертве» з'єднання
IDLE_RECONNECT_AFTER = 300       # 5 хвилин без жодного рядка → reconnect
TIMEOUTS_RECONNECT_AFTER = 10    # 10 підряд socket.timeout → reconnect
last_line_at = 0.0
timeouts_in_row = 0

# Ігрова логіка "жаби"
FROG_TIMEOUT = 300               # 5 хвилин
INACTIVITY_TIMEOUT = 60          # 1 хвилина для звичайного "віджати"

# Автоочистка юзерів
CLEANUP_PERIOD = 600             # 10 хвилин
LAST_CLEANUP = 0.0

# Дозвіл мод/стрімеру віджимати завжди
ALLOW_MOD_OVERRIDE = True

# Стан
ACCESS_TOKEN: Optional[str] = None
last_token_refresh = 0.0
current_frog_holder: Optional[str] = None
frog_timer_start: Optional[float] = None
users_in_chat = set()
last_activity = {}
custom_commands: Dict[str, Any] = {}
commands_mtime = 0.0

ukr_signs = {
    "овен": "aries", "тілець": "taurus", "близнюки": "gemini", "рак": "cancer",
    "лев": "leo", "діва": "virgo", "терези": "libra", "скорпіон": "scorpio",
    "стрілець": "sagittarius", "козоріг": "capricorn", "водолій": "aquarius", "риби": "pisces"
}

# === Допоміжне ===

def log(msg: str):
    print(time.strftime("[%Y-%m-%d %H:%M:%S]"), msg, flush=True)


def irc_send(sock: socket.socket, line: str):
    # Логуємо усі вихідні рядки, крім PASS
    if not line.startswith("PASS "):
        log(f"→ {line}")
    data = (line + "\r\n").encode("utf-8", errors="ignore")
    sock.sendall(data)


def load_custom_commands_if_changed():
    global custom_commands, commands_mtime
    try:
        mtime = os.path.getmtime(COMMANDS_FILE)
        if mtime == commands_mtime:
            return
        with open(COMMANDS_FILE, "r", encoding="utf-8") as commands_file:
            data = json.load(commands_file)
        if not isinstance(data, dict):
            raise ValueError("commands.json must contain an object")
        custom_commands = data
        commands_mtime = mtime
        log(f"Loaded {len(custom_commands)} custom commands")
    except FileNotFoundError:
        custom_commands = {}
    except Exception as exc:
        log(f"Failed to load custom commands: {exc}")


def handle_custom_command(username: str, msg: str, sock: socket.socket) -> bool:
    load_custom_commands_if_changed()
    msg_lower = msg.lower()

    for trigger, info in custom_commands.items():
        if not isinstance(info, dict) or not info.get("active", True):
            continue

        trigger_key = trigger.lower()
        trigger_type = info.get("trigger_type", "exact")
        matched = False
        if trigger_type == "exact":
            matched = msg_lower == trigger_key
        elif trigger_type == "startswith":
            matched = msg_lower.startswith(trigger_key)
        elif trigger_type == "contains":
            matched = trigger_key in msg_lower
        elif trigger_type == "regex":
            try:
                matched = re.search(info.get("trigger_regex", trigger), msg, re.IGNORECASE) is not None
            except re.error as exc:
                log(f"Invalid regex for {trigger}: {exc}")

        if not matched:
            continue

        response = info.get("response", "")
        if isinstance(response, list):
            response = random.choice(response) if response else ""
        if not isinstance(response, str) or not response:
            return True

        parts = msg.split()
        target = parts[1].lstrip("@") if len(parts) > 1 else info.get("default_target", username)
        response = (
            response.replace("{user}", username)
            .replace("{channel}", CHANNEL.lstrip("#"))
            .replace("{target}", target)
        )
        irc_send(sock, f"PRIVMSG {CHANNEL} :{response}")
        return True

    return False


# === OAuth ===

def refresh_token(force: bool = False):
    global ACCESS_TOKEN, REFRESH_TOKEN, last_token_refresh
    if not force and (time.time() - last_token_refresh) < TOKEN_REFRESH_EVERY and ACCESS_TOKEN:
        return

    if not (CLIENT_ID and CLIENT_SECRET and REFRESH_TOKEN):
        raise RuntimeError("OAuth creds are missing. Set CLIENT_ID/CLIENT_SECRET/REFRESH_TOKEN.")

    url = "https://id.twitch.tv/oauth2/token"
    data = {
        "grant_type": "refresh_token",
        "refresh_token": REFRESH_TOKEN,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
    }
    try:
        r = requests.post(url, data=data, timeout=10)
        r.raise_for_status()
        payload = r.json()
        ACCESS_TOKEN = payload["access_token"]
        # Twitch може повертати новий refresh_token (ротація)
        REFRESH_TOKEN = payload.get("refresh_token", REFRESH_TOKEN)
        token_state_tmp = f"{TOKEN_STATE_FILE}.tmp"
        os.makedirs(os.path.dirname(TOKEN_STATE_FILE) or ".", exist_ok=True)
        with open(token_state_tmp, "w", encoding="utf-8") as token_state:
            json.dump({"refresh_token": REFRESH_TOKEN}, token_state)
        os.replace(token_state_tmp, TOKEN_STATE_FILE)
        last_token_refresh = time.time()
        log("✅ Access token оновлено")
    except Exception as e:
        log(f"❌ Помилка оновлення токена: {e}")
        raise


# === Зовнішні API ===

def translate_to_ukrainian(text: str) -> str:
    if not DEEPL_API_KEY:
        return text
    try:
        url = "https://api-free.deepl.com/v2/translate"
        headers = {
            "Authorization": f"DeepL-Auth-Key {DEEPL_API_KEY}",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        data = {"text": text, "source_lang": "EN", "target_lang": "UK"}
        resp = requests.post(url, data=data, headers=headers, timeout=5)
        if resp.status_code == 200:
            return resp.json()["translations"][0]["text"]
        return f"❌ DeepL повернув {resp.status_code}: {resp.text[:120]}"
    except Exception as e:
        return f"❌ Помилка перекладу: {e}"


def get_horoscope(sign: str) -> str:
    if not API_KEY:
        return "Гороскоп недоступний (не налаштовано API_KEY)."
    try:
        url = f"https://api.api-ninjas.com/v1/horoscope?zodiac={sign}"
        headers = {"X-Api-Key": API_KEY}
        resp = requests.get(url, headers=headers, timeout=5)
        if resp.status_code == 200:
            english_text = resp.json().get("horoscope", "Гороскоп недоступний.")
            return translate_to_ukrainian(english_text)
        return f"❌ API вернув {resp.status_code}"
    except Exception as e:
        return f"❌ Гороскоп недоступний: {e}"


def get_chat_users(channel_name: str):
    """
    Повертає сет юзерів у чаті.
    Якщо TMI доступний — оновлює глобальний users_in_chat "снапшотом" (viewers + moderators + vips).
    Якщо недоступний — повертає копію локального стану, не змінюючи users_in_chat.
    """
    global users_in_chat
    try:
        url = f"https://tmi.twitch.tv/group/user/{channel_name}/chatters"
        resp = requests.get(url, timeout=5)
        if resp.status_code == 200:
            data = resp.json()
            all_users = []
            for group in ["viewers", "moderators", "vips"]:
                users = data.get("chatters", {}).get(group, [])
                all_users.extend(users)
            snapshot = set(u.lower() for u in all_users if u.lower() != NICK.lower())
            users_in_chat = snapshot  # оновлюємо глобальний snap
            return snapshot.copy()
        return users_in_chat.copy()
    except Exception:
        return users_in_chat.copy()


# === Автоочистка користувачів ===

def cleanup_inactive_users():
    """
    Раз на CLEANUP_PERIOD (10 хв) видаляє з users_in_chat усіх,
    хто не проявляв активність (last_activity) довше за CLEANUP_PERIOD.
    """
    global LAST_CLEANUP, users_in_chat, last_activity
    now = time.time()
    if now - LAST_CLEANUP < CLEANUP_PERIOD:
        return
    LAST_CLEANUP = now

    cutoff = now - CLEANUP_PERIOD
    inactive = [u for u, ts in list(last_activity.items()) if ts < cutoff]

    for u in inactive:
        users_in_chat.discard(u)
        last_activity.pop(u, None)

    if inactive:
        log(f"🧹 Видалено неактивних: {inactive}")


# === Ігрова логіка "жаби" ===

def handle_frog_command(username: str, msg: str, sock: socket.socket):
    global current_frog_holder, frog_timer_start

    m = re.search(r"@?(\w+)", msg[5:].strip())
    target = m.group(1).lower() if m else None
    available_users = get_chat_users(CHANNEL.replace('#', '')) - {username}

    if current_frog_holder is None:
        current_frog_holder = username
        frog_timer_start = time.time()
        irc_send(sock, f"PRIVMSG {CHANNEL} :@{username}, ти зловив жабу 🐸! Передай її далі!")
    elif username == current_frog_holder:
        if target and target in available_users:
            current_frog_holder = target
            frog_timer_start = time.time()
            irc_send(sock, f"PRIVMSG {CHANNEL} :@{target}, тобі передали жабу 🐸 від @{username}!")
        elif available_users:
            target = random.choice(list(available_users))
            current_frog_holder = target
            frog_timer_start = time.time()
            irc_send(sock, f"PRIVMSG {CHANNEL} :@{target}, ти випадково отримав жабу 🐸 від @{username}!")
        else:
            irc_send(sock, f"PRIVMSG {CHANNEL} :@{username}, нікому передати жабу 🐸")
    else:
        irc_send(sock, f"PRIVMSG {CHANNEL} :@{username}, жаба зараз у @{current_frog_holder}! 🐸")


def handle_frog_steal(username: str, sock: socket.socket, can_override: bool = False):
    """
    Якщо can_override=True (мод/стрімер), віджимає завжди.
    Якщо False — тільки коли поточний власник неактивний довше INACTIVITY_TIMEOUT.
    """
    global current_frog_holder, frog_timer_start
    log(f"DEBUG: !віджати від {username}, current_frog_holder={current_frog_holder}, can_override={can_override}")

    if current_frog_holder and username != current_frog_holder:
        if can_override:
            current_frog_holder = username
            frog_timer_start = time.time()
            irc_send(sock, f"PRIVMSG {CHANNEL} :@{username} віджав жабу 🐸!")
            log(f"🐸 {username} віджав жабу!")
            return

        inactive_time = time.time() - last_activity.get(current_frog_holder, 0)
        log(f"DEBUG: inactive_time={inactive_time:.1f}, threshold={INACTIVITY_TIMEOUT}")
        if inactive_time > INACTIVITY_TIMEOUT:
            current_frog_holder = username
            frog_timer_start = time.time()
            irc_send(sock, f"PRIVMSG {CHANNEL} :@{username} віджав жабу 🐸!")
            log(f"🐸 {username} віджав жабу!")
        else:
            irc_send(sock, f"PRIVMSG {CHANNEL} :@{username}, @{current_frog_holder} ще активний(а), не можна віджати 🐸")
            log(f"⛔ {username} пробував віджати жабу, але {current_frog_holder} ще активний")
    else:
        irc_send(sock, f"PRIVMSG {CHANNEL} :@{username}, зараз немає жаби 🐸, щоб віджати")
        log("DEBUG: жаби немає або юзер сам тримає жабу")


def check_frog_timeout(sock: socket.socket):
    global current_frog_holder, frog_timer_start
    if current_frog_holder and frog_timer_start and (time.time() - frog_timer_start > FROG_TIMEOUT):
        irc_send(sock, f"PRIVMSG {CHANNEL} :@{current_frog_holder}, вронив жабу 🐸!")
        log(f"💥 Жаба впала! {current_frog_holder} не втримав 🐸")
        current_frog_holder = None
        frog_timer_start = None


# === Доступ (модератор / власник) ===

def is_mod_or_broadcaster(tags: dict) -> bool:
    """
    Перевірка за IRCv3 тегами від Twitch:
    - badges містить щось типу "broadcaster/1,warcraft/1,moderator/1"
    """
    badges = tags.get("badges", "") or ""
    return ("broadcaster" in badges) or ("moderator" in badges)


# === IRC / Twitch ===

def connect_irc() -> socket.socket:
    # Оновимо токен перед підключенням (і періодично надалі)
    refresh_token(force=True)

    # TLS IRC
    raw_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    raw_sock.settimeout(READ_TIMEOUT)
    ctx = ssl.create_default_context()
    sock = ctx.wrap_socket(raw_sock, server_hostname="irc.chat.twitch.tv")
    sock.connect(("irc.chat.twitch.tv", 6697))

    irc_send(sock, f"PASS oauth:{ACCESS_TOKEN}")
    irc_send(sock, f"NICK {NICK}")
    irc_send(sock, "CAP REQ :twitch.tv/tags twitch.tv/commands")
    irc_send(sock, f"JOIN {CHANNEL}")
    log(f"✅ {NICK} під’єднався до {CHANNEL}")
    return sock


def parse_line(line: str, sock: socket.socket):
    # Лог вхідного рядка
    log(f"← {line}")

    # PING → PONG
    if line.startswith("PING "):
        payload = line.split(":", 1)[1] if ":" in line else "tmi.twitch.tv"
        irc_send(sock, f"PONG :{payload}")
        return

    # Перевірка на фейл логіна
    if "NOTICE * :Login authentication failed" in line:
        raise RuntimeError("Auth failed — need to refresh token & reconnect")

    if "PRIVMSG" in line:
        try:
            tags = {}
            if line.startswith("@"):
                tag_str, line_wo_tags = line.split(" ", 1)
                for kv in tag_str[1:].split(";"):
                    if "=" in kv:
                        k, v = kv.split("=", 1)
                        tags[k] = v
                line = line_wo_tags  # далі працюємо без тегів

            prefix, trailing = line.split(" :", 1)
            username = prefix.split("!")[0][1:]
            msg = trailing.strip()
        except Exception as e:
            log(f"❌ Parse error: {e} in line: {line}")
            return

        # оновлюємо активність
        lower_user = username.lower()
        users_in_chat.add(lower_user)
        last_activity[lower_user] = time.time()

        # Дебаг: хто що пише
        log(f"💬 {username}: {msg}")

        # Команди (у lower-case)
        msg_lower = msg.lower()

        if msg_lower.startswith("!гороскоп"):
            parts = msg_lower.split()
            if len(parts) > 1 and parts[1] in ukr_signs:
                eng = ukr_signs[parts[1]]
                horoscope = get_horoscope(eng)
            else:
                horoscope = "Скажи знак так: !гороскоп рак"
            irc_send(sock, f"PRIVMSG {CHANNEL} :@{username}, {horoscope}")

        elif msg_lower.startswith("!жаба"):
            handle_frog_command(lower_user, msg_lower, sock)

        elif msg_lower.startswith("!віджати"):
            if is_mod_or_broadcaster(tags):
                # мод/стрімер: override завжди дозволений
                handle_frog_steal(lower_user, sock, can_override=ALLOW_MOD_OVERRIDE)
            else:
                irc_send(sock, f"PRIVMSG {CHANNEL} :@{username}, віджимати можуть лише модери або стрімер 👮")

        else:
            handle_custom_command(username, msg, sock)


# === Головний цикл з автоперепідключенням ===

def run_forever():
    global timeouts_in_row, last_line_at
    backoff = RECONNECT_BASE
    sock = None
    buffer = ""

    while True:
        try:
            if sock is None:
                sock = connect_irc()
                buffer = ""
                backoff = RECONNECT_BASE
                timeouts_in_row = 0
                last_line_at = time.time()

            # Превентивне оновлення токена раз на кілька годин
            prev_token = ACCESS_TOKEN
            refresh_token(force=False)
            if ACCESS_TOKEN and prev_token != ACCESS_TOKEN:
                log("♻️ Access token змінився — перепідключаю IRC, щоб оновити PASS")
                raise ConnectionError("Rotate IRC to apply new PASS")

            # Таймаут "жаби"
            check_frog_timeout(sock)

            # Автоочистка юзерів (раз на 10 хв)
            cleanup_inactive_users()

            try:
                data = sock.recv(4096)
                if not data:
                    raise ConnectionError("Socket closed by peer")
                buffer += data.decode("utf-8", errors="ignore")
                timeouts_in_row = 0
                last_line_at = time.time()
            except socket.timeout:
                # Watchdog: якщо довго немає даних або багато таймаутів підряд — реконект
                timeouts_in_row += 1
                if (time.time() - last_line_at > IDLE_RECONNECT_AFTER) or (timeouts_in_row >= TIMEOUTS_RECONNECT_AFTER):
                    raise ConnectionError("Idle/timeout watchdog fired")
                continue

            # Можемо отримати кілька рядків за раз
            while "\r\n" in buffer:
                line, buffer = buffer.split("\r\n", 1)
                if not line:
                    continue
                parse_line(line, sock)

        except (RuntimeError, ConnectionError, OSError) as e:
            log(f"⚠️  Втрата з’єднання або помилка: {e}")
            # закриваємо сокет і пробуємо перепідключитись
            if sock:
                try:
                    sock.close()
                except Exception:
                    pass
                sock = None
            time.sleep(backoff)
            backoff = min(backoff * 2, RECONNECT_MAX)
        except Exception as e:
            # Непередбачена помилка — лог, але намагаємось працювати далі
            log(f"❗ Несподівана помилка: {e}")
            time.sleep(1)


if __name__ == "__main__":
    run_forever()
