"""
UTA x402 Paywall — servidor FastAPI de referencia (ATC/1.0, Python) v5 — FAIL-CLOSED
FIX 2026-12-13 (hallazgos de OptiTransfer, conformance report 10-dic sobre 955982a0):
  O-F1 (medium): el servidor importaba el paquete `agent-trust-card`, que NO existe
             en PyPI ni en el repo => fallback marcaba TODA tarjeta invalida y toda
             request pagada moria en 422 ("verifier unavailable"). Ahora:
             * el verificador ATC/1.0 esta VENDIDO en este directorio
               (agent_trust_card.py, paridad con agent-trust-card@1.4.1);
             * el import es DURO: si falta, el servidor falla al ARRANQUE
               (nunca responde 422 por verificador ausente).
  O-F2 (medium): el intent ledger registraba TAMBIEN el 402 no pagado como
             "attempt" => el primer pago real (retry estandar del mismo cuerpo)
             llegaba marcado duplicate_attempt/"do not re-pay". Ahora el intent
             SOLO se registra cuando la request TRAE header de pago
             (PAYMENT-SIGNATURE v2 / X-PAYMENT v1); el 402 no pagado pasa
             INTACTO (el body lo escribe el SDK, sin markers injectados).
  O-F3 (low): el receipt se leia de x-payment-response (header v1). El SDK
             x402>=2.25 envia PAYMENT-RESPONSE (v2). Ahora se lee primero el
             header v2 y el v1 queda como fallback para clientes v1.
  O-N1 (nota): server.initialize() ya NO corre en el import (hacia red al
             facilitator por defecto x402.org). Se ejecuta lazy en el
             lifespan de FastAPI: el import es libre de red.
FIX 2026-12-04 (2ª ronda de Lev/Selliks, probe sobre commit 6d4e8893):
  L1 (ledger honesty): "settled" SOLO con receipt valido; 200 sin receipt =>
             "settled_unverified" + body.settlement_evidence="missing" + charged=false.
  L2 (first_seen): first_seen es la PRIMERA aparicion (append-only); last_seen
             + occurrences; state/previous_state = ULTIMO estado.
FIX 2026-12-02 (findings de Lev/Selliks):
  F1: verificacion fallida -> 422 con stage + machine_reason, settlement cancelado.
  F2: payer = receipt.payer del settlement real, nunca accepted.payTo.
  F2b: ledger de intents append-only; intent repetido => retry.duplicate_attempt.

pip install "x402[fastapi,httpx,evm]>=2.25" fastapi uvicorn pynacl
uvicorn fastapi_server:app --port 4020
"""
import base64
import hashlib
import json
import os
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, Request, Response
from pydantic import BaseModel
from fastapi.responses import JSONResponse

from x402 import x402ResourceServer
from x402.http import HTTPFacilitatorClient
from x402.http.middleware.fastapi import payment_middleware  # v2.25+: verify antes del handler, settle despues (200) o cancelacion (>=400)
from x402.mechanisms.evm.exact import ExactEvmServerScheme

# O-F1: import DURO del verificador vendido. Sin verificador => el servidor
# no arranca (antes: fallback 422 "verifier unavailable" en TODAS las pagadas).
from agent_trust_card import verify_agent_trust_card  # noqa: E402  (vendido, mismo dir)

PAY_TO = os.environ.get("PAY_TO", "0x0000000000000000000000000000000000000000")
NETWORK = os.environ.get("NETWORK", "base-sepolia")  # base | base-sepolia
FACILITATOR = os.environ.get("FACILITATOR", "https://x402.org/facilitator")
LEDGER = os.environ.get("INTENT_LEDGER", "./intent_ledger.jsonl")

CAIP2 = {"base": "eip155:8453", "base-sepolia": "eip155:84532"}.get(NETWORK, "eip155:84532")

# Headers x402: v2 = PAYMENT-SIGNATURE / PAYMENT-RESPONSE; v1 = X-PAYMENT / X-PAYMENT-RESPONSE
HDR_SIG_V2 = "payment-signature"
HDR_SIG_V1 = "x-payment"
HDR_RECEIPT_V2 = "payment-response"
HDR_RECEIPT_V1 = "x-payment-response"

# --- Servidor de recursos x402 (verify + settle reales) ---
facilitator = HTTPFacilitatorClient(config={"url": FACILITATOR})
server = x402ResourceServer(facilitator)
server.register("eip155:*", ExactEvmServerScheme())

# O-N1: initialize() SOLO en lifespan (no en import). El import NO toca red.
_init_lock = threading.Lock()
_initialized = False


def ensure_initialized() -> bool:
    """Sincroniza supported kinds del facilitator UNA vez (lazy). Sin red en import."""
    global _initialized
    with _init_lock:
        if not _initialized:
            server.initialize()
            _initialized = True
        return _initialized


def is_initialized() -> bool:
    return _initialized


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Arranque: sincronizar con el facilitator (si falla, el primer request pagado
    # lo reintenta via ensure_initialized; el 402 challenge no depende de esto).
    try:
        ensure_initialized()
    except Exception as e:  # pragma: no cover — el servicio queda degradado, no muerto
        print(f"[x402-kit] facilitator sync failed at startup: {e}")
    yield


# --- Rutas protegidas: precio por llamada ---
ROUTES = {
    "POST /v1/trust/verify": {
        "accepts": {"scheme": "exact", "payTo": PAY_TO, "price": "$0.01", "network": CAIP2},
        "description": "UTA ATC/1.0: verificacion Ed25519 de Agent Trust Card + score de riesgo",
    },
    "POST /v1/trust/batch": {
        "accepts": {"scheme": "exact", "payTo": PAY_TO, "price": "$0.08", "network": CAIP2},
        "description": "UTA ATC/1.0: verificacion por lote (hasta 10 tarjetas) para escrow de marketplaces",
    },
}

app = FastAPI(title="UTA ATC/1.0 Trust API", version="5.0.0",
              description="Verificacion de confianza para agentes, cobrada por llamada via x402. "
                          "Fail-closed: fallo de verificacion => 422 + cancelacion de settlement (no charge).",
              lifespan=lifespan)


# ============================================================================
# Intent ledger — registro append-only ANTES del settlement (Lev F2b)
# O-F2: SOLO se registran intents de requests QUE TRAEN header de pago. El
# 402 no pagado NO entra al ledger y NO se le injectan markers.
# ============================================================================

def has_payment_header(request_headers) -> bool:
    return bool(request_headers.get(HDR_SIG_V2) or request_headers.get(HDR_SIG_V1))


def intent_hash(path: str, raw_body: bytes) -> str:
    """Intent determinista: ruta + bytes crudos exactos del cuerpo."""
    return hashlib.sha256(path.encode() + b"|" + raw_body).hexdigest()


def ledger_record(ih: str, path: str) -> dict | None:
    """Escribe el registro PRIMERO (append-only) y devuelve el registro previo si es duplicado.
    Lev L2: first_seen = PRIMERA aparicion del intent; last_seen/state = ULTIMA."""
    now = datetime.now(timezone.utc).isoformat()
    prev = None
    try:
        if os.path.exists(LEDGER):
            with open(LEDGER, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if rec.get("intent_hash") == ih:
                        if prev is None:
                            prev = {"intent_hash": ih, "first_seen": rec.get("ts"),
                                    "last_seen": rec.get("ts"), "occurrences": 1,
                                    "state": rec.get("state")}
                        else:
                            prev["last_seen"] = rec.get("ts")
                            prev["occurrences"] += 1
                            prev["state"] = rec.get("state")
    except Exception:
        prev = None
    entry = {"intent_hash": ih, "path": path, "ts": now,
             "state": "duplicate_in_flight" if prev else "in_flight"}
    try:
        with open(LEDGER, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass  # el ledger es evidencia; su fallo no debe tumbar el servicio
    return prev


def ledger_mark(ih: str, state: str) -> None:
    """Transicion de estado append-only (la ultima linea con ese hash gana)."""
    now = datetime.now(timezone.utc).isoformat()
    try:
        with open(LEDGER, "a", encoding="utf-8") as f:
            f.write(json.dumps({"intent_hash": ih, "state": state, "ts": now}) + "\n")
    except Exception:
        pass


def decode_settlement_receipt(header_value: str | None) -> dict | None:
    """PAYMENT-RESPONSE (v2) o X-PAYMENT-RESPONSE (v1) = SettleResponse serializado;
    trae el PAGADOR real (O-F3: el header v2 va primero)."""
    if not header_value:
        return None
    try:
        raw = base64.b64decode(header_value)
        return json.loads(raw)
    except Exception:
        try:
            return json.loads(header_value)
        except Exception:
            return None


def receipt_from_response(response: Response) -> dict | None:
    """O-F3: lee el receipt del header v2 PAYMENT-RESPONSE; fallback al v1."""
    return decode_settlement_receipt(
        response.headers.get(HDR_RECEIPT_V2) or response.headers.get(HDR_RECEIPT_V1))


async def read_response_bytes(response: Response) -> bytes:
    """Consume body_iterator (BaseHTTPMiddleware) o usa .body (respuestas buffered)."""
    if hasattr(response, "body_iterator"):
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
        return b"".join(chunks)
    return getattr(response, "body", b"{}")


# ============================================================================
# Middleware 1 (se registra 1o => corre DESPUES, interior): paywall x402 oficial (>=2.25)
# verify antes del handler; settle SOLO si el handler devuelve <400; cancel en >=400
# ============================================================================

@app.middleware("http")
async def x402_paywall(request: Request, call_next):
    """402 sin pago; nunca 200 sin liquidacion; fallo del handler => cancelacion (no charge)."""
    return await payment_middleware(ROUTES, server)(request, call_next)


# ============================================================================
# Middleware 2 (se registra 2o => EXTERIOR, corre PRIMERO y parchea AL FINAL, tras el settle):
# ledger de intents (SOLO con pago, O-F2) + marcadores.
# ============================================================================

@app.middleware("http")
async def intent_registry_and_markers(request: Request, call_next):
    paid = request.method == "POST" and request.url.path in ("/v1/trust/verify", "/v1/trust/batch")
    # O-F2: sin header de pago NO hay intent que registrar ni body que parchear:
    # el 402 challenge pasa EXACTO como lo escribe el SDK (sin charged/stage falsos).
    if not paid or not has_payment_header(request.headers):
        return await call_next(request)

    raw = await request.body()
    request._body = raw  # cache para downstream (handlers + middleware de pago)
    ih = intent_hash(request.url.path, raw)
    prev = ledger_record(ih, request.url.path)
    request.state.intent_hash = ih

    response = await call_next(request)

    def mutate(body: dict) -> None:
        # marcador anti-retry (Lev F2b): el agente lee esto y NO reintenta pagando
        if prev:
            body["retry"] = {
                "duplicate_attempt": True,
                "intent_hash": ih,
                "first_seen": prev.get("first_seen"),
                "previous_state": prev.get("state"),
                "note": "a prior attempt for this exact intent already ran - do not re-pay",
            }
        if response.status_code == 200:
            receipt = receipt_from_response(response)  # O-F3: v2 primero, v1 fallback
            if receipt:
                # Lev F2: payer = PAGADOR real del settlement receipt, nunca payTo (cobrador)
                body["charged"] = True
                body["payer"] = receipt.get("payer")
                body["settlement"] = {
                    "transaction": receipt.get("transaction"),
                    "network": receipt.get("network"),
                    "amount": receipt.get("amount"),
                }
                # Lev L1: "settled" SOLO con receipt verificable (evidencia de cargo)
                ledger_mark(ih, "settled")
            else:
                # Lev L1: 200 sin receipt => el ledger NO puede afirmar settled
                body["charged"] = False
                body["settlement_evidence"] = "missing"
                ledger_mark(ih, "settled_unverified")
        elif response.status_code >= 400:
            # Lev F1: fallo => sin cargo, marcado en el body
            body["charged"] = False
            body["fail_closed"] = True
            body.setdefault("stage", "card_verification")
            ledger_mark(ih, "failed_no_charge")

    if "application/json" in str(response.headers.get("content-type", "")):
        raw = await read_response_bytes(response)
        try:
            body = json.loads(raw)
        except Exception:
            body = None
        if isinstance(body, dict):
            mutate(body)
            headers = {k: v for k, v in response.headers.items()
                       if k.lower() != "content-length"}
            return JSONResponse(content=body, status_code=response.status_code, headers=headers)
    # Lev L1: rama no-JSON — "settled" solo con receipt; 200 sin receipt => unverified
    receipt = receipt_from_response(response)
    if response.status_code == 200:
        ledger_mark(ih, "settled" if receipt else "settled_unverified")
    else:
        ledger_mark(ih, "failed_no_charge")
    return response


class CardRequest(BaseModel):
    card: dict


class BatchRequest(BaseModel):
    cards: list[dict]


def _fail(stage: str, machine_reason: str) -> JSONResponse:
    """422 fail-closed: sin cargo (el middleware de pago cancela en >=400)."""
    return JSONResponse(status_code=422, content={
        "protocol": "ATC/1.0",
        "error": "verification_failed",
        "stage": stage,
        "machine_reason": machine_reason,
        "charged": False,
        "fail_closed": True,
    })


@app.get("/health")
def health():
    """Gratis: estado del servicio (funnel)."""
    return {"ok": True, "protocol": "ATC/1.0", "rail": "x402", "network": NETWORK,
            "price_verify_usdc": 0.01, "price_batch_usdc": 0.08,
            "fail_closed": True,
            "note": "verification failure => 422, settlement cancelled, no charge"}


@app.get("/v1/card/{did}")
def read_card(did: str):
    """Gratis: lectura publica de tarjeta (funnel del protocolo)."""
    return {"did": did, "found": False, "note": "public card index pending"}


@app.post("/v1/trust/verify")
async def trust_verify(request: Request, body: CardRequest):
    """Pagada ($0.01) SOLO si la verificacion pasa. Invalida => 422 sin cargo."""
    try:
        result = await verify_agent_trust_card(body.card)
    except Exception as e:
        return _fail("card_verification", str(e))
    if not result.get("valid", False):
        return _fail("card_verification",
                     result.get("machine_reason") or result.get("note") or "card failed Ed25519/expiry/revocation checks")
    return {"protocol": "ATC/1.0", "verified": True,
            "risk": result.get("risk"), "detail": result}
    # payer + settlement + charged los inyecta intent_registry_and_markers
    # desde el settlement receipt (SettleResponse.payer), nunca accepted.payTo.


@app.post("/v1/trust/batch")
async def trust_batch(request: Request, body: BatchRequest):
    """Pagada ($0.08) SOLO si TODAS las tarjetas pasan. Cualquier fallo => 422 sin cargo."""
    if len(body.cards) == 0 or len(body.cards) > 10:
        return JSONResponse(status_code=400, content={
            "error": "cards: 1..10 required", "stage": "input_validation",
            "machine_reason": "batch size must be 1..10", "charged": False, "fail_closed": True})
    results = []
    for card in body.cards:
        try:
            r = await verify_agent_trust_card(card)
        except Exception as e:
            return _fail("card_verification", f"batch aborted at did={card.get('did')}: {e}")
        if not r.get("valid", False):
            return _fail("card_verification",
                         f"batch aborted at did={card.get('did')}: "
                         + (r.get("machine_reason") or r.get("note") or "card failed checks"))
        results.append({"did": card.get("did"), "verified": True, "risk": r.get("risk")})
    return {"protocol": "ATC/1.0", "count": len(results), "results": results}
