# UTA x402 Paywall Kit — Vende verificación de confianza ATC/1.0 por llamada (USDC)

Este kit convierte el **Universal Trust Adapter (ATC/1.0)** en un **producto medible**:
endpoints HTTP pagados por llamada vía **x402** (HTTP 402 + stablecoins). Sin contratos,
sin facturación, sin cuentas: cualquier agente que necesite verificar la confianza de
otro agente **paga por request** y queda listado en x402scan.com al recibir tráfico.

> **v2 (seguro):** el servidor FastAPI usa el middleware oficial `x402` (v2.25) con
> **verify + settle reales contra el facilitador**. Probado fail-closed:
> sin header → `402`; header falso → `402` (nunca `200` sin liquidación).
>
> **v3 (fail-closed por contrato, fix 2026-12-02 tras el review de Lev/Selliks):**
>
> 1. **Sin cargo en fallo (F1).** Verificación fallida ⇒ `422` con `stage` y
>    `machine_reason`, settlement **cancelado** (cero movimientos), body con
>    `charged:false` y `fail_closed:true`. En lote: cualquier tarjeta inválida
>    aborta el batch completo con 422 — nunca un 200 parcial.
> 2. **Payer verdadero (F2).** El body devuelve `payer` tomado del
>    **settlement receipt** (`SettleResponse.payer`), nunca `accepted.payTo`
>    (que es la dirección del cobrador). Con el receipt va
>    `settlement: {transaction, network, amount}` y `charged:true`.
> 3. **Marcador anti-retry (F2b).** Ledger de intents append-only
>    (`INTENT_LEDGER`, JSONL): el registro se escribe **antes** del settlement
>    ("ledger record first, confirm second"). Si el mismo intent (ruta + bytes
>    exactos del cuerpo) ya corrió, la respuesta trae
>    `retry: {duplicate_attempt:true, first_seen, previous_state, note}` — el
>    agente lee el marcador y deja de reintentar pagando. Duplicado tras fallo
>    previo ⇒ `previous_state:"failed_no_charge"`.
>
> **v5 (hallazgos de OptiTransfer, conformance report 2026-12-10 sobre 955982a0):**
>
> 1. **Verificador vendido (O-F1).** El servidor importaba un paquete
>    `agent-trust-card` que no existe en PyPI ⇒ toda request pagada moría en
>    422 "verifier unavailable". Ahora el verificador ATC/1.0 está vendido en
>    `x402-kit/fastapi/agent_trust_card.py` (paridad con `agent-trust-card@1.4.1`:
>    RFC 8785 JCS + Ed25519 + controles ATC-001..008 + ledger envelopes ATC/3.0
>    con registry de llaves CA). El import es duro: sin verificador el servidor
>    falla al arranque, nunca responde 422 silencioso. El Express arranca de
>    nuevo (imports corregidos a las exportaciones reales de `@x402/express`,
>    `@x402/evm/exact/server`, `@x402/core/server` y `agent-trust-card`).
> 2. **El 402 no pagado no es un intent (O-F2).** El ledger solo registra
>    requests CON header de pago (`PAYMENT-SIGNATURE` v2 / `X-PAYMENT` v1) y el
>    402 no pagado pasa con el body EXACTO del SDK: el primer pago real ya no
>    sale marcado `duplicate_attempt` / "do not re-pay".
> 3. **Receipt v2 (O-F3).** El settlement receipt se lee de `PAYMENT-RESPONSE`
>    (v2); `X-PAYMENT-RESPONSE` queda como fallback v1. Antes toda liquidación
>    se habría registrado como `charged:false` / `settled_unverified`.
> 4. **Import libre de red (O-N1).** `server.initialize()` corre en el lifespan
>    de FastAPI (no en el import): los tests no tocan red.
>
> Tests: `pytest x402-kit/tests/test_fail_closed.py -v` (19 tests, facilitador
> mocado — cero red, cero dinero).

## Qué se vende

| Endpoint | Precio (USDC) | Qué entrega |
|---|---|---|
| `POST /v1/trust/verify` | $0.01 | Verificación Ed25519 de Agent Trust Card + score de riesgo |
| `POST /v1/trust/batch` | $0.08 | Hasta 10 tarjetas por llamada (marketplaces con escrow) |
| `GET /v1/card/:did` | gratis | Lectura pública (funnel + SEO de protocolo) |
| `GET /health` | gratis | Estado y precios del servicio |

**Case de venta:** RentAHuman.ai y dealwork.ai fondean escrow entre agentes sin verificación
de contraparte. UTA es el *Know-Your-Agent* que falta: se integra delante del escrow.

## Wallet de tesorería (testnet activa)

- Dirección `PAY_TO` de AliceLabs: `0xfD856E89Ac88757C339c67E9717528af0cD1d7Ee`
- Red inicial: `base-sepolia` (testnet). Faucet USDC: https://faucet.circle.com / https://www.alchemy.com/faucets/base-sepolia

## Instalación (FastAPI — recomendado, seguro)

```bash
pip install "x402[fastapi,httpx,evm]" fastapi uvicorn pynacl
export PAY_TO="0xfD856E89Ac88757C339c67E9717528af0cD1d7Ee"
export NETWORK="base-sepolia"          # luego: base (mainnet)
uvicorn fastapi.fastapi_server:app --port 4020
```

El verificador ATC/1.0 está vendido (`x402-kit/fastapi/agent_trust_card.py`):
no requiere ningún paquete PyPI extra y verifica tarjetas emitidas por el CA
npm oficial (RFC 8785 JCS + Ed25519, paridad verificada issue↔verify).

## Instalación (Express/Node)

```bash
cd x402-kit/express && npm install && npm start
# deps: @x402/express + @x402/evm + @x402/core + agent-trust-card (package.json incluido)
```

## Deploy one-click

- **Render**: New → Web Service → Docker → variables `PAY_TO`, `NETWORK` → deploy.
  (`render.yaml` incluido: blueprint).
- **Railway / Fly.io / Cloudflare Run**: mismo Dockerfile, mismas 2 variables.
- **Local**: `docker compose up` o `uvicorn` directo.

## Checklist de producción

- [x] Contrato 402 probado (sin pago → 402; pago falso → 402; nunca 200 sin settle)
- [x] Wallet de tesorería generada (clave en secret store local, 0600)
- [ ] Deploy en host permanente (Render/Railway/Fly free tier) — testnet
- [ ] 1ª llamada real con USDC testnet → aparición en x402scan.com
- [ ] Migrar a `base` mainnet con monto real
- [ ] Pitch B2B a RentAHuman / dealwork (KYA pre-escrow)

## Referencias

- x402 Foundation: https://github.com/x402-foundation/x402 — paquetes `@x402/*` (TS) y `pip install "x402[fastapi]"` (Python v2.25: `payment_middleware` en `x402.http.middleware.fastapi`, `HTTPFacilitatorClient(config={"url": ...})`)
- Explorador en vivo: https://x402scan.com
- AP2 (Google) demuestra el flujo autónomo con x402: https://ap2-protocol.org
- Especificación ATC/1.0: este repo (`spec/`)

## Featured in

- **XERJ Corpus Hub** — seleccionado como referencia de código funcionando para agentes:
  "x402 paywall kit — sell ATC/1.0 trust checks per-call in USDC"
  ([hub.xerj.org](https://hub.xerj.org) · [xerj](https://github.com/xerj-org/xerj)).
  Si tu agente necesita cobrar llamadas API per-call en USDC, este kit es el patrón de referencia.
