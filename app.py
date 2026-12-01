"""
Telegram Session Checker Bot (Aiogram 3 + Telethon)
===================================================
Бот и скрипт для проверки Telegram .session файлов (по отдельности или в .zip).
"""
import os
import sys
import shutil
import zipfile
import asyncio
import logging
import argparse
import tempfile
import re
from html import escape
from html.parser import HTMLParser
from urllib.parse import urlsplit, urljoin, parse_qs, urlencode
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import List, Dict, Any

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - [%(levelname)s] - %(name)s - %(message)s"
)
logger = logging.getLogger("SessionChecker")

# ----------------- КОНФИГУРАЦИЯ ПО УМОЛЧАНИЮ -----------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DEFAULT_API_ID = int(os.getenv("API_ID", "34910343"))
DEFAULT_API_HASH = os.getenv("API_HASH", "d20860d195501ba0993b794f952b1ef1")
MAX_SESSIONS_PER_BATCH = 50_000
CONCURRENCY_LIMIT = 8
REQUEST_TIMEOUT_SECONDS = 25
GIFTS_TIMEOUT_SECONDS = 120
DISCONNECT_TIMEOUT_SECONDS = 5
PROGRESS_TIMEOUT_SECONDS = 5
BOT_API_URL = os.getenv("BOT_API_URL", "").rstrip("/")
MAX_FILE_SIZE = 300 * 1024 * 1024
CLOUD_MAX_FILE_SIZE = 20 * 1024 * 1024
FILE_TRANSFER_TIMEOUT_SECONDS = 1800

# ----------------- ПРОВЕРКА БИБЛИОТЕК -----------------
try:
    from telethon import TelegramClient
    from telethon.tl.functions.account import GetAuthorizationsRequest
    from telethon.tl.functions.payments import GetSavedStarGiftsRequest
    from telethon.tl.functions.help import GetAppConfigRequest
    from telethon.tl.types import InputPeerSelf, StarGift, StarGiftUnique, JsonObject
    from telethon.errors import (
        AuthKeyUnregisteredError,
        UserDeactivatedError,
        UserDeactivatedBanError,
        SessionPasswordNeededError,
        SessionRevokedError,
        FloodWaitError,
        FrozenMethodInvalidError
    )
except ImportError:
    TelegramClient = None
    logger.error("Библиотека 'telethon' не установлена. Установите: pip install telethon")

try:
    import pandas as pd
except ImportError:
    pd = None

try:
    from aiogram import Bot, Dispatcher, types, F
    from aiogram.filters import CommandStart
    from aiogram.types import FSInputFile
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.client.telegram import TelegramAPIServer
except ImportError:
    Bot, Dispatcher, types, F = None, None, None, None


class SessionCheckerEngine:
    """Ядро проверки сессий через MTProto API Telegram (Telethon)"""
    def __init__(self, api_id: int = DEFAULT_API_ID, api_hash: str = DEFAULT_API_HASH, concurrency: int = CONCURRENCY_LIMIT):
        if TelegramClient is None:
            raise RuntimeError("Telethon не установлен. Запустите: pip install -r requirements.txt")
        if concurrency < 1:
            raise ValueError("Количество потоков должно быть больше нуля")
        self.api_id = api_id
        self.api_hash = api_hash
        self.semaphore = asyncio.Semaphore(concurrency)

    async def check_single_session(self, session_path: str) -> Dict[str, Any]:
        session_file = Path(session_path)
        session_str = str(session_file)

        result: Dict[str, Any] = {
            "file_name": session_file.name,
            "status": "Unknown",
            "is_valid": False,
            "error_message": None,
            "user_id": None,
            "phone": None,
            "username": None,
            "first_name": None,
            "total_sessions_count": 0,
            "other_sessions_count": 0,
            "authorizations": [],
            "gifts": [],
            "gifts_count": None,
            "regular_gifts_count": None,
            "nft_gifts_count": None,
            "gifts_error": None,
            "is_frozen": None,
            "freeze_error": None,
            "last_other_activity": None,
            "inactive_7_days": None,
        }

        if not session_file.is_file():
            result["status"] = "Error"
            result["error_message"] = "Файл сессии не найден"
            return result

        client = None
        try:
            async with self.semaphore:
                client = TelegramClient(
                    session_str, self.api_id, self.api_hash,
                    flood_sleep_threshold=0,
                    request_retries=1,
                    connection_retries=1,
                )
                try:
                    await asyncio.wait_for(client.connect(), timeout=REQUEST_TIMEOUT_SECONDS)
                    if not await asyncio.wait_for(client.is_user_authorized(), timeout=REQUEST_TIMEOUT_SECONDS):
                        result["status"] = "Unauthorized / Revoked"
                        result["error_message"] = "Сессия не авторизована или отозвана"
                        return result

                    me = await asyncio.wait_for(client.get_me(), timeout=REQUEST_TIMEOUT_SECONDS)
                    if not me:
                        result["status"] = "Empty User"
                        result["error_message"] = "Не удалось получить профиль пользователя"
                        return result

                    result["user_id"] = me.id
                    result["phone"] = f"+{me.phone}" if me.phone else "N/A"
                    result["username"] = f"@{me.username}" if me.username else "N/A"
                    result["first_name"] = me.first_name or "N/A"

                    auths_resp = await asyncio.wait_for(client(GetAuthorizationsRequest()), timeout=REQUEST_TIMEOUT_SECONDS)
                    authorizations_list = auths_resp.authorizations

                    result["total_sessions_count"] = len(authorizations_list)
                    result["other_sessions_count"] = max(0, len(authorizations_list) - 1)

                    auth_records = []
                    for auth in authorizations_list:
                        date_active_dt = auth.date_active
                        date_created_dt = auth.date_created
                        date_active_str = date_active_dt.strftime("%Y-%m-%d %H:%M:%S UTC") if date_active_dt else "N/A"
                        date_created_str = date_created_dt.strftime("%Y-%m-%d %H:%M:%S UTC") if date_created_dt else "N/A"

                        record = {
                            "is_current": getattr(auth, 'current', False),
                            "hash": getattr(auth, 'hash', None),
                            "device_model": getattr(auth, 'device_model', 'Unknown device'),
                            "platform": getattr(auth, 'platform', 'Unknown platform'),
                            "system_version": getattr(auth, 'system_version', ''),
                            "app_name": getattr(auth, 'app_name', 'Telegram App'),
                            "app_version": getattr(auth, 'app_version', ''),
                            "ip": getattr(auth, 'ip', 'N/A'),
                            "country": getattr(auth, 'country', 'N/A'),
                            "region": getattr(auth, 'region', 'N/A'),
                            "date_created": date_created_str,
                            "date_active": date_active_str,
                            "raw_date_active": date_active_dt
                        }
                        auth_records.append(record)

                    auth_records.sort(
                        key=lambda x: (not x["is_current"], -(x["raw_date_active"].timestamp() if x["raw_date_active"] else 0))
                    )
                    result["authorizations"] = auth_records
                    other_auths = [auth for auth in auth_records if not auth["is_current"]]
                    if other_auths and all(auth["raw_date_active"] for auth in other_auths):
                        dates = [auth["raw_date_active"].replace(tzinfo=timezone.utc)
                                 if auth["raw_date_active"].tzinfo is None else auth["raw_date_active"]
                                 for auth in other_auths]
                        latest = max(dates).astimezone(timezone.utc)
                        result["last_other_activity"] = latest.strftime("%Y-%m-%d %H:%M:%S UTC")
                        result["inactive_7_days"] = datetime.now(timezone.utc) - latest > timedelta(days=7)
                    result["is_valid"] = True
                    result["status"] = "Active / Valid"
                    try:
                        gifts = await asyncio.wait_for(
                            self.get_gifts(client), timeout=GIFTS_TIMEOUT_SECONDS
                        )
                        result["gifts"] = gifts
                        result["gifts_count"] = len(gifts)
                        result["nft_gifts_count"] = sum(gift["is_unique"] for gift in gifts)
                        result["regular_gifts_count"] = len(gifts) - result["nft_gifts_count"]
                    except asyncio.TimeoutError:
                        result["gifts_error"] = "Telegram не ответил вовремя при проверке подарков"
                    except FloodWaitError as e:
                        result["gifts_error"] = f"Лимит запросов Telegram, ожидание {e.seconds} сек."
                    except FrozenMethodInvalidError as e:
                        result["is_frozen"] = True
                        result["status"] = "Frozen"
                        result["gifts_error"] = str(e)
                    except Exception as e:
                        result["gifts_error"] = f"{type(e).__name__}: {e}"

                    try:
                        response = await asyncio.wait_for(
                            client(GetAppConfigRequest(hash=0)), timeout=REQUEST_TIMEOUT_SECONDS
                        )
                        if not isinstance(response.config, JsonObject):
                            raise ValueError("Telegram вернул неизвестный формат конфигурации")
                        config = {entry.key: getattr(entry.value, "value", None)
                                  for entry in response.config.value}
                        frozen = any(isinstance(config.get(key), (int, float)) and config[key] > 0
                                     for key in ("freeze_since_date", "freeze_until_date"))
                        # A confirmed FROZEN_METHOD_INVALID must not be overwritten by config.
                        result["is_frozen"] = result["is_frozen"] is True or frozen
                        if result["is_frozen"]:
                            result["status"] = "Frozen"
                    except FrozenMethodInvalidError:
                        result["is_frozen"] = True
                        result["status"] = "Frozen"
                    except Exception as e:
                        result["freeze_error"] = f"{type(e).__name__}: {e}"

                except asyncio.TimeoutError:
                    result["status"] = "Timeout"
                    result["error_message"] = "Telegram не ответил вовремя. Возможно, сессия повреждена или сеть медленная."
                except (AuthKeyUnregisteredError, SessionRevokedError):
                    result["status"] = "Dead / Revoked"
                    result["error_message"] = "Ключ авторизации недействителен (сессия удалена)"
                except FrozenMethodInvalidError as e:
                    result["is_frozen"] = True
                    result["status"] = "Frozen"
                    result["error_message"] = str(e)
                except (UserDeactivatedError, UserDeactivatedBanError):
                    result["status"] = "Banned / Deactivated"
                    result["error_message"] = "Аккаунт заблокирован или удален Telegram"
                except SessionPasswordNeededError:
                    result["status"] = "2FA Password Needed"
                    result["error_message"] = "Требуется пароль двухфакторной аутентификации"
                except FloodWaitError as e:
                    result["status"] = "FloodWait"
                    result["error_message"] = f"Лимит запросов Telegram, ожидание {e.seconds} сек."
                except Exception as e:
                    result["status"] = "Error"
                    result["error_message"] = f"{type(e).__name__}: {str(e)}"
                finally:
                    try:
                        await asyncio.wait_for(client.disconnect(), timeout=DISCONNECT_TIMEOUT_SECONDS)
                    except asyncio.TimeoutError:
                        logger.warning("Тайм-аут отключения сессии %s", session_file.name)
                    except Exception:
                        pass
        except Exception as e:
            result["status"] = "Error"
            result["error_message"] = f"{type(e).__name__}: {str(e)}"
        return result

    async def get_gifts(self, client) -> List[Dict[str, Any]]:
        gifts = []
        offset = ""
        seen_offsets = set()
        while True:
            if offset in seen_offsets:
                raise ValueError("Telegram повторил страницу подарков; проверка не завершена")
            seen_offsets.add(offset)
            page = await asyncio.wait_for(
                client(GetSavedStarGiftsRequest(peer=InputPeerSelf(), offset=offset, limit=100)),
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            for saved in page.gifts:
                gift = saved.gift
                if not isinstance(gift, (StarGift, StarGiftUnique)):
                    raise ValueError("Telegram вернул неизвестный тип подарка")
                is_unique = isinstance(gift, StarGiftUnique)
                slug = gift.slug if is_unique else None
                gifts.append({
                    "id": str(gift.id),
                    "title": getattr(gift, "title", None) or f"Подарок {gift.id}",
                    "is_unique": is_unique,
                    "number": gift.num if is_unique else None,
                    "url": f"https://t.me/nft/{slug}" if slug else None,
                    "hidden": bool(saved.unsaved),
                    "date": saved.date.strftime("%Y-%m-%d %H:%M:%S UTC") if saved.date else None,
                })
            offset = page.next_offset
            if not offset:
                return gifts

    async def check_multiple_sessions(self, session_files: List[str], progress_callback=None) -> List[Dict[str, Any]]:
        tasks = []
        total = len(session_files)
        completed = 0

        async def worker(f_path):
            nonlocal completed
            res = await self.check_single_session(f_path)
            completed += 1
            if progress_callback:
                try:
                    await asyncio.wait_for(progress_callback(completed, total), timeout=PROGRESS_TIMEOUT_SECONDS)
                except Exception:
                    pass
            return res

        for f in session_files:
            tasks.append(asyncio.create_task(worker(f)))

        results = await asyncio.gather(*tasks, return_exceptions=False)
        return results


def format_gift_summary(data: Dict[str, Any]) -> str:
    if data.get("gifts_count") is None:
        return f"🎁 Подарки: не проверены — {data.get('gifts_error') or 'проверка недоступна'}"
    return (
        f"🎁 Подарки: {data['gifts_count']} "
        f"(обычных: {data['regular_gifts_count']}, коллекционных NFT: {data['nft_gifts_count']})"
    )


def format_activity_summary(data):
    inactive = data.get("inactive_7_days")
    activity = ("неизвестна (нет других устройств или даты)" if inactive is None else
                f"{data['last_other_activity']} — " +
                ("неактивны больше 7 дней" if inactive else "есть активность за последние 7 дней"))
    frozen = data.get("is_frozen")
    freeze_status = "да" if frozen is True else "нет" if frozen is False else "не проверена"
    error = f" — {data['freeze_error']}" if data.get("freeze_error") else ""
    return f"🕒 Другие устройства: {activity}\n❄️ Заморозка: {freeze_status}{error}"


ARCHIVE_LABELS = {
    "single_sessions": "🟢 Сессии с 1 подключением",
    "multi_sessions": "⚠️ Сессии с несколькими подключениями",
    "inactive_7_days": "🕒 Другие устройства неактивны больше 7 дней",
    "frozen_sessions": "❄️ Замороженные аккаунты",
    "nft_sessions": "💎 Сессии аккаунтов с NFT-подарками (дополнительный архив)",
}


def session_category(result):
    if result.get("is_frozen") is True:
        return "frozen_sessions"
    if not result["is_valid"]:
        return None
    if result.get("inactive_7_days") is True:
        return "inactive_7_days"
    return "single_sessions" if result["total_sessions_count"] == 1 else "multi_sessions"


def create_session_archives(results, session_files, output_dir):
    groups = {key: [] for key in ARCHIVE_LABELS}
    for index, (result, filename) in enumerate(zip(results, session_files), start=1):
        source = Path(filename)
        if not source.exists():
            continue
        category = session_category(result)
        if category:
            groups[category].append((index, source))
        if result["is_valid"] and (result.get("nft_gifts_count") or 0) > 0:
            groups["nft_sessions"].append((index, source))
    archives = []
    for category, files in groups.items():
        if not files:
            continue
        path = Path(output_dir) / f"{category}.zip"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for index, source in files:
                archive.write(source, arcname=f"{index}_{source.name}")
        archives.append((category, path, len(files)))
    return archives


def format_single_result_text(data: Dict[str, Any]) -> str:
    # Escape values from filenames, Telegram profiles and exception messages.
    data = {key: escape(str(value)) if isinstance(value, str) else value
            for key, value in data.items()}
    data["authorizations"] = [
        {key: escape(str(value)) if isinstance(value, str) else value
         for key, value in auth.items()} for auth in data["authorizations"]
    ]
    if not data["is_valid"]:
        return (
            f"❌ <b>Файл:</b> <code>{data['file_name']}</code>\n"
            f"<b>Статус:</b> <code>{data['status']}</code>\n"
            f"<b>Причина:</b> {data['error_message'] or 'Ошибка подключения'}\n"
            f"{format_activity_summary(data)}"
        )

    lines = [
        f"📱 <b>Отчет по сессии:</b> <code>{data['file_name']}</code>",
        f"👤 <b>Пользователь:</b> {data['first_name']} ({data['username']})",
        f"📞 <b>Телефон:</b> <code>{data['phone']}</code> | <b>ID:</b> <code>{data['user_id']}</code>",
        f"📊 <b>Всего сессий на аккаунте:</b> <b>{data['total_sessions_count']}</b> "
        f"(включая эту: 1, сторонних: {data['other_sessions_count']})",
        format_gift_summary(data),
        format_activity_summary(data),
    ]
    for gift in data.get("gifts", []):
        title = escape(gift["title"])
        kind = "Коллекционный NFT" if gift["is_unique"] else "Обычный"
        if gift["number"] is not None:
            title += f" #{gift['number']}"
        if gift["url"]:
            title = f'<a href="{escape(gift["url"])}">{title}</a>'
        hidden = " (скрыт из профиля)" if gift["hidden"] else ""
        lines.append(f"• {kind}: {title}{hidden}")
    lines.extend(["", "<b>Список авторизованных сессий:</b>"])
    for idx, auth in enumerate(data["authorizations"], start=1):
        flag = "🟢 [ТЕКУЩАЯ СЕССИЯ]" if auth["is_current"] else "⚪ [ДРУГАЯ СЕССИЯ]"
        lines.append(
            f"\n<b>{idx}. {flag}</b>\n"
            f"• <b>Устройство:</b> {auth['device_model']} ({auth['platform']} {auth['system_version']})\n"
            f"• <b>Приложение:</b> {auth['app_name']} {auth['app_version']}\n"
            f"• <b>IP и страна:</b> <code>{auth['ip']}</code> ({auth['country']}, {auth['region']})\n"
            f"• <b>Создана:</b> <code>{auth['date_created']}</code>\n"
            f"• <b>Активность (в сети):</b> <b><code>{auth['date_active']}</code></b>"
        )
    return "\n".join(lines)


def generate_excel_report(results: List[Dict[str, Any]], output_filepath: str):
    accounts_rows = []
    sessions_rows = []
    gifts_rows = []
    for res in results:
        accounts_rows.append({
            "Файл": res["file_name"],
            "Статус": res["status"],
            "Валидна": "Да" if res["is_valid"] else "Нет",
            "Телефон": res["phone"],
            "Username": res["username"],
            "Имя": res["first_name"],
            "User ID": res["user_id"],
            "Всего сессий на аккаунте": res["total_sessions_count"],
            "Сторонних сессий": res["other_sessions_count"],
            "Ошибка/Детали": res["error_message"],
            "Подарки проверены": "Да" if res.get("gifts_count") is not None else "Нет",
            "Всего подарков": res.get("gifts_count"),
            "Обычных подарков": res.get("regular_gifts_count"),
            "Коллекционных NFT-подарков": res.get("nft_gifts_count"),
            "Ошибка проверки подарков": res.get("gifts_error"),
            "Заморожен": {True: "Да", False: "Нет", None: "Не проверено"}[res.get("is_frozen")],
            "Ошибка проверки заморозки": res.get("freeze_error"),
            "Последняя активность других устройств": res.get("last_other_activity"),
            "Другие устройства неактивны >7 дней": {True: "Да", False: "Нет", None: "Неизвестно"}[res.get("inactive_7_days")],
        })
        if res["is_valid"]:
            for auth in res["authorizations"]:
                sessions_rows.append({
                    "Файл аккаунта": res["file_name"],
                    "Телефон": res["phone"],
                    "Username": res["username"],
                    "Тип сессии": "Текущая (входной файл)" if auth["is_current"] else "Сторонняя / Другая",
                    "Устройство": auth["device_model"],
                    "Платформа": auth["platform"],
                    "ОС": auth["system_version"],
                    "Приложение": auth["app_name"],
                    "Версия": auth["app_version"],
                    "IP": auth["ip"],
                    "Страна": auth["country"],
                    "Регион": auth["region"],
                    "Дата создания": auth["date_created"],
                    "Последняя активность (в сети)": auth["date_active"]
                })
            for gift in res.get("gifts", []):
                gifts_rows.append({
                    "Файл аккаунта": res["file_name"],
                    "User ID": res["user_id"],
                    "Тип": "Коллекционный NFT" if gift["is_unique"] else "Обычный",
                    "ID подарка": gift["id"],
                    "Название": gift["title"],
                    "Номер": gift["number"],
                    "Ссылка": gift["url"],
                    "Скрыт из профиля": "Да" if gift["hidden"] else "Нет",
                    "Дата получения": gift["date"],
                })

    df_accounts = pd.DataFrame(accounts_rows)
    df_sessions = pd.DataFrame(sessions_rows)
    with pd.ExcelWriter(output_filepath, engine="openpyxl") as writer:
        df_accounts.to_excel(writer, sheet_name="Аккаунты", index=False)
        if not df_sessions.empty:
            df_sessions.to_excel(writer, sheet_name="Активные сессии", index=False)
        else:
            pd.DataFrame([{"Инфо": "Нет валидных активных сессий"}]).to_excel(writer, sheet_name="Активные сессии", index=False)
        pd.DataFrame(gifts_rows, columns=[
            "Файл аккаунта", "User ID", "Тип", "ID подарка", "Название",
            "Номер", "Ссылка", "Скрыт из профиля", "Дата получения",
        ]).to_excel(writer, sheet_name="Подарки", index=False)


def google_drive_download_url(link):
    parts = urlsplit(link.strip())
    if (parts.scheme != "https" or parts.hostname != "drive.google.com"
            or parts.username or parts.password or parts.port not in (None, 443)):
        raise ValueError("Отправьте публичную HTTPS-ссылку на файл Google Диска.")
    match = re.fullmatch(r"/file/d/([A-Za-z0-9_-]+)(?:/view|/edit|/preview)?/?", parts.path)
    query = parse_qs(parts.query)
    file_id = match.group(1) if match else query.get("id", [""])[0]
    if not match and parts.path not in ("/open", "/uc"):
        file_id = ""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", file_id):
        raise ValueError("Нужна ссылка на отдельный файл, а не папку Google Диска.")
    params = {"id": file_id, "export": "download"}
    if "resourcekey" in query:
        params["resourcekey"] = query["resourcekey"][0]
    return "https://drive.usercontent.google.com/download?" + urlencode(params)


class DriveConfirmationParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_form = False
        self.params = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.in_form = attrs.get("action") == "https://drive.usercontent.google.com/download"
        elif tag == "input" and self.in_form and attrs.get("type") == "hidden" and attrs.get("name"):
            self.params[attrs["name"]] = attrs.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self.in_form = False


async def download_google_drive(link, work_dir):
    import aiohttp

    url = google_drive_download_url(link)
    timeout = aiohttp.ClientTimeout(total=FILE_TRANSFER_TIMEOUT_SECONDS, sock_read=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for _ in range(6):
            parts = urlsplit(url)
            # Only Google download hosts may be contacted, including on redirects.
            if (parts.scheme != "https" or parts.username or parts.password
                    or parts.port not in (None, 443)
                    or parts.hostname not in ("drive.google.com", "drive.usercontent.google.com")):
                raise ValueError("Google Диск перенаправил загрузку на неподдерживаемый адрес.")
            async with session.get(url, allow_redirects=False) as response:
                if response.status in (301, 302, 303, 307, 308):
                    url = urljoin(url, response.headers.get("Location", ""))
                    continue
                if response.status != 200:
                    raise ValueError("Google Диск не отдал файл. Проверьте публичный доступ и квоту скачивания.")
                if response.content_type == "text/html":
                    parser = DriveConfirmationParser()
                    html = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        html.extend(chunk)
                        if len(html) > 256 * 1024:
                            raise ValueError("Слишком большая страница ответа Google Диска.")
                    parser.feed(html.decode("utf-8", errors="replace"))
                    if not parser.params.get("id") or not parser.params.get("confirm"):
                        raise ValueError("Нет доступа к файлу или превышена квота Google Диска. Включите доступ всем по ссылке.")
                    url = "https://drive.usercontent.google.com/download?" + urlencode(parser.params)
                    continue
                disposition = response.content_disposition
                file_name = Path(((disposition.filename if disposition else None) or "").replace("\\", "/")).name
                if not file_name.endswith((".zip", ".session")):
                    raise ValueError("На Google Диске должен быть файл .zip или .session.")
                if response.content_length is not None and response.content_length > MAX_FILE_SIZE:
                    raise ValueError("Файл слишком большой. Максимальный размер: 300 МБ.")
                destination = work_dir / file_name
                size = 0
                try:
                    with destination.open("wb") as output:
                        async for chunk in response.content.iter_chunked(64 * 1024):
                            size += len(chunk)
                            if size > MAX_FILE_SIZE:
                                raise ValueError("Файл слишком большой. Максимальный размер: 300 МБ.")
                            output.write(chunk)
                except BaseException:
                    destination.unlink(missing_ok=True)
                    raise
                return destination
    raise ValueError("Google Диск не отдал файл после перенаправлений и подтверждения загрузки.")


def create_bot_app():
    if Bot is None:
        raise RuntimeError("Aiogram 3 не установлен! Запустите: pip install aiogram")

    if not BOT_TOKEN:
        raise RuntimeError("Укажите BOT_TOKEN в переменных окружения")
    session_options = {"timeout": FILE_TRANSFER_TIMEOUT_SECONDS}
    if BOT_API_URL:
        session_options["api"] = TelegramAPIServer.from_base(BOT_API_URL, is_local=True)
    bot = Bot(token=BOT_TOKEN, session=AiohttpSession(**session_options))
    dp = Dispatcher()
    engine = SessionCheckerEngine()

    @dp.message(CommandStart())
    async def cmd_start(message: types.Message):
        await message.answer(
            "👋 <b>Привет! Я бот для проверки Telegram-сессий.</b>\n\n"
            "🔍 <b>Что я умею:</b>\n"
            "1. Заходить в сессию и определять, живой ли аккаунт.\n"
            "2. Показывать общее количество сессий на аккаунте.\n"
            "3. Показывать активность каждой сессии (устройство, IP, время в сети).\n"
            "4. Разделять и присылать архивы: чистые (1 сессия) и подозрительные (>1 сессии).\n"
            "5. Проверять обычные и коллекционные NFT-подарки Telegram (только чтение).\n"
            "6. Отдельные ZIP: неактивные другие устройства (>7 дней) и замороженные аккаунты.\n"
            "7. Дополнительный nft_sessions.zip — аккаунты с NFT-подарками.\n\n"
            "Отправьте мне <code>.session</code> файл или <code>.zip</code> архив!\n"
            + ("📦 Максимальный размер файла: 300 МБ." if BOT_API_URL else
               "📦 Максимальный размер вложения: 20 МБ.")
            + "\n🔗 Или отправьте публичную ссылку Google Диска на .zip/.session до 300 МБ."
            + f"\n📂 За один запуск проверяю до {MAX_SESSIONS_PER_BATCH} сессий.",
            parse_mode="HTML"
        )

    @dp.message(F.document)
    async def handle_document(message: types.Message):
        doc = message.document
        file_name = Path((doc.file_name or "").replace("\\", "/")).name
        if not file_name.endswith((".session", ".zip")):
            await message.reply("❌ Пожалуйста, отправьте файл с расширением <code>.session</code> или <code>.zip</code> архив.", parse_mode="HTML")
            return

        if doc.file_size is None:
            await message.reply("❌ Не удалось определить размер файла. Отправьте его повторно.")
            return
        if doc.file_size > MAX_FILE_SIZE:
            await message.reply("❌ Файл слишком большой. Максимальный размер: 300 МБ.")
            return
        if not BOT_API_URL and doc.file_size > CLOUD_MAX_FILE_SIZE:
            await message.reply(
                "❌ Облачный Telegram Bot API скачивает файлы только до 20 МБ. "
                "Отправьте публичную ссылку Google Диска на файл до 300 МБ "
                "или настройте локальный Bot API (BOT_API_URL)."
            )
            return

        async def download(work_dir):
            download_path = work_dir / file_name
            await bot.download(doc, destination=download_path, timeout=FILE_TRANSFER_TIMEOUT_SECONDS)
            return download_path

        await process_upload(message, download)

    @dp.message(F.text)
    async def handle_drive_link(message: types.Message):
        link = message.text.strip()
        try:
            google_drive_download_url(link)
        except ValueError as error:
            await message.reply(str(error))
            return

        async def download(work_dir):
            return await download_google_drive(link, work_dir)

        await process_upload(message, download)

    async def process_upload(message, download):
        status_msg = await message.reply("⏳ Загружаю файл...")
        work_dir = Path(tempfile.mkdtemp(prefix="session_checker_"))

        try:
            download_path = await download(work_dir)
            if download_path.stat().st_size > MAX_FILE_SIZE:
                await status_msg.edit_text("❌ Файл слишком большой. Максимальный размер: 300 МБ.")
                return

            if download_path.suffix == ".zip":
                with zipfile.ZipFile(download_path, 'r') as z:
                    z.extractall(work_dir)
                all_sessions = list(work_dir.rglob("*.session"))
                if not all_sessions:
                    await status_msg.edit_text("❌ В архиве не найдено файлов <code>.session</code>.", parse_mode="HTML")
                    return
                session_files = [str(p) for p in all_sessions[:MAX_SESSIONS_PER_BATCH]]
            else:
                session_files = [str(download_path)]

            total_count = len(session_files)
            last_update_time = [datetime.now()]

            async def progress(done, total):
                now = datetime.now()
                if (now - last_update_time[0]).total_seconds() >= 2.0 or done == total:
                    last_update_time[0] = now
                    try:
                        await status_msg.edit_text(f"🔄 <b>Проверка сессий:</b> {done}/{total}...\nПожалуйста, подождите.", parse_mode="HTML")
                    except Exception:
                        pass

            await status_msg.edit_text(f"🚀 Начинаю проверку {total_count} сессий...", parse_mode="HTML")
            results = await engine.check_multiple_sessions(session_files, progress_callback=progress)

            archives = create_session_archives(results, session_files, work_dir)
            counts = {category: count for category, _, count in archives}
            single_count = counts.get("single_sessions", 0)
            multi_count = counts.get("multi_sessions", 0)

            if total_count == 1:
                text = format_single_result_text(results[0])
                if len(text) > 4000:
                    report_path = work_dir / "report.html"
                    report_path.write_text(text, encoding="utf-8")
                    await message.reply_document(FSInputFile(report_path))
                    text = "✅ Проверка завершена. Полный отчёт — в прикреплённом файле."
                await status_msg.edit_text(text, parse_mode="HTML")
            else:
                valid_count = sum(1 for r in results if r["is_valid"])
                invalid_count = total_count - valid_count
                gifts_checked = sum(r.get("gifts_count") is not None for r in results)
                regular_gifts = sum(r.get("regular_gifts_count") or 0 for r in results)
                nft_gifts = sum(r.get("nft_gifts_count") or 0 for r in results)
                summary_text = (
                    f"✅ <b>Проверка завершена!</b>\n\n"
                    f"📦 Всего проверено файлов: <b>{total_count}</b>\n"
                    f"🟢 Живых / Валидных: <b>{valid_count}</b>\n"
                    f"🔴 Невалидных / Ошибок: <b>{invalid_count}</b>\n\n"
                    f"🔒 <b>Только 1 сессия (чистые):</b> <b>{single_count}</b> шт.\n"
                    f"⚠️ <b>Много сессий (>1):</b> <b>{multi_count}</b> шт.\n\n"
                    f"🕒 Другие устройства неактивны >7 дней: <b>{counts.get('inactive_7_days', 0)}</b>\n"
                    f"❄️ Замороженных: <b>{counts.get('frozen_sessions', 0)}</b>\n"
                    f"Заморозка не проверена: <b>{sum(r.get('is_frozen') is None for r in results)}</b>\n"
                    f"🎁 Обычных подарков: <b>{regular_gifts}</b>\n"
                    f"💎 Коллекционных NFT-подарков: <b>{nft_gifts}</b>\n"
                    f"📦 Сессий в дополнительном NFT-архиве: <b>{counts.get('nft_sessions', 0)}</b>\n"
                    f"Подарки проверены у <b>{gifts_checked}/{valid_count}</b> валидных файлов сессий.\n"
                    "Если один аккаунт загружен несколько раз, его подарки учитываются повторно."
                )
                await status_msg.edit_text(summary_text, parse_mode="HTML")

                if pd is not None:
                    excel_path = work_dir / f"report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
                    generate_excel_report(results, str(excel_path))
                    await message.reply_document(
                        FSInputFile(str(excel_path), filename=excel_path.name),
                        caption=f"📑 Excel-отчет ({total_count} сессий)"
                    )

            for category, archive_path, count in archives:
                await message.reply_document(
                    FSInputFile(str(archive_path), filename=archive_path.name),
                    caption=f"{ARCHIVE_LABELS[category]} ({count} шт.)",
                    parse_mode="HTML"
                )

        except Exception as e:
            logger.exception("Ошибка при обработке файлов:")
            await status_msg.edit_text(f"❌ Произошла ошибка: <code>{escape(str(e))}</code>", parse_mode="HTML")
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    return bot, dp


async def run_cli(args):
    with tempfile.TemporaryDirectory(prefix="session_checker_cli_") as directory:
        await _run_cli(args, Path(directory))


async def _run_cli(args, workspace):
    engine = SessionCheckerEngine(concurrency=args.threads)
    session_files = []
    temp_dir = None

    if args.zip:
        temp_dir = workspace / "sessions"
        temp_dir.mkdir(exist_ok=True)
        with zipfile.ZipFile(args.zip, 'r') as z:
            z.extractall(temp_dir)
        session_files = [str(p) for p in temp_dir.rglob("*.session")][:MAX_SESSIONS_PER_BATCH]
    elif args.folder:
        session_files = [str(p) for p in Path(args.folder).glob("*.session")][:MAX_SESSIONS_PER_BATCH]
    elif args.file:
        session_files = [args.file]

    session_files = [path for path in session_files if Path(path).is_file()]
    if not session_files:
        print("❌ Не найдено .session файлов для проверки.")
        return

    print(f"🚀 Запуск проверки {len(session_files)} сессий...")
    results = await engine.check_multiple_sessions(session_files)

    print("\n" + "=" * 50)
    for r in results:
        print(f"\nФайл: {r['file_name']} | Статус: {r['status']}")
        print(f" {format_activity_summary(r)}")
        if r['is_valid']:
            print(f" Аккаунт: {r['first_name']} ({r['username']}) {r['phone']} [ID: {r['user_id']}]")
            print(f" Всего сессий: {r['total_sessions_count']} (текущая: 1, сторонних: {r['other_sessions_count']})")
            print(f" {format_gift_summary(r)}")
            for gift in r.get("gifts", []):
                number = f" #{gift['number']}" if gift["number"] is not None else ""
                kind = "Коллекционный NFT" if gift["is_unique"] else "Обычный"
                print(f"  {kind}: {gift['title']}{number} {gift['url'] or ''}")
        else:
            print(f" Ошибка: {r['error_message']}")
    print("=" * 50)

    if args.output and pd is not None:
        generate_excel_report(results, args.output)
        print(f"\n📑 Отчет сохранен в файл: {args.output}")

    output_dir = Path(args.output).resolve().parent if args.output else Path.cwd()
    for category, path, count in create_session_archives(results, session_files, output_dir):
        print(f"📦 {ARCHIVE_LABELS[category]}: {path} ({count} шт.)")

    if temp_dir:
        shutil.rmtree(temp_dir, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description="Telegram Session Checker (Bot & CLI)")
    parser.add_argument("--cli", action="store_true", help="Запустить в консольном режиме")
    parser.add_argument("--file", type=str, help="Путь к одному .session файлу")
    parser.add_argument("--folder", type=str, help="Путь к папке с .session файлами")
    parser.add_argument("--zip", type=str, help="Путь к .zip архиву с сессиями")
    parser.add_argument("--output", type=str, default="sessions_report.xlsx", help="Путь к выгружаемому Excel файлу")
    parser.add_argument("--threads", type=int, default=5, help="Количество параллельных потоков")
    args = parser.parse_args()
    if args.threads < 1:
        parser.error("--threads должен быть больше нуля")

    if args.cli or args.file or args.folder or args.zip:
        asyncio.run(run_cli(args))
    else:
        if not BOT_TOKEN:
            print("⚠️ BOT_TOKEN не указан в переменных окружения!")
            sys.exit(1)
        print("🤖 Запуск Telegram-бота...")
        bot, dp = create_bot_app()
        asyncio.run(dp.start_polling(bot))


if __name__ == "__main__":
    main()
