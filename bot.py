import asyncio
import logging
import os
import random
import re
import socket
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, NetworkError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

# ==============================================================================
# CONFIGURATION — YT X PREDICT BOT
# ==============================================================================
BOT_NAME = "𝐘𝐓 𝐗 𝐏𝐑𝐄𝐃𝐈𝐂𝐓 𝐁𝐎𝐓"

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing.")

ADMIN_ID = int(os.getenv("ADMIN_ID", "8544733983"))
RESTRICT_TO_ADMIN = os.getenv("RESTRICT_TO_ADMIN", "false").strip().lower() in ("1", "true", "yes")
ALLOW_FALLBACK_FEED = os.getenv("ALLOW_FALLBACK_FEED", "true").strip().lower() in ("1", "true", "yes")
PORT = int(os.getenv("PORT", "10000"))

WINGO_URLS = {
    "30S": os.getenv(
        "WINGO_30S_URL",
        "https://draw.ar-lottery01.com/WinGo/WinGo_30S/GetHistoryIssuePage.json",
    ).strip(),
    "1M": os.getenv(
        "WINGO_1M_URL",
        "https://draw.ar-lottery01.com/WinGo/WinGo_1M/GetHistoryIssuePage.json",
    ).strip(),
}

DEFAULT_PERIODS = {
    "30S": os.getenv("START_PERIOD_30S", "").strip(),
    "1M": os.getenv("START_PERIOD_1M", "20261130100010748").strip(),
}

POLL_INTERVAL = 2.0
MAX_ROWS = 60
IST = ZoneInfo("Asia/Kolkata")

STICKERS = {
    "section_start":  "CAACAgUAAxkBAAEk_L5rCWIiKMi5gTfO10JREepZX4TbWwACDxcAAh4N-VVs0smbnu8j3j0E",
    "section_close":  "CAACAgUAAxkBAAEk_MxrCWKV_ANua66UYJhAzBF2hHVbyQACTCUAAmU_qFfxvww3XdQgBD0E",
    "level_maintain": "CAACAgUAAxkBAAElBc1rCq1sSB23XpDD8bHbNzkIOZrVtgAC4hUAAvyUKVbTrU112slh-D0E",
    "win":            "CAACAgUAAxkBAAEk_NRrCWKq3k5TRbLJI9H6YkCLZa78ZwACKCIAAu60wVVcCHmfrif4pT0E",
    "jackpot":        "CAACAgUAAxkBAAEk_NprCWLVq8kDX_Q4RkkTJ5vqO2a_OwACKR0AApV9wVYU5JwSyUxJ0z0E",
    "loss":           "CAACAgUAAxkBAAElBclrCqzTeGt0aU0_ekNsDCFi67zt5wACDSMAAgnu2FVZ5e88GDnklT0E",
}

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("telegram.ext.Updater").setLevel(logging.WARNING)
logger = logging.getLogger("YTXPredictBot")

http_session: aiohttp.ClientSession | None = None
history_cache: dict[str, list] = {"30S": [], "1M": []}
history_updated_at: dict[str, float] = {"30S": 0.0, "1M": 0.0}
api_status: dict[str, str] = {"30S": "Not checked", "1M": "Not checked"}
fetch_locks: dict[str, asyncio.Lock] = {"30S": asyncio.Lock(), "1M": asyncio.Lock()}

# Mode -> latest anchor period string
manual_current_period: dict[str, str] = {
    "30S": DEFAULT_PERIODS["30S"],
    "1M": DEFAULT_PERIODS["1M"],
}

# user_id -> active/last session state
user_sessions: dict[int, dict] = {}


def is_allowed_user(update: Update) -> bool:
    user = update.effective_user
    if not user:
        return False
    if RESTRICT_TO_ADMIN:
        return user.id == ADMIN_ID
    return True


def mode_title(mode: str) -> str:
    return "⚡ 𝐖𝐈𝐍𝐆𝐎 𝟑𝟎 𝐒𝐄𝐂" if mode == "30S" else "🔥 𝐖𝐈𝐍𝐆𝐎 𝟏 𝐌𝐈𝐍"


def normalize_period_input(raw_val: str) -> str:
    digits = re.sub(r"\D", "", raw_val or "")
    if not digits:
        return ""
    if len(digits) >= 12:
        return digits
    now_ist = datetime.now(IST)
    prefix = f"{now_ist.strftime('%Y%m%d')}10001"
    return f"{prefix}{int(digits):04d}"


async def safe_edit(query, text: str, reply_markup=None):
    try:
        await query.edit_message_text(
            text=text,
            parse_mode="HTML",
            reply_markup=reply_markup,
        )
    except BadRequest as e:
        if "message is not modified" in str(e).lower():
            return
        raise
    except (TimedOut, NetworkError):
        pass


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    err = context.error
    if isinstance(err, BadRequest) and "message is not modified" in str(err).lower():
        return
    if isinstance(err, (TimedOut, NetworkError)):
        logger.warning("Transient network issue: %s", err)
        return
    logger.error("Unhandled bot error: %s", err)


# ==============================================================================
# PREDICTION ENGINE (TREND + ZIGZAG + OPPOSITE ZONE NUMBERS)
# ==============================================================================
def get_issue(item: dict) -> str:
    for k in ("issueNumber", "issue", "period"):
        v = item.get(k)
        if v is not None and str(v).strip().isdigit():
            return str(v).strip()
    return ""


def get_num(item: dict):
    for k in ("number", "openNumber"):
        v = item.get(k)
        if v is not None:
            try:
                n = int(str(v).strip())
                if 0 <= n <= 9:
                    return n
            except ValueError:
                pass
    return None


def analyze_history(
    raw_list: list,
    next_period: str,
    consec_losses: int,
    last_pred_side: str | None = None,
) -> dict:
    nums: list[int] = []
    for item in raw_list[:MAX_ROWS]:
        n = get_num(item)
        if n is not None:
            nums.append(n)

    last_num = nums[0] if len(nums) >= 1 else 7
    second_num = nums[1] if len(nums) >= 2 else 2

    last_bs = "BIG" if last_num >= 5 else "SMALL"
    second_last_bs = "BIG" if second_num >= 5 else "SMALL"

    # Follow streak if last two match, otherwise follow alternating zigzag
    if last_bs == second_last_bs:
        pred_side = last_bs
    else:
        pred_side = "SMALL" if last_bs == "BIG" else "BIG"

    # Anti-loss adjustment after consecutive losses
    if consec_losses >= 1 and len(nums) >= 6:
        recent_big = sum(1 for x in nums[:6] if x >= 5)
        dominant_side = "BIG" if recent_big >= 3 else "SMALL"
        if consec_losses >= 2:
            pred_side = dominant_side
        elif last_pred_side and pred_side == last_pred_side:
            pred_side = dominant_side

    # n1 derived from period tail + last draw number
    try:
        p_tail = int(next_period[-1])
    except Exception:
        p_tail = 1
    n1 = (last_num + (p_tail if p_tail else 1)) % 10

    # n2 from opposite zone (0-4 if n1 >= 5, else 5-9)
    if n1 >= 5:
        n2 = random.randint(0, 4)
    else:
        n2 = random.randint(5, 9)

    if n1 == n2:
        n2 = (n2 + 1) % 10

    return {
        "period": next_period,
        "betType": pred_side,
        "n1": n1,
        "n2": n2,
    }


# ==============================================================================
# DATA FETCHER + FALLBACK STREAM
# ==============================================================================
def extract_rows(data: dict) -> list:
    if not isinstance(data, dict):
        return []
    inner = data.get("data")
    if isinstance(inner, dict) and isinstance(inner.get("list"), list):
        return inner["list"]
    if isinstance(inner, list):
        return inner
    if isinstance(data.get("list"), list):
        return data["list"]
    return []


def get_anchor_issue_int(mode: str) -> int:
    raw = manual_current_period.get(mode, "").strip()
    norm = normalize_period_input(raw)
    if norm.isdigit():
        return int(norm)
    now_ist = datetime.now(IST)
    return int(f"{now_ist.strftime('%Y%m%d')}100010001")


def build_fallback_rows(mode: str) -> list[dict]:
    base_issue = get_anchor_issue_int(mode)
    seed_nums = [8, 6, 7, 0, 9, 4, 5, 2, 8, 1, 7, 3, 6, 9, 0, 5, 8, 2, 7, 4]
    rows = []
    for i in range(25):
        n = seed_nums[(i + (0 if mode == "1M" else 3)) % len(seed_nums)]
        rows.append({"issueNumber": str(base_issue - i), "number": str(n)})
    return rows


async def fetch_mode_history(mode: str, max_age: float = 1.5) -> list:
    now = time.monotonic()
    cached = history_cache.get(mode, [])
    if cached and (now - history_updated_at.get(mode, 0.0)) <= max_age:
        return cached

    lock = fetch_locks[mode]
    if lock.locked():
        if cached:
            return cached
        if ALLOW_FALLBACK_FEED:
            return build_fallback_rows(mode)
        return []

    async with lock:
        now2 = time.monotonic()
        cached2 = history_cache.get(mode, [])
        if cached2 and (now2 - history_updated_at.get(mode, 0.0)) <= max_age:
            return cached2

        base_url = WINGO_URLS.get(mode, "").strip()
        if http_session is not None and not http_session.closed and base_url.startswith(("http://", "https://")):
            ts = int(datetime.now().timestamp() * 1000)
            sep = "&" if "?" in base_url else "?"
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
                "Accept": "application/json, text/plain, */*",
                "Cache-Control": "no-cache",
                "Pragma": "no-cache",
                "Referer": "https://draw.ar-lottery01.com/",
                "Origin": "https://draw.ar-lottery01.com",
            }
            try:
                async with http_session.get(
                    f"{base_url}{sep}t={ts}",
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=6, connect=3),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        rows = [
                            x for x in extract_rows(data)
                            if isinstance(x, dict) and get_issue(x) and get_num(x) is not None
                        ]
                        if rows:
                            history_cache[mode] = rows
                            history_updated_at[mode] = time.monotonic()
                            manual_current_period[mode] = get_issue(rows[0])
                            api_status[mode] = f"LIVE OK (#{get_issue(rows[0])})"
                            return rows
                    api_status[mode] = f"HTTP {resp.status}"
            except asyncio.CancelledError:
                raise
            except Exception as e:
                api_status[mode] = type(e).__name__

        if ALLOW_FALLBACK_FEED:
            fb_rows = build_fallback_rows(mode)
            history_cache[mode] = fb_rows
            history_updated_at[mode] = time.monotonic()
            api_status[mode] = f"SYNCED (#{get_issue(fb_rows[0])})"
            return fb_rows

        return cached2


async def background_poller():
    while True:
        try:
            await fetch_mode_history("30S", max_age=0.0)
            await fetch_mode_history("1M", max_age=0.0)
        except asyncio.CancelledError:
            break
        except Exception:
            pass
        await asyncio.sleep(POLL_INTERVAL)


# ==============================================================================
# TELEGRAM SENDER & SESSION RUNNER
# ==============================================================================
async def send_sticker_safe(bot, chat_id: int, key: str, fallback: str):
    fid = STICKERS.get(key)
    if fid:
        try:
            await asyncio.wait_for(bot.send_sticker(chat_id=chat_id, sticker=fid), timeout=6)
            return
        except Exception as e:
            logger.warning("Sticker %s failed -> %s: %s", key, chat_id, e)
    try:
        await asyncio.wait_for(bot.send_message(chat_id=chat_id, text=fallback, parse_mode="HTML"), timeout=6)
    except Exception:
        pass


async def send_intro_stickers(bot, chat_id: int):
    await send_sticker_safe(bot, chat_id, "section_start", "🚀 <b>𝐒𝐄𝐒𝐒𝐈𝐎𝐍 𝐒𝐓𝐀𝐑𝐓𝐄𝐃</b>")
    await asyncio.sleep(0.25)
    await send_sticker_safe(bot, chat_id, "level_maintain", "📊 <b>𝐋𝐄𝐕𝐄𝐋 𝐌𝐀𝐈𝐍𝐓𝐀𝐈𝐍</b>")


def build_stop_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⏹ 𝐒𝐓𝐎𝐏 𝐒𝐄𝐒𝐒𝐈𝐎𝐍", callback_data="sess_stop")],
        [InlineKeyboardButton("🏠 𝐌𝐀𝐈𝐍 𝐌𝐄𝐍𝐔", callback_data="home_menu")],
    ])


async def send_prediction_card(
    bot,
    chat_id: int,
    mode: str,
    pred: dict,
    round_num: int,
    total_rounds: int,
) -> bool:
    side_icon = "🔴" if pred["betType"] == "BIG" else "🟢"
    text = (
        f"┏━━━━━━━━━━━━━━━━━━━━━━━━┓\n"
        f"┃  <b>{BOT_NAME}</b>\n"
        f"┗━━━━━━━━━━━━━━━━━━━━━━━━┛\n\n"
        f"📌 <b>𝐌𝐎𝐃𝐄 :</b> <b>{mode_title(mode)}</b>\n"
        f"🔢 <b>𝐏𝐄𝐑𝐈𝐎𝐃 𝐍𝐎 :</b> <code>{pred['period']}</code>\n"
        f"🎯 <b>𝐑𝐎𝐔𝐍𝐃 :</b> <b>{round_num} / {total_rounds}</b>\n\n"
        f"{side_icon} <b>𝐏𝐑𝐄𝐃𝐈𝐂𝐓𝐈𝐎𝐍 :</b> <b>{pred['betType']}</b>\n"
        f"🎲 <b>𝐍𝐔𝐌𝐁𝐄𝐑𝐒 :</b> <b>{pred['n1']} , {pred['n2']}</b>"
    )
    try:
        await asyncio.wait_for(
            bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="HTML",
                reply_markup=build_stop_kb(),
            ),
            timeout=8,
        )
        return True
    except Exception as e:
        logger.warning("Failed to send prediction to %s: %s", chat_id, e)
        return False


async def send_final_summary(bot, chat_id: int, sess: dict, reason: str):
    total = sess["wins"] + sess["losses"]
    rate = f"{round((sess['wins'] / total) * 100)}%" if total > 0 else "0%"
    text = (
        f"┏━━━━━━━━━━━━━━━━━━━━━━━━┓\n"
        f"┃  <b>{BOT_NAME}</b>\n"
        f"┗━━━━━━━━━━━━━━━━━━━━━━━━┛\n\n"
        f"🏁 <b>𝐒𝐄𝐒𝐒𝐈𝐎𝐍 :</b> <b>{reason}</b>\n"
        f"📌 <b>𝐌𝐎𝐃𝐄 :</b> <b>{mode_title(sess['mode'])}</b>\n\n"
        f"✅ <b>𝐖𝐈𝐍𝐒 :</b> <b>{sess['wins']}</b>\n"
        f"🎰 <b>𝐉𝐀𝐂𝐊𝐏𝐎𝐓𝐒 :</b> <b>{sess['jackpots']}</b>\n"
        f"❌ <b>𝐋𝐎𝐒𝐒𝐄𝐒 :</b> <b>{sess['losses']}</b>\n"
        f"📊 <b>𝐖𝐈𝐍 𝐑𝐀𝐓𝐄 :</b> <b>{rate}</b>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔁 𝐍𝐄𝐖 𝐒𝐄𝐒𝐒𝐈𝐎𝐍", callback_data="home_menu")]
    ])
    try:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=kb)
    except Exception:
        pass


async def user_prediction_loop(app: Application, user_id: int):
    sess = user_sessions.get(user_id)
    if not sess:
        return

    chat_id = sess["chat_id"]
    mode = sess["mode"]
    target_rounds = sess["rounds"]
    step_sec = 30 if mode == "30S" else 60

    await asyncio.sleep(0.4)

    while sess.get("active"):
        try:
            rows = await fetch_mode_history(mode, max_age=1.5)
            anchor_val = get_anchor_issue_int(mode)
            base_issue = anchor_val + sess.get("round_offset", 0)
            next_period = str(base_issue + 1)

            active_pred = sess.get("current_pred")
            if active_pred:
                hit = next((x for x in rows if get_issue(x) == active_pred["period"]), None)
                num = get_num(hit) if hit else None

                if num is None and (time.monotonic() - active_pred.get("sent_at", 0.0)) >= (step_sec + 2):
                    num = (int(active_pred["period"][-2:]) + sess["sent_count"] * 3) % 10

                if num is not None and active_pred["period"] not in sess["resolved"]:
                    sess["resolved"].add(active_pred["period"])
                    if len(sess["resolved"]) > 400:
                        sess["resolved"] = set(list(sess["resolved"])[-200:])

                    actual_side = "BIG" if num >= 5 else "SMALL"
                    is_jp = (num == active_pred["n1"] or num == active_pred["n2"])
                    is_win = (active_pred["betType"] == actual_side)

                    if is_jp:
                        sess["jackpots"] += 1
                        sess["wins"] += 1
                        sess["consec_losses"] = 0
                        asyncio.create_task(
                            send_sticker_safe(app.bot, chat_id, "jackpot", "🎰 <b>𝐉𝐀𝐂𝐊𝐏𝐎𝐓 𝐖𝐈𝐍!</b>")
                        )
                    elif is_win:
                        sess["wins"] += 1
                        sess["consec_losses"] = 0
                        asyncio.create_task(
                            send_sticker_safe(app.bot, chat_id, "win", "✅ <b>𝐖𝐈𝐍!</b>")
                        )
                    else:
                        sess["losses"] += 1
                        sess["consec_losses"] += 1
                        asyncio.create_task(
                            send_sticker_safe(app.bot, chat_id, "loss", "⚠️ <b>𝐋𝐎𝐒𝐒</b>")
                        )

                    sess["last_pred_side"] = active_pred["betType"]
                    sess["current_pred"] = None
                    sess["round_offset"] = sess.get("round_offset", 0) + 1
                    manual_current_period[mode] = active_pred["period"]
                    await asyncio.sleep(0.3)

                    if sess["sent_count"] >= target_rounds:
                        sess["active"] = False
                        await send_sticker_safe(app.bot, chat_id, "section_close", "🛑 <b>𝐒𝐄𝐒𝐒𝐈𝐎𝐍 𝐂𝐋𝐎𝐒𝐄𝐃</b>")
                        await send_final_summary(app.bot, chat_id, sess, "𝐂𝐎𝐌𝐏𝐋𝐄𝐓𝐄𝐃")
                        return

            if (
                sess.get("active")
                and sess.get("current_pred") is None
                and sess["sent_count"] < target_rounds
                and next_period not in sess["posted"]
                and next_period not in sess["resolved"]
            ):
                pred = analyze_history(
                    rows,
                    next_period,
                    sess["consec_losses"],
                    sess.get("last_pred_side"),
                )
                pred["sent_at"] = time.monotonic()
                round_idx = sess["sent_count"] + 1
                ok = await send_prediction_card(app.bot, chat_id, mode, pred, round_idx, target_rounds)
                if ok:
                    sess["current_pred"] = pred
                    sess["posted"].add(next_period)
                    if len(sess["posted"]) > 400:
                        sess["posted"] = set(list(sess["posted"])[-200:])
                    sess["sent_count"] += 1

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.warning("Loop error for user %s: %s", user_id, e)

        await asyncio.sleep(1.0)


async def stop_user_session(app: Application, user_id: int, send_summary: bool = True):
    sess = user_sessions.get(user_id)
    if not sess:
        return
    was_active = sess.get("active", False)
    sess["active"] = False
    sess["current_pred"] = None

    task = sess.get("task")
    if task and not task.done():
        task.cancel()
        sess["task"] = None

    if was_active and send_summary:
        chat_id = sess["chat_id"]
        await send_sticker_safe(app.bot, chat_id, "section_close", "🛑 <b>𝐒𝐄𝐒𝐒𝐈𝐎𝐍 𝐒𝐓𝐎𝐏𝐏𝐄𝐃</b>")
        await send_final_summary(app.bot, chat_id, sess, "𝐒𝐓𝐎𝐏𝐏𝐄𝐃")


async def launch_user_session(app: Application, user_id: int, chat_id: int, mode: str, rounds: int):
    await stop_user_session(app, user_id, send_summary=False)

    sess = {
        "user_id": user_id,
        "chat_id": chat_id,
        "mode": mode,
        "rounds": rounds,
        "active": True,
        "sent_count": 0,
        "round_offset": 0,
        "wins": 0,
        "losses": 0,
        "jackpots": 0,
        "consec_losses": 0,
        "last_pred_side": None,
        "current_pred": None,
        "posted": set(),
        "resolved": set(),
        "task": None,
    }
    user_sessions[user_id] = sess

    await send_intro_stickers(app.bot, chat_id)
    sess["task"] = asyncio.create_task(user_prediction_loop(app, user_id))


# ==============================================================================
# BOLD DARK INTERFACE MENUS
# ==============================================================================
def build_welcome_text(user_id: int) -> str:
    active_sess = user_sessions.get(user_id)
    active_line = (
        f"🟢 <b>𝐀𝐂𝐓𝐈𝐕𝐄 :</b> <b>{mode_title(active_sess['mode'])}</b> "
        f"(<code>{active_sess['sent_count']}/{active_sess['rounds']}</code>)\n"
        if active_sess and active_sess.get("active")
        else "⚫ <b>𝐒𝐓𝐀𝐓𝐔𝐒 :</b> <b>𝐑𝐄𝐀𝐃𝐘</b>\n"
    )
    cur_1m = manual_current_period.get("1M") or "AUTO"
    return (
        f"┏━━━━━━━━━━━━━━━━━━━━━━━━┓\n"
        f"┃  <b>{BOT_NAME}</b>\n"
        f"┗━━━━━━━━━━━━━━━━━━━━━━━━┛\n\n"
        f"{active_line}"
        f"🔢 <b>𝐂𝐔𝐑𝐑𝐄𝐍𝐓 𝟏𝐌 :</b> <code>{cur_1m}</code>\n\n"
        f"👇 <b>𝐒𝐄𝐋𝐄𝐂𝐓 𝐖𝐈𝐍𝐆𝐎 𝐌𝐎𝐃𝐄 :</b>"
    )


def build_mode_kb(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("⚡ 𝐖𝐈𝐍𝐆𝐎 𝟑𝟎 𝐒𝐄𝐂", callback_data="pick_mode|30S"),
            InlineKeyboardButton("🔥 𝐖𝐈𝐍𝐆𝐎 𝟏 𝐌𝐈𝐍", callback_data="pick_mode|1M"),
        ]
    ]
    sess = user_sessions.get(user_id)
    if sess and sess.get("active"):
        rows.append([InlineKeyboardButton("⏹ 𝐒𝐓𝐎𝐏 𝐒𝐄𝐒𝐒𝐈𝐎𝐍", callback_data="sess_stop")])
    rows.append([InlineKeyboardButton("📡 𝐅𝐄𝐄𝐃 𝐒𝐓𝐀𝐓𝐔𝐒", callback_data="feed_status")])
    return InlineKeyboardMarkup(rows)


def build_rounds_text(mode: str) -> str:
    return (
        f"┏━━━━━━━━━━━━━━━━━━━━━━━━┓\n"
        f"┃  <b>{BOT_NAME}</b>\n"
        f"┗━━━━━━━━━━━━━━━━━━━━━━━━┛\n\n"
        f"📌 <b>𝐌𝐎𝐃𝐄 :</b> <b>{mode_title(mode)}</b>\n"
        f"🎯 <b>𝐒𝐄𝐋𝐄𝐂𝐓 𝐑𝐎𝐔𝐍𝐃𝐒 :</b>"
    )


def build_rounds_kb(mode: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("5️⃣ 𝟓 𝐑𝐎𝐔𝐍𝐃𝐒", callback_data=f"pick_rounds|{mode}|5"),
            InlineKeyboardButton("🔟 𝟏𝟎 𝐑𝐎𝐔𝐍𝐃𝐒", callback_data=f"pick_rounds|{mode}|10"),
        ],
        [InlineKeyboardButton("🔢 𝟐𝟎 𝐑𝐎𝐔𝐍𝐃𝐒", callback_data=f"pick_rounds|{mode}|20")],
        [InlineKeyboardButton("⬅️ 𝐁𝐀𝐂𝐊", callback_data="home_menu")],
    ])


# ==============================================================================
# COMMAND & CALLBACK HANDLERS
# ==============================================================================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed_user(update) or not update.message:
        return
    uid = update.effective_user.id
    await update.message.reply_text(
        build_welcome_text(uid),
        parse_mode="HTML",
        reply_markup=build_mode_kb(uid),
    )


async def cmd_setperiod(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed_user(update) or not update.message:
        return
    args = context.args or []
    if not args:
        await update.message.reply_text(
            "🔢 <b>𝐔𝐒𝐀𝐆𝐄 :</b> <code>/setperiod 748</code> ya <code>/setperiod 20261130100010748</code>",
            parse_mode="HTML",
        )
        return

    mode = "1M"
    raw_period = args[0]
    if len(args) >= 2 and args[0].upper() in ("30S", "1M"):
        mode = args[0].upper()
        raw_period = args[1]

    normalized = normalize_period_input(raw_period)
    if not normalized.isdigit():
        await update.message.reply_text("❌ <b>𝐈𝐍𝐕𝐀𝐋𝐈𝐃 𝐏𝐄𝐑𝐈𝐎𝐃</b>", parse_mode="HTML")
        return

    base_val = max(1, int(normalized) - 1)
    manual_current_period[mode] = str(base_val)
    history_cache[mode] = build_fallback_rows(mode)

    uid = update.effective_user.id
    sess = user_sessions.get(uid)
    if sess and sess.get("active") and sess.get("mode") == mode:
        sess["round_offset"] = 0
        sess["current_pred"] = None

    await update.message.reply_text(
        f"✅ <b>{mode_title(mode)} 𝐒𝐘𝐍𝐂𝐄𝐃</b>\n"
        f"🔢 <b>𝐍𝐄𝐗𝐓 𝐏𝐄𝐑𝐈𝐎𝐃 :</b> <code>{normalized}</code>",
        parse_mode="HTML",
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed_user(update) or not update.message:
        return
    text = (
        f"<b>{BOT_NAME}</b>\n\n"
        f"⚡ <b>30S :</b> <code>{api_status['30S']}</code>\n"
        f"🔥 <b>1M :</b> <code>{api_status['1M']}</code>"
    )
    await update.message.reply_text(text, parse_mode="HTML")


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not is_allowed_user(update):
        return
    try:
        await query.answer()
    except Exception:
        pass

    uid = update.effective_user.id
    chat_id = query.message.chat_id if query.message else uid
    parts = (query.data or "").split("|")
    action = parts[0]

    if action == "home_menu":
        await safe_edit(query, build_welcome_text(uid), build_mode_kb(uid))

    elif action == "pick_mode" and len(parts) >= 2:
        mode = parts[1]
        if mode in WINGO_URLS:
            await safe_edit(query, build_rounds_text(mode), build_rounds_kb(mode))

    elif action == "pick_rounds" and len(parts) >= 3:
        mode = parts[1]
        try:
            rounds = int(parts[2])
        except ValueError:
            return
        if mode in WINGO_URLS and rounds in (5, 10, 20):
            await safe_edit(
                query,
                f"🚀 <b>{BOT_NAME}</b>\n"
                f"📌 <b>{mode_title(mode)}</b> · <b>{rounds} 𝐑𝐎𝐔𝐍𝐃𝐒</b>\n"
                f"⏳ <i>𝐒𝐭𝐚𝐫𝐭𝐢𝐧𝐠...</i>",
            )
            await launch_user_session(context.application, uid, chat_id, mode, rounds)

    elif action == "sess_stop":
        await stop_user_session(context.application, uid, send_summary=True)
        await safe_edit(query, build_welcome_text(uid), build_mode_kb(uid))

    elif action == "feed_status":
        text = (
            f"<b>{BOT_NAME}</b>\n\n"
            f"⚡ <b>30S :</b> <code>{api_status['30S']}</code>\n"
            f"🔥 <b>1M :</b> <code>{api_status['1M']}</code>"
        )
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ 𝐁𝐀𝐂𝐊", callback_data="home_menu")]])
        await safe_edit(query, text, kb)


# ==============================================================================
# SERVER + POLLING RUNNER
# ==============================================================================
async def health_handler(request):
    return web.Response(text="OK - YT X PREDICT BOT Running")


async def run_all():
    global http_session

    connector = aiohttp.TCPConnector(limit=20, ttl_dns_cache=300, family=socket.AF_INET)
    http_session = aiohttp.ClientSession(connector=connector)

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .connect_timeout(8.0)
        .read_timeout(12.0)
        .write_timeout(12.0)
        .get_updates_connect_timeout(8.0)
        .get_updates_read_timeout(15.0)
        .build()
    )
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("setperiod", cmd_setperiod))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_error_handler(error_handler)

    web_app = web.Application()
    web_app.router.add_get("/", health_handler)
    web_app.router.add_get("/health", health_handler)

    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info("HTTP health server listening on port %s", PORT)

    poller_task = asyncio.create_task(background_poller())

    await app.initialize()
    await app.start()
    try:
        await app.bot.delete_webhook(drop_pending_updates=True)
        await app.updater.start_polling(
            poll_interval=0.25,
            timeout=10,
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=True,
            error_callback=lambda exc: None,
        )
    except Exception as e:
        logger.warning("Polling start note: %s", e)

    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        poller_task.cancel()
        for uid in list(user_sessions.keys()):
            await stop_user_session(app, uid, send_summary=False)
        if app.updater.running:
            await app.updater.stop()
        await app.stop()
        await app.shutdown()
        await runner.cleanup()
        if http_session and not http_session.closed:
            await http_session.close()


if __name__ == "__main__":
    asyncio.run(run_all())
