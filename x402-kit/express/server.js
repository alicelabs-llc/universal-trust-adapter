/**
 * UTA x402 Paywall — servidor Express de referencia (ATC/1.0) v4 — FAIL-CLOSED
 *
 * FIX 2026-12-04 (2ª ronda de Lev/Selliks):
 *   L1 (ledger honesty): "settled" SOLO con receipt valido; 200 sin receipt =>
 *       "settled_unverified" + body.settlement_evidence="missing" + charged=false.
 *   L2 (first_seen): ledgerRecord sobreescribia prev en cada match => first_seen se
 *       MOVIA en cada retry. Ahora first_seen = PRIMERA aparicion (append-only =>
 *       cronologico) + last_seen/occurrences; state = ULTIMO estado.
 *   Obs: ledgerRecord lee el ledger completo por request pagada (O(n)) — optimizar
 *        con indice en memoria si crece (no cacheado en v4: semantica multi-proceso).
 *
 * FIX 2026-12-02 (findings de Lev/Selliks):
 *   F1: verificacion fallida => 422 con stage + machine_reason, SIN settlement.
 *   F2: body.payer = PAGADOR real del settlement receipt (X-PAYMENT-RESPONSE),
 *       nunca accepted.payTo (que es el cobrador).
 *   F2b: ledger de intents (registro ANTES del settlement, append-only JSONL);
 *        intent repetido => body.retry.duplicate_attempt=true (el agente no repaga).
 *
 * npm install @x402/core @x402/evm @x402/express express agent-trust-card
 */
import express from "express";
import { createHash } from "node:crypto";
import fs from "node:fs";
import { paymentMiddleware, x402ResourceServer } from "@x402/express";
import { x402ExactEvmScheme } from "@x402/evm/exact/server";
import { verifyAgentTrustCard } from "agent-trust-card";

const app = express();
app.use(express.json({ limit: "64kb" }));

const PAY_TO = process.env.PAY_TO || "0x0000000000000000000000000000000000000000";
const NETWORK = process.env.NETWORK || "base-sepolia";
const FACILITATOR = process.env.FACILITATOR || "https://x402.org/facilitator";
const LEDGER = process.env.INTENT_LEDGER || "./intent_ledger.jsonl";

/** Definición de recursos pagados — precio por llamada en USDC */
const resources = {
  "POST /v1/trust/verify": {
    accepts: [{ scheme: "exact", payTo: PAY_TO, network: NETWORK, maxAmountRequired: "10000" }], // $0.01 (6 decimales)
    description: "UTA: verificación Ed25519 de Agent Trust Card + score de riesgo (ATC/1.0)",
    mimeType: "application/json",
  },
  "POST /v1/trust/batch": {
    accepts: [{ scheme: "exact", payTo: PAY_TO, network: NETWORK, maxAmountRequired: "80000" }], // $0.08
    description: "UTA: verificación por lote (hasta 10 tarjetas) para marketplaces con escrow",
    mimeType: "application/json",
  },
};

const scheme = new x402ExactEvmScheme();
const resourceServer = new x402ResourceServer({ facilitatorUrl: FACILITATOR })
  .registerResourceServerScheme(scheme);

// ============================================================================
// Intent ledger (F2b) — registro append-only ANTES del settlement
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

function fail422(res, stage, machineReason) {
  return res.status(422).json({
    protocol: "ATC/1.0", error: "verification_failed", stage,
    machine_reason: machineReason, charged: false, fail_closed: true,
  });
}

// ============================================================================
// Middleware de marcadores — registrado ANTES de paymentMiddleware => corre
// DESPUES del pago: el receipt ya existe cuando parcheamos el body.
// paymentMiddleware (SDK >=2.25) no liquida en respuestas >=400 (fail-closed).
// ============================================================================
app.use(async (req, res, next) => {
  const paid = req.method === "POST" &&
    (req.path === "/v1/trust/verify" || req.path === "/v1/trust/batch");
  if (!paid) return next();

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
          const receipt = decodeReceipt(res.getHeader("x-payment-response"));
          if (receipt) {
            body.charged = true;
            body.payer = receipt.payer;            // F2: PAGADOR real del receipt
            body.settlement = { transaction: receipt.transaction, network: receipt.network, amount: receipt.amount };
            ledgerMark(ih, "settled");             // L1: settled SOLO con receipt verificable
          } else {
            body.charged = false;                  // L1: 200 sin receipt => el ledger NO afirma settled
            body.settlement_evidence = "missing";
            ledgerMark(ih, "settled_unverified");
          }
        } else if (res.statusCode >= 400) {
          body.charged = false;                    // F1: sin cargo en fallo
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
    const result = await verifyAgentTrustCard(card);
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
      r = await verifyAgentTrustCard(card);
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
app.listen(port, () => console.log(`UTA x402 paywall on :${port} (${NETWORK}) — fail-closed`));
