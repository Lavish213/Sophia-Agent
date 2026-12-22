from __future__ import annotations

import re
from urllib.parse import urlsplit

import httpx
from loguru import logger

from backend.lib.config import get_settings

_TIMEOUT = 5.0
_HEADER = "x-shared-suppression-secret"
_CHECK_BATCH = 5
_RECORD_BATCH = 100


class SharedSuppressionUnavailable(RuntimeError):
    pass


def normalize_phone(phone: str | None) -> str | None:
    if not isinstance(phone, str) or len(phone) > 64 or re.search(r"[^0-9+(). -]", phone):
        return None
    digits = re.sub(r"\D", "", phone)
    if len(digits) == 10:
        digits = "1" + digits
    if not 8 <= len(digits) <= 15 or (len(digits) != 11 and not phone.strip().startswith("+")):
        return None
    return "+" + digits


def _endpoint(path: str) -> tuple[str, dict]:
    settings = get_settings()
    base = settings.shared_suppression_url.strip().rstrip("/")
    secret = settings.shared_suppression_secret
    parts = urlsplit(base)
    if parts.scheme != "https" or not parts.netloc or parts.path or parts.query or parts.fragment or parts.username:
        raise SharedSuppressionUnavailable("SHARED_SUPPRESSION_URL must be an https service origin")
    if len(secret) < 32:
        raise SharedSuppressionUnavailable("SHARED_SUPPRESSION_SECRET must be at least 32 characters")
    return f"{base}/api/suppression/{path}", {_HEADER: secret}


def _post(path: str, payload: dict) -> dict:
    url, headers = _endpoint(path)
    try:
        response = httpx.post(url, json=payload, headers=headers, timeout=_TIMEOUT, follow_redirects=False)
    except httpx.HTTPError as error:
        raise SharedSuppressionUnavailable(f"shared suppression unreachable: {type(error).__name__}") from error
    if response.status_code != 200:
        raise SharedSuppressionUnavailable(f"shared suppression returned {response.status_code}")
    try:
        body = response.json()
    except ValueError as error:
        raise SharedSuppressionUnavailable("shared suppression returned invalid JSON") from error
    if not isinstance(body, dict):
        raise SharedSuppressionUnavailable("shared suppression returned an invalid body")
    return body


def is_suppressed(phones: list[str | None]) -> bool:
    normalized = list(dict.fromkeys(phone for phone in map(normalize_phone, phones) if phone))
    if not normalized:
        return False
    for start in range(0, len(normalized), _CHECK_BATCH):
        answer = _post("check", {"phones": normalized[start:start + _CHECK_BATCH]}).get("suppressed")
        if answer is True:
            return True
        if answer is not False:
            raise SharedSuppressionUnavailable("shared suppression returned no answer")
    return False


def record(phones: list[str | None], reason: str) -> int:
    normalized = list(dict.fromkeys(phone for phone in map(normalize_phone, phones) if phone))
    added = 0
    for start in range(0, len(normalized), _RECORD_BATCH):
        batch = normalized[start:start + _RECORD_BATCH]
        body = _post("record", {"phones": batch, "reason": reason[:128], "source": "sophia-agent"})
        if body.get("recorded") != len(batch) or not isinstance(body.get("added"), int):
            raise SharedSuppressionUnavailable("shared suppression did not acknowledge every number")
        added += body["added"]
    return added


def record_best_effort(phones: list[str | None], reason: str) -> bool:
    try:
        record(phones, reason)
        return True
    except Exception as error:
        logger.error("shared_suppression_push_failed reason={} error={}", reason, str(error))
        return False


def sync_local_suppressions() -> int:
    from backend.lib import db

    phones = db.list_suppressed_phones()
    skipped = [phone for phone in phones if not normalize_phone(phone)]
    if skipped:
        logger.warning("shared_suppression_sync_skipped_unparseable count={}", len(skipped))
    added = record(phones, "sophia_agent_sync")
    logger.info("shared_suppression_synced total={} added={}", len(phones) - len(skipped), added)
    return added
