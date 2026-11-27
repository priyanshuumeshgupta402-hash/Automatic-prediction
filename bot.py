import asyncio
import json
import logging
import os
from collections import Counter
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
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
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN env var is required")
ADMIN_ID = int(os.getenv("ADMIN_ID", "8544733983"))
PORT = int(os.getenv("PORT", "10000"))

API_URL = "https://draw.ar-lottery01.com/WinGo/WinGo_1M/GetHistoryIssuePage.json"
FIREBASE_DB_URL = "https://babu-3a895-default-rtdb.firebaseio.com"
DATA_FILE = "channels_data.json"
STATE_FILE = "runtime_state.json"  # FIX: persist runtime state
IST = ZoneInfo("Asia/Kolkata")

STICKERS = {
    "section_start": "CAACAgUAAxkBAAEk_L5rCWIiKMi5gTfO10JREepZX4TbWwACDxcAAh4N-VVs0smbnu8j3j0E",
    "section_close": "CAACAgUAAxkBAAEk_MxrCWKV_ANua66UYJhAzBF2hHVbyQACTCUAAmU_qFfxvww3XdQgBD0E",
    "level_chart":   "CAACAgUAAxkBAAEk_N5rCWMOvW0DoOHpnPQqn66C8CBK6AACbSAAAnzESVRmKUILCFBfNT0E",
    "win":           "CAACAgUAAxkBAAEk_NRrCWKq3k5TRbLJI9H6YkCLZa78ZwACKCIAAu60wVVcCHmfrif4pT0E",
    "jackpot":       "CAACAgUAAxkBAAEk_NprCWLVq8kDX_Q4RkkTJ5vqO2a_OwACKR0AApV9wVYU5JwSyUxJ0z0E",
}

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("IgnisExactFlowBot")

channels_db: dict[str, dict] = {}
runtime_state: dict[str, dict] = {}
admin_ui_state = {"awaiting_channel": False}

http_session: aiohttp.ClientSession | None = None
latest_history_cache: list = []
cache_lock = asyncio.Lock()

# FIX: per-channel locks to prevent start/stop races
_channel_locks: dict[str, asyncio.Lock] = {}

# FIX: background firebase sync queue
_firebase_sync_event: asyncio.Event | None = None


def _lock_for(ch_key: str) -> asyncio.Lock:
    if ch_key not in _channel_locks:
        _channel_locks[ch_key] = asyncio.Lock()
    return _channel_locks[ch_key]


# ==============================================================================
# PERSISTENCE
# ==============================================================================
def _serialize_runtime(rt: dict) -> dict:
    return {
        "wins": rt["wins"],
        "losses": rt["losses"],
        "jackpots": rt["jackpots"],
        "streak": rt["streak"],
        "consec_losses": rt["consec_losses"],
        "total_sent": rt["total_sent"],
        "active_pred": rt["active_pred"],
        "resolved_periods": list(rt["resolved_periods"])[-150:],
        "posted_periods": list(rt["posted_periods"])[-150:],
        "triggered_slots": list(rt["triggered_slots"])[-50:],
    }


def save_runtime_state():
    # FIX: persist runtime so restart doesn't break resolution
    try:
        data = {k: _serialize_runtime(v) for k, v in runtime_state.items()}
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception as e:
        logger.error(f"Failed to save {STATE_FILE}: {e}")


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

    # FIX: restore persisted runtime state
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            for ch_key, s in saved.items():
                if ch_key not in runtime_state:
                    continue
                rt = runtime_state[ch_key]
                for field in ("wins", "losses", "jackpots", "streak",
                              "consec_losses", "total_sent"):
                    if field in s:
                        rt[field] = s[field]
                rt["active_pred"] = s.get("active_pred")
                rt["resolved_periods"] = set(s.get("resolved_periods", []))
                rt["posted_periods"] = set(s.get("posted_periods", []))
                rt["triggered_slots"] = set(s.get("triggered_slots", []))
        except Exception as e:
            logger.error(f"Failed to load {STATE_FILE}: {e}")


def save_channels():
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(channels_db, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"Failed to save {DATA_FILE}: {e}")
    save_runtime_state()
    # FIX: signal background syncer instead of fire-and-forget create_task
    if _firebase_sync_event is not None:
        _firebase_sync_event.set()


async def firebase_sync_worker():
    # FIX: proper debounced firebase syncer
    while True:
        try:
            await _firebase_sync_event.wait()
            _firebase_sync_event.clear()
            await asyncio.sleep(1.5)  # debounce
            if http_session is None or http_session.closed:
                continue
            try:
                url = f"{FIREBASE_DB_URL}/telegram_predictor/channels.json"
                async with http_session.put(
                    url, json=channels_db,
                    timeout=aiohttp.ClientTimeout(total=6)
                ) as resp:
                    if resp.status != 200:
                        logger.warning(f"Firebase sync status: {resp.status}")
            except Exception as e:
                logger.debug(f"Firebase sync failed: {e}")
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Firebase worker error: {e}")
            await asyncio.sleep(2)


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


def normalize_channel(raw: str):
    raw = raw.strip()
    if "t.me/" in raw:
        part = raw.split("t.me/", 1)[1].split("?")[0].strip("/")
        if part.startswith("+") or part.startswith("joinchat/"):
            return None
        return "@" + part.lstrip("@")
    if raw.startswith("-100") and raw.lstrip("-").isdigit():
        return int(raw)
    if raw.startswith("@"):
        return raw
    return "@" + raw


# ==============================================================================
# PREDICTION ENGINE
# ==============================================================================
def analyze_prediction(history_list: list, next_period: str, consec_losses: int, win_streak: int) -> dict:
    nums = []
    for item in history_list[:80]:
        try:
            n = int(item.get("number"))
            if 0 <= n <= 9:
                nums.append(n)
        except (TypeError, ValueError):
            continue

    types = ["BIG" if n >= 5 else "SMALL" for n in nums]

    if len(types) < 5:
        side = "BIG" if (not types or types[0] == "SMALL") else "SMALL"
        confidence = 89
    else:
        scores = {"BIG": 0.0, "SMALL": 0.0}

        for idx, t in enumerate(types[:24]):
            w_short = (0.82 ** idx) * 1.6 if idx < 8 else 0.0
            w_mid = (0.91 ** idx) * 1.1
            scores[t] += (w_short + w_mid)

        pat2 = (types[1], types[0])
        trans2 = Counter()
        for i in range(1, len(types) - 2):
            if (types[i + 1], types[i]) == pat2:
                trans2[types[i - 1]] += 1
        if sum(trans2.values()) >= 2:
            total2 = sum(trans2.values())
            scores["BIG"] += (trans2["BIG"] / total2) * 14.0
            scores["SMALL"] += (trans2["SMALL"] / total2) * 14.0

        pat3 = (types[2], types[1], types[0])
        trans3 = Counter()
        for i in range(1, len(types) - 3):
            if (types[i + 2], types[i + 1], types[i]) == pat3:
                trans3[types[i - 1]] += 1
        if sum(trans3.values()) >= 1:
            total3 = sum(trans3.values())
            scores["BIG"] += (trans3["BIG"] / total3) * 16.0
            scores["SMALL"] += (trans3["SMALL"] / total3) * 16.0

        last = types[0]
        opp = "SMALL" if last == "BIG" else "BIG"
        current_streak = 1
        for t in types[1:]:
            if t == last:
                current_streak += 1
            else:
                break

        is_alt4 = (types[0] != types[1]) and (types[1] != types[2]) and (types[2] != types[3])
        is_alt3 = (types[0] != types[1]) and (types[1] != types[2])
        is_double_pair = (len(types) >= 4 and types[0] == types[1] and types[1] != types[2] and types[2] == types[3])

        if current_streak >= 6:
            scores[opp] += 15.0
        elif current_streak == 5:
            scores[opp] += 10.5
            scores[last] += 3.0
        elif current_streak in (3, 4):
            scores[last] += 11.5
        elif is_alt4:
            scores[opp] += 13.0
        elif is_double_pair:
            scores[opp] += 11.0
        elif is_alt3:
            scores[opp] += 7.5
        else:
            scores[last] += 4.5

        win30 = types[:30]
        big_ratio = win30.count("BIG") / len(win30)
        if big_ratio >= 0.67:
            scores["SMALL"] += (big_ratio - 0.5) * 26.0
        elif big_ratio <= 0.33:
            scores["BIG"] += (0.5 - big_ratio) * 26.0

        avg_num_recent = sum(nums[:6]) / min(6, len(nums))
        if avg_num_recent >= 6.2:
            scores["SMALL"] += 5.5
        elif avg_num_recent <= 2.8:
            scores["BIG"] += 5.5

        if consec_losses == 1:
            recent6_big = types[:6].count("BIG")
            if recent6_big >= 4:
                scores["BIG"] += 9.0
            elif recent6_big <= 2:
                scores["SMALL"] += 9.0
        elif consec_losses >= 2:
            recent5_big = types[:5].count("BIG")
            if recent5_big >= 3:
                scores["BIG"] += 13.0
            else:
                scores["SMALL"] += 13.0

        side = "BIG" if scores["BIG"] >= scores["SMALL"] else "SMALL"
        total_s = max(1.0, scores["BIG"] + scores["SMALL"])
        edge = abs(scores["BIG"] - scores["SMALL"]) / total_s
        confidence = max(89, min(98, round(89 + edge * 28)))

    primary_pool = [5, 6, 7, 8, 9] if side == "BIG" else [0, 1, 2, 3, 4]
    secondary_pool = [0, 1, 2, 3, 4] if side == "BIG" else [5, 6, 7, 8, 9]
    tail = int(next_period[-1]) if next_period and next_period[-1].isdigit() else 5

    freq12 = Counter(nums[:12])
    freq35 = Counter(nums[:35])
    freq70 = Counter(nums[:70])

    last_seen = {}
    for idx, n in enumerate(nums):
        if n not in last_seen:
            last_seen[n] = idx

    follow_counts = Counter()
    if nums:
        latest_digit = nums[0]
        for i in range(1, len(nums) - 1):
            if nums[i + 1] == latest_digit:
                follow_counts[nums[i]] += 1

    recent_even = sum(1 for n in nums[:8] if n % 2 == 0)
    prefer_odd = recent_even >= 5
    jackpot_mode = (win_streak >= 2 and consec_losses == 0)

    def score_number(n: int, is_primary: bool) -> float:
        gap = last_seen.get(n, 30)
        sc = (
            freq12[n] * 6.5
            + freq35[n] * 3.0
            + freq70[n] * 1.2
            + follow_counts[n] * 8.0
        )

        if jackpot_mode:
            sc += 26.0 if 6 <= gap <= 16 else (gap * 1.5)
        else:
            if 3 <= gap <= 9:
                sc += 24.0
            elif gap in (2, 10, 11):
                sc += 15.0
            elif gap == 1:
                sc += 5.0
            else:
                sc += 11.0

        if not is_primary:
            is_odd = (n % 2 != 0)
            if (prefer_odd and is_odd) or (not prefer_odd and not is_odd):
                sc += 7.5

        sc += ((n + tail) % 5) * 0.35
        return sc

    p_ranked = sorted(primary_pool, key=lambda x: score_number(x, True), reverse=True)
    s_ranked = sorted(secondary_pool, key=lambda x: score_number(x, False), reverse=True)

    n1 = p_ranked[0]
    n2 = s_ranked[0] if s_ranked[0] != n1 else s_ranked[1]

    return {
        "period": next_period,
        "side": side,
        "n1": n1,
        "n2": n2,
        "confidence": confidence,
    }


# ==============================================================================
# API POLLER + SENDER
# ==============================================================================
async def shared_api_poller():
    global latest_history_cache
    last_log_msg = ""
    while True:
        try:
            if http_session and not http_session.closed:
                ts = int(datetime.now().timestamp() * 1000)
                headers = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Accept": "application/json, text/plain, */*",
                    "Referer": "https://draw.ar-lottery01.com/",
                }
                async with http_session.get(
                    f"{API_URL}?t={ts}",
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=8),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        lst = (data or {}).get("data", {}).get("list")
                        if isinstance(lst, list) and len(lst) > 0:
                            async with cache_lock:
                                latest_history_cache = lst
                            if last_log_msg != "OK":
                                logger.info(f"API connected! Latest issue: {lst[0].get('issueNumber')}")
                                last_log_msg = "OK"
                        else:
                            msg = f"EMPTY_LIST: {str(data)[:180]}"
                            if msg != last_log_msg:
                                logger.warning(msg)
                                last_log_msg = msg
                    else:
                        msg = f"HTTP_{resp.status}"
                        if msg != last_log_msg:
                            logger.warning(f"API status {resp.status}")
                            last_log_msg = msg
        except asyncio.CancelledError:
            break
        except Exception as e:
            msg = f"ERR: {type(e).__name__}: {e}"
            if msg != last_log_msg:
                logger.warning(f"API fetch failed -> {msg}")
                last_log_msg = msg
        await asyncio.sleep(2)


async def get_cached_history() -> list:
    async with cache_lock:
        return list(latest_history_cache)


async def send_sticker(bot, chat_id, key: str):
    fid = STICKERS.get(key)
    if not fid:
        return
    try:
        await bot.send_sticker(chat_id=chat_id, sticker=fid)
    except Exception as e:
        logger.error(f"Sticker error ({key}) -> {chat_id}: {e}")


async def post_prediction(bot, chat_id, pred: dict, step: int):
    short_p = pred["period"][-4:]
    level_tag = f"  |  ⚡ LEVEL {step}" if step > 1 else ""
    text = (
        f"‼️ <b>PERIOD NO - {short_p}</b>{level_tag}\n\n"
        f"📈 <b>{pred['side']}</b>  ➔  <b>{pred['n1']} , {pred['n2']}</b>\n"
        f"🎯 <i>Accuracy Index: {pred.get('confidence', 92)}%</i>"
    )
    try:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
    except Exception as e:
        logger.error(f"Prediction send error -> {chat_id}: {e}")


# ==============================================================================
# SESSION START / STOP
# ==============================================================================
async def start_channel_session(app: Application, ch_key: str):
    if ch_key not in channels_db:
        return
    async with _lock_for(ch_key):
        cfg = channels_db[ch_key]
        ensure_runtime(ch_key)
        rt = runtime_state[ch_key]

        if cfg.get("running"):
            return

        cfg["running"] = True
        # FIX: preserve stats on manual restart? Reset per original behavior.
        rt["active_pred"] = None
        rt["wins"] = 0
        rt["losses"] = 0
        rt["jackpots"] = 0
        rt["streak"] = 0
        rt["consec_losses"] = 0
        rt["total_sent"] = 0
        save_runtime_state()

        chat_id = cfg["chat_id"]

        await send_sticker(app.bot, chat_id, "section_start")
        await asyncio.sleep(1.0)
        await send_sticker(app.bot, chat_id, "level_chart")
        await asyncio.sleep(1.0)

        if rt["task"] is None or rt["task"].done():
            rt["task"] = asyncio.create_task(channel_prediction_loop(app, ch_key))


async def stop_channel_session(app: Application, ch_key: str, send_close_sticker: bool = True):
    if ch_key not in channels_db:
        return
    async with _lock_for(ch_key):
        cfg = channels_db[ch_key]
        ensure_runtime(ch_key)
        rt = runtime_state[ch_key]

        was_running = cfg.get("running", False)
        cfg["running"] = False
        rt["active_pred"] = None
        save_runtime_state()

        task = rt.get("task")
        rt["task"] = None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

        if was_running and send_close_sticker:
            chat_id = cfg["chat_id"]
            await send_sticker(app.bot, chat_id, "section_close")


# ==============================================================================
# PREDICTION LOOP
# ==============================================================================
async def channel_prediction_loop(app: Application, ch_key: str):
    cfg = channels_db[ch_key]
    rt = runtime_state[ch_key]
    chat_id = cfg["chat_id"]
    consecutive_errors = 0

    while cfg.get("running"):
        try:
            lst = await get_cached_history()
            if lst:
                latest_issue = str(lst[0]["issueNumber"])
                next_period = str(int(latest_issue) + 1)

                # Resolve active prediction
                active = rt["active_pred"]
                if active:
                    hit = next((x for x in lst if str(x.get("issueNumber")) == active["period"]), None)
                    if hit and active["period"] not in rt["resolved_periods"]:
                        rt["resolved_periods"].add(active["period"])
                        if len(rt["resolved_periods"]) > 300:
                            rt["resolved_periods"] = set(list(rt["resolved_periods"])[-150:])

                        num = int(hit["number"])
                        actual_side = "BIG" if num >= 5 else "SMALL"

                        if num == active["n1"] or num == active["n2"]:
                            rt["jackpots"] += 1
                            rt["wins"] += 1
                            rt["streak"] += 1
                            rt["consec_losses"] = 0
                            await send_sticker(app.bot, chat_id, "jackpot")
                        elif actual_side == active["side"]:
                            rt["wins"] += 1
                            rt["streak"] += 1
                            rt["consec_losses"] = 0
                            await send_sticker(app.bot, chat_id, "win")
                        else:
                            rt["losses"] += 1
                            rt["streak"] = 0
                            rt["consec_losses"] += 1
                            step_num = rt["consec_losses"] + 1
                            await app.bot.send_message(
                                chat_id=chat_id,
                                text=f"⚠️ <b>LOSS — NEXT LEVEL {step_num} MAINTAIN KAREIN</b>",
                                parse_mode="HTML",
                            )

                        rt["active_pred"] = None
                        save_runtime_state()
                        await asyncio.sleep(1.2)

                        limit = cfg.get("auto_stop_count", 0)
                        if limit > 0 and rt["total_sent"] >= limit:
                            await stop_channel_session(app, ch_key, send_close_sticker=True)
                            return

                # Post next prediction
                if (
                    cfg.get("running")
                    and rt["active_pred"] is None
                    and next_period not in rt["posted_periods"]
                    and next_period not in rt["resolved_periods"]
                ):
                    pred = analyze_prediction(lst, next_period, rt["consec_losses"], rt["streak"])
                    rt["active_pred"] = pred
                    rt["posted_periods"].add(next_period)
                    if len(rt["posted_periods"]) > 300:
                        rt["posted_periods"] = set(list(rt["posted_periods"])[-150:])
                    rt["total_sent"] += 1
                    await post_prediction(app.bot, chat_id, pred, rt["consec_losses"] + 1)
                    save_runtime_state()

            consecutive_errors = 0

        except asyncio.CancelledError:
            break
        except Exception as e:
            consecutive_errors += 1
            logger.error(f"[{ch_key}] Loop error ({consecutive_errors}): {e}")
            if consecutive_errors >= 10:
                logger.error(f"[{ch_key}] Too many errors, stopping session")
                await stop_channel_session(app, ch_key, send_close_sticker=True)
                return

        await asyncio.sleep(2)


# ==============================================================================
# SCHEDULER
# ==============================================================================
async def scheduler_watcher(app: Application):
    while True:
        try:
            now_ist = datetime.now(IST)
            hhmm = now_ist.strftime("%H:%M")
            day_slot = f"{now_ist.strftime('%Y-%m-%d')}_{hhmm}"

            # FIX: prune old slots daily
            today_prefix = now_ist.strftime("%Y-%m-%d")
            for ch_key, cfg in list(channels_db.items()):
                ensure_runtime(ch_key)
                rt = runtime_state[ch_key]

                # prune triggered_slots for past days
                if len(rt["triggered_slots"]) > 100:
                    rt["triggered_slots"] = {
                        s for s in rt["triggered_slots"] if s.startswith(today_prefix)
                    }

                schedules = cfg.get("schedules", [])
                if (
                    not cfg.get("running")
                    and hhmm in schedules
                    and day_slot not in rt["triggered_slots"]
                ):
                    rt["triggered_slots"].add(day_slot)
                    asyncio.create_task(start_channel_session(app, ch_key))
        except Exception as e:
            logger.error(f"Scheduler error: {e}")
        await asyncio.sleep(3)


# ==============================================================================
# UI BUILDERS (unchanged from your version — kept identical)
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
        "Channel select karein ya naya channel add karein:"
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
    rows.append([InlineKeyboardButton("➕ Add New Channel", callback_data="ch_add")])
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
        ("♾ Unlimited", 0), ("5 Rounds", 5), ("10 Rounds", 10),
        ("15 Rounds", 15), ("20 Rounds", 20), ("30 Rounds", 30),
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
# HANDLERS (same as before, with ch_start/ch_stop now safe)
# ==============================================================================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("❌ Unauthorized access.")
        return
    admin_ui_state["awaiting_channel"] = False
    await update.message.reply_text(
        build_dashboard_text(), parse_mode="HTML", reply_markup=build_dashboard_kb(),
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not is_admin(update):
        return
    await query.answer()

    parts = query.data.split("|")
    action = parts[0]

    try:
        if action == "dash_home":
            admin_ui_state["awaiting_channel"] = False
            await query.edit_message_text(build_dashboard_text(), parse_mode="HTML", reply_markup=build_dashboard_kb())
        elif action == "ch_add":
            admin_ui_state["awaiting_channel"] = True
            await query.edit_message_text(
                "➕ <b>ADD NEW CHANNEL</b>\n\nBot ko channel mein <b>Admin</b> banayein, phir channel link (<code>https://t.me/yourchannel</code>) ya <code>@username</code> bhejein:",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="dash_home")]]),
            )
        elif action == "ch_open":
            ch_key = parts[1]
            if ch_key in channels_db:
                await query.edit_message_text(build_channel_panel_text(ch_key), parse_mode="HTML", reply_markup=build_channel_panel_kb(ch_key))
        elif action == "ch_start":
            ch_key = parts[1]
            if ch_key in channels_db:
                asyncio.create_task(start_channel_session(context.application, ch_key))
                await asyncio.sleep(0.3)
                await query.edit_message_text(build_channel_panel_text(ch_key), parse_mode="HTML", reply_markup=build_channel_panel_kb(ch_key))
        elif action == "ch_stop":
            ch_key = parts[1]
            if ch_key in channels_db:
                asyncio.create_task(stop_channel_session(context.application, ch_key, send_close_sticker=True))
                await asyncio.sleep(0.3)
                await query.edit_message_text(build_channel_panel_text(ch_key), parse_mode="HTML", reply_markup=build_channel_panel_kb(ch_key))
        elif action == "ch_del":
            ch_key = parts[1]
            if ch_key in channels_db:
                await stop_channel_session(context.application, ch_key, send_close_sticker=False)
                del channels_db[ch_key]
                runtime_state.pop(ch_key, None)
                save_channels()
            await query.edit_message_text(build_dashboard_text(), parse_mode="HTML", reply_markup=build_dashboard_kb())
        elif action == "tm_pick_hr":
            ch_key = parts[1]
            await query.edit_message_text("⏰ <b>STEP 1: SELECT HOUR (IST)</b>", parse_mode="HTML", reply_markup=build_hour_picker_kb(ch_key))
        elif action == "tm_hr":
            ch_key, hh = parts[1], parts[2]
            await query.edit_message_text(f"⏰ <b>STEP 2: SELECT MINUTE FOR {hh}:XX IST</b>", parse_mode="HTML", reply_markup=build_minute_picker_kb(ch_key, hh))
        elif action == "tm_save":
            ch_key, hhmm = parts[1], parts[2]
            if ch_key in channels_db:
                scheds = channels_db[ch_key].setdefault("schedules", [])
                if hhmm not in scheds:
                    scheds.append(hhmm)
                    scheds.sort()
                    save_channels()
                await query.edit_message_text(f"✅ <b>Saved: {hhmm} IST</b>\n\n" + build_channel_panel_text(ch_key), parse_mode="HTML", reply_markup=build_channel_panel_kb(ch_key))
        elif action == "tm_manage":
            ch_key = parts[1]
            await query.edit_message_text("🗓 <b>MANAGE SCHEDULES</b>", parse_mode="HTML", reply_markup=build_manage_times_kb(ch_key))
        elif action == "tm_del":
            ch_key, hhmm = parts[1], parts[2]
            if ch_key in channels_db and hhmm in channels_db[ch_key].get("schedules", []):
                channels_db[ch_key]["schedules"].remove(hhmm)
                save_channels()
            await query.edit_message_text("🗓 <b>MANAGE SCHEDULES</b>", parse_mode="HTML", reply_markup=build_manage_times_kb(ch_key))
        elif action == "lim_menu":
            ch_key = parts[1]
            await query.edit_message_text("🎯 <b>SELECT ROUND LIMIT</b>", parse_mode="HTML", reply_markup=build_limit_kb(ch_key))
        elif action == "lim_set":
            ch_key, val = parts[1], int(parts[2])
            if ch_key in channels_db:
                channels_db[ch_key]["auto_stop_count"] = val
                save_channels()
            await query.edit_message_text(build_channel_panel_text(ch_key), parse_mode="HTML", reply_markup=build_channel_panel_kb(ch_key))
        elif action == "all_start":
            for ch_key in list(channels_db.keys()):
                asyncio.create_task(start_channel_session(context.application, ch_key))
            await asyncio.sleep(0.5)
            await query.edit_message_text(build_dashboard_text(), parse_mode="HTML", reply_markup=build_dashboard_kb())
        elif action == "all_stop":
            for ch_key in list(channels_db.keys()):
                asyncio.create_task(stop_channel_session(context.application, ch_key, send_close_sticker=True))
            await asyncio.sleep(0.5)
            await query.edit_message_text(build_dashboard_text(), parse_mode="HTML", reply_markup=build_dashboard_kb())
    except Exception as e:
        logger.error(f"Callback error [{action}]: {e}")


async def on_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update) or not admin_ui_state["awaiting_channel"]:
        return

    raw = (update.message.text or "").strip()
    chat_target = normalize_channel(raw)
    if not chat_target:
        await update.message.reply_text("❌ Invalid link/username.")
        return

    try:
        chat_obj = await context.bot.get_chat(chat_target)
        me = await context.bot.get_me()
        member = await context.bot.get_chat_member(chat_obj.id, me.id)
        if member.status not in ("administrator", "creator"):
            await update.message.reply_text("⚠️ Bot channel mein <b>Admin</b> nahi hai!", parse_mode="HTML")
            return
    except Exception as e:
        await update.message.reply_text(f"❌ Error: <code>{e}</code>", parse_mode="HTML")
        return

    ch_key = str(chat_obj.id)
    channels_db[ch_key] = {
        "chat_id": chat_obj.id,
        "title": chat_obj.title or str(chat_target),
        "schedules": channels_db.get(ch_key, {}).get("schedules", []),
        "auto_stop_count": channels_db.get(ch_key, {}).get("auto_stop_count", 0),
        "running": False,
    }
    ensure_runtime(ch_key)
    save_channels()
    admin_ui_state["awaiting_channel"] = False

    await update.message.reply_text(
        "✅ <b>Channel Saved!</b>\n\n" + build_channel_panel_text(ch_key),
        parse_mode="HTML",
        reply_markup=build_channel_panel_kb(ch_key),
    )


async def on_sticker_debug(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_admin(update) and update.message and update.message.sticker:
        await update.message.reply_text(
            f"🎯 <b>Sticker File ID:</b>\n<code>{update.message.sticker.file_id}</code>",
            parse_mode="HTML",
        )


# ==============================================================================
# WEB SERVER + RUNNER
# ==============================================================================
async def health_handler(request):
    return web.Response(text="OK - Bot is running")


async def run_all():
    global http_session, _firebase_sync_event
    load_channels()

    _firebase_sync_event = asyncio.Event()

    connector = aiohttp.TCPConnector(limit=20, ttl_dns_cache=300)
    http_session = aiohttp.ClientSession(connector=connector)

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.Sticker.ALL, on_sticker_debug))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text_message))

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
    firebase_task = asyncio.create_task(firebase_sync_worker())

    await app.initialize()
    await app.start()
    await app.updater.start_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)
    logger.info("Telegram bot polling started")

    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        poller_task.cancel()
        scheduler_task.cancel()
        firebase_task.cancel()
        for ch_key in list(channels_db.keys()):
            await stop_channel_session(app, ch_key, send_close_sticker=False)
        save_runtime_state()
        await app.updater.stop()
        await app.stop()
        await app.shutdown()
        await runner.cleanup()
        if http_session and not http_session.closed:
            await http_session.close()


if __name__ == "__main__":
    asyncio.run(run_all())
