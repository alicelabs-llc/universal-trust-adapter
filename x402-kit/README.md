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
>    **settlement receipt** (`SettleResponse.payer` / header `X-PAYMENT-RESPONSE`),
>    nunca `accepted.payTo` (que es la dirección del cobrador). Con el receipt va
>    `settlement: {transaction, network, amount}` y `charged:true`.
> 3. **Marcador anti-retry (F2b).** Ledger de intents append-only
>    (`INTENT_LEDGER`, JSONL): el registro se escribe **antes** del settlement
>    ("ledger record first, confirm second"). Si el mismo intent (ruta + bytes
>    exactos del cuerpo) ya corrió, la respuesta trae
>    `retry: {duplicate_attempt:true, first_seen, previous_state, note}` — el
>    agente lee el marcador y deja de reintentar pagando. Duplicado tras fallo
>    previo ⇒ `previous_state:"failed_no_charge"`.
>
> Tests: `pytest x402-kit/tests/test_fail_closed.py -v` (9 tests, facilitador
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
pip install "x402[fastapi,httpx,evm]" fastapi uvicorn
export PAY_TO="0xfD856E89Ac88757C339c67E9717528af0cD1d7Ee"
export NETWORK="base-sepolia"          # luego: base (mainnet)
uvicorn fastapi.fastapi_server:app --port 4020
```

`agent-trust-card` (Python) es opcional: si no está instalado, el servicio responde
con `note` en vez de fallar (fallback de desarrollo).

## Instalación (Express/Node)

```bash
npm install @x402/core @x402/evm @x402/express express
node express/server.js   # paymentMiddleware oficial @x402/express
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
