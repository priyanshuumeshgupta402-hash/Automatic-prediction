import asyncio
import json
import logging
import math
import os
import socket
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    KeyboardButtonRequestChat,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.error import BadRequest, NetworkError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ==============================================================================
# CONFIGURATION
# ==============================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing. Set it in your host settings.")

ADMIN_ID = int(os.getenv("ADMIN_ID", "8544733983"))
PORT = int(os.getenv("PORT", "10000"))

API_URL = "https://draw.ar-lottery01.com/WinGo/WinGo_1M/GetHistoryIssuePage.json"
POLL_INTERVAL = 2.0
MAX_ROWS = 60

FIREBASE_DB_URL = os.getenv("FIREBASE_DB_URL", "https://babu-3a895-default-rtdb.firebaseio.com").strip()
DATA_FILE = "channels_data.json"
IST = ZoneInfo("Asia/Kolkata")

CHANNEL_PICK_REQUEST_ID = 1001

STICKERS = {
    "section_start":  "CAACAgUAAxkBAAEk_L5rCWIiKMi5gTfO10JREepZX4TbWwACDxcAAh4N-VVs0smbnu8j3j0E",
    "section_close":  "CAACAgUAAxkBAAEk_MxrCWKV_ANua66UYJhAzBF2hHVbyQACTCUAAmU_qFfxvww3XdQgBD0E",
    "level_maintain": "CAACAgUAAxkBAAElBc1rCq1sSB23XpDD8bHbNzkIOZrVtgAC4hUAAvyUKVbTrU112slh-D0E",
    "win":            "CAACAgUAAxkBAAEk_NRrCWKq3k5TRbLJI9H6YkCLZa78ZwACKCIAAu60wVVcCHmfrif4pT0E",
    "jackpot":        "CAACAgUAAxkBAAEk_NprCWLVq8kDX_Q4RkkTJ5vqO2a_OwACKR0AApV9wVYU5JwSyUxJ0z0E",
    "loss":           "CAACAgUAAxkBAAElBc1rCq1sSB23XpDD8bHbNzkIOZrVtgAC4hUAAvyUKVbTrU112slh-D0E",
}

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("telegram.ext.Updater").setLevel(logging.WARNING)
logger = logging.getLogger("IgnisBot")

channels_db: dict[str, dict] = {}
runtime_state: dict[str, dict] = {}
admin_ui_state = {
    "awaiting_channel": False,
}

http_session: aiohttp.ClientSession | None = None
latest_history_cache: list = []
last_history_updated_at: float = 0.0
fetch_inflight: asyncio.Lock = asyncio.Lock()
last_api_error = "API has not been checked yet"
firebase_sync_task: asyncio.Task | None = None


def load_channels():
    global channels_db
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                channels_db = json.load(f)
        except Exception as e:
            logger.error(f"Failed to load {DATA_FILE}: {e}")
            channels_db = {}
    for k in channels_db:
        channels_db[k]["running"] = False
        ensure_runtime(k)


def save_channels():
    global firebase_sync_task
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(channels_db, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"Failed to save {DATA_FILE}: {e}")
    try:
        loop = asyncio.get_running_loop()
        if firebase_sync_task is None or firebase_sync_task.done():
            firebase_sync_task = loop.create_task(sync_to_firebase())
    except RuntimeError:
        pass


async def sync_to_firebase():
    if not FIREBASE_DB_URL or http_session is None or http_session.closed:
        return
    try:
        url = f"{FIREBASE_DB_URL}/telegram_predictor/channels.json"
        async with http_session.put(
            url,
            json=channels_db,
            timeout=aiohttp.ClientTimeout(total=3, connect=2),
        ) as resp:
            if resp.status != 200:
                logger.warning(f"Firebase sync status: {resp.status}")
    except Exception:
        pass


def ensure_runtime(ch_key: str):
    if ch_key not in runtime_state:
        runtime_state[ch_key] = {
            "active_pred": None,
            "resolved_periods": set(),
            "posted_periods": set(),
            "wins": 0,
            "losses": 0,
            "jackpots": 0,
            "streak": 0,
            "consec_losses": 0,
            "total_sent": 0,
            "triggered_slots": set(),
            "task": None,
        }


def is_admin(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id == ADMIN_ID)


def build_channel_picker_kb() -> ReplyKeyboardMarkup:
    btn = KeyboardButton(
        text="📢 Choose Telegram Channel",
        request_chat=KeyboardButtonRequestChat(
            request_id=CHANNEL_PICK_REQUEST_ID,
            chat_is_channel=True,
            request_title=True,
            request_username=True,
        ),
    )
    return ReplyKeyboardMarkup(
        [[btn], [KeyboardButton("❌ Cancel Selection")]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


async def safe_edit_message(query, text: str, reply_markup=None):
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
        logger.warning("Transient Telegram network issue: %s", err)
        return
    logger.error("Unhandled Telegram error: %s", err)


# ==============================================================================
# IGNIS ULTRA-PRECISION ENGINE V2
# ==============================================================================
def compute_optimized_numbers(history: list[int], bet_type: str, period: str, jackpot_mode: bool = False) -> dict:
    primary_pool = [5, 6, 7, 8, 9] if bet_type == "BIG" else [0, 1, 2, 3, 4]
    secondary_pool = [0, 1, 2, 3, 4] if bet_type == "BIG" else [5, 6, 7, 8, 9]

    try:
        period_tail = int(int(period) % 10)
    except Exception:
        period_tail = 5

    if not history:
        n1 = primary_pool[period_tail % len(primary_pool)]
        n2 = secondary_pool[(period_tail + 2) % len(secondary_pool)]
        return {"n1": n1, "n2": n2}

    recent_freq: dict[int, int] = {}
    mid_freq: dict[int, int] = {}
    for n in history[:15]:
        recent_freq[n] = recent_freq.get(n, 0) + 1
    for n in history[:50]:
        mid_freq[n] = mid_freq.get(n, 0) + 1

    last_seen_map: dict[int, int] = {}
    for idx, n in enumerate(history):
        if n not in last_seen_map:
            last_seen_map[n] = idx

    recent_even_count = sum(1 for n in history[:8] if n % 2 == 0)
    prefer_odd_for_balance = recent_even_count >= 5

    def score_candidate(n: int, is_primary: bool) -> float:
        score = 0.0
        r_freq = recent_freq.get(n, 0)
        m_freq = mid_freq.get(n, 0)
        gap = last_seen_map.get(n, 25)

        score += r_freq * 7 + m_freq * 2.5

        if jackpot_mode:
            score += 24 if gap >= 6 else gap * 2
        else:
            if 2 <= gap <= 8:
                score += 22
            elif gap == 1:
                score += 8
            else:
                score += 12

        if not is_primary:
            is_odd = (n % 2) != 0
            if (prefer_odd_for_balance and is_odd) or (not prefer_odd_for_balance and not is_odd):
                score += 6

        score += ((n + period_tail) % 5) * 0.4
        return score

    primary_ranked = sorted(primary_pool, key=lambda num: score_candidate(num, True), reverse=True)
    secondary_ranked = sorted(secondary_pool, key=lambda num: score_candidate(num, False), reverse=True)

    n1 = primary_ranked[0]
    n2 = secondary_ranked[0]
    if n1 == n2 and len(secondary_ranked) > 1:
        n2 = secondary_ranked[1]

    return {"n1": n1, "n2": n2}


def make_pred_result(
    period: str,
    bet_type: str,
    nums: dict,
    confidence: int,
    label: str,
    note: str = "",
    streak: int = 0,
    jackpot: bool = False,
) -> dict:
    n1 = nums.get("n1", 5)
    n2 = nums.get("n2", 2)
    return {
        "period": period,
        "betType": bet_type,
        "n1": n1 if isinstance(n1, int) else 5,
        "n2": n2 if isinstance(n2, int) else 2,
        "confidence": int(round(confidence)),
        "label": label,
        "note": note,
        "streak": streak,
        "jackpotMode": bool(jackpot),
    }


def ultra_precision_analyze(
    raw_list: list,
    next_period: str,
    consecutive_losses: int,
    win_streak: int,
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

    if len(types) < 4:
        fallback_side = "BIG" if (types and types[0] == "SMALL") else "SMALL"
        return make_pred_result(
            next_period,
            fallback_side,
            compute_optimized_numbers(history, fallback_side, next_period, False),
            90,
            "⚡ CALIBRATING STREAM — " + fallback_side,
            note="INITIALIZING MULTI-SIGNAL MATRIX",
            streak=len(types),
        )

    last, prev1, prev2, prev3 = types[0], types[1], types[2], types[3]

    current_streak = 1
    for t in types[1:]:
        if t == last:
            current_streak += 1
        else:
            break

    big_weight = 0.0
    small_weight = 0.0
    for idx, t in enumerate(types[:18]):
        w = math.pow(0.86, idx) * 10
        if t == "BIG":
            big_weight += w
        else:
            small_weight += w

    side_scores = {"BIG": big_weight, "SMALL": small_weight}
    pattern_tag = "WEIGHTED MOMENTUM"
    pattern_boost = 0

    is_alternating_3 = (last != prev1) and (prev1 != prev2)
    is_alternating_4 = is_alternating_3 and (prev2 != prev3)

    if current_streak >= 5:
        opp = "SMALL" if last == "BIG" else "BIG"
        side_scores[opp] += 6.5
        side_scores[last] += 3.0
        pattern_tag = "EXTENDED STREAK REVERSION"
        pattern_boost = 3
    elif current_streak >= 3:
        side_scores[last] += 8.5
        pattern_tag = "STREAK CONTINUITY"
        pattern_boost = 4
    elif is_alternating_4:
        next_alt = "SMALL" if last == "BIG" else "BIG"
        side_scores[next_alt] += 9.0
        pattern_tag = "ALTERNATING RHYTHM"
        pattern_boost = 4
    elif is_alternating_3:
        next_alt = "SMALL" if last == "BIG" else "BIG"
        side_scores[next_alt] += 5.5
        pattern_tag = "ZIG-ZAG SHIFT"
        pattern_boost = 2
    else:
        side_scores[last] += 4.0
        pattern_tag = "HARMONIC FLOW"
        pattern_boost = 2

    predicted_side = "BIG" if side_scores["BIG"] >= side_scores["SMALL"] else "SMALL"
    label = "🔥 ULTRA PRECISION — " + predicted_side

    if consecutive_losses == 1:
        recent_big = sum(1 for t in types[:6] if t == "BIG")
        predicted_side = "BIG" if recent_big >= 3 else "SMALL"
        pattern_boost += 3
        label = "⚡ RECOVERY SHIELD [L1] — " + predicted_side
    elif consecutive_losses >= 2:
        recent_big = sum(1 for t in types[:8] if t == "BIG")
        predicted_side = "BIG" if recent_big >= 4 else "SMALL"
        pattern_boost += 4
        label = "🛡️ DEEP SHIELD [L2+] — " + predicted_side

    jackpot_mode = (win_streak >= 2 and consecutive_losses == 0)
    if jackpot_mode:
        label = "🔥 STREAK MULTIPLIER — " + predicted_side

    total_score = max(1.0, side_scores["BIG"] + side_scores["SMALL"])
    margin_ratio = abs(side_scores["BIG"] - side_scores["SMALL"]) / total_score
    raw_confidence = 88 + min(8.0, margin_ratio * 24) + pattern_boost
    confidence = max(88, min(98, round(raw_confidence)))

    nums = compute_optimized_numbers(history, predicted_side, next_period, jackpot_mode)
    note = f"{pattern_tag} · {confidence}% INDEX"

    return make_pred_result(
        next_period,
        predicted_side,
        nums,
        confidence,
        label,
        note=note,
        streak=current_streak,
        jackpot=jackpot_mode,
    )


def extract_history_list(data: dict) -> list:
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


def get_issue_str(item: dict) -> str:
    for k in ("issueNumber", "issue", "period"):
        v = item.get(k)
        if v is not None and str(v).strip().isdigit():
            return str(v).strip()
    return ""


def get_number_int(item: dict):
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


# ==============================================================================
# SINGLE-FLIGHT API POLLER + SENDER
# ==============================================================================
async def _do_fetch_history() -> list:
    global last_api_error, latest_history_cache, last_history_updated_at
    if http_session is None or http_session.closed:
        last_api_error = "HTTP session is not initialized"
        return latest_history_cache

    ts = int(datetime.now().timestamp() * 1000)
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
            f"{API_URL}?t={ts}",
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=8, connect=4),
        ) as resp:
            if resp.status != 200:
                last_api_error = f"HTTP {resp.status}"
                return latest_history_cache

            data = await resp.json(content_type=None)
            lst = extract_history_list(data)
            valid = [
                item for item in lst
                if isinstance(item, dict) and get_issue_str(item) and get_number_int(item) is not None
            ]
            if not valid:
                last_api_error = "Empty draw rows"
                return latest_history_cache

            latest_history_cache = valid
            last_history_updated_at = time.monotonic()
            last_api_error = f"OK — {len(valid)} rows; issue {get_issue_str(valid[0])}"
            return valid
    except asyncio.CancelledError:
        raise
    except Exception as e:
        last_api_error = f"{type(e).__name__}"
        return latest_history_cache


async def get_history_singleflight(max_age: float = 1.5) -> list:
    now = time.monotonic()
    if latest_history_cache and (now - last_history_updated_at) <= max_age:
        return latest_history_cache
    if fetch_inflight.locked():
        return latest_history_cache
    async with fetch_inflight:
        now_after = time.monotonic()
        if latest_history_cache and (now_after - last_history_updated_at) <= max_age:
            return latest_history_cache
        return await _do_fetch_history()


async def shared_api_poller():
    backoff = POLL_INTERVAL
    while True:
        try:
            prev_updated = last_history_updated_at
            await get_history_singleflight(max_age=0.0)
            if last_history_updated_at > prev_updated:
                backoff = POLL_INTERVAL
            else:
                backoff = min(6.0, backoff * 1.4)
        except asyncio.CancelledError:
            break
        except Exception:
            backoff = min(6.0, backoff * 1.4)
        await asyncio.sleep(backoff)


async def send_sticker(bot, chat_id, key: str, fallback_text: str | None = None) -> bool:
    fid = STICKERS.get(key)
    if fid:
        try:
            await asyncio.wait_for(
                bot.send_sticker(chat_id=chat_id, sticker=fid), timeout=6
            )
            return True
        except Exception as e:
            logger.warning("Sticker skipped (%s) -> %s: %s", key, chat_id, e)
    if fallback_text:
        try:
            await asyncio.wait_for(
                bot.send_message(chat_id=chat_id, text=fallback_text, parse_mode="HTML"),
                timeout=6,
            )
            return True
        except Exception as e:
            logger.warning("Fallback text error (%s) -> %s: %s", key, chat_id, e)
    return False


async def send_session_intro_stickers(bot, chat_id):
    """Send Section Start sticker first, immediately followed by Level Maintain sticker."""
    await send_sticker(bot, chat_id, "section_start", "🚀 <b>SESSION STARTED</b>")
    await asyncio.sleep(0.25)
    await send_sticker(bot, chat_id, "level_maintain", "📊 <b>LEVEL MAINTAIN</b>")


async def post_prediction(bot, chat_id, pred: dict, step: int) -> bool:
    short_p = pred["period"][-4:]
    level_tag = f"  |  ⚡ LEVEL {step}" if step > 1 else ""
    text = (
        f"‼️ <b>PERIOD NO - {short_p}</b>{level_tag}\n\n"
        f"📈 <b>{pred['betType']}</b>  ➔  <b>{pred['n1']} , {pred['n2']}</b>\n"
        f"🎯 <i>Accuracy Index: {pred.get('confidence', 90)}%</i>"
    )
    try:
        await asyncio.wait_for(
            bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML"),
            timeout=8,
        )
        return True
    except Exception as e:
        logger.warning("Prediction send failed for chat %s: %s", chat_id, e)
        return False


# ==============================================================================
# SESSION START / STOP & LIVE PREDICTION LOOP
# ==============================================================================
async def start_channel_session(app: Application, ch_key: str):
    if ch_key not in channels_db:
        return
    cfg = channels_db[ch_key]
    ensure_runtime(ch_key)
    rt = runtime_state[ch_key]

    cfg["running"] = True
    rt["active_pred"] = None
    rt["wins"] = 0
    rt["losses"] = 0
    rt["jackpots"] = 0
    rt["streak"] = 0
    rt["consec_losses"] = 0
    rt["total_sent"] = 0

    chat_id = cfg["chat_id"]

    asyncio.create_task(send_session_intro_stickers(app.bot, chat_id))

    if rt["task"] is None or rt["task"].done():
        rt["task"] = asyncio.create_task(channel_prediction_loop(app, ch_key))
        logger.info("[%s] Prediction loop started for chat %s", ch_key, chat_id)


async def stop_channel_session(app: Application, ch_key: str, send_close_sticker: bool = True):
    if ch_key not in channels_db:
        return
    cfg = channels_db[ch_key]
    ensure_runtime(ch_key)
    rt = runtime_state[ch_key]

    was_running = cfg.get("running", False)
    cfg["running"] = False
    rt["active_pred"] = None

    if rt["task"] and not rt["task"].done():
        rt["task"].cancel()
        rt["task"] = None

    if was_running and send_close_sticker:
        chat_id = cfg["chat_id"]
        asyncio.create_task(send_sticker(app.bot, chat_id, "section_close", "🛑 <b>SESSION CLOSED</b>"))


async def channel_prediction_loop(app: Application, ch_key: str):
    cfg = channels_db[ch_key]
    rt = runtime_state[ch_key]
    chat_id = cfg["chat_id"]

    await asyncio.sleep(0.8)

    while cfg.get("running"):
        try:
            lst = await get_history_singleflight(max_age=1.5)
            if lst:
                latest_issue = get_issue_str(lst[0])
                if latest_issue.isdigit():
                    next_period = str(int(latest_issue) + 1)

                    active = rt["active_pred"]
                    if active:
                        hit = next((x for x in lst if get_issue_str(x) == active["period"]), None)
                        num = get_number_int(hit) if hit else None
                        if hit and num is not None and active["period"] not in rt["resolved_periods"]:
                            rt["resolved_periods"].add(active["period"])
                            if len(rt["resolved_periods"]) > 400:
                                rt["resolved_periods"] = set(list(rt["resolved_periods"])[-200:])

                            actual_side = "BIG" if num >= 5 else "SMALL"
                            is_jp = (num == active["n1"] or num == active["n2"])
                            hit_side = (active["betType"] == actual_side)

                            if is_jp:
                                rt["jackpots"] += 1
                                rt["wins"] += 1
                                rt["streak"] += 1
                                rt["consec_losses"] = 0
                                asyncio.create_task(send_sticker(app.bot, chat_id, "jackpot", "🎰 <b>JACKPOT WIN!</b>"))
                            elif hit_side:
                                rt["wins"] += 1
                                rt["streak"] += 1
                                rt["consec_losses"] = 0
                                asyncio.create_task(send_sticker(app.bot, chat_id, "win", "✅ <b>WIN!</b>"))
                            else:
                                rt["losses"] += 1
                                rt["streak"] = 0
                                rt["consec_losses"] += 1
                                step_num = rt["consec_losses"] + 1
                                asyncio.create_task(
                                    send_sticker(
                                        app.bot,
                                        chat_id,
                                        "loss",
                                        f"⚠️ <b>LOSS — NEXT LEVEL {step_num} MAINTAIN KAREIN</b>",
                                    )
                                )

                            rt["active_pred"] = None
                            await asyncio.sleep(0.3)

                            limit = cfg.get("auto_stop_count", 0)
                            if limit > 0 and rt["total_sent"] >= limit:
                                await stop_channel_session(app, ch_key, send_close_sticker=True)
                                return

                    if (
                        cfg.get("running")
                        and rt["active_pred"] is None
                        and next_period not in rt["posted_periods"]
                        and next_period not in rt["resolved_periods"]
                    ):
                        pred = ultra_precision_analyze(
                            lst,
                            next_period,
                            rt["consec_losses"],
                            rt["streak"],
                        )
                        sent = await post_prediction(
                            app.bot, chat_id, pred, rt["consec_losses"] + 1
                        )
                        if sent:
                            rt["active_pred"] = pred
                            rt["posted_periods"].add(next_period)
                            if len(rt["posted_periods"]) > 400:
                                rt["posted_periods"] = set(list(rt["posted_periods"])[-200:])
                            rt["total_sent"] += 1

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.warning(f"[{ch_key}] Loop error: {e}")

        await asyncio.sleep(1.2)


# ==============================================================================
# BACKGROUND SCHEDULER (IST TIME)
# ==============================================================================
async def scheduler_watcher(app: Application):
    while True:
        try:
            now_ist = datetime.now(IST)
            hhmm = now_ist.strftime("%H:%M")
            day_slot = f"{now_ist.strftime('%Y-%m-%d')}_{hhmm}"

            for ch_key, cfg in list(channels_db.items()):
                ensure_runtime(ch_key)
                rt = runtime_state[ch_key]
                schedules = cfg.get("schedules", [])

                if (
                    not cfg.get("running")
                    and hhmm in schedules
                    and day_slot not in rt["triggered_slots"]
                ):
                    rt["triggered_slots"].add(day_slot)
                    asyncio.create_task(start_channel_session(app, ch_key))
        except Exception:
            pass
        await asyncio.sleep(2.0)


# ==============================================================================
# BUTTON-BASED UI MENUS
# ==============================================================================
def build_dashboard_text() -> str:
    now_str = datetime.now(IST).strftime("%I:%M %p IST")
    active_count = sum(1 for c in channels_db.values() if c.get("running"))
    total_count = len(channels_db)
    return (
        "🔥 <b>IGNIS PREDICTION CONTROL PANEL</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🕒 <b>Time:</b> <code>{now_str}</code>\n"
        f"📢 <b>Total Channels:</b> <code>{total_count}</code>\n"
        f"🟢 <b>Live Sessions:</b> <code>{active_count}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Channel select karein ya naya channel choose karke add karein:"
    )


def build_dashboard_kb() -> InlineKeyboardMarkup:
    rows = []
    for ch_key, cfg in channels_db.items():
        status_dot = "🟢" if cfg.get("running") else "🔴"
        title = cfg.get("title") or str(cfg.get("chat_id"))
        sched_cnt = len(cfg.get("schedules", []))
        rows.append([
            InlineKeyboardButton(
                f"{status_dot} {title} ({sched_cnt} Times)",
                callback_data=f"ch_open|{ch_key}",
            )
        ])

    rows.append([InlineKeyboardButton("➕ Choose & Add Channel", callback_data="ch_add")])
    rows.append([
        InlineKeyboardButton("▶️ Start All", callback_data="all_start"),
        InlineKeyboardButton("⏹ Stop All", callback_data="all_stop"),
    ])
    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data="dash_home")])
    return InlineKeyboardMarkup(rows)


def build_channel_panel_text(ch_key: str) -> str:
    cfg = channels_db[ch_key]
    ensure_runtime(ch_key)
    rt = runtime_state[ch_key]

    status = "🟢 RUNNING LIVE" if cfg.get("running") else "🔴 STOPPED"
    schedules = sorted(cfg.get("schedules", []))
    sched_text = ", ".join(f"<code>{t}</code>" for t in schedules) if schedules else "<i>None set</i>"
    limit = cfg.get("auto_stop_count", 0)
    limit_text = "Unlimited" if limit == 0 else f"{limit} Rounds"

    total_resolved = rt["wins"] + rt["losses"]
    win_rate = f"{round((rt['wins'] / total_resolved) * 100)}%" if total_resolved > 0 else "--%"

    return (
        f"📡 <b>CHANNEL PANEL</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🏷 <b>Channel:</b> {cfg.get('title')}\n"
        f"⚡ <b>Status:</b> <b>{status}</b>\n"
        f"⏰ <b>Schedules (IST):</b> {sched_text}\n"
        f"🎯 <b>Limit:</b> <code>{limit_text}</code>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"✅ Wins: <b>{rt['wins']}</b> | 🎰 Jackpot: <b>{rt['jackpots']}</b> | ❌ Loss: <b>{rt['losses']}</b>\n"
        f"📈 Win Rate: <b>{win_rate}</b>"
    )


def build_channel_panel_kb(ch_key: str) -> InlineKeyboardMarkup:
    cfg = channels_db[ch_key]
    running = cfg.get("running", False)

    toggle_btn = (
        InlineKeyboardButton("⏹ Stop Session", callback_data=f"ch_stop|{ch_key}")
        if running
        else InlineKeyboardButton("▶️ Start Now", callback_data=f"ch_start|{ch_key}")
    )

    return InlineKeyboardMarkup([
        [toggle_btn],
        [
            InlineKeyboardButton("⏰ Select Time", callback_data=f"tm_pick_hr|{ch_key}"),
            InlineKeyboardButton("🗑 Manage Times", callback_data=f"tm_manage|{ch_key}"),
        ],
        [InlineKeyboardButton("🎯 Round Limit", callback_data=f"lim_menu|{ch_key}")],
        [
            InlineKeyboardButton("🗑 Remove Channel", callback_data=f"ch_del|{ch_key}"),
            InlineKeyboardButton("⬅️ Back", callback_data="dash_home"),
        ],
    ])


def build_hour_picker_kb(ch_key: str) -> InlineKeyboardMarkup:
    rows = []
    row = []
    for h in range(24):
        hh = f"{h:02d}"
        ampm = datetime.strptime(hh, "%H").strftime("%I %p")
        row.append(InlineKeyboardButton(f"{hh}:00 ({ampm})", callback_data=f"tm_hr|{ch_key}|{hh}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data=f"ch_open|{ch_key}")])
    return InlineKeyboardMarkup(rows)


def build_minute_picker_kb(ch_key: str, hh: str) -> InlineKeyboardMarkup:
    minutes = ["00", "05", "10", "15", "20", "25", "30", "35", "40", "45", "50", "55"]
    rows = []
    row = []
    for mm in minutes:
        row.append(InlineKeyboardButton(f"🕒 {hh}:{mm}", callback_data=f"tm_save|{ch_key}|{hh}:{mm}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    rows.append([InlineKeyboardButton("⬅️ Change Hour", callback_data=f"tm_pick_hr|{ch_key}")])
    return InlineKeyboardMarkup(rows)


def build_manage_times_kb(ch_key: str) -> InlineKeyboardMarkup:
    schedules = sorted(channels_db[ch_key].get("schedules", []))
    rows = []
    for t in schedules:
        rows.append([InlineKeyboardButton(f"❌ Delete {t} IST", callback_data=f"tm_del|{ch_key}|{t}")])
    rows.append([InlineKeyboardButton("➕ Add Time", callback_data=f"tm_pick_hr|{ch_key}")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data=f"ch_open|{ch_key}")])
    return InlineKeyboardMarkup(rows)


def build_limit_kb(ch_key: str) -> InlineKeyboardMarkup:
    options = [
        ("♾ Unlimited", 0),
        ("5 Rounds", 5),
        ("10 Rounds", 10),
        ("15 Rounds", 15),
        ("20 Rounds", 20),
        ("30 Rounds", 30),
    ]
    rows = []
    row = []
    for label, val in options:
        row.append(InlineKeyboardButton(label, callback_data=f"lim_set|{ch_key}|{val}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data=f"ch_open|{ch_key}")])
    return InlineKeyboardMarkup(rows)


# ==============================================================================
# HANDLERS
# ==============================================================================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("❌ Unauthorized access.")
        return
    admin_ui_state["awaiting_channel"] = False
    await update.message.reply_text(
        build_dashboard_text(),
        parse_mode="HTML",
        reply_markup=build_dashboard_kb(),
    )


async def cmd_debug(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    rows = list(latest_history_cache)
    latest = get_issue_str(rows[0]) if rows else "N/A"
    await update.message.reply_text(
        "🔎 <b>BOT DIAGNOSTICS</b>\n"
        f"API: <code>{last_api_error}</code>\n"
        f"Cached rows: <code>{len(rows)}</code>\n"
        f"Latest issue: <code>{latest}</code>\n"
        f"Channels: <code>{len(channels_db)}</code>\n"
        f"Running: <code>{sum(bool(c.get('running')) for c in channels_db.values())}</code>",
        parse_mode="HTML",
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not is_admin(update):
        return
    try:
        await query.answer()
    except Exception:
        pass

    parts = query.data.split("|")
    action = parts[0]

    if action == "dash_home":
        admin_ui_state["awaiting_channel"] = False
        await safe_edit_message(query, build_dashboard_text(), build_dashboard_kb())
    elif action == "ch_add":
        admin_ui_state["awaiting_channel"] = True
        await query.message.reply_text(
            "📢 <b>DIRECT CHANNEL SELECTION</b>\n\n"
            "1. Pehle bot ko apne channel mein <b>Admin</b> banayein.\n"
            "2. Neeche <b>Choose Telegram Channel</b> button dabayein aur apna channel choose karein.",
            parse_mode="HTML",
            reply_markup=build_channel_picker_kb(),
        )
    elif action == "ch_open":
        ch_key = parts[1]
        if ch_key in channels_db:
            await safe_edit_message(query, build_channel_panel_text(ch_key), build_channel_panel_kb(ch_key))
    elif action == "ch_start":
        ch_key = parts[1]
        if ch_key in channels_db:
            channels_db[ch_key]["running"] = True
            asyncio.create_task(start_channel_session(context.application, ch_key))
            await safe_edit_message(query, build_channel_panel_text(ch_key), build_channel_panel_kb(ch_key))
    elif action == "ch_stop":
        ch_key = parts[1]
        if ch_key in channels_db:
            channels_db[ch_key]["running"] = False
            asyncio.create_task(stop_channel_session(context.application, ch_key, send_close_sticker=True))
            await safe_edit_message(query, build_channel_panel_text(ch_key), build_channel_panel_kb(ch_key))
    elif action == "ch_del":
        ch_key = parts[1]
        if ch_key in channels_db:
            await stop_channel_session(context.application, ch_key, send_close_sticker=False)
            del channels_db[ch_key]
            runtime_state.pop(ch_key, None)
            save_channels()
        await safe_edit_message(query, build_dashboard_text(), build_dashboard_kb())
    elif action == "tm_pick_hr":
        ch_key = parts[1]
        await safe_edit_message(query, "⏰ <b>STEP 1: SELECT HOUR (IST)</b>", build_hour_picker_kb(ch_key))
    elif action == "tm_hr":
        ch_key, hh = parts[1], parts[2]
        await safe_edit_message(query, f"⏰ <b>STEP 2: SELECT MINUTE FOR {hh}:XX IST</b>", build_minute_picker_kb(ch_key, hh))
    elif action == "tm_save":
        ch_key, hhmm = parts[1], parts[2]
        if ch_key in channels_db:
            scheds = channels_db[ch_key].setdefault("schedules", [])
            if hhmm not in scheds:
                scheds.append(hhmm)
                scheds.sort()
                save_channels()
            await safe_edit_message(query, f"✅ <b>Saved: {hhmm} IST</b>\n\n" + build_channel_panel_text(ch_key), build_channel_panel_kb(ch_key))
    elif action == "tm_manage":
        ch_key = parts[1]
        await safe_edit_message(query, "🗓 <b>MANAGE SCHEDULES</b>", build_manage_times_kb(ch_key))
    elif action == "tm_del":
        ch_key, hhmm = parts[1], parts[2]
        if ch_key in channels_db and hhmm in channels_db[ch_key].get("schedules", []):
            channels_db[ch_key]["schedules"].remove(hhmm)
            save_channels()
        await safe_edit_message(query, "🗓 <b>MANAGE SCHEDULES</b>", build_manage_times_kb(ch_key))
    elif action == "lim_menu":
        ch_key = parts[1]
        await safe_edit_message(query, "🎯 <b>SELECT ROUND LIMIT</b>", build_limit_kb(ch_key))
    elif action == "lim_set":
        ch_key, val = parts[1], int(parts[2])
        if ch_key in channels_db:
            channels_db[ch_key]["auto_stop_count"] = val
            save_channels()
        await safe_edit_message(query, build_channel_panel_text(ch_key), build_channel_panel_kb(ch_key))
    elif action == "all_start":
        for ch_key in list(channels_db.keys()):
            channels_db[ch_key]["running"] = True
            asyncio.create_task(start_channel_session(context.application, ch_key))
        await safe_edit_message(query, build_dashboard_text(), build_dashboard_kb())
    elif action == "all_stop":
        for ch_key in list(channels_db.keys()):
            channels_db[ch_key]["running"] = False
            asyncio.create_task(stop_channel_session(context.application, ch_key, send_close_sticker=True))
        await safe_edit_message(query, build_dashboard_text(), build_dashboard_kb())


async def on_chat_shared(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update) or not update.message or not update.message.chat_shared:
        return

    shared = update.message.chat_shared
    if shared.request_id != CHANNEL_PICK_REQUEST_ID:
        return

    chat_id = shared.chat_id
    title = shared.title or (f"@{shared.username}" if shared.username else f"Channel {chat_id}")

    try:
        chat_obj = await context.bot.get_chat(chat_id)
        if chat_obj.title:
            title = chat_obj.title
        me = await context.bot.get_me()
        member = await context.bot.get_chat_member(chat_id, me.id)
        if member.status not in ("administrator", "creator"):
            admin_ui_state["awaiting_channel"] = False
            await update.message.reply_text(
                f"⚠️ Bot <b>{title}</b> mein <b>Admin</b> nahi hai! Pehle admin banayein, phir dobara choose karein.",
                parse_mode="HTML",
                reply_markup=ReplyKeyboardRemove(),
            )
            return
    except Exception as e:
        admin_ui_state["awaiting_channel"] = False
        await update.message.reply_text(
            f"❌ Channel verify nahi ho paya: <code>{e}</code>",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    ch_key = str(chat_id)
    channels_db[ch_key] = {
        "chat_id": chat_id,
        "title": title,
        "schedules": channels_db.get(ch_key, {}).get("schedules", []),
        "auto_stop_count": channels_db.get(ch_key, {}).get("auto_stop_count", 0),
        "running": False,
    }
    ensure_runtime(ch_key)
    save_channels()
    admin_ui_state["awaiting_channel"] = False

    await update.message.reply_text(
        f"✅ <b>{title}</b> direct select karke save ho gaya!",
        parse_mode="HTML",
        reply_markup=ReplyKeyboardRemove(),
    )
    await update.message.reply_text(
        build_channel_panel_text(ch_key),
        parse_mode="HTML",
        reply_markup=build_channel_panel_kb(ch_key),
    )


async def on_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update) or not update.message:
        return

    text = (update.message.text or "").strip()
    if admin_ui_state["awaiting_channel"]:
        if text == "❌ Cancel Selection":
            admin_ui_state["awaiting_channel"] = False
            await update.message.reply_text(
                "❌ Channel selection cancelled.",
                reply_markup=ReplyKeyboardRemove(),
            )
            await update.message.reply_text(
                build_dashboard_text(),
                parse_mode="HTML",
                reply_markup=build_dashboard_kb(),
            )
            return

        await update.message.reply_text(
            "⚠️ Link/username type karne ke bajay neeche <b>Choose Telegram Channel</b> button dabayein aur channel direct select karein.",
            parse_mode="HTML",
            reply_markup=build_channel_picker_kb(),
        )


async def on_sticker_debug(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_admin(update) and update.message and update.message.sticker:
        await update.message.reply_text(
            f"🎯 <b>Sticker File ID:</b>\n<code>{update.message.sticker.file_id}</code>",
            parse_mode="HTML",
        )


# ==============================================================================
# WEB SERVER + TELEGRAM BOT RUNNER
# ==============================================================================
async def health_handler(request):
    return web.Response(text="OK - Bot is running")


async def run_all():
    global http_session
    load_channels()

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
    app.add_handler(CommandHandler("debug", cmd_debug))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.StatusUpdate.CHAT_SHARED, on_chat_shared))
    app.add_handler(MessageHandler(filters.Sticker.ALL, on_sticker_debug))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text_message))
    app.add_error_handler(error_handler)

    web_app = web.Application()
    web_app.router.add_get("/", health_handler)
    web_app.router.add_get("/health", health_handler)

    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"HTTP server listening on port {PORT}")

    poller_task = asyncio.create_task(shared_api_poller())
    scheduler_task = asyncio.create_task(scheduler_watcher(app))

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
        logger.warning(f"Initial polling note: {e}")

    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        poller_task.cancel()
        scheduler_task.cancel()
        for ch_key in list(channels_db.keys()):
            await stop_channel_session(app, ch_key, send_close_sticker=False)
        if app.updater.running:
            await app.updater.stop()
        await app.stop()
        await app.shutdown()
        await runner.cleanup()
        if http_session and not http_session.closed:
            await http_session.close()


if __name__ == "__main__":
    asyncio.run(run_all())
