"""
agent_trust_card — verificador ATC/1.0 vendido (Python) v1.4.1-parity
=====================================================================
FIX OptiTransfer F1 (10-dic-2026): el servidor FastAPI importaba un paquete
`agent-trust-card` que NO existe en PyPI ni en el repo => fallback marcaba
TODA tarjeta invalida y toda request pagada moria en 422 ("verifier unavailable").

Este modulo porta el verificador oficial npm `agent-trust-card@1.4.1`
(src/verify.mjs, src/issue.mjs, src/ledger-card.mjs) a Python, con las MISMAS
semanticas:
  ATC-001 Identidad         (estructural)
  ATC-002 Attestation       (estructural + cripto)
  ATC-003 Capabilities      (estructural + enums)
  ATC-004 Evidence          (estructural)
  ATC-005 Risk              (estructural + rango)
  ATC-006 Signature         (Ed25519 + RFC 8785 JCS + SHA-256)
  ATC-007 Revocation        (estructural — fetch opt-in)
  ATC-008 Expiration        (ventana de fechas, skew 5 min)
  ATC/3.0-core ledger envelopes (auto-dispatch, registry de llaves CA embebida,
            fail-closed ante llave desconocida/comprometida)

Canonicalizacion: RFC 8785 JCS (orden de llaves por unidades de codigo UTF-16,
escapes tipo JSON.stringify, numeros estilo ES6 Number::toString).
Cripto: Ed25519 (RFC 8032) via PyNaCl. Llave CA: base64 SPKI DER (o raw 32 bytes).

El modulo se importa como `agent_trust_card` (esta vendido junto a
fastapi_server.py): si falta, el servidor DEBE fallar al arranque
(import duro, sin fallback 422 — hallazgo F1 de OptiTransfer).

pip install "x402[fastapi,httpx,evm]>=2.25" fastapi uvicorn pynacl
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import nacl.exceptions
from nacl.signing import VerifyKey

ATC_SPEC_VERSION = "ATC/1.0"
ATC_ALGORITHM = "Ed25519"
ATC_MAX_TTL_DAYS_DEFAULT = 90

CARD_ID_PATTERN = re.compile(r"^ATC-\d{4}-\d{6,}$")
BASE64_PUBLIC_KEY = re.compile(r"^[A-Za-z0-9+/]{43,90}={0,2}$")
BASE64_SIGNATURE = re.compile(r"^[A-Za-z0-9+/]{86,400}={0,3}$")
HEX_SHA256 = re.compile(r"^[a-f0-9]{64}$")
ED25519_SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")

CAPABILITY_ENUMS = {
    "filesystem": {"read": ["none", "own_dir", "temp_dir", "home_dir", "system", "all"],
                   "write": ["none", "own_dir", "temp_dir", "home_dir", "system", "all"]},
    "network": {"egress": ["none", "allowlist", "all"],
                "ingress": ["none", "bound_ports", "all"]},
    "shell": {"exec": ["none", "sandboxed", "unrestricted"],
              "spawn": ["none", "sandboxed", "unrestricted"]},
    "credentials": {"read_env": ["none", "allowlist", "all"],
                    "read_files": ["none", "allowlist", "all"]},
    "process": {"subprocess": ["none", "sandboxed", "unrestricted"],
                "signals": ["none", "own", "all"]},
}

REQUIRED_CONTROLS = ["ATC-001", "ATC-002", "ATC-003", "ATC-004",
                     "ATC-005", "ATC-006", "ATC-007", "ATC-008"]

# Registry de llaves CA MarketNow (SOLO llaves publicas — nunca material privado).
MN_CA_KEY_REGISTRY = {
    "ca-key-001": {"spki_b64": "MCowBQYDK2VwAyEA8p1XlAnt5QRCGbyDRi8+U9MCvt8Xyzq36Rar45JHszM=", "status": "retired"},
    "mn-ca-002": {"spki_b64": "MCowBQYDK2VwAyEATlD16v6Fy/+GM4je2SxwCz7yFEeo9d8LwqZf0yN8oFY=", "status": "retired-compromised"},
    "mn-ca-003": {"spki_b64": "MCowBQYDK2VwAyEAUWJgyMWp9oKIGwN9EG8ayz/mYYp1lcQBI58rtpOs8CM=", "status": "active"},
}
ATC30_CANON_OK = {"RFC_8785_JCS", "RFC 8785 JCS", "RFC 8785 JCS (JSON Canonicalization Scheme)"}


# ============================================================================
# RFC 8785 JCS — canonical JSON (paridad con el paquete npm `canonicalize`)
# ============================================================================

_JCS_ESCAPES = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\t": "\\t",
                "\n": "\\n", "\f": "\\f", "\r": "\\r"}


def _jcs_str(s: str) -> str:
    out = ['"']
    for ch in s:
        if ch in _JCS_ESCAPES:
            out.append(_JCS_ESCAPES[ch])
        elif ord(ch) < 0x20:
            out.append("\\u%04x" % ord(ch))
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _jcs_num(n: float) -> str:
    # ES6 Number::toString: los enteros nunca llevan punto ni exponente; los
    # exponentes no llevan ceros a la izquierda ni '+' en Python 3 <3.11 style.
    if n != n or n in (float("inf"), float("-inf")):
        raise ValueError("RFC 8785: NaN/Infinity no son JSON serializables")
    if n == int(n) and abs(n) < 1e21:
        return str(int(n))
    s = repr(n)
    s = re.sub(r"e([+-])0+(\d)", r"e\1\2", s)
    return s


def _utf16_key(k: str):
    # RFC 8785 3.2.3: orden por unidades de codigo UTF-16 (pares big-endian).
    b = k.encode("utf-16-be")
    return [(b[i] << 8) | b[i + 1] for i in range(0, len(b), 2)]


def jcs(obj) -> str:
    """RFC 8785 JCS canónico (string)."""
    if obj is True:
        return "true"
    if obj is False:
        return "false"
    if obj is None:
        return "null"
    if isinstance(obj, str):
        return _jcs_str(obj)
    if isinstance(obj, int):
        return str(obj)
    if isinstance(obj, float):
        return _jcs_num(obj)
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(jcs(v) for v in obj) + "]"
    if isinstance(obj, dict):
        keys = sorted(obj.keys(), key=_utf16_key)
        return "{" + ",".join(_jcs_str(k) + ":" + jcs(obj[k]) for k in keys) + "}"
    raise ValueError("RFC 8785: tipo no serializable: %r" % type(obj))


def canonicalize_atc(atc: dict) -> str:
    """Forma canonica del payload (con signature y hash en blanco) — issue.mjs."""
    payload = json.loads(json.dumps(atc))
    if not isinstance(payload.get("attestation"), dict):
        payload["attestation"] = {}
    payload["attestation"]["signature"] = ""
    payload["attestation"]["signed_payload_hash"] = ""
    return jcs(payload)


def compute_payload_hash(atc: dict) -> str:
    return hashlib.sha256(canonicalize_atc(atc).encode("utf-8")).hexdigest()


# ============================================================================
# Ed25519 helpers
# ============================================================================

def _load_ed25519_pub(key_b64: str) -> VerifyKey:
    der = base64.b64decode(key_b64)
    if der[:12] == ED25519_SPKI_PREFIX and len(der) == 44:
        raw = der[12:]
    elif len(der) == 32:
        raw = der
    else:
        raise ValueError("no es una llave publica Ed25519 (SPKI DER o raw 32 bytes)")
    return VerifyKey(raw)


def _ed25519_verify(pub: VerifyKey, msg: bytes, sig: bytes) -> bool:
    try:
        pub.verify(msg, sig)
        return True
    except (nacl.exceptions.BadSignatureError, ValueError):
        return False


# ============================================================================
# Controles ATC-001..008 (paridad con verify.mjs)
# ============================================================================

def _is_object(v):
    return isinstance(v, dict)


def _has_fields(obj, fields):
    return all(f in (obj or {}) for f in fields)


def _result(errors, warnings):
    return {"errors": errors, "warnings": warnings}


def check_atc_001_identity(atc):
    errors, warnings = [], []
    if not _is_object(atc.get("identity")):
        return _result(["ATC-001: identity must be an object"], warnings)
    ident = atc["identity"]
    if not _has_fields(ident, ["agent_id", "agent_name", "agent_owner"]):
        errors.append("ATC-001: identity must include agent_id, agent_name, agent_owner")
    aid = ident.get("agent_id")
    if not isinstance(aid, str) or not (3 <= len(aid) <= 128):
        errors.append("ATC-001: identity.agent_id must be 3-128 chars")
    elif not re.fullmatch(r"[a-zA-Z0-9_-]+", aid):
        errors.append("ATC-001: identity.agent_id must be alphanumeric + hyphens/underscores only")
    for field, mx in (("agent_name", 100), ("agent_owner", 100)):
        v = ident.get(field)
        if not isinstance(v, str) or not (1 <= len(v) <= mx):
            errors.append(f"ATC-001: identity.{field} must be 1-{mx} chars")
    oc = ident.get("owner_contact")
    if oc is not None and (not isinstance(oc, str) or not (oc.startswith("mailto:") or oc.startswith("https:"))):
        warnings.append("ATC-001: identity.owner_contact should be a mailto: or https: URL")
    return _result(errors, warnings)


def check_atc_002_attestation(atc):
    errors, warnings = [], []
    if not _is_object(atc.get("attestation")):
        return _result(["ATC-002: attestation must be an object"], warnings)
    att = atc["attestation"]
    if not _has_fields(att, ["subject_public_key", "subject_algorithm", "signature", "signed_payload_hash"]):
        errors.append("ATC-002: attestation must include subject_public_key, subject_algorithm, signature, signed_payload_hash")
    if att.get("subject_algorithm") != ATC_ALGORITHM:
        errors.append(f"ATC-002: subject_algorithm must be '{ATC_ALGORITHM}' (got {att.get('subject_algorithm')})")
    ca_alg = att.get("ca_algorithm")
    if ca_alg and ca_alg != ATC_ALGORITHM:
        errors.append(f"ATC-002: ca_algorithm must be '{ATC_ALGORITHM}' (got {ca_alg})")
    spk = att.get("subject_public_key")
    if isinstance(spk, str) and not BASE64_PUBLIC_KEY.match(spk):
        errors.append("ATC-002: attestation.subject_public_key is not a valid base64 Ed25519 SPKI key")
    sig = att.get("signature")
    if isinstance(sig, str) and not BASE64_SIGNATURE.match(sig):
        errors.append("ATC-002: attestation.signature is not a valid base64 Ed25519 signature")
    sph = att.get("signed_payload_hash")
    if isinstance(sph, str) and not HEX_SHA256.match(sph):
        errors.append("ATC-002: attestation.signed_payload_hash is not a valid hex SHA-256")
    return _result(errors, warnings)


def check_atc_003_capabilities(atc):
    errors, warnings = [], []
    if not _is_object(atc.get("capabilities")):
        return _result(["ATC-003: capabilities must be an object"], warnings)
    caps = atc["capabilities"]
    for cat, subfields in CAPABILITY_ENUMS.items():
        if not _is_object(caps.get(cat)):
            errors.append(f"ATC-003: capabilities.{cat} must be an object")
            continue
        for field, allowed in subfields.items():
            v = caps[cat].get(field)
            if v is None:
                errors.append(f"ATC-003: capabilities.{cat}.{field} is missing")
            elif not isinstance(v, str) or v not in allowed:
                errors.append(f"ATC-003: capabilities.{cat}.{field} must be one of: {', '.join(allowed)} (got {json.dumps(v)})")
    return _result(errors, warnings)


def check_atc_004_evidence(atc):
    errors, warnings = [], []
    if not _is_object(atc.get("evidence")):
        return _result(["ATC-004: evidence must be an object"], warnings)
    ev = atc["evidence"]
    if not _has_fields(ev, ["audit_pipeline", "audit_completed_at", "static_checks",
                            "dynamic_checks", "runtime_checks", "findings"]):
        errors.append("ATC-004: evidence must include audit_pipeline, audit_completed_at, static_checks, dynamic_checks, runtime_checks, findings")
    ac = ev.get("audit_completed_at")
    if ac is not None:
        try:
            datetime.fromisoformat(str(ac).replace("Z", "+00:00"))
        except Exception:
            errors.append("ATC-004: evidence.audit_completed_at is not a valid ISO 8601 timestamp")
    findings = ev.get("findings")
    if isinstance(findings, list):
        for i, f in enumerate(findings):
            if not _is_object(f):
                errors.append(f"ATC-004: evidence.findings[{i}] must be an object")
                continue
            if not _has_fields(f, ["layer", "rule_id", "severity", "description"]):
                errors.append(f"ATC-004: evidence.findings[{i}] must include layer, rule_id, severity, description")
            if f.get("severity") and f["severity"] not in ("info", "low", "medium", "high", "critical"):
                errors.append(f"ATC-004: evidence.findings[{i}].severity must be info/low/medium/high/critical (got {f['severity']})")
    return _result(errors, warnings)


def check_atc_005_risk(atc):
    errors, warnings = [], []
    if not _is_object(atc.get("risk")):
        return _result(["ATC-005: risk must be an object"], warnings)
    r = atc["risk"]
    if not _has_fields(r, ["trust_score", "risk_level", "decision_authority", "score_explanation", "scored_at"]):
        errors.append("ATC-005: risk must include trust_score, risk_level, decision_authority, score_explanation, scored_at")
    ts = r.get("trust_score")
    if not isinstance(ts, int) or isinstance(ts, bool) or not (0 <= ts <= 10):
        errors.append("ATC-005: risk.trust_score must be an integer 0-10")
    else:
        expected = "low" if ts >= 8 else "medium" if ts >= 5 else "high" if ts >= 2 else "critical"
        if r.get("risk_level") and r["risk_level"] != expected:
            warnings.append(f"ATC-005: risk.risk_level='{r['risk_level']}' but trust_score={ts} implies '{expected}'")
    rl = r.get("risk_level")
    if rl and rl not in ("low", "medium", "high", "critical"):
        errors.append(f"ATC-005: risk.risk_level must be low/medium/high/critical (got {rl})")
    da = r.get("decision_authority")
    if da and da != "consumer":
        errors.append(f"ATC-005: risk.decision_authority must be 'consumer' in ATC/1.0 (got {da})")
    return _result(errors, warnings)


def check_atc_006_signature(atc, ca_public_key=None):
    errors, warnings = [], []
    try:
        canonical = canonicalize_atc(atc)
    except Exception as e:
        return _result([f"ATC-006: canonicalization failed: {e}"], warnings)
    computed = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    claimed = (atc.get("attestation") or {}).get("signed_payload_hash")
    if computed != claimed:
        errors.append(f"ATC-006: signed_payload_hash mismatch — expected {computed[:16]}..., got {(claimed or '')[:16]}...")
    ca_key = ca_public_key or (atc.get("issuer") or {}).get("ca_public_key")
    if not ca_key:
        return _result(errors + ["ATC-006: no CA public key provided (neither in argument nor in atc.issuer.ca_public_key)"], warnings)
    sig_b64 = (atc.get("attestation") or {}).get("signature")
    if not isinstance(sig_b64, str):
        return _result(errors + ["ATC-006: missing attestation.signature"], warnings)
    try:
        pub = _load_ed25519_pub(ca_key)
        ok = _ed25519_verify(pub, canonical.encode("utf-8"), base64.b64decode(sig_b64))
    except Exception as e:
        errors.append(f"ATC-006: signature verification threw: {e}")
        return _result(errors, warnings)
    if not ok:
        errors.append("ATC-006: Ed25519 signature verification failed")
    return _result(errors, warnings)


def check_atc_007_revocation(atc):
    errors, warnings = [], []
    if not _is_object(atc.get("revocation")):
        return _result(["ATC-007: revocation must be an object"], warnings)
    rev = atc["revocation"]
    if not _has_fields(rev, ["revocation_check_url", "revocation_check_method", "revocation_check_required"]):
        errors.append("ATC-007: revocation must include revocation_check_url, revocation_check_method, revocation_check_required")
    m = rev.get("revocation_check_method")
    if m and m not in ("ocsp", "crl", "simple_json"):
        errors.append(f"ATC-007: revocation_check_method must be ocsp/crl/simple_json (got {m})")
    if rev.get("revocation_check_required") is True:
        warnings.append("ATC-007: revocation_check_required=true but this verifier does not fetch the list by default. Caller must check separately.")
    return _result(errors, warnings)


def check_atc_008_expiration(atc):
    errors, warnings = [], []
    if not _is_object(atc.get("validity")):
        return _result(["ATC-008: validity must be an object"], warnings)
    v = atc["validity"]
    if not _has_fields(v, ["issued_at", "expires_at", "max_ttl_days"]):
        errors.append("ATC-008: validity must include issued_at, expires_at, max_ttl_days")
    now = datetime.now(timezone.utc)
    issued = expires = None
    try:
        issued = datetime.fromisoformat(str(v["issued_at"]).replace("Z", "+00:00"))
    except Exception:
        errors.append("ATC-008: validity.issued_at is not a valid ISO 8601 timestamp")
    try:
        expires = datetime.fromisoformat(str(v["expires_at"]).replace("Z", "+00:00"))
    except Exception:
        errors.append("ATC-008: validity.expires_at is not a valid ISO 8601 timestamp")
    ttl = v.get("max_ttl_days")
    if not isinstance(ttl, int) or isinstance(ttl, bool) or not (1 <= ttl <= 365):
        errors.append("ATC-008: validity.max_ttl_days must be 1-365")
    if issued and expires:
        ttl_days = (expires - issued).total_seconds() / 86400000.0
        if ttl_days > (ttl if isinstance(ttl, int) else 10**9):
            errors.append(f"ATC-008: actual TTL ({ttl_days:.1f} days) exceeds max_ttl_days ({ttl})")
        skew5 = __import__("datetime").timedelta(minutes=5)
        if now < issued - skew5:
            errors.append("ATC-008: ATC issued in the future (clock skew > 5min)")
        skew = __import__("datetime").timedelta(minutes=5)
        if now > expires + skew:
            errors.append("ATC-008: ATC expired (clock skew > 5min)")
        if expires - skew < now < expires:
            days = (expires - now).days
            warnings.append(f"ATC-008: ATC expires in less than 7 days ({days + 1} days)")
    return _result(errors, warnings)


# ============================================================================
# Tarjetas ledger ATC/3.0-core (paridad con ledger-card.mjs)
# ============================================================================

def is_ledger_card(doc) -> bool:
    return bool(
        doc and isinstance(doc, dict) and not isinstance(doc, list)
        and isinstance(doc.get("card_id"), str)
        and isinstance(doc.get("payload"), dict)
        and doc.get("signature")
        and isinstance(doc.get("signature"), dict)
        and isinstance(doc["payload"].get("schema_version"), str)
        and doc["payload"]["schema_version"].startswith("1.")
    )


def verify_ledger_card(card, options=None):
    options = options or {}
    errors, warnings, passed, failed = [], [], [], []

    def fail(ctrl, msg):
        failed.append(ctrl)
        errors.append(msg)

    if not is_ledger_card(card):
        return {
            "valid": False, "format": "ATC/3.0-core",
            "errors": ["not a production ledger envelope — expected {card_id, status, payload (schema_version 1.x), signature}"],
            "warnings": warnings, "controls_passed": [], "controls_failed": ["ATC30-ENVELOPE"],
            "card_id": card.get("card_id") if isinstance(card, dict) else None,
            "machine_reason": "not a production ledger envelope",
            "note": "not a production ledger envelope",
        }
    passed.append("ATC30-ENVELOPE")
    p, sig = card["payload"], card["signature"]

    if p.get("card_id") != card["card_id"]:
        fail("ATC30-PAYLOAD", f'card_id mismatch: envelope "{card["card_id"]}" vs payload "{p.get("card_id")}"')
    elif not (p.get("metadata") or {}).get("issued_at") or not (p.get("metadata") or {}).get("expires_at"):
        fail("ATC30-PAYLOAD", "payload.metadata.{issued_at,expires_at} required")
    elif not p.get("agent_id"):
        fail("ATC30-PAYLOAD", "payload.agent_id required")
    else:
        passed.append("ATC30-PAYLOAD")

    canon_doc = str(sig.get("canonicalization_method") or sig.get("canonical_json") or "")
    if canon_doc and canon_doc.strip() not in ATC30_CANON_OK:
        fail("ATC30-CANON", f"unsupported documented canonicalization: {canon_doc}")
    else:
        if not canon_doc:
            warnings.append("no canonicalization field — assuming RFC 8785 JCS")
        passed.append("ATC30-CANON")

    if card.get("status") and card["status"] != "active":
        fail("ATC30-LIFECYCLE", f"card status is {card['status']} (revocation path — check the CRL/OCSP)")
    else:
        exp = (p.get("metadata") or {}).get("expires_at")
        if exp:
            try:
                if datetime.fromisoformat(str(exp).replace("Z", "+00:00")) < datetime.now(timezone.utc):
                    fail("ATC30-LIFECYCLE", f"card expired at {exp}")
                else:
                    passed.append("ATC30-LIFECYCLE")
            except Exception:
                fail("ATC30-LIFECYCLE", f"payload.metadata.expires_at no es ISO 8601: {exp}")
        else:
            passed.append("ATC30-LIFECYCLE")

    hash_valid = signature_valid = None
    trust_anchor = None
    canonical_sha256 = None
    try:
        canonical = jcs(p)
        canonical_bytes = canonical.encode("utf-8")
        canonical_sha256 = hashlib.sha256(canonical_bytes).hexdigest()
        if sig.get("signed_payload_hash"):
            hash_valid = canonical_sha256 == sig["signed_payload_hash"]
            if hash_valid:
                passed.append("ATC30-HASH")
            else:
                fail("ATC30-HASH", "sha256(canonical payload) does not match signature.signed_payload_hash")
        else:
            warnings.append("signed_payload_hash absent — hash pre-check skipped")

        anchor_pub = None
        ca_override = options.get("ca_public_key")
        if isinstance(ca_override, str):
            anchor_pub = _load_ed25519_pub(ca_override)
            trust_anchor = "caller-supplied"
        else:
            claimed = sig.get("ca_key_id") or "mn-ca-003"
            entry = MN_CA_KEY_REGISTRY.get(claimed)
            if not entry:
                fail("ATC30-ANCHOR", f'unknown CA key id "{claimed}" — resolve against GET /api/atc?action=ca-key (fail-closed)')
            elif entry["status"] == "retired-compromised":
                fail("ATC30-ANCHOR", f"signature claims CA key {claimed}, which is retired-compromised — DO NOT verify against it")
            else:
                if entry["status"] == "retired":
                    warnings.append(f"CA key {claimed} is retired (routine rotation) — signature verifies as historical evidence")
                anchor_pub = _load_ed25519_pub(entry["spki_b64"])
                trust_anchor = claimed

        if anchor_pub:
            sig_hex = str(sig.get("value") or "")
            if not re.fullmatch(r"[0-9a-f]{128}", sig_hex):
                fail("ATC30-SIGNATURE", "signature.value must be 64 bytes as 128 hex chars")
            else:
                signature_valid = _ed25519_verify(anchor_pub, canonical_bytes, bytes.fromhex(sig_hex))
                if signature_valid:
                    passed.append("ATC30-SIGNATURE")
                else:
                    fail("ATC30-SIGNATURE", f"Ed25519 signature verification failed against {trust_anchor}")
    except Exception as e:
        fail("ATC30-CRYPTO", f"verification error: {e}")

    passed.sort()
    failed.sort()
    valid = len(errors) == 0
    result = {
        "valid": valid,
        "format": "ATC/3.0-core (production ledger envelope)",
        "spec_version": "ATC/3.0", "profile": "core",
        "controls_passed": passed, "controls_failed": failed,
        "errors": errors, "warnings": warnings,
        "card_id": card["card_id"], "status": card.get("status") or None,
        "agent_id": p.get("agent_id") or None,
        "agent_name": p.get("agent_name") or None,
        "issuer": (p.get("metadata") or {}).get("issuer") or None,
        "trust": p.get("trust") or None,
        "issued_at": (p.get("metadata") or {}).get("issued_at") or None,
        "expires_at": (p.get("metadata") or {}).get("expires_at") or None,
        "crypto": {"algorithm": "Ed25519 (RFC 8032)", "canonicalization": "RFC 8785 JCS",
                   "canonical_sha256": canonical_sha256, "hash_valid": hash_valid,
                   "signature_valid": signature_valid, "trust_anchor": trust_anchor},
        "revocation": {
            "check_url": "https://marketnow.site/api/ocsp?card_id=" + urllib.parse.quote(card["card_id"]),
            "note": "Caller MUST check revocation separately (fail-closed: UNKNOWN = DENY).",
        },
        "decision_authority": "consumer",
    }
    result["machine_reason"] = errors[0] if errors else None
    result["note"] = errors[0] if errors else None
    return result


# ============================================================================
# Revocación (opt-in, paridad con fetchRevocationList/isCardRevoked)
# ============================================================================

def fetch_revocation_list(url, timeout_ms=5000):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout_ms / 1000.0) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status} fetching revocation list from {url}")
        return json.loads(resp.read().decode("utf-8"))


def is_card_revoked(revocation_list, card_id):
    if not revocation_list:
        return {"revoked": False}
    cards = None
    if isinstance(revocation_list.get("cards"), list):
        cards = revocation_list["cards"]
    elif isinstance(revocation_list.get("revoked_cards"), list):
        cards = revocation_list["revoked_cards"]
    if not cards:
        return {"revoked": False}
    for c in cards:
        if c.get("card_id") == card_id:
            is_rev = c.get("status") == "revoked" or ("status" not in c)
            if is_rev:
                return {"revoked": True, "reason": c.get("reason"), "revokedAt": c.get("revoked_at")}
            return {"revoked": False}
    return {"revoked": False}


# ============================================================================
# Verificador top-level (paridad con verifyATC)
# ============================================================================

def _empty_result(spec_version, atc):
    return {
        "valid": False, "spec_version": spec_version,
        "controls_passed": [], "controls_failed": list(REQUIRED_CONTROLS),
        "errors": [], "warnings": [],
        "card_id": (atc or {}).get("card_id") if isinstance(atc, dict) else None,
        "issuer_ca_id": ((atc or {}).get("issuer") or {}).get("ca_id") if isinstance(atc, dict) and isinstance((atc or {}).get("issuer"), dict) else None,
        "trust_score": None, "risk_level": None, "expires_at": None,
        "agent_id": None, "agent_name": None,
        "machine_reason": None, "note": None,
    }


def verify_agent_trust_card_sync(atc, options=None):
    """Port de verifyATC(). Devuelve el mismo shape estructurado que npm 1.4.1
    + machine_reason/note (primer error) para respuestas 422 deterministas."""
    options = options or {}
    if is_ledger_card(atc):
        result = verify_ledger_card(atc, options)
        if options.get("fetch_revocation"):
            result["warnings"].append("fetch_revocation for ledger cards: check https://marketnow.site/api/ocsp?card_id="
                                      + urllib.parse.quote(atc.get("card_id", "")) + " (fail-closed)")
        return result

    errors, warnings, passed, failed = [], [], [], []
    if not _is_object(atc):
        r = _empty_result(None, atc)
        r["errors"] = ["ATC must be an object"]
        r["machine_reason"] = r["note"] = r["errors"][0]
        return r

    card_id = atc.get("card_id") if isinstance(atc.get("card_id"), str) else None
    issuer_ca_id = None
    if isinstance(atc.get("issuer"), dict):
        issuer_ca_id = atc["issuer"].get("ca_id")

    if atc.get("spec_version") != ATC_SPEC_VERSION:
        r = _empty_result(atc.get("spec_version"), atc)
        r["errors"] = [f"Invalid spec_version: expected '{ATC_SPEC_VERSION}', got '{atc.get('spec_version')}'"]
        r["trust_score"] = atc.get("risk", {}).get("trust_score") if isinstance(atc.get("risk"), dict) else None
        r["risk_level"] = atc.get("risk", {}).get("risk_level") if isinstance(atc.get("risk"), dict) else None
        r["expires_at"] = atc.get("validity", {}).get("expires_at") if isinstance(atc.get("validity"), dict) else None
        r["machine_reason"] = r["note"] = r["errors"][0]
        return r

    if not isinstance(card_id, str) or not CARD_ID_PATTERN.match(card_id):
        errors.append(f"card_id must match ^ATC-\\d{{4}}-\\d{{6,}}$ (e.g. ATC-2026-7777670)")

    checks = [
        ("ATC-001", check_atc_001_identity(atc)),
        ("ATC-002", check_atc_002_attestation(atc)),
        ("ATC-003", check_atc_003_capabilities(atc)),
        ("ATC-004", check_atc_004_evidence(atc)),
        ("ATC-005", check_atc_005_risk(atc)),
        ("ATC-007", check_atc_007_revocation(atc)),
        ("ATC-008", check_atc_008_expiration(atc)),
    ]
    for cid, result in checks:
        if not result["errors"]:
            passed.append(cid)
        else:
            failed.append(cid)
            errors.extend(result["errors"])
        warnings.extend(result["warnings"])

    if "ATC-002" in passed:
        sig_result = check_atc_006_signature(atc, options.get("ca_public_key"))
        if not sig_result["errors"]:
            passed.append("ATC-006")
        else:
            failed.append("ATC-006")
            errors.extend(sig_result["errors"])
        warnings.extend(sig_result["warnings"])
    else:
        failed.append("ATC-006")
        errors.append("ATC-006: skipped because ATC-002 (attestation structure) failed")

    revoked = revoked_reason = revoked_at = None
    if options.get("fetch_revocation") and "ATC-007" in passed:
        rev_url = (atc.get("revocation") or {}).get("revocation_check_url")
        if not rev_url:
            warnings.append("ATC-007: fetch_revocation=true but revocation_check_url is missing")
        else:
            try:
                lst = fetch_revocation_list(rev_url, options.get("revocation_timeout_ms", 5000))
                status = is_card_revoked(lst, card_id)
                revoked, revoked_reason, revoked_at = status["revoked"], status.get("reason"), status.get("revokedAt")
                if revoked:
                    errors.append(f"ATC-007: card {card_id} is revoked ({revoked_reason or 'unknown reason'} at {revoked_at})")
                    if "ATC-007" in passed:
                        passed.remove("ATC-007")
                    failed.append("ATC-007")
            except Exception as e:
                errors.append(f"ATC-007: revocation fetch failed: {e}")
                if "ATC-007" in passed:
                    passed.remove("ATC-007")
                failed.append("ATC-007")

    risk = atc.get("risk") or {}
    validity = atc.get("validity") or {}
    identity = atc.get("identity") or {}
    valid = len(errors) == 0
    trust_score = risk.get("trust_score") if isinstance(risk, dict) else None
    risk_level = risk.get("risk_level") if isinstance(risk, dict) else None
    result = {
        "valid": valid,
        "spec_version": atc.get("spec_version"),
        "controls_passed": passed, "controls_failed": failed,
        "errors": errors, "warnings": warnings,
        "card_id": card_id, "issuer_ca_id": issuer_ca_id,
        "trust_score": trust_score, "risk_level": risk_level,
        "expires_at": validity.get("expires_at"),
        "agent_id": identity.get("agent_id"), "agent_name": identity.get("agent_name"),
        "risk": {"score": trust_score, "level": risk_level} if valid else None,
        "revocation": {"revoked": bool(revoked), "reason": revoked_reason, "revoked_at": revoked_at},
        "decision_authority": "consumer",
    }
    result["machine_reason"] = errors[0] if errors else None
    result["note"] = errors[0] if errors else None
    return result


async def verify_agent_trust_card(card: dict, options=None):
    """Firma async usada por fastapi_server.py (paridad con verifyATC async del npm)."""
    return verify_agent_trust_card_sync(card, options)
