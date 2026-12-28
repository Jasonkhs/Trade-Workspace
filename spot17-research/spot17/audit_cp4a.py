"""Standalone read-only C-P4A audit verifier (preserves TSA-anchored verify_cp4a.py untouched).

Security model note (P2-01):
- The OS-level read-only sandbox (e.g., Windows MXC with sealed/inner/custody='none') is the
  primary security boundary.
- The Python sys.addaudithook fence installed by this module is defense-in-depth: it blocks
  writes, filesystem mutations (unlink/rename/mkdir/chmod/truncate/etc.), forbidden zone tokens,
  non-allowlisted reads outside project/runtime roots, and any SQLite URI lacking strict
  scheme='file', mode='ro', and immutable='1' query parameters.
"""

from __future__ import annotations

import csv
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256, sha384, sha512
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import certifi
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID

from .backtest import BacktestConfig, run_backtest, verify_prefix_zero_diff
from .contract import (
    DEFAULT_PROJECT_ROOT,
    DISCLAIMER,
    FROZEN_SPOT_IDS,
    MODE,
    STRICT_ACCESS,
)
from .metrics import compute_pnl_attribution_and_hhi, metrics_from_result
from .outer_panel import (
    OUTER_DAYS,
    OUTER_HOURS,
    OUTER_MIDPOINT_MS,
    OUTER_PANEL_REL,
    OUTER_SLICES_REL,
    OUTER_WARMUP_DAYS,
    SUSTAINED_HALT_HOURS,
    compute_outer_panel_rows_sha256,
    compute_outer_slices_rows_sha256,
    load_stitched_outer_dataset,
)
from .panel import _sha256_file
from .protocol import CAPACITY_PCTS, DELAY_MINUTES, DROP_TOP_KS
from .run_cp4a import (
    EXPECTED_C_P4A_SHA256SUMS_FILES,
    OUTER_LEDGER_REL,
    TSA_RECEIPT_REL,
    _cash_benchmark_metrics,
    compute_probabilistic_sharpe,
    derive_cp4a_verdict,
    evaluate_cp4a_gates,
    load_signed_f02_c,
)
from .strategies import (
    BenchmarkBtcBuyAndHold,
    BenchmarkEqualWeight17,
    C05DualMomVol8DDThrottleWeekly,
)

_FORBIDDEN_AUDIT_TOKENS: tuple[str, ...] = (
    "buffer",
    "forward",
    "sealed",
    "custody",
    "okx_v5.0",
    "okx-v5-multifactor",
)
_BLOCKED_FS_MUTATION_EVENTS: frozenset[str] = frozenset(
    {
        "os.remove",
        "os.unlink",
        "os.rename",
        "os.replace",
        "os.mkdir",
        "os.makedirs",
        "os.rmdir",
        "os.chmod",
        "os.truncate",
        "os.symlink",
        "os.link",
        "shutil.rmtree",
        "shutil.move",
        "shutil.copyfile",
        "shutil.copymode",
        "shutil.copystat",
        "shutil.make_archive",
        "tempfile.mkdtemp",
    }
)
_AUDIT_FENCE_INSTALLED = False
_ALLOWED_READ_ROOTS: tuple[Path, ...] = ()

# ASN.1 OIDs for RFC 3161 & CMS SignedData
_OID_SIGNED_DATA = "1.2.840.113549.1.7.2"
_OID_TST_INFO = "1.2.840.113549.1.9.16.1.4"
_OID_MESSAGE_DIGEST = "1.2.840.113549.1.9.4"
_OID_SHA256 = "2.16.840.1.101.3.4.2.1"
_OID_SHA384 = "2.16.840.1.101.3.4.2.2"
_OID_SHA512 = "2.16.840.1.101.3.4.2.3"


def _compute_allowed_read_roots(project_root: Path) -> tuple[Path, ...]:
    candidates = [
        project_root,
        Path(sys.prefix),
        Path(sys.base_prefix),
        Path(certifi.where()).parent,
    ]
    for entry in sys.path:
        if entry:
            candidates.append(Path(entry))
    roots: list[Path] = []
    seen: set[str] = set()
    for cand in candidates:
        try:
            real = Path(os.path.realpath(cand))
        except OSError:
            continue
        key = str(real).lower()
        if key not in seen:
            seen.add(key)
            roots.append(real)
    return tuple(roots)


def validate_sqlite_readonly_uri(uri_or_path: str) -> Path:
    """Strictly require SQLite file URI with mode=ro and immutable=1."""
    parsed = urlparse(uri_or_path)
    if parsed.scheme != "file":
        raise PermissionError(
            f"cp4a audit fence requires SQLite file:// URI, got: {uri_or_path}"
        )
    qs = parse_qs(parsed.query, strict_parsing=True)
    if qs.get("mode") != ["ro"] or qs.get("immutable") != ["1"]:
        raise PermissionError(
            f"cp4a audit fence requires mode=ro&immutable=1, got query: {parsed.query}"
        )
    raw_path = unquote(parsed.path)
    if len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":":
        raw_path = raw_path[1:]
    return Path(os.path.realpath(raw_path))


def _assert_path_allowed_for_read(
    raw_path: str, allowed_roots: tuple[Path, ...]
) -> None:
    norm = raw_path.replace("\\", "/").lower()
    for tok in _FORBIDDEN_AUDIT_TOKENS:
        if tok in norm:
            raise PermissionError(
                f"cp4a audit fence blocked forbidden token '{tok}': {raw_path}"
            )
    real = Path(os.path.realpath(raw_path))
    real_norm = str(real).replace("\\", "/").lower()
    for tok in _FORBIDDEN_AUDIT_TOKENS:
        if tok in real_norm:
            raise PermissionError(
                f"cp4a audit fence blocked resolved forbidden token '{tok}': {real}"
            )
    if allowed_roots:
        for root in allowed_roots:
            try:
                real.relative_to(root)
                return
            except ValueError:
                continue
        raise PermissionError(
            f"cp4a audit fence blocked read outside allowlisted roots: {real}"
        )


def _check_audit_event(
    event: str, args: tuple[Any, ...], allowed_roots: tuple[Path, ...]
) -> None:
    if event in _BLOCKED_FS_MUTATION_EVENTS:
        raise PermissionError(f"cp4a audit fence blocked mutation event '{event}'")
    if event == "open":
        path, mode, flags = args
        if isinstance(path, (str, bytes, os.PathLike)):
            raw = os.fsdecode(path)
            if (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
                isinstance(flags, int)
                and bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))
            ):
                raise PermissionError(f"cp4a audit fence blocked write: {raw}")
            _assert_path_allowed_for_read(raw, allowed_roots)
    elif event == "sqlite3.connect":
        db = args[0]
        if not isinstance(db, (str, bytes, os.PathLike)):
            raise PermissionError("cp4a audit fence blocked non-path sqlite3.connect")
        raw = os.fsdecode(db)
        resolved = validate_sqlite_readonly_uri(raw)
        _assert_path_allowed_for_read(str(resolved), allowed_roots)


def _install_cp4a_readonly_audit_fence(project_root: Path) -> None:
    """Install defense-in-depth read-only Python audit hook without mutating C-P0 fence."""
    global _AUDIT_FENCE_INSTALLED, _ALLOWED_READ_ROOTS
    _ALLOWED_READ_ROOTS = _compute_allowed_read_roots(project_root)
    if _AUDIT_FENCE_INSTALLED:
        return

    def _hook(event: str, args: tuple[Any, ...]) -> None:
        _check_audit_event(event, args, _ALLOWED_READ_ROOTS)

    sys.addaudithook(_hook)
    _AUDIT_FENCE_INSTALLED = True


def _resolve_within_root(project_root: Path, rel: str) -> Path:
    root_real = Path(os.path.realpath(project_root))
    target_real = Path(os.path.realpath(project_root / rel))
    try:
        target_real.relative_to(root_real)
    except ValueError as exc:
        raise ValueError(f"path escapes project_root: {rel}") from exc
    return target_real


# --- Minimal strict ASN.1 DER parser + offline RFC 3161 CMS/chain verifier (P2-02) ---


def _read_der_tlv(data: bytes, offset: int = 0) -> tuple[int, bytes, int, bytes]:
    if offset >= len(data):
        raise ValueError("unexpected EOF while reading DER tag")
    tag = data[offset]
    pos = offset + 1
    if pos >= len(data):
        raise ValueError("unexpected EOF while reading DER length")
    first_len = data[pos]
    pos += 1
    if first_len < 0x80:
        length = first_len
    elif first_len == 0x80:
        raise ValueError("indefinite-length BER encoding is not valid DER")
    else:
        n_octets = first_len & 0x7F
        if pos + n_octets > len(data):
            raise ValueError("truncated DER multi-byte length")
        length = int.from_bytes(data[pos : pos + n_octets], "big")
        pos += n_octets
    end = pos + length
    if end > len(data):
        raise ValueError("truncated DER value")
    return tag, data[pos:end], end, data[offset:end]


def _parse_der_children(value: bytes) -> list[tuple[int, bytes, bytes]]:
    out: list[tuple[int, bytes, bytes]] = []
    pos = 0
    while pos < len(value):
        tag, val, pos, raw = _read_der_tlv(value, pos)
        out.append((tag, val, raw))
    return out


def _decode_oid(val: bytes) -> str:
    if not val:
        raise ValueError("empty DER OID")
    first = val[0]
    parts = [first // 40, first % 40]
    acc = 0
    for b in val[1:]:
        acc = (acc << 7) | (b & 0x7F)
        if not (b & 0x80):
            parts.append(acc)
            acc = 0
    if val[-1] & 0x80:
        raise ValueError("truncated DER OID base-128 integer")
    return ".".join(str(p) for p in parts)


def _decode_generalized_time(val: bytes) -> datetime:
    s = val.decode("ascii")
    if not s.endswith("Z"):
        raise ValueError(f"RFC 3161 genTime must be UTC ('Z'): {s}")
    core = s[:-1].split(".", 1)[0]
    return datetime.strptime(core, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)


def _hash_spec_for_oid(oid: str) -> tuple[Any, Any]:
    if oid == _OID_SHA256:
        return sha256, hashes.SHA256()
    if oid == _OID_SHA384:
        return sha384, hashes.SHA384()
    if oid == _OID_SHA512:
        return sha512, hashes.SHA512()
    raise ValueError(f"unsupported RFC 3161 / CMS digest OID: {oid}")


def _load_trusted_roots_by_subject() -> dict[bytes, list[x509.Certificate]]:
    pem_bytes = Path(certifi.where()).read_bytes()
    roots = x509.load_pem_x509_certificates(pem_bytes)
    by_subj: dict[bytes, list[x509.Certificate]] = {}
    for cert in roots:
        key = cert.subject.public_bytes()
        by_subj.setdefault(key, []).append(cert)
    return by_subj


def verify_rfc3161_tsa_offline(
    tsa_bytes: bytes,
    expected_protocol_sha256_hex: str,
) -> dict[str, Any]:
    """Perform full offline ASN.1 DER, CMS RSA signature, EKU, and root-chain TSA verification."""
    tag, resp_val, end, _ = _read_der_tlv(tsa_bytes, 0)
    if tag != 0x30 or end != len(tsa_bytes):
        raise ValueError("invalid outer DER SEQUENCE for TimeStampResp")
    resp_children = _parse_der_children(resp_val)
    if len(resp_children) < 2:
        raise ValueError("TimeStampResp missing status or timeStampToken")

    # 1. PKIStatusInfo
    st_tag, st_val, _ = resp_children[0]
    if st_tag != 0x30:
        raise ValueError("invalid PKIStatusInfo tag")
    st_children = _parse_der_children(st_val)
    if not st_children or st_children[0][0] != 0x02:
        raise ValueError("PKIStatusInfo missing status INTEGER")
    pki_status = int.from_bytes(st_children[0][1], "big", signed=True)
    if pki_status != 0:
        raise ValueError(f"RFC 3161 PKIStatus not granted (0): {pki_status}")

    # 2. ContentInfo -> SignedData
    ci_tag, ci_val, _ = resp_children[1]
    if ci_tag != 0x30:
        raise ValueError("invalid ContentInfo tag")
    ci_children = _parse_der_children(ci_val)
    if (
        len(ci_children) < 2
        or ci_children[0][0] != 0x06
        or _decode_oid(ci_children[0][1]) != _OID_SIGNED_DATA
        or ci_children[1][0] != 0xA0
    ):
        raise ValueError("timeStampToken is not CMS SignedData")

    sd_children_outer = _parse_der_children(ci_children[1][1])
    if len(sd_children_outer) != 1 or sd_children_outer[0][0] != 0x30:
        raise ValueError("invalid SignedData SEQUENCE")
    sd_fields = _parse_der_children(sd_children_outer[0][1])
    if len(sd_fields) < 4:
        raise ValueError("SignedData missing required fields")

    # encapContentInfo is field index 2
    eci_tag, eci_val, _ = sd_fields[2]
    if eci_tag != 0x30:
        raise ValueError("invalid EncapsulatedContentInfo tag")
    eci_fields = _parse_der_children(eci_val)
    if (
        len(eci_fields) < 2
        or eci_fields[0][0] != 0x06
        or _decode_oid(eci_fields[0][1]) != _OID_TST_INFO
        or eci_fields[1][0] != 0xA0
    ):
        raise ValueError("EncapsulatedContentInfo is not id-ct-TSTInfo")
    econtent_wrapped = _parse_der_children(eci_fields[1][1])
    if len(econtent_wrapped) != 1 or econtent_wrapped[0][0] != 0x04:
        raise ValueError("eContent is not OCTET STRING")
    tst_info_der = econtent_wrapped[0][1]

    # 3. Parse TSTInfo -> MessageImprint + genTime
    tst_tag, tst_val, tst_end, _ = _read_der_tlv(tst_info_der, 0)
    if tst_tag != 0x30 or tst_end != len(tst_info_der):
        raise ValueError("invalid TSTInfo DER SEQUENCE")
    tst_fields = _parse_der_children(tst_val)
    if len(tst_fields) < 5:
        raise ValueError("TSTInfo missing required fields")
    mi_tag, mi_val, _ = tst_fields[2]
    if mi_tag != 0x30:
        raise ValueError("invalid MessageImprint tag")
    mi_fields = _parse_der_children(mi_val)
    if len(mi_fields) != 2 or mi_fields[0][0] != 0x30 or mi_fields[1][0] != 0x04:
        raise ValueError("malformed MessageImprint")
    alg_fields = _parse_der_children(mi_fields[0][1])
    if not alg_fields or alg_fields[0][0] != 0x06:
        raise ValueError("malformed MessageImprint hashAlgorithm")
    imprint_oid = _decode_oid(alg_fields[0][1])
    if imprint_oid != _OID_SHA256:
        raise ValueError(f"MessageImprint algorithm must be SHA-256, got {imprint_oid}")
    imprint_digest = mi_fields[1][1]
    expected_digest = bytes.fromhex(expected_protocol_sha256_hex)
    if imprint_digest != expected_digest:
        raise ValueError("TSTInfo MessageImprint does not match F02-C.json SHA-256")
    if tst_fields[4][0] != 0x18:
        raise ValueError("TSTInfo genTime is not GeneralizedTime")
    gen_time = _decode_generalized_time(tst_fields[4][1])

    # 4. Extract embedded X.509 certificates ([0] IMPLICIT) and SignerInfos (last SET)
    embedded_certs: list[x509.Certificate] = []
    signer_infos_val: bytes | None = None
    for ftag, fval, _ in sd_fields[3:]:
        if ftag == 0xA0:
            for ctag, _, craw in _parse_der_children(fval):
                if ctag == 0x30:
                    embedded_certs.append(x509.load_der_x509_certificate(craw))
        elif ftag == 0x31:
            signer_infos_val = fval
    if not embedded_certs or signer_infos_val is None:
        raise ValueError("SignedData missing embedded certificates or SignerInfos")

    si_list = _parse_der_children(signer_infos_val)
    if not si_list or si_list[0][0] != 0x30:
        raise ValueError("SignedData missing SignerInfo")
    si_fields = _parse_der_children(si_list[0][1])
    if len(si_fields) < 5:
        raise ValueError("malformed SignerInfo")

    # SignerInfo: version(0), sid(1), digestAlgorithm(2), [0] signedAttrs(3), sigAlg(4), sig(5)
    sid_tag, sid_val, _ = si_fields[1]
    dig_alg_fields = _parse_der_children(si_fields[2][1])
    cms_dig_oid = _decode_oid(dig_alg_fields[0][1])
    py_hash_fn, crypto_hash = _hash_spec_for_oid(cms_dig_oid)

    idx = 3
    signed_attrs_raw: bytes | None = None
    signed_attrs_val: bytes | None = None
    if si_fields[idx][0] == 0xA0:
        signed_attrs_val = si_fields[idx][1]
        signed_attrs_raw = si_fields[idx][2]
        idx += 1
    if signed_attrs_raw is None or signed_attrs_val is None:
        raise ValueError("SignerInfo missing signedAttrs")
    # sig_alg = si_fields[idx], signature = si_fields[idx + 1]
    if idx + 1 >= len(si_fields) or si_fields[idx + 1][0] != 0x04:
        raise ValueError("SignerInfo missing signature OCTET STRING")
    signature_bytes = si_fields[idx + 1][1]

    # Check CMS messageDigest attribute matches hash(tst_info_der)
    found_md: bytes | None = None
    for atag, aval, _ in _parse_der_children(signed_attrs_val):
        if atag != 0x30:
            continue
        af = _parse_der_children(aval)
        if (
            len(af) >= 2
            and af[0][0] == 0x06
            and _decode_oid(af[0][1]) == _OID_MESSAGE_DIGEST
        ):
            vals = _parse_der_children(af[1][1])
            if vals and vals[0][0] == 0x04:
                found_md = vals[0][1]
    expected_md = py_hash_fn(tst_info_der).digest()
    if found_md != expected_md:
        raise ValueError("CMS signedAttrs messageDigest mismatch against TSTInfo")

    # Locate signer cert by IssuerAndSerialNumber (0x30) or SubjectKeyIdentifier (0x80)
    signer_cert: x509.Certificate | None = None
    if sid_tag == 0x30:
        ias = _parse_der_children(sid_val)
        if len(ias) == 2 and ias[1][0] == 0x02:
            target_serial = int.from_bytes(ias[1][1], "big", signed=False)
            for cert in embedded_certs:
                if cert.serial_number == target_serial:
                    signer_cert = cert
                    break
    if signer_cert is None:
        for cert in embedded_certs:
            try:
                eku = cert.extensions.get_extension_for_class(
                    x509.ExtendedKeyUsage
                ).value
                if ExtendedKeyUsageOID.TIME_STAMPING in eku:
                    signer_cert = cert
                    break
            except x509.ExtensionNotFound:
                continue
    if signer_cert is None:
        raise ValueError("could not locate TSA signer certificate in SignedData")

    # Verify EKU id-kp-timeStamping and validity window at genTime
    eku_ext = signer_cert.extensions.get_extension_for_class(
        x509.ExtendedKeyUsage
    ).value
    if ExtendedKeyUsageOID.TIME_STAMPING not in eku_ext:
        raise ValueError("TSA signer certificate missing id-kp-timeStamping EKU")
    if not (
        signer_cert.not_valid_before_utc <= gen_time <= signer_cert.not_valid_after_utc
    ):
        raise ValueError("TSA signer certificate not valid at genTime")

    # Verify RSA PKCS#1 v1.5 signature over DER SET OF signedAttrs (replace outer 0xA0 -> 0x31)
    der_signed_attrs_set = b"\x31" + signed_attrs_raw[1:]
    pub = signer_cert.public_key()
    if not isinstance(pub, rsa.RSAPublicKey):
        raise ValueError(f"unsupported TSA public key type: {type(pub).__name__}")
    pub.verify(signature_bytes, der_signed_attrs_set, padding.PKCS1v15(), crypto_hash)

    # Verify offline certificate chain to a trusted root in certifi
    trusted_by_subj = _load_trusted_roots_by_subject()
    embedded_by_subj: dict[bytes, list[x509.Certificate]] = {}
    for cert in embedded_certs:
        embedded_by_subj.setdefault(cert.subject.public_bytes(), []).append(cert)

    chain_subjects = [signer_cert.subject.rfc4514_string()]
    current = signer_cert
    trusted_root_subject: str | None = None
    for _ in range(8):
        issuer_key = current.issuer.public_bytes()
        # Check trusted roots first
        matched_root = None
        for root_cert in trusted_by_subj.get(issuer_key, []):
            try:
                current.verify_directly_issued_by(root_cert)
                if (
                    root_cert.not_valid_before_utc
                    <= gen_time
                    <= root_cert.not_valid_after_utc
                ):
                    matched_root = root_cert
                    break
            except Exception:
                continue
        if matched_root is not None:
            trusted_root_subject = matched_root.subject.rfc4514_string()
            chain_subjects.append(trusted_root_subject)
            break

        # Otherwise step to an embedded intermediate CA
        matched_inter = None
        for inter_cert in embedded_by_subj.get(issuer_key, []):
            if inter_cert.fingerprint(hashes.SHA256()) == current.fingerprint(
                hashes.SHA256()
            ):
                continue
            try:
                current.verify_directly_issued_by(inter_cert)
                if (
                    inter_cert.not_valid_before_utc
                    <= gen_time
                    <= inter_cert.not_valid_after_utc
                ):
                    matched_inter = inter_cert
                    break
            except Exception:
                continue
        if matched_inter is None:
            raise ValueError(
                f"could not chain TSA certificate {current.subject.rfc4514_string()} to trusted root"
            )
        chain_subjects.append(matched_inter.subject.rfc4514_string())
        current = matched_inter

    if trusted_root_subject is None:
        raise ValueError(
            "TSA certificate chain exceeded depth without reaching trusted root"
        )

    return {
        "pki_status": pki_status,
        "gen_time_utc": gen_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "imprint_sha256": imprint_digest.hex(),
        "cms_digest_oid": cms_dig_oid,
        "signer_subject": signer_cert.subject.rfc4514_string(),
        "trusted_root_subject": trusted_root_subject,
        "chain_length": len(chain_subjects),
        "offline_signature_and_chain_verified": True,
    }


def derive_sustained_halts_from_panel(
    conn: sqlite3.Connection,
) -> tuple[list[str], list[str]]:
    """Independently derive sustained (>=168h) and unresumed-at-end halts from archived panel."""
    sustained: list[str] = []
    unresumed: list[str] = []
    for inst_id in FROZEN_SPOT_IDS:
        rows = conn.execute(
            "SELECT status, all_zero_vol FROM hourly_panel "
            "WHERE inst_id = ? ORDER BY hour_ts",
            (inst_id,),
        ).fetchall()
        if len(rows) != OUTER_HOURS:
            raise ValueError(
                f"unexpected outer panel hour count for {inst_id}: {len(rows)} != {OUTER_HOURS}"
            )
        max_run = 0
        curr_run = 0
        for st, azv in rows:
            if st != "complete" or int(azv) == 1:
                curr_run += 1
                if curr_run > max_run:
                    max_run = curr_run
            else:
                curr_run = 0
        if max_run >= SUSTAINED_HALT_HOURS:
            sustained.append(inst_id)
        if curr_run >= SUSTAINED_HALT_HOURS:
            unresumed.append(inst_id)
    return sustained, unresumed


def validate_outer_daily_returns_csv(
    csv_path: Path,
    *,
    c05_1x: list[float],
    c05_2x: list[float],
    bm_ew17: list[float],
    bm_btc: list[float],
    cash4_daily_const: float,
) -> None:
    """Validate 397 contiguous UTC dates, finiteness, 3-day cold start, and all 6 CSV columns."""
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    if len(rows) != OUTER_DAYS:
        raise ValueError(f"outer CSV length mismatch: {len(rows)} != {OUTER_DAYS}")

    expected_start = date(2025, 11, 21)
    for idx, row in enumerate(rows):
        expected_day = (expected_start + timedelta(days=idx)).isoformat()
        if row["day_utc"] != expected_day:
            raise ValueError(
                f"outer CSV date continuity error at row {idx}: {row['day_utc']} != {expected_day}"
            )
        vals = {
            col: float(row[col])
            for col in (
                "C05_1x",
                "C05_2x",
                "BM_EW17_1x",
                "BM_BTC_BH_1x",
                "USDT_CASH_0PCT",
                "USDT_CASH_4PCT",
            )
        }
        for col, val in vals.items():
            if not math.isfinite(val):
                raise ValueError(f"non-finite CSV value at row {idx} col {col}: {val}")
        if idx in (0, 1, 2) and (vals["C05_1x"] != 0.0 or vals["C05_2x"] != 0.0):
            raise ValueError(
                f"Friday cold-start non-zero return at row {idx}: {vals['C05_1x']}, {vals['C05_2x']}"
            )
        if abs(vals["C05_1x"] - c05_1x[idx]) > 1e-9:
            raise ValueError(f"outer CSV C05_1x mismatch at row {idx}")
        if abs(vals["C05_2x"] - c05_2x[idx]) > 1e-9:
            raise ValueError(f"outer CSV C05_2x mismatch at row {idx}")
        if abs(vals["BM_EW17_1x"] - bm_ew17[idx]) > 1e-9:
            raise ValueError(f"outer CSV BM_EW17_1x mismatch at row {idx}")
        if abs(vals["BM_BTC_BH_1x"] - bm_btc[idx]) > 1e-9:
            raise ValueError(f"outer CSV BM_BTC_BH_1x mismatch at row {idx}")
        if vals["USDT_CASH_0PCT"] != 0.0:
            raise ValueError(f"outer CSV USDT_CASH_0PCT mismatch at row {idx}")
        if abs(vals["USDT_CASH_4PCT"] - cash4_daily_const) > 1e-9:
            raise ValueError(f"outer CSV USDT_CASH_4PCT mismatch at row {idx}")


def audit_c_p4a(*, project_root: Path = DEFAULT_PROJECT_ROOT) -> dict[str, Any]:
    """Independently verify all C-P4A hashes, offline TSA chain, ledger, full matrices, and CSV."""
    _install_cp4a_readonly_audit_fence(project_root)

    proto_doc, proto_sha = load_signed_f02_c(project_root)

    sums_path = project_root / "evidence" / "c_p4a" / "SHA256SUMS.txt"
    if not sums_path.is_file():
        raise FileNotFoundError(f"missing C-P4A SHA256SUMS.txt: {sums_path}")
    seen: dict[str, str] = {}
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, rel = line.split("  ", 1)
        if rel in seen:
            raise ValueError(f"duplicate SHA256SUMS entry: {rel}")
        target = _resolve_within_root(project_root, rel)
        actual = _sha256_file(target)
        if actual != digest:
            raise ValueError(f"SHA256 mismatch for {rel}: {actual} != {digest}")
        seen[rel] = digest
    if set(seen) != EXPECTED_C_P4A_SHA256SUMS_FILES:
        raise ValueError(f"C-P4A SHA256SUMS file set mismatch: {sorted(seen)}")

    # Full offline RFC 3161 ASN.1 + CMS RSA signature + trusted root chain verification (P2-02)
    tsa_path = project_root / TSA_RECEIPT_REL
    tsa_bytes = tsa_path.read_bytes()
    tsa_audit = verify_rfc3161_tsa_offline(tsa_bytes, proto_sha)
    tsa_sha = _sha256_file(tsa_path)

    # Outer SQLite panels + independent sustained-halt derivation (P2-03)
    pconn = sqlite3.connect(
        (project_root / OUTER_PANEL_REL).resolve().as_uri() + "?mode=ro&immutable=1",
        uri=True,
    )
    try:
        if pconn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("outer panel sqlite integrity_check failed")
        pmeta = dict(pconn.execute("SELECT key, value FROM panel_meta").fetchall())
        p_count, p_rows_sha = compute_outer_panel_rows_sha256(pconn)
        if p_count != int(pmeta["row_count"]) or p_rows_sha != pmeta["rows_sha256"]:
            raise ValueError("outer panel meta mismatch against recomputed rows")
        derived_sustained, derived_unresumed = derive_sustained_halts_from_panel(pconn)
    finally:
        pconn.close()

    sconn = sqlite3.connect(
        (project_root / OUTER_SLICES_REL).resolve().as_uri() + "?mode=ro&immutable=1",
        uri=True,
    )
    try:
        if sconn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("outer slices sqlite integrity_check failed")
        smeta = dict(sconn.execute("SELECT key, value FROM slice_meta").fetchall())
        s_count, s_rows_sha = compute_outer_slices_rows_sha256(sconn)
        if s_count != int(smeta["row_count"]) or s_rows_sha != smeta["rows_sha256"]:
            raise ValueError("outer slices meta mismatch against recomputed rows")
    finally:
        sconn.close()

    report = json.loads(
        (project_root / "evidence" / "c_p4a" / "c_p4a_report.json").read_text(
            encoding="utf-8"
        )
    )
    if (
        report["disclaimer"] != DISCLAIMER
        or report["mode"] != MODE
        or report["strict_access"] != STRICT_ACCESS
    ):
        raise ValueError("report disclaimer/mode/strict_access mismatch")
    if (
        report["protocol_sha256"] != proto_sha
        or report["tsa_receipt_sha256"] != tsa_sha
    ):
        raise ValueError("report protocol or TSA sha256 mismatch")
    if report["M_C_outer"] != 1 or report["M_C_outer_budget_max"] != 1:
        raise ValueError("report M_C_outer mismatch")
    if (
        report["halt_diagnostics"]["sustained_halt_symbols"] != derived_sustained
        or report["halt_diagnostics"]["unresumed_at_end_symbols"] != derived_unresumed
    ):
        raise ValueError("report halt_diagnostics mismatch against panel derivation")

    # Full cross-check between outer_trials.jsonl and report (P2-03)
    ledger_lines = [
        line
        for line in (project_root / OUTER_LEDGER_REL)
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    if len(ledger_lines) != 1:
        raise ValueError(
            f"outer_trials.jsonl must have 1 line, got {len(ledger_lines)}"
        )
    lentry = json.loads(ledger_lines[0])
    rep_c = report["candidate"]
    if (
        lentry["outer_trial_id"] != 1
        or lentry["M_C_outer_after"] != 1
        or lentry["M_C_inner_frozen"] != report["M_C_inner_frozen"]
        or lentry["candidate_id"] != rep_c["candidate_id"]
        or lentry["name"] != rep_c["name"]
        or lentry["mode"] != MODE
        or lentry["strict_access"] != STRICT_ACCESS
        or lentry["disclaimer"] != DISCLAIMER
        or lentry["protocol_sha256"] != proto_sha
        or lentry["tsa_receipt_sha256"] != tsa_sha
        or lentry["outer_panel_rows_sha256"] != p_rows_sha
        or lentry["outer_slices_rows_sha256"] != s_rows_sha
        or lentry["overall_verdict"] != report["overall_verdict"]
        or lentry["winner_candidate_id"] != report["winner_candidate_id"]
        or lentry["failed_gates"] != rep_c["gate_verdict"]["failed_gates"]
        or lentry["net_ann_1x_pct"]
        != rep_c["cost_tiers"]["1x"]["net_annualized_return_pct"]
        or lentry["net_ann_2x_pct"]
        != rep_c["cost_tiers"]["2x"]["net_annualized_return_pct"]
        or lentry["max_dd_1x_pct"]
        != rep_c["cost_tiers"]["1x"]["max_drawdown_hourly_pct"]
        or lentry["max_dd_2x_pct"]
        != rep_c["cost_tiers"]["2x"]["max_drawdown_hourly_pct"]
        or lentry["drop_top1_1x_pct"]
        != rep_c["survivor_stress"]["drop_top_1"]["1x"]["net_annualized_return_pct"]
        or lentry["drop_top1_2x_pct"]
        != rep_c["survivor_stress"]["drop_top_1"]["2x"]["net_annualized_return_pct"]
    ):
        raise ValueError("outer_trials.jsonl cross-check mismatch against report")

    dataset = load_stitched_outer_dataset(
        project_root=project_root, warmup_days=OUTER_WARMUP_DAYS
    )
    strategy = C05DualMomVol8DDThrottleWeekly()

    r1 = run_backtest(
        dataset,
        strategy,
        BacktestConfig(
            cost_one_way_bps=10,
            warmup_days=OUTER_WARMUP_DAYS,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        ),
    )
    r2 = run_backtest(
        dataset,
        strategy,
        BacktestConfig(
            cost_one_way_bps=20,
            warmup_days=OUTER_WARMUP_DAYS,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        ),
    )
    r3 = run_backtest(
        dataset,
        strategy,
        BacktestConfig(
            cost_one_way_bps=30,
            warmup_days=OUTER_WARMUP_DAYS,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        ),
    )
    m1, m2, m3 = (
        metrics_from_result(r1),
        metrics_from_result(r2),
        metrics_from_result(r3),
    )
    if (
        m1 != rep_c["cost_tiers"]["1x"]
        or m2 != rep_c["cost_tiers"]["2x"]
        or m3 != rep_c["cost_tiers"]["3x"]
    ):
        raise ValueError("C05 outer 1x/2x/3x full metrics dictionary mismatch")

    p1 = verify_prefix_zero_diff(
        dataset,
        strategy,
        BacktestConfig(
            cost_one_way_bps=10,
            warmup_days=OUTER_WARMUP_DAYS,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        ),
        OUTER_MIDPOINT_MS,
        r1,
    )
    p2 = verify_prefix_zero_diff(
        dataset,
        strategy,
        BacktestConfig(
            cost_one_way_bps=20,
            warmup_days=OUTER_WARMUP_DAYS,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        ),
        OUTER_MIDPOINT_MS,
        r2,
    )
    if (
        not p1["passed"]
        or not p2["passed"]
        or p1 != rep_c["prefix_zero_diff_1x"]
        or p2 != rep_c["prefix_zero_diff_2x"]
    ):
        raise ValueError("outer prefix zero-diff mismatch")

    attr = compute_pnl_attribution_and_hhi(r1.symbol_pnl_dec)
    if attr != rep_c["attribution_and_hhi"]:
        raise ValueError("outer attribution_and_hhi mismatch")

    for k in DROP_TOP_KS:
        excl = frozenset(attr[f"top{k}_symbols"])
        dk1 = metrics_from_result(
            run_backtest(
                dataset,
                strategy,
                BacktestConfig(
                    cost_one_way_bps=10,
                    excluded_symbols=excl,
                    warmup_days=OUTER_WARMUP_DAYS,
                    run_float_shadow=False,
                    execution_causality_mode="strict_ex_ante",
                    rebalance_weekday_utc=0,
                ),
            )
        )
        dk2 = metrics_from_result(
            run_backtest(
                dataset,
                strategy,
                BacktestConfig(
                    cost_one_way_bps=20,
                    excluded_symbols=excl,
                    warmup_days=OUTER_WARMUP_DAYS,
                    run_float_shadow=False,
                    execution_causality_mode="strict_ex_ante",
                    rebalance_weekday_utc=0,
                ),
            )
        )
        rep_dk = rep_c["survivor_stress"][f"drop_top_{k}"]
        if sorted(excl) != rep_dk["excluded_symbols"]:
            raise ValueError(f"outer drop_top_{k} excluded_symbols mismatch")
        if dk1 != rep_dk["1x"] or dk2 != rep_dk["2x"]:
            raise ValueError(f"outer drop_top_{k} full metrics dictionary mismatch")

    # Independently recompute delay (0/1/5/60m 1x & 2x), capacity (1%/0.25%), anomaly (P2-03)
    if rep_c["delay_stress_1x"]["0m"] != m1 or rep_c["delay_stress_2x"]["0m"] != m2:
        raise ValueError("outer delay_stress 0m mismatch")
    for dmin in DELAY_MINUTES:
        if dmin == 0:
            continue
        dm1 = metrics_from_result(
            run_backtest(
                dataset,
                strategy,
                BacktestConfig(
                    cost_one_way_bps=10,
                    delay_minutes=dmin,
                    warmup_days=OUTER_WARMUP_DAYS,
                    run_float_shadow=False,
                    execution_causality_mode="strict_ex_ante",
                    rebalance_weekday_utc=0,
                ),
            )
        )
        dm2 = metrics_from_result(
            run_backtest(
                dataset,
                strategy,
                BacktestConfig(
                    cost_one_way_bps=20,
                    delay_minutes=dmin,
                    warmup_days=OUTER_WARMUP_DAYS,
                    run_float_shadow=False,
                    execution_causality_mode="strict_ex_ante",
                    rebalance_weekday_utc=0,
                ),
            )
        )
        if dm1 != rep_c["delay_stress_1x"][f"{dmin}m"]:
            raise ValueError(f"outer delay_stress_1x {dmin}m mismatch")
        if dm2 != rep_c["delay_stress_2x"][f"{dmin}m"]:
            raise ValueError(f"outer delay_stress_2x {dmin}m mismatch")

    for cpct in CAPACITY_PCTS:
        rcap = run_backtest(
            dataset,
            strategy,
            BacktestConfig(
                cost_one_way_bps=10,
                delay_minutes=0,
                capacity_pct=cpct,
                warmup_days=OUTER_WARMUP_DAYS,
                run_float_shadow=False,
                execution_causality_mode="strict_ex_ante",
                rebalance_weekday_utc=0,
            ),
        )
        mcap = metrics_from_result(rcap)
        mcap["capacity_clipped_trades"] = rcap.capacity_clipped_trades
        if mcap != rep_c["capacity_stress_1x"][f"{cpct}pct"]:
            raise ValueError(f"outer capacity_stress_1x {cpct}pct mismatch")

    ranom = run_backtest(
        dataset,
        strategy,
        BacktestConfig(
            cost_one_way_bps=10,
            skip_anomaly_hours=True,
            warmup_days=OUTER_WARMUP_DAYS,
            run_float_shadow=False,
            execution_causality_mode="strict_ex_ante",
            rebalance_weekday_utc=0,
        ),
    )
    manom = metrics_from_result(ranom)
    manom["anomaly_skipped_trades"] = ranom.anomaly_skipped_trades
    if manom != rep_c["anomaly_sensitivity_1x"]:
        raise ValueError("outer anomaly_sensitivity_1x mismatch")

    # Verify all 4 benchmarks (EW17, BTC, CASH 0%, CASH 4%)
    bm_ew17_res = run_backtest(
        dataset,
        BenchmarkEqualWeight17(),
        BacktestConfig(
            cost_one_way_bps=10,
            warmup_days=OUTER_WARMUP_DAYS,
            execution_causality_mode="strict_ex_ante",
        ),
    )
    bm_btc_res = run_backtest(
        dataset,
        BenchmarkBtcBuyAndHold(),
        BacktestConfig(
            cost_one_way_bps=10,
            warmup_days=OUTER_WARMUP_DAYS,
            execution_causality_mode="strict_ex_ante",
        ),
    )
    bm_ew17 = metrics_from_result(bm_ew17_res)
    bm_btc = metrics_from_result(bm_btc_res)
    bm_cash0 = _cash_benchmark_metrics(0.0, OUTER_DAYS)
    bm_cash4 = _cash_benchmark_metrics(0.04, OUTER_DAYS)
    if (
        bm_ew17 != report["benchmarks"]["INVESTABLE_17SPOT_EQUAL_WEIGHT"]
        or bm_btc != report["benchmarks"]["BTC_SPOT_BUY_AND_HOLD"]
        or bm_cash0 != report["benchmarks"]["USDT_CASH_0PCT"]
        or bm_cash4 != report["benchmarks"]["USDT_CASH_4PCT"]
    ):
        raise ValueError("outer benchmark metrics mismatch")

    for key, rets, hurdle in (
        ("1x_vs_0pct", r1.daily_returns, 0.0),
        ("2x_vs_0pct", r2.daily_returns, 0.0),
        ("1x_vs_4pct", r1.daily_returns, 0.04),
        ("2x_vs_4pct", r2.daily_returns, 0.04),
    ):
        if (
            compute_probabilistic_sharpe(rets, annual_hurdle_rate=hurdle)
            != rep_c["psr"][key]
        ):
            raise ValueError(f"outer PSR mismatch for {key}")

    gv = evaluate_cp4a_gates(
        metrics_1x=m1,
        metrics_2x=m2,
        cash4_total_return_pct=bm_cash4["total_return_pct"],
        drop_top1_1x=rep_c["survivor_stress"]["drop_top_1"]["1x"],
        drop_top1_2x=rep_c["survivor_stress"]["drop_top_1"]["2x"],
        prefix_1x=p1,
        prefix_2x=p2,
        unresumed_halt_veto_triggered=bool(derived_unresumed),
        unresumed_halt_conservative_passed=(not derived_unresumed),
    )
    derived_verdict, derived_winner = derive_cp4a_verdict(gv)
    if (
        gv != rep_c["gate_verdict"]
        or report["overall_verdict"] != derived_verdict
        or report["winner_candidate_id"] != derived_winner
    ):
        raise ValueError("outer gate_verdict or derived overall_verdict mismatch")

    validate_outer_daily_returns_csv(
        project_root / "evidence" / "c_p4a" / "c_p4a_daily_returns.csv",
        c05_1x=r1.daily_returns,
        c05_2x=r2.daily_returns,
        bm_ew17=bm_ew17_res.daily_returns,
        bm_btc=bm_btc_res.daily_returns,
        cash4_daily_const=bm_cash4["daily_return_const"],
    )

    return {
        "status": "VERIFIED_C_P4A",
        "zone": "outer",
        "execution_causality_mode": "strict_ex_ante",
        "protocol_sha256": proto_sha,
        "tsa_receipt_sha256": tsa_sha,
        "tsa_offline_verification": tsa_audit,
        "c_p4a_sha256sums_sha256": _sha256_file(sums_path),
        "outer_panel_rows_sha256": p_rows_sha,
        "outer_slices_rows_sha256": s_rows_sha,
        "M_C_outer": 1,
        "overall_verdict": derived_verdict,
        "winner_candidate_id": derived_winner,
        "frozen_strategies_sha256": proto_doc["frozen_inner_winner_binding"][
            "strategies_py_sha256"
        ],
    }


def main() -> None:
    print(json.dumps(audit_c_p4a(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
