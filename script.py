"""
Water Reminder Bot
===================

This script implements a Telegram bot that reminds you to drink water
throughout the day.  The bot aims for a daily target of 2 litres (2 000 ml),
which corresponds to nine glasses of 233 ml each.  Every two hours the
bot sends a friendly reminder asking whether you have drunk a glass of
water.  Tapping **Yes** records one glass (233 ml) towards your daily
total and tapping **Not yet** schedules another reminder five minutes
later.  You can also record custom amounts, check your progress for
today, and review weekly or monthly statistics.  All data are stored
persistently in a JSON file so that your statistics survive restarts.

**Key features**

* Reminders are sent every two hours until the daily goal is reached.
* Inline keyboard buttons make it easy to record your intake directly from
  the reminder message.
* Manual commands allow you to add custom amounts of water and inspect
  daily, weekly and monthly progress.
* All date and time calculations use the `America/Mexico_City` timezone
  (UTC−6/UTC−5 depending on daylight saving) so the bot aligns with your
  local schedule.  From Python 3.9 onwards the standard
  [`zoneinfo`](https://docs.python.org/3/library/zoneinfo.html) module can
  create timezone objects directly; we therefore use
  `ZoneInfo('America/Mexico_City')` instead of the deprecated `pytz`
  library【22517968784811†L87-L112】.
* Data are stored per‑chat and per‑day in ``water_data.json`` to support
  multiple users or group chats.

To run this bot you need Python 3.9 or later with the ``python‑telegram‑bot``
package (version 20+ recommended) and the optional ``job‑queue`` extra so
that scheduled reminders work.  Install them
with::

    pip install "python-telegram-bot[job-queue]"

Replace the ``TOKEN`` constant with your own bot token from BotFather
(@BotFather) before running the script.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
from datetime import datetime, date, timedelta, time as dtime
from typing import Dict, Any, Optional, List

from zoneinfo import ZoneInfo
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
    Defaults,
    MessageHandler,
    filters,
)

try:
    from dotenv import load_dotenv
except ModuleNotFoundError:
    def load_dotenv(path: Optional[str] = None) -> bool:
        """Tiny .env fallback for deployments without python-dotenv installed."""
        env_path = path or os.path.join(os.getcwd(), ".env")
        if not os.path.exists(env_path):
            return False
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, value = line.split("=", 1)
                    key = key.strip()
                    value = value.strip().strip('"').strip("'")
                    if key and key not in os.environ:
                        os.environ[key] = value
            return True
        except Exception:
            return False


###############################################################################
# Configuration constants
###############################################################################

# Your bot’s API token from BotFather.  Replace this with your actual token.
load_dotenv()  # lee .env
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
if not TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN not defined in environment variables.")

# Daily goal in millilitres (ml).  2 litres = 2 000 ml.
DAILY_GOAL_ML: int = 2000

# Default glass size in millilitres.  Nine glasses of 233 ml ≈ 2 097 ml.
GLASS_SIZE_ML: int = 233

# Fluid ounce conversion.  The bot stores canonical values in millilitres.
ML_PER_OUNCE: float = 29.5735295625

# Number of default glasses corresponding to the daily goal.  Users can
# override their glass size, and per-user goal glass counts are derived from it.
TOTAL_GLASSES: int = 9

# Global registry of scheduled jobs per chat.  This allows us to restore
# scheduled reminders after a restart without relying on Application.chat_data,
# which is read‑only.  Keys are chat IDs and values are lists of Job objects.
GLOBAL_REMINDER_JOBS: Dict[int, List[Any]] = {}

# Directory where per‑chat statistics will be stored.  Each user (chat)
# gets its own JSON file named ``water_data_<chat_id>.json`` so that
# backups and restores do not interfere with others.
DATA_DIR: str = os.path.dirname(__file__)

def data_file_path(chat_id: int) -> str:
    """Return the path to the data file for a given chat (user).

    The filename is ``water_data_<chat_id>.json`` located in ``DATA_DIR``.
    """
    return os.path.join(DATA_DIR, f"water_data_{chat_id}.json")

# The default timezone name for new users.  We store the timezone string
# rather than a ZoneInfo object so that it can be persisted in JSON.
DEFAULT_TIMEZONE_NAME: str = "America/Mexico_City"

# Timezone used when no per‑chat setting exists.  A ZoneInfo object is
# created from DEFAULT_TIMEZONE_NAME to avoid deprecation warnings
# associated with older timezone libraries【22517968784811†L87-L112】.
TIMEZONE = ZoneInfo(DEFAULT_TIMEZONE_NAME)

# Hours during which reminders should be distributed.  These represent
# typical waking hours: from 8 AM to 8 PM local time.  Reminders will
# be evenly spaced between these hours for each user.  Adjust these
# values if your waking hours differ.
WAKE_START_HOUR: int = 8
WAKE_END_HOUR: int = 20

###############################################################################
# Translation support
###############################################################################

# Default language for all users unless overridden.  Users can change their
# language with the /set_language command.  Supported languages correspond
# to translation files stored alongside this script.
DEFAULT_LANGUAGE: str = "en"

# Names of the translation files.  Each key corresponds to a language code
# and maps to a JSON file containing translations.  These files must be
# located in the same directory as this script.  For example, the English
# translations live in ``translations_en.json``.
TRANSLATION_FILES: Dict[str, str] = {
    "en": "translations_en.json",
    "es": "translations_es.json",
    "zh": "translations_zh.json",
}

# Global dictionary holding all loaded translations.  Populated at import
# time by ``load_translations``.  Structure: {lang_code: {key: string}}
TRANSLATIONS: Dict[str, Dict[str, str]] = {}


def load_translations() -> None:
    """Load translation files from disk into the global TRANSLATIONS dict.

    For each supported language code in ``TRANSLATION_FILES`` this function
    attempts to read the corresponding JSON file.  If a file cannot be
    loaded, the language will have an empty translation dictionary.  Missing
    keys will fall back to English translations at lookup time.
    """
    global TRANSLATIONS
    base_dir = os.path.dirname(__file__)
    for lang, filename in TRANSLATION_FILES.items():
        path = os.path.join(base_dir, filename)
        try:
            with open(path, "r", encoding="utf-8") as f:
                TRANSLATIONS[lang] = json.load(f)
        except Exception:
            # If a translation file is missing or invalid, log and use empty dict
            logging.warning(f"Could not load translation file '{filename}' for language '{lang}'.")
            TRANSLATIONS[lang] = {}


def get_chat_language(data: Dict[str, Any]) -> str:
    """Return the language code for the given chat data.

    If no language is recorded or the recorded code is unsupported, the
    default language is returned.  This helper does not modify ``data``.
    """
    lang = data.get("language")
    if lang and lang in TRANSLATION_FILES:
        return lang
    return DEFAULT_LANGUAGE


def translate(lang: str, key: str, **kwargs: Any) -> str:
    """Retrieve a translated string for the given language and key.

    Placeholders in the translation string (marked with ``{name}``) will be
    replaced using the supplied keyword arguments.  If the key does not
    exist in the selected language, the English translation will be used
    instead.  If it is also missing in English, the key name itself is
    returned as a fallback.
    """
    template = TRANSLATIONS.get(lang, {}).get(key)
    if template is None:
        template = TRANSLATIONS.get(DEFAULT_LANGUAGE, {}).get(key, key)
    try:
        return template.format(**kwargs)
    except Exception:
        # If formatting fails, return the raw template
        return template


# Load translations at import time so they are available throughout the module
load_translations()


###############################################################################
# Unit and display helpers
###############################################################################

def ml_to_oz(ml: int) -> float:
    """Convert millilitres to US fluid ounces."""
    return ml / ML_PER_OUNCE


def format_decimal(value: float, digits: int = 1) -> str:
    """Format a decimal without unnecessary trailing zeroes."""
    formatted = f"{value:.{digits}f}"
    return formatted.rstrip("0").rstrip(".")


def format_amount(ml: int, lang: str) -> str:
    """Return a water amount in both millilitres and ounces."""
    unit_ml = translate(lang, "unit_ml")
    unit_oz = translate(lang, "unit_oz")
    return f"{ml} {unit_ml} / {format_decimal(ml_to_oz(ml))} {unit_oz}"


def get_glass_size_ml(data: Dict[str, Any]) -> int:
    """Return the user's configured glass size, defaulting safely to 233 ml."""
    try:
        glass_size = int(data.get("glass_size_ml", GLASS_SIZE_ML))
    except Exception:
        glass_size = GLASS_SIZE_ML
    return glass_size if glass_size > 0 else GLASS_SIZE_ML


def get_goal_glasses(data: Dict[str, Any]) -> int:
    """Return the number of user-sized glasses needed to reach the daily goal."""
    glass_size = get_glass_size_ml(data)
    return max(1, (DAILY_GOAL_ML + glass_size - 1) // glass_size)


def format_glass_count(total_ml: int, glass_size_ml: int) -> str:
    """Format the equivalent number of user-sized glasses."""
    if glass_size_ml <= 0:
        glass_size_ml = GLASS_SIZE_ML
    return format_decimal(total_ml / glass_size_ml)


def parse_amount(argument: str, data: Optional[Dict[str, Any]] = None, *, allow_bare_glasses: bool = False) -> Optional[int]:
    """Parse a water amount into millilitres.

    Supported examples: ``250ml``, ``6oz``, ``0.5l``.  Unitless values of
    10 or more keep the legacy behaviour and are treated as millilitres.
    Smaller unitless values can be treated as user-sized glasses when
    ``allow_bare_glasses`` is true.
    """
    arg = argument.strip().lower().replace(",", ".")
    arg = re.sub(r"\s+", "", arg)
    arg = arg.replace("fl.oz", "floz").replace("fl-oz", "floz")
    match = re.fullmatch(
        r"(\d+(?:\.\d+)?)(ml|milliliter|milliliters|millilitre|millilitres|l|liter|liters|litre|litres|oz|ounce|ounces|floz|fluidounce|fluidounces)?",
        arg,
    )
    if not match:
        return None
    try:
        value = float(match.group(1))
    except Exception:
        return None
    if value <= 0:
        return None

    unit = match.group(2)
    if unit in ("ml", "milliliter", "milliliters", "millilitre", "millilitres"):
        return int(round(value))
    if unit in ("l", "liter", "liters", "litre", "litres"):
        return int(round(value * 1000))
    if unit in ("oz", "ounce", "ounces", "floz", "fluidounce", "fluidounces"):
        return int(round(value * ML_PER_OUNCE))

    if allow_bare_glasses and value < 10 and data is not None:
        return int(round(value * get_glass_size_ml(data)))
    if value >= 10:
        return int(round(value))
    return None


def parse_day_argument(argument: str) -> Optional[date]:
    """Parse a date argument in ISO or common day/month/year forms."""
    text = argument.strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def get_help_message(lang: str) -> str:
    """Build the localized command help text."""
    help_lines: List[str] = [
        translate(lang, "help_intro"),
        translate(lang, "help_start"),
        translate(lang, "help_help"),
        translate(lang, "help_enable"),
        translate(lang, "help_disable"),
        translate(lang, "help_next"),
        translate(lang, "help_status"),
        translate(lang, "help_add"),
        translate(lang, "help_amount_message"),
        translate(lang, "help_set_glass"),
        translate(lang, "help_records"),
        translate(lang, "help_edit_record"),
        translate(lang, "help_day"),
        translate(lang, "help_set_day"),
        translate(lang, "help_week"),
        translate(lang, "help_month"),
        translate(lang, "help_set_hours"),
        translate(lang, "help_set_timezone"),
        translate(lang, "help_set_language"),
        translate(lang, "help_download"),
        translate(lang, "help_upload"),
    ]
    help_lines.append(translate(lang, "help_set_timezone_list"))
    return "\n".join([line for line in help_lines if line])


###############################################################################
# Helper functions for persistence and date management
###############################################################################

def load_chat_data(chat_id: int) -> Dict[str, Any]:
    """Load the persistent water intake data for a single chat.

    Each chat has its own JSON file whose name is derived from the chat ID.
    The structure of the JSON file is::

        {
            "timezone": "Continent/City",  # optional user‑specific timezone
            "dates": {
                "YYYY‑MM‑DD": {
                    "total_ml": int,
                    "records": [
                        {"timestamp": "ISO8601 string", "ml": int},
                        ...
                    ]
                },
                ...
            }
        }

    If the file does not exist or cannot be parsed, a new structure with
    empty statistics and no timezone is returned.
    """
    path = data_file_path(chat_id)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            logging.warning(f"Failed to read data file for chat {chat_id}; starting fresh.")
            data = {}
    else:
        data = {}
    # Track whether we need to persist any new default keys
    modified = False
    # Provide default values for missing keys
    # Ensure required top-level keys exist; log additions for debugging
    if "timezone" not in data:
        data["timezone"] = None
        modified = True
        logging.info(f"[load_chat_data] Added missing key 'timezone' for chat {chat_id}")
    if "dates" not in data:
        data["dates"] = {}
        modified = True
        logging.info(f"[load_chat_data] Added missing key 'dates' for chat {chat_id}")
    if "language" not in data:
        data["language"] = None
        modified = True
        logging.info(f"[load_chat_data] Added missing key 'language' for chat {chat_id}")
    # Default waking hours if not specified
    if "wake_start" not in data:
        data["wake_start"] = WAKE_START_HOUR
        modified = True
        logging.info(f"[load_chat_data] Added missing key 'wake_start' (default {WAKE_START_HOUR}) for chat {chat_id}")
    if "wake_end" not in data:
        data["wake_end"] = WAKE_END_HOUR
        modified = True
        logging.info(f"[load_chat_data] Added missing key 'wake_end' (default {WAKE_END_HOUR}) for chat {chat_id}")
    # Reminders are enabled by default if not specified
    if "reminders_active" not in data:
        data["reminders_active"] = True
        modified = True
        logging.info(f"[load_chat_data] Added missing key 'reminders_active' (default True) for chat {chat_id}")
    if "glass_size_ml" not in data:
        data["glass_size_ml"] = GLASS_SIZE_ML
        modified = True
        logging.info(f"[load_chat_data] Added missing key 'glass_size_ml' (default {GLASS_SIZE_ML}) for chat {chat_id}")
    # Persist the file if new keys were added
    if modified:
        try:
            save_chat_data(chat_id, data)
            logging.info(f"[load_chat_data] Persisted added default keys for chat {chat_id}")
        except Exception:
            logging.warning(f"Failed to persist default keys for chat {chat_id}")
    return data


def save_chat_data(chat_id: int, data: Dict[str, Any]) -> None:
    """Persist the water intake data for a single chat to disk atomically."""
    path = data_file_path(chat_id)
    tmp_path = f"{path}.tmp"
    # Ensure parent directory exists
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)
    _register_bot_file_state(chat_id, data)



###############################################################################
# External change watcher (e.g. Muse space sync)
###############################################################################

# Chat whose data file is watched for changes made outside this bot.
# Kevin also registers water from his Muse space, which syncs by writing
# directly into this same JSON file; this watcher lets the bot confirm
# those external registrations over Telegram as well.
EXTERNAL_WATCH_CHAT_ID: int = 1229237903

# How often (in seconds) the watcher polls the data file for changes.
EXTERNAL_WATCH_INTERVAL_SECONDS: int = 20

# Last file state the bot itself wrote (or adopted as known).  Comparing the
# on-disk file against this lets the watcher tell external edits apart from
# the bot's own writes, so the bot never notifies about its own records.
_BOT_FILE_HASHES: Dict[int, str] = {}
_BOT_FILE_DATA: Dict[int, Dict[str, Any]] = {}


def _register_bot_file_state(chat_id: int, data: Dict[str, Any]) -> None:
    """Remember the file state the bot itself just wrote for ``chat_id``."""
    try:
        with open(data_file_path(chat_id), "rb") as f:
            _BOT_FILE_HASHES[chat_id] = hashlib.sha256(f.read()).hexdigest()
    except Exception:
        _BOT_FILE_HASHES.pop(chat_id, None)
    _BOT_FILE_DATA[chat_id] = copy.deepcopy(data)


async def external_sync_watch(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Notify Kevin when his data file changes from outside the bot.

    Polls the watched chat's JSON file.  If the file changed in a way the
    bot did not write itself and today's total increased, Kevin receives
    the same confirmation message the bot sends for a normal registration
    (the /add format), with the externally added amount and the new total.
    Edits or deletions without an increase are adopted silently.
    """
    chat_id = EXTERNAL_WATCH_CHAT_ID
    path = data_file_path(chat_id)
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except Exception:
        return
    file_hash = hashlib.sha256(raw).hexdigest()
    if _BOT_FILE_HASHES.get(chat_id) == file_hash:
        return  # Unchanged, or the bot's own write.
    try:
        new_data = json.loads(raw.decode("utf-8"))
    except Exception:
        # The file may be mid-write; retry on the next cycle.
        return
    old_data = _BOT_FILE_DATA.get(chat_id)
    # Adopt the new state as known before notifying, so a failed send does
    # not repeat the notification on every cycle.
    _BOT_FILE_HASHES[chat_id] = file_hash
    _BOT_FILE_DATA[chat_id] = copy.deepcopy(new_data)
    if old_data is None:
        return  # First sight of the file: baseline only, nothing to report.
    tz = get_chat_timezone(new_data)
    today_str = datetime.now(tz).date().isoformat()
    old_total = int((old_data.get("dates", {}).get(today_str) or {}).get("total_ml", 0) or 0)
    new_total = int((new_data.get("dates", {}).get(today_str) or {}).get("total_ml", 0) or 0)
    added_ml = new_total - old_total
    if added_ml <= 0:
        return  # Edit/removal without an increase: no notification.
    lang = get_chat_language(new_data)
    glass_size_ml = get_glass_size_ml(new_data)
    message_lines: List[str] = []
    message_lines.append(
        translate(
            lang,
            "add_added",
            ml=added_ml,
            amount=format_amount(added_ml, lang),
            unit_ml=translate(lang, "unit_ml"),
        )
    )
    message_lines.append(
        translate(
            lang,
            "add_total",
            total_ml=new_total,
            total_amount=format_amount(new_total, lang),
            unit_ml=translate(lang, "unit_ml"),
            glasses=format_glass_count(new_total, glass_size_ml),
            total_glasses=get_goal_glasses(new_data),
            unit_glass_plural=translate(lang, "unit_glass_plural"),
        )
    )
    if new_total >= DAILY_GOAL_ML:
        message_lines.append(
            translate(
                lang,
                "status_goal_reached",
                goal_litres=f"{DAILY_GOAL_ML/1000:.1f}",
                goal_amount=format_amount(DAILY_GOAL_ML, lang),
                unit_litre=translate(lang, "unit_litre"),
            )
        )
    try:
        await context.bot.send_message(chat_id=chat_id, text="\n".join(message_lines))
        logging.info(
            f"[external_sync_watch] Notified chat {chat_id} of external "
            f"+{added_ml} ml (total {new_total} ml)"
        )
    except Exception as exc:
        logging.warning(f"[external_sync_watch] Failed to notify chat {chat_id}: {exc}")


def get_chat_timezone(data: Dict[str, Any]) -> ZoneInfo:
    """Return the ZoneInfo object for a chat based on stored settings.

    If no timezone is recorded in the chat data, the global default
    ``TIMEZONE`` is returned.  If an invalid timezone string is stored,
    the default is also used.
    """
    tz_name = data.get("timezone")
    if not tz_name:
        return TIMEZONE
    # Attempt to interpret the stored value directly as an IANA timezone name.
    try:
        return ZoneInfo(tz_name)
    except Exception:
        # If that fails, attempt to interpret numeric offsets (e.g. "+2", "-6", "3").
        try:
            # Accept strings like "+2", "-6", "3".  Strip any leading plus sign for int().
            offset_hours = int(tz_name)
            # Convert the offset into an IANA Etc/GMT name.  Note the sign inversion:
            # in IANA, "Etc/GMT-2" represents UTC+2.  See documentation for details.
            if offset_hours >= 0:
                iana = f"Etc/GMT-{offset_hours}"
            else:
                iana = f"Etc/GMT+{abs(offset_hours)}"
            return ZoneInfo(iana)
        except Exception:
            logging.warning(f"Invalid timezone '{tz_name}' in data; falling back to default.")
            return TIMEZONE


def get_day_entry(data: Dict[str, Any], tz: ZoneInfo) -> Dict[str, Any]:
    """Retrieve or create the entry for today’s date in the given chat data.

    This helper ensures that ``data['dates']`` contains a dictionary for
    the current date (according to the provided timezone).  It always
    returns a dict with at least ``total_ml`` and ``records`` keys.
    """
    today_str = datetime.now(tz).date().isoformat()
    dates = data.setdefault("dates", {})
    entry = dates.setdefault(today_str, {"total_ml": 0, "records": []})
    entry.setdefault("total_ml", 0)
    entry.setdefault("records", [])
    return entry


def compute_daily_reminder_times(tz: ZoneInfo, start_hour: int, end_hour: int, total_reminders: int = TOTAL_GLASSES) -> List[dtime]:
    """Compute a list of times during the day when reminders should fire.

    Reminders are distributed evenly between ``start_hour`` and
    ``end_hour`` (exclusive of the end).  The number of reminders is determined by
    ``TOTAL_GLASSES``.  Each returned object is a ``datetime.time`` with
    ``tzinfo`` set to the provided timezone, allowing ``run_daily`` to
    schedule jobs correctly even if the bot’s default timezone differs.

    For example, with ``start_hour=8``, ``end_hour=20`` and
    ``total_reminders=9``, reminders will occur around 08:00, 09:20, 10:40,
    12:00, 13:20, 14:40, 16:00, 17:20 and 18:40.
    """
    # Determine the length of the reminder window in hours.  Allow the end to
    # wrap over midnight by computing the difference modulo 24.  When the
    # result is zero (start == end), interpret this as a full 24‑hour window.
    range_hours = (end_hour - start_hour) % 24
    if range_hours == 0:
        range_hours = 24
    total_seconds = range_hours * 3600
    # If there is only one reminder, schedule it at the start hour.
    if total_reminders <= 1:
        return [dtime(hour=start_hour % 24, minute=0, second=0, tzinfo=tz)]
    # Spread reminders evenly across the interval.  Convert to float to
    # preserve fractional seconds during division.
    interval = total_seconds / float(total_reminders)
    times: List[dtime] = []
    for i in range(total_reminders):
        # Compute total seconds past midnight for the i‑th reminder relative
        # to the start hour, then wrap around 24h.
        sec = start_hour * 3600 + int(round(i * interval))
        h = (sec // 3600) % 24
        m = (sec % 3600) // 60
        s = sec % 60
        times.append(dtime(hour=h, minute=m, second=s, tzinfo=tz))
    return times


###############################################################################
# Reminder scheduling helpers
###############################################################################

def schedule_reminders(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> Optional[List[Any]]:
    """Schedule daily water reminders for a chat based on its timezone.

    Reminders are evenly distributed during the waking hours defined by
    ``WAKE_START_HOUR`` and ``WAKE_END_HOUR`` using the number of glasses
    specified by ``TOTAL_GLASSES``.  Each reminder is scheduled with
    ``run_daily`` and associated with the chat via ``chat_id``.  Existing
    reminder jobs for the chat are cancelled before new ones are created.

    Returns a list of ``Job`` instances if scheduling succeeds, or ``None``
    if the ``JobQueue`` is unavailable.
    """
    # Ensure the job queue exists
    if context.job_queue is None:
        # Inform the user that reminders cannot be scheduled without the job queue
        try:
            context.bot.send_message(
                chat_id=chat_id,
                text=(
                    "⚠️ The reminder scheduler is unavailable because the job queue "
                    "is missing. Install python-telegram-bot with the 'job-queue' "
                    "extra (e.g. pip install \"python-telegram-bot[job-queue]\") "
                    "to enable scheduled reminders."
                ),
            )
        except Exception:
            pass
        return None
    # Cancel any existing reminder jobs for this chat.  First cancel jobs stored
    # in the global registry, then those in context.chat_data.  This prevents
    # duplication when /start is issued after reminders were scheduled on
    # startup or earlier.
    existing_global: List[Any] = GLOBAL_REMINDER_JOBS.get(chat_id, [])
    for job in existing_global:
        try:
            job.schedule_removal()
        except Exception:
            pass
    # Remove from global registry so that old jobs don't persist
    GLOBAL_REMINDER_JOBS.pop(chat_id, None)
    # Cancel jobs stored in chat_data if any.  context.chat_data might be
    # read‑only, so handle exceptions gracefully.
    try:
        existing_ctx: List[Any] = context.chat_data.get("reminder_jobs", [])
    except Exception:
        existing_ctx = []
    for job in existing_ctx:
        try:
            job.schedule_removal()
        except Exception:
            pass
    # Determine the user's timezone and custom wake hours
    data = load_chat_data(chat_id)
    tz = get_chat_timezone(data)
    # Read per-chat wake hours if specified; otherwise use global defaults
    start_hour = data.get("wake_start", WAKE_START_HOUR)
    end_hour = data.get("wake_end", WAKE_END_HOUR)
    # Compute the daily reminder times in the user's timezone and custom range
    times = compute_daily_reminder_times(tz, start_hour, end_hour, get_goal_glasses(data))
    # Schedule jobs at each time using run_daily.  Pass the chat_id so
    # ``send_reminder`` knows which chat to address.  Use a distinct name
    # per job so they can be retrieved later if necessary.
    new_jobs: List[Any] = []
    for idx, t in enumerate(times):
        try:
            job = context.job_queue.run_daily(
                callback=send_reminder,
                time=t,
                days=(0, 1, 2, 3, 4, 5, 6),
                chat_id=chat_id,
                name=f"reminder_{chat_id}_{idx}",
            )
            new_jobs.append(job)
        except Exception as exc:
            logging.error(f"Failed to schedule reminder for chat {chat_id} at {t}: {exc}")
    # Store jobs and active flag in chat_data and global registry
    try:
        # context.chat_data may be a regular dict (within handlers) but can be a
        # mappingproxy when accessed via Application.chat_data.  Use try/except to
        # avoid assignment errors.  When assignment is not possible, we silently
        # ignore storing jobs in chat_data and rely on the global registry instead.
        context.chat_data["reminder_jobs"] = new_jobs
        context.chat_data["reminders_active"] = True if new_jobs else False
    except Exception:
        # Cannot assign to context.chat_data (e.g. mappingproxy).  Ignore.
        pass
    # Update global registry regardless of chat_data assignment success
    GLOBAL_REMINDER_JOBS[chat_id] = new_jobs
    # Update persistent data with the new active state
    try:
        data["reminders_active"] = True if new_jobs else False
        save_chat_data(chat_id, data)
    except Exception:
        logging.warning(f"Failed to save reminders_active state for chat {chat_id}")
    return new_jobs


def cancel_reminders(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    """Cancel all scheduled water reminders for a chat.

    Marks reminders as inactive and removes any scheduled jobs from the job queue.
    """
    jobs: List[Any] = context.chat_data.get("reminder_jobs", [])
    for job in jobs:
        try:
            job.schedule_removal()
        except Exception:
            pass
    try:
        context.chat_data["reminder_jobs"] = []
        context.chat_data["reminders_active"] = False
    except Exception:
        # Ignore assignment errors when chat_data is read‑only
        pass
    # Remove from global registry
    GLOBAL_REMINDER_JOBS.pop(chat_id, None)
    # Persist the disabled state to the data file
    try:
        data = load_chat_data(chat_id)
        data["reminders_active"] = False
        save_chat_data(chat_id, data)
    except Exception:
        logging.warning(f"Failed to save reminders_active state for chat {chat_id}")


###############################################################################
# Command handlers
###############################################################################

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/start command handler.

    Registers a repeating reminder job for this chat and greets the user.
    """
    chat_id = update.effective_chat.id
    # Load or create per‑chat data
    data = load_chat_data(chat_id)
    # If no timezone is stored for this chat, initialise it with the default
    if not data.get("timezone"):
        data["timezone"] = DEFAULT_TIMEZONE_NAME
    # If no language is stored for this chat, initialise it with the default
    if not data.get("language"):
        data["language"] = DEFAULT_LANGUAGE
    # Persist potential updates
    save_chat_data(chat_id, data)
    # Cache timezone and language in chat_data for quick access
    context.chat_data["timezone"] = data.get("timezone")
    context.chat_data["language"] = data.get("language")
    # Schedule reminders for this chat only if they are enabled in persistent data
    if data.get("reminders_active", True):
        schedule_reminders(context, chat_id)
    else:
        # Ensure chat_data reflects the disabled state
        context.chat_data["reminder_jobs"] = []
        context.chat_data["reminders_active"] = False
    # Determine the user's language and compose the greeting using translations
    lang = get_chat_language(data)
    glass_size_ml = get_glass_size_ml(data)
    goal_glasses = get_goal_glasses(data)
    # Compose greeting with translation placeholders.  Also pass unit names so
    # translations can include localised units.
    greeting = translate(
        lang,
        "greeting",
        daily_goal=f"{DAILY_GOAL_ML/1000:.1f}",
        daily_goal_amount=format_amount(DAILY_GOAL_ML, lang),
        total_glasses=goal_glasses,
        glass_size=glass_size_ml,
        glass_amount=format_amount(glass_size_ml, lang),
        unit_ml=translate(lang, "unit_ml"),
        unit_glass_plural=translate(lang, "unit_glass_plural"),
        unit_glass_singular=translate(lang, "unit_glass_singular"),
        button_yes=translate(lang, "button_yes"),
        button_no=translate(lang, "button_no"),
    )
    await update.effective_chat.send_message(greeting, parse_mode="Markdown")
    # After greeting, provide a help overview of available commands in the user's language
    await update.effective_chat.send_message(get_help_message(lang))


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/status command handler.

    Reports the total amount of water consumed today and how many glasses
    that corresponds to.  If the daily goal has been reached, a congratulatory
    message is included.
    """
    chat_id = update.effective_chat.id
    # Load the chat's data and timezone
    data = load_chat_data(chat_id)
    tz = get_chat_timezone(data)
    day_entry = get_day_entry(data, tz)
    total_ml = day_entry.get("total_ml", 0)
    glass_size_ml = get_glass_size_ml(data)
    glasses = format_glass_count(total_ml, glass_size_ml)
    total_glasses = get_goal_glasses(data)
    # Determine the user's language and units
    lang = get_chat_language(data)
    unit_glass_plural = translate(lang, "unit_glass_plural")
    # Build the base status line
    message = translate(
        lang,
        "status",
        total_ml=total_ml,
        total_amount=format_amount(total_ml, lang),
        unit_ml=translate(lang, "unit_ml"),
        glasses=glasses,
        total_glasses=total_glasses,
        unit_glass_plural=unit_glass_plural,
    )
    # Append goal status
    if total_ml >= DAILY_GOAL_ML:
        message += "\n" + translate(
            lang,
            "status_goal_reached",
            goal_litres=f"{DAILY_GOAL_ML/1000:.1f}",
            goal_amount=format_amount(DAILY_GOAL_ML, lang),
            unit_litre=translate(lang, "unit_litre"),
        )
    else:
        remaining_ml = DAILY_GOAL_ML - total_ml
        remaining_glasses = (remaining_ml + glass_size_ml - 1) // glass_size_ml
        message += "\n" + translate(
            lang,
            "status_keep_going",
            remaining_ml=remaining_ml,
            remaining_amount=format_amount(remaining_ml, lang),
            unit_ml=translate(lang, "unit_ml"),
            remaining_glasses=remaining_glasses,
            unit_glass_plural=unit_glass_plural,
        )
    await update.effective_chat.send_message(message)


async def add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/add command handler.

    Adds a custom amount of water to today's total.  If no amount is
    specified, the default glass size is used.  Units may be specified in ml
    or litres (e.g. ``250ml`` or ``0.5l``).
    """
    chat_id = update.effective_chat.id
    data = load_chat_data(chat_id)
    tz = get_chat_timezone(data)
    lang = get_chat_language(data)
    glass_size_ml = get_glass_size_ml(data)
    # Determine how much water to add
    if context.args:
        ml = parse_amount(context.args[0], data, allow_bare_glasses=True)
        if ml is None:
            # Invalid input – inform the user using their language
            await update.effective_chat.send_message(
                translate(lang, "error_invalid_amount")
            )
            return
    else:
        ml = glass_size_ml
    unit_glass_plural = translate(lang, "unit_glass_plural")
    unit_litre = translate(lang, "unit_litre")
    # Update totals
    day_entry = get_day_entry(data, tz)
    day_entry["total_ml"] += ml
    day_entry["records"].append({
        "timestamp": datetime.now(tz).isoformat(),
        "ml": ml,
    })
    save_chat_data(chat_id, data)
    total_ml = day_entry["total_ml"]
    glasses = format_glass_count(total_ml, glass_size_ml)
    total_glasses = get_goal_glasses(data)
    message_lines: List[str] = []
    message_lines.append(
        translate(
            lang,
            "add_added",
            ml=ml,
            amount=format_amount(ml, lang),
            unit_ml=translate(lang, "unit_ml"),
        )
    )
    message_lines.append(
        translate(
            lang,
            "add_total",
            total_ml=total_ml,
            total_amount=format_amount(total_ml, lang),
            unit_ml=translate(lang, "unit_ml"),
            glasses=glasses,
            total_glasses=total_glasses,
            unit_glass_plural=unit_glass_plural,
        )
    )
    # If goal met, append congratulation message
    if total_ml >= DAILY_GOAL_ML:
        message_lines.append(
            translate(
                lang,
                "status_goal_reached",
                goal_litres=f"{DAILY_GOAL_ML/1000:.1f}",
                goal_amount=format_amount(DAILY_GOAL_ML, lang),
                unit_litre=unit_litre,
            )
        )
    await update.effective_chat.send_message("\n".join(message_lines))


async def week(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/week command handler.

    Presents a summary of the last seven days of water intake.  Each line
    shows the day of the week, the date, total millilitres consumed and a
    checkmark if the goal was reached.
    """
    chat_id = update.effective_chat.id
    data = load_chat_data(chat_id)
    tz = get_chat_timezone(data)
    lang = get_chat_language(data)
    now = datetime.now(tz).date()
    dates_dict = data.get("dates", {})
    lines: List[str] = [translate(lang, "week_header")]
    for offset in range(6, -1, -1):
        day = now - timedelta(days=offset)
        entry = dates_dict.get(day.isoformat(), {"total_ml": 0})
        total_ml = entry.get("total_ml", 0)
        goal_met = total_ml >= DAILY_GOAL_ML
        lines.append(
            f"{day.strftime('%a %d %b')}: {format_amount(total_ml, lang)} {'✅' if goal_met else ''}"
        )
    await update.effective_chat.send_message("\n".join(lines))


async def month(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/month command handler.

    Presents a summary of the last 30 days of water intake.  Each line
    shows the date and total millilitres consumed.  A checkmark indicates
    that the daily goal was met.
    """
    chat_id = update.effective_chat.id
    data = load_chat_data(chat_id)
    tz = get_chat_timezone(data)
    lang = get_chat_language(data)
    now = datetime.now(tz).date()
    dates_dict = data.get("dates", {})
    lines: List[str] = [translate(lang, "month_header")]
    for offset in range(29, -1, -1):
        day = now - timedelta(days=offset)
        entry = dates_dict.get(day.isoformat(), {"total_ml": 0})
        total_ml = entry.get("total_ml", 0)
        goal_met = total_ml >= DAILY_GOAL_ML
        lines.append(
            f"{day.strftime('%d %b')}: {format_amount(total_ml, lang)} {'✅' if goal_met else ''}"
        )
    await update.effective_chat.send_message("\n".join(lines))


async def enable(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/enable command handler.

    Turns on reminders if they are currently disabled.  If reminders are
    already active this informs the user that nothing needs to be done.
    """
    chat_id = update.effective_chat.id
    data = load_chat_data(chat_id)
    lang = get_chat_language(data)
    # Check persistent state instead of context.chat_data
    if data.get("reminders_active", True):
        await update.effective_chat.send_message(translate(lang, "enable_already"))
        return
    # Schedule reminders and update persistent state
    job = schedule_reminders(context, chat_id)
    if job is not None:
        await update.effective_chat.send_message(translate(lang, "enable_enabled"))


async def disable(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/disable command handler.

    Cancels all scheduled reminders for this chat.  If reminders are already
    disabled it informs the user accordingly.
    """
    chat_id = update.effective_chat.id
    data = load_chat_data(chat_id)
    lang = get_chat_language(data)
    # Check persistent state
    if not data.get("reminders_active", True):
        await update.effective_chat.send_message(translate(lang, "disable_already"))
        return
    cancel_reminders(context, chat_id)
    await update.effective_chat.send_message(translate(lang, "disable_disabled"))


async def next_reminder(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/next command handler.

    Shows how much time remains until the next scheduled reminder.  If
    reminders are disabled or no job is found, it informs the user.
    """
    chat_id = update.effective_chat.id
    data = load_chat_data(chat_id)
    lang = get_chat_language(data)
    # Check persistent reminders_active state instead of context.chat_data
    if not data.get("reminders_active", True):
        await update.effective_chat.send_message(translate(lang, "next_disabled"))
        return
    if context.job_queue is None:
        await update.effective_chat.send_message(translate(lang, "next_scheduler_missing"))
        return
    # Retrieve the list of jobs scheduled for this chat from chat_data
    # Fetch jobs from chat_data if available; otherwise look up in the global registry.
    jobs: List[Any] = context.chat_data.get("reminder_jobs", [])
    if not jobs:
        jobs = GLOBAL_REMINDER_JOBS.get(chat_id, [])
    # If no jobs are scheduled but reminders are marked active in persistent data, attempt to reschedule them now
    if not jobs and data.get("reminders_active", True):
        try:
            # Reschedule reminders using the current chat context
            schedule_reminders(context, chat_id)
            jobs = context.chat_data.get("reminder_jobs", [])
        except Exception:
            pass
    if not jobs:
        await update.effective_chat.send_message(translate(lang, "next_no_jobs"))
        return
    # Find the earliest next execution time among all jobs
    next_times: List[datetime] = []
    for j in jobs:
        try:
            nt = j.next_t
            if nt:
                next_times.append(nt)
        except Exception:
            continue
    if not next_times:
        await update.effective_chat.send_message(translate(lang, "next_not_available"))
        return
    next_time = min(next_times)
    # Compute the time remaining using the user's timezone
    data = load_chat_data(chat_id)
    tz = get_chat_timezone(data)
    now = datetime.now(tz)
    # next_time may be timezone-aware; convert to user's timezone before subtraction
    try:
        local_next = next_time.astimezone(tz)
    except Exception:
        local_next = next_time
    delta = local_next - now
    if delta.total_seconds() < 0:
        delta = timedelta(seconds=0)
    hours, remainder = divmod(int(delta.total_seconds()), 3600)
    minutes, seconds = divmod(remainder, 60)
    await update.effective_chat.send_message(
        translate(
            lang,
            "next_time",
            hours=hours,
            minutes=minutes,
            seconds=seconds,
            time=local_next.strftime("%H:%M:%S"),
        )
    )


###############################################################################
# Reminder and callback logic
###############################################################################

async def send_reminder(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send a hydration reminder to the chat associated with this job.

    If the daily goal has already been reached no reminder is sent.
    Otherwise a message with inline Yes/Not yet buttons is dispatched.
    """
    job = context.job
    chat_id: int = job.chat_id  # Provided when scheduling the job
    # Load data and determine timezone
    data = load_chat_data(chat_id)
    tz = get_chat_timezone(data)
    day_entry = get_day_entry(data, tz)
    total_ml = day_entry.get("total_ml", 0)
    if total_ml >= DAILY_GOAL_ML:
        # Goal reached – no reminder necessary.  Optionally you can comment
        # out the return statement below to continue reminding even after
        # completion.
        return
    glass_size_ml = get_glass_size_ml(data)
    glasses_done = format_glass_count(total_ml, glass_size_ml)
    total_glasses = get_goal_glasses(data)
    # Before composing a new reminder, check if a previous reminder message exists
    # in the persistent data.  If so, and the user hasn't interacted with it
    # (i.e. it hasn't been cleared), delete the old message to avoid having
    # multiple unanswered reminders in the chat.
    last_id = data.get("last_reminder_message_id")
    if last_id:
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=last_id)
        except Exception:
            # Ignore errors (e.g. message already deleted or insufficient rights)
            pass
    # Compose reminder text using the user's language
    lang = get_chat_language(data)
    unit_ml = translate(lang, "unit_ml")
    unit_glass_singular = translate(lang, "unit_glass_singular")
    unit_glass_plural = translate(lang, "unit_glass_plural")
    text = translate(
        lang,
        "reminder_text",
        glass_size=glass_size_ml,
        glass_amount=format_amount(glass_size_ml, lang),
        unit_ml=unit_ml,
        unit_glass_singular=unit_glass_singular,
        glasses_done=glasses_done,
        total_glasses=total_glasses,
        unit_glass_plural=unit_glass_plural,
        total_ml=total_ml,
        total_amount=format_amount(total_ml, lang),
    )
    # Use translated button labels for yes/no
    keyboard = [
        [
            InlineKeyboardButton(translate(lang, "button_yes"), callback_data=f"yes_{chat_id}"),
            InlineKeyboardButton(translate(lang, "button_no"), callback_data=f"no_{chat_id}"),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    msg = await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)
    # Persist the message ID so that future reminders can delete it if unanswered
    try:
        data["last_reminder_message_id"] = msg.message_id
        save_chat_data(chat_id, data)
    except Exception:
        logging.warning(f"Failed to save last_reminder_message_id for chat {chat_id}")


async def button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle presses of the Yes/Not yet buttons.

    A callback_data string encodes the action ("yes" or "no") and the chat
    identifier.  When the user confirms they have drunk a glass the default
    amount is recorded.  A negative response schedules another reminder five
    minutes later.
    """
    query = update.callback_query
    if not query or not query.data:
        return
    await query.answer()
    parts = query.data.split("_", maxsplit=1)
    if len(parts) != 2:
        return
    action, chat_id_str = parts
    try:
        chat_id = int(chat_id_str)
    except ValueError:
        return
    if action == "yes":
        # Record a glass using the user's timezone
        data = load_chat_data(chat_id)
        tz = get_chat_timezone(data)
        glass_size_ml = get_glass_size_ml(data)
        day_entry = get_day_entry(data, tz)
        day_entry["total_ml"] += glass_size_ml
        day_entry["records"].append({
            "timestamp": datetime.now(tz).isoformat(),
            "ml": glass_size_ml,
        })
        save_chat_data(chat_id, data)
        total_ml = day_entry["total_ml"]
        glasses = format_glass_count(total_ml, glass_size_ml)
        total_glasses = get_goal_glasses(data)
        lang = get_chat_language(data)
        unit_ml = translate(lang, "unit_ml")
        unit_glass_singular = translate(lang, "unit_glass_singular")
        unit_glass_plural = translate(lang, "unit_glass_plural")
        unit_litre = translate(lang, "unit_litre")
        # Build the response lines
        message_lines: List[str] = []
        message_lines.append(
            translate(
                lang,
                "button_yes_response",
                unit_glass_singular=unit_glass_singular,
                glass_size=glass_size_ml,
                glass_amount=format_amount(glass_size_ml, lang),
                unit_ml=unit_ml,
            )
        )
        message_lines.append(
            translate(
                lang,
                "button_yes_total",
                total_ml=total_ml,
                total_amount=format_amount(total_ml, lang),
                unit_ml=unit_ml,
                glasses=glasses,
                total_glasses=total_glasses,
                unit_glass_plural=unit_glass_plural,
            )
        )
        if total_ml >= DAILY_GOAL_ML:
            message_lines.append(
                translate(
                    lang,
                    "status_goal_reached",
                    goal_litres=f"{DAILY_GOAL_ML/1000:.1f}",
                    goal_amount=format_amount(DAILY_GOAL_ML, lang),
                    unit_litre=unit_litre,
                )
            )
        # Edit the original reminder message to acknowledge the response.
        await query.edit_message_text("\n".join(message_lines))
        # Clear any stored last reminder message ID now that the user responded
        try:
            data = load_chat_data(chat_id)
            if "last_reminder_message_id" in data:
                data.pop("last_reminder_message_id", None)
                save_chat_data(chat_id, data)
        except Exception:
            logging.warning(f"Failed to clear last_reminder_message_id for chat {chat_id}")
    elif action == "no":
        # Schedule another reminder in five minutes for this chat
        if context.job_queue is not None:
            context.job_queue.run_once(
                callback=send_reminder,
                when=timedelta(minutes=5),
                chat_id=chat_id,
                name=f"reminder_{chat_id}_retry",
            )
        # Determine language to translate the response
        data = load_chat_data(chat_id)
        lang = get_chat_language(data)
        await query.edit_message_text(translate(lang, "button_no_response"))
        # Clear any stored last reminder message ID now that the user responded
        try:
            data = load_chat_data(chat_id)
            if "last_reminder_message_id" in data:
                data.pop("last_reminder_message_id", None)
                save_chat_data(chat_id, data)
        except Exception:
            logging.warning(f"Failed to clear last_reminder_message_id for chat {chat_id}")


# -----------------------------------------------------------------------------
# Additional commands for timezone management and data backup
# -----------------------------------------------------------------------------

async def set_timezone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Change the timezone for the current chat.

    Usage: /set_timezone <Region/City>
    The timezone string must be a valid IANA timezone identifier, such as
    ``Europe/Madrid`` or ``America/New_York``.  Once changed, reminders
    will be scheduled according to the new timezone and statistics will be
    recorded accordingly.  If reminders are currently active they are
    rescheduled to reflect the updated timezone.
    """
    chat_id = update.effective_chat.id
    if not context.args:
        # If no argument is provided, show a list of example timezones and offsets.
        lang = get_chat_language(load_chat_data(chat_id))
        await update.effective_chat.send_message(
            translate(lang, "timezone_list")
        )
        return
    zone_name = context.args[0]
    # Support numeric offsets such as +2, -6, 3
    tz_name = None
    # Check if the argument is a pure integer or begins with +/-
    try:
        # Attempt to interpret as integer offset in hours
        # Accept forms like +2, -6, 3
        if zone_name.startswith('+') or zone_name.startswith('-') or zone_name.isdigit():
            offset_hours = int(zone_name)
            # Convert offset to an Etc/GMT zone.  Note that in IANA naming
            # convention the sign is inverted: "Etc/GMT-2" represents UTC+2.
            if offset_hours >= 0:
                tz_name = f"Etc/GMT-{offset_hours}"
            else:
                tz_name = f"Etc/GMT+{abs(offset_hours)}"
    except Exception:
        tz_name = None
    # If not a numeric offset, treat as named timezone
    if tz_name is None:
        tz_name = zone_name
    # Validate the timezone
    try:
        ZoneInfo(tz_name)
    except Exception:
        lang = get_chat_language(load_chat_data(chat_id))
        await update.effective_chat.send_message(
            translate(lang, "set_timezone_invalid", zone=zone_name)
        )
        return
    # Load current data and update the stored timezone.  Store the original
    # argument (zone_name) rather than the converted IANA name so that the
    # JSON reflects the user's input (e.g. "+8" or "-6").  The conversion to
    # a valid ZoneInfo is handled later in ``get_chat_timezone``.
    data = load_chat_data(chat_id)
    data["timezone"] = zone_name
    save_chat_data(chat_id, data)
    # Cache in chat_data
    context.chat_data["timezone"] = zone_name
    # Reschedule reminders if active, using tz_name for scheduling
    if context.chat_data.get("reminders_active"):
        cancel_reminders(context, chat_id)
        schedule_reminders(context, chat_id)
    lang = get_chat_language(load_chat_data(chat_id))
    await update.effective_chat.send_message(
        translate(lang, "set_timezone_updated", zone=zone_name)
    )


async def set_language(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Change the language used for this chat.

    Usage: /set_language <code>
    The language code must correspond to a supported translation file listed in
    ``TRANSLATION_FILES``.  Examples include ``en`` for English, ``es`` for
    Spanish and ``zh`` for Chinese.  The setting is persisted in the
    chat's data file so that subsequent messages use the chosen language.
    """
    chat_id = update.effective_chat.id
    data = load_chat_data(chat_id)
    current_lang = get_chat_language(data)
    # If no argument is given, prompt the user with supported languages
    if not context.args:
        languages_list = ", ".join(sorted(TRANSLATION_FILES.keys()))
        await update.effective_chat.send_message(
            translate(
                current_lang,
                "set_language_prompt",
                languages=languages_list,
            )
        )
        return
    # Normalise the requested language code
    lang_code = context.args[0].lower()
    # Validate the language
    if lang_code not in TRANSLATION_FILES:
        languages_list = ", ".join(sorted(TRANSLATION_FILES.keys()))
        await update.effective_chat.send_message(
            translate(
                current_lang,
                "set_language_invalid",
                lang=lang_code,
                languages=languages_list,
            )
        )
        return
    # Save the new language to persistent storage
    data["language"] = lang_code
    save_chat_data(chat_id, data)
    # Update cached chat_data value
    context.chat_data["language"] = lang_code
    # Send confirmation in the newly selected language
    new_lang = lang_code
    languages_list = ", ".join(sorted(TRANSLATION_FILES.keys()))
    await update.effective_chat.send_message(
        translate(
            new_lang,
            "set_language_updated",
            language=new_lang,
        )
    )


async def set_hours(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Change the daily reminder range (start and end hour) for the current chat.

    Usage: /set_hours <start> <end>
    The start and end hours must be integers between 0 and 23 and start must be less than end.
    The reminders will be distributed evenly between these hours.
    """
    chat_id = update.effective_chat.id
    data = load_chat_data(chat_id)
    lang = get_chat_language(data)
    # Check if two arguments are provided
    if not context.args or len(context.args) < 2:
        await update.effective_chat.send_message(
            translate(lang, "set_hours_prompt")
        )
        return
    try:
        start_hour = int(context.args[0])
        end_hour = int(context.args[1])
    except Exception:
        await update.effective_chat.send_message(
            translate(lang, "set_hours_invalid")
        )
        return
    # Validate that both values are within 0–23.  Unlike earlier versions,
    # we allow the end hour to be less than or equal to the start hour,
    # which indicates that the range wraps into the next day.  Only
    # enforce the bounds; any two values between 0 and 23 are permitted.
    if not (0 <= start_hour <= 23 and 0 <= end_hour <= 23):
        await update.effective_chat.send_message(
            translate(lang, "set_hours_invalid")
        )
        return
    # Save to chat data
    data["wake_start"] = start_hour
    data["wake_end"] = end_hour
    save_chat_data(chat_id, data)
    # Cache in context.chat_data
    context.chat_data["wake_start"] = start_hour
    context.chat_data["wake_end"] = end_hour
    # Reschedule reminders if active
    if context.chat_data.get("reminders_active"):
        cancel_reminders(context, chat_id)
        schedule_reminders(context, chat_id)
    # Send confirmation
    # Format hours with leading zero
    await update.effective_chat.send_message(
        translate(lang, "set_hours_updated", start=f"{start_hour:02d}", end=f"{end_hour:02d}")
    )


async def set_glass(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Set the user's default glass size."""
    chat_id = update.effective_chat.id
    data = load_chat_data(chat_id)
    lang = get_chat_language(data)
    if not context.args:
        await update.effective_chat.send_message(
            translate(
                lang,
                "set_glass_current",
                glass_amount=format_amount(get_glass_size_ml(data), lang),
            )
        )
        return

    ml = parse_amount(context.args[0], data)
    if ml is None:
        await update.effective_chat.send_message(translate(lang, "set_glass_invalid"))
        return

    data["glass_size_ml"] = ml
    save_chat_data(chat_id, data)
    context.chat_data["glass_size_ml"] = ml
    if data.get("reminders_active", True):
        cancel_reminders(context, chat_id)
        schedule_reminders(context, chat_id)
    await update.effective_chat.send_message(
        translate(
            lang,
            "set_glass_updated",
            glass_amount=format_amount(ml, lang),
            total_glasses=get_goal_glasses(data),
            unit_glass_plural=translate(lang, "unit_glass_plural"),
        )
    )


async def records(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """List today's individual water records with editable indexes."""
    chat_id = update.effective_chat.id
    data = load_chat_data(chat_id)
    tz = get_chat_timezone(data)
    lang = get_chat_language(data)
    day_entry = get_day_entry(data, tz)
    record_list = day_entry.setdefault("records", [])
    total_ml = int(day_entry.get("total_ml", 0))
    if not record_list:
        message = translate(lang, "records_empty")
        if total_ml:
            message += "\n" + translate(
                lang,
                "records_total",
                total_amount=format_amount(total_ml, lang),
            )
        await update.effective_chat.send_message(message)
        return

    lines: List[str] = [translate(lang, "records_header")]
    for index, record in enumerate(record_list, start=1):
        try:
            record_time = datetime.fromisoformat(record.get("timestamp", "")).astimezone(tz).strftime("%H:%M")
        except Exception:
            record_time = "??:??"
        amount_ml = int(record.get("ml", 0))
        lines.append(f"{index}. {record_time} - {format_amount(amount_ml, lang)}")
    lines.append(translate(lang, "records_total", total_amount=format_amount(total_ml, lang)))
    await update.effective_chat.send_message("\n".join(lines))


async def edit_record(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Edit one of today's individual records by index."""
    chat_id = update.effective_chat.id
    data = load_chat_data(chat_id)
    tz = get_chat_timezone(data)
    lang = get_chat_language(data)
    if len(context.args) < 2:
        await update.effective_chat.send_message(translate(lang, "edit_record_prompt"))
        return
    try:
        index = int(context.args[0])
    except ValueError:
        await update.effective_chat.send_message(translate(lang, "edit_record_prompt"))
        return
    new_ml = parse_amount(context.args[1], data)
    if new_ml is None:
        await update.effective_chat.send_message(translate(lang, "error_invalid_amount"))
        return

    day_entry = get_day_entry(data, tz)
    record_list = day_entry.setdefault("records", [])
    if index < 1 or index > len(record_list):
        await update.effective_chat.send_message(translate(lang, "edit_record_invalid_index"))
        return

    record = record_list[index - 1]
    old_ml = int(record.get("ml", 0))
    record["ml"] = new_ml
    record["edited_at"] = datetime.now(tz).isoformat()
    day_entry["total_ml"] = max(0, int(day_entry.get("total_ml", 0)) - old_ml + new_ml)
    save_chat_data(chat_id, data)
    await update.effective_chat.send_message(
        translate(
            lang,
            "edit_record_updated",
            index=index,
            old_amount=format_amount(old_ml, lang),
            new_amount=format_amount(new_ml, lang),
            total_amount=format_amount(day_entry["total_ml"], lang),
        )
    )


async def day_total(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show water intake for a specific date."""
    chat_id = update.effective_chat.id
    data = load_chat_data(chat_id)
    lang = get_chat_language(data)
    if not context.args:
        await update.effective_chat.send_message(translate(lang, "day_prompt"))
        return
    requested_day = parse_day_argument(context.args[0])
    if requested_day is None:
        await update.effective_chat.send_message(translate(lang, "invalid_date"))
        return
    day_key = requested_day.isoformat()
    entry = data.get("dates", {}).get(day_key, {"total_ml": 0})
    total_ml = int(entry.get("total_ml", 0))
    await update.effective_chat.send_message(
        translate(
            lang,
            "day_total",
            date=day_key,
            total_amount=format_amount(total_ml, lang),
        )
    )


async def set_day_total(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Set the total water intake for a past date."""
    chat_id = update.effective_chat.id
    data = load_chat_data(chat_id)
    tz = get_chat_timezone(data)
    lang = get_chat_language(data)
    if len(context.args) < 2:
        await update.effective_chat.send_message(translate(lang, "set_day_prompt"))
        return
    requested_day = parse_day_argument(context.args[0])
    if requested_day is None:
        await update.effective_chat.send_message(translate(lang, "invalid_date"))
        return
    today = datetime.now(tz).date()
    if requested_day == today:
        await update.effective_chat.send_message(translate(lang, "set_day_today_not_allowed"))
        return
    new_ml = parse_amount(context.args[1], data)
    if new_ml is None:
        await update.effective_chat.send_message(translate(lang, "error_invalid_amount"))
        return

    day_key = requested_day.isoformat()
    dates = data.setdefault("dates", {})
    entry = dates.setdefault(day_key, {"total_ml": 0, "records": []})
    entry.setdefault("records", [])
    old_ml = int(entry.get("total_ml", 0))
    entry["total_ml"] = new_ml
    entry["manual_total_edit"] = {
        "timestamp": datetime.now(tz).isoformat(),
        "old_ml": old_ml,
        "new_ml": new_ml,
    }
    save_chat_data(chat_id, data)
    await update.effective_chat.send_message(
        translate(
            lang,
            "set_day_updated",
            date=day_key,
            old_amount=format_amount(old_ml, lang),
            new_amount=format_amount(new_ml, lang),
        )
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/help command handler."""
    chat_id = update.effective_chat.id
    data = load_chat_data(chat_id)
    lang = get_chat_language(data)
    await update.effective_chat.send_message(get_help_message(lang))


async def info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/info command handler.

    Provides an overview of the bot and available commands without performing
    any scheduling or state changes.  It replicates the greeting and help
    information shown by /start but does not enable reminders or modify
    persistent data.
    """
    chat_id = update.effective_chat.id
    data = load_chat_data(chat_id)
    lang = get_chat_language(data)
    glass_size_ml = get_glass_size_ml(data)
    goal_glasses = get_goal_glasses(data)
    # Compose the greeting as in /start.  Use current configuration to
    # substitute units and values.  No scheduling or state changes occur.
    greeting = translate(
        lang,
        "greeting",
        daily_goal=f"{DAILY_GOAL_ML/1000:.1f}",
        daily_goal_amount=format_amount(DAILY_GOAL_ML, lang),
        total_glasses=goal_glasses,
        glass_size=glass_size_ml,
        glass_amount=format_amount(glass_size_ml, lang),
        unit_ml=translate(lang, "unit_ml"),
        unit_glass_plural=translate(lang, "unit_glass_plural"),
        unit_glass_singular=translate(lang, "unit_glass_singular"),
        button_yes=translate(lang, "button_yes"),
        button_no=translate(lang, "button_no"),
    )
    await update.effective_chat.send_message(greeting, parse_mode="Markdown")
    # Build help lines similarly to /start
    await update.effective_chat.send_message(get_help_message(lang))


async def download_data(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send the chat's data file to the user as a downloadable document."""
    chat_id = update.effective_chat.id
    path = data_file_path(chat_id)
    data = load_chat_data(chat_id)
    lang = get_chat_language(data)
    if not os.path.exists(path):
        await update.effective_chat.send_message(
            translate(lang, "download_no_data")
        )
        return
    from telegram import InputFile  # imported here to avoid top-level import if unused
    try:
        # Open the JSON file in binary mode so that the file contents are sent.
        with open(path, "rb") as f:
            file_to_send = InputFile(f, filename=os.path.basename(path))
            await context.bot.send_document(
                chat_id=chat_id,
                document=file_to_send,
                filename=os.path.basename(path),
                caption=translate(lang, "download_caption"),
            )
    except Exception as exc:
        logging.error(f"Failed to send backup file for chat {chat_id}: {exc}")
        await update.effective_chat.send_message(
            translate(lang, "download_error")
        )


async def upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Initiate the data file upload process.

    When invoked, the bot will wait for the next document message from the user
    to import as a backup.  After receiving a valid JSON file, the current
    chat's data will be replaced and reminders rescheduled accordingly.
    """
    chat_id = update.effective_chat.id
    # Set a flag indicating that the bot is waiting for a file upload
    context.chat_data["awaiting_upload"] = True
    # Prompt the user for upload using their language
    data = load_chat_data(chat_id)
    lang = get_chat_language(data)
    await update.effective_chat.send_message(
        translate(lang, "upload_prompt")
    )


async def handle_file_upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Process an uploaded JSON file when the bot is awaiting an upload.

    This handler is triggered by document messages.  If the chat is currently
    expecting an upload (as indicated by ``awaiting_upload`` in ``chat_data``),
    it will attempt to parse and import the file.  Otherwise it does nothing.
    """
    chat_id = update.effective_chat.id
    if not context.chat_data.get("awaiting_upload"):
        return
    document = update.message.document
    if document is None:
        return
    file_name = document.file_name or ""
    # Accept only JSON files
    data = load_chat_data(chat_id)
    lang = get_chat_language(data)
    if not file_name.lower().endswith(".json"):
        await update.effective_chat.send_message(
            translate(lang, "upload_invalid_extension")
        )
        context.chat_data["awaiting_upload"] = False
        return
    try:
        # Download the uploaded file to a temporary location
        file = await document.get_file()
        tmp_path = data_file_path(chat_id) + ".uploaded"
        await file.download_to_drive(tmp_path)
        # Read and validate JSON
        with open(tmp_path, "r", encoding="utf-8") as f:
            imported = json.load(f)
        if not isinstance(imported, dict) or "dates" not in imported:
            raise ValueError("The file does not have the expected structure.")
        # Save the imported data as the chat's new data
        save_chat_data(chat_id, imported)
        # Clear the upload flag
        context.chat_data["awaiting_upload"] = False
        # Remove the temporary file
        try:
            os.remove(tmp_path)
        except Exception:
            pass
        # Reschedule reminders to reflect any timezone change in the imported data
        cancel_reminders(context, chat_id)
        schedule_reminders(context, chat_id)
        await update.effective_chat.send_message(
            translate(lang, "upload_success")
        )
    except Exception as exc:
        logging.error(f"Failed to import backup file for chat {chat_id}: {exc}")
        await update.effective_chat.send_message(
            translate(lang, "upload_error")
        )
        context.chat_data["awaiting_upload"] = False


async def handle_water_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle free-form water entries such as "1", "320ml" or "6oz"."""
    text = update.message.text.strip() if update.message and update.message.text else ""
    if not text:
        return
    chat_id = update.effective_chat.id
    data = load_chat_data(chat_id)
    tz = get_chat_timezone(data)
    lang = get_chat_language(data)
    glass_size_ml = get_glass_size_ml(data)

    count: Optional[float] = None
    normalized = text.replace(",", ".").strip()
    if re.fullmatch(r"\d+(?:\.\d+)?", normalized):
        try:
            count = float(normalized)
        except ValueError:
            return
        if count <= 0:
            return
        ml = int(round(count * glass_size_ml))
    else:
        ml = parse_amount(text, data)
        if ml is None:
            return

    day_entry = get_day_entry(data, tz)
    day_entry["total_ml"] += ml
    day_entry["records"].append({
        "timestamp": datetime.now(tz).isoformat(),
        "ml": ml,
    })
    save_chat_data(chat_id, data)
    total_ml = day_entry["total_ml"]
    glasses = format_glass_count(total_ml, glass_size_ml)
    total_glasses = get_goal_glasses(data)
    unit_glass_singular = translate(lang, "unit_glass_singular")
    unit_glass_plural = translate(lang, "unit_glass_plural")
    unit_litre = translate(lang, "unit_litre")
    message_lines: List[str] = []
    if count is not None:
        unit_glass = unit_glass_singular if count == 1 else unit_glass_plural
        message_lines.append(
            translate(
                lang,
                "numeric_added",
                amount=format_amount(ml, lang),
                count=format_decimal(count),
                unit_glass=unit_glass,
                glass_amount=format_amount(glass_size_ml, lang),
            )
        )
    else:
        message_lines.append(
            translate(
                lang,
                "add_added",
                amount=format_amount(ml, lang),
                ml=ml,
                unit_ml=translate(lang, "unit_ml"),
            )
        )
    message_lines.append(
        translate(
            lang,
            "numeric_total",
            total_amount=format_amount(total_ml, lang),
            total_ml=total_ml,
            unit_ml=translate(lang, "unit_ml"),
            glasses=glasses,
            total_glasses=total_glasses,
            unit_glass_plural=unit_glass_plural,
        )
    )
    if total_ml >= DAILY_GOAL_ML:
        message_lines.append(
            translate(
                lang,
                "status_goal_reached",
                goal_litres=f"{DAILY_GOAL_ML/1000:.1f}",
                goal_amount=format_amount(DAILY_GOAL_ML, lang),
                unit_litre=unit_litre,
            )
        )
    await update.effective_chat.send_message("\n".join(message_lines))


###############################################################################
# Main entry point
###############################################################################

def main() -> None:
    """Run the bot using long polling.

    The ``Defaults`` object sets a global timezone for all date/time inputs.
    When naive datetime values are passed to ``run_repeating`` or similar
    functions, python‑telegram‑bot treats them as being in this timezone【246262834912692†L445-L450】.
    """
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    defaults = Defaults(tzinfo=TIMEZONE)
    # Define a post_init callback to set bot commands.  This ensures
    # users see a drop‑down list of commands with descriptions when they type '/'.
    async def post_init(application: Application) -> None:
        commands = [
            ("start", "Start or reset the bot and enable reminders"),
            ("help", "Show commands and examples"),
            ("enable", "Enable reminders"),
            ("disable", "Disable reminders"),
            ("next", "Show time until the next reminder"),
            ("status", "Show today's water intake"),
            ("add", "Add a glass or custom amount in ml/oz"),
            ("set_glass", "Set your default glass size"),
            ("records", "Show today's editable entries"),
            ("edit_record", "Edit one of today's entries"),
            ("day", "Show intake for a specific date"),
            ("set_day", "Set total intake for a past date"),
            ("week", "Show water intake over the last 7 days"),
            ("month", "Show water intake over the last 30 days"),
            ("set_timezone", "Set your timezone, e.g. /set_timezone Europe/Madrid"),
            ("set_language", "Set your language, e.g. /set_language es"),
            ("set_hours", "Set the daily reminder hours, e.g. /set_hours 8 20"),
            ("download", "Download your water intake data file"),
            ("upload", "Import a water intake data file"),
            ("info", "Show information about the bot and commands"),
        ]
        try:
            await application.bot.set_my_commands(commands)
        except Exception as exc:
            logging.warning(f"Failed to set bot commands: {exc}")
        # After setting commands, restore reminders for chats that have them active.
        try:
            from types import SimpleNamespace
            import os
            # Iterate over all saved data files to restore scheduled reminders
            for fname in os.listdir(DATA_DIR):
                if not (fname.startswith("water_data_") and fname.endswith(".json")):
                    continue
                try:
                    chat_id_part = fname[len("water_data_") : -5]  # remove prefix and .json
                    chat_id = int(chat_id_part)
                except Exception:
                    continue
                logging.info(f"[post_init] Checking data file {fname} for chat {chat_id}")
                data = load_chat_data(chat_id)
                # Ensure new fields introduced in updates are present in existing data
                modified = False
                # Provide defaults for missing waking hours
                if "wake_start" not in data:
                    data["wake_start"] = WAKE_START_HOUR
                    modified = True
                    logging.info(f"[post_init] Added missing 'wake_start' for chat {chat_id}")
                if "wake_end" not in data:
                    data["wake_end"] = WAKE_END_HOUR
                    modified = True
                    logging.info(f"[post_init] Added missing 'wake_end' for chat {chat_id}")
                # Default reminders_active to True if missing
                if "reminders_active" not in data:
                    data["reminders_active"] = True
                    modified = True
                    logging.info(f"[post_init] Added missing 'reminders_active' for chat {chat_id}")
                # Default language to global default if missing
                if "language" not in data or data["language"] is None:
                    data["language"] = DEFAULT_LANGUAGE
                    modified = True
                    logging.info(f"[post_init] Added missing 'language' for chat {chat_id}")
                # Default timezone to global default if missing or None
                if "timezone" not in data or data["timezone"] is None:
                    data["timezone"] = DEFAULT_TIMEZONE_NAME
                    modified = True
                    logging.info(f"[post_init] Added missing 'timezone' for chat {chat_id}")
                if "glass_size_ml" not in data:
                    data["glass_size_ml"] = GLASS_SIZE_ML
                    modified = True
                    logging.info(f"[post_init] Added missing 'glass_size_ml' for chat {chat_id}")
                # Save the file if new fields were added
                if modified:
                    save_chat_data(chat_id, data)
                    logging.info(f"[post_init] Persisted updated fields for chat {chat_id}")
                # Only restore if reminders are enabled for this chat
                if data.get("reminders_active", True):
                    # Create a temporary context with its own chat_data dictionary.  We
                    # cannot assign to application.chat_data because it is read‑only.
                    tmp_chat_data: Dict[str, Any] = {}
                    chat_ctx = SimpleNamespace(job_queue=application.job_queue, chat_data=tmp_chat_data, bot=application.bot)
                    schedule_reminders(chat_ctx, chat_id)
                    logging.info(f"[post_init] Scheduled reminders on startup for chat {chat_id}")
        except Exception as exc:
            logging.warning(f"Failed to restore scheduled reminders on startup: {exc}")
        # Watch Kevin's data file for external changes (Muse space sync)
        # and confirm them over Telegram like in-bot registrations.
        try:
            if application.job_queue is not None:
                application.job_queue.run_repeating(
                    external_sync_watch,
                    interval=EXTERNAL_WATCH_INTERVAL_SECONDS,
                    first=EXTERNAL_WATCH_INTERVAL_SECONDS,
                    name="external_sync_watch",
                )
                logging.info("[post_init] External sync watcher started")
        except Exception as exc:
            logging.warning(f"Failed to start external sync watcher: {exc}")

    application = (
        Application.builder()
        .token(TOKEN)
        .defaults(defaults)
        .post_init(post_init)
        .build()
    )
    # Register handlers
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("enable", enable))
    application.add_handler(CommandHandler("disable", disable))
    application.add_handler(CommandHandler("next", next_reminder))
    application.add_handler(CommandHandler("status", status))
    application.add_handler(CommandHandler("add", add))
    application.add_handler(CommandHandler("set_glass", set_glass))
    application.add_handler(CommandHandler("records", records))
    application.add_handler(CommandHandler("edit_record", edit_record))
    application.add_handler(CommandHandler("day", day_total))
    application.add_handler(CommandHandler("set_day", set_day_total))
    application.add_handler(CommandHandler("week", week))
    application.add_handler(CommandHandler("month", month))
    application.add_handler(CommandHandler("set_timezone", set_timezone))
    application.add_handler(CommandHandler("set_language", set_language))
    application.add_handler(CommandHandler("set_hours", set_hours))
    application.add_handler(CommandHandler("download", download_data))
    application.add_handler(CommandHandler("upload", upload))
    application.add_handler(CommandHandler("info", info))
    # Button callbacks for inline keyboards
    application.add_handler(CallbackQueryHandler(button))
    # Document upload handler.  Triggered on any document message
    application.add_handler(MessageHandler(filters.Document.ALL, handle_file_upload))
    # Free-form water entry handler.  Accepts messages like "1", "320ml" or "6oz".
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_water_message))
    # Start polling
    application.run_polling()


if __name__ == "__main__":
    main()
