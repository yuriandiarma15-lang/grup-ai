import os
import json
import sqlite3
import logging
import asyncio

from datetime import datetime, timedelta, timezone
from pathlib import Path

import gspread
from google.oauth2.service_account import Credentials

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.constants import ChatMemberStatus
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ChatMemberHandler,
    ContextTypes,
    filters,
)


# =========================================================
# CONFIGURATION
# =========================================================

BOT_TOKEN = os.environ["BOT_TOKEN"]

ADMIN_IDS = {
    int(x.strip())
    for x in os.environ.get("ADMIN_IDS", "1305881282").split(",")
    if x.strip()
}

ADMIN_GROUP_ID = int(os.environ["ADMIN_GROUP_ID"])
SIGNAL_GROUP_ID = int(os.environ["SIGNAL_GROUP_ID"])

GOOGLE_SHEET_ID = os.environ["GOOGLE_SHEET_ID"]
GOOGLE_SERVICE_ACCOUNT_JSON = os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]

TRIAL_MINUTES = 30

PACKAGES = {
    "month": {
        "name": "1 Bulan",
        "amount": 200000,
        "days": 30,
    },
    "year": {
        "name": "1 Tahun",
        "amount": 500000,
        "days": 365,
    },
}

BASE_DIR = Path(__file__).resolve().parent
QRIS_FILE = BASE_DIR / "assets" / "qris.png"

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

DB_FILE = DATA_DIR / "membership.db"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)

logger = logging.getLogger("SIGNAL_AI_MEMBERSHIP")


# =========================================================
# DATABASE
# =========================================================

def db():
    connection = sqlite3.connect(DB_FILE)
    connection.row_factory = sqlite3.Row
    return connection


def init_database():
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                telegram_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                first_start_at TEXT,
                trial_status TEXT DEFAULT 'NEVER',
                trial_started_at TEXT,
                trial_ends_at TEXT,
                package TEXT,
                amount INTEGER,
                payment_status TEXT,
                paid_at TEXT,
                membership_ends_at TEXT,
                membership_status TEXT DEFAULT 'INACTIVE',
                invite_link TEXT,
                admin_notes TEXT
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS invites (
                invite_link TEXT PRIMARY KEY,
                telegram_id INTEGER NOT NULL,
                purpose TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL,
                package TEXT NOT NULL,
                amount INTEGER NOT NULL,
                screenshot_file_id TEXT,
                status TEXT DEFAULT 'PENDING',
                created_at TEXT NOT NULL
            )
        """)


def get_user(user_id):
    with db() as con:
        return con.execute(
            "SELECT * FROM users WHERE telegram_id=?",
            (user_id,),
        ).fetchone()


def save_user(user_id, username, full_name):
    now = datetime.now(timezone.utc).isoformat()

    with db() as con:
        con.execute("""
            INSERT OR IGNORE INTO users
            (telegram_id, username, full_name, first_start_at)
            VALUES (?, ?, ?, ?)
        """, (user_id, username or "", full_name or "", now))

        con.execute("""
            UPDATE users
            SET username=?, full_name=?
            WHERE telegram_id=?
        """, (username or "", full_name or "", user_id))


def update_user(user_id, **fields):
    if not fields:
        return

    allowed = {
        "username", "full_name", "trial_status",
        "trial_started_at", "trial_ends_at",
        "package", "amount", "payment_status",
        "paid_at", "membership_ends_at",
        "membership_status", "invite_link",
        "admin_notes",
    }

    fields = {
        key: value
        for key, value in fields.items()
        if key in allowed
    }

    if not fields:
        return

    assignments = ", ".join(
        f"{key}=?" for key in fields
    )

    values = list(fields.values())
    values.append(user_id)

    with db() as con:
        con.execute(
            f"UPDATE users SET {assignments} WHERE telegram_id=?",
            values,
        )


# =========================================================
# GOOGLE SHEETS
# =========================================================

SHEET_HEADERS = [
    "telegram_id",
    "username",
    "full_name",
    "first_start_at",
    "trial_status",
    "trial_started_at",
    "trial_ends_at",
    "package",
    "amount",
    "payment_status",
    "paid_at",
    "membership_ends_at",
    "membership_status",
    "invite_link",
    "admin_notes",
]


def get_worksheet():
    credentials_info = json.loads(GOOGLE_SERVICE_ACCOUNT_JSON)

    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]

    credentials = Credentials.from_service_account_info(
        credentials_info,
        scopes=scopes,
    )

    client = gspread.authorize(credentials)
    spreadsheet = client.open_by_key(GOOGLE_SHEET_ID)
    worksheet = spreadsheet.worksheet("MEMBERS")

    return worksheet


def sync_user_to_sheet(user_id):
    user = get_user(user_id)

    if not user:
        return

    worksheet = get_worksheet()

    records = worksheet.get_all_records()

    row_values = [
        user["telegram_id"],
        user["username"],
        user["full_name"],
        user["first_start_at"],
        user["trial_status"],
        user["trial_started_at"] or "",
        user["trial_ends_at"] or "",
        user["package"] or "",
        user["amount"] or "",
        user["payment_status"] or "",
        user["paid_at"] or "",
        user["membership_ends_at"] or "",
        user["membership_status"] or "",
        user["invite_link"] or "",
        user["admin_notes"] or "",
    ]

    for row_number, record in enumerate(records, start=2):
        if str(record.get("telegram_id")) == str(user_id):
            worksheet.update(
                range_name=f"A{row_number}:O{row_number}",
                values=[row_values],
            )
            return

    worksheet.append_row(row_values, value_input_option="USER_ENTERED")


# =========================================================
# TIME AND INVITE HELPERS
# =========================================================

def now_utc():
    return datetime.now(timezone.utc)


def parse_time(value):
    if not value:
        return None

    result = datetime.fromisoformat(value)

    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)

    return result


async def create_invite(user_id, purpose):
    link = await application.bot.create_chat_invite_link(
        chat_id=SIGNAL_GROUP_ID,
        member_limit=1,
        expire_date=now_utc() + timedelta(days=1),
        name=f"{purpose}-{user_id}",
    )

    invite_url = link.invite_link

    with db() as con:
        con.execute("""
            INSERT OR REPLACE INTO invites
            (invite_link, telegram_id, purpose, created_at)
            VALUES (?, ?, ?, ?)
        """, (
            invite_url,
            user_id,
            purpose,
            now_utc().isoformat(),
        ))

    update_user(user_id, invite_link=invite_url)
    sync_user_to_sheet(user_id)

    return invite_url


def find_invite(invite_url):
    with db() as con:
        return con.execute(
            "SELECT * FROM invites WHERE invite_link=?",
            (invite_url,),
        ).fetchone()


# =========================================================
# USER MENU
# =========================================================

def package_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "1 Bulan - Rp200.000",
                callback_data="package:month",
            )
        ],
        [
            InlineKeyboardButton(
                "1 Tahun - Rp500.000",
                callback_data="package:year",
            )
        ],
    ])


async def show_packages(chat_id, context):
    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            "Pilih paket langganan SIGNAL AI:\n\n"
            "1. 1 Bulan — Rp200.000\n"
            "2. 1 Tahun — Rp500.000"
        ),
        reply_markup=package_keyboard(),
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user

    if not user:
        return

    save_user(user.id, user.username, user.full_name)

    record = get_user(user.id)

    await update.message.reply_text(
        f"Halo {user.first_name}!\n\n"
        "Selamat datang di SIGNAL AI MEMBERSHIP.\n"
    )

    if record["membership_status"] == "ACTIVE":
        expiry = record["membership_ends_at"] or "-"
        await update.message.reply_text(
            f"Membership Anda masih aktif.\n"
            f"Masa aktif berakhir: {expiry}"
        )
        return

    if record["trial_status"] == "NEVER":
        invite = await create_invite(user.id, "TRIAL")

        update_user(user.id, trial_status="INVITED")
        sync_user_to_sheet(user.id)

        await update.message.reply_text(
            "Anda mendapatkan trial gratis selama 30 menit.\n\n"
            "Waktu trial baru dimulai ketika Anda berhasil masuk "
            "ke grup Signal AI.\n\n"
            f"Link masuk trial:\n{invite}\n\n"
            "Link ini hanya dapat digunakan satu kali."
        )
        return

    if record["trial_status"] in ("INVITED", "ACTIVE"):
        await update.message.reply_text(
            "Trial Anda sudah pernah diberikan atau sedang berjalan.\n"
            "Silakan pilih paket langganan."
        )
        await show_packages(update.effective_chat.id, context)
        return

    await show_packages(update.effective_chat.id, context)


# =========================================================
# PACKAGE SELECTION AND PAYMENT
# =========================================================

async def package_selected(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    choice = query.data.split(":")[1]

    if choice not in PACKAGES:
        return

    package = PACKAGES[choice]

    save_user(
        user_id,
        query.from_user.username,
        query.from_user.full_name,
    )

    update_user(
        user_id,
        package=package["name"],
        amount=package["amount"],
        payment_status="WAITING_PROOF",
    )

    context.user_data["selected_package"] = choice
    context.user_data["awaiting_proof"] = True

    sync_user_to_sheet(user_id)

    message = (
        f"PAKET: {package['name']}\n"
        f"NOMINAL: Rp{package['amount']:,}\n\n"
        "Silakan lakukan pembayaran melalui QRIS berikut.\n\n"
        "Jika sudah mengirim, jangan lupa Screenshot bukti "
        "transaksi dan kirim ke sini."
    )

    if QRIS_FILE.exists():
        with open(QRIS_FILE, "rb") as photo:
            await query.message.reply_photo(
                photo=photo,
                caption=message,
            )
    else:
        await query.message.reply_text(
            message + "\n\n[QRIS belum dipasang oleh admin]"
        )


async def receive_proof(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    user = update.effective_user

    if not user:
        return

    if not context.user_data.get("awaiting_proof"):
        await update.message.reply_text(
            "Silakan pilih paket terlebih dahulu dengan /start."
        )
        return

    if not update.message.photo:
        await update.message.reply_text(
            "Mohon kirim bukti pembayaran dalam bentuk screenshot/foto."
        )
        return

    choice = context.user_data.get("selected_package")

    if choice not in PACKAGES:
        return

    package = PACKAGES[choice]
    screenshot_id = update.message.photo[-1].file_id

    with db() as con:
        cursor = con.execute("""
            INSERT INTO payments
            (telegram_id, package, amount, screenshot_file_id,
             status, created_at)
            VALUES (?, ?, ?, ?, 'PENDING', ?)
        """, (
            user.id,
            package["name"],
            package["amount"],
            screenshot_id,
            now_utc().isoformat(),
        ))

        payment_id = cursor.lastrowid

    context.user_data["awaiting_proof"] = False

    caption = (
        "BUKTI PEMBAYARAN SIGNAL AI\n\n"
        f"Payment ID: {payment_id}\n"
        f"Nama: {user.full_name}\n"
        f"Username: @{user.username or '-'}\n"
        f"Telegram ID: {user.id}\n"
        f"Paket: {package['name']}\n"
        f"Nominal: Rp{package['amount']:,}\n\n"
        "Silakan periksa bukti pembayaran."
    )

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "APPROVE",
                callback_data=f"approve:{payment_id}",
            ),
            InlineKeyboardButton(
                "REJECT",
                callback_data=f"reject:{payment_id}",
            ),
        ]
    ])

    await context.bot.send_photo(
        chat_id=ADMIN_GROUP_ID,
        photo=screenshot_id,
        caption=caption,
        reply_markup=keyboard,
    )

    await update.message.reply_text(
        "Bukti pembayaran berhasil dikirim kepada Admin.\n\n"
        "Mohon tunggu proses verifikasi."
    )


# =========================================================
# ADMIN APPROVAL
# =========================================================

async def admin_decision(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query
    admin_id = query.from_user.id

    if admin_id not in ADMIN_IDS:
        await query.answer(
            "Anda tidak memiliki izin Admin.",
            show_alert=True,
        )
        return

    action, payment_id_text = query.data.split(":")
    payment_id = int(payment_id_text)

    with db() as con:
        payment = con.execute(
            "SELECT * FROM payments WHERE id=?",
            (payment_id,),
        ).fetchone()

    if not payment:
        await query.answer("Data pembayaran tidak ditemukan.", show_alert=True)
        return

    if payment["status"] != "PENDING":
        await query.answer(
            "Pembayaran ini sudah diproses sebelumnya.",
            show_alert=True,
        )
        return

    user_id = payment["telegram_id"]

    if action == "approve":
        package_key = (
            "month" if payment["package"] == "1 Bulan" else "year"
        )

        days = PACKAGES[package_key]["days"]
        expiry = now_utc() + timedelta(days=days)

        with db() as con:
            con.execute(
                "UPDATE payments SET status='APPROVED' WHERE id=?",
                (payment_id,),
            )

        update_user(
            user_id,
            package=payment["package"],
            amount=payment["amount"],
            payment_status="APPROVED",
            paid_at=now_utc().isoformat(),
            membership_ends_at=expiry.isoformat(),
            membership_status="ACTIVE",
            admin_notes=f"Approved by {admin_id}",
        )

        invite = await create_invite(user_id, "PAID")

        try:
            await context.bot.send_message(
                chat_id=user_id,
                text=(
                    "Pembayaran Anda telah DISETUJUI.\n\n"
                    f"Paket: {payment['package']}\n"
                    f"Masa aktif sampai: {expiry.strftime('%d-%m-%Y %H:%M UTC')}\n\n"
                    "Gunakan link berikut untuk masuk ke grup Signal AI:\n"
                    f"{invite}\n\n"
                    "Link hanya dapat digunakan satu kali."
                ),
            )
        except Exception:
            logger.exception("Tidak dapat mengirim pesan approval ke user.")

        await query.answer("Pembayaran berhasil disetujui.")

        await query.edit_message_caption(
            caption=(
                query.message.caption
                + f"\n\nSTATUS: APPROVED oleh Admin {admin_id}"
            ),
            reply_markup=None,
        )

    elif action == "reject":
        with db() as con:
            con.execute(
                "UPDATE payments SET status='REJECTED' WHERE id=?",
                (payment_id,),
            )

        update_user(
            user_id,
            payment_status="REJECTED",
            admin_notes=f"Rejected by {admin_id}",
        )

        try:
            await context.bot.send_message(
                chat_id=user_id,
                text=(
                    "Mohon maaf, bukti pembayaran Anda belum dapat "
                    "disetujui oleh Admin.\n\n"
                    "Silakan hubungi Admin untuk pemeriksaan lebih lanjut."
                ),
            )
        except Exception:
            logger.exception("Tidak dapat mengirim pesan rejection.")

        await query.answer("Pembayaran ditolak.")

        await query.edit_message_caption(
            caption=(
                query.message.caption
                + f"\n\nSTATUS: REJECTED oleh Admin {admin_id}"
            ),
            reply_markup=None,
        )

    sync_user_to_sheet(user_id)


# =========================================================
# DETECT ACTUAL GROUP JOIN
# =========================================================

async def member_update(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    event = update.chat_member

    if not event or event.chat.id != SIGNAL_GROUP_ID:
        return

    old_status = event.old_chat_member.status
    new_status = event.new_chat_member.status

    joined = (
        old_status in ("left", "kicked")
        and new_status in ("member", "restricted", "administrator", "creator")
    )

    if not joined:
        return

    user_id = event.new_chat_member.user.id

    invite_object = event.invite_link

    if not invite_object:
        return

    invite_url = invite_object.invite_link
    invite = find_invite(invite_url)

    if not invite or invite["telegram_id"] != user_id:
        logger.warning("Join dengan invite tidak dikenal: %s", user_id)
        return

    if invite["purpose"] == "TRIAL":
        user = get_user(user_id)

        if not user or user["trial_status"] != "INVITED":
            return

        started = now_utc()
        expires = started + timedelta(minutes=TRIAL_MINUTES)

        update_user(
            user_id,
            trial_status="ACTIVE",
            trial_started_at=started.isoformat(),
            trial_ends_at=expires.isoformat(),
        )

        await context.bot.send_message(
            chat_id=user_id,
            text=(
                "Trial SIGNAL AI Anda sudah dimulai.\n"
                f"Trial berlangsung selama {TRIAL_MINUTES} menit."
            ),
        )

        sync_user_to_sheet(user_id)
        logger.info("Trial dimulai untuk %s", user_id)


# =========================================================
# AUTOMATIC EXPIRY CHECKER
# =========================================================

async def expiry_checker(context: ContextTypes.DEFAULT_TYPE):
    current = now_utc()

    with db() as con:
        users = con.execute("""
            SELECT * FROM users
            WHERE trial_status='ACTIVE'
               OR membership_status='ACTIVE'
        """).fetchall()

    for user in users:
        user_id = user["telegram_id"]

        trial_end = parse_time(user["trial_ends_at"])
        membership_end = parse_time(user["membership_ends_at"])

        expired_trial = (
            user["trial_status"] == "ACTIVE"
            and trial_end is not None
            and current >= trial_end
        )

        expired_membership = (
            user["membership_status"] == "ACTIVE"
            and membership_end is not None
            and current >= membership_end
        )

        if not expired_trial and not expired_membership:
            continue

        try:
            await context.bot.ban_chat_member(
                chat_id=SIGNAL_GROUP_ID,
                user_id=user_id,
            )

            await context.bot.unban_chat_member(
                chat_id=SIGNAL_GROUP_ID,
                user_id=user_id,
                only_if_banned=True,
            )

            if expired_trial:
                update_user(
                    user_id,
                    trial_status="USED",
                    membership_status="INACTIVE",
                )

                message = (
                    "Waktu trial Kamu sudah Habis, "
                    "silahkan Perpanjang Sekarang"
                )

            else:
                update_user(
                    user_id,
                    membership_status="EXPIRED",
                )

                message = (
                    "Masa langganan SIGNAL AI Anda sudah berakhir.\n"
                    "Silakan pilih paket untuk memperpanjang akses."
                )

            await context.bot.send_message(
                chat_id=user_id,
                text=message,
            )

            sync_user_to_sheet(user_id)

            logger.info("Akses berakhir untuk %s", user_id)

        except Exception:
            logger.exception(
                "Gagal mengeluarkan user %s dari grup.",
                user_id,
            )


# =========================================================
# ERROR HANDLER
# =========================================================

async def error_handler(update, context):
    logger.exception(
        "Terjadi error saat memproses update:",
        exc_info=context.error,
    )


# =========================================================
# START APPLICATION
# =========================================================

async def post_init(app: Application):
    global application
    application = app

    init_database()

    # Pastikan koneksi Google Sheets valid saat bot mulai.
    await asyncio.to_thread(get_worksheet)

    app.job_queue.run_repeating(
        expiry_checker,
        interval=30,
        first=10,
        name="membership_expiry_checker",
    )

    logger.info("SIGNAL AI MEMBERSHIP BOT berjalan.")


def main():
    global application

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_handler(CommandHandler("start", start))

    application.add_handler(
        CallbackQueryHandler(
            package_selected,
            pattern=r"^package:",
        )
    )

    application.add_handler(
        CallbackQueryHandler(
            admin_decision,
            pattern=r"^(approve|reject):",
        )
    )

    application.add_handler(
        MessageHandler(
            filters.PHOTO & filters.ChatType.PRIVATE,
            receive_proof,
        )
    )

    application.add_handler(
        ChatMemberHandler(
            member_update,
            ChatMemberHandler.CHAT_MEMBER,
        )
    )

    application.add_error_handler(error_handler)

    application.run_polling(
        allowed_updates=[
            "message",
            "callback_query",
            "chat_member",
        ],
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    main()
