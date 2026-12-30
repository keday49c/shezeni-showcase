"""Rights/policy gate for media jobs. Fail-closed.

Extracted for this showcase from the original Shezeni codebase: only the
media rights gate is kept. A job must attest that the material is its own,
licensed, public domain, or synthetically generated; remote downloads are
disabled (local authorized files only).
"""
import re

ALLOWED_RIGHTS = {"own", "authorized_license", "public_domain", "synthetic_generated"}


class PolicyError(ValueError):
    pass


def _norm(v):
    return re.sub(r"[\s\-]+", "_", str(v or "").strip().lower())


def require_rights(p):
    if not isinstance(p, dict):
        raise PolicyError("payload must be object")
    r = _norm(p.get("rights_attestation"))
    if r not in ALLOWED_RIGHTS:
        raise PolicyError(
            f"rights_attestation={r!r} not allowed; need one of {sorted(ALLOWED_RIGHTS)}")
    if not str(p.get("attested_by") or "").strip() or not str(p.get("source_description") or "").strip():
        raise PolicyError("attested_by and source_description required")
    if p.get("source_url") or p.get("download_url"):
        raise PolicyError("remote download disabled: local authorized file only")
    p["rights_attestation"] = r
