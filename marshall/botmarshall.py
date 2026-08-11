import asyncio
import os
import json
import random
import re
import time
import ssl
import logging
from pathlib import Path
from typing import Optional, Dict, Set, List, Any

# Third-party imports
try:
    import aiohttp
    from dotenv import load_dotenv
except ImportError:
    print("❌ Відсутні залежності. Будь ласка, запустіть: pip install aiohttp python-dotenv")
    raise SystemExit(1)

# ===================== CONFIG & CONSTANTS =====================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S"
)
logger = logging.getLogger("TwitchBot")

# Try loading .env
load_dotenv(dotenv_path=".env")
# Fallback support for the legacy path if it exists
legacy_env = Path("/home/adm1n/twitch-bot/.env")
if legacy_env.exists():
    load_dotenv(dotenv_path=legacy_env, override=True)

TOKEN_STATE_FILE = os.environ.get("TOKEN_STATE_FILE", "/data/token-state.env")
token_state_path = Path(TOKEN_STATE_FILE)
if token_state_path.exists():
    load_dotenv(dotenv_path=token_state_path, override=True)

CLIENT_ID = os.environ.get("CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("CLIENT_SECRET", "")
BOT_NICKNAME = os.environ.get("BOT_NICKNAME", "perdiuk")
BROADCASTER_NAME = os.environ.get("BROADCASTER_NAME", "sqmarshall")

COMMANDS_FILE = os.environ.get("COMMANDS_FILE", "commands.json")
GAD_GRADES_FILE = os.environ.get("GAD_GRADES_FILE", "gad-grades.json")
DEFAULT_GAD_GRADES = [
    {"min": 0, "max": 34, "label": "Гад"},
    {"min": 35, "max": 69, "label": "гаділо"},
    {"min": 70, "max": 100, "label": "супермегагаділо+"},
]
SOCIALS_MESSAGE = (
    "↓ 📌 Соцмережі стрімера ↓ | "
    "YouTube: https://www.youtube.com/@DirkGentlySQ | "
    "Discord: https://discord.com/invite/ubNmKgAEeS | "
    "Telegram: https://t.me/sqmarshall"
)

# Configuration
INACTIVITY_PING_AFTER = 120
PING_TIMEOUT = 10
RECV_TIMEOUT = 300  # Increased since we handle keepalives better
ACTIVE_WINDOW_SECONDS = 15 * 60
VOTE_LIMIT = 5
TIMEOUT_SECONDS = 60
VOTE_EXPIRE_SECONDS = 300

IMMUNE_USERS = {
    BOT_NICKNAME.lower(), BROADCASTER_NAME.lower(), "nightbot", "streamelements",
    "sqmarshall", "perdiuk", "ace0k", "ardenlich", "deopeu", "howletmimi",
    "ketchubaka", "moobot", "streamlabs"
}

# ===================== UTILS =====================

def fix_layout_latin_to_cyrillic(text: str) -> str:
    layout_map = {
        'q': 'й','w': 'ц','e': 'у','r': 'к','t': 'е','y': 'н','u': 'г','i': 'ш','o': 'щ','p': 'з',
        '[': 'х',']': 'ї','a': 'ф','s': 'і','d': 'в','f': 'а','g': 'п','h': 'р','j': 'о','k': 'л',
        'l': 'д',';': 'ж',"'": 'є','z': 'я','x': 'ч','c': 'с','v': 'м','b': 'и','n': 'т','m': 'ь',
        ',': 'б','.': 'ю','`': 'ё','Q': 'Й','W': 'Ц','E': 'У','R': 'К','T': 'Е','Y': 'Н','U': 'Г',
        'I': 'Ш','O': 'Щ','P': 'З','{': 'Х','}': 'Ї','A': 'Ф','S': 'І','D': 'В','F': 'А','G': 'П',
        'H': 'Р','J': 'О','K': 'Л','L': 'Д',':': 'Ж','"': 'Є','Z': 'Я','X': 'Ч','C': 'С','V': 'М',
        'B': 'И','N': 'Т','M': 'Ь','<': 'Б','>': 'Ю','~': 'Ё'
    }
    return ''.join(layout_map.get(c, c) for c in text)

# ===================== BOT CLASS =====================

class TwitchBot:
    def __init__(self):
        self.access_token = os.environ.get("TWITCH_ACCESS_TOKEN")
        self.refresh_token = os.environ.get("TWITCH_REFRESH_TOKEN")
        self.broadcaster_id = None
        self.bot_id = None
        
        # State
        self.custom_commands: Dict[str, Any] = {}
        self.last_seen: Dict[str, Dict[str, Any]] = {}
        self.last_user_messages: Dict[str, str] = {}
        self.voteban_data: Dict[str, Dict[str, Any]] = {}
        self.commands_last_modified = 0.0
        self.dynamic_immune_users = set(IMMUNE_USERS)
        
        # Network
        self.reader: Optional[asyncio.StreamReader] = None
        self.writer: Optional[asyncio.StreamWriter] = None
        self.session: Optional[aiohttp.ClientSession] = None
        self.running = False

    async def start(self):
        """Entry point."""
        logger.info("🚀 Запуск бота...")
        if not CLIENT_ID or not CLIENT_SECRET:
            logger.error("❌ CLIENT_ID або CLIENT_SECRET відсутні в .env")
            return

        self.session = aiohttp.ClientSession()
        self.running = True
        
        # 1. Auth & Setup
        if not await self.validate_tokens():
            logger.error("❌ Не вдалося отримати валідні токени. Вихід.")
            await self.shutdown()
            return

        await self.resolve_user_ids()
        if not self.bot_id or not self.broadcaster_id:
            logger.error("❌ Не вдалося отримати ID бота або стрімера.")
            await self.shutdown()
            return

        await self.refresh_privileged_users()

        # 2. Background Tasks
        # Safe reading of commands
        await self.load_commands()
        asyncio.create_task(self.commands_file_watcher())
        asyncio.create_task(self.prune_inactive_users())
        asyncio.create_task(self.privileged_users_watcher())
        
        # 3. Main Loop
        while self.running:
            try:
                await self.connect_irc()
                await self.listen_loop()
            except Exception as e:
                logger.error(f"⚠️ Головний цикл впав: {e}. Перезапуск через 5с...")
                await asyncio.sleep(5)
            finally:
                # Ensure disconnect before retry
                await self.disconnect_irc()

    async def shutdown(self):
        self.running = False
        await self.disconnect_irc()
        if self.session:
            await self.session.close()
        logger.info("👋 Бот завершив роботу.")

    # ==== CONFIG & ENV ====
    
    async def load_commands(self):
        path = Path(COMMANDS_FILE)
        try:
            if path.exists():
                # Just read synchronously, it's small & rare
                with open(path, 'r', encoding='utf-8') as f:
                    self.custom_commands = json.load(f)
                logger.info("🔁 Команди завантажено.")
        except Exception as e:
            logger.error(f"❌ Помилка завантаження команд: {e}")

    def gad_grade_for(self, percent: int) -> str:
        grades = DEFAULT_GAD_GRADES
        try:
            path = Path(GAD_GRADES_FILE)
            if path.exists():
                with open(path, "r", encoding="utf-8") as source:
                    loaded = json.load(source)
                if isinstance(loaded, list) and loaded:
                    grades = loaded
        except Exception as e:
            logger.error(f"❌ Помилка завантаження шкали !гад: {e}")

        for grade in grades:
            if int(grade["min"]) <= percent <= int(grade["max"]):
                return str(grade["label"])
        return "гад"

    async def commands_file_watcher(self):
        """Polls commands.json for changes every 5 seconds."""
        path = Path(COMMANDS_FILE)
        while self.running:
            try:
                if path.exists():
                    mtime = path.stat().st_mtime
                    if mtime > self.commands_last_modified:
                        self.commands_last_modified = mtime
                        await self.load_commands()
            except Exception as e:
                logger.error(f"❌ Помилка моніторингу команд: {e}")
            await asyncio.sleep(5)

    def update_env_file(self, updates: dict):
        """Updates .env file synchronously (safe enough for infrequent updates)."""
        env_vars = {}
        path = Path(TOKEN_STATE_FILE)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                with open(path, "r") as f:
                    for line in f:
                        if "=" in line:
                            k, v = line.strip().split("=", 1)
                            env_vars[k] = v
            env_vars.update(updates)
            with open(path, "w") as f:
                for k, v in env_vars.items():
                    f.write(f"{k}={v}\n")
        except Exception as e:
            logger.error(f"❌ Не вдалося оновити .env: {e}")

    # ==== AUTH & API ====

    async def validate_tokens(self) -> bool:
        """Checks expiry, refreshes if needed."""
        if not self.access_token or not self.refresh_token:
            return False
            
        expires_in = int(os.environ.get("TWITCH_EXPIRES_IN", "0") or 0)
        obtained_at = int(os.environ.get("TWITCH_TOKEN_OBTAINED", "0") or 0)
        now = int(time.time())
        
        if expires_in and (now - obtained_at >= expires_in - 60):
            logger.info("🔄 Токен застарів, оновлюю...")
            return await self.perform_refresh()
        
        return True

    async def perform_refresh(self) -> bool:
        url = 'https://id.twitch.tv/oauth2/token'
        params = {
            'grant_type': 'refresh_token',
            'refresh_token': self.refresh_token,
            'client_id': CLIENT_ID,
            'client_secret': CLIENT_SECRET
        }
        try:
            async with self.session.post(url, params=params) as resp:
                if resp.status != 200:
                    logger.error(f"❌ Помилка оновлення токена: {resp.status} {await resp.text()}")
                    return False
                data = await resp.json()
                
            self.access_token = data['access_token']
            self.refresh_token = data.get('refresh_token', self.refresh_token)
            
            # Update Memory & ENV
            updates = {
                "TWITCH_ACCESS_TOKEN": self.access_token,
                "TWITCH_REFRESH_TOKEN": self.refresh_token,
                "TWITCH_TOKEN_OBTAINED": str(int(time.time())),
                "TWITCH_EXPIRES_IN": str(data.get('expires_in', 3600))
            }
            os.environ.update(updates)
            self.update_env_file(updates)
            logger.info("✅ Токен успішно оновлено.")
            return True
        except Exception as e:
            logger.error(f"❌ Виключення при оновленні токена: {e}")
            return False

    async def helix_request(self, method, endpoint, json_payload=None, retries=3):
        """Generic Helix request with auto-refresh."""
        url = f"https://api.twitch.tv/helix/{endpoint}"
        for attempt in range(retries):
            headers = {
                'Client-ID': CLIENT_ID,
                'Authorization': f'Bearer {self.access_token}',
                'Content-Type': 'application/json'
            }
            try:
                async with self.session.request(method, url, headers=headers, json=json_payload) as resp:
                    if resp.status == 401:
                        logger.warning("⚠️ 401 Unauthorized. Оновлюю токен...")
                        if await self.perform_refresh():
                            continue # Retry loop
                        else:
                            return None
                    
                    if resp.status == 429:
                        wait = 2 ** attempt
                        logger.warning(f"⏳ 429 Rate Limit. Чекаю {wait}с...")
                        await asyncio.sleep(wait)
                        continue

                    if resp.status >= 500:
                        # Server error, brief wait
                         await asyncio.sleep(1)
                         continue
                         
                    return await resp.json() if resp.status != 204 else {}
            except Exception as e:
                logger.error(f"❌ Помилка запиту Helix: {e}")
                await asyncio.sleep(1)
        return None

    async def resolve_user_ids(self):
        # Broadcaster
        data = await self.helix_request("GET", f"users?login={BROADCASTER_NAME}")
        if data and data.get('data'):
            self.broadcaster_id = data['data'][0]['id']
        
        # Bot
        data = await self.helix_request("GET", f"users?login={BOT_NICKNAME}")
        if data and data.get('data'):
            self.bot_id = data['data'][0]['id']
            
        logger.info(f"🆔 отримано: Broadcaster={self.broadcaster_id}, Bot={self.bot_id}")

    async def fetch_helix_users(self, endpoint: str) -> set[str]:
        users = set()
        cursor = None
        while True:
            separator = "&" if "?" in endpoint else "?"
            page_endpoint = endpoint
            if cursor:
                page_endpoint += f"{separator}after={cursor}"
            payload = await self.helix_request("GET", page_endpoint, retries=1)
            if not payload or not isinstance(payload.get("data"), list):
                break
            for item in payload["data"]:
                username = item.get("user_login") or item.get("user_name")
                if username:
                    users.add(username.lower())
            cursor = payload.get("pagination", {}).get("cursor")
            if not cursor:
                break
        return users

    async def refresh_privileged_users(self):
        if not self.broadcaster_id:
            return
        moderators = await self.fetch_helix_users(
            f"moderation/moderators?broadcaster_id={self.broadcaster_id}&first=100"
        )
        vips = await self.fetch_helix_users(
            f"channels/vips?broadcaster_id={self.broadcaster_id}&first=100"
        )
        self.dynamic_immune_users = set(IMMUNE_USERS) | moderators | vips
        logger.info(
            f"🛡️ Імунітет: базових={len(IMMUNE_USERS)}, "
            f"модераторів={len(moderators)}, VIP={len(vips)}"
        )

    async def privileged_users_watcher(self):
        while self.running:
            await asyncio.sleep(900)
            await self.refresh_privileged_users()

    def remember_privileged_badges(self, username: str, tags: dict):
        badges = tags.get("badges", "") or ""
        badge_names = {badge.split("/", 1)[0] for badge in badges.split(",") if badge}
        if badge_names.intersection({"moderator", "vip", "broadcaster"}):
            self.dynamic_immune_users.add(username.lower())

    async def send_chat_message(self, text, reply_id=None):
        """Sends a message via Helix API (more reliable than IRC)."""
        payload = {
            'broadcaster_id': self.broadcaster_id,
            'sender_id': self.bot_id,
            'message': text
        }
        if reply_id:
            payload['reply_parent_message_id'] = reply_id
            
        await self.helix_request("POST", "chat/messages", json_payload=payload)

    async def timeout_user(self, target_username, duration, reason="Voteban"):
        # Need target ID
        data = await self.helix_request("GET", f"users?login={target_username}")
        if not data or not data.get('data'):
            return False
            
        target_id = data['data'][0]['id']
        payload = {
            "data": {
                "user_id": target_id,
                "duration": duration,
                "reason": reason
            }
        }
        endpoint = f"moderation/bans?broadcaster_id={self.broadcaster_id}&moderator_id={self.bot_id}"
        resp = await self.helix_request("POST", endpoint, json_payload=payload)
        return resp is not None

    # ==== IRC CONNECTION ====

    async def connect_irc(self):
        logger.info("🔌 Підключення до IRC...")
        ctx = ssl.create_default_context()
        self.reader, self.writer = await asyncio.open_connection(
            'irc.chat.twitch.tv', 6697, ssl=ctx
        )
        
        # Auth
        await self.send_raw('CAP REQ :twitch.tv/tags twitch.tv/commands')
        await self.send_raw(f'PASS oauth:{self.access_token}')
        await self.send_raw(f'NICK {BOT_NICKNAME}')
        await self.send_raw(f'JOIN #{BROADCASTER_NAME.lower()}')

    async def disconnect_irc(self):
        if self.writer:
            try:
                self.writer.close()
                await self.writer.wait_closed()
            except Exception:
                pass
        self.writer = None
        self.reader = None

    async def send_raw(self, line):
        if not self.writer:
            return
        try:
            self.writer.write((line + "\r\n").encode('utf-8'))
            await self.writer.drain()
        except Exception as e:
            logger.error(f"❌ Помилка відправки raw: {e}")
            raise

    # ==== LOGIC LOOPS ====

    async def listen_loop(self):
        """Reads lines from IRC."""
        
        while self.running and self.reader:
            try:
                # We use wait_for to handle inactivity PINGs
                try:
                    line_bytes = await asyncio.wait_for(self.reader.readline(), timeout=INACTIVITY_PING_AFTER)
                except asyncio.TimeoutError:
                    # Inactivity -> Send PING
                    await self.send_raw("PING :tmi.twitch.tv")
                    continue

                if not line_bytes:
                    logger.warning("Роз'єднано (EOF).")
                    break

                line = line_bytes.decode('utf-8', errors='ignore').strip()
                if not line:
                    continue

                # PING / PONG
                if line.startswith("PING"):
                    await self.send_raw(line.replace("PING", "PONG", 1))
                    continue
                
                # RECONNECT / AUTH FAILED
                if ":tmi.twitch.tv RECONNECT" in line:
                    logger.info("Сервер запросив RECONNECT.")
                    break
                
                if "Login authentication failed" in line:
                    logger.error("Аутентифікація не вдалася. Оновлюю токен...")
                    await self.perform_refresh()
                    break

                # Message Parsing
                await self.process_line(line)

            except Exception as e:
                logger.error(f"Помилка в циклі прослуховування: {e}")
                break

    async def process_line(self, line):
        # Basic parsing of PRIVMSG
        try:
            if "PRIVMSG" not in line:
                return

            # Extract Tags (if any)
            tags = {}
            if line.startswith("@"):
                tags_part, rest = line.split(" ", 1)
                tags = {k:v for k,v in [t.split("=", 1) for t in tags_part[1:].split(";")]}
                line = rest
            
            # Extract User & Message
            # :nick!user@host PRIVMSG #channel :msg
            prefix, rest = line.split(" PRIVMSG ", 1)
            channel, msg = rest.split(" :", 1)
            
            user_match = re.search(r':(\w+)!', prefix)
            username = user_match.group(1).lower() if user_match else "unknown"
            
            if username == BOT_NICKNAME.lower():
                return

            self.remember_privileged_badges(username, tags)
            
            msg_id = tags.get('id')
            self.record_activity(username, msg)
            
            if msg.startswith("!"):
                await self.handle_command(username, msg, msg_id)
            else:
                self.last_user_messages[username] = msg
                
        except Exception as e:
            logger.error(f"Помилка парсера: {e} with line: {line}")

    # ==== SPECIFIC FEATURES ====

    def record_activity(self, user, msg):
        self.last_seen[user] = {
            "ts": time.time(),
            "msg": msg
        }

    async def prune_inactive_users(self):
        while self.running:
            await asyncio.sleep(60)
            now = time.time()
            # Clean last_seen
            stale = [u for u, d in self.last_seen.items() if now - d["ts"] > ACTIVE_WINDOW_SECONDS]
            for u in stale:
                del self.last_seen[u]
                self.last_user_messages.pop(u, None)
            
            # Clean voteban data
            expired = [u for u, d in self.voteban_data.items() if now - d.get("last_vote_time", 0) > VOTE_EXPIRE_SECONDS]
            for u in expired:
                del self.voteban_data[u]

    async def handle_command(self, user, msg, msg_id):
        parts = msg.split()
        trigger = parts[0].lower()
        args = parts[1:]

        # 1. !гад
        if trigger == "!гад":
            target = args[0].lstrip('@') if args else user
            # Validate
            if not re.match(r'^[a-zA-Zа-яА-ЯёЁіІїЇєЄґҐ0-9_]{2,25}$', target):
                target = user
            
            # Check activity
            user_data = self.last_seen.get(target.lower())
            if not user_data or (time.time() - user_data['ts'] > ACTIVE_WINDOW_SECONDS):
                 await self.send_chat_message(f"@{target} не активний(а) останні 15 хв.", reply_id=msg_id)
                 return

            percent = random.randint(0, 100)
            grade = self.gad_grade_for(percent)
            
            await self.send_chat_message(f"@{target} {percent}% {grade}", reply_id=msg_id)
            return

        # 2. !хтогад (Delayed)
        # cyrillic 'а' = U+0430, latin 'a' = U+0061
        if trigger == "!хтогад": # Cyrillic 'а'
            asyncio.create_task(self.cmd_khtohad(msg_id))
            return
            
        if trigger == "!хтогaд": # Latin 'a'
            asyncio.create_task(self.cmd_khtohad(msg_id, override_winner="sqmarshall"))
            return

        # 3. !voteban
        if trigger == "!voteban":
            await self.cmd_voteban(user, args, msg_id)
            return

        # 4. !мда
        if trigger == "!мда":
            last_msg = self.last_user_messages.get(user.lower())
            if last_msg:
                fixed = fix_layout_latin_to_cyrillic(last_msg)
                await self.send_chat_message(f"гад хотів сказати: «{fixed}»", reply_id=msg_id)
            else:
                 await self.send_chat_message("Немає попереднього повідомлення.", reply_id=msg_id)
            return
            
        # 5. !socials
        if trigger in ["!соц", "!socials", "!сс"]:
            await self.send_chat_message(SOCIALS_MESSAGE, reply_id=msg_id)
            return

        # 6. Custom Commands
        await self.handle_custom_command(user, msg, msg_id)

    async def cmd_khtohad(self, msg_id, override_winner=None):
        """Async delayed task for dramatic effect."""
        try:
            await asyncio.sleep(5)
            await self.send_chat_message("sqmarsHsearch Пошук гада \nsqmarsHsearch", reply_id=msg_id)
            await asyncio.sleep(2)
            
            now = time.time()
            candidates = [
                username for username, activity in self.last_seen.items()
                if username != BOT_NICKNAME.lower()
                and now - activity["ts"] <= ACTIVE_WINDOW_SECONDS
            ]

            preferred = override_winner.lower() if override_winner else None
            if preferred and preferred in candidates:
                winner = preferred
            else:
                winner = random.choice(candidates) if candidates else None

            if winner:
                await self.send_chat_message(f"Гада знайдено: це @{winner} sqmarsHGAD", reply_id=msg_id)
            else:
                await self.send_chat_message("Ніхто не пише... гадів нема?", reply_id=msg_id)
        except Exception as e:
            logger.error(f"Error in ktohad: {e}")

    async def cmd_voteban(self, author, args, msg_id):
        if not args:
            await self.send_chat_message(f"❌ @{author}, вкажи користувача: !voteban <нік>", reply_id=msg_id)
            return

        target = args[0].lstrip('@').lower()
        if target == author.lower():
            await self.send_chat_message(f"😏 @{author}, себе банити не можна.", reply_id=msg_id)
            return
            
        if target in self.dynamic_immune_users:
            await self.send_chat_message(f"🛡️ @{target} має імунітет.", reply_id=msg_id)
            return

        data = self.voteban_data.setdefault(target, {"count": 0, "voters": set(), "last_vote_time": time.time()})
        
        if author.lower() in data["voters"]:
            await self.send_chat_message(f"⚠️ @{author}, ви вже голосували.", reply_id=msg_id)
            return
            
        data["voters"].add(author.lower())
        data["count"] += 1
        data["last_vote_time"] = time.time()
        
        if data["count"] >= VOTE_LIMIT:
            success = await self.timeout_user(target, TIMEOUT_SECONDS, "Voteban by chat")
            if success:
                await self.send_chat_message(
                    f"🚫 @{target} отримує тайм-аут на {TIMEOUT_SECONDS}с. ({data['count']} голосів)", 
                    reply_id=msg_id
                )
                del self.voteban_data[target]
            else:
                await self.send_chat_message(f"❌ Не вдалося забанити @{target}. Перевірте права.", reply_id=msg_id)
        else:
            await self.send_chat_message(
                f"🗳️ @{author} за бан @{target}. {data['count']}/{VOTE_LIMIT}", 
                reply_id=msg_id
            )

    async def handle_custom_command(self, user, msg, msg_id):
        msg_lower = msg.lower()
        
        for trigger, info in self.custom_commands.items():
            if not isinstance(info, dict) or not info.get("active", True):
                continue
                
            trigger_key = trigger.lower()
            t_type = info.get("trigger_type", "exact")
            match = False
            
            if t_type == "exact" and msg_lower == trigger_key: match = True
            elif t_type == "startswith" and msg_lower.startswith(trigger_key): match = True
            elif t_type == "contains" and trigger_key in msg_lower: match = True
            elif t_type == "regex":
                try:
                    if re.search(info.get("trigger_regex", ""), msg_lower): match = True
                except: pass
            
            if match:
                response = info.get("response", "")
                if isinstance(response, list):
                    response = random.choice(response)
                
                # Vars
                response = response.replace("{user}", user).replace("{channel}", BROADCASTER_NAME)
                
                if "{target}" in response:
                    parts = msg.split()
                    target = parts[1] if len(parts) > 1 else info.get("default_target", user)
                    # Simple sanitize
                    if not re.match(r'^[\wа-яА-Я]+$', target): target = user
                    response = response.replace("{target}", target)
                
                await self.send_chat_message(response, reply_id=msg_id)
                break

if __name__ == "__main__":
    bot = TwitchBot()
    try:
        asyncio.run(bot.start())
    except KeyboardInterrupt:
        pass
    except Exception as e:
        logger.fatal(f"Критична помилка: {e}")
