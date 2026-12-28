import asyncio
import base64
import hashlib
import logging
import os
import time

from cryptography.fernet import Fernet
from motor.motor_asyncio import AsyncIOMotorClient
from telegram import Bot, InlineKeyboardButton as Btn, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from tickerall import Tickerall

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # tokenlar loglarda chiqmasin
log = logging.getLogger("platform")

# ----------------------------- SOZLAMALAR -----------------------------
MASTER_TOKEN = os.environ["TELEGRAM_TOKEN"]
TICKERALL_API_KEY = os.environ["TICKERALL_API_KEY"]
MONGO_URL = os.environ["MONGO_URL"]
ENC_SECRET = os.environ["ENC_SECRET"]  # uzun tasodifiy matn, yo'qotmang!

SYMBOL = os.getenv("SYMBOL", "XAUUSDm")
TIMEFRAME = os.getenv("TIMEFRAME", "M15")  # M5, M15, M30, H1, H4
MAX_VOLUME = float(os.getenv("MAX_VOLUME", "0.1"))  # eng katta ruxsat etilgan lot
MIN_VOLUME = 0.01
VOLUME = min(float(os.getenv("VOLUME", "0.01")), MAX_VOLUME)  # standart lot
NUM_TRADES = int(os.getenv("NUM_TRADES", "3"))  # bitta signalda nechta savdo
FAST = int(os.getenv("EMA_FAST", "9"))
SLOW = int(os.getenv("EMA_SLOW", "21"))
TREND = int(os.getenv("TREND_EMA", "100"))  # katta trend filtri
RSI_MAX = float(os.getenv("RSI_MAX", "70"))  # BUY faqat RSI shundan past bo'lsa
RSI_MIN = float(os.getenv("RSI_MIN", "30"))  # SELL faqat RSI shundan baland bo'lsa
SL_PCT = float(os.getenv("SL_PCT", "0.3"))
TP_PCT = float(os.getenv("TP_PCT", "0.6"))
DIGITS = int(os.getenv("DIGITS", "2"))
CHECK_SECONDS = int(os.getenv("CHECK_SECONDS", "60"))
BE_TRIGGER_PCT = float(os.getenv("BE_TRIGGER_PCT", "0.15"))  # shuncha foydada SL kirishga ko'chadi
TRAIL_PCT = float(os.getenv("TRAIL_PCT", "0.15"))  # SL narxdan shuncha ortda yuradi
DAILY_LOSS_PCT = float(os.getenv("DAILY_LOSS_PCT", "3"))  # kunlik zarar chegarasi (0 = o'chiq)
TARGET_USD = float(os.getenv("TARGET_USD", "0"))  # standart foyda maqsadi, dollarda (0 = o'chiq)
LOSS_USD = float(os.getenv("LOSS_USD", "0"))  # standart zarar chegarasi, dollarda (0 = o'chiq)

TF_MIN = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240}
HOURS = int(os.getenv("CANDLE_HOURS", "0")) or max(
    24, int(TREND * 1.6 * TF_MIN.get(TIMEFRAME, 15) / 60) + 2
)

db = AsyncIOMotorClient(MONGO_URL)["tradingplatform"]["bots"]
tk = Tickerall(api_key=TICKERALL_API_KEY)
fernet = Fernet(base64.urlsafe_b64encode(hashlib.sha256(ENC_SECRET.encode()).digest()))
children = {}  # owner_id -> Application
_last = {}  # uid -> oxirgi tahlil qilingan sham vaqti
_day = {}  # uid -> (sana, kun boshidagi equity)
_moved = set()
_analysis = {}  # uid -> oxirgi tahlil matni
_logged_attrs = False


def enc(s):
    return fernet.encrypt(s.encode()).decode()


def dec(s):
    return fernet.decrypt(s.encode()).decode()


# ----------------------------- KO'RSATKICHLAR -----------------------------
def ema(values, period):
    k = 2 / (period + 1)
    e = values[0]
    out = [e]
    for v in values[1:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def rsi(values, period=14):
    if len(values) <= period:
        return 50.0
    gains = losses = 0.0
    for i in range(1, period + 1):
        d = values[i] - values[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    ag, al = gains / period, losses / period
    for i in range(period + 1, len(values)):
        d = values[i] - values[i - 1]
        ag = (ag * (period - 1) + max(d, 0)) / period
        al = (al * (period - 1) + max(-d, 0)) / period
    if al == 0:
        return 100.0
    return 100 - 100 / (1 + ag / al)


# ----------------------------- YORDAMCHI -----------------------------
async def get_user(uid):
    return await db.find_one({"_id": uid})


async def save(uid, **fields):
    await db.update_one({"_id": uid}, {"$set": fields})


async def get_detail(aid):
    """Hisob ma'lumotini oladi; ulanish uzilgan bo'lsa qayta ulanishga urinadi."""
    try:
        return await asyncio.to_thread(tk.accounts.get, aid)
    except Exception:
        await asyncio.to_thread(tk.accounts.reconnect, aid)
        return await asyncio.to_thread(tk.accounts.get, aid)


async def safe_close(aid, ticket):
    """Pozitsiyani yopadi. U allaqachon yopilgan bo'lsa (SL/TP yoki oldingi qadam), xato bermaydi."""
    try:
        await asyncio.to_thread(tk.positions.close, aid, ticket=ticket)
    except Exception as e:
        if "TICKET_NOT_FOUND" in str(e):
            return
        raise


def user_lot(u):
    try:
        lot = float(u.get("lot", VOLUME))
    except (TypeError, ValueError):
        lot = VOLUME
    return round(min(max(lot, MIN_VOLUME), MAX_VOLUME), 2)


def user_target(u):
    try:
        return max(float(u.get("target", TARGET_USD)), 0.0)
    except (TypeError, ValueError):
        return 0.0


def target_txt(u):
    t = user_target(u)
    return f"{t}$ (har bir savdo)" if t > 0 else "o'chiq"


def user_loss(u):
    try:
        return max(float(u.get("loss", LOSS_USD)), 0.0)
    except (TypeError, ValueError):
        return 0.0


def loss_txt(u):
    t = user_loss(u)
    return f"-{t}$ (har bir savdo)" if t > 0 else "o'chiq"


def pos_entry(p):
    for n in ("open_price", "price_open", "entry_price", "price"):
        v = getattr(p, n, None)
        if v:
            return float(v)
    return None


# ----------------------------- FOYDANI HIMOYA QILISH -----------------------------
async def manage_positions(aid, uid, positions, price):
    """Breakeven va trailing stop."""
    global _logged_attrs
    for p in positions:
        if p.symbol != SYMBOL:
            continue
        if not _logged_attrs:
            log.info("pozitsiya maydonlari: %s", [a for a in dir(p) if not a.startswith("_")])
            _logged_attrs = True
        entry = pos_entry(p)
        if entry is None:
            continue
        sl = float(getattr(p, "stop_loss", 0) or 0)
        step = price * 0.0002
        if "BUY" in str(p.side).upper():
            if price < entry * (1 + BE_TRIGGER_PCT / 100):
                continue
            new_sl = round(max(entry, price * (1 - TRAIL_PCT / 100)), DIGITS)
            if new_sl >= price or (sl != 0 and new_sl - sl < step):
                continue
        else:
            if price > entry * (1 - BE_TRIGGER_PCT / 100):
                continue
            new_sl = round(min(entry, price * (1 + TRAIL_PCT / 100)), DIGITS)
            if new_sl <= price or (sl != 0 and sl - new_sl < step):
                continue
        await asyncio.to_thread(tk.positions.modify, aid, ticket=p.ticket, stop_loss=new_sl)
        if p.ticket not in _moved:
            _moved.add(p.ticket)
            app = children.get(uid)
            if app:
                await app.bot.send_message(uid, f"🔒 SL ko'chirildi: {new_sl} (foyda himoyalandi)")


async def check_daily_loss(aid, uid, detail):
    equity = getattr(detail, "equity", None)
    if equity is None or DAILY_LOSS_PCT <= 0:
        return False
    equity = float(equity)
    day = time.strftime("%Y-%m-%d", time.gmtime())
    st = _day.get(uid)
    if not st or st[0] != day:
        _day[uid] = (day, equity)
        return False
    if equity < st[1] * (1 - DAILY_LOSS_PCT / 100):
        for p in detail.positions:
            if p.symbol == SYMBOL:
                await safe_close(aid, p.ticket)
        await save(uid, trading=False)
        app = children.get(uid)
        if app:
            await app.bot.send_message(
                uid,
                f"🛑 Kunlik zarar chegarasi ({DAILY_LOSS_PCT}%) oshdi. "
                "Savdolar yopildi va bot to'xtatildi.",
            )
        return True
    return False


# ----------------------------- TAHLIL VA SAVDO -----------------------------
async def run_strategy(u):
    uid, mode = u["_id"], u["mode"]
    aid = u["accounts"][mode]["id"]

    detail = await get_detail(aid)
    if await check_daily_loss(aid, uid, detail):
        return

    bars = await asyncio.to_thread(
        tk.candles.get, aid, symbol=SYMBOL, hours=HOURS, timeframe=TIMEFRAME
    )
    bars = sorted(bars, key=lambda c: c.timestamp)
    if len(bars) < 3:
        return
    price = float(bars[-1].close)  # joriy narxga yaqin qiymat
    await manage_positions(aid, uid, list(detail.positions), price)

    max_loss = user_loss(u)
    if max_loss > 0:
        for p in detail.positions:
            if p.symbol != SYMBOL:
                continue
            profit = float(getattr(p, "profit", 0) or 0)
            if profit <= -max_loss:
                await safe_close(aid, p.ticket)
                app = children.get(uid)
                if app:
                    await app.bot.send_message(
                        uid,
                        f"🔻 Zarar bilan yopildi: {round(profit, 2)}$ "
                        f"(chegara -{max_loss}$)",
                    )

    target = user_target(u)
    if target > 0:
        for p in detail.positions:
            if p.symbol != SYMBOL:
                continue
            profit = float(getattr(p, "profit", 0) or 0)
            if profit >= target:
                await safe_close(aid, p.ticket)
                app = children.get(uid)
                if app:
                    await app.bot.send_message(
                        uid, f"💰 Foyda bilan yopildi: +{round(profit, 2)}$"
                    )

    closed = bars[:-1]  # oxirgi sham hali yopilmagan
    t = closed[-1].timestamp
    if _last.get(uid) == t:
        return  # bu shamni allaqachon tahlil qilganmiz
    _last[uid] = t

    closes = [float(c.close) for c in closed]
    if len(closes) < max(SLOW, TREND) + 5:
        _analysis[uid] = f"Ma'lumot yetarli emas ({len(closes)} ta sham)"
        return

    fast, slow, trend = ema(closes, FAST), ema(closes, SLOW), ema(closes, TREND)
    rsi_v = rsi(closes)
    trend_up = closes[-1] > trend[-1]
    cross_up = fast[-2] <= slow[-2] and fast[-1] > slow[-1]
    cross_down = fast[-2] >= slow[-2] and fast[-1] < slow[-1]

    side = None
    if cross_up and trend_up and rsi_v < RSI_MAX:
        side = "BUY"
    elif cross_down and not trend_up and rsi_v > RSI_MIN:
        side = "SELL"

    _analysis[uid] = (
        f"EMA{FAST}/{EMA_TXT(fast, slow)}, trend {'⬆️ ko`tarilish' if trend_up else '⬇️ tushish'}, "
        f"RSI {rsi_v:.0f}, signal: {side or 'yo`q (kutyapmiz)'}"
    )
    if not side:
        return

    for p in detail.positions:
        if p.symbol == SYMBOL:
            await safe_close(aid, p.ticket)

    e = price
    if side == "BUY":
        sl = round(e * (1 - SL_PCT / 100), DIGITS)
        tp = round(e * (1 + TP_PCT / 100), DIGITS)
    else:
        sl = round(e * (1 + SL_PCT / 100), DIGITS)
        tp = round(e * (1 - TP_PCT / 100), DIGITS)
    lot = user_lot(u)
    placed = 0
    for _ in range(NUM_TRADES):
        await asyncio.to_thread(
            tk.orders.place,
            aid,
            type="market",
            symbol=SYMBOL,
            side=side,
            volume=lot,
            stop_loss=sl,
            take_profit=tp,
        )
        placed += 1
    app = children.get(uid)
    if app:
        await app.bot.send_message(
            uid,
            f"✅ {side} {SYMBOL} {lot} lot x {placed} ({mode.upper()})\n"
            f"Taxminiy narx: {e}\nSL: {sl}\nTP: {tp}\n"
            f"Sabab: {_analysis[uid]}",
        )


def EMA_TXT(fast, slow):
    return f"{SLOW} {'yuqorida' if fast[-1] > slow[-1] else 'pastda'}"


async def strategy_loop():
    while True:
        await asyncio.sleep(CHECK_SECONDS)
        try:
            async for u in db.find({"trading": True}):
                try:
                    await run_strategy(u)
                except Exception as e:
                    log.exception("strategiya xatosi")
                    await save(u["_id"], trading=False)
                    app = children.get(u["_id"])
                    if app:
                        await app.bot.send_message(
                            u["_id"],
                            f"⚠️ Xato, savdo to'xtatildi: {e}\n"
                            "Hisobni qayta ulash kerak bo'lishi mumkin.",
                        )
        except Exception:
            log.exception("loop xatosi")


# ----------------------------- FOYDALANUVCHI BOTI -----------------------------
def kb(u):
    return InlineKeyboardMarkup(
        [
            [
                Btn("▶️ Boshlash", callback_data="on"),
                Btn("⏹ To'xtatish", callback_data="off"),
            ],
            [
                Btn("📊 Holat", callback_data="status"),
                Btn(f"🔁 Rejim: {u['mode'].upper()}", callback_data="switch"),
            ],
            [
                Btn("➕ Demo ulash", callback_data="link_demo"),
                Btn("➕ Real ulash", callback_data="link_real"),
            ],
            [Btn(f"🎚 Lot: {user_lot(u)}", callback_data="lot")],
            [Btn("🎯 Foyda maqsadi", callback_data="target")],
            [Btn("🔻 Zarar chegarasi", callback_data="loss")],
            [Btn("🗑 Hisobni uzish", callback_data="unlink")],
        ]
    )


def menu_text(u):
    acc = u["accounts"].get(u["mode"])
    holat = "🟢 ISHLAYAPTI" if u["trading"] else "🔴 TO'XTATILGAN"
    return (
        f"MT5 bot · {SYMBOL} · {TIMEFRAME} · {user_lot(u)} lot x {NUM_TRADES}\n"
        f"Tahlil: EMA{FAST}/{SLOW} + trend EMA{TREND} + RSI\n"
        f"SL {SL_PCT}% · TP {TP_PCT}% · kunlik chegara {DAILY_LOSS_PCT}%\n"
        f"Foyda maqsadi: {target_txt(u)}\n"
        f"Zarar chegarasi: {loss_txt(u)}\n"
        f"Rejim: {u['mode'].upper()}\n"
        f"Hisob: {acc['login'] if acc else 'ulanmagan'}\nHolat: {holat}"
    )


async def show(q, text, markup=None):
    try:
        await q.edit_message_text(text, reply_markup=markup)
    except Exception:
        pass


async def c_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = context.application.bot_data["owner"]
    if update.effective_user.id != uid:
        return
    u = await get_user(uid)
    await update.message.reply_text(menu_text(u), reply_markup=kb(u))


async def c_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = context.application.bot_data["owner"]
    await q.answer()
    if q.from_user.id != uid:
        return
    u = await get_user(uid)
    d, extra = q.data, ""
    try:
        if d == "on":
            if u["mode"] == "real":
                await show(
                    q,
                    "⚠️ REAL hisobda savdo boshlanadi. Haqiqiy pul xavf ostida, "
                    "zarar bo'lishi mumkin va foyda kafolatlanmaydi. Davom etasizmi?",
                    InlineKeyboardMarkup(
                        [[Btn("Ha, boshlash", callback_data="on_ok"), Btn("Bekor", callback_data="cancel")]]
                    ),
                )
                return
            d = "on_ok"
        if d == "on_ok":
            acc = u["accounts"].get(u["mode"])
            if not acc:
                raise RuntimeError("Avval hisobni ulang")
            await get_detail(acc["id"])  # ulanishni tekshiradi (kerak bo'lsa qayta ulaydi)
            await save(uid, trading=True)
            _last.pop(uid, None)
            _day.pop(uid, None)
        elif d == "off":
            await save(uid, trading=False)
        elif d == "status":
            acc = u["accounts"].get(u["mode"])
            if not acc:
                raise RuntimeError("Avval hisobni ulang")
            detail = await get_detail(acc["id"])
            pos = list(detail.positions)
            pnl = sum(getattr(p, "profit", 0) or 0 for p in pos)
            extra = (
                f"\n\nBalans: {getattr(detail, 'balance', '?')}"
                f"\nEquity: {getattr(detail, 'equity', '?')}"
                f"\nOchiq pozitsiyalar: {len(pos)} (P/L: {round(pnl, 2)})"
                f"\n\nOxirgi tahlil: {_analysis.get(uid, 'hali yo`q')}"
            )
        elif d == "switch":
            new = "real" if u["mode"] == "demo" else "demo"
            if new not in u["accounts"]:
                extra = f"\n\n⚠️ Avval {new} hisobni ulang."
            else:
                await save(uid, mode=new, trading=False)
        elif d == "loss":
            context.user_data["link"] = {"mode": None, "step": "loss"}
            await show(
                q,
                "Har bir savdo necha dollar zararga yetganda yopilsin? Dollarda yozing "
                "(masalan 2). O'chirish uchun 0 yozing.\n"
                "Eslatma: bot narxni har bir necha soniyada tekshiradi, shuning uchun "
                "narx tez harakat qilsa, zarar chegaradan ko'proq bo'lishi mumkin.",
            )
            return
        elif d == "target":
            context.user_data["link"] = {"mode": None, "step": "target"}
            await show(
                q,
                "Har bir savdo necha dollar foydaga yetganda yopilsin? Dollarda yozing "
                "(masalan 1 yoki 5). O'chirish uchun 0 yozing.\n"
                "Eslatma: maqsadga yetmasa, savdo SL yoki TP ga qadar ochiq turadi.",
            )
            return
        elif d == "lot":
            context.user_data["link"] = {"mode": None, "step": "lot"}
            await show(
                q,
                f"Lot hajmini yozing ({MIN_VOLUME} dan {MAX_VOLUME} gacha, masalan 0.05).\n"
                "Katta lot katta foyda ham, katta zarar ham degani.",
            )
            return
        elif d == "link_demo":
            context.user_data["link"] = {"mode": "demo", "step": "login"}
            await show(q, "DEMO hisob login raqamini yozing (faqat raqam):")
            return
        elif d == "link_real":
            await show(
                q,
                "⚠️ REAL hisob ulanyapti. Parolingiz uchinchi tomon xizmatiga (TickerAll) "
                "uzatiladi va bot sizning hisobingizda savdo qiladi. Zarar uchun o'zingiz "
                "javobgarsiz. Davom etasizmi?",
                InlineKeyboardMarkup(
                    [[Btn("Roziman", callback_data="link_real_ok"), Btn("Bekor", callback_data="cancel")]]
                ),
            )
            return
        elif d == "link_real_ok":
            context.user_data["link"] = {"mode": "real", "step": "login"}
            await show(q, "REAL hisob login raqamini yozing (faqat raqam):")
            return
        elif d == "unlink":
            mode = u["mode"]
            acc = u["accounts"].get(mode)
            if acc:
                try:
                    await asyncio.to_thread(tk.sessions.stop_keep_alive, acc["id"])
                    await asyncio.to_thread(tk.accounts.remove, acc["id"])
                except Exception:
                    pass
                await save(uid, trading=False)
                await db.update_one({"_id": uid}, {"$unset": {f"accounts.{mode}": ""}})
                extra = f"\n\n✅ {mode.upper()} hisob uzildi."
    except Exception as e:
        await save(uid, trading=False)
        extra = f"\n\n⚠️ Xato: {e}"
    u = await get_user(uid)
    await show(q, menu_text(u) + extra, kb(u))


async def c_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = context.application.bot_data["owner"]
    link = context.user_data.get("link")
    if update.effective_user.id != uid or not link:
        return
    t = update.message.text.strip()
    if link["step"] == "loss":
        try:
            val = round(float(t.replace(",", ".")), 2)
        except ValueError:
            await update.message.reply_text("Dollarni raqam bilan yozing, masalan 2:")
            return
        if val < 0 or val > 10000:
            await update.message.reply_text("0 dan 10000 gacha raqam yozing:")
            return
        context.user_data.pop("link", None)
        await save(uid, loss=val)
        u = await get_user(uid)
        await update.message.reply_text(
            f"✅ Zarar chegarasi: {loss_txt(u)}\n\n" + menu_text(u), reply_markup=kb(u)
        )
        return
    if link["step"] == "target":
        try:
            val = round(float(t.replace(",", ".")), 2)
        except ValueError:
            await update.message.reply_text("Dollarni raqam bilan yozing, masalan 1 yoki 5:")
            return
        if val < 0 or val > 10000:
            await update.message.reply_text("0 dan 10000 gacha raqam yozing:")
            return
        context.user_data.pop("link", None)
        await save(uid, target=val)
        u = await get_user(uid)
        await update.message.reply_text(
            f"✅ Foyda maqsadi: {target_txt(u)}\n\n" + menu_text(u), reply_markup=kb(u)
        )
        return
    if link["step"] == "lot":
        try:
            lot = round(float(t.replace(",", ".")), 2)
        except ValueError:
            await update.message.reply_text("Lotni raqam bilan yozing, masalan 0.05:")
            return
        if lot < MIN_VOLUME or lot > MAX_VOLUME:
            await update.message.reply_text(
                f"Lot {MIN_VOLUME} dan {MAX_VOLUME} gacha bo'lishi kerak. Qayta yozing:"
            )
            return
        context.user_data.pop("link", None)
        await save(uid, lot=lot)
        u = await get_user(uid)
        await update.message.reply_text(
            f"✅ Lot {lot} qilib o'rnatildi.\n\n" + menu_text(u), reply_markup=kb(u)
        )
        return
    if link["step"] == "login":
        if not t.isdigit():
            await update.message.reply_text("Login faqat raqam bo'lishi kerak. Qayta yozing:")
            return
        link["login"], link["step"] = t, "server"
        await update.message.reply_text(
            "Server nomini yozing (Exness bergan nomni aynan, masalan Exness-MT5Trial7):"
        )
    elif link["step"] == "server":
        is_demo_server = "trial" in t.lower()
        if link["mode"] == "demo" and not is_demo_server:
            await update.message.reply_text(
                "Bu DEMO server emas (nomida 'Trial' bo'lishi kerak). Demo server nomini yozing:"
            )
            return
        if link["mode"] == "real" and is_demo_server:
            await update.message.reply_text("Bu DEMO server. REAL hisob server nomini yozing:")
            return
        link["server"], link["step"] = t, "password"
        await update.message.reply_text("Hisob parolini yozing. Xabaringiz darrov o'chiriladi:")
    elif link["step"] == "password":
        try:
            await update.message.delete()
        except Exception:
            pass
        context.user_data.pop("link", None)
        mode, login, server = link["mode"], link["login"], link["server"]
        await context.bot.send_message(uid, "⏳ Hisob ulanmoqda...")
        try:
            sess = await asyncio.to_thread(
                tk.sessions.keep_alive,
                broker="mt5",
                server=server,
                account=int(login),
                password=t,
            )
            await db.update_one(
                {"_id": uid},
                {
                    "$set": {
                        "mode": mode,
                        "trading": False,
                        f"accounts.{mode}": {
                            "id": sess.account_id,
                            "login": login,
                            "server": server,
                        },
                    }
                },
            )
            u = await get_user(uid)
            await context.bot.send_message(
                uid, "✅ Hisob ulandi!\n\n" + menu_text(u), reply_markup=kb(u)
            )
        except Exception as e:
            await context.bot.send_message(
                uid,
                f"⚠️ Ulanib bo'lmadi: {e}\n"
                "Login, server va parolni tekshirib, qayta urinib ko'ring (/start).",
            )


async def start_child(owner_id, token):
    app = Application.builder().token(token).build()
    app.bot_data["owner"] = owner_id
    app.add_handler(CommandHandler(["start", "menu"], c_menu))
    app.add_handler(CallbackQueryHandler(c_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, c_text))
    await app.initialize()
    await app.start()
    await app.updater.start_polling()
    children[owner_id] = app


async def stop_child(owner_id):
    app = children.pop(owner_id, None)
    if app:
        try:
            await app.updater.stop()
            await app.stop()
            await app.shutdown()
        except Exception:
            log.exception("child to'xtatishda xato")


# ----------------------------- ASOSIY BOT (token qabul qiladi) -----------------------------
async def m_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    u = await get_user(uid)
    if u and uid in children:
        await update.message.reply_text(
            f"Sizning botingiz: @{u['username']}\n"
            "Uni oching va /start bosing.\n\nBotni o'chirish: /delete"
        )
        return
    context.user_data["await_token"] = True
    await update.message.reply_text(
        "Salom! Savdo botingizni yaratamiz.\n\n"
        "1. Telegram'da @BotFather ga kiring.\n"
        "2. /newbot yozib, o'z botingizni yarating.\n"
        "3. U bergan TOKENni shu yerga yuboring (xabaringiz o'chiriladi).\n\n"
        "Keyin o'z botingizda Exness login, server va parolni kiritasiz."
    )


async def m_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not context.user_data.get("await_token"):
        return
    token = update.message.text.strip()
    try:
        await update.message.delete()
    except Exception:
        pass
    if token == MASTER_TOKEN:
        await context.bot.send_message(
            uid, "Bu asosiy bot tokeni. O'zingizning yangi botingiz tokenini yuboring."
        )
        return
    try:
        async with Bot(token) as b:
            me = await b.get_me()
    except Exception:
        await context.bot.send_message(
            uid, "Token noto'g'ri. @BotFather bergan tokenni qayta yuboring:"
        )
        return
    other = await db.find_one({"bot_id": me.id})
    if other and other["_id"] != uid:
        await context.bot.send_message(
            uid, "Bu bot boshqa foydalanuvchida ishlatilmoqda. Yangi bot yarating."
        )
        return
    context.user_data.pop("await_token", None)
    await stop_child(uid)
    await db.update_one(
        {"_id": uid},
        {
            "$set": {"token_enc": enc(token), "bot_id": me.id, "username": me.username},
            "$setOnInsert": {"mode": "demo", "trading": False, "accounts": {}},
        },
        upsert=True,
    )
    await start_child(uid, token)
    await context.bot.send_message(
        uid, f"✅ Botingiz tayyor: @{me.username}\nUni oching va /start bosing."
    )


async def m_delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    u = await get_user(uid)
    if not u:
        return
    await stop_child(uid)
    for acc in u.get("accounts", {}).values():
        try:
            await asyncio.to_thread(tk.sessions.stop_keep_alive, acc["id"])
            await asyncio.to_thread(tk.accounts.remove, acc["id"])
        except Exception:
            pass
    await db.delete_one({"_id": uid})
    await update.message.reply_text(
        "Botingiz va ulangan hisoblar o'chirildi. Yangidan boshlash: /start"
    )


async def main():
    await db.update_many({}, {"$set": {"trading": False}})  # xavfsizlik

    master = Application.builder().token(MASTER_TOKEN).build()
    master.add_handler(CommandHandler("start", m_start))
    master.add_handler(CommandHandler("delete", m_delete))
    master.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, m_text))
    await master.initialize()
    await master.start()
    await master.updater.start_polling()

    async for b in db.find({}):
        try:
            await start_child(b["_id"], dec(b["token_enc"]))
        except Exception:
            log.exception("bot ishga tushmadi: %s", b.get("username"))

    asyncio.create_task(strategy_loop())
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
