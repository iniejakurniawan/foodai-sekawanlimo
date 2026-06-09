import json
import logging
import os
import random
import re
import secrets
import sqlite3
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from openai import AsyncOpenAI
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)


# Autentikasi dan model dipertahankan sesuai konfigurasi proyek.
load_dotenv()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")

client = AsyncOpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=OPENROUTER_API_KEY,
)
MODEL_NAME = "openai/gpt-oss-120b:free"

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "restoran.db"
URL_MENU = "https://s.id/menu-rn"
URL_QRIS = "https://s.id/qris-rn"

LOG_FORMAT = "%(asctime)s | %(levelname)s | %(name)s | %(message)s"


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        formatted = super().format(record)
        for secret in (TELEGRAM_TOKEN, OPENROUTER_API_KEY):
            if secret:
                formatted = formatted.replace(secret, "[RAHASIA_DIREDAKSI]")
        return formatted


logging.basicConfig(format=LOG_FORMAT, level=logging.INFO, force=True)
for handler in logging.getLogger().handlers:
    handler.setFormatter(RedactingFormatter(LOG_FORMAT))
LOGGER = logging.getLogger("restoran-nulla")

# Library Telegram menggunakan URL yang memuat token bot. Sembunyikan log
# request rutin agar token tidak tercetak di terminal.
for noisy_logger in (
    "httpx",
    "httpcore",
    "telegram",
    "telegram.ext.Application",
):
    logging.getLogger(noisy_logger).setLevel(logging.WARNING)


STATE_IDENTIFY = "pendaftaran_identitas"
STATE_CONFIRM_EXISTING = "konfirmasi_pelanggan_lama"
STATE_CONFIRM_NEW = "konfirmasi_pelanggan_baru"
STATE_CHOOSE_PATH = "pilihan_jalur"
STATE_SPICY = "filter_pedas"
STATE_RECO_FOOD = "rekomendasi_makanan"
STATE_RECO_DRINK = "rekomendasi_minuman"
STATE_DIRECT_ORDER = "pemesanan_dari_daftar"
STATE_DIRECT_SPICY = "klarifikasi_pedas_pesanan"
STATE_CONFIRM_QTY = "konfirmasi_jumlah"
STATE_WAIT_PAYMENT = "menunggu_pembayaran"
STATE_CANCEL_TARGET = "pilih_menu_pembatalan"
STATE_CANCEL_REASON = "alasan_pembatalan"
STATE_WAIT_ADDRESS = "alamat_pengiriman"
STATE_PRE_END = "pertanyaan_penutup"

SESSIONS: dict[str, dict[str, Any]] = {}
MENU_CACHE: dict[str, dict[str, Any]] = {}

WELCOME_MESSAGE = (
    "Selamat datang di layanan pemesanan online Restoran Nulla. Terima kasih "
    "telah menggunakan bot resmi kami.\n\n"
    "Melalui bot ini, Anda dapat melakukan pemesanan makanan dan minuman "
    "secara mudah, cepat, dan nyaman tanpa perlu datang langsung ke restoran."
    "\n\n"
    "Restoran Nulla berlokasi di Jl. Kamp Wolker, Yabansai, Heram, Jayapura, "
    "Papua 99351, Indonesia, dan menyediakan layanan pemesanan online dengan "
    "pembayaran menggunakan QRIS serta gratis ongkir untuk setiap pesanan."
    "\n\n"
    "Untuk memulai, silakan tulis nama panggilan atau ID pelanggan Anda."
)

CHOOSE_PATH_MESSAGE = (
    "Baik. Apakah Anda ingin melihat daftar menu langsung, atau ingin saya "
    "berikan rekomendasi menu yang sesuai selera Anda?"
)

SPICY_QUESTION = (
    "Boleh saya tahu preferensi Anda terlebih dahulu, apakah Anda menyukai "
    "makanan pedas atau tidak pedas?"
)

QTY_QUESTION = (
    "Apakah Anda ingin menyesuaikan jumlah pesanan, atau masing-masing satu "
    "porsi? Atau ada yang ingin dibatalkan?"
)

ADDRESS_QUESTION = (
    "Terima kasih, pembayaran dikonfirmasi. Silakan tulis alamat pengiriman "
    "Anda dengan format [Nama Jalan, Kelurahan/Desa] beserta nomor WhatsApp "
    "yang dapat dihubungi oleh kurir."
)


def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def reload_menu_cache() -> None:
    global MENU_CACHE
    with db_connect() as conn:
        rows = conn.execute(
            """
            SELECT item_id, nama_menu, kategori, harga, is_spicy, deskripsi
            FROM menu
            ORDER BY item_id
            """
        ).fetchall()
    MENU_CACHE = {row["item_id"]: dict(row) for row in rows}


def get_menu_knowledge_base() -> str:
    lines = []
    for item in MENU_CACHE.values():
        spicy = "PEDAS" if item["is_spicy"] else "TIDAK PEDAS"
        lines.append(
            f"- {item['item_id']} | {item['nama_menu']} | "
            f"{item['kategori']} | {format_rupiah(item['harga'])} | "
            f"{spicy} | {item['deskripsi']}"
        )
    return "\n".join(lines)


def get_user_by_id(user_id: str) -> sqlite3.Row | None:
    with db_connect() as conn:
        return conn.execute(
            "SELECT user_id, name FROM users WHERE user_id = ?",
            (user_id.upper(),),
        ).fetchone()


def get_users_by_name(name: str) -> list[sqlite3.Row]:
    with db_connect() as conn:
        return conn.execute(
            """
            SELECT user_id, name
            FROM users
            WHERE name = ? COLLATE NOCASE
            ORDER BY CAST(SUBSTR(user_id, 2) AS INTEGER)
            """,
            (name,),
        ).fetchall()


def _used_numeric_ids(table: str, column: str) -> set[int]:
    allowed = {
        ("users", "user_id"),
        ("orders", "order_id"),
        ("recommendation_log", "log_id"),
    }
    if (table, column) not in allowed:
        raise ValueError("Nama tabel atau kolom ID tidak diizinkan.")
    with db_connect() as conn:
        rows = conn.execute(f"SELECT {column} FROM {table}").fetchall()
    return {
        int(match.group(1))
        for row in rows
        if (match := re.search(r"(\d+)$", row[0]))
    }


def next_user_id(exclude_key: str | None = None) -> str:
    used = _used_numeric_ids("users", "user_id")
    for key, session in SESSIONS.items():
        if key == exclude_key:
            continue
        match = re.fullmatch(r"U(\d+)", session.get("user_id", ""))
        if match:
            used.add(int(match.group(1)))

    number = 1
    while number in used:
        number += 1
    return f"U{number:03d}"


def next_db_id(
    conn: sqlite3.Connection, table: str, column: str, prefix: str
) -> str:
    allowed = {
        ("orders", "order_id", "O"),
        ("recommendation_log", "log_id", "R"),
    }
    if (table, column, prefix) not in allowed:
        raise ValueError("Generator ID tidak diizinkan.")
    rows = conn.execute(f"SELECT {column} FROM {table}").fetchall()
    used = {
        int(match.group(1))
        for row in rows
        if (match := re.search(r"(\d+)$", row[0]))
    }
    number = 1
    while number in used:
        number += 1
    return f"{prefix}{number:03d}"


def new_session() -> dict[str, Any]:
    return {
        "state": STATE_IDENTIFY,
        "user_id": "",
        "name": "",
        "is_new": False,
        "pending_existing_id": "",
        "pending_name": "",
        "preference": "",
        "cart": {},
        "current_recommendation": None,
        "recommended_ids": set(),
        "rejected_ids": set(),
        "rl_logs": [],
        "pending_spicy_ids": [],
        "pending_qty_ids": set(),
        "pending_cancel_id": "",
        "cancellation_notes": [],
        "payment_done": False,
        "address": "",
        "whatsapp": "",
        "llm_history": [],
    }


def session_key(update: Update) -> str:
    return f"{update.effective_chat.id}:{update.effective_user.id}"


def format_rupiah(value: int) -> str:
    return f"Rp {int(value):,}".replace(",", ".")


def normalize_text(value: str) -> str:
    value = unicodedata.normalize("NFKD", value)
    value = "".join(char for char in value if not unicodedata.combining(char))
    value = value.casefold()
    value = re.sub(r"[^a-z0-9+]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


EMOJI_RE = re.compile(
    "["
    "\U0001F1E6-\U0001F1FF"
    "\U0001F300-\U0001FAFF"
    "\U00002700-\U000027BF"
    "\U00002600-\U000026FF"
    "\U0000FE0F"
    "\U0000200D"
    "]+",
    flags=re.UNICODE,
)


def clean_output_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = EMOJI_RE.sub("", text)
    text = re.sub(r"[*_~`#]", "", text)
    text = re.sub(r"(?m)^\s*>\s?", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def parse_control_tags(text: str) -> tuple[str, dict[str, Any]]:
    """Normalisasi tag walau LLM mengubah spasi, garis bawah, atau kurung."""
    tags: dict[str, Any] = {
        "daftar": None,
        "show_rl": False,
        "finish": False,
    }
    text = text.replace("［", "[").replace("］", "]")

    daftar_pattern = re.compile(
        r"[\[\(\{<]\s*DAFTAR\s*(?::|=|-)\s*"
        r"([^\]\)\}>\n]{1,80})\s*[\]\)\}>]?",
        re.IGNORECASE,
    )
    daftar_match = daftar_pattern.search(text)
    if daftar_match:
        tags["daftar"] = daftar_match.group(1).strip()
        text = daftar_pattern.sub("", text)

    menu_pattern = re.compile(
        r"[\[\(\{<]?\s*TAUTAN[\s_-]*MENU\s*[\]\)\}>]?",
        re.IGNORECASE,
    )
    qris_pattern = re.compile(
        r"[\[\(\{<]?\s*TAUTAN[\s_-]*QRIS\s*[\]\)\}>]?",
        re.IGNORECASE,
    )
    tombol_pattern = re.compile(
        r"[\[\(\{<]?\s*TOMBOL[\s_-]*RL\s*[\]\)\}>]?",
        re.IGNORECASE,
    )
    selesai_pattern = re.compile(
        r"[\[\(\{<]?\s*SELESAI\s*[\]\)\}>]?",
        re.IGNORECASE,
    )

    text = menu_pattern.sub(URL_MENU, text)
    text = qris_pattern.sub(URL_QRIS, text)
    if tombol_pattern.search(text):
        tags["show_rl"] = True
        text = tombol_pattern.sub("", text)
    if selesai_pattern.search(text):
        tags["finish"] = True
        text = selesai_pattern.sub("", text)

    # Jangan pernah menampilkan control tag asing dari LLM kepada pengguna.
    text = re.sub(r"\[[A-Z][A-Z0-9 _:-]{2,80}\]", "", text)
    return clean_output_text(text), tags


async def send_text(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    text = clean_output_text(text)
    chunks: list[str] = []
    while len(text) > 3900:
        split_at = text.rfind("\n", 0, 3900)
        if split_at < 1000:
            split_at = 3900
        chunks.append(text[:split_at].strip())
        text = text[split_at:].strip()
    if text:
        chunks.append(text)

    for index, chunk in enumerate(chunks):
        markup = reply_markup if index == len(chunks) - 1 else None
        await context.bot.send_message(
            chat_id=chat_id,
            text=chunk,
            reply_markup=markup,
            disable_web_page_preview=True,
        )


async def send_tagged(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    text: str,
    rl_callback_data: tuple[str, str] | None = None,
) -> dict[str, Any]:
    clean_text, tags = parse_control_tags(text)
    keyboard = None
    if tags["show_rl"] and rl_callback_data:
        like_data, dislike_data = rl_callback_data
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("Suka", callback_data=like_data),
                    InlineKeyboardButton(
                        "Kurang Suka", callback_data=dislike_data
                    ),
                ]
            ]
        )
    await send_text(context, chat_id, clean_text, keyboard)
    return tags


def is_yes(text: str) -> bool:
    normalized = normalize_text(text)
    return bool(
        re.search(
            r"\b(iya|ya|yes|benar|betul|lanjut|jadi|setuju|boleh|oke|ok)\b",
            normalized,
        )
    )


def is_no(text: str) -> bool:
    normalized = normalize_text(text)
    return bool(
        re.search(
            r"\b(tidak|bukan|nggak|enggak|belum|no|jangan|batal)\b",
            normalized,
        )
    )


def confirms_current_order(text: str) -> bool:
    normalized = normalize_text(text)
    phrases = (
        "pesan itu saja",
        "itu saja",
        "itu aja",
        "cuma itu",
        "hanya itu",
        "segitu saja",
        "segitu aja",
        "tidak ada tambahan",
        "tidak ada lagi",
        "nggak ada tambahan",
        "gak ada tambahan",
        "sudah sesuai",
        "sudah pas",
        "cukup",
    )
    return is_yes(text) or normalized == "tidak ada" or any(
        phrase in normalized for phrase in phrases
    )


def wants_recommendation(text: str) -> bool:
    normalized = normalize_text(text)
    return any(
        word in normalized
        for word in ("rekomendasi", "rekomendasikan", "sarankan", "saran")
    )


def wants_menu_link(text: str) -> bool:
    normalized = normalize_text(text)
    phrases = (
        "daftar menu",
        "lihat menu",
        "kirim menu",
        "tautan menu",
        "menu langsung",
    )
    return any(phrase in normalized for phrase in phrases)


def wants_continue_payment(text: str) -> bool:
    normalized = normalize_text(text)
    phrases = (
        "lanjut pembayaran",
        "lanjut bayar",
        "bayar sekarang",
        "bayar pesanan tersisa",
        "pesanan tersisa saja",
        "pesanan tersisa aja",
        "lanjutkan pesanan tersisa",
    )
    return any(phrase in normalized for phrase in phrases)


def is_done(text: str) -> bool:
    return normalize_text(text) in {
        "done",
        "sudah bayar",
        "pembayaran selesai",
        "sudah dibayar",
    }


def asks_composition(text: str) -> bool:
    normalized = normalize_text(text)
    return any(
        phrase in normalized
        for phrase in (
            "apa isi",
            "isi dari",
            "komposisi",
            "bahan",
            "terbuat dari",
            "isinya apa",
        )
    )


def contains_cancel(text: str) -> bool:
    normalized = normalize_text(text)
    return any(word in normalized for word in ("batal", "batalkan", "hapus"))


def extract_name(text: str) -> str:
    text = re.sub(r"\bU\d{1,8}\b", "", text, flags=re.IGNORECASE)
    text = re.sub(
        r"(?i)^\s*(halo|hai|hi|nama saya|namaku|saya bernama|panggil saya|saya)\s*[:,-]?\s*",
        "",
        text,
    )
    text = re.sub(r"[^A-Za-zÀ-ÿ' -]", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -'")
    if not 1 < len(text) <= 60 or len(text.split()) > 6:
        return ""
    if normalize_text(text) in {"iya", "tidak", "rekomendasi", "daftar menu"}:
        return ""
    return " ".join(part.capitalize() for part in text.split())


def find_menu_mentions(text: str) -> list[dict[str, Any]]:
    normalized = normalize_text(text)
    occupied: list[tuple[int, int]] = []
    found: list[dict[str, Any]] = []

    items = sorted(
        MENU_CACHE.values(),
        key=lambda item: len(normalize_text(item["nama_menu"])),
        reverse=True,
    )
    for item in items:
        menu_name = normalize_text(item["nama_menu"])
        pattern = re.compile(rf"(?<![a-z0-9]){re.escape(menu_name)}(?![a-z0-9])")
        for match in pattern.finditer(normalized):
            span = match.span()
            if any(span[0] < end and span[1] > start for start, end in occupied):
                continue
            occupied.append(span)
            found.append(item)
            break

    id_matches = re.findall(r"\b[FD]\d{3,}\b", text.upper())
    for item_id in id_matches:
        item = MENU_CACHE.get(item_id)
        if item and item not in found:
            found.append(item)
    return found


def best_menu_match(text: str) -> dict[str, Any] | None:
    mentions = find_menu_mentions(text)
    if mentions:
        return mentions[0]
    normalized = normalize_text(text)
    if not normalized:
        return None
    scored = [
        (
            SequenceMatcher(
                None, normalized, normalize_text(item["nama_menu"])
            ).ratio(),
            item,
        )
        for item in MENU_CACHE.values()
    ]
    score, item = max(scored, key=lambda pair: pair[0])
    return item if score >= 0.48 else None


def extract_qty(text: str, menu_name: str) -> int | None:
    normalized = normalize_text(text)
    name = normalize_text(menu_name)
    position = normalized.find(name)
    if position < 0:
        return None
    before = normalized[max(0, position - 18) : position]
    after = normalized[position + len(name) : position + len(name) + 24]
    number_words = {
        "satu": "1",
        "dua": "2",
        "tiga": "3",
        "empat": "4",
        "lima": "5",
        "enam": "6",
        "tujuh": "7",
        "delapan": "8",
        "sembilan": "9",
        "sepuluh": "10",
    }
    for word, number in number_words.items():
        before = re.sub(rf"\b{word}\b", number, before)
        after = re.sub(rf"\b{word}\b", number, after)
    patterns = (
        re.search(r"\b(\d{1,2})\s*(?:x|porsi|buah|gelas|botol)?\s*$", before),
        re.search(r"^\s*(?:x\s*)?(\d{1,2})\b", after),
        re.search(r"\b(\d{1,2})\s*(?:x|porsi|buah|gelas|botol)\b", after),
        re.search(r"\b(\d{1,2})\s*(?:saja|doang)\b", after),
    )
    for match in patterns:
        if match:
            qty = int(match.group(1))
            if 1 <= qty <= 50:
                return qty
    return None


def extract_standalone_qty(text: str) -> int | None:
    normalized = normalize_text(text)
    number_words = {
        "satu": "1",
        "dua": "2",
        "tiga": "3",
        "empat": "4",
        "lima": "5",
        "enam": "6",
        "tujuh": "7",
        "delapan": "8",
        "sembilan": "9",
        "sepuluh": "10",
    }
    for word, number in number_words.items():
        normalized = re.sub(rf"\b{word}\b", number, normalized)

    matches = re.findall(
        r"\b(\d{1,2})\s*(?:x|porsi|buah|gelas|botol)\b",
        normalized,
    )
    if len(matches) != 1:
        return None
    qty = int(matches[0])
    return qty if 1 <= qty <= 50 else None


def food_preference_from_text(text: str) -> str:
    normalized = normalize_text(text)
    if re.search(r"\b(sedang|medium)\b", normalized):
        return "Sedang"
    if re.search(r"\b(tidak pedas|non pedas|tanpa pedas|tidak suka pedas)\b", normalized):
        return "Tidak Pedas"
    if re.search(r"\b(pedas|suka pedas)\b", normalized):
        return "Pedas"
    return ""


def _variant_similarity(item: dict[str, Any], candidate: dict[str, Any]) -> float:
    removable = {
        "pedas",
        "sambal",
        "extra",
        "super",
        "rica",
        "kecap",
        "balado",
        "matah",
    }
    left = [
        word
        for word in normalize_text(item["nama_menu"]).split()
        if word not in removable
    ]
    right = [
        word
        for word in normalize_text(candidate["nama_menu"]).split()
        if word not in removable
    ]
    score = SequenceMatcher(None, " ".join(left), " ".join(right)).ratio()
    if item["harga"] == candidate["harga"]:
        score += 0.15
    return score


def find_spicy_variant(
    item: dict[str, Any], want_spicy: bool
) -> dict[str, Any] | None:
    candidates = [
        candidate
        for candidate in MENU_CACHE.values()
        if candidate["kategori"] == "Makanan"
        and bool(candidate["is_spicy"]) == want_spicy
        and candidate["item_id"] != item["item_id"]
    ]
    if not candidates:
        return None
    best = max(candidates, key=lambda candidate: _variant_similarity(item, candidate))
    return best if _variant_similarity(item, best) >= 0.6 else None


def add_to_cart(
    session: dict[str, Any],
    item: dict[str, Any],
    qty: int = 1,
    note: str = "",
) -> None:
    session["cart"][item["item_id"]] = {
        "item_id": item["item_id"],
        "nama_menu": item["nama_menu"],
        "kategori": item["kategori"],
        "harga": item["harga"],
        "is_spicy": item["is_spicy"],
        "qty": qty,
        "note": note,
    }


def replace_cart_item(
    session: dict[str, Any],
    old_id: str,
    new_item: dict[str, Any],
    note: str = "",
) -> None:
    old = session["cart"].pop(old_id, None)
    add_to_cart(
        session,
        new_item,
        qty=old["qty"] if old else 1,
        note=note or (old["note"] if old else ""),
    )


def cart_total(session: dict[str, Any]) -> int:
    return sum(
        item["harga"] * item["qty"] for item in session["cart"].values()
    )


def cart_lines(session: dict[str, Any]) -> list[str]:
    lines = []
    for item in session["cart"].values():
        spicy = ""
        if item["kategori"] == "Makanan":
            spicy = ", Pedas" if item["is_spicy"] else ", Tidak Pedas"
        note = f" ({item['note']})" if item["note"] else ""
        subtotal = item["harga"] * item["qty"]
        lines.append(
            f"- {item['nama_menu']}{spicy} ({item['qty']}x){note} - "
            f"{format_rupiah(subtotal)}"
        )
    return lines


def build_bill(session: dict[str, Any]) -> str:
    title = (
        "Revisi pesanan Anda:"
        if session["cancellation_notes"]
        else "Ringkasan pesanan Anda:"
    )
    lines = [title, *cart_lines(session), f"Total: {format_rupiah(cart_total(session))}"]
    lines.append(
        "Silakan scan QRIS pada tautan berikut [TAUTAN_QRIS] dengan nominal "
        f"{format_rupiah(cart_total(session))}. Jika pembayaran sudah selesai, "
        'balas dengan "Done".'
    )
    return "\n".join(lines)


def time_context() -> str:
    hour = datetime.now().hour
    if hour < 11:
        return "pagi"
    if hour < 15:
        return "siang"
    if hour < 18:
        return "sore"
    return "malam"


def choose_recommendation(
    session: dict[str, Any], category: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    candidates = [
        item
        for item in MENU_CACHE.values()
        if item["kategori"] == category
        and item["item_id"] not in session["recommended_ids"]
    ]
    if category == "Makanan":
        wants_spicy = session["preference"] in {"Pedas", "Sedang"}
        candidates = [
            item for item in candidates if bool(item["is_spicy"]) == wants_spicy
        ]
    if not candidates:
        session["recommended_ids"] = {
            item_id
            for item_id in session["recommended_ids"]
            if MENU_CACHE[item_id]["kategori"] != category
        }
        return choose_recommendation(session, category)

    context_state = {
        "state": "contextual_bandit",
        "kategori": category,
        "preferensi_pedas": session["preference"] or "Tidak Berlaku",
        "waktu": time_context(),
    }

    scores: dict[str, float] = {}
    with db_connect() as conn:
        for item in candidates:
            personal = conn.execute(
                """
                SELECT COUNT(*) AS total, COALESCE(SUM(reward), 0) AS likes
                FROM recommendation_log
                WHERE user_id = ? AND recommended_item_id = ?
                """,
                (session["user_id"], item["item_id"]),
            ).fetchone()
            global_row = conn.execute(
                """
                SELECT COUNT(*) AS total, COALESCE(SUM(reward), 0) AS likes
                FROM recommendation_log
                WHERE recommended_item_id = ?
                """,
                (item["item_id"],),
            ).fetchone()
            personal_rate = (personal["likes"] + 1) / (personal["total"] + 2)
            global_rate = (global_row["likes"] + 1) / (global_row["total"] + 2)
            scores[item["item_id"]] = (0.75 * personal_rate) + (
                0.25 * global_rate
            )

    # Epsilon-greedy: 15% eksplorasi, selain itu eksploitasi skor historis.
    if random.random() < 0.15:
        chosen = random.choice(candidates)
    else:
        best_score = max(scores[item["item_id"]] for item in candidates)
        best_items = [
            item
            for item in candidates
            if scores[item["item_id"]] == best_score
        ]
        chosen = random.choice(best_items)

    session["recommended_ids"].add(chosen["item_id"])
    return chosen, context_state


def recommendation_message(
    item: dict[str, Any], session: dict[str, Any]
) -> str:
    lines = [
        "Berikut rekomendasi menu untuk Anda:",
        f"- {item['nama_menu']} - {format_rupiah(item['harga'])}",
    ]
    if item["kategori"] == "Makanan" and session["preference"] == "Sedang":
        lines.append(
            "Kami merekomendasikan menu ini karena memiliki tingkat kepedasan "
            "yang bisa disesuaikan dengan selera Anda."
        )
    lines.append("Apakah rekomendasi ini sesuai? [TOMBOL_RL]")
    return "\n".join(lines)


async def offer_recommendation(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    session: dict[str, Any],
    category: str,
) -> None:
    item, context_state = choose_recommendation(session, category)
    nonce = secrets.token_hex(4)
    session["current_recommendation"] = {
        "item_id": item["item_id"],
        "nonce": nonce,
        "context": context_state,
    }
    session["state"] = (
        STATE_RECO_FOOD if category == "Makanan" else STATE_RECO_DRINK
    )
    await send_tagged(
        context,
        chat_id,
        recommendation_message(item, session),
        (
            f"like|{nonce}|{item['item_id']}",
            f"dislike|{nonce}|{item['item_id']}",
        ),
    )


def build_system_prompt(session: dict[str, Any]) -> str:
    cart_json = json.dumps(
        list(session["cart"].values()), ensure_ascii=False, separators=(",", ":")
    )
    return f"""
Anda adalah asisten virtual resmi Restoran Nulla di Jayapura.
Model: pendamping bahasa dan RAG saja. Python adalah satu-satunya pengendali state.

ATURAN MUTLAK:
1. Gunakan bahasa Indonesia formal, kata "Anda" dan "kami".
2. Dilarang memakai emoji, Markdown, tanda bintang, atau membuat data menu.
3. Jawab hanya berdasarkan KNOWLEDGE BASE. Jika data tidak ada, katakan tidak tahu.
4. Dilarang mengubah tahap, menambahkan item, menghitung tagihan, mengirim QRIS,
   menyatakan pembayaran selesai, atau mengakhiri sesi atas inisiatif sendiri.
5. Dilarang merekomendasikan makanan sebelum preferensi pedas dijawab.
6. Dilarang menganggap menu ditolak sebagai pesanan.
7. Dilarang menampilkan tag kontrol dalam jawaban biasa.

STATE MACHINE RESMI:
pendaftaran_identitas -> konfirmasi pelanggan -> pilihan_jalur ->
filter_pedas -> rekomendasi_makanan -> rekomendasi_minuman ->
konfirmasi_jumlah -> menunggu_pembayaran -> alamat_pengiriman ->
pertanyaan_penutup -> selesai.

TAG INTERNAL YANG DIKENALI PYTHON:
[DAFTAR: Nama], [TAUTAN_MENU], [TOMBOL_RL], [TAUTAN_QRIS], [SELESAI].
Tag hanya boleh dipakai jika Python secara eksplisit memintanya.

TAHAP SAAT INI: {session["state"]}
NAMA: {session["name"] or "belum diketahui"}
USER ID: {session["user_id"] or "belum dialokasikan"}
PREFERENSI PEDAS: {session["preference"] or "belum diketahui"}
KERANJANG RAM: {cart_json}

KNOWLEDGE BASE MENU:
{get_menu_knowledge_base()}
""".strip()


async def ask_llm(session: dict[str, Any], user_text: str) -> str:
    messages = [{"role": "system", "content": build_system_prompt(session)}]
    messages.extend(session["llm_history"][-6:])
    messages.append({"role": "user", "content": user_text})
    try:
        completion = await client.chat.completions.create(
            model=MODEL_NAME,
            messages=messages,
            temperature=0.0,
            timeout=30.0,
        )
        raw = completion.choices[0].message.content or ""
        clean, _ = parse_control_tags(raw)
        if not clean:
            raise ValueError("LLM mengembalikan respons kosong.")
        session["llm_history"].extend(
            [
                {"role": "user", "content": user_text},
                {"role": "assistant", "content": clean},
            ]
        )
        session["llm_history"] = session["llm_history"][-8:]
        return clean
    except Exception as exc:
        LOGGER.warning("LLM fallback gagal: %s", exc)
        return (
            "Mohon maaf, saya belum dapat menjawab pertanyaan tersebut. "
            "Silakan lanjutkan sesuai pilihan pada tahap pemesanan saat ini."
        )


def composition_answer(text: str) -> str | None:
    if not asks_composition(text):
        return None
    item = best_menu_match(text)
    if not item:
        return (
            "Mohon sebutkan nama menu yang ingin Anda ketahui komposisinya."
        )
    return f"{item['nama_menu']}: {item['deskripsi']}"


def update_cart_quantities(session: dict[str, Any], text: str) -> bool:
    normalized = normalize_text(text)
    changed = False
    if any(
        phrase in normalized
        for phrase in (
            "masing masing satu",
            "masing masing 1",
            "satu porsi masing masing",
        )
    ):
        for item in session["cart"].values():
            item["qty"] = 1
        session["pending_qty_ids"].clear()
        return True

    for item in session["cart"].values():
        qty = extract_qty(text, item["nama_menu"])
        if qty is not None:
            item["qty"] = qty
            session["pending_qty_ids"].discard(item["item_id"])
            changed = True

    standalone_qty = extract_standalone_qty(text)
    if standalone_qty is not None and len(session["cart"]) == 1:
        item = next(iter(session["cart"].values()))
        item["qty"] = standalone_qty
        session["pending_qty_ids"].discard(item["item_id"])
        changed = True
    return changed


def identify_cancel_target(session: dict[str, Any], text: str) -> str:
    normalized = normalize_text(text)
    if "semua" in normalized:
        return "ALL"

    for item_id, item in session["cart"].items():
        if normalize_text(item["nama_menu"]) in normalized:
            return item_id

    filler_words = {
        "batal",
        "batalkan",
        "hapus",
        "menu",
        "pesanan",
        "makanan",
        "makanannya",
        "minuman",
        "minumannya",
        "yang",
        "nya",
    }
    fuzzy_query = " ".join(
        word for word in normalized.split() if word not in filler_words
    )
    if fuzzy_query:
        scored_targets = sorted(
            (
                SequenceMatcher(
                    None,
                    fuzzy_query,
                    normalize_text(item["nama_menu"]),
                ).ratio(),
                item_id,
            )
            for item_id, item in session["cart"].items()
        )
        best_score, best_id = scored_targets[-1]
        second_score = scored_targets[-2][0] if len(scored_targets) > 1 else 0.0
        if best_score >= 0.72 and best_score - second_score >= 0.12:
            return best_id

    category = ""
    if re.search(r"\b(minuman|minumannya|drink)\b", normalized):
        category = "Minuman"
    elif re.search(r"\b(makanan|makanannya|food)\b", normalized):
        category = "Makanan"
    if category:
        category_items = [
            item_id
            for item_id, item in session["cart"].items()
            if item["kategori"] == category
        ]
        if len(category_items) == 1:
            return category_items[0]

    if len(session["cart"]) == 1:
        return next(iter(session["cart"]))
    return ""


def cancellation_target_prompt(session: dict[str, Any]) -> str:
    choices = "\n".join(
        f"- {item['nama_menu']}" for item in session["cart"].values()
    )
    return (
        "Menu mana yang ingin Anda batalkan? Silakan tulis salah satu nama "
        f"menu berikut:\n{choices}"
    )


async def begin_cancellation(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    session: dict[str, Any],
    text: str,
) -> None:
    target = identify_cancel_target(session, text)
    if not target:
        session["state"] = STATE_CANCEL_TARGET
        await send_text(
            context,
            chat_id,
            cancellation_target_prompt(session),
        )
        return
    session["pending_cancel_id"] = target
    session["state"] = STATE_CANCEL_REASON
    await send_text(context, chat_id, "Baik, boleh saya tahu alasan pembatalannya?")


async def handle_cancel_target(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    session: dict[str, Any],
    text: str,
) -> None:
    target = identify_cancel_target(session, text)
    if not target:
        await send_text(context, chat_id, cancellation_target_prompt(session))
        return
    session["pending_cancel_id"] = target
    session["state"] = STATE_CANCEL_REASON
    await send_text(context, chat_id, "Baik, boleh saya tahu alasan pembatalannya?")


def add_direct_items(
    session: dict[str, Any], text: str
) -> tuple[list[str], bool]:
    mentions = find_menu_mentions(text)
    explicit_preference = food_preference_from_text(text)
    pending_spicy: list[str] = []
    all_quantities_explicit = bool(mentions)

    for original in mentions:
        item = original
        note = ""
        if item["kategori"] == "Makanan" and explicit_preference:
            want_spicy = explicit_preference in {"Pedas", "Sedang"}
            if bool(item["is_spicy"]) != want_spicy:
                item = find_spicy_variant(item, want_spicy) or item
            if explicit_preference == "Sedang" and item["is_spicy"]:
                note = "Tingkat pedas disesuaikan sedang"

        qty = extract_qty(text, original["nama_menu"])
        if qty is None:
            all_quantities_explicit = False
            qty = 1
            session["pending_qty_ids"].add(item["item_id"])
        else:
            session["pending_qty_ids"].discard(item["item_id"])
        add_to_cart(session, item, qty, note)

        if (
            item["kategori"] == "Makanan"
            and not explicit_preference
            and "pedas" not in normalize_text(original["nama_menu"])
            and find_spicy_variant(item, True)
        ):
            pending_spicy.append(item["item_id"])

    return pending_spicy, all_quantities_explicit


async def finish_direct_items(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    session: dict[str, Any],
    all_quantities_explicit: bool = False,
) -> None:
    if not session["cart"]:
        session["state"] = STATE_DIRECT_ORDER
        await send_text(
            context,
            chat_id,
            "Mohon tulis nama menu yang ingin Anda pesan.",
        )
        return
    if all_quantities_explicit:
        session["state"] = STATE_WAIT_PAYMENT
        await send_tagged(context, chat_id, build_bill(session))
        return
    session["state"] = STATE_CONFIRM_QTY
    await send_text(
        context,
        chat_id,
        "Baik. Untuk jumlah pesanan, apakah masing-masing 1 porsi? "
        "Atau ada tambahan menu lain yang ingin dipesan?",
    )


async def process_direct_order(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    session: dict[str, Any],
    text: str,
) -> None:
    pending_spicy, all_explicit = add_direct_items(session, text)
    if not find_menu_mentions(text):
        await send_text(
            context,
            chat_id,
            "Saya belum menemukan nama menu tersebut. Silakan periksa daftar "
            f"menu di {URL_MENU}, lalu tulis nama menu yang ingin dipesan.",
        )
        return
    if pending_spicy:
        session["pending_spicy_ids"] = pending_spicy
        session["state"] = STATE_DIRECT_SPICY
        item = session["cart"][pending_spicy[0]]
        await send_text(
            context,
            chat_id,
            f"Untuk {item['nama_menu']}-nya, Anda ingin yang pedas atau tidak pedas?",
        )
        return
    await finish_direct_items(context, chat_id, session, all_explicit)


def parse_address(text: str) -> tuple[str, str]:
    phone_match = re.search(
        r"(?<!\d)(?:\+?62|0)[\d\s-]{8,16}\d(?!\d)", text
    )
    if not phone_match:
        return "", ""
    whatsapp = re.sub(r"\D", "", phone_match.group(0))
    if whatsapp.startswith("62"):
        whatsapp = "0" + whatsapp[2:]
    address = (text[: phone_match.start()] + text[phone_match.end() :]).strip()
    address = address.strip(" ,;.-")
    if len(address) < 8 or not 10 <= len(whatsapp) <= 15:
        return "", ""
    return address, whatsapp


def save_completed_session(session: dict[str, Any]) -> None:
    if (
        not session["payment_done"]
        or not session["address"]
        or not session["whatsapp"]
        or not session["cart"]
    ):
        raise ValueError("Sesi belum memenuhi syarat untuk disimpan.")

    items = [
        {
            "item_id": item["item_id"],
            "nama_menu": item["nama_menu"],
            "qty": item["qty"],
            "harga_satuan": item["harga"],
            "subtotal": item["harga"] * item["qty"],
            "catatan": item["note"],
        }
        for item in session["cart"].values()
    ]

    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT name FROM users WHERE user_id = ?",
            (session["user_id"],),
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO users (user_id, name) VALUES (?, ?)",
                (session["user_id"], session["name"]),
            )

        order_id = next_db_id(conn, "orders", "order_id", "O")
        conn.execute(
            """
            INSERT INTO orders (
                order_id, user_id, items_json, total_harga, status,
                alamat_pengiriman, nomor_whatsapp
            ) VALUES (?, ?, ?, ?, 'Selesai', ?, ?)
            """,
            (
                order_id,
                session["user_id"],
                json.dumps(items, ensure_ascii=False, separators=(",", ":")),
                cart_total(session),
                session["address"],
                session["whatsapp"],
            ),
        )

        for log in session["rl_logs"]:
            log_id = next_db_id(
                conn, "recommendation_log", "log_id", "R"
            )
            conn.execute(
                """
                INSERT INTO recommendation_log (
                    log_id, user_id, context_state, recommended_item_id, reward
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    log_id,
                    session["user_id"],
                    json.dumps(
                        log["context"],
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                    log["item_id"],
                    log["reward"],
                ),
            )

        conn.commit()


def final_summary(session: dict[str, Any]) -> str:
    return "\n".join(
        [
            "Terima kasih! Pesanan Anda sedang kami proses. Anda akan "
            "mendapatkan notifikasi WhatsApp ketika kurir siap mengantar "
            "pesanan.",
            "",
            "Ringkasan Pemesanan (Final):",
            f"{session['name']} ({session['user_id']}) - "
            f"{session['address']}; {session['whatsapp']}",
            *cart_lines(session),
            f"Total Harga Pesanan: {format_rupiah(cart_total(session))}",
            "[SELESAI]",
        ]
    )


async def complete_session(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    key: str,
    session: dict[str, Any],
) -> None:
    clean_final, tags = parse_control_tags(final_summary(session))
    if not tags["finish"]:
        raise RuntimeError("Tag penutup sesi tidak terdeteksi.")
    save_completed_session(session)
    await send_text(context, chat_id, clean_final)
    SESSIONS.pop(key, None)
    LOGGER.info("Sesi %s selesai dan memori RAM dihancurkan.", key)


async def start_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    key = session_key(update)
    SESSIONS[key] = new_session()
    await send_text(context, update.effective_chat.id, WELCOME_MESSAGE)


async def handle_button(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    await query.answer()
    key = session_key(update)
    session = SESSIONS.get(key)
    if not session:
        await query.edit_message_reply_markup(reply_markup=None)
        await send_text(
            context,
            update.effective_chat.id,
            "Sesi ini sudah berakhir. Silakan kirim /start untuk memulai kembali.",
        )
        return

    parts = (query.data or "").split("|")
    current = session.get("current_recommendation")
    if (
        len(parts) != 3
        or parts[0] not in {"like", "dislike"}
        or not current
        or parts[1] != current["nonce"]
        or parts[2] != current["item_id"]
    ):
        await query.edit_message_reply_markup(reply_markup=None)
        await send_text(
            context,
            update.effective_chat.id,
            "Pilihan rekomendasi tersebut sudah tidak aktif.",
        )
        return

    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        pass

    action, _, item_id = parts
    item = MENU_CACHE[item_id]
    reward = 1 if action == "like" else 0
    session["rl_logs"].append(
        {
            "item_id": item_id,
            "context": current["context"],
            "reward": reward,
        }
    )
    session["current_recommendation"] = None

    if action == "dislike":
        session["cart"].pop(item_id, None)
        session["rejected_ids"].add(item_id)
        await offer_recommendation(
            context, update.effective_chat.id, session, item["kategori"]
        )
        return

    note = ""
    if item["kategori"] == "Makanan" and session["preference"] == "Sedang":
        note = "Tingkat pedas disesuaikan sedang"
    add_to_cart(session, item, note=note)
    if item["kategori"] == "Makanan":
        await offer_recommendation(
            context, update.effective_chat.id, session, "Minuman"
        )
    else:
        session["state"] = STATE_CONFIRM_QTY
        await send_text(context, update.effective_chat.id, QTY_QUESTION)


async def handle_identify(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    key: str,
    session: dict[str, Any],
    text: str,
) -> None:
    id_match = re.search(r"\bU\d{1,8}\b", text.upper())
    if id_match:
        user = get_user_by_id(id_match.group(0))
        if not user:
            await send_text(
                context,
                chat_id,
                "ID tersebut belum tersedia. Silakan tulis nama panggilan Anda.",
            )
            return
        session["pending_existing_id"] = user["user_id"]
        session["pending_name"] = user["name"]
        session["state"] = STATE_CONFIRM_EXISTING
        await send_text(
            context,
            chat_id,
            f"Nama Anda sudah tersedia di daftar riwayat pelanggan kami "
            f"dengan ID {user['user_id']}. Apakah benar?",
        )
        return

    name = extract_name(text)
    if not name:
        await send_text(
            context,
            chat_id,
            "Mohon tulis nama panggilan atau ID pelanggan Anda.",
        )
        return

    matches = get_users_by_name(name)
    if matches:
        user = matches[0]
        session["pending_existing_id"] = user["user_id"]
        session["pending_name"] = name
        session["state"] = STATE_CONFIRM_EXISTING
        await send_text(
            context,
            chat_id,
            f"Nama Anda sudah tersedia di daftar riwayat pelanggan kami "
            f"dengan ID {user['user_id']}. Apakah benar?",
        )
        return

    session["name"] = name
    session["user_id"] = next_user_id(exclude_key=key)
    session["is_new"] = True
    session["state"] = STATE_CONFIRM_NEW
    await send_text(
        context,
        chat_id,
        "Nama Anda belum tersedia di daftar riwayat pelanggan kami. Kami akan "
        "mendaftarkan Anda sebagai pelanggan baru. ID Anda sekarang adalah "
        f"{session['user_id']} ({name}). Apakah Anda ingin melanjutkan "
        "pemesanan?",
    )


async def handle_confirm_existing(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    key: str,
    session: dict[str, Any],
    text: str,
) -> None:
    normalized = normalize_text(text)
    if is_yes(text) and "bukan" not in normalized:
        session["user_id"] = session["pending_existing_id"]
        user = get_user_by_id(session["user_id"])
        session["name"] = user["name"] if user else session["pending_name"]
        session["is_new"] = False
        session["state"] = STATE_CHOOSE_PATH
        await send_text(context, chat_id, CHOOSE_PATH_MESSAGE)
        return
    if is_no(text) or any(
        phrase in normalized
        for phrase in ("baru pertama", "orang baru", "bukan saya")
    ):
        session["name"] = session["pending_name"]
        session["user_id"] = next_user_id(exclude_key=key)
        session["is_new"] = True
        session["state"] = STATE_CONFIRM_NEW
        await send_text(
            context,
            chat_id,
            "Baik, berarti kebetulan nama yang sama. Kami akan mendaftarkan "
            "Anda sebagai pelanggan baru. ID Anda sekarang adalah "
            f"{session['user_id']} ({session['name']}). Apakah Anda ingin "
            "melanjutkan pemesanan?",
        )
        return
    await send_text(context, chat_id, "Mohon jawab apakah data tersebut benar.")


async def handle_confirm_new(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    key: str,
    session: dict[str, Any],
    text: str,
) -> None:
    if is_yes(text):
        session["state"] = STATE_CHOOSE_PATH
        await send_text(context, chat_id, CHOOSE_PATH_MESSAGE)
        return
    if is_no(text):
        SESSIONS.pop(key, None)
        await send_text(
            context,
            chat_id,
            "Baik, sesi dibatalkan dan tidak ada data yang disimpan.",
        )
        return
    await send_text(
        context,
        chat_id,
        "Mohon jawab apakah Anda ingin melanjutkan pemesanan.",
    )


async def handle_choose_path(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    session: dict[str, Any],
    text: str,
) -> None:
    if session["cart"] and wants_continue_payment(text):
        session["state"] = STATE_WAIT_PAYMENT
        await send_tagged(context, chat_id, build_bill(session))
        return
    if wants_recommendation(text):
        session["state"] = STATE_SPICY
        await send_text(context, chat_id, SPICY_QUESTION)
        return
    if wants_menu_link(text):
        session["state"] = STATE_DIRECT_ORDER
        await send_tagged(
            context,
            chat_id,
            "Berikut tautan daftar menu kami: [TAUTAN_MENU]\n"
            "Silakan tulis menu yang ingin Anda pesan.",
        )
        return
    if find_menu_mentions(text):
        session["state"] = STATE_DIRECT_ORDER
        await process_direct_order(context, chat_id, session, text)
        return
    await send_text(context, chat_id, CHOOSE_PATH_MESSAGE)


async def handle_spicy(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    session: dict[str, Any],
    text: str,
) -> None:
    preference = food_preference_from_text(text)
    if not preference:
        await send_text(
            context,
            chat_id,
            "Mohon jawab dengan pilihan Pedas, Sedang, atau Tidak Pedas.",
        )
        return
    session["preference"] = preference
    await offer_recommendation(context, chat_id, session, "Makanan")


async def handle_direct_spicy(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    session: dict[str, Any],
    text: str,
) -> None:
    preference = food_preference_from_text(text)
    if not preference:
        await send_text(
            context,
            chat_id,
            "Mohon jawab Pedas, Sedang, atau Tidak Pedas.",
        )
        return
    old_id = session["pending_spicy_ids"].pop(0)
    old = MENU_CACHE[old_id]
    want_spicy = preference in {"Pedas", "Sedang"}
    variant = old if bool(old["is_spicy"]) == want_spicy else find_spicy_variant(
        old, want_spicy
    )
    note = "Tingkat pedas disesuaikan sedang" if preference == "Sedang" else ""
    if variant:
        replace_cart_item(session, old_id, variant, note)
        if old_id in session["pending_qty_ids"]:
            session["pending_qty_ids"].discard(old_id)
            session["pending_qty_ids"].add(variant["item_id"])

        standalone_qty = extract_standalone_qty(text)
        if standalone_qty is not None:
            session["cart"][variant["item_id"]]["qty"] = standalone_qty
            session["pending_qty_ids"].discard(variant["item_id"])

    if session["pending_spicy_ids"]:
        next_item = session["cart"][session["pending_spicy_ids"][0]]
        await send_text(
            context,
            chat_id,
            f"Untuk {next_item['nama_menu']}-nya, Anda ingin yang pedas "
            "atau tidak pedas?",
        )
        return
    all_explicit = not session["pending_qty_ids"]
    await finish_direct_items(context, chat_id, session, all_explicit)


async def handle_confirm_qty(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    session: dict[str, Any],
    text: str,
) -> None:
    if contains_cancel(text):
        await begin_cancellation(context, chat_id, session, text)
        return
    if find_menu_mentions(text) and any(
        item["item_id"] not in session["cart"] for item in find_menu_mentions(text)
    ):
        await process_direct_order(context, chat_id, session, text)
        return
    changed = update_cart_quantities(session, text)
    normalized = normalize_text(text)
    agreed = confirms_current_order(text) or "masing masing" in normalized
    if changed or agreed:
        session["state"] = STATE_WAIT_PAYMENT
        await send_tagged(context, chat_id, build_bill(session))
        return
    await send_text(context, chat_id, QTY_QUESTION)


async def handle_wait_payment(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    session: dict[str, Any],
    text: str,
) -> None:
    if is_done(text):
        session["payment_done"] = True
        session["state"] = STATE_WAIT_ADDRESS
        await send_text(context, chat_id, ADDRESS_QUESTION)
        return
    if contains_cancel(text):
        await begin_cancellation(context, chat_id, session, text)
        return
    changed = update_cart_quantities(session, text)
    new_mentions = [
        item
        for item in find_menu_mentions(text)
        if item["item_id"] not in session["cart"]
    ]
    if new_mentions:
        await process_direct_order(context, chat_id, session, text)
        return
    if changed:
        await send_tagged(context, chat_id, build_bill(session))
        return
    await send_text(
        context,
        chat_id,
        'Jika pembayaran sudah selesai, silakan balas dengan "Done".',
    )


async def handle_cancel_reason(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    session: dict[str, Any],
    text: str,
) -> None:
    reason = clean_output_text(text)
    if len(reason) < 2:
        await send_text(context, chat_id, "Mohon tulis alasan pembatalannya.")
        return
    target = session["pending_cancel_id"]
    if target == "ALL":
        cancelled_names = [item["nama_menu"] for item in session["cart"].values()]
        session["cart"].clear()
        session["pending_qty_ids"].clear()
        session["pending_spicy_ids"].clear()
    else:
        item = session["cart"].pop(target, None)
        cancelled_names = [item["nama_menu"]] if item else []
        session["pending_qty_ids"].discard(target)
        session["pending_spicy_ids"] = [
            item_id for item_id in session["pending_spicy_ids"] if item_id != target
        ]
    session["cancellation_notes"].append(
        {"items": cancelled_names, "reason": reason}
    )
    session["pending_cancel_id"] = ""
    session["payment_done"] = False
    session["state"] = STATE_CHOOSE_PATH
    if session["cart"]:
        next_step_message = (
            "Baik, pesanan tersebut telah dibatalkan. Apakah Anda ingin saya "
            "rekomendasikan menu kembali, melihat daftar menu, atau lanjutkan "
            "pembayaran dengan pesanan tersisa?"
        )
    else:
        next_step_message = (
            "Baik, pesanan tersebut telah dibatalkan. Apakah Anda ingin saya "
            "rekomendasikan menu kembali, atau ingin melihat daftar menu dan "
            "memilih sendiri?"
        )
    await send_text(
        context,
        chat_id,
        next_step_message,
    )


async def handle_wait_address(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    session: dict[str, Any],
    text: str,
) -> None:
    address, whatsapp = parse_address(text)
    if not address:
        await send_text(
            context,
            chat_id,
            "Mohon tulis alamat lengkap beserta nomor WhatsApp yang dapat "
            "dihubungi oleh kurir.",
        )
        return
    session["address"] = address
    session["whatsapp"] = whatsapp
    session["state"] = STATE_PRE_END
    await send_text(
        context,
        chat_id,
        "Baik, terima kasih. Apakah ada yang ingin Anda tanyakan sebelum kami "
        "mengakhiri sesi ini?",
    )


async def handle_pre_end(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    key: str,
    session: dict[str, Any],
    text: str,
) -> None:
    if is_no(text) or normalize_text(text) in {"tidak ada", "cukup"}:
        await complete_session(context, chat_id, key, session)
        return
    answer = await ask_llm(session, text)
    await send_text(
        context,
        chat_id,
        answer
        + "\n\nApakah ada pertanyaan lain sebelum kami mengakhiri sesi ini?",
    )


async def handle_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not update.message or not update.message.text:
        return
    key = session_key(update)
    if key not in SESSIONS:
        SESSIONS[key] = new_session()
        await send_text(context, update.effective_chat.id, WELCOME_MESSAGE)

    session = SESSIONS[key]
    chat_id = update.effective_chat.id
    text = update.message.text.strip()

    composition = composition_answer(text)
    if composition:
        suffix = ""
        if session["state"] == STATE_IDENTIFY:
            suffix = "\n\nUntuk memulai pesanan, silakan tulis nama panggilan atau ID Anda."
        elif session["state"] == STATE_PRE_END:
            suffix = "\n\nApakah ada pertanyaan lain sebelum kami mengakhiri sesi ini?"
        await send_text(context, chat_id, composition + suffix)
        return

    state = session["state"]
    if state == STATE_IDENTIFY:
        await handle_identify(context, chat_id, key, session, text)
    elif state == STATE_CONFIRM_EXISTING:
        await handle_confirm_existing(context, chat_id, key, session, text)
    elif state == STATE_CONFIRM_NEW:
        await handle_confirm_new(context, chat_id, key, session, text)
    elif state == STATE_CHOOSE_PATH:
        await handle_choose_path(context, chat_id, session, text)
    elif state == STATE_SPICY:
        await handle_spicy(context, chat_id, session, text)
    elif state in {STATE_RECO_FOOD, STATE_RECO_DRINK}:
        await send_text(
            context,
            chat_id,
            "Silakan pilih tombol Suka atau Kurang Suka pada rekomendasi "
            "terakhir.",
        )
    elif state == STATE_DIRECT_ORDER:
        await process_direct_order(context, chat_id, session, text)
    elif state == STATE_DIRECT_SPICY:
        await handle_direct_spicy(context, chat_id, session, text)
    elif state == STATE_CONFIRM_QTY:
        await handle_confirm_qty(context, chat_id, session, text)
    elif state == STATE_WAIT_PAYMENT:
        await handle_wait_payment(context, chat_id, session, text)
    elif state == STATE_CANCEL_TARGET:
        await handle_cancel_target(context, chat_id, session, text)
    elif state == STATE_CANCEL_REASON:
        await handle_cancel_reason(context, chat_id, session, text)
    elif state == STATE_WAIT_ADDRESS:
        await handle_wait_address(context, chat_id, session, text)
    elif state == STATE_PRE_END:
        await handle_pre_end(context, chat_id, key, session, text)
    else:
        LOGGER.error("State tidak dikenal: %s", state)
        session["state"] = STATE_CHOOSE_PATH
        await send_text(context, chat_id, CHOOSE_PATH_MESSAGE)


async def error_handler(
    update: object, context: ContextTypes.DEFAULT_TYPE
) -> None:
    LOGGER.exception("Kesalahan saat memproses update:", exc_info=context.error)
    if isinstance(update, Update) and update.effective_chat:
        await send_text(
            context,
            update.effective_chat.id,
            "Mohon maaf, terjadi gangguan sementara. Silakan ulangi pesan Anda.",
        )


def validate_runtime() -> None:
    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_TOKEN tidak ditemukan di file .env.")
    if not OPENROUTER_API_KEY:
        raise RuntimeError("OPENROUTER_API_KEY tidak ditemukan di file .env.")
    if not DB_PATH.exists():
        raise RuntimeError(
            "restoran.db belum tersedia. Jalankan setup_db.py terlebih dahulu."
        )
    reload_menu_cache()
    if len(MENU_CACHE) != 80:
        raise RuntimeError("Database harus berisi tepat 80 menu.")


def main() -> None:
    validate_runtime()
    application = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .concurrent_updates(False)
        .build()
    )
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CallbackQueryHandler(handle_button))
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message)
    )
    application.add_error_handler(error_handler)
    LOGGER.info("Bot Restoran Nulla siap. State machine deterministik aktif.")
    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()