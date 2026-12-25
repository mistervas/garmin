from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

from .config import settings
from .security import generate_opaque_id, generate_uid, mask_card_value


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_db_url(url: str) -> str:
    # Railway often injects postgres:// instead of postgresql+psycopg://
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql://") and "+psycopg" not in url:
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    if url.startswith("sqlite:///"):
        db_path = url.removeprefix("sqlite:///")
        if db_path and not db_path.startswith(":"):
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    return url


DATABASE_URL = _normalize_db_url(settings.database_url)
connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, connect_args=connect_args, future=True)

if DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)


class Base(DeclarativeBase):
    pass


class Device(Base):
    __tablename__ = "devices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    uid: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    device_token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    web_token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # Deprecated legacy columns retained nullable only for smooth upgrade of existing DBs
    pairing_code: Mapped[Optional[str]] = mapped_column(String(16), unique=True, index=True, nullable=True)
    pairing_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_claimed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    device_name: Mapped[str] = mapped_column(String(80), default="Garmin Watch")

    is_pro: Mapped[bool] = mapped_column(Boolean, default=False)
    pro_source: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    stripe_session_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    sort_mode: Mapped[str] = mapped_column(String(16), default="auto")  # "auto" | "manual"

    sync_version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    cards: Mapped[list["LoyaltyCard"]] = relationship(
        "LoyaltyCard",
        back_populates="device",
        cascade="all, delete-orphan",
        order_by="LoyaltyCard.sort_order, LoyaltyCard.id",
    )
    pending_actions: Mapped[list["PendingAction"]] = relationship(
        "PendingAction",
        back_populates="device",
        cascade="all, delete-orphan",
        order_by="PendingAction.created_at.desc()",
    )


class LoyaltyCard(Base):
    __tablename__ = "loyalty_cards"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    card_uid: Mapped[str] = mapped_column(String(24), unique=True, index=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    store_id: Mapped[str] = mapped_column(String(32), default="custom")
    label: Mapped[str] = mapped_column(String(48))
    masked_value: Mapped[str] = mapped_column(String(64), default="***")
    # Plaintext code_value is NEVER stored for new cards (kept nullable only for legacy DB compat)
    code_value: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)
    requested_type: Mapped[str] = mapped_column(String(16), default="auto")
    resolved_format: Mapped[str] = mapped_column(String(16))  # "qr" | "barcode"
    symbology: Mapped[str] = mapped_column(String(16))  # "qr" | "ean13" | "code128" | "code39"
    color_hex: Mapped[str] = mapped_column(String(12), default="#0050AA")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    manual_rank: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, default=None)
    use_count: Mapped[int] = mapped_column(Integer, default=0)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    matrix_size: Mapped[int] = mapped_column(Integer, default=0)
    encoded_bits: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    device: Mapped["Device"] = relationship("Device", back_populates="cards")


class PendingAction(Base):
    __tablename__ = "pending_actions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    action_uid: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    action_type: Mapped[str] = mapped_column(String(24))  # update_card | delete_card | rotate_uid | unpair_watch
    target_card_uid: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    summary: Mapped[str] = mapped_column(String(96), default="")

    # One-time code displayed only on the paired watch (plaintext cleared after resolution)
    confirm_code_hash: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    confirm_code_watch_cache: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)

    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    device: Mapped["Device"] = relationship("Device", back_populates="pending_actions")


def run_migrations() -> None:
    """Idempotent schema migration for pre-existing SQLite/PostgreSQL databases."""
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if not tables:
        return

    with engine.begin() as conn:
        if "devices" in tables:
            dev_cols = {c["name"] for c in inspector.get_columns("devices")}
            if "uid" not in dev_cols:
                conn.execute(text("ALTER TABLE devices ADD COLUMN uid VARCHAR(16)"))
            if "last_claimed_at" not in dev_cols:
                conn.execute(text("ALTER TABLE devices ADD COLUMN last_claimed_at TIMESTAMP"))
            if "sort_mode" not in dev_cols:
                conn.execute(text("ALTER TABLE devices ADD COLUMN sort_mode VARCHAR(16) DEFAULT 'auto'"))
                conn.execute(text("UPDATE devices SET sort_mode = 'auto' WHERE sort_mode IS NULL OR sort_mode = ''"))

            # Backfill missing UIDs with cryptographically strong 7-char values
            existing_uids = {
                row[0]
                for row in conn.execute(text("SELECT uid FROM devices WHERE uid IS NOT NULL")).fetchall()
                if row[0]
            }
            missing = conn.execute(
                text("SELECT id, pairing_code, last_seen_at FROM devices WHERE uid IS NULL OR uid = ''")
            ).fetchall()
            for dev_id, pairing_code, last_seen_at in missing:
                new_uid = generate_uid(settings.uid_length)
                while new_uid in existing_uids:
                    new_uid = generate_uid(settings.uid_length)
                existing_uids.add(new_uid)
                conn.execute(
                    text("UPDATE devices SET uid = :uid, last_claimed_at = COALESCE(last_claimed_at, :claimed) WHERE id = :id"),
                    {
                        "uid": new_uid,
                        "claimed": last_seen_at if pairing_code is None else None,
                        "id": dev_id,
                    },
                )
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_devices_uid ON devices (uid)"))

        if "loyalty_cards" in tables:
            card_cols = {c["name"] for c in inspector.get_columns("loyalty_cards")}
            if "card_uid" not in card_cols:
                conn.execute(text("ALTER TABLE loyalty_cards ADD COLUMN card_uid VARCHAR(24)"))
            if "masked_value" not in card_cols:
                conn.execute(text("ALTER TABLE loyalty_cards ADD COLUMN masked_value VARCHAR(64) DEFAULT '***'"))
            if "delivered_at" not in card_cols:
                conn.execute(text("ALTER TABLE loyalty_cards ADD COLUMN delivered_at TIMESTAMP"))
            if "use_count" not in card_cols:
                conn.execute(text("ALTER TABLE loyalty_cards ADD COLUMN use_count INTEGER DEFAULT 0"))
                conn.execute(text("UPDATE loyalty_cards SET use_count = 0 WHERE use_count IS NULL"))
            if "last_used_at" not in card_cols:
                conn.execute(text("ALTER TABLE loyalty_cards ADD COLUMN last_used_at TIMESTAMP"))
            if "manual_rank" not in card_cols:
                conn.execute(text("ALTER TABLE loyalty_cards ADD COLUMN manual_rank INTEGER"))
                # Preserve existing manual order for devices previously switched to sort_mode='manual'
                if "devices" in tables:
                    dev_cols = {c["name"] for c in inspector.get_columns("devices")}
                    if "sort_mode" in dev_cols:
                        conn.execute(text(
                            "UPDATE loyalty_cards "
                            "SET manual_rank = sort_order "
                            "WHERE device_id IN (SELECT id FROM devices WHERE sort_mode = 'manual')"
                        ))

            # Backfill card_uid + masked_value and scrub plaintext code_value
            existing_cids = {
                row[0]
                for row in conn.execute(text("SELECT card_uid FROM loyalty_cards WHERE card_uid IS NOT NULL")).fetchall()
                if row[0]
            }
            rows = conn.execute(
                text("SELECT id, card_uid, masked_value, code_value FROM loyalty_cards")
            ).fetchall()
            for cid, cur_cuid, cur_masked, cur_val in rows:
                upd_cuid = cur_cuid
                if not upd_cuid:
                    upd_cuid = generate_opaque_id(10)
                    while upd_cuid in existing_cids:
                        upd_cuid = generate_opaque_id(10)
                    existing_cids.add(upd_cuid)
                upd_masked = cur_masked
                if (not upd_masked or upd_masked == "***") and cur_val:
                    upd_masked = mask_card_value(cur_val)
                if not cur_cuid or (cur_val is not None):
                    if cur_val is not None and engine.dialect.name == "sqlite":
                        # SQLite legacy column may have NOT NULL; store masked_value instead of plaintext
                        safe_val = upd_masked or "***"
                    else:
                        safe_val = None
                    conn.execute(
                        text(
                            "UPDATE loyalty_cards "
                            "SET card_uid = :cuid, masked_value = :masked, code_value = :safe_val "
                            "WHERE id = :id"
                        ),
                        {"cuid": upd_cuid, "masked": upd_masked or "***", "safe_val": safe_val, "id": cid},
                    )
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_loyalty_cards_card_uid ON loyalty_cards (card_uid)"))

            # If upgraded from legacy SQLite schema where code_value was NOT NULL, rebuild to make it nullable
            if engine.dialect.name == "sqlite":
                col_info = conn.execute(text("PRAGMA table_info(loyalty_cards)")).fetchall()
                code_val_col = next((r for r in col_info if r[1] == "code_value"), None)
                if code_val_col and code_val_col[3] == 1:  # notnull == 1
                    conn.execute(text("PRAGMA foreign_keys=OFF"))
                    conn.execute(text("""
                        CREATE TABLE loyalty_cards_new (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            card_uid VARCHAR(24) NOT NULL UNIQUE,
                            device_id INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                            store_id VARCHAR(32) NOT NULL DEFAULT 'custom',
                            label VARCHAR(48) NOT NULL,
                            masked_value VARCHAR(64) NOT NULL DEFAULT '***',
                            code_value TEXT,
                            requested_type VARCHAR(16) NOT NULL DEFAULT 'auto',
                            resolved_format VARCHAR(16) NOT NULL,
                            symbology VARCHAR(16) NOT NULL,
                            color_hex VARCHAR(12) NOT NULL DEFAULT '#0050AA',
                            sort_order INTEGER NOT NULL DEFAULT 0,
                            manual_rank INTEGER,
                            use_count INTEGER NOT NULL DEFAULT 0,
                            last_used_at TIMESTAMP,
                            matrix_size INTEGER NOT NULL DEFAULT 0,
                            encoded_bits TEXT,
                            delivered_at TIMESTAMP,
                            created_at TIMESTAMP
                        )
                    """))
                    conn.execute(text("""
                        INSERT INTO loyalty_cards_new (
                            id, card_uid, device_id, store_id, label, masked_value, code_value,
                            requested_type, resolved_format, symbology, color_hex, sort_order,
                            manual_rank, use_count, last_used_at, matrix_size, encoded_bits, delivered_at, created_at
                        )
                        SELECT
                            id, card_uid, device_id, store_id, label, masked_value, NULL,
                            requested_type, resolved_format, symbology, color_hex, sort_order,
                            manual_rank, COALESCE(use_count, 0), last_used_at, matrix_size, encoded_bits, delivered_at, created_at
                        FROM loyalty_cards
                    """))
                    conn.execute(text("DROP TABLE loyalty_cards"))
                    conn.execute(text("ALTER TABLE loyalty_cards_new RENAME TO loyalty_cards"))
                    conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_loyalty_cards_card_uid ON loyalty_cards (card_uid)"))
                    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_loyalty_cards_device_id ON loyalty_cards (device_id)"))
                    conn.execute(text("PRAGMA foreign_keys=ON"))


def init_db() -> None:
    Base.metadata.create_all(bind=engine)
    run_migrations()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
