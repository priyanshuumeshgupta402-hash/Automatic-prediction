from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import signal
import socket
import time
import uuid
from collections import deque
from datetime import datetime

import aiohttp
from aiohttp import web
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, Conflict, InvalidToken, NetworkError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

try:
    from curl_cffi.requests import AsyncSession as CffiAsyncSession
except ImportError:
    CffiAsyncSession = None

# ==============================================================================
# CONFIGURATION — YT X PREDICT BOT
# ==============================================================================
BOT_NAME = "𝐘𝐓 𝐗 𝐏𝐑𝐄𝐃𝐈𝐂𝐓 𝐁𝐎𝐓"

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError(
        "BOT_TOKEN environment variable is missing. "
        "Set BOT_TOKEN in your environment or .env file before starting."
    )


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


ADMIN_ID = _env_int("ADMIN_ID", 8544733983)
RESTRICT_TO_ADMIN = os.getenv("RESTRICT_TO_ADMIN", "false").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
PORT = _env_int("PORT", 10000)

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

POLL_INTERVAL = 2.0
MAX_ROWS = 60
ROUND_WAIT_LIMIT = {"30S": 75.0, "1M": 140.0}
PROXY_URL = (
    os.getenv("PROXY_URL", "").strip()
    or os.getenv("HTTPS_PROXY", "").strip()
    or os.getenv("HTTP_PROXY", "").strip()
    or None
)

STICKERS = {
    "section_start": "CAACAgUAAxkBAAEk_L5rCWIiKMi5gTfO10JREepZX4TbWwACDxcAAh4N-VVs0smbnu8j3j0E",
    "section_close": "CAACAgUAAxkBAAEk_MxrCWKV_ANua66UYJhAzBF2hHVbyQACTCUAAmU_qFfxvww3XdQgBD0E",
    "level_maintain": "CAACAgUAAxkBAAElBc1rCq1sSB23XpDD8bHbNzkIOZrVtgAC4hUAAvyUKVbTrU112slh-D0E",
    "win": "CAACAgUAAxkBAAEk_NRrCWKq3k5TRbLJI9H6YkCLZa78ZwACKCIAAu60wVVcCHmfrif4pT0E",
    "jackpot": "CAACAgUAAxkBAAEk_NprCWLVq8kDX_Q4RkkTJ5vqO2a_OwACKR0AApV9wVYU5JwSyUxJ0z0E",
    "loss": "CAACAgUAAxkBAAElBclrCqzTeGt0aU0_ekNsDCFi67zt5wACDSMAAgnu2FVZ5e88GDnklT0E",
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
cffi_session = None
history_cache: dict[str, list] = {"30S": [], "1M": []}
history_updated_at: dict[str, float] = {"30S": 0.0, "1M": 0.0}
api_status: dict[str, str] = {"30S": "Not checked", "1M": "Not checked"}
fetch_locks: dict[str, asyncio.Lock] = {}
user_locks: dict[int, asyncio.Lock] = {}

# user_id -> active/last session state
user_sessions: dict[int, dict] = {}


def get_fetch_lock(mode: str) -> asyncio.Lock:
    lock = fetch_locks.get(mode)
    if lock is None:
        lock = asyncio.Lock()
        fetch_locks[mode] = lock
    return lock


def get_user_lock(user_id: int) -> asyncio.Lock:
    lock = user_locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        user_locks[user_id] = lock
    return lock


def is_allowed_user(update: Update) -> bool:
    user = update.effective_user
    if not user:
        return False
    if RESTRICT_TO_ADMIN:
        return user.id == ADMIN_ID
    return True


def mode_title(mode: str) -> str:
    return "⚡ 𝐖𝐈𝐍𝐆𝐎 𝟑𝟎 𝐒𝐄𝐂" if mode == "30S" else "🔥 𝐖𝐈𝐍𝐆𝐎 𝟏 𝐌𝐈𝐍"


async def safe_edit(query, text: str, reply_markup=None):
    try:
        await query.edit_message_text(
            text=text,
            parse_mode="HTML",
            reply_markup=reply_markup,
        )
    except BadRequest as e:
        msg = str(e).lower()
        if "message is not modified" in msg or "message to edit not found" in msg:
            return
        logger.warning("Edit message error: %s", e)
    except (TimedOut, NetworkError):
        pass


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    err = context.error
    if isinstance(err, BadRequest) and "message is not modified" in str(err).lower():
        return
    if isinstance(err, (TimedOut, NetworkError)):
        logger.warning("Transient network issue: %s", err)
        return
    logger.error("Unhandled bot error: %s", err, exc_info=err)


# ==============================================================================
# PREDICTION ENGINE
# ==============================================================================
def get_issue(item: dict) -> str:
    for k in ("issueNumber", "issue", "period"):
        v = item.get(k)
        if v is not None:
            s = str(v).strip()
            if s.isdigit():
                return s
    return ""


def get_num(item: dict) -> int | None:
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

    if last_bs == second_last_bs:
        pred_side = last_bs
    else:
        pred_side = "SMALL" if last_bs == "BIG" else "BIG"

    if consec_losses >= 1 and len(nums) >= 6:
        recent_big = sum(1 for x in nums[:6] if x >= 5)
        dominant_side = "BIG" if recent_big >= 3 else "SMALL"
        if consec_losses >= 2:
            pred_side = dominant_side
        elif last_pred_side and pred_side == last_pred_side:
            pred_side = dominant_side

    try:
        p_tail = int(next_period[-1])
    except Exception:
        p_tail = 1
    n1 = (last_num + (p_tail if p_tail else 1)) % 10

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
# LIVE API FETCHER (HANDLES OCTET-STREAM & JSON BODIES)
# ==============================================================================
def extract_rows(data) -> list:
    if isinstance(data, list):
        return data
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


def normalize_rows(raw_rows: list) -> list[dict]:
    dedup: dict[str, dict] = {}
    for x in raw_rows:
        if not isinstance(x, dict):
            continue
        issue = get_issue(x)
        num = get_num(x)
        if issue and num is not None and issue not in dedup:
            dedup[issue] = x
    # Sort newest issue first so rows[0] is always the latest completed round
    return sorted(dedup.values(), key=lambda r: int(get_issue(r)), reverse=True)


async def fetch_mode_history(mode: str, max_age: float = 1.5) -> list:
    now = time.monotonic()
    cached = history_cache.get(mode, [])
    if cached and (now - history_updated_at.get(mode, 0.0)) <= max_age:
        return cached

    lock = get_fetch_lock(mode)
    async with lock:
        now2 = time.monotonic()
        cached2 = history_cache.get(mode, [])
        if cached2 and (now2 - history_updated_at.get(mode, 0.0)) <= max_age:
            return cached2

        if http_session is None or http_session.closed:
            api_status[mode] = "HTTP session unavailable"
            return cached2

        base_url = WINGO_URLS.get(mode, "").strip()
        if not base_url:
            api_status[mode] = "URL not configured"
            return cached2

        ts = int(datetime.now().timestamp() * 1000)
        sep = "&" if "?" in base_url else "?"
        url = f"{base_url}{sep}t={ts}"
        cffi_headers = {
            "Accept": "application/json, text/plain, */*",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "Referer": "https://draw.ar-lottery01.com/",
            "Origin": "https://draw.ar-lottery01.com",
        }
        aio_headers = {
            **cffi_headers,
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
        }
        raw_text: str | None = None

        try:
            # Prefer curl_cffi Chrome TLS impersonation without overriding User-Agent
            if cffi_session is not None:
                try:
                    cffi_resp = await cffi_session.get(
                        url,
                        headers=cffi_headers,
                        proxy=PROXY_URL,
                        timeout=8,
                    )
                    if cffi_resp.status_code == 200:
                        raw_text = cffi_resp.text
                    else:
                        api_status[mode] = f"HTTP {cffi_resp.status_code}"
                except Exception as ce:
                    logger.debug("curl_cffi fetch error for %s: %s", mode, ce)

            if raw_text is None:
                async with http_session.get(
                    url,
                    headers=aio_headers,
                    proxy=PROXY_URL,
                    timeout=aiohttp.ClientTimeout(total=8, connect=4),
                ) as resp:
                    if resp.status != 200:
                        if resp.status == 403:
                            hint = " (Cloudflare/IP block — set PROXY_URL or relay URL)"
                        else:
                            hint = ""
                        api_status[mode] = f"HTTP {resp.status}{hint}"
                        return cached2
                    raw_text = await resp.text(encoding="utf-8", errors="ignore")

            try:
                data = json.loads(raw_text)
            except Exception:
                api_status[mode] = f"Non-JSON ({len(raw_text)}B)"
                return cached2

            rows = normalize_rows(extract_rows(data))
            if not rows:
                api_status[mode] = "No draw rows in JSON"
                return cached2

            history_cache[mode] = rows
            history_updated_at[mode] = time.monotonic()
            api_status[mode] = f"LIVE OK (#{get_issue(rows[0])})"
            return rows
        except asyncio.CancelledError:
            raise
        except Exception as e:
            api_status[mode] = f"{type(e).__name__}: {e}"
            return cached2


async def background_poller():
    backoff = POLL_INTERVAL
    while True:
        try:
            prev_30 = history_updated_at["30S"]
            prev_1m = history_updated_at["1M"]
            await asyncio.gather(
                fetch_mode_history("30S", max_age=0.0),
                fetch_mode_history("1M", max_age=0.0),
            )
            if history_updated_at["30S"] > prev_30 or history_updated_at["1M"] > prev_1m:
                backoff = POLL_INTERVAL
            else:
                backoff = min(6.0, backoff * 1.4)
        except asyncio.CancelledError:
            break
        except Exception:
            backoff = min(6.0, backoff * 1.4)
        await asyncio.sleep(backoff)


# ==============================================================================
# TELEGRAM SENDER & SESSION RUNNER
# ==============================================================================
def remember_period(period_set: set[str], period_queue: deque[str], period: str):
    if period in period_set:
        return
    if len(period_queue) == period_queue.maxlen:
        evicted = period_queue.popleft()
        period_set.discard(evicted)
    period_queue.append(period)
    period_set.add(period)


async def send_sticker_safe(bot, chat_id: int, key: str, fallback: str):
    fid = STICKERS.get(key)
    if fid:
        try:
            await asyncio.wait_for(bot.send_sticker(chat_id=chat_id, sticker=fid), timeout=6)
            return
        except Exception as e:
            logger.warning("Sticker %s failed -> %s: %s", key, chat_id, e)
    try:
        await asyncio.wait_for(
            bot.send_message(chat_id=chat_id, text=fallback, parse_mode="HTML"),
            timeout=6,
        )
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
        await asyncio.wait_for(
            bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=kb),
            timeout=8,
        )
    except Exception:
        pass


async def user_prediction_loop(app: Application, user_id: int, session_token: str):
    sess = user_sessions.get(user_id)
    if not sess or sess.get("token") != session_token:
        return

    chat_id = sess["chat_id"]
    mode = sess["mode"]
    target_rounds = sess["rounds"]
    max_wait = ROUND_WAIT_LIMIT.get(mode, 120.0)
    empty_attempts = 0
    warned_feed = False

    await asyncio.sleep(0.2)

    while sess.get("active") and user_sessions.get(user_id) is sess:
        try:
            rows = await fetch_mode_history(mode, max_age=1.5 if empty_attempts == 0 else 0.0)
            if not rows:
                empty_attempts += 1
                if empty_attempts >= 3 and not warned_feed:
                    warned_feed = True
                    status_msg = api_status.get(mode, "No response")
                    logger.warning("Feed unavailable for user %s (%s): %s", user_id, mode, status_msg)
                    try:
                        await asyncio.wait_for(
                            app.bot.send_message(
                                chat_id=chat_id,
                                text=(
                                    f"⚠️ <b>𝐋𝐈𝐕𝐄 𝐅𝐄𝐄𝐃 𝐄𝐑𝐑𝐎𝐑 ({mode})</b>\n"
                                    f"<code>{status_msg}</code>\n\n"
                                    f"💡 <i>Agar Render par <b>HTTP 403</b> aa raha hai, to "
                                    f"<b>draw.ar-lottery01.com</b> cloud IP ko block kar raha hai. "
                                    f"Render Env mein <code>PROXY_URL</code> ya relay "
                                    f"<code>WINGO_30S_URL</code> / <code>WINGO_1M_URL</code> set karein.</i>"
                                ),
                                parse_mode="HTML",
                                reply_markup=build_stop_kb(),
                            ),
                            timeout=8,
                        )
                    except Exception:
                        pass
                await asyncio.sleep(2.5)
                continue

            empty_attempts = 0
            warned_feed = False
            latest_issue = get_issue(rows[0])
            if latest_issue.isdigit():
                latest_int = int(latest_issue)
                next_period = str(latest_int + 1)

                active_pred = sess.get("current_pred")
                if active_pred:
                    pred_period = active_pred["period"]
                    pred_int = int(pred_period)
                    hit = next((x for x in rows if get_issue(x) == pred_period), None)
                    num = get_num(hit) if hit else None

                    if hit and num is not None and pred_period not in sess["resolved"]:
                        remember_period(sess["resolved"], sess["resolved_q"], pred_period)

                        actual_side = "BIG" if num >= 5 else "SMALL"
                        is_jp = num == active_pred["n1"] or num == active_pred["n2"]
                        is_win = active_pred["betType"] == actual_side

                        if is_jp:
                            sess["jackpots"] += 1
                            sess["wins"] += 1
                            sess["consec_losses"] = 0
                            await send_sticker_safe(
                                app.bot, chat_id, "jackpot", "🎰 <b>𝐉𝐀𝐂𝐊𝐏𝐎𝐓 𝐖𝐈𝐍!</b>"
                            )
                        elif is_win:
                            sess["wins"] += 1
                            sess["consec_losses"] = 0
                            await send_sticker_safe(
                                app.bot, chat_id, "win", "✅ <b>𝐖𝐈𝐍!</b>"
                            )
                        else:
                            sess["losses"] += 1
                            sess["consec_losses"] += 1
                            await send_sticker_safe(
                                app.bot, chat_id, "loss", "⚠️ <b>𝐋𝐎𝐒𝐒</b>"
                            )

                        sess["last_pred_side"] = active_pred["betType"]
                        sess["current_pred"] = None
                        await asyncio.sleep(0.35)

                        if sess["sent_count"] >= target_rounds:
                            sess["active"] = False
                            await send_sticker_safe(
                                app.bot, chat_id, "section_close", "🛑 <b>𝐒𝐄𝐒𝐒𝐈𝐎𝐍 𝐂𝐋𝐎𝐒𝐄𝐃</b>"
                            )
                            await send_final_summary(app.bot, chat_id, sess, "𝐂𝐎𝐌𝐏𝐋𝐄𝐓𝐄𝐃")
                            return
                    else:
                        # Guard against missed draws or midnight day rollover freezing the session
                        elapsed = time.monotonic() - active_pred.get("created_at", 0.0)
                        passed_without_hit = latest_int > pred_int
                        timed_out = elapsed > max_wait
                        if passed_without_hit or timed_out:
                            logger.info(
                                "Expiring unresolved period %s for user %s (latest=%s, elapsed=%.1fs)",
                                pred_period,
                                user_id,
                                latest_issue,
                                elapsed,
                            )
                            remember_period(sess["resolved"], sess["resolved_q"], pred_period)
                            sess["current_pred"] = None
                            sess["sent_count"] = max(0, sess["sent_count"] - 1)
                            try:
                                await asyncio.wait_for(
                                    app.bot.send_message(
                                        chat_id=chat_id,
                                        text=(
                                            f"⏭ <b>𝐏𝐄𝐑𝐈𝐎𝐃</b> <code>{pred_period}</code> "
                                            f"<b>𝐒𝐊𝐈𝐏𝐏𝐄𝐃 / 𝐑𝐎𝐋𝐋𝐎𝐕𝐄𝐑</b> — <i>𝐒𝐲𝐧𝐜𝐢𝐧𝐠 𝐧𝐞𝐱𝐭 𝐥𝐢𝐯𝐞 𝐫𝐨𝐮𝐧𝐝...</i>"
                                        ),
                                        parse_mode="HTML",
                                    ),
                                    timeout=6,
                                )
                            except Exception:
                                pass

                if (
                    sess.get("active")
                    and user_sessions.get(user_id) is sess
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
                    pred["created_at"] = time.monotonic()
                    round_idx = sess["sent_count"] + 1
                    ok = await send_prediction_card(
                        app.bot, chat_id, mode, pred, round_idx, target_rounds
                    )
                    if ok:
                        sess["current_pred"] = pred
                        remember_period(sess["posted"], sess["posted_q"], next_period)
                        sess["sent_count"] += 1

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.warning("Loop error for user %s: %s", user_id, e)

        await asyncio.sleep(1.2)


async def _stop_user_session_unlocked(app: Application, user_id: int, send_summary: bool = True):
    sess = user_sessions.get(user_id)
    if not sess:
        return
    was_active = sess.get("active", False)
    sess["active"] = False
    sess["current_pred"] = None

    task = sess.get("task")
    if task and not task.done() and task is not asyncio.current_task():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        sess["task"] = None

    if was_active and send_summary:
        chat_id = sess["chat_id"]
        await send_sticker_safe(app.bot, chat_id, "section_close", "🛑 <b>𝐒𝐄𝐒𝐒𝐈𝐎𝐍 𝐒𝐓𝐎𝐏𝐏𝐄𝐃</b>")
        await send_final_summary(app.bot, chat_id, sess, "𝐒𝐓𝐎𝐏𝐏𝐄𝐃")


async def stop_user_session(app: Application, user_id: int, send_summary: bool = True):
    async with get_user_lock(user_id):
        await _stop_user_session_unlocked(app, user_id, send_summary=send_summary)


async def launch_user_session(app: Application, user_id: int, chat_id: int, mode: str, rounds: int):
    async with get_user_lock(user_id):
        await _stop_user_session_unlocked(app, user_id, send_summary=False)

        token = uuid.uuid4().hex
        sess = {
            "token": token,
            "user_id": user_id,
            "chat_id": chat_id,
            "mode": mode,
            "rounds": rounds,
            "active": True,
            "sent_count": 0,
            "wins": 0,
            "losses": 0,
            "jackpots": 0,
            "consec_losses": 0,
            "last_pred_side": None,
            "current_pred": None,
            "posted": set(),
            "posted_q": deque(maxlen=400),
            "resolved": set(),
            "resolved_q": deque(maxlen=400),
            "task": None,
        }
        user_sessions[user_id] = sess

        await send_intro_stickers(app.bot, chat_id)
        if sess.get("active") and user_sessions.get(user_id) is sess:
            sess["task"] = asyncio.create_task(user_prediction_loop(app, user_id, token))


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
    return (
        f"┏━━━━━━━━━━━━━━━━━━━━━━━━┓\n"
        f"┃  <b>{BOT_NAME}</b>\n"
        f"┗━━━━━━━━━━━━━━━━━━━━━━━━┛\n\n"
        f"{active_line}\n"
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
    active_count = sum(1 for s in user_sessions.values() if s.get("active"))
    return web.json_response(
        {
            "status": "ok",
            "bot": "YT X PREDICT BOT",
            "active_sessions": active_count,
            "feed_30s": api_status["30S"],
            "feed_1m": api_status["1M"],
        }
    )


def polling_error_callback(exc: Exception):
    if isinstance(exc, Conflict):
        logger.error(
            "Telegram polling Conflict: another bot instance is using this BOT_TOKEN!"
        )
    elif isinstance(exc, (TimedOut, NetworkError)):
        logger.warning("Telegram polling transient network error: %s", exc)
    else:
        logger.error("Telegram polling error: %s", exc)


async def start_polling_with_retry(app: Application, stop_event: asyncio.Event):
    delay = 2.0
    while not stop_event.is_set():
        try:
            await app.bot.delete_webhook(drop_pending_updates=True)
            await app.updater.start_polling(
                poll_interval=0.4,
                timeout=10,
                allowed_updates=Update.ALL_TYPES,
                drop_pending_updates=True,
                error_callback=polling_error_callback,
            )
            logger.info("Telegram polling started successfully.")
            return
        except InvalidToken:
            logger.critical("BOT_TOKEN is invalid! Check your BOT_TOKEN environment variable.")
            stop_event.set()
            return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("Polling startup failed (%s). Retrying in %.1fs...", e, delay)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            delay = min(30.0, delay * 1.5)


async def run_all():
    global http_session, cffi_session

    fetch_locks.clear()
    user_locks.clear()
    for mode in WINGO_URLS:
        fetch_locks[mode] = asyncio.Lock()

    connector = aiohttp.TCPConnector(limit=20, ttl_dns_cache=300, family=socket.AF_INET)
    http_session = aiohttp.ClientSession(connector=connector)
    if CffiAsyncSession is not None:
        cffi_session = CffiAsyncSession(impersonate="chrome")
        logger.info("Using curl_cffi Chrome TLS impersonation for WinGo API.")

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)
        .connect_timeout(8.0)
        .read_timeout(12.0)
        .write_timeout(12.0)
        .get_updates_connect_timeout(8.0)
        .get_updates_read_timeout(15.0)
        .build()
    )
    app.add_handler(CommandHandler("start", cmd_start))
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

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    poller_task = asyncio.create_task(background_poller())

    await app.initialize()
    await app.start()
    await start_polling_with_retry(app, stop_event)

    try:
        await stop_event.wait()
    finally:
        poller_task.cancel()
        await asyncio.gather(poller_task, return_exceptions=True)

        for uid in list(user_sessions.keys()):
            await stop_user_session(app, uid, send_summary=False)

        if app.updater and app.updater.running:
            await app.updater.stop()
        if app.running:
            await app.stop()
        await app.shutdown()
        await runner.cleanup()
        if cffi_session is not None:
            await cffi_session.close()
        if http_session and not http_session.closed:
            await http_session.close()


if __name__ == "__main__":
    try:
        asyncio.run(run_all())
    except KeyboardInterrupt:
        pass
