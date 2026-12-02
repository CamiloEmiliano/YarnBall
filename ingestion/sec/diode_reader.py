"""Zone B offline SEC diode reader, SHA-256 verifier, and 50k context windower (ADR-00053 Stage 5a-sec-2).

Consumes lossless, SHA-256-manifested staging drops emitted by standalone `collectors.sec`
across the read-only one-way data diode (`staging_drop/sec/`) with ZERO outbound HTTP:
1. Cryptographically verifies `StagingManifest` (`manifest.v1`) and every referenced artifact.
2. Resolves both inline (`<= 100 KiB`) and sidecar (`> 100 KiB`) `SecExhibitRecord` payloads
   under strict path-confinement and SHA-256 verification.
3. Applies YarnBall's Zone B `DEFAULT_MAX_FILING_CHARS` (`50_000`) context windowing strictly
   inside the air-gapped core, preserving an explicit truncation audit trail.
4. Loads staged `company_tickers.json` and XBRL `companyfacts/CIK{cik}.json` strictly offline.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from collectors.contracts.base import sha256_bytes
from collectors.contracts.sec import (
    SEC_SCHEMA_VERSION,
    SecExhibitRecord,
    SecFilingEnvelope,
    normalize_cik,
    validate_relative_artifact_path,
)
from collectors.contracts.staging import (
    ManifestIntegrityError,
    StagingManifest,
    verify_staging_manifest,
)
from collectors.sec.emitter import (
    SEC_COMPANY_TICKERS_SCHEMA_VERSION,
    SEC_COMPANYFACTS_SCHEMA_VERSION,
)

from .disruption_gating import DEFAULT_MAX_FILING_CHARS


@dataclass(frozen=True)
class WindowedExhibit:
    """Zone B materialized SEC exhibit with SHA-256 verification and 50k window audit."""

    exhibit_type: str
    description: str
    filename: Optional[str]
    sha256: str
    text: str
    original_char_count: int
    was_truncated: bool
    source_mode: str  # "inline" or "sidecar"

    @property
    def document_type(self) -> str:
        """Compatibility alias for Zone B offline exhibit extractors."""
        return self.exhibit_type

    @property
    def document(self) -> str:
        """Compatibility alias for Zone B offline exhibit extractors."""
        return self.filename or ""


@dataclass(frozen=True)
class ZoneBSecFiling:
    """Zone B materialized SEC filing ready for YarnBall LLM extraction & disruption gating."""

    envelope: SecFilingEnvelope
    sections: Dict[str, str]
    exhibits: Tuple[WindowedExhibit, ...]
    truncated_sections: Tuple[str, ...]

    @property
    def form(self) -> str:
        return self.envelope.form_type

    @property
    def accession_number(self) -> str:
        return self.envelope.accession_number

    @property
    def filing_date(self) -> str:
        return self.envelope.filing_date.isoformat()

    @property
    def report_date(self) -> str:
        return self.envelope.filing_date.isoformat()

    @property
    def acceptance_datetime(self) -> Optional[str]:
        if self.envelope.accepted_at_utc is None:
            return None
        return self.envelope.accepted_at_utc.isoformat()

    @property
    def items(self) -> List[str]:
        return list(self.envelope.items)

    @property
    def cik(self) -> str:
        return self.envelope.cik

    @property
    def company(self) -> str:
        return self.envelope.company_name or ""

    @property
    def attachments(self) -> Tuple[WindowedExhibit, ...]:
        return self.exhibits

    def obj(self) -> Optional[Dict[str, str]]:
        """Expose Zone B windowed section mapping to `ZoneBSecFilingExtractor`."""
        return dict(self.sections) if self.sections else None

    def text(self) -> str:
        """Return primary narrative text for offline regex/section extractors."""
        if "body" in self.sections and self.sections["body"]:
            return self.sections["body"]
        return "\n\n".join(v for v in self.sections.values() if v)


def apply_zone_b_window(
    text: str,
    *,
    max_chars: int = DEFAULT_MAX_FILING_CHARS,
) -> Tuple[str, bool]:
    """Apply YarnBall's Zone B character window strictly downstream of lossless collection."""
    if max_chars <= 0:
        raise ValueError(f"max_chars must be positive, got {max_chars}")
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars], True


def _resolve_confined_artifact(staging_root: Path, relative_path: str) -> Path:
    normalized = validate_relative_artifact_path(relative_path)
    root_resolved = staging_root.resolve()
    current = root_resolved
    for part in Path(normalized).parts:
        current = current / part
        if current.is_symlink():
            raise ManifestIntegrityError(
                f"Symlink rejected in Zone B diode artifact path: {relative_path!r}"
            )
    resolved = (root_resolved / normalized).resolve()
    if not resolved.is_relative_to(root_resolved):
        raise ManifestIntegrityError(
            f"Artifact path escapes staging root: {relative_path!r}"
        )
    return resolved


def load_verified_sec_manifest(
    manifest_path: Union[str, Path],
    *,
    staging_root: Optional[Union[str, Path]] = None,
) -> StagingManifest:
    """Verify a `collectors.sec` staging manifest (`stream == 'sec'`) and all artifact hashes."""
    mpath = Path(manifest_path)
    root = Path(staging_root) if staging_root is not None else None
    manifest = verify_staging_manifest(mpath, staging_root=root)
    if manifest.stream != "sec":
        raise ManifestIntegrityError(
            f"Expected SEC staging manifest (stream='sec'), found stream={manifest.stream!r}"
        )
    return manifest


def resolve_exhibit_text(
    exhibit: SecExhibitRecord,
    *,
    staging_root: Optional[Union[str, Path]] = None,
) -> Tuple[str, str]:
    """Resolve and SHA-256-verify an inline or sidecar `SecExhibitRecord` payload.

    Returns:
        `(full_utf8_text, source_mode)` where `source_mode` is `'inline'` or `'sidecar'`.
    """
    if exhibit.inline_text is not None:
        actual_sha = sha256_bytes(exhibit.inline_text.encode("utf-8"))
        if actual_sha != exhibit.sha256:
            raise ManifestIntegrityError(
                f"Inline exhibit SHA-256 mismatch for {exhibit.exhibit_type!r}: "
                f"expected {exhibit.sha256}, found {actual_sha}"
            )
        return exhibit.inline_text, "inline"

    if exhibit.artifact_relative_path is None:
        raise ManifestIntegrityError(
            f"Exhibit {exhibit.exhibit_type!r} lacks both inline_text and artifact_relative_path"
        )
    if staging_root is None:
        raise ManifestIntegrityError(
            f"staging_root is required to resolve sidecar exhibit {exhibit.artifact_relative_path!r}"
        )

    artifact_path = _resolve_confined_artifact(Path(staging_root), exhibit.artifact_relative_path)
    if not artifact_path.is_file():
        raise ManifestIntegrityError(
            f"Missing sidecar exhibit artifact: {exhibit.artifact_relative_path!r}"
        )

    raw_bytes = artifact_path.read_bytes()
    actual_sha = sha256_bytes(raw_bytes)
    if actual_sha != exhibit.sha256:
        raise ManifestIntegrityError(
            f"Sidecar exhibit SHA-256 mismatch for {exhibit.artifact_relative_path!r}: "
            f"expected {exhibit.sha256}, found {actual_sha}"
        )
    return raw_bytes.decode("utf-8"), "sidecar"


def materialize_zone_b_filing(
    envelope: SecFilingEnvelope,
    *,
    staging_root: Optional[Union[str, Path]] = None,
    max_chars: int = DEFAULT_MAX_FILING_CHARS,
) -> ZoneBSecFiling:
    """Verify `envelope` integrity, resolve sidecar exhibits, and apply Zone B 50k windowing."""
    if not envelope.verify_payload_sha256():
        raise ManifestIntegrityError(
            f"SecFilingEnvelope payload_sha256 mismatch for accession {envelope.accession_number!r}"
        )

    windowed_sections: Dict[str, str] = {}
    truncated_sections: List[str] = []
    for section_name, full_text in envelope.raw_sections.items():
        windowed, was_truncated = apply_zone_b_window(full_text, max_chars=max_chars)
        windowed_sections[section_name] = windowed
        if was_truncated:
            truncated_sections.append(section_name)

    windowed_exhibits: List[WindowedExhibit] = []
    for exhibit in envelope.exhibits:
        full_ex_text, source_mode = resolve_exhibit_text(exhibit, staging_root=staging_root)
        windowed_ex, was_truncated = apply_zone_b_window(full_ex_text, max_chars=max_chars)
        windowed_exhibits.append(
            WindowedExhibit(
                exhibit_type=exhibit.exhibit_type,
                description=exhibit.description,
                filename=exhibit.filename,
                sha256=exhibit.sha256,
                text=windowed_ex,
                original_char_count=len(full_ex_text),
                was_truncated=was_truncated,
                source_mode=source_mode,
            )
        )

    return ZoneBSecFiling(
        envelope=envelope,
        sections=windowed_sections,
        exhibits=tuple(windowed_exhibits),
        truncated_sections=tuple(truncated_sections),
    )


def load_staged_sec_filings(
    manifest_path: Union[str, Path],
    *,
    staging_root: Optional[Union[str, Path]] = None,
    max_chars: int = DEFAULT_MAX_FILING_CHARS,
) -> Tuple[ZoneBSecFiling, ...]:
    """Load, verify, and Zone-B-window all `sec.v1` envelopes committed by `manifest_path`."""
    mpath = Path(manifest_path)
    root = Path(staging_root) if staging_root is not None else mpath.parent
    manifest = load_verified_sec_manifest(mpath, staging_root=root)

    filings: List[ZoneBSecFiling] = []
    for entry in manifest.artifacts:
        if entry.envelope_schema_version != SEC_SCHEMA_VERSION:
            continue
        env_path = _resolve_confined_artifact(root, entry.relative_path)
        envelope = SecFilingEnvelope.model_validate_json(env_path.read_text(encoding="utf-8"))
        filings.append(
            materialize_zone_b_filing(envelope, staging_root=root, max_chars=max_chars)
        )
    return tuple(filings)


def load_staged_company_tickers_json(
    manifest_path_or_dir: Union[str, Path],
    *,
    staging_root: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Load staged `company_tickers.json` strictly offline (verifying `StagingManifest` when present)."""
    target = Path(manifest_path_or_dir)

    if target.is_dir():
        default_manifest = target / "manifest.json"
        if default_manifest.is_file():
            return load_staged_company_tickers_json(default_manifest, staging_root=staging_root or target)
        for direct_candidate in (
            target / "reference" / "company_tickers.json",
            target / "company_tickers.json",
        ):
            if direct_candidate.is_file():
                parsed = json.loads(direct_candidate.read_text(encoding="utf-8"))
                if not isinstance(parsed, dict):
                    raise ManifestIntegrityError(
                        f"Expected JSON object in staged company_tickers.json: {direct_candidate}"
                    )
                return parsed
        raise ManifestIntegrityError(
            f"No staged company_tickers.json or manifest.json found under {target}"
        )

    if not target.is_file():
        raise ManifestIntegrityError(f"Staged company_tickers path does not exist: {target}")

    raw_text = target.read_text(encoding="utf-8")
    parsed_top = json.loads(raw_text)
    if isinstance(parsed_top, dict) and parsed_top.get("schema_version") == "manifest.v1":
        root = Path(staging_root) if staging_root is not None else target.parent
        manifest = load_verified_sec_manifest(target, staging_root=root)
        for entry in manifest.artifacts:
            if entry.envelope_schema_version == SEC_COMPANY_TICKERS_SCHEMA_VERSION:
                ref_path = _resolve_confined_artifact(root, entry.relative_path)
                payload = json.loads(ref_path.read_text(encoding="utf-8"))
                if not isinstance(payload, dict):
                    raise ManifestIntegrityError(
                        f"Expected JSON object in {entry.relative_path!r}"
                    )
                return payload
        raise ManifestIntegrityError(
            f"Manifest {target} contains no {SEC_COMPANY_TICKERS_SCHEMA_VERSION!r} artifact"
        )

    if not isinstance(parsed_top, dict):
        raise ManifestIntegrityError(f"Expected JSON object in {target}")
    return parsed_top


def load_staged_companyfacts_json(
    ticker_or_cik: Union[str, int],
    *,
    manifest_path: Optional[Union[str, Path]] = None,
    staging_root: Optional[Union[str, Path]] = None,
) -> Optional[Dict[str, Any]]:
    """Load staged SEC XBRL `companyfacts` JSON strictly offline (manifest-verified when present)."""
    raw = str(ticker_or_cik).strip()
    if not raw:
        return None
    padded = normalize_cik(raw) if raw.isdigit() else ""

    if manifest_path is not None:
        mpath = Path(manifest_path)
        root = Path(staging_root) if staging_root is not None else mpath.parent
        manifest = load_verified_sec_manifest(mpath, staging_root=root)
        expected_suffix = f"CIK{padded}.json" if padded else ""
        for entry in manifest.artifacts:
            if entry.envelope_schema_version != SEC_COMPANYFACTS_SCHEMA_VERSION:
                continue
            if expected_suffix and not entry.relative_path.endswith(expected_suffix):
                continue
            artifact_path = _resolve_confined_artifact(root, entry.relative_path)
            parsed = json.loads(artifact_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                return parsed
        return None

    if staging_root is None:
        return None

    sroot = Path(staging_root)
    default_manifest = sroot / "manifest.json"
    if default_manifest.is_file():
        return load_staged_companyfacts_json(
            raw,
            manifest_path=default_manifest,
            staging_root=sroot,
        )

    candidates: List[Path] = []
    if padded:
        candidates.append(sroot / "xbrl" / f"CIK{padded}.json")
        candidates.append(sroot / f"CIK{padded}.json")
        candidates.append(sroot / f"{padded}.json")
    candidates.append(sroot / f"{raw.upper()}.json")

    for candidate in candidates:
        if candidate.is_file():
            parsed = json.loads(candidate.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                return parsed
    return None


__all__ = [
    "ManifestIntegrityError",
    "WindowedExhibit",
    "ZoneBSecFiling",
    "apply_zone_b_window",
    "load_staged_company_tickers_json",
    "load_staged_companyfacts_json",
    "load_staged_sec_filings",
    "load_verified_sec_manifest",
    "materialize_zone_b_filing",
    "resolve_exhibit_text",
]
