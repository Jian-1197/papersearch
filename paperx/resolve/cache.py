"""Content-addressed META cache for resolved paper metadata."""

from __future__ import annotations

import json
import logging
from typing import Optional

from ..core.ids import PaperId
from ..core.model import Paper
from ..core.store import META, Store
from .models import ResolutionRecord

logger = logging.getLogger(__name__)

META_SCHEMA_VERSION = 8


def load_meta_cache(
    store: Store, identifier: PaperId, *, prefer_published: bool
) -> Optional[ResolutionRecord]:
    artifact = store.lookup(identifier, META)
    if artifact is None:
        return None
    try:
        payload = json.loads(artifact.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("schema_version") != META_SCHEMA_VERSION:
        return None
    if not isinstance(payload.get("id_value"), str):
        return None
    cached_id = PaperId(payload.get("id_kind"), payload["id_value"], payload.get("id_version"))
    if cached_id.cache_identity != identifier.cache_identity:
        return None

    checked_published = bool(payload.get("checked_published", False))
    if prefer_published and not checked_published:
        return None

    paper_dict = payload.get("paper")
    preprint_dict = payload.get("preprint")
    if not isinstance(paper_dict, dict):
        return None
    paper = Paper.from_dict(paper_dict)
    preprint = Paper.from_dict(preprint_dict) if isinstance(preprint_dict, dict) else None

    if not prefer_published and preprint is not None:
        return ResolutionRecord(
            paper=preprint,
            preprint=preprint,
            upgraded=False,
            note="preprint explicitly requested",
            cached=True,
            checked_published=checked_published,
            upgrade_path="preprint_opt_out",
            cross_check_status="not_applicable",
        )

    return ResolutionRecord(
        paper=paper,
        preprint=preprint,
        upgraded=bool(payload.get("upgraded", False)),
        note=str(payload.get("note") or ""),
        cached=True,
        checked_published=checked_published,
        upgrade_had_error=bool(payload.get("upgrade_had_error", False)),
        upgrade_path=str(payload.get("upgrade_path") or ""),
        is_title_fallback=bool(payload.get("is_title_fallback", False)),
        title_match_ratio=payload.get("title_match_ratio"),
        alternative_candidates=list(payload.get("alternative_candidates") or []),
        cross_check_warnings=list(payload.get("cross_check_warnings") or []),
        extra_verification_urls=list(payload.get("extra_verification_urls") or []),
        cross_check_status=str(payload.get("cross_check_status") or ""),
        cross_check_detail=str(payload.get("cross_check_detail") or ""),
        has_preprint_provenance=bool(payload.get("has_preprint_provenance", False)),
        secondary_reference_count=payload.get("secondary_reference_count"),
    )


def save_meta_cache(store: Store, identifier: PaperId, record: ResolutionRecord) -> None:
    # A partial verification is useful to this caller, but a later request
    # should have a chance to corroborate it or retry the upgrade.
    if record.cross_check_status == "unavailable" or record.upgrade_had_error:
        return
    if not record.checked_published:
        existing = load_meta_cache(store, identifier, prefer_published=True)
        if existing is not None and existing.upgraded:
            return
    payload = {
        "schema_version": META_SCHEMA_VERSION,
        "id_kind": identifier.kind,
        "id_value": identifier.value,
        "id_version": identifier.version,
        "checked_published": record.checked_published,
        "upgraded": record.upgraded,
        "note": record.note,
        "upgrade_had_error": record.upgrade_had_error,
        "upgrade_path": record.upgrade_path,
        "is_title_fallback": record.is_title_fallback,
        "title_match_ratio": record.title_match_ratio,
        "alternative_candidates": record.alternative_candidates,
        "cross_check_warnings": record.cross_check_warnings,
        "extra_verification_urls": record.extra_verification_urls,
        "cross_check_status": record.cross_check_status,
        "cross_check_detail": record.cross_check_detail,
        "has_preprint_provenance": record.has_preprint_provenance,
        "secondary_reference_count": record.secondary_reference_count,
        "paper": record.paper.to_dict(),
        "preprint": record.preprint.to_dict() if record.preprint is not None else None,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
    try:
        artifact = store.put_bytes(raw, kind=META)
        store.bind(
            identifier,
            META,
            artifact,
            source=record.paper.source,
            title=record.paper.title,
            upgraded=record.upgraded,
        )
    except Exception as exc:
        logger.debug("could not cache metadata for %s: %s", identifier, exc)
