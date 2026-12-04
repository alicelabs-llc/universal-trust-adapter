"""Tests fail-closed del x402-kit fastapi (findings de Lev, 1-dic).
Ejecuta: pytest x402-kit/tests/test_fail_closed.py -v
Facilitador MOCADO (no toca red ni mueve dinero): el settle simulado devuelve un
receipt con payer != payTo para demostrar F2; en fallos NO se llama settle (F1).
"""
import base64
import json
import os
import sys

import pytest
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "fastapi"))
import fastapi_server as fs  # noqa: E402

PAYER = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"   # PAGADOR real del receipt
PAYTO = fs.PAY_TO                                      # cobrador (0x000...): NUNCA es el payer
GOOD_CARD = {"did": "did:web:good.example", "sig": "ok"}
BAD_CARD = {"did": "did:web:bad.example"}


async def fake_verifier(card: dict):
    if card.get("did") == GOOD_CARD["did"]:
        return {"valid": True, "risk": {"score": 12}}
    return {"valid": False, "machine_reason": "signature mismatch (Ed25519)"}


calls = {"settle": 0}


def fake_payment_middleware(routes, server):
    """Fue accion del SDK v2.25: verify al entrar; settle SOLO si handler <400.
    Igual que el real, SOLO cubre las rutas pagadas (health/card quedan libres).
    calls["receipt"]=False simula un settle SIN header x-payment-response (probe Lev L1)."""
    async def mw(request, call_next):
        paid = request.method == "POST" and request.url.path in ("/v1/trust/verify", "/v1/trust/batch")
        if not paid:
            return await call_next(request)
        if not request.headers.get("x-payment"):
            return JSONResponse({"error": "Payment required"}, status_code=402)
        calls["verify"] = calls.get("verify", 0) + 1
        resp = await call_next(request)
        if resp.status_code < 400:
            calls["settle"] += 1
            if calls.get("receipt", True):
                receipt = {"success": True, "payer": PAYER, "transaction": "0xdeadbeef",
                           "network": fs.CAIP2, "amount": "10000"}
                resp.headers["x-payment-response"] = base64.b64encode(
                    json.dumps(receipt).encode()).decode()
        return resp
    return mw


@pytest.fixture()
def client(tmp_path, monkeypatch):
    calls["settle"] = 0
    calls["receipt"] = True
    monkeypatch.setattr(fs, "LEDGER", str(tmp_path / "ledger.jsonl"))
    monkeypatch.setattr(fs, "payment_middleware", fake_payment_middleware)
    monkeypatch.setattr(fs, "verify_agent_trust_card", fake_verifier)
    return TestClient(fs.app, raise_server_exceptions=False)


def hdr():
    return {"x-payment": "fake-payment-payload"}


def test_health_free_no_ledger(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["fail_closed"] is True


def test_no_payment_402(client):
    r = client.post("/v1/trust/verify", json={"card": GOOD_CARD})
    assert r.status_code == 402
    assert calls["settle"] == 0


def test_invalid_card_422_no_charge(client):
    r = client.post("/v1/trust/verify", json={"card": BAD_CARD}, headers=hdr())
    body = r.json()
    assert r.status_code == 422
    assert body["charged"] is False            # F1: sin cargo en fallo
    assert body["fail_closed"] is True
    assert body["stage"] == "card_verification"
    assert "signature mismatch" in body["machine_reason"]
    assert calls["settle"] == 0                # F1: el settlement NO se ejecuta
    assert "retry" not in body                 # primer intento: sin marcador


def test_invalid_card_retry_marker(client):
    client.post("/v1/trust/verify", json={"card": BAD_CARD}, headers=hdr())
    r = client.post("/v1/trust/verify", json={"card": BAD_CARD}, headers=hdr())
    body = r.json()
    assert r.status_code == 422
    assert body["retry"]["duplicate_attempt"] is True        # F2b
    assert body["retry"]["previous_state"] == "failed_no_charge"
    assert calls["settle"] == 0                # dos fallos -> cero settlements


def test_valid_card_charged_with_true_payer(client):
    r = client.post("/v1/trust/verify", json={"card": GOOD_CARD}, headers=hdr())
    body = r.json()
    assert r.status_code == 200
    assert body["verified"] is True
    assert body["charged"] is True
    assert body["payer"] == PAYER              # F2: payer del receipt
    assert body["payer"] != PAYTO              # F2: nunca el payTo (cobrador)
    assert body["settlement"]["transaction"] == "0xdeadbeef"
    assert calls["settle"] == 1


def test_valid_card_duplicate_retry_marker(client):
    client.post("/v1/trust/verify", json={"card": GOOD_CARD}, headers=hdr())
    r = client.post("/v1/trust/verify", json={"card": GOOD_CARD}, headers=hdr())
    body = r.json()
    assert r.status_code == 200
    assert body["retry"]["duplicate_attempt"] is True
    assert body["retry"]["first_seen"]
    assert calls["settle"] == 2                # cada llamada pagada es una liquidacion real


def test_batch_invalid_aborts_no_charge(client):
    r = client.post("/v1/trust/batch",
                    json={"cards": [GOOD_CARD, BAD_CARD]}, headers=hdr())
    body = r.json()
    assert r.status_code == 422
    assert body["charged"] is False
    assert "bad.example" in body["machine_reason"]
    assert calls["settle"] == 0


def test_batch_valid_single_settlement(client):
    r = client.post("/v1/trust/batch",
                    json={"cards": [GOOD_CARD, GOOD_CARD]}, headers=hdr())
    body = r.json()
    assert r.status_code == 200
    assert body["charged"] is True
    assert body["payer"] == PAYER
    assert calls["settle"] == 1


def test_ledger_record_first(tmp_path, monkeypatch):
    """Lev: 'write the ledger record first' — la primera linea del ledger es in_flight,
    ANTES de cualquier settlement; la transicion settled llega despues."""
    calls["settle"] = 0
    monkeypatch.setattr(fs, "LEDGER", str(tmp_path / "ledger.jsonl"))
    monkeypatch.setattr(fs, "payment_middleware", fake_payment_middleware)
    monkeypatch.setattr(fs, "verify_agent_trust_card", fake_verifier)
    c = TestClient(fs.app, raise_server_exceptions=False)
    c.post("/v1/trust/verify", json={"card": GOOD_CARD}, headers=hdr())
    lines = [json.loads(l) for l in open(fs.LEDGER)]
    assert lines[0]["state"] == "in_flight"    # registro primero
    assert any(l["state"] == "settled" for l in lines)  # confirmacion despues
    assert calls["settle"] == 1


# ============================================================================
# 2ª ronda de Lev (4-dic, probe sobre 6d4e8893): L1 ledger honesty + L2 first_seen
# ============================================================================

def test_settled_requires_receipt_evidence(client):
    """Lev L1: un 200 SIN x-payment-response verificable NO puede marcar el ledger
    como 'settled' — el registro de auditoria no puede afirmar un cargo que la
    respuesta no muestra. Esperado: settled_unverified + charged=false."""
    calls["receipt"] = False            # settle simulado sin header de receipt
    r = client.post("/v1/trust/verify", json={"card": GOOD_CARD}, headers=hdr())
    body = r.json()
    assert r.status_code == 200
    assert body["charged"] is False                  # sin evidencia => sin cargo afirmado
    assert body["settlement_evidence"] == "missing"
    assert "payer" not in body
    lines = [json.loads(l) for l in open(fs.LEDGER)]
    states = [l["state"] for l in lines if l.get("intent_hash")]
    assert "settled" not in states                   # L1: NUNCA 'settled' sin receipt
    assert states[0] == "in_flight"
    assert "settled_unverified" in states            # estado honesto


def test_first_seen_is_stable_across_retries(client):
    """Lev L2: first_seen debe ser la PRIMERA aparicion del intent y NO moverse en
    cada retry (antes: 15:17:24.432011 -> 15:17:24.434921 en el 3er intento)."""
    firsts = []
    for _ in range(3):
        r = client.post("/v1/trust/verify", json={"card": GOOD_CARD}, headers=hdr())
        body = r.json()
        if "retry" in body:
            firsts.append(body["retry"]["first_seen"])
            assert body["retry"]["previous_state"] == "settled"
    assert len(firsts) == 2                          # intentos 2 y 3 traen marcador
    assert firsts[0] == firsts[1]                    # L2: first_seen IDENTICO
    # y coincide con el ts de la PRIMERA linea de ese intent en el ledger
    lines = [json.loads(l) for l in open(fs.LEDGER)]
    ih = body["retry"]["intent_hash"]
    recs = [l for l in lines if l.get("intent_hash") == ih]
    assert recs[0]["ts"] == firsts[0]
    # el marcador enriquecido debe traer occurrences y last_seen coherentes
    r = client.post("/v1/trust/verify", json={"card": GOOD_CARD}, headers=hdr())
    retry = r.json()["retry"]
    assert retry["first_seen"] == firsts[0]          # sigue estable en el 4o intento
