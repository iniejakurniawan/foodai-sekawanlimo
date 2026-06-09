from pathlib import Path
import sqlite3


BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "restoran.db"
DUMMY_DATA_PATH = BASE_DIR / "dummy_data.sql"


SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

DROP TABLE IF EXISTS recommendation_log;
DROP TABLE IF EXISTS orders;
DROP TABLE IF EXISTS menu;
DROP TABLE IF EXISTS users;

CREATE TABLE users (
    user_id TEXT PRIMARY KEY
        CHECK(
            LENGTH(user_id) >= 4
            AND SUBSTR(user_id, 1, 1) = 'U'
            AND SUBSTR(user_id, 2) NOT GLOB '*[^0-9]*'
        ),
    name TEXT NOT NULL COLLATE NOCASE
);

CREATE TABLE menu (
    item_id TEXT PRIMARY KEY
        CHECK(
            LENGTH(item_id) >= 4
            AND SUBSTR(item_id, 1, 1) IN ('F', 'D')
            AND SUBSTR(item_id, 2) NOT GLOB '*[^0-9]*'
        ),
    nama_menu TEXT NOT NULL UNIQUE COLLATE NOCASE,
    kategori TEXT NOT NULL
        CHECK(kategori IN ('Makanan', 'Minuman')),
    harga INTEGER NOT NULL CHECK(harga > 0),
    is_spicy INTEGER NOT NULL DEFAULT 0
        CHECK(is_spicy IN (0, 1)),
    deskripsi TEXT NOT NULL
);

CREATE TABLE orders (
    order_id TEXT PRIMARY KEY
        CHECK(
            LENGTH(order_id) >= 4
            AND SUBSTR(order_id, 1, 1) = 'O'
            AND SUBSTR(order_id, 2) NOT GLOB '*[^0-9]*'
        ),
    user_id TEXT NOT NULL,
    items_json TEXT NOT NULL CHECK(json_valid(items_json)),
    total_harga INTEGER NOT NULL CHECK(total_harga >= 0),
    status TEXT NOT NULL
        CHECK(status IN ('Selesai', 'Dibatalkan')),
    alamat_pengiriman TEXT NOT NULL,
    nomor_whatsapp TEXT NOT NULL,
    waktu_pesan DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE TABLE recommendation_log (
    log_id TEXT PRIMARY KEY
        CHECK(
            LENGTH(log_id) >= 4
            AND SUBSTR(log_id, 1, 1) = 'R'
            AND SUBSTR(log_id, 2) NOT GLOB '*[^0-9]*'
        ),
    user_id TEXT NOT NULL,
    context_state TEXT NOT NULL CHECK(json_valid(context_state)),
    recommended_item_id TEXT NOT NULL,
    reward INTEGER NOT NULL CHECK(reward IN (0, 1)),
    waktu_log DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id),
    FOREIGN KEY (recommended_item_id) REFERENCES menu(item_id)
);

CREATE INDEX idx_users_name ON users(name);
CREATE INDEX idx_orders_user_id ON orders(user_id);
CREATE INDEX idx_recommendation_user_context
    ON recommendation_log(user_id, recommended_item_id, reward);
"""


def reset_dan_buat_database() -> None:
    if not DUMMY_DATA_PATH.exists():
        raise FileNotFoundError(
            f"File data menu tidak ditemukan: {DUMMY_DATA_PATH}"
        )

    dummy_data_sql = DUMMY_DATA_PATH.read_text(encoding="utf-8")

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(SCHEMA_SQL)
        conn.executescript(dummy_data_sql)

        jumlah_menu = conn.execute("SELECT COUNT(*) FROM menu").fetchone()[0]
        jumlah_makanan = conn.execute(
            "SELECT COUNT(*) FROM menu WHERE kategori = 'Makanan'"
        ).fetchone()[0]
        jumlah_minuman = conn.execute(
            "SELECT COUNT(*) FROM menu WHERE kategori = 'Minuman'"
        ).fetchone()[0]

        if (jumlah_menu, jumlah_makanan, jumlah_minuman) != (80, 60, 20):
            raise RuntimeError(
                "Data menu tidak lengkap. Diharapkan 80 menu "
                f"(60 makanan, 20 minuman), ditemukan {jumlah_menu} "
                f"({jumlah_makanan} makanan, {jumlah_minuman} minuman)."
            )

    print(f"Database berhasil dibuat: {DB_PATH}")


if __name__ == "__main__":
    reset_dan_buat_database()