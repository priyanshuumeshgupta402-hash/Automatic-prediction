import asyncio
import json
import logging
import os
import traceback
from collections import Counter
from datetime import datetime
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
STATE_FILE = "runtime_state.json"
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
_channel_locks: dict[str, asyncio.Lock] = {}

def _lock_for(ch_key: str) -> asyncio.Lock:
    if ch_key not in _channel_locks:
        _channel_locks[ch_key] = asyncio.Lock()
    return _channel_locks[ch_key]

# ==============================================================================
# PERSISTENCE & UTILS
# ==============================================================================
def save_runtime_state():
    try:
        data = {k: {
            "wins": v["wins"], "losses": v["losses"], "jackpots": v["jackpots"],
            "streak": v["streak"], "consec_losses": v["consec_losses"], "total_sent": v["total_sent"],
            "active_pred": v["active_pred"], "resolved_periods": list(v["resolved_periods"])[-150:],
            "posted_periods": list(v["posted_periods"])[-150:], "triggered_slots": list(v["triggered_slots"])[-50:]
        } for k, v in runtime_state.items()}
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
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            for ch_key, s in saved.items():
                if ch_key in runtime_state:
                    rt = runtime_state[ch_key]
                    for field in ("wins", "losses", "jackpots", "streak", "consec_losses", "total_sent"):
                        if field in s: rt[field] = s[field]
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

def ensure_runtime(ch_key: str):
    if ch_key not in runtime_state:
        runtime_state[ch_key] = {
            "active_pred": None, "resolved_periods": set(), "posted_periods": set(),
            "wins": 0, "losses": 0, "jackpots": 0, "streak": 0, "consec_losses": 0,
            "total_sent": 0, "triggered_slots": set(), "task": None,
        }

def is_admin(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id == ADMIN_ID)

def normalize_channel(raw: str):
    raw = raw.strip()
    if "t.me/" in raw:
        part = raw.split("t.me/", 1)[1].split("?")[0].strip("/")
        if part.startswith("+") or part.startswith("joinchat/"): return None
        return "@" + part.lstrip("@")
    if raw.startswith("-100") and raw.lstrip("-").isdigit(): return int(raw)
    if raw.startswith("@"): return raw
    return "@" + raw

# ==============================================================================
# PREDICTION ENGINE
# ==============================================================================
def analyze_prediction(history_list: list, next_period: str, consec_losses: int, win_streak: int) -> dict:
    nums = []
    for item in history_list[:80]:
        try:
            n = int(item.get("number"))
            if 0 <= n <= 9: nums.append(n)
        except: continue
    types = ["BIG" if n >= 5 else "SMALL" for n in nums]

    if len(types) < 5:
        side = "BIG" if (not types or types[0] == "SMALL") else "SMALL"
        confidence = 89
    else:
        scores = {"BIG": 0.0, "SMALL": 0.0}
        for idx, t in enumerate(types[:24]):
            scores[t] += ((0.82 ** idx) * 1.6 if idx < 8 else 0.0) + (0.91 ** idx) * 1.1

        pat2 = (types[1], types[0])
        trans2 = Counter()
        for i in range(1, len(types) - 2):
            if (types[i + 1], types[i]) == pat2: trans2[types[i - 1]] += 1
        if sum(trans2.values()) >= 2:
            total2 = sum(trans2.values())
            scores["BIG"] += (trans2["BIG"] / total2) * 14.0
            scores["SMALL"] += (trans2["SMALL"] / total2) * 14.0

        pat3 = (types[2], types[1], types[0])
        trans3 = Counter()
        for i in range(1, len(types) - 3):
            if (types[i + 2], types[i + 1], types[i]) == pat3: trans3[types[i - 1]] += 1
        if sum(trans3.values()) >= 1:
            total3 = sum(trans3.values())
            scores["BIG"] += (trans3["BIG"] / total3) * 16.0
            scores["SMALL"] += (trans3["SMALL"] / total3) * 16.0

        last = types[0]
        opp = "SMALL" if last == "BIG" else "BIG"
        current_streak = 1
        for t in types[1:]:
            if t == last: current_streak += 1
            else: break

        is_alt4 = (types[0] != types[1]) and (types[1] != types[2]) and (types[2] != types[3])
        is_alt3 = (types[0] != types[1]) and (types[1] != types[2])
        is_double_pair = (len(types) >= 4 and types[0] == types[1] and types[1] != types[2] and types[2] == types[3])

        if current_streak >= 6: scores[opp] += 15.0
        elif current_streak == 5: scores[opp] += 10.5; scores[last] += 3.0
        elif current_streak in (3, 4): scores[last] += 11.5
        elif is_alt4: scores[opp] += 13.0
        elif is_double_pair: scores[opp] += 11.0
        elif is_alt3: scores[opp] += 7.5
        else: scores[last] += 4.5

        win30 = types[:30]
        big_ratio = win30.count("BIG") / len(win30)
        if big_ratio >= 0.67: scores["SMALL"] += (big_ratio - 0.5) * 26.0
        elif big_ratio <= 0.33: scores["BIG"] += (0.5 - big_ratio) * 26.0

        avg_num_recent = sum(nums[:6]) / min(6, len(nums))
        if avg_num_recent >= 6.2: scores["SMALL"] += 5.5
        elif avg_num_recent <= 2.8: scores["BIG"] += 5.5

        if consec_losses == 1:
            recent6_big = types[:6].count("BIG")
            if recent6_big >= 4: scores["BIG"] += 9.0
            elif recent6_big <= 2: scores["SMALL"] += 9.0
        elif consec_losses >= 2:
            recent5_big = types[:5].count("BIG")
            if recent5_big >= 3: scores["BIG"] += 13.0
            else: scores["SMALL"] += 13.0

        side = "BIG" if scores["BIG"] >= scores["SMALL"] else "SMALL"
        total_s = max(1.0, scores["BIG"] + scores["SMALL"])
        edge = abs(scores["BIG"] - scores["SMALL"]) / total_s
        confidence = max(89, min(98, round(89 + edge * 28)))

    primary_pool = [5, 6, 7, 8, 9] if side == "BIG" else [0, 1, 2, 3, 4]
    secondary_pool = [0, 1, 2, 3, 4] if side == "BIG" else [5, 6, 7, 8, 9]
    tail = int(next_period[-1]) if next_period and next_period[-1].isdigit() else 5

    freq12, freq35, freq70 = Counter(nums[:12]), Counter(nums[:35]), Counter(nums[:70])
    last_seen = {}
    for idx, n in enumerate(nums):
        if n not in last_seen: last_seen[n] = idx

    follow_counts = Counter()
    if nums:
        latest_digit = nums[0]
        for i in range(1, len(nums) - 1):
            if nums[i + 1] == latest_digit: follow_counts[nums[i]] += 1

    recent_even = sum(1 for n in nums[:8] if n % 2 == 0)
    prefer_odd = recent_even >= 5
    jackpot_mode = (win_streak >= 2 and consec_losses == 0)

    def score_number(n: int, is_primary: bool) -> float:
        gap = last_seen.get(n, 30)
        sc = freq12[n] * 6.5 + freq35[n] * 3.0 + freq70[n] * 1.2 + follow_counts[n] * 8.0
        if jackpot_mode: sc += 26.0 if 6 <= gap <= 16 else (gap * 1.5)
        else:
            if 3 <= gap <= 9: sc += 24.0
            elif gap in (2, 10, 11): sc += 15.0
            elif gap == 1: sc += 5.0
            else: sc += 11.0
        if not is_primary:
            is_odd = (n % 2 != 0)
            if (prefer_odd and is_odd) or (not prefer_odd and not is_odd): sc += 7.5
        sc += ((n + tail) % 5) * 0.35
        return sc

    p_ranked = sorted(primary_pool, key=lambda x: score_number(x, True), reverse=True)
    s_ranked = sorted(secondary_pool, key=lambda x: score_number(x, False), reverse=True)
    n1 = p_ranked[0]
    n2 = s_ranked[0] if s_ranked[0] != n1 else s_ranked[1]

    return {"period": next_period, "side": side, "n1": n1, "n2": n2, "confidence": confidence}

# ==============================================================================
# API POLLER
# ==============================================================================
async def shared_api_poller():
    global latest_history_cache
    last_log_msg = ""
    while True:
        try:
            if http_session and not http_session.closed:
                ts = int(datetime.now().timestamp() * 1000)
                headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://draw.ar-lottery01.com/"}
                async with http_session.get(f"{API_URL}?t={ts}", headers=headers, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        lst = (data or {}).get("data", {}).get("list")
                        if isinstance(lst, list) and len(lst) > 0:
                            async with cache_lock:
                                latest_history_cache = lst
                            if last_log_msg != "OK":
                                logger.info(f"✅ API connected! Latest issue: {lst[0].get('issueNumber')}")
                                last_log_msg = "OK"
                        else:
                            msg = f"EMPTY_LIST: {str(data)[:180]}"
                            if msg != last_log_msg: logger.warning(msg); last_log_msg = msg
                    else:
                        msg = f"HTTP_{resp.status}"
                        if msg != last_log_msg: logger.warning(f"API status {resp.status}"); last_log_msg = msg
        except asyncio.CancelledError: break
        except Exception as e:
            msg = f"ERR: {type(e).__name__}: {e}"
            if msg != last_log_msg: logger.warning(f"API fetch failed -> {msg}"); last_log_msg = msg
        await asyncio.sleep(1)

async def get_cached_history() -> list:
    async with cache_lock: return list(latest_history_cache)

async def send_sticker(bot, chat_id, key: str):
    fid = STICKERS.get(key)
    if not fid: return
    try:
        await bot.send_sticker(chat_id=chat_id, sticker=fid)
        logger.info(f"✅ Sent sticker: {key} to {chat_id}")
    except Exception as e:
        logger.error(f"❌ Sticker error ({key}) -> {chat_id}: {e}")

async def post_prediction(bot, chat_id, pred: dict, step: int):
    short_p = pred["period"][-4:]
    level_tag = f"  |  ⚡ LEVEL {step}" if step > 1 else ""
    text = f"‼️ <b>PERIOD NO - {short_p}</b>{level_tag}\n\n📈 <b>{pred['side']}</b>  ➔  <b>{pred['n1']} , {pred['n2']}</b>\n🎯 <i>Accuracy Index: {pred.get('confidence', 92)}%</i>"
    try:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
        logger.info(f"✅ Sent prediction: {pred['period']} to {chat_id}")
    except Exception as e:
        logger.error(f"❌ Prediction send error -> {chat_id}: {e}")

# ==============================================================================
# SESSION START & LOOP (NO SILENT FAILURES)
# ==============================================================================
async def start_channel_session(app: Application, ch_key: str):
    if ch_key not in channels_db: return
    async with _lock_for(ch_key):
        cfg, rt = channels_db[ch_key], runtime_state[ch_key]
        if cfg.get("running"): return

        cfg["running"] = True
        rt.update({"active_pred": None, "wins": 0, "losses": 0, "jackpots": 0, "streak": 0, "consec_losses": 0, "total_sent": 0})
        save_runtime_state()
        chat_id = cfg["chat_id"]

        logger.info(f"🚀 Starting session for {ch_key}")
        await send_sticker(app.bot, chat_id, "section_start")
        await asyncio.sleep(1.0)
        await send_sticker(app.bot, chat_id, "level_chart")
        await asyncio.sleep(1.0)

        if rt["task"] is None or rt["task"].done():
            rt["task"] = asyncio.create_task(channel_prediction_loop(app, ch_key))

async def stop_channel_session(app: Application, ch_key: str, send_close_sticker: bool = True):
    if ch_key not in channels_db: return
    async with _lock_for(ch_key):
        cfg, rt = channels_db[ch_key], runtime_state[ch_key]
        was_running = cfg.get("running", False)
        cfg["running"] = False
        rt["active_pred"] = None
        save_runtime_state()

        task = rt.get("task")
        rt["task"] = None
        if task and not task.done():
            task.cancel()
            try: await task
            except: pass
        if was_running and send_close_sticker:
            await send_sticker(app.bot, cfg["chat_id"], "section_close")

async def channel_prediction_loop(app: Application, ch_key: str):
    cfg, rt = channels_db[ch_key], runtime_state[ch_key]
    chat_id = cfg["chat_id"]
    error_streak = 0

    logger.info(f"🔄 Loop started for {ch_key}")
    while cfg.get("running"):
        try:
            # 1. API Check
            lst = await get_cached_history()
            if not lst:
                logger.warning(f"⏳ Waiting for API data ({ch_key})...")
                await asyncio.sleep(2)
                continue

            # 2. Resolve Active
            active = rt["active_pred"]
            if active:
                hit = next((x for x in lst if str(x.get("issueNumber")) == active["period"]), None)
                if hit is None:
                    await asyncio.sleep(1)
                    continue

                if active["period"] not in rt["resolved_periods"]:
                    rt["resolved_periods"].add(active["period"])
                    num = int(hit["number"])
                    actual_side = "BIG" if num >= 5 else "SMALL"

                    if num == active["n1"] or num == active["n2"]:
                        rt["jackpots"] += 1; rt["wins"] += 1; rt["streak"] += 1; rt["consec_losses"] = 0
                        await send_sticker(app.bot, chat_id, "jackpot")
                    elif actual_side == active["side"]:
                        rt["wins"] += 1; rt["streak"] += 1; rt["consec_losses"] = 0
                        await send_sticker(app.bot, chat_id, "win")
                    else:
                        rt["losses"] += 1; rt["streak"] = 0; rt["consec_losses"] += 1
                        await app.bot.send_message(chat_id=chat_id, text=f"⚠️ <b>LOSS — NEXT LEVEL {rt['consec_losses'] + 1} MAINTAIN KAREIN</b>", parse_mode="HTML")

                    rt["active_pred"] = None
                    save_runtime_state()
                    await asyncio.sleep(1) # Small gap before next prediction

            # 3. Post Next Prediction
            if cfg.get("running") and rt["active_pred"] is None:
                latest_issue = str(lst[0]["issueNumber"])
                next_period = str(int(latest_issue) + 1)
                if next_period in rt["posted_periods"]:
                    await asyncio.sleep(1)
                    continue

                pred = analyze_prediction(lst, next_period, rt["consec_losses"], rt["streak"])
                rt["active_pred"] = pred
                rt["posted_periods"].add(next_period)
                rt["total_sent"] += 1

                await post_prediction(app.bot, chat_id, pred, rt["consec_losses"] + 1)
                save_runtime_state()

            error_streak = 0
        except asyncio.CancelledError:
            break
        except Exception as e:
            error_streak += 1
            logger.error(f"❌ Loop error ({ch_key}): {e}\n{traceback.format_exc()}")
            if error_streak >= 5:
                logger.error("Too many errors, stopping session.")
                await stop_channel_session(app, ch_key, send_close_sticker=False)
                return
        await asyncio.sleep(1)

# ==============================================================================
# SCHEDULER & UI (Keep exactly as before, it was working)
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
                if not cfg.get("running") and hhmm in cfg.get("schedules", []) and day_slot not in rt["triggered_slots"]:
                    rt["triggered_slots"].add(day_slot)
                    asyncio.create_task(start_channel_session(app, ch_key))
        except Exception as e:
            logger.error(f"Scheduler error: {e}")
        await asyncio.sleep(3)

def build_dashboard_text() -> str:
    active_count = sum(1 for c in channels_db.values() if c.get("running"))
    return f"🔥 <b>CONTROL PANEL</b>\n🟢 Live: {active_count}\nTotal: {len(channels_db)}"

def build_dashboard_kb() -> InlineKeyboardMarkup:
    rows = []
    for ch_key, cfg in channels_db.items():
        rows.append([InlineKeyboardButton(f"{'🟢' if cfg.get('running') else '🔴'} {cfg.get('title')}", callback_data=f"ch_open|{ch_key}")])
    rows.append([InlineKeyboardButton("➕ Add Channel", callback_data="ch_add")])
    rows.append([InlineKeyboardButton("▶️ Start All", callback_data="all_start"), InlineKeyboardButton("⏹ Stop All", callback_data="all_stop")])
    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data="dash_home")])
    return InlineKeyboardMarkup(rows)

def build_channel_panel_text(ch_key: str) -> str:
    cfg, rt = channels_db[ch_key], runtime_state[ch_key]
    sched_text = ", ".join(f"<code>{t}</code>" for t in sorted(cfg.get("schedules", []))) or "<i>None</i>"
    return f"📡 <b>{cfg.get('title')}</b>\nStatus: {'🟢 RUNNING' if cfg.get('running') else '🔴 STOPPED'}\nSchedules: {sched_text}\nWins: {rt['wins']} | Loss: {rt['losses']}"

def build_channel_panel_kb(ch_key: str) -> InlineKeyboardMarkup:
    running = channels_db[ch_key].get("running", False)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⏹ Stop" if running else "▶️ Start", callback_data=f"ch_stop|{ch_key}" if running else f"ch_start|{ch_key}")],
        [InlineKeyboardButton("⏰ Schedules", callback_data=f"tm_pick_hr|{ch_key}"), InlineKeyboardButton("🗑 Manage", callback_data=f"tm_manage|{ch_key}")],
        [InlineKeyboardButton("🗑 Remove", callback_data=f"ch_del|{ch_key}"), InlineKeyboardButton("⬅️ Back", callback_data="dash_home")]
    ])

def build_hour_picker_kb(ch_key: str) -> InlineKeyboardMarkup:
    rows, row = [], []
    for h in range(24):
        row.append(InlineKeyboardButton(f"{h:02d}:00", callback_data=f"tm_hr|{ch_key}|{h:02d}"))
        if len(row) == 4: rows.append(row); row = []
    if row: rows.append(row)
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data=f"ch_open|{ch_key}")])
    return InlineKeyboardMarkup(rows)

def build_minute_picker_kb(ch_key: str, hh: str) -> InlineKeyboardMarkup:
    rows, row = [], []
    for mm in ["00","05","10","15","20","25","30","35","40","45","50","55"]:
        row.append(InlineKeyboardButton(f"🕒 {hh}:{mm}", callback_data=f"tm_save|{ch_key}|{hh}:{mm}"))
        if len(row) == 3: rows.append(row); row = []
    if row: rows.append(row)
    rows.append([InlineKeyboardButton("⬅️ Change Hour", callback_data=f"tm_pick_hr|{ch_key}")])
    return InlineKeyboardMarkup(rows)

def build_manage_times_kb(ch_key: str) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(f"❌ Delete {t}", callback_data=f"tm_del|{ch_key}|{t}")] for t in sorted(channels_db[ch_key].get("schedules", []))]
    rows.append([InlineKeyboardButton("➕ Add Time", callback_data=f"tm_pick_hr|{ch_key}")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data=f"ch_open|{ch_key}")])
    return InlineKeyboardMarkup(rows)

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): return
    await update.message.reply_text(build_dashboard_text(), parse_mode="HTML", reply_markup=build_dashboard_kb())

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not is_admin(update): return
    await query.answer()
    parts = query.data.split("|")
    action = parts[0]

    if action == "dash_home":
        await query.edit_message_text(build_dashboard_text(), parse_mode="HTML", reply_markup=build_dashboard_kb())
    elif action == "ch_add":
        await query.edit_message_text("Send channel link or @username:")
    elif action == "ch_open":
        await query.edit_message_text(build_channel_panel_text(parts[1]), parse_mode="HTML", reply_markup=build_channel_panel_kb(parts[1]))
    elif action == "ch_start":
        asyncio.create_task(start_channel_session(context.application, parts[1]))
        await asyncio.sleep(0.5)
        await query.edit_message_text(build_channel_panel_text(parts[1]), parse_mode="HTML", reply_markup=build_channel_panel_kb(parts[1]))
    elif action == "ch_stop":
        asyncio.create_task(stop_channel_session(context.application, parts[1]))
        await asyncio.sleep(0.5)
        await query.edit_message_text(build_channel_panel_text(parts[1]), parse_mode="HTML", reply_markup=build_channel_panel_kb(parts[1]))
    elif action == "ch_del":
        await stop_channel_session(context.application, parts[1], False)
        del channels_db[parts[1]]
        save_channels()
        await query.edit_message_text("Deleted", reply_markup=build_dashboard_kb())
    elif action == "tm_pick_hr":
        await query.edit_message_text("Select Hour:", reply_markup=build_hour_picker_kb(parts[1]))
    elif action == "tm_hr":
        await query.edit_message_text("Select Minute:", reply_markup=build_minute_picker_kb(parts[1], parts[2]))
    elif action == "tm_save":
        scheds = channels_db[parts[1]].setdefault("schedules", [])
        if parts[2] not in scheds: scheds.append(parts[2]); save_channels()
        await query.edit_message_text("Saved!", reply_markup=build_channel_panel_kb(parts[1]))
    elif action == "tm_manage":
        await query.edit_message_text("Manage:", reply_markup=build_manage_times_kb(parts[1]))
    elif action == "tm_del":
        channels_db[parts[1]]["schedules"].remove(parts[2])
        save_channels()
        await query.edit_message_text("Deleted", reply_markup=build_manage_times_kb(parts[1]))
    elif action == "all_start":
        for k in channels_db: asyncio.create_task(start_channel_session(context.application, k))
        await asyncio.sleep(1)
        await query.edit_message_text("Started All", reply_markup=build_dashboard_kb())
    elif action == "all_stop":
        for k in channels_db: asyncio.create_task(stop_channel_session(context.application, k))
        await asyncio.sleep(1)
        await query.edit_message_text("Stopped All", reply_markup=build_dashboard_kb())

async def on_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update): return
    target = normalize_channel(update.message.text)
    if not target: return
    try:
        chat = await context.bot.get_chat(target)
        channels_db[str(chat.id)] = {"chat_id": chat.id, "title": chat.title, "schedules": [], "running": False}
        ensure_runtime(str(chat.id))
        save_channels()
        await update.message.reply_text("Added!", reply_markup=build_dashboard_kb())
    except Exception as e:
        await update.message.reply_text(f"Error: {e}")

async def run_all():
    global http_session
    load_channels()
    http_session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=20))
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text_message))

    web_app = web.Application()
    web_app.router.add_get("/", lambda r: web.Response(text="OK"))
    runner = web.AppRunner(web_app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()

    asyncio.create_task(shared_api_poller())
    asyncio.create_task(scheduler_watcher(app))

    await app.initialize()
    await app.start()
    await app.updater.start_polling(drop_pending_updates=True)

    try:
        while True: await asyncio.sleep(3600)
    finally:
        for k in list(channels_db.keys()): await stop_channel_session(app, k, False)
        await app.updater.stop()
        await app.stop()
        await runner.cleanup()
        await http_session.close()

if __name__ == "__main__":
    asyncio.run(run_all())
