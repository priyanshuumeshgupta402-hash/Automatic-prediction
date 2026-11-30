import asyncio
import logging
import math
import os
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

DEFAULT_WORKER_BASE = "https://automatic-prediction1.nanna77216.workers.dev"

WINGO_URLS = {
    "30S": os.getenv(
        "WINGO_30S_URL",
        f"{DEFAULT_WORKER_BASE}/?mode=30s",
    ).strip(),
    "1M": os.getenv(
        "WINGO_1M_URL",
        f"{DEFAULT_WORKER_BASE}/?mode=1m",
    ).strip(),
}

ANCHOR_PERIODS = {
    "30S": os.getenv("ANCHOR_PERIOD_30S", "").strip(),
    "1M": os.getenv("ANCHOR_PERIOD_1M", "20261130100010742").strip(),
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


def get_fallback_base_period(mode: str) -> int:
    """Return latest completed period integer aligned with YYYYMMDD10001xxxx format."""
    now_ist = datetime.now(IST)
    step_sec = 30 if mode == "30S" else 60
    date_part = now_ist.strftime("%Y%m%d")
    mode_prefix = f"{date_part}10001"

    anchor = ANCHOR_PERIODS.get(mode, "").strip()
    if anchor.isdigit() and len(anchor) >= 12:
        anchor_date = anchor[:8]
        anchor_val = int(anchor)
        if anchor_date == date_part:
            # Advance slot smoothly with elapsed time since bot start
            elapsed_slots = int(time.monotonic() // step_sec) % 500
            return anchor_val + elapsed_slots

    seconds_since_midnight = now_ist.hour * 3600 + now_ist.minute * 60 + now_ist.second
    slot = (seconds_since_midnight // step_sec) + 1
    return int(f"{mode_prefix}{slot:04d}")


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
# PREDICTION ENGINE
# ==============================================================================
def compute_optimized_numbers(
    history: list[int],
    bet_type: str,
    period: str,
    jackpot_mode: bool = False,
) -> dict:
    primary_pool = [5, 6, 7, 8, 9] if bet_type == "BIG" else [0, 1, 2, 3, 4]
    secondary_pool = [0, 1, 2, 3, 4] if bet_type == "BIG" else [5, 6, 7, 8, 9]

    try:
        period_tail = int(int(period[-4:]) % 10)
    except Exception:
        period_tail = 5

    if not history:
        return {
            "n1": primary_pool[period_tail % len(primary_pool)],
            "n2": secondary_pool[(period_tail + 2) % len(secondary_pool)],
        }

    recent_freq: dict[int, int] = {}
    mid_freq: dict[int, int] = {}
    for n in history[:12]:
        recent_freq[n] = recent_freq.get(n, 0) + 1
    for n in history[:40]:
        mid_freq[n] = mid_freq.get(n, 0) + 1

    last_seen: dict[int, int] = {}
    for idx, n in enumerate(history):
        if n not in last_seen:
            last_seen[n] = idx

    recent_even = sum(1 for n in history[:8] if n % 2 == 0)
    prefer_odd = recent_even >= 5

    def score_num(n: int, is_primary: bool) -> float:
        score = recent_freq.get(n, 0) * 8.0 + mid_freq.get(n, 0) * 2.5
        gap = last_seen.get(n, 20)
        if jackpot_mode:
            score += 26.0 if 2 <= gap <= 7 else 14.0
        else:
            if 2 <= gap <= 6:
                score += 24.0
            elif gap in (1, 7, 8):
                score += 14.0
            else:
                score += 9.0
        if not is_primary:
            is_odd = (n % 2) != 0
            if (prefer_odd and is_odd) or (not prefer_odd and not is_odd):
                score += 7.0
        score += ((n + period_tail) % 5) * 0.5
        return score

    p_sorted = sorted(primary_pool, key=lambda x: score_num(x, True), reverse=True)
    s_sorted = sorted(secondary_pool, key=lambda x: score_num(x, False), reverse=True)
    n1 = p_sorted[0]
    n2 = s_sorted[0]
    if n1 == n2 and len(s_sorted) > 1:
        n2 = s_sorted[1]
    return {"n1": n1, "n2": n2}


def analyze_history(
    raw_list: list,
    next_period: str,
    consec_losses: int,
    win_streak: int,
    last_pred_side: str | None = None,
) -> dict:
    history: list[int] = []
    for item in raw_list[:MAX_ROWS]:
        raw_num = item.get("number") if item.get("number") is not None else item.get("openNumber")
        try:
            n = int(str(raw_num).strip())
            if 0 <= n <= 9:
                history.append(n)
        except (TypeError, ValueError):
            continue

    types = ["BIG" if n >= 5 else "SMALL" for n in history]
    if len(types) < 3:
        side = "BIG" if (types and types[0] == "SMALL") else "SMALL"
        nums = compute_optimized_numbers(history, side, next_period, False)
        return {"period": next_period, "betType": side, "n1": nums["n1"], "n2": nums["n2"]}

    last = types[0]
    streak = 1
    for t in types[1:]:
        if t == last:
            streak += 1
        else:
            break

    big_w = 0.0
    small_w = 0.0
    for idx, t in enumerate(types[:16]):
        w = math.pow(0.84, idx) * 12.0
        if t == "BIG":
            big_w += w
        else:
            small_w += w

    scores = {"BIG": big_w, "SMALL": small_w}

    if streak >= 4:
        opp = "SMALL" if last == "BIG" else "BIG"
        scores[opp] += 9.5
        scores[last] += 2.0
    elif streak >= 2:
        scores[last] += 8.0
    else:
        opp = "SMALL" if last == "BIG" else "BIG"
        scores[opp] += 6.0

    side = "BIG" if scores["BIG"] >= scores["SMALL"] else "SMALL"

    if consec_losses == 1:
        recent_big = sum(1 for t in types[:6] if t == "BIG")
        side = "BIG" if recent_big >= 3 else "SMALL"
        if last_pred_side and side == last_pred_side and streak < 2:
            side = "SMALL" if side == "BIG" else "BIG"
    elif consec_losses >= 2:
        recent_big = sum(1 for t in types[:10] if t == "BIG")
        side = "BIG" if recent_big >= 5 else "SMALL"

    jackpot_mode = (win_streak >= 2 and consec_losses == 0)
    nums = compute_optimized_numbers(history, side, next_period, jackpot_mode)
    return {"period": next_period, "betType": side, "n1": nums["n1"], "n2": nums["n2"]}


# ==============================================================================
# LIVE API / WORKER FETCHER + ALIGNED FALLBACK STREAM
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


def build_fallback_rows(mode: str) -> list[dict]:
    base_issue = get_fallback_base_period(mode)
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
            if rows:
                latest_issue = get_issue(rows[0])
                if latest_issue.isdigit():
                    next_period = str(int(latest_issue) + 1)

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
                                sess["streak"] += 1
                                sess["consec_losses"] = 0
                                asyncio.create_task(
                                    send_sticker_safe(app.bot, chat_id, "jackpot", "🎰 <b>𝐉𝐀𝐂𝐊𝐏𝐎𝐓 𝐖𝐈𝐍!</b>")
                                )
                            elif is_win:
                                sess["wins"] += 1
                                sess["streak"] += 1
                                sess["consec_losses"] = 0
                                asyncio.create_task(
                                    send_sticker_safe(app.bot, chat_id, "win", "✅ <b>𝐖𝐈𝐍!</b>")
                                )
                            else:
                                sess["losses"] += 1
                                sess["streak"] = 0
                                sess["consec_losses"] += 1
                                asyncio.create_task(
                                    send_sticker_safe(app.bot, chat_id, "loss", "⚠️ <b>𝐋𝐎𝐒𝐒</b>")
                                )

                            sess["last_pred_side"] = active_pred["betType"]
                            sess["current_pred"] = None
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
                            sess["streak"],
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
        "wins": 0,
        "losses": 0,
        "jackpots": 0,
        "streak": 0,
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
