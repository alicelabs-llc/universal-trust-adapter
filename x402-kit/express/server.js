/**
 * UTA x402 Paywall — servidor Express de referencia (ATC/1.0) v5 — FAIL-CLOSED
 *
 * FIX 2026-12-13 (hallazgos de OptiTransfer, report 10-dic sobre 955982a0):
 *   O-F1 (medium): el servidor NO ARRANCABA — tres imports no existian en los
 *       paquetes que nombraba su cabecera:
 *         - agent-trust-card exporta verifyATC (no verifyAgentTrustCard)
 *         - @x402/evm/exact/server exporta ExactEvmScheme (no x402ExactEvmScheme)
 *         - x402ResourceServer tiene register(...) (no registerResourceServerScheme)
 *       y faltaba construir el facilitator client (HTTPFacilitatorClient de
 *       @x402/core/server) que el constructor de x402ResourceServer espera.
 *       Verificado contra @x402/express 2.33.0 / @x402/evm / agent-trust-card 1.4.1.
 *   O-F2 (medium): el intent ledger registra SOLO requests con header de pago
 *       (PAYMENT-SIGNATURE v2 / X-PAYMENT v1); el 402 no pagado NO entra al
 *       ledger y su body queda INTACTO => el primer pago real ya no sale
 *       marcado duplicate_attempt / "do not re-pay".
 *   O-F3 (low): el receipt se lee de PAYMENT-RESPONSE (v2) primero;
 *       X-PAYMENT-RESPONSE (v1) queda como fallback para clientes v1.
 *
 * FIX 2026-12-04 (2ª ronda de Lev/Selliks):
 *   L1 (ledger honesty): "settled" SOLO con receipt valido; 200 sin receipt =>
 *       "settled_unverified" + body.settlement_evidence="missing" + charged=false.
 *   L2 (first_seen): first_seen = PRIMERA aparicion (append-only => cronologico)
 *       + last_seen/occurrences; state = ULTIMO estado.
 * FIX 2026-12-02 (findings de Lev/Selliks):
 *   F1: verificacion fallida => 422 con stage + machine_reason, SIN settlement.
 *   F2: body.payer = PAGADOR real del settlement receipt, nunca accepted.payTo.
 *   F2b: ledger de intents append-only; intent repetido => duplicate_attempt=true.
 *
 * npm install && npm start   (package.json incluido en este directorio)
 */
import express from "express";
import { createHash } from "node:crypto";
import fs from "node:fs";
import { paymentMiddleware, x402ResourceServer } from "@x402/express";
import { ExactEvmScheme } from "@x402/evm/exact/server";
import { HTTPFacilitatorClient } from "@x402/core/server";
import { verifyATC } from "agent-trust-card";

const app = express();
app.use(express.json({ limit: "64kb" }));

const PAY_TO = process.env.PAY_TO || "0x0000000000000000000000000000000000000000";
const NETWORK = process.env.NETWORK || "base-sepolia";
const FACILITATOR = process.env.FACILITATOR || "https://x402.org/facilitator";
const LEDGER = process.env.INTENT_LEDGER || "./intent_ledger.jsonl";

// CAIP-2 igual que el servidor FastAPI (NETWORK env -> id de red x402)
const CAIP2 = { base: "eip155:8453", "base-sepolia": "eip155:84532" }[NETWORK] || "eip155:84532";

// Headers x402: v2 = PAYMENT-SIGNATURE / PAYMENT-RESPONSE; v1 = X-PAYMENT / X-PAYMENT-RESPONSE
const HDR_SIG_V2 = "payment-signature";
const HDR_SIG_V1 = "x-payment";
const HDR_RECEIPT_V2 = "payment-response";
const HDR_RECEIPT_V1 = "x-payment-response";

/** Definición de recursos pagados — precio por llamada en USDC (red CAIP-2).
 *  El config de rutas de paymentMiddleware (@x402/express 2.x) usa `price` (string
 *  tipo "$0.01"); maxAmountRequired en accepts NO es parseable por parseMoney. */
const resources = {
  "POST /v1/trust/verify": {
    accepts: [{ scheme: "exact", payTo: PAY_TO, price: "$0.01", network: CAIP2 }], // $0.01 por verificación
    description: "UTA: verificación Ed25519 de Agent Trust Card + score de riesgo (ATC/1.0)",
    mimeType: "application/json",
  },
  "POST /v1/trust/batch": {
    accepts: [{ scheme: "exact", payTo: PAY_TO, price: "$0.08", network: CAIP2 }], // $0.08 por lote
    description: "UTA: verificación por lote (hasta 10 tarjetas) para marketplaces con escrow",
    mimeType: "application/json",
  },
};

// O-F1: construcción correcta del resource server (facilitator client + register)
const resourceServer = new x402ResourceServer(new HTTPFacilitatorClient({ url: FACILITATOR }))
  .register(CAIP2, new ExactEvmScheme());

// ============================================================================
// Intent ledger (F2b) — registro append-only ANTES del settlement
// O-F2: SOLO con header de pago; el 402 no pagado no genera intent.
// ============================================================================

const intentHash = (path, rawBody) =>
  createHash("sha256").update(path + "|" + rawBody).digest("hex");

function ledgerRecord(ih, path) {
  const now = new Date().toISOString();
  let prev = null;
  try {
    if (fs.existsSync(LEDGER)) {
      for (const line of fs.readFileSync(LEDGER, "utf8").split("\n")) {
        if (!line.trim()) continue;
        try {
          const rec = JSON.parse(line);
          if (rec.intent_hash === ih) {
            if (!prev) {
              // Lev L2: first_seen = primera aparicion (orden cronologico), nunca se mueve
              prev = { intent_hash: ih, first_seen: rec.ts, last_seen: rec.ts, occurrences: 1, state: rec.state };
            } else {
              prev.last_seen = rec.ts;
              prev.occurrences += 1;
              prev.state = rec.state;
            }
          }
        } catch { /* línea corrupta: se salta */ }
      }
    }
  } catch { /* lectura: no tumba el servicio */ }
  try {
    fs.appendFileSync(LEDGER, JSON.stringify({
      intent_hash: ih, path, ts: now,
      state: prev ? "duplicate_in_flight" : "in_flight",
    }) + "\n");
  } catch { /* el ledger es evidencia; su fallo no tumba el servicio */ }
  return prev;
}

function ledgerMark(ih, state) {
  try {
    fs.appendFileSync(LEDGER, JSON.stringify({ intent_hash: ih, state, ts: new Date().toISOString() }) + "\n");
  } catch { /* idem */ }
}

function decodeReceipt(headerValue) {
  if (!headerValue) return null;
  try {
    return JSON.parse(Buffer.from(headerValue, "base64").toString("utf8"));
  } catch {
    try { return JSON.parse(headerValue); } catch { return null; }
  }
}

function receiptFromRes(res) {
  // O-F3: header v2 primero, fallback v1
  return decodeReceipt(res.getHeader(HDR_RECEIPT_V2) || res.getHeader(HDR_RECEIPT_V1));
}

function fail422(res, stage, machineReason) {
  return res.status(422).json({
    protocol: "ATC/1.0", error: "verification_failed", stage,
    machine_reason: machineReason, charged: false, fail_closed: true,
  });
}

// ============================================================================
// Middleware de marcadores — registrado ANTES de paymentMiddleware => corre
// DESPUES del pago: el receipt ya existe cuando parcheamos el body.
// O-F2: sin header de pago (x-payment v2 / x-payment v1) NO hay intent ni parcheo:
// el 402 challenge pasa EXACTO como lo emite el SDK.
// paymentMiddleware (SDK >=2.25) no liquida en respuestas >=400 (fail-closed).
// ============================================================================
app.use((req, res, next) => {
  const paid = req.method === "POST" &&
    (req.path === "/v1/trust/verify" || req.path === "/v1/trust/batch");
  const withPayment = !!(req.headers[HDR_SIG_V2] || req.headers[HDR_SIG_V1]);
  if (!paid || !withPayment) return next();

  const ih = intentHash(req.path, JSON.stringify(req.body ?? {}));
  const prev = ledgerRecord(ih, req.path);

  // express.json ya consumio el stream: interceptamos res.json para parchear
  const origJson = res.json.bind(res);
  res.json = (body) => {
    try {
      if (body && typeof body === "object") {
        if (prev) {
          body.retry = {
            duplicate_attempt: true, intent_hash: ih,
            first_seen: prev.first_seen, previous_state: prev.state,
            note: "a prior attempt for this exact intent already ran - do not re-pay",
          };
        }
        if (res.statusCode === 200) {
          const receipt = receiptFromRes(res);   // O-F3: v2 primero, v1 fallback
          if (receipt) {
            body.charged = true;
            body.payer = receipt.payer;          // F2: PAGADOR real del receipt
            body.settlement = { transaction: receipt.transaction, network: receipt.network, amount: receipt.amount };
            ledgerMark(ih, "settled");           // L1: settled SOLO con receipt verificable
          } else {
            body.charged = false;                // L1: 200 sin receipt => el ledger NO afirma settled
            body.settlement_evidence = "missing";
            ledgerMark(ih, "settled_unverified");
          }
        } else if (res.statusCode >= 400) {
          body.charged = false;                  // F1: sin cargo en fallo
          body.fail_closed = true;
          if (!body.stage) body.stage = "card_verification";
          ledgerMark(ih, "failed_no_charge");
        }
      }
    } catch { /* el marcado nunca rompe la respuesta */ }
    return origJson(body);
  };
  next();
});

app.use(paymentMiddleware(resources, resourceServer));

/** Health — gratis */
app.get("/health", (_req, res) => res.json({
  ok: true, protocol: "ATC/1.0", rail: "x402", network: NETWORK,
  fail_closed: true, note: "verification failure => 422, settlement cancelled, no charge",
}));

/** Lectura pública de tarjeta — gratis (funnel) */
app.get("/v1/card/:did", async (req, res) => {
  res.json({ did: req.params.did, found: false, note: "public card index pending" });
});

/** Verificación pagada — 1 tarjeta. Invalida => 422 sin cargo (F1). */
app.post("/v1/trust/verify", async (req, res) => {
  const { card } = req.body || {};
  if (!card) {
    return res.status(400).json({ error: "card required (ATC/1.0 JSON)", stage: "input_validation",
                                  machine_reason: "card field required", charged: false, fail_closed: true });
  }
  try {
    const result = await verifyATC(card);
    if (!result.valid) {
      return fail422(res, "card_verification",
        result.machine_reason || result.note || "card failed Ed25519/expiry/revocation checks");
    }
    return res.json({ protocol: "ATC/1.0", verified: true, risk: result.risk ?? null, detail: result });
  } catch (e) {
    return fail422(res, "card_verification", String(e.message || e));
  }
});

/** Verificación pagada — lote. Cualquier fallo => 422 sin cargo (fail-closed). */
app.post("/v1/trust/batch", async (req, res) => {
  const cards = (req.body || {}).cards || [];
  if (!Array.isArray(cards) || cards.length === 0 || cards.length > 10) {
    return res.status(400).json({ error: "cards: 1..10 required", stage: "input_validation",
                                  machine_reason: "batch size must be 1..10", charged: false, fail_closed: true });
  }
  const results = [];
  for (const card of cards) {
    let r;
    try {
      r = await verifyATC(card);
    } catch (e) {
      return fail422(res, "card_verification", `batch aborted at did=${card?.did}: ${String(e.message || e)}`);
    }
    if (!r.valid) {
      return fail422(res, "card_verification",
        `batch aborted at did=${card?.did}: ` + (r.machine_reason || r.note || "card failed checks"));
    }
    results.push({ did: card?.did ?? null, verified: true, risk: r.risk ?? null });
  }
  return res.json({ protocol: "ATC/1.0", count: results.length, results });
});

const port = process.env.PORT || 4020;
app.listen(port, () => console.log(`UTA x402 paywall on :${port} (${NETWORK}/${CAIP2}) — fail-closed`));
