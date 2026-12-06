import asyncio
import logging
import os

from metaapi_cloud_sdk import MetaApi
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("bot")

# --- Sozlamalar (Railway Variables orqali beriladi) ---
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])  # faqat shu Telegram ID boshqara oladi
METAAPI_TOKEN = os.environ["METAAPI_TOKEN"]
METAAPI_ACCOUNT_ID = os.environ["METAAPI_ACCOUNT_ID"]

SYMBOL = os.getenv("SYMBOL", "EURUSD")
TIMEFRAME = os.getenv("TIMEFRAME", "5m")
VOLUME = float(os.getenv("VOLUME", "0.01"))
FAST = int(os.getenv("EMA_FAST", "9"))
SLOW = int(os.getenv("EMA_SLOW", "21"))
SL_PCT = float(os.getenv("SL_PCT", "0.3"))  # stop-loss, narxdan foizda
TP_PCT = float(os.getenv("TP_PCT", "0.6"))  # take-profit, narxdan foizda
CHECK_SECONDS = int(os.getenv("CHECK_SECONDS", "60"))

state = {"trading": False, "last_candle": None}
_account = None
_conn = None
_lock = asyncio.Lock()


async def get_conn():
    """MT5 hisobiga MetaApi orqali bir marta ulanadi."""
    global _account, _conn
    async with _lock:
        if _conn is None:
            api = MetaApi(METAAPI_TOKEN)
            account = await api.metatrader_account_api.get_account(METAAPI_ACCOUNT_ID)
            if account.state != "DEPLOYED":
                await account.deploy()
            await account.wait_connected()
            conn = account.get_rpc_connection()
            await conn.connect()
            await conn.wait_synchronized()
            _account, _conn = account, conn
            log.info("MT5 ga ulandi")
        return _account, _conn


def ema(values, period):
    k = 2 / (period + 1)
    e = values[0]
    out = [e]
    for v in values[1:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


# ---------------- Savdo strategiyasi (EMA kesishuvi) ----------------
async def check(context: ContextTypes.DEFAULT_TYPE):
    if not state["trading"]:
        return
    try:
        account, conn = await get_conn()
        candles = await account.get_historical_candles(SYMBOL, TIMEFRAME, None, 200)
        candles = sorted(candles, key=lambda c: c["time"])
        closed = candles[:-1]  # oxirgi sham hali yopilmagan
        if len(closed) < SLOW + 5:
            return

        candle_time = closed[-1]["time"]
        if candle_time == state["last_candle"]:
            return  # bu shamni allaqachon tekshirganmiz
        state["last_candle"] = candle_time

        closes = [c["close"] for c in closed]
        fast, slow = ema(closes, FAST), ema(closes, SLOW)

        cross_up = fast[-2] <= slow[-2] and fast[-1] > slow[-1]
        cross_down = fast[-2] >= slow[-2] and fast[-1] < slow[-1]
        if not (cross_up or cross_down):
            return

        price = await conn.get_symbol_price(SYMBOL)
        spec = await conn.get_symbol_specification(SYMBOL)
        digits = spec["digits"]
        opts = {"comment": "ema-bot"}

        await conn.close_positions_by_symbol(SYMBOL)  # eski pozitsiyani yopamiz

        if cross_up:
            entry = price["ask"]
            sl = round(entry * (1 - SL_PCT / 100), digits)
            tp = round(entry * (1 + TP_PCT / 100), digits)
            await conn.create_market_buy_order(SYMBOL, VOLUME, sl, tp, opts)
            side = "BUY"
        else:
            entry = price["bid"]
            sl = round(entry * (1 + SL_PCT / 100), digits)
            tp = round(entry * (1 - TP_PCT / 100), digits)
            await conn.create_market_sell_order(SYMBOL, VOLUME, sl, tp, opts)
            side = "SELL"

        await context.bot.send_message(
            OWNER_ID,
            f"✅ {side} {SYMBOL} {VOLUME} lot\nNarx: {entry}\nSL: {sl}\nTP: {tp}",
        )
    except Exception as e:
        log.exception("check xatosi")
        await context.bot.send_message(OWNER_ID, f"⚠️ Xato: {e}")


# ---------------- Telegram boshqaruvi ----------------
def keyboard():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("▶️ Boshlash", callback_data="on"),
                InlineKeyboardButton("⏹ To'xtatish", callback_data="off"),
            ],
            [InlineKeyboardButton("📊 Holat", callback_data="status")],
        ]
    )


def menu_text():
    holat = "🟢 ISHLAYAPTI" if state["trading"] else "🔴 TO'XTATILGAN"
    return f"MT5 bot\n{SYMBOL} · {TIMEFRAME} · {VOLUME} lot\nHolat: {holat}"


async def menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    await update.message.reply_text(menu_text(), reply_markup=keyboard())


async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q.from_user.id != OWNER_ID:
        await q.answer()
        return
    await q.answer()
    extra = ""

    if q.data == "on":
        await get_conn()  # ulanishni tekshiradi
        state["trading"] = True
        state["last_candle"] = None
    elif q.data == "off":
        state["trading"] = False
    elif q.data == "status":
        _, conn = await get_conn()
        info = await conn.get_account_information()
        positions = await conn.get_positions()
        pnl = sum(p.get("profit", 0) for p in positions)
        extra = (
            f"\n\nBalans: {info.get('balance')}\nEquity: {info.get('equity')}"
            f"\nOchiq pozitsiyalar: {len(positions)} (P/L: {round(pnl, 2)})"
        )

    await q.edit_message_text(menu_text() + extra, reply_markup=keyboard())


def main():
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler(["start", "menu"], menu))
    app.add_handler(CallbackQueryHandler(button))
    app.job_queue.run_repeating(check, interval=CHECK_SECONDS, first=10)
    app.run_polling()


if __name__ == "__main__":
    main()
