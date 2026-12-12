"""Tests fail-closed del x402-kit fastapi (findings de Lev 1/4-dic + OptiTransfer 10-dic).
Ejecuta: pytest x402-kit/tests/test_fail_closed.py -v
Facilitador MOCADO (no toca red ni mueve dinero): el settle simulado devuelve un
receipt con payer != payTo para demostrar F2; en fallos NO se llama settle (F1).

OptiTransfer (reporte 2026-12-10, commit 955982a0):
  O-F2: el 402 no pagado NO se registra en el intent ledger y su body queda
        INTACTO (sin charged/stage injectados); el PRIMER pago no es duplicate.
  O-F3: el receipt se lee de PAYMENT-RESPONSE (v2); X-PAYMENT-RESPONSE (v1) es fallback.
  O-N1: el import del servidor NO toca red; initialize corre en lifespan.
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
    """Fue accion del SDK >=2.25 (semantica v2): verify al entrar; settle SOLO si
    handler <400. Igual que el real, SOLO cubre rutas pagadas. El receipt sale por
    el header v2 PAYMENT-RESPONSE (O-F3); calls['receipt_header'] permite simular v1."""
    async def mw(request, call_next):
        paid = request.method == "POST" and request.url.path in ("/v1/trust/verify", "/v1/trust/batch")
        if not paid:
            return await call_next(request)
        if not (request.headers.get("payment-signature") or request.headers.get("x-payment")):
            return JSONResponse({"error": "Payment required"}, status_code=402)
        calls["verify"] = calls.get("verify", 0) + 1
        resp = await call_next(request)
        if resp.status_code < 400:
            calls["settle"] += 1
            if calls.get("receipt", True):
                receipt = {"success": True, "payer": PAYER, "transaction": "0xdeadbeef",
                           "network": fs.CAIP2, "amount": "10000"}
                hdr_name = calls.get("receipt_header", "payment-response")
                resp.headers[hdr_name] = base64.b64encode(
                    json.dumps(receipt).encode()).decode()
        return resp
    return mw


@pytest.fixture()
def client(tmp_path, monkeypatch):
    calls["settle"] = 0
    calls["receipt"] = True
    calls["receipt_header"] = "payment-response"
    monkeypatch.setattr(fs, "LEDGER", str(tmp_path / "ledger.jsonl"))
    monkeypatch.setattr(fs, "payment_middleware", fake_payment_middleware)
    monkeypatch.setattr(fs, "verify_agent_trust_card", fake_verifier)
    return TestClient(fs.app, raise_server_exceptions=False)


def hdr():
    # v2: PAYMENT-SIGNATURE es el header de pago del protocolo x402 v2
    return {"payment-signature": "fake-payment-payload"}


def test_health_free_no_ledger(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["fail_closed"] is True


# ============================================================================
# O-F1: import DURO del verificador vendido — si falta, el servidor no arranca
# ============================================================================

def test_verifier_module_is_importable():
    """O-F1: agent_trust_card vendido existe y verifica/invalida tarjetas de verdad."""
    import agent_trust_card  # noqa: F401  (import duro: si falta => no arranca)
    bad = agent_trust_card.verify_agent_trust_card_sync({"spec_version": "OTRO"})
    assert bad["valid"] is False
    assert bad["machine_reason"]


def test_no_payment_402(client):
    r = client.post("/v1/trust/verify", json={"card": GOOD_CARD})
    assert r.status_code == 402
    assert calls["settle"] == 0


# ============================================================================
# O-F2: el 402 no pagado NO entra al ledger y su body queda INTACTO
# ============================================================================

def test_unpaid_402_no_intent_no_body_mutation(client):
    r = client.post("/v1/trust/verify", json={"card": GOOD_CARD})
    body = r.json()
    assert r.status_code == 402
    # el body del 402 es EXACTO el del SDK (sin markers injectados por el kit)
    assert body == {"error": "Payment required"}
    assert "charged" not in body and "stage" not in body and "fail_closed" not in body
    # el ledger NO tiene registro alguno de ese intent (no fue un intent pagado)
    assert not os.path.exists(fs.LEDGER) or os.path.getsize(fs.LEDGER) == 0


def test_unpaid_402_then_first_payment_not_duplicate(client):
    """El flujo estandar x402 (OptiTransfer casos U1/U3): 402 no pagado -> retry CON
    pago. El primer pago NO puede venir marcado duplicate_attempt."""
    client.post("/v1/trust/batch", json={"cards": [GOOD_CARD, GOOD_CARD]})  # 402 sin pago
    r = client.post("/v1/trust/batch", json={"cards": [GOOD_CARD, GOOD_CARD]}, headers=hdr())
    body = r.json()
    assert r.status_code == 200
    assert "retry" not in body                     # O-F2: el primer pago NO es duplicado
    assert body["charged"] is True


def test_invalid_card_422_no_charge(client):
    r = client.post("/v1/trust/verify", json={"card": BAD_CARD}, headers=hdr())
    body = r.json()
    assert r.status_code == 422
    assert body["charged"] is False            # F1: sin cargo en fallo
    assert body["fail_closed"] is True
    assert body["stage"] == "card_verification"
    assert "signature mismatch" in body["machine_reason"]
    assert calls["settle"] == 0                # F1: el settlement NO se ejecuta
    assert "retry" not in body                 # primer intento pagado: sin marcador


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


# ============================================================================
# O-F3: receipt leido de PAYMENT-RESPONSE (v2); X-PAYMENT-RESPONSE (v1) fallback
# ============================================================================

def test_receipt_read_from_v2_header(client):
    calls["receipt_header"] = "payment-response"      # header v2 (SDK >=2.25)
    r = client.post("/v1/trust/verify", json={"card": GOOD_CARD}, headers=hdr())
    body = r.json()
    assert r.status_code == 200
    assert body["charged"] is True                    # O-F3: v2 se lee primero
    assert body["payer"] == PAYER


def test_receipt_v1_header_still_works_as_fallback(client):
    calls["receipt_header"] = "x-payment-response"    # cliente v1 legacy
    r = client.post("/v1/trust/verify", json={"card": GOOD_CARD}, headers=hdr())
    body = r.json()
    assert r.status_code == 200
    assert body["charged"] is True                    # fallback v1 mantiene la compat
    assert body["payer"] == PAYER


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


def test_ledger_empty_after_only_unpaid_requests(tmp_path, monkeypatch):
    """O-F2 reforzado: N requests sin pago => ledger sin NINGUN registro de intent."""
    monkeypatch.setattr(fs, "LEDGER", str(tmp_path / "ledger.jsonl"))
    monkeypatch.setattr(fs, "payment_middleware", fake_payment_middleware)
    monkeypatch.setattr(fs, "verify_agent_trust_card", fake_verifier)
    c = TestClient(fs.app, raise_server_exceptions=False)
    for _ in range(3):
        assert c.post("/v1/trust/verify", json={"card": GOOD_CARD}).status_code == 402
    assert not os.path.exists(fs.LEDGER) or os.path.getsize(fs.LEDGER) == 0


# ============================================================================
# 2ª ronda de Lev (4-dic, probe sobre 6d4e8893): L1 ledger honesty + L2 first_seen
# ============================================================================

def test_settled_requires_receipt_evidence(client):
    """Lev L1: un 200 SIN receipt verificable NO puede marcar el ledger
    como 'settled' — la auditoria no afirma un cargo que la respuesta no muestra."""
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
    """Lev L2: first_seen debe ser la PRIMERA aparicion del intent y NO moverse."""
    firsts = []
    for _ in range(3):
        r = client.post("/v1/trust/verify", json={"card": GOOD_CARD}, headers=hdr())
        body = r.json()
        if "retry" in body:
            firsts.append(body["retry"]["first_seen"])
            assert body["retry"]["previous_state"] == "settled"
    assert len(firsts) == 2                          # intentos 2 y 3 traen marcador
    assert firsts[0] == firsts[1]                    # L2: first_seen IDENTICO
    lines = [json.loads(l) for l in open(fs.LEDGER)]
    ih = body["retry"]["intent_hash"]
    recs = [l for l in lines if l.get("intent_hash") == ih]
    assert recs[0]["ts"] == firsts[0]
    r = client.post("/v1/trust/verify", json={"card": GOOD_CARD}, headers=hdr())
    retry = r.json()["retry"]
    assert retry["first_seen"] == firsts[0]          # sigue estable en el 4o intento


# ============================================================================
# O-N1: el import NO toca red; initialize corre en el lifespan
# ============================================================================

def test_import_makes_no_facilitator_calls():
    """O-N1: importar fastapi_server NO debe sincronizar con el facilitator
    (antes: server.initialize() al import preguntaba a https://x402.org/facilitator)."""
    assert fs.is_initialized() is False


def test_lifespan_initializes_server(monkeypatch, tmp_path):
    """Con el lifespan (uvicorn/TestClient ctx), ensure_initialized corre una vez."""
    monkeypatch.setattr(fs, "LEDGER", str(tmp_path / "ledger.jsonl"))
    monkeypatch.setattr(fs, "payment_middleware", fake_payment_middleware)
    monkeypatch.setattr(fs, "verify_agent_trust_card", fake_verifier)
    done = {"n": 0}

    def fake_initialize():
        done["n"] += 1

    monkeypatch.setattr(fs.server, "initialize", fake_initialize)
    with TestClient(fs.app, raise_server_exceptions=False) as c:
        assert c.get("/health").status_code == 200
        assert fs.is_initialized() is True           # inicializado en arranque
    assert done["n"] == 1                            # exactamente una sincronizacion
