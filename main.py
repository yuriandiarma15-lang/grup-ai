
import os
import json
import sqlite3
import logging
import asyncio
import threading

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
from telegram.error import TelegramError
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
    for x in os.environ.get(
        "ADMIN_IDS", "1305881282"
    ).split(",")
    if x.strip()
}

ADMIN_GROUP_ID = int(os.environ["ADMIN_GROUP_ID"])
SIGNAL_GROUP_ID = int(os.environ["SIGNAL_GROUP_ID"])

GOOGLE_SHEET_ID = os.environ["GOOGLE_SHEET_ID"]
GOOGLE_SERVICE_ACCOUNT_JSON = os.environ[
    "GOOGLE_SERVICE_ACCOUNT_JSON"
]

TRIAL_MINUTES = 30

# HANYA SATU PAKET: PERMANEN
# days=None berarti tidak memiliki tanggal kedaluwarsa.

PACKAGES = {
    "permanent": {
        "name": "Akses Permanen",
        "amount": 299000,
        "days": None,
    },
}

BASE_DIR = Path(__file__).resolve().parent
ASSETS_DIR = BASE_DIR / "assets"

QRIS_FILE = ASSETS_DIR / "qris.jpg"
PRICE_IMAGE_FILE = ASSETS_DIR / "harga_paket.png"

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

DB_FILE = DATA_DIR / "membership.db"

WIB = timezone(timedelta(hours=7))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)

logger = logging.getLogger("SIGNAL_AI_MEMBERSHIP")

application = None

SHEET_SYNC_LOCK = threading.RLock()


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

    logger.info("Database initialized.")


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
            (
                telegram_id,
                username,
                full_name,
                first_start_at
            )
            VALUES (?, ?, ?, ?)
        """, (
            user_id,
            username or "",
            full_name or "",
            now,
        ))

        con.execute("""
            UPDATE users
            SET username=?, full_name=?
            WHERE telegram_id=?
        """, (
            username or "",
            full_name or "",
            user_id,
        ))


def update_user(user_id, **fields):

    allowed = {
        "username",
        "full_name",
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
    }

    fields = {
        key: value
        for key, value in fields.items()
        if key in allowed
    }

    if not fields:
        return

    assignments = ", ".join(
        f"{key}=?"
        for key in fields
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

    credentials_info = json.loads(
        GOOGLE_SERVICE_ACCOUNT_JSON
    )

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

    try:

        worksheet = spreadsheet.worksheet("MEMBERS")

    except gspread.WorksheetNotFound:

        logger.warning(
            "Tab MEMBERS belum tersedia. Membuat tab baru."
        )

        worksheet = spreadsheet.add_worksheet(
            title="MEMBERS",
            rows=1000,
            cols=15,
        )

    if worksheet.col_count < 15:
        worksheet.resize(cols=15)

    header_values = worksheet.get("A1:O1")

    current_headers = (
        header_values[0]
        if header_values
        else []
    )

    if not any(
        str(value).strip()
        for value in current_headers
    ):

        worksheet.update(
            range_name="A1:O1",
            values=[SHEET_HEADERS],
            value_input_option="RAW",
        )

        logger.info(
            "Header MEMBERS berhasil dibuat."
        )

    else:

        current_headers = (
            current_headers + [""] * 15
        )[:15]

        if current_headers != SHEET_HEADERS:

            logger.error(
                "HEADER GOOGLE SHEETS TIDAK SESUAI!"
            )

            logger.error(
                "Header ditemukan: %s",
                current_headers,
            )

            logger.error(
                "Header diwajibkan: %s",
                SHEET_HEADERS,
            )

            raise RuntimeError(
                "Susunan header MEMBERS tidak sesuai. "
                "Penulisan data dihentikan."
            )

    return worksheet


# =========================================================
# CHECK TRIAL DIRECTLY FROM GOOGLE SHEETS
# =========================================================

def check_trial_in_google_sheet(user_id):

    worksheet = get_worksheet()

    rows = worksheet.get("A2:O")

    matching_rows = []

    for row_number, row in enumerate(
        rows,
        start=2,
    ):

        sheet_id = (
            str(row[0]).strip()
            if len(row) >= 1
            else ""
        )

        if sheet_id == str(user_id):
            matching_rows.append((row_number, row))

    if len(matching_rows) > 1:

        raise RuntimeError(
            f"Telegram ID {user_id} ditemukan lebih dari "
            f"satu kali di MEMBERS: "
            f"{[item[0] for item in matching_rows]}"
        )

    if matching_rows:

        row_number, row = matching_rows[0]

        trial_status = (
            str(row[4]).strip().upper()
            if len(row) >= 5
            else ""
        )

        return {
            "found": True,
            "status": trial_status,
            "row": row_number,
        }

    return {
        "found": False,
        "status": "NEVER",
        "row": None,
    }


# =========================================================
# SYNC USER TO GOOGLE SHEETS
# =========================================================

def sync_user_to_sheet(user_id):

    with SHEET_SYNC_LOCK:

        user = get_user(user_id)

        if not user:

            logger.warning(
                "User %s tidak ditemukan di SQLite.",
                user_id,
            )

            return False

        try:

            worksheet = get_worksheet()

            row_values = [
                user["telegram_id"],
                user["username"] or "",
                user["full_name"] or "",
                user["first_start_at"] or "",
                user["trial_status"] or "",
                user["trial_started_at"] or "",
                user["trial_ends_at"] or "",
                user["package"] or "",
                (
                    user["amount"]
                    if user["amount"] is not None
                    else ""
                ),
                user["payment_status"] or "",
                user["paid_at"] or "",
                user["membership_ends_at"] or "",
                user["membership_status"] or "",
                user["invite_link"] or "",
                user["admin_notes"] or "",
            ]

            if len(row_values) != len(SHEET_HEADERS):

                logger.error(
                    "Jumlah data tidak sesuai header untuk user %s.",
                    user_id,
                )

                return False

            telegram_ids = worksheet.col_values(1)

            matching_rows = []

            for row_number, value in enumerate(
                telegram_ids[1:],
                start=2,
            ):

                if str(value).strip() == str(user_id):
                    matching_rows.append(row_number)

            if len(matching_rows) > 1:

                logger.error(
                    "Telegram ID %s ditemukan lebih dari satu "
                    "baris di MEMBERS: %s",
                    user_id,
                    matching_rows,
                )

                return False

            if matching_rows:

                existing_row = matching_rows[0]

                worksheet.update(
                    range_name=f"A{existing_row}:O{existing_row}",
                    values=[row_values],
                    value_input_option="RAW",
                )

                logger.info(
                    "Google Sheets diperbarui | "
                    "User: %s | Baris: %s",
                    user_id,
                    existing_row,
                )

            else:

                worksheet.append_row(
                    row_values,
                    value_input_option="RAW",
                    table_range="A:O",
                )

                logger.info(
                    "Data baru ditambahkan ke Google Sheets | "
                    "User: %s",
                    user_id,
                )

            return True

        except Exception:

            logger.exception(
                "Google Sheets sync gagal untuk user %s",
                user_id,
            )

            return False


# =========================================================
# TIME HELPERS
# =========================================================

def now_utc():

    return datetime.now(timezone.utc)


def parse_time(value):

    if not value:
        return None

    result = datetime.fromisoformat(value)

    if result.tzinfo is None:

        result = result.replace(
            tzinfo=timezone.utc
        )

    return result


def format_wib(value):

    if not value:
        return "-"

    parsed = parse_time(value)

    return parsed.astimezone(WIB).strftime(
        "%d-%m-%Y %H:%M WIB"
    )


def format_rupiah(amount):

    return f"Rp{amount:,}".replace(",", ".")


# =========================================================
# INVITE HELPERS
# =========================================================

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
            (
                invite_link,
                telegram_id,
                purpose,
                created_at
            )
            VALUES (?, ?, ?, ?)
        """, (
            invite_url,
            user_id,
            purpose,
            now_utc().isoformat(),
        ))

    update_user(
        user_id,
        invite_link=invite_url,
    )

    sync_user_to_sheet(user_id)

    return invite_url


def find_invite(invite_url):

    with db() as con:

        return con.execute(
            "SELECT * FROM invites WHERE invite_link=?",
            (invite_url,),
        ).fetchone()


# =========================================================
# PACKAGE MENU
# =========================================================

def package_keyboard():

    return InlineKeyboardMarkup([

        [
            InlineKeyboardButton(
                "♾️ AKSES PERMANEN - Rp299.000",
                callback_data="package:permanent",
            )
        ],

    ])


def renewal_caption():

    return (
        "🚀 GABUNG SIGNAL AI SEKARANG!\n\n"
        "Dapatkan akses eksklusif ke grup SIGNAL AI.\n\n"
        "♾️ AKSES PERMANEN\n"
        "💰 Biaya Registrasi: Rp299.000\n\n"
        "✅ Cukup bayar satu kali.\n"
        "✅ Tidak ada biaya bulanan.\n"
        "✅ Tidak ada biaya tahunan.\n"
        "✅ Akses berlaku selamanya.\n\n"
        "Klik tombol di bawah untuk bergabung!"
    )


async def send_renewal_offer(chat_id, context):

    keyboard = package_keyboard()

    if PRICE_IMAGE_FILE.exists():

        try:

            with open(PRICE_IMAGE_FILE, "rb") as photo:

                await context.bot.send_photo(
                    chat_id=chat_id,
                    photo=photo,
                    caption=renewal_caption(),
                    reply_markup=keyboard,
                )

            return

        except Exception:

            logger.exception(
                "Gagal mengirim gambar harga."
            )

    await context.bot.send_message(
        chat_id=chat_id,
        text=renewal_caption(),
        reply_markup=keyboard,
    )


async def show_packages(chat_id, context):

    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            "🚀 PAKET MEMBERSHIP SIGNAL AI\n\n"
            "♾️ AKSES PERMANEN\n"
            "💰 Biaya Registrasi: Rp299.000\n\n"
            "✅ Bayar satu kali.\n"
            "✅ Akses berlaku selamanya.\n"
            "✅ Tanpa biaya bulanan atau tahunan.\n\n"
            "Silakan tekan tombol di bawah."
        ),
        reply_markup=package_keyboard(),
    )


# =========================================================
# START COMMAND
# =========================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):

    user = update.effective_user

    if not user:
        return

    save_user(
        user.id,
        user.username,
        user.full_name,
    )

    record = get_user(user.id)

    await update.message.reply_text(
        f"Halo {user.first_name}!\n\n"
        "Selamat datang di SIGNAL AI MEMBERSHIP."
    )

    # -----------------------------------------------------
    # 1. MEMBERSHIP PERMANEN MASIH AKTIF
    # -----------------------------------------------------

    if record["membership_status"] == "ACTIVE":

        if not record["membership_ends_at"]:

            expiry_text = "Selamanya (Permanen)"

        else:

            expiry_text = format_wib(
                record["membership_ends_at"]
            )

        await update.message.reply_text(
            "✅ MEMBERSHIP ANDA MASIH AKTIF!\n\n"
            "Paket: Akses Permanen\n"
            f"Masa aktif: {expiry_text}"
        )

        return

    # -----------------------------------------------------
    # 2. CEK GOOGLE SHEETS
    # -----------------------------------------------------

    try:

        sheet_record = await asyncio.to_thread(
            check_trial_in_google_sheet,
            user.id,
        )

    except Exception:

        logger.exception(
            "Gagal memeriksa riwayat trial Google Sheets."
        )

        await update.message.reply_text(
            "⚠️ Sistem sedang tidak dapat memeriksa "
            "riwayat trial Anda.\n\n"
            "Silakan coba kembali beberapa saat lagi.\n\n"
            "Trial tidak akan diberikan sebelum "
            "pemeriksaan berhasil."
        )

        return

    # -----------------------------------------------------
    # 3. ID SUDAH ADA DI GOOGLE SHEETS
    # -----------------------------------------------------

    if sheet_record["found"]:

        sheet_status = sheet_record["status"]

        logger.info(
            "User %s ditemukan di Google Sheets. "
            "Trial status: %s",
            user.id,
            sheet_status,
        )

        if sheet_status in (
            "INVITED",
            "ACTIVE",
            "USED",
        ):

            update_user(
                user.id,
                trial_status=sheet_status,
            )

        else:

            update_user(
                user.id,
                trial_status="USED",
            )

            sync_user_to_sheet(user.id)

        await update.message.reply_text(
            "⚠️ Anda sudah pernah terdaftar di SIGNAL AI.\n\n"
            "Trial gratis hanya tersedia satu kali "
            "untuk setiap Telegram ID.\n\n"
            "Untuk melanjutkan akses, silakan pilih "
            "akses permanen."
        )

        await send_renewal_offer(
            update.effective_chat.id,
            context,
        )

        return

    # -----------------------------------------------------
    # 4. ID TIDAK ADA DI SHEETS
    # -----------------------------------------------------

    record = get_user(user.id)

    if record["trial_status"] != "NEVER":

        logger.warning(
            "User %s tidak ada di Sheets tetapi SQLite "
            "menunjukkan trial %s. Trial baru diblokir.",
            user.id,
            record["trial_status"],
        )

        await update.message.reply_text(
            "⚠️ Trial gratis Anda sudah pernah diberikan.\n\n"
            "Silakan pilih akses permanen."
        )

        await send_renewal_offer(
            update.effective_chat.id,
            context,
        )

        return

    # -----------------------------------------------------
    # 5. USER BARU
    # -----------------------------------------------------

    update_user(
        user.id,
        trial_status="INVITED",
    )

    saved = await asyncio.to_thread(
        sync_user_to_sheet,
        user.id,
    )

    if not saved:

        logger.error(
            "Trial diblokir untuk %s karena gagal "
            "menyimpan riwayat ke Google Sheets.",
            user.id,
        )

        await update.message.reply_text(
            "⚠️ Sistem belum dapat menyimpan data trial Anda.\n\n"
            "Silakan coba kembali beberapa saat lagi "
            "atau hubungi Admin."
        )

        return

    # Verifikasi ulang penyimpanan.

    try:

        verification = await asyncio.to_thread(
            check_trial_in_google_sheet,
            user.id,
        )

    except Exception:

        logger.exception(
            "Verifikasi penyimpanan trial gagal."
        )

        await update.message.reply_text(
            "⚠️ Data trial belum dapat diverifikasi.\n\n"
            "Silakan hubungi Admin."
        )

        return

    if (
        not verification["found"]
        or verification["status"] != "INVITED"
    ):

        logger.error(
            "Verifikasi trial gagal untuk user %s.",
            user.id,
        )

        await update.message.reply_text(
            "⚠️ Data trial belum berhasil diverifikasi.\n\n"
            "Silakan hubungi Admin."
        )

        return

    # -----------------------------------------------------
    # 6. BUAT LINK TRIAL
    # -----------------------------------------------------

    try:

        invite = await create_invite(
            user.id,
            "TRIAL",
        )

    except TelegramError:

        logger.exception(
            "Gagal membuat link trial untuk %s",
            user.id,
        )

        await update.message.reply_text(
            "⚠️ Link trial belum berhasil dibuat.\n\n"
            "Riwayat trial Anda sudah tercatat. "
            "Silakan hubungi Admin untuk bantuan."
        )

        return

    await update.message.reply_text(
        "🎁 Anda mendapatkan trial gratis selama "
        f"{TRIAL_MINUTES} menit.\n\n"
        "Waktu trial dimulai ketika Anda berhasil "
        "masuk ke grup Signal AI.\n\n"
        f"Link masuk trial:\n{invite}\n\n"
        "Link hanya dapat digunakan satu kali."
    )


# =========================================================
# PACKAGE SELECTION AND QRIS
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

    sync_user_to_sheet(user_id)

    message = (
        "💳 PEMBAYARAN SIGNAL AI MEMBERSHIP\n\n"
        f"PAKET: {package['name']}\n"
        f"NOMINAL: {format_rupiah(package['amount'])}\n\n"
        "Silakan lakukan pembayaran melalui QRIS.\n\n"
        "Setelah pembayaran berhasil, kirim screenshot "
        "bukti transaksi melalui chat ini.\n\n"
        "Admin akan memeriksa pembayaran Anda."
    )

    if QRIS_FILE.exists():

        try:

            with open(QRIS_FILE, "rb") as photo:

                await query.message.reply_photo(
                    photo=photo,
                    caption=message,
                )

            return

        except Exception:

            logger.exception(
                "Gagal mengirim gambar QRIS."
            )

    await query.message.reply_text(
        message + "\n\n⚠️ QRIS belum tersedia."
    )


# =========================================================
# RECEIVE PAYMENT PROOF
# =========================================================

async def receive_proof(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    user = update.effective_user

    if not user:
        return

    record = get_user(user.id)

    if (
        not record
        or record["payment_status"] != "WAITING_PROOF"
    ):

        await update.message.reply_text(
            "Silakan pilih paket akses permanen terlebih dahulu."
        )

        return

    if not update.message.photo:

        await update.message.reply_text(
            "Mohon kirim bukti pembayaran dalam bentuk "
            "screenshot atau foto."
        )

        return

    package = next(
        (
            item
            for item in PACKAGES.values()
            if item["name"] == record["package"]
        ),
        None,
    )

    if not package:

        await update.message.reply_text(
            "Data paket tidak ditemukan. Silakan pilih "
            "paket kembali."
        )

        return

    screenshot_id = update.message.photo[-1].file_id

    with db() as con:

        cursor = con.execute("""
            INSERT INTO payments
            (
                telegram_id,
                package,
                amount,
                screenshot_file_id,
                status,
                created_at
            )
            VALUES (?, ?, ?, ?, 'PENDING', ?)
        """, (
            user.id,
            package["name"],
            package["amount"],
            screenshot_id,
            now_utc().isoformat(),
        ))

        payment_id = cursor.lastrowid

    update_user(
        user.id,
        payment_status="PENDING",
    )

    sync_user_to_sheet(user.id)

    caption = (
        "🔔 BUKTI PEMBAYARAN SIGNAL AI\n\n"
        f"Payment ID: {payment_id}\n"
        f"Nama: {user.full_name}\n"
        f"Username: @{user.username or '-'}\n"
        f"Telegram ID: {user.id}\n"
        f"Paket: {package['name']}\n"
        f"Nominal: {format_rupiah(package['amount'])}\n\n"
        "Silakan periksa bukti pembayaran."
    )

    keyboard = InlineKeyboardMarkup([

        [
            InlineKeyboardButton(
                "✅ APPROVE",
                callback_data=f"approve:{payment_id}",
            ),

            InlineKeyboardButton(
                "❌ REJECT",
                callback_data=f"reject:{payment_id}",
            ),
        ]

    ])

    try:

        await context.bot.send_photo(
            chat_id=ADMIN_GROUP_ID,
            photo=screenshot_id,
            caption=caption,
            reply_markup=keyboard,
        )

    except TelegramError:

        logger.exception(
            "Gagal mengirim bukti pembayaran ke grup Admin."
        )

        with db() as con:

            con.execute(
                "UPDATE payments SET status='DELIVERY_FAILED' "
                "WHERE id=?",
                (payment_id,),
            )

        update_user(
            user.id,
            payment_status="WAITING_PROOF",
        )

        sync_user_to_sheet(user.id)

        await update.message.reply_text(
            "Bukti belum berhasil diteruskan ke Admin. "
            "Silakan coba kirim kembali."
        )

        return

    await update.message.reply_text(
        "✅ Bukti pembayaran berhasil dikirim kepada Admin.\n\n"
        "Mohon tunggu proses verifikasi."
    )


# =========================================================
# ADMIN APPROVAL AND REJECTION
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

        await query.answer(
            "Data pembayaran tidak ditemukan.",
            show_alert=True,
        )

        return

    if payment["status"] != "PENDING":

        await query.answer(
            "Pembayaran ini sudah diproses sebelumnya.",
            show_alert=True,
        )

        return

    user_id = payment["telegram_id"]

    # -----------------------------------------------------
    # APPROVE
    # -----------------------------------------------------

    if action == "approve":

        # Cari paket berdasarkan nama.
        package = next(
            (
                item
                for item in PACKAGES.values()
                if item["name"] == payment["package"]
            ),
            None,
        )

        if not package:

            await query.answer(
                "Paket pembayaran tidak ditemukan.",
                show_alert=True,
            )

            return

        # Paket permanen tidak mempunyai masa kedaluwarsa.
        days = package["days"]

        if days is None:

            expiry = None

        else:

            current_user = get_user(user_id)

            previous_expiry = parse_time(
                current_user["membership_ends_at"]
            )

            base_time = now_utc()

            if (
                current_user["membership_status"] == "ACTIVE"
                and previous_expiry
                and previous_expiry > base_time
            ):

                base_time = previous_expiry

            expiry = (
                base_time + timedelta(days=days)
            )

        # Ubah status pembayaran hanya jika masih PENDING.
        with db() as con:

            cursor = con.execute(
                "UPDATE payments SET status='APPROVED' "
                "WHERE id=? AND status='PENDING'",
                (payment_id,),
            )

            if cursor.rowcount != 1:

                await query.answer(
                    "Pembayaran sudah diproses oleh Admin lain.",
                    show_alert=True,
                )

                return

        # Aktifkan membership permanen.
        update_user(
            user_id,
            package=payment["package"],
            amount=payment["amount"],
            payment_status="APPROVED",
            paid_at=now_utc().isoformat(),
            membership_ends_at=(
                expiry.isoformat()
                if expiry is not None
                else None
            ),
            membership_status="ACTIVE",
            admin_notes=f"Approved by {admin_id}",
        )

        sync_user_to_sheet(user_id)

        expiry_text = (
            "Selamanya (Permanen)"
            if expiry is None
            else format_wib(expiry.isoformat())
        )

        try:

            invite = await create_invite(
                user_id,
                "PAID",
            )

            await context.bot.send_message(
                chat_id=user_id,
                text=(
                    "🎉 PEMBAYARAN ANDA DISETUJUI!\n\n"
                    f"Paket: {payment['package']}\n"
                    f"Nominal: {format_rupiah(payment['amount'])}\n"
                    f"Masa aktif: {expiry_text}\n\n"
                    "Terima kasih telah bergabung dengan SIGNAL AI.\n\n"
                    "Silakan gunakan link berikut untuk "
                    "masuk ke grup Signal AI:\n\n"
                    f"{invite}\n\n"
                    "Link hanya dapat digunakan satu kali."
                ),
            )

        except TelegramError:

            logger.exception(
                "Gagal mengirim link membership ke user %s",
                user_id,
            )

        await query.answer(
            "Pembayaran berhasil disetujui."
        )

        await query.edit_message_caption(
            caption=(
                (query.message.caption or "")
                + f"\n\nSTATUS: APPROVED oleh Admin {admin_id}"
            ),
            reply_markup=None,
        )

    # -----------------------------------------------------
    # REJECT
    # -----------------------------------------------------

    elif action == "reject":

        with db() as con:

            cursor = con.execute(
                "UPDATE payments SET status='REJECTED' "
                "WHERE id=? AND status='PENDING'",
                (payment_id,),
            )

            if cursor.rowcount != 1:

                await query.answer(
                    "Pembayaran sudah diproses oleh Admin lain.",
                    show_alert=True,
                )

                return

        update_user(
            user_id,
            payment_status="REJECTED",
            admin_notes=f"Rejected by {admin_id}",
        )

        sync_user_to_sheet(user_id)

        try:

            await context.bot.send_message(
                chat_id=user_id,
                text=(
                    "❌ BUKTI PEMBAYARAN BELUM DISETUJUI.\n\n"
                    "Mohon maaf, bukti pembayaran Anda "
                    "belum dapat disetujui oleh Admin.\n\n"
                    "Silakan pilih akses permanen kembali "
                    "dan kirim bukti pembayaran yang sesuai."
                ),
                reply_markup=package_keyboard(),
            )

        except TelegramError:

            logger.exception(
                "Gagal mengirim pesan rejection."
            )

        await query.answer(
            "Pembayaran ditolak."
        )

        await query.edit_message_caption(
            caption=(
                (query.message.caption or "")
                + f"\n\nSTATUS: REJECTED oleh Admin {admin_id}"
            ),
            reply_markup=None,
        )


# =========================================================
# DETECT ACTUAL GROUP JOIN
# =========================================================

async def member_update(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    event = update.chat_member

    if not event:
        return

    if event.chat.id != SIGNAL_GROUP_ID:
        return

    old_status = event.old_chat_member.status
    new_status = event.new_chat_member.status

    joined = (
        old_status in (
            ChatMemberStatus.LEFT,
            ChatMemberStatus.BANNED,
        )
        and new_status in (
            ChatMemberStatus.MEMBER,
            ChatMemberStatus.RESTRICTED,
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.OWNER,
        )
    )

    if not joined:
        return

    user_id = event.new_chat_member.user.id

    invite_object = event.invite_link

    if not invite_object:
        return

    invite_url = invite_object.invite_link

    invite = find_invite(invite_url)

    if not invite:

        logger.warning(
            "Join dengan invite tidak dikenal: %s",
            user_id,
        )

        return

    if invite["telegram_id"] != user_id:

        logger.warning(
            "Invite digunakan oleh ID berbeda: %s",
            user_id,
        )

        return

    if invite["purpose"] == "TRIAL":

        user = get_user(user_id)

        if not user or user["trial_status"] != "INVITED":
            return

        try:

            sheet_record = await asyncio.to_thread(
                check_trial_in_google_sheet,
                user_id,
            )

        except Exception:

            logger.exception(
                "Gagal memeriksa Google Sheets saat aktivasi trial."
            )

            await remove_from_group(user_id)

            return

        if (
            not sheet_record["found"]
            or sheet_record["status"] != "INVITED"
        ):

            logger.warning(
                "Aktivasi trial diblokir untuk %s. "
                "Status Google Sheets tidak sesuai.",
                user_id,
            )

            await remove_from_group(user_id)

            return

        started = now_utc()

        expires = started + timedelta(
            minutes=TRIAL_MINUTES
        )

        update_user(
            user_id,
            trial_status="ACTIVE",
            trial_started_at=started.isoformat(),
            trial_ends_at=expires.isoformat(),
        )

        synced = await asyncio.to_thread(
            sync_user_to_sheet,
            user_id,
        )

        if not synced:

            logger.error(
                "Gagal menyimpan status ACTIVE ke Sheets untuk %s.",
                user_id,
            )

            await remove_from_group(user_id)

            return

        try:

            await context.bot.send_message(
                chat_id=user_id,
                text=(
                    "🎁 TRIAL SIGNAL AI ANDA SUDAH DIMULAI!\n\n"
                    f"Trial berlangsung selama {TRIAL_MINUTES} menit.\n"
                    f"Berakhir pada: "
                    f"{expires.astimezone(WIB).strftime('%d-%m-%Y %H:%M WIB')}"
                ),
            )

        except TelegramError:

            logger.exception(
                "Gagal mengirim notifikasi trial."
            )

        logger.info(
            "Trial dimulai untuk %s",
            user_id,
        )


# =========================================================
# REMOVE USER FROM SIGNAL GROUP
# =========================================================

async def remove_from_group(user_id):

    try:

        await application.bot.ban_chat_member(
            chat_id=SIGNAL_GROUP_ID,
            user_id=user_id,
        )

        await application.bot.unban_chat_member(
            chat_id=SIGNAL_GROUP_ID,
            user_id=user_id,
            only_if_banned=True,
        )

        logger.info(
            "User %s berhasil dikeluarkan dari grup.",
            user_id,
        )

        return True

    except TelegramError:

        logger.exception(
            "Gagal mengeluarkan user %s dari grup.",
            user_id,
        )

        return False


# =========================================================
# AUTOMATIC MEMBERSHIP EXPIRY
# =========================================================

async def expiry_checker(
    context: ContextTypes.DEFAULT_TYPE,
):

    current = now_utc()

    with db() as con:

        users = con.execute("""
            SELECT *
            FROM users
            WHERE trial_status='ACTIVE'
               OR membership_status='ACTIVE'
        """).fetchall()

    for user in users:

        user_id = user["telegram_id"]

        trial_end = parse_time(
            user["trial_ends_at"]
        )

        membership_end = parse_time(
            user["membership_ends_at"]
        )

        # Membership permanen mempunyai membership_ends_at=None.
        # Karena itu tidak akan dianggap kedaluwarsa.

        expired_membership = (
            user["membership_status"] == "ACTIVE"
            and membership_end is not None
            and current >= membership_end
        )

        expired_trial = (
            user["trial_status"] == "ACTIVE"
            and user["membership_status"] != "ACTIVE"
            and trial_end is not None
            and current >= trial_end
        )

        if not expired_trial and not expired_membership:
            continue

        removed = await remove_from_group(user_id)

        if expired_trial:

            update_user(
                user_id,
                trial_status="USED",
                membership_status="INACTIVE",
            )

            logger.info(
                "Trial habis untuk %s",
                user_id,
            )

        elif expired_membership:

            update_user(
                user_id,
                membership_status="EXPIRED",
            )

            logger.info(
                "Membership habis untuk %s",
                user_id,
            )

        sync_user_to_sheet(user_id)

        try:

            await send_renewal_offer(
                user_id,
                context,
            )

        except TelegramError:

            logger.exception(
                "Gagal mengirim penawaran kepada %s",
                user_id,
            )

        if not removed:

            logger.warning(
                "User %s belum berhasil dikeluarkan. "
                "Periksa izin bot di grup.",
                user_id,
            )


# =========================================================
# ERROR HANDLER
# =========================================================

async def error_handler(update, context):

    logger.error(
        "Terjadi error saat memproses update:",
        exc_info=(
            type(context.error),
            context.error,
            context.error.__traceback__,
        ) if context.error else None,
    )


# =========================================================
# APPLICATION INITIALIZATION
# =========================================================

async def post_init(app: Application):

    global application

    application = app

    init_database()

    try:

        await asyncio.to_thread(
            get_worksheet
        )

        logger.info(
            "Google Sheets MEMBERS siap digunakan."
        )

    except Exception:

        logger.exception(
            "Google Sheets belum siap. Bot tetap dijalankan."
        )

    app.job_queue.run_repeating(
        expiry_checker,
        interval=30,
        first=10,
        name="membership_expiry_checker",
    )

    logger.info(
        "SIGNAL AI MEMBERSHIP BOT berhasil dijalankan."
    )


# =========================================================
# MAIN
# =========================================================

def main():

    global application

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_handler(
        CommandHandler(
            "start",
            start,
        )
    )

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

    application.add_error_handler(
        error_handler
    )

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
