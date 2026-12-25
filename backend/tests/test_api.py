import os
import re
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text

# Point tests to an isolated temporary SQLite database
os.environ["DATABASE_URL"] = "sqlite:///./data/test_watchcards.db"
os.environ["ALLOW_DEMO_UNLOCK"] = "true"
os.environ["PROMO_CODES"] = "GARMINVIP"
os.environ["FORCE_HTTPS"] = "false"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings  # noqa: E402
from app.encoder import encode_loyalty_code  # noqa: E402
from app.main import app, rate_limiter  # noqa: E402
from app.models import Base, LoyaltyCard, PendingAction, SessionLocal, engine, utcnow  # noqa: E402
from app.security import mask_card_value  # noqa: E402


@pytest.fixture(autouse=True)
def clean_db():
    rate_limiter.reset()
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    rate_limiter.reset()


def test_encoder_qr_ean13_code128():
    qr = encode_loyalty_code("https://lidl.example/user/123456", requested_type="auto", store_id="lidl")
    assert qr.resolved_format == "qr"
    assert qr.symbology == "qr"
    assert qr.matrix_size >= 21
    assert len(qr.bits) == qr.matrix_size * qr.matrix_size
    assert set(qr.bits) <= {"0", "1"}

    ean_from_12 = encode_loyalty_code("475000000001", requested_type="ean13", store_id="rimi")
    assert ean_from_12.resolved_format == "barcode"
    assert ean_from_12.symbology == "ean13"
    assert len(ean_from_12.normalized_value) == 13
    assert ean_from_12.matrix_size == 95

    c128 = encode_loyalty_code("MAXIMA-998877", requested_type="auto", store_id="maxima")
    assert c128.resolved_format == "barcode"
    assert c128.symbology == "code128"
    assert len(c128.bits) > 50


def test_masking_rules():
    assert mask_card_value("1234567890123") == "123***123"
    assert mask_card_value("LIDL-USER-887766") == "LID***766"
    assert mask_card_value("123456") == "1***6"
    assert mask_card_value("12345") == "1***5"
    assert mask_card_value("1234") == "***"
    assert mask_card_value("99") == "***"


def test_uid_format_case_sensitivity_robots_and_headers():
    client = TestClient(app)

    rob = client.get("/robots.txt")
    assert rob.status_code == 200
    assert "Disallow: /" in rob.text

    r = client.post("/api/pair/start", json={"device_name": "Garmin Venu 2"})
    assert r.status_code == 200
    pair_data = r.json()
    uid = pair_data["uid"]
    assert re.fullmatch(r"[a-zA-Z0-9]{7}", uid)
    assert f"/w/{uid}" in pair_data["pair_url"]
    assert pair_data["qr_size"] >= 21
    assert len(pair_data["qr_bits"]) == pair_data["qr_size"] ** 2

    page = client.get(f"/w/{uid}")
    assert page.status_code == 200
    assert page.headers.get("x-robots-tag") == "noindex, nofollow"
    assert page.headers.get("referrer-policy") == "no-referrer"
    assert "no-store" in page.headers.get("cache-control", "")

    # Case sensitivity: swapped case MUST return 404 (unless all digits, so guarantee at least one alpha)
    if any(ch.isalpha() for ch in uid):
        bad_uid = uid.swapcase()
        assert client.get(f"/w/{bad_uid}").status_code == 404
        assert client.post("/api/pair/claim", json={"code": bad_uid}).status_code == 404

    # Invalid length / chars rejected
    assert client.get("/w/short").status_code == 404
    assert client.get("/w/bad!uid").status_code == 404

    # Relink preserves the same persistent UID
    relink = client.post(f"/api/pair/relink?token={pair_data['device_token']}")
    assert relink.status_code == 200
    assert relink.json()["uid"] == uid

    # Claim accepts full /w/<uid> URL without losing case
    claim = client.post("/api/pair/claim", json={"code": f"https://example.com/w/{uid}"})
    assert claim.status_code == 200
    assert claim.json()["uid"] == uid


def test_no_plaintext_or_bits_replay_in_web_api():
    client = TestClient(app)
    r = client.post("/api/pair/start", json={"device_name": "Venu 2"})
    uid = r.json()["uid"]
    device_token = r.json()["device_token"]
    web_token = client.post("/api/pair/claim", json={"code": uid}).json()["web_token"]

    # Preview returns bits and masked value, never plaintext normalized_value
    prev = client.post(
        "/api/web/cards/preview",
        json={"store_id": "lidl", "code_value": "LIDL-SECRET-998877", "requested_type": "qr"},
    )
    assert prev.status_code == 200
    prev_json = prev.json()
    assert "bits" in prev_json
    assert "normalized_value" not in prev_json
    assert prev_json["masked_value"] == "LID***877"

    # Create card: response must NOT expose plaintext code, bits, size, or internal DB id
    c1 = client.post(
        "/api/web/cards",
        headers={"X-Web-Token": web_token},
        json={"store_id": "lidl", "label": "Lidl Plus", "code_value": "LIDL-SECRET-998877", "requested_type": "qr"},
    )
    assert c1.status_code == 201
    card_resp = c1.json()["card"]
    assert card_resp["masked_value"] == "LID***877"
    assert "LIDL-SECRET-998877" not in str(card_resp)
    for forbidden in ("code_value", "bits", "size", "id"):
        assert forbidden not in card_resp

    # Web state GET must also never expose raw code, bits, size, or internal ids
    state = client.get("/api/web/state", headers={"X-Web-Token": web_token})
    assert state.status_code == 200
    state_str = str(state.json())
    assert "LIDL-SECRET-998877" not in state_str
    state_card = state.json()["cards"][0]
    for forbidden in ("code_value", "bits", "size", "id"):
        assert forbidden not in state_card

    # DB itself must NOT hold plaintext code_value
    with SessionLocal() as db:
        db_card = db.scalar(select(LoyaltyCard))
        assert db_card is not None
        assert db_card.code_value is None

    # Free limit enforced (add 2nd card -> ok, 3rd -> 402)
    c2 = client.post(
        "/api/web/cards",
        headers={"X-Web-Token": web_token},
        json={"store_id": "rimi", "label": "Mans Rimi", "code_value": "290000123456", "requested_type": "ean13"},
    )
    assert c2.status_code == 201
    c3 = client.post(
        "/api/web/cards",
        headers={"X-Web-Token": web_token},
        json={"store_id": "maxima", "label": "Maxima", "code_value": "MAXIMA12345", "requested_type": "auto"},
    )
    assert c3.status_code == 402

    # Unlock Pro via promo -> 3rd card allowed
    assert client.post("/api/billing/promo", headers={"X-Web-Token": web_token}, json={"code": "GARMINVIP"}).status_code == 200
    assert (
        client.post(
            "/api/web/cards",
            headers={"X-Web-Token": web_token},
            json={"store_id": "maxima", "label": "Maxima", "code_value": "MAXIMA12345", "requested_type": "auto"},
        ).status_code
        == 201
    )

    # Watch endpoint (X-Device-Token only) receives bits, NOT plaintext value
    w = client.get("/api/watch/cards", headers={"X-Device-Token": device_token})
    assert w.status_code == 200
    w_cards = w.json()["cards"]
    assert len(w_cards) == 3
    assert w_cards[0]["bits"]
    assert "value" not in w_cards[0]
    assert "LIDL-SECRET-998877" not in str(w_cards)


def test_pending_actions_watch_confirm_code_confirm_and_uid_rotation():
    client = TestClient(app)
    r = client.post("/api/pair/start", json={"device_name": "Venu 2"})
    uid = r.json()["uid"]
    device_token = r.json()["device_token"]
    web_token = client.post("/api/pair/claim", json={"code": uid}).json()["web_token"]

    c1 = client.post(
        "/api/web/cards",
        headers={"X-Web-Token": web_token},
        json={"store_id": "lidl", "label": "Lidl Plus", "code_value": "LIDL-999111222", "requested_type": "qr"},
    ).json()["card"]
    card_uid = c1["card_uid"]

    # Request delete -> 202 Pending (card still exists!)
    del_req = client.delete(f"/api/web/cards/{card_uid}", headers={"X-Web-Token": web_token})
    assert del_req.status_code == 202
    act_uid = del_req.json()["action"]["action_uid"]
    assert len(client.get("/api/web/state", headers={"X-Web-Token": web_token}).json()["cards"]) == 1

    # Watch sees pending action + 6-digit code
    watch_poll = client.get("/api/watch/cards", headers={"X-Device-Token": device_token}).json()
    assert len(watch_poll["pending_actions"]) == 1
    assert watch_poll["pending_actions"][0]["action_uid"] == act_uid
    assert re.fullmatch(r"\d{6}", watch_poll["pending_actions"][0]["confirm_code"])

    # Approve from watch -> card deleted!
    ok_watch = client.post(
        f"/api/watch/actions/{act_uid}/confirm",
        headers={"X-Device-Token": device_token},
        json={"decision": "approve"},
    )
    assert ok_watch.status_code == 200
    assert ok_watch.json()["deleted"] is True
    assert len(client.get("/api/web/state", headers={"X-Web-Token": web_token}).json()["cards"]) == 0

    # Request UID rotation -> confirm using one-time 6-digit code from watch
    rot_req = client.post("/api/web/actions/rotate-uid", headers={"X-Web-Token": web_token})
    assert rot_req.status_code == 202
    rot_act_uid = rot_req.json()["action"]["action_uid"]

    watch_poll2 = client.get("/api/watch/cards", headers={"X-Device-Token": device_token}).json()
    one_time_code = watch_poll2["pending_actions"][0]["confirm_code"]

    # Wrong code rejected
    assert (
        client.post(
            f"/api/web/actions/{rot_act_uid}/confirm",
            headers={"X-Web-Token": web_token},
            json={"confirm_code": "000000" if one_time_code != "000000" else "999999"},
        ).status_code
        == 403
    )

    # Correct code rotates UID and revokes old URL & old web_token
    rot_ok = client.post(
        f"/api/web/actions/{rot_act_uid}/confirm",
        headers={"X-Web-Token": web_token},
        json={"confirm_code": one_time_code},
    )
    assert rot_ok.status_code == 200
    new_uid = rot_ok.json()["new_uid"]
    new_web_token = rot_ok.json()["new_web_token"]
    assert new_uid != uid
    assert client.get(f"/w/{uid}").status_code == 404
    assert client.get(f"/w/{new_uid}").status_code == 200
    assert client.get("/api/web/state", headers={"X-Web-Token": web_token}).status_code == 401
    assert client.get("/api/web/state", headers={"X-Web-Token": new_web_token}).status_code == 200

    # Expired action returns 410
    rot_exp = client.post("/api/web/actions/rotate-uid", headers={"X-Web-Token": new_web_token}).json()["action"]["action_uid"]
    with SessionLocal() as db:
        pa = db.scalar(select(PendingAction).where(PendingAction.action_uid == rot_exp))
        pa.expires_at = utcnow() - timedelta(minutes=1)
        db.commit()
    assert (
        client.post(
            f"/api/watch/actions/{rot_exp}/confirm",
            headers={"X-Device-Token": device_token},
            json={"decision": "approve"},
        ).status_code
        == 410
    )


def test_rate_limiting_and_force_https(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr(settings, "rate_limit_auth_per_min", 3)
    statuses = [client.get("/w/AbCd123").status_code for _ in range(4)]
    assert statuses[-1] == 429

    rate_limiter.reset()
    monkeypatch.setattr(settings, "force_https", True)
    r_http = client.get("/w/AbCd123", follow_redirects=False)
    assert r_http.status_code == 301
    assert r_http.headers["location"].startswith("https://")

    r_mut = client.post("/api/pair/start", json={"device_name": "Test"})
    assert r_mut.status_code == 403

    r_https = client.get("/robots.txt", headers={"X-Forwarded-Proto": "https"})
    assert r_https.status_code == 200
    assert "strict-transport-security" in r_https.headers


def test_stripe_verify_checkout_unlocks_pro(monkeypatch):
    client = TestClient(app)
    r = client.post("/api/pair/start", json={"device_name": "Venu 2"})
    uid = r.json()["uid"]
    web_token = client.post("/api/pair/claim", json={"code": uid}).json()["web_token"]

    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_mock")
    monkeypatch.setattr(
        "app.main.stripe.checkout.Session.retrieve",
        lambda sid: {
            "id": sid,
            "payment_status": "paid",
            "client_reference_id": "1",
            "metadata": {"device_id": "1"},
        },
    )

    res = client.post(
        "/api/billing/verify",
        headers={"X-Web-Token": web_token},
        json={"session_id": "cs_test_12345"},
    )
    assert res.status_code == 200
    assert res.json()["is_pro"] is True
    assert res.json()["pro_source"] == "stripe"


def test_legacy_db_migration_scrubs_code_value_and_backfills_uid(tmp_path):
    import app.models as models_mod

    db_file = tmp_path / "legacy.db"
    legacy_engine = create_engine(f"sqlite:///{db_file}", future=True)
    with legacy_engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE devices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_token VARCHAR(64) UNIQUE NOT NULL,
                web_token VARCHAR(64) UNIQUE NOT NULL,
                pairing_code VARCHAR(12) UNIQUE,
                pairing_expires_at TIMESTAMP,
                device_name VARCHAR(80) DEFAULT 'Garmin Watch',
                is_pro BOOLEAN DEFAULT 0,
                pro_source VARCHAR(64),
                stripe_session_id VARCHAR(128),
                sync_version INTEGER DEFAULT 1,
                created_at TIMESTAMP,
                last_seen_at TIMESTAMP
            )
        """))
        conn.execute(text("""
            CREATE TABLE loyalty_cards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id INTEGER NOT NULL,
                store_id VARCHAR(32) DEFAULT 'custom',
                label VARCHAR(48) NOT NULL,
                code_value TEXT NOT NULL,
                requested_type VARCHAR(16) DEFAULT 'auto',
                resolved_format VARCHAR(16) NOT NULL,
                symbology VARCHAR(16) NOT NULL,
                color_hex VARCHAR(12) DEFAULT '#0050AA',
                sort_order INTEGER DEFAULT 0,
                matrix_size INTEGER DEFAULT 0,
                encoded_bits TEXT NOT NULL,
                created_at TIMESTAMP
            )
        """))
        conn.execute(text(
            "INSERT INTO devices (device_token, web_token, pairing_code, device_name, last_seen_at) "
            "VALUES ('dt1', 'wt1', NULL, 'Venu 2', '2026-12-01 00:00:00')"
        ))
        conn.execute(text(
            "INSERT INTO loyalty_cards (device_id, store_id, label, code_value, resolved_format, symbology, matrix_size, encoded_bits) "
            "VALUES (1, 'lidl', 'Lidl Plus', 'SECRET-CARD-987654', 'qr', 'qr', 21, '1010')"
        ))

    orig_engine = models_mod.engine
    models_mod.engine = legacy_engine
    try:
        models_mod.init_db()
        with legacy_engine.connect() as conn:
            dev = conn.execute(text("SELECT uid, last_claimed_at FROM devices WHERE id = 1")).fetchone()
            assert dev[0] is not None and re.fullmatch(r"[a-zA-Z0-9]{7}", dev[0])
            assert dev[1] is not None

            card = conn.execute(text("SELECT card_uid, masked_value, code_value, use_count, last_used_at FROM loyalty_cards WHERE id = 1")).fetchone()
            assert card[0] is not None
            assert card[1] == "SEC***654"
            assert card[2] is None
            assert card[3] == 0
            assert card[4] is None

            dev_mode = conn.execute(text("SELECT sort_mode FROM devices WHERE id = 1")).fetchone()
            assert dev_mode[0] == "auto"
    finally:
        models_mod.engine = orig_engine
        legacy_engine.dispose()


def _create_pro_device_with_cards(client: TestClient, labels: list[tuple[str, str]]):
    r = client.post("/api/pair/start", json={"device_name": "Venu 2"})
    uid = r.json()["uid"]
    device_token = r.json()["device_token"]
    web_token = client.post("/api/pair/claim", json={"code": uid}).json()["web_token"]
    client.post("/api/billing/promo", headers={"X-Web-Token": web_token}, json={"code": "GARMINVIP"})
    created = []
    for label, value in labels:
        resp = client.post(
            "/api/web/cards",
            headers={"X-Web-Token": web_token},
            json={"store_id": "custom", "label": label, "code_value": value, "requested_type": "auto"},
        )
        assert resp.status_code == 201
        created.append(resp.json()["card"])
    return uid, device_token, web_token, created


def test_auto_favorites_usage_tracking_and_browser_reorder_no_2fa():
    client = TestClient(app)
    _, dev_tok, web_tok, cards = _create_pro_device_with_cards(
        client,
        [("Alpha", "111111111111"), ("Beta", "222222222222"), ("Gamma", "333333333333")],
    )
    a_uid, b_uid, g_uid = [c["card_uid"] for c in cards]

    # Record opens: Gamma x3, Alpha x1
    u_resp = client.post(
        "/api/watch/cards/usage",
        headers={"X-Device-Token": dev_tok},
        json={"events": [{"card_uid": g_uid, "delta": 3}, {"card_uid": a_uid, "delta": 1}]},
    )
    assert u_resp.status_code == 200
    assert u_resp.json()["updated"] == 2
    assert u_resp.json()["card_uids"] == [g_uid, a_uid, b_uid]

    # Watch GET returns auto-favorites order
    w_state = client.get("/api/watch/cards", headers={"X-Device-Token": dev_tok}).json()
    assert w_state["sort_mode"] == "auto"
    assert [c["card_uid"] for c in w_state["cards"]] == [g_uid, a_uid, b_uid]
    assert w_state["cards"][0]["use_count"] == 3

    # Browser drag-and-drop reorder applies immediately (200, NO 2FA PendingAction) and switches to manual
    reord = client.post(
        "/api/web/cards/reorder",
        headers={"X-Web-Token": web_tok},
        json={"card_uids": [b_uid, g_uid, a_uid], "sort_mode": "manual"},
    )
    assert reord.status_code == 200
    assert reord.json()["sort_mode"] == "manual"
    assert reord.json()["card_uids"] == [b_uid, g_uid, a_uid]

    web_state = client.get("/api/web/state", headers={"X-Web-Token": web_tok}).json()
    assert web_state["pending_actions"] == []
    assert [c["card_uid"] for c in web_state["cards"]] == [b_uid, g_uid, a_uid]

    # Further usage events increment counts but do NOT override manual order (manual has priority)
    client.post(
        "/api/watch/cards/usage",
        headers={"X-Device-Token": dev_tok},
        json={"events": [{"card_uid": a_uid, "delta": 5}]},
    )
    w_manual = client.get("/api/watch/cards", headers={"X-Device-Token": dev_tok}).json()
    assert [c["card_uid"] for c in w_manual["cards"]] == [b_uid, g_uid, a_uid]

    # New cards added AFTER manual reorder have manual_rank=None:
    # they stay below manually ordered cards and auto-sort against each other by usage
    d_uid = client.post(
        "/api/web/cards",
        headers={"X-Web-Token": web_tok},
        json={"store_id": "custom", "label": "Delta", "code_value": "444444444444", "requested_type": "auto"},
    ).json()["card"]["card_uid"]
    e_uid = client.post(
        "/api/web/cards",
        headers={"X-Web-Token": web_tok},
        json={"store_id": "custom", "label": "Epsilon", "code_value": "555555555555", "requested_type": "auto"},
    ).json()["card"]["card_uid"]
    client.post(
        "/api/watch/cards/usage",
        headers={"X-Device-Token": dev_tok},
        json={"events": [{"card_uid": e_uid, "delta": 4}, {"card_uid": d_uid, "delta": 1}]},
    )
    w_mixed = client.get("/api/watch/cards", headers={"X-Device-Token": dev_tok}).json()
    assert [c["card_uid"] for c in w_mixed["cards"]] == [b_uid, g_uid, a_uid, e_uid, d_uid]


def test_reorder_auth_and_device_isolation():
    client = TestClient(app)
    _, dev1, web1, cards1 = _create_pro_device_with_cards(client, [("Card1", "111111111111"), ("Card2", "222222222222")])
    _, _, _, cards2 = _create_pro_device_with_cards(client, [("Other", "999999999999")])
    c1, c2 = cards1[0]["card_uid"], cards1[1]["card_uid"]
    foreign_uid = cards2[0]["card_uid"]

    assert client.post("/api/web/cards/reorder", json={"card_uids": [c2, c1]}).status_code == 401
    assert client.post("/api/web/cards/reorder", headers={"X-Web-Token": dev1}, json={"card_uids": [c2, c1]}).status_code == 401

    resp = client.post(
        "/api/web/cards/reorder",
        headers={"X-Web-Token": web1},
        json={"card_uids": [foreign_uid, c2, c1], "sort_mode": "manual"},
    )
    assert resp.status_code == 200
    assert resp.json()["card_uids"] == [c2, c1]


def test_voice_and_prefix_search_matching(monkeypatch):
    client = TestClient(app)
    _, dev_tok, _, cards = _create_pro_device_with_cards(
        client,
        [("Lidl Plus", "LIDL-SECRET-1234"), ("IKEA", "IKEA-SECRET-9999"), ("Mans Rimi", "475000000001")],
    )
    ikea_uid = cards[1]["card_uid"]
    rimi_uid = cards[2]["card_uid"]

    # Prefix match: "ik" -> IKEA first
    r1 = client.post(
        "/api/watch/voice-match",
        headers={"X-Device-Token": dev_tok},
        json={"query": "ik"},
    )
    assert r1.status_code == 200
    assert r1.json()["top_match"]["card_uid"] == ikea_uid
    assert r1.json()["top_match"]["match_type"] == "prefix"
    assert "IKEA-SECRET-9999" not in str(r1.json())
    assert "bits" not in str(r1.json())

    # Russian filler + transliteration: "покажи карту икеа" -> IKEA first
    r2 = client.post(
        "/api/watch/voice-match",
        headers={"X-Device-Token": dev_tok},
        json={"query": "покажи карту икеа"},
    )
    assert r2.status_code == 200
    assert r2.json()["top_match"]["card_uid"] == ikea_uid

    # Word prefix match: "ri" -> Mans Rimi first
    r3 = client.post(
        "/api/watch/voice-match",
        headers={"X-Device-Token": dev_tok},
        json={"query": "ri"},
    )
    assert r3.status_code == 200
    assert r3.json()["top_match"]["card_uid"] == rimi_uid
    assert r3.json()["top_match"]["match_type"] == "word_prefix"

    # Audio upload without STT configured returns 503
    import base64
    fake_b64 = base64.b64encode(b"RIFF0000WAVE").decode("ascii")
    r_no_stt = client.post(
        "/api/watch/voice-match",
        headers={"X-Device-Token": dev_tok},
        json={"audio_base64": fake_b64, "mime_type": "audio/wav"},
    )
    assert r_no_stt.status_code == 503

    # Audio upload with mocked Whisper transcription matches IKEA
    async def fake_transcribe(_bytes, _mime):
        return "IKEA"

    monkeypatch.setattr("app.main._transcribe_audio_bytes", fake_transcribe)
    r_audio = client.post(
        "/api/watch/voice-match",
        headers={"X-Device-Token": dev_tok},
        json={"audio_base64": fake_b64, "mime_type": "audio/wav"},
    )
    assert r_audio.status_code == 200
    assert r_audio.json()["transcript"] == "IKEA"
    assert r_audio.json()["top_match"]["card_uid"] == ikea_uid
