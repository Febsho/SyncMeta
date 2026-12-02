"""Persistent profile storage for the web dashboard."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from werkzeug.security import check_password_hash, generate_password_hash
from .oauth_credentials import get_oauth_app_credentials, get_simkl_v2_app_credentials

from .config import ANILIST_DEFAULT_SELECTED_STATUSES, SIMKL_DEFAULT_SELECTED_STATUSES

logger = logging.getLogger(__name__)

ALLOWED_MEDIA_TYPES = {"shows", "movies", "anime"}
DEFAULT_MEDIA_TYPES = ["shows", "movies", "anime"]
DEFAULT_SYNC_INTERVAL_SECONDS = 43200  # 12 hours
MIN_SYNC_INTERVAL_SECONDS = 21600
DEFAULT_RESUME_SYNC_INTERVAL_SECONDS = 86400
MIN_RESUME_SYNC_INTERVAL_SECONDS = 86400
DEFAULT_WATCHED_HISTORY_INTERVAL_SECONDS = 86400
MIN_WATCHED_HISTORY_INTERVAL_SECONDS = 86400
MAX_HISTORY_ITEMS = 20
MAX_DETAILED_RUNS = 25
OPTIONS_SCHEMA_VERSION = 2
PAIR_MODEL_VERSION = 1
SCHEDULE_JITTER_SECONDS = max(0, int(os.getenv("SYNCMETA_SCHEDULE_JITTER_SECONDS", "900") or "900"))
LIST_SYNC_JITTER_SECONDS = max(0, int(os.getenv("SYNCMETA_LIST_SYNC_JITTER_SECONDS", str(SCHEDULE_JITTER_SECONDS)) or str(SCHEDULE_JITTER_SECONDS)))
HISTORY_SYNC_JITTER_SECONDS = max(0, int(os.getenv("SYNCMETA_HISTORY_SYNC_JITTER_SECONDS", str(SCHEDULE_JITTER_SECONDS)) or str(SCHEDULE_JITTER_SECONDS)))
RESUME_SYNC_JITTER_SECONDS = max(0, int(os.getenv("SYNCMETA_RESUME_SYNC_JITTER_SECONDS", str(SCHEDULE_JITTER_SECONDS)) or str(SCHEDULE_JITTER_SECONDS)))
PAIR_SYNC_JITTER_SECONDS = max(0, int(os.getenv("SYNCMETA_PAIR_SYNC_JITTER_SECONDS", str(SCHEDULE_JITTER_SECONDS)) or str(SCHEDULE_JITTER_SECONDS)))
SIMKL_ALLOWED_STATUSES = {"watching", "plantowatch", "completed", "hold", "dropped"}
ANILIST_ALLOWED_STATUSES = {"CURRENT", "PLANNING", "COMPLETED", "PAUSED", "DROPPED", "COMPLETED_ONA", "COMPLETED_OVA", "COMPLETED_MOVIE"}
ALLOWED_VISIBILITIES = {"private", "public"}
ALLOWED_ACTIVITY_SOURCES = {"off", "simkl", "trakt", "anilist"}
CONNECTION_HEALTH_PROVIDERS = {"pmdb", "tmdb", "simkl", "trakt", "anilist", "mdblist"}
DEFAULT_KEY_FILE_NAME = "profiles.key"

_SECRET_URL_RE = re.compile(
    r"(?i)([?&](?:apikey|api_key|access_token|refresh_token|client_secret|token)=)[^&\s]+"
)


def _redact_secret_urls(value):
    """Recursively remove credentials accidentally captured in provider URLs."""
    if isinstance(value, str):
        return _SECRET_URL_RE.sub(r"\1[redacted]", value)
    if isinstance(value, list):
        return [_redact_secret_urls(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_secret_urls(item) for key, item in value.items()}
    return value

ACTIVITY_RESULT_NAMES = {
    "Watch History": "watch_history",
    "Resume Progress": "resume_progress",
    "Trakt Watch History": "watch_history",
    "Trakt Resume Progress": "resume_progress",
    "SIMKL Watch History": "watch_history",
    "SIMKL Resume Progress": "resume_progress",
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().isoformat()


def parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _normalize_activity_results(raw_results: dict | None) -> dict:
    if not isinstance(raw_results, dict):
        return {}
    normalized = {}
    for key in {"watch_history", "resume_progress"}:
        value = raw_results.get(key)
        if isinstance(value, dict):
            normalized[key] = copy.deepcopy(value)
    return normalized


def _normalize_sync_job_snapshot(raw_snapshot: dict | None) -> dict:
    if not isinstance(raw_snapshot, dict):
        return {
            "job_id": "",
            "phase": "idle",
            "provider": "",
            "current_list": "",
            "started_at": None,
            "updated_at": None,
            "stopped_at": None,
            "results": [],
            "totals": {},
        }
    return {
        "job_id": str(raw_snapshot.get("job_id", "") or "").strip(),
        "phase": str(raw_snapshot.get("phase", "idle") or "idle").strip(),
        "provider": str(raw_snapshot.get("provider", "") or "").strip(),
        "current_list": str(raw_snapshot.get("current_list", "") or "").strip(),
        "started_at": raw_snapshot.get("started_at"),
        "updated_at": raw_snapshot.get("updated_at"),
        "stopped_at": raw_snapshot.get("stopped_at"),
        "results": copy.deepcopy(raw_snapshot.get("results", [])) if isinstance(raw_snapshot.get("results"), list) else [],
        "totals": copy.deepcopy(raw_snapshot.get("totals", {})) if isinstance(raw_snapshot.get("totals"), dict) else {},
    }


def _normalize_pair_managed_keys(raw: object) -> dict:
    """Normalize {pair_id: {category: [key, ...]}} written by cross-service pairs.

    These are the keys a pair has previously written to its target, and they are
    what the "managed" removal mode is allowed to delete, so a malformed entry
    must normalize to empty rather than to something deletable.
    """
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for pair_id, categories in raw.items():
        if not isinstance(categories, dict):
            continue
        per_category: dict = {}
        for category, keys in categories.items():
            if not isinstance(keys, list):
                continue
            cleaned = sorted({str(key) for key in keys if key})
            if cleaned:
                per_category[str(category)] = cleaned
        if per_category:
            out[str(pair_id)] = per_category
    return out


def _normalize_activity_state(raw_state: dict | None) -> dict:
    if not isinstance(raw_state, dict):
        return {
            "simkl_history_cursor": "",
            "trakt_history_cursor": "",
            "simkl_activities_ts": "",
            "trakt_activities_ts": "",
            "pmdb_watchlist_managed_keys": [],
            "pair_managed_keys": {},
        }
    raw_keys = raw_state.get("pmdb_watchlist_managed_keys")
    return {
        "simkl_history_cursor": str(raw_state.get("simkl_history_cursor", "") or "").strip(),
        "trakt_history_cursor": str(raw_state.get("trakt_history_cursor", "") or "").strip(),
        "simkl_activities_ts": str(raw_state.get("simkl_activities_ts", "") or "").strip(),
        "trakt_activities_ts": str(raw_state.get("trakt_activities_ts", "") or "").strip(),
        "pmdb_watchlist_managed_keys": sorted({str(k) for k in raw_keys if k}) if isinstance(raw_keys, list) else [],
        "pair_managed_keys": _normalize_pair_managed_keys(raw_state.get("pair_managed_keys")),
    }


def _public_activity_state(raw_state: dict | None) -> dict:
    """Return only the cursors, never the managed-key sets.

    `pmdb_watchlist_managed_keys` and `pair_managed_keys` are ownership
    bookkeeping — which items SyncMeta itself wrote, so "managed" removal can
    tell them from manual additions. They are read exclusively server-side off
    the *private* profile and no client has ever used them, but they grow with
    one key per item per pair per category (history down to episode
    granularity), so a real profile carried ~200KB of them into every response.
    `/status` polls every 2s during a sync, and this whole dict was deep-copied
    under the store lock each time.

    The cursors stay: they are four short strings and the clear-cursors
    endpoint reports them back to confirm the reset.
    """
    state = raw_state if isinstance(raw_state, dict) else {}
    return {
        "simkl_history_cursor": str(state.get("simkl_history_cursor", "") or ""),
        "trakt_history_cursor": str(state.get("trakt_history_cursor", "") or ""),
        "simkl_activities_ts": str(state.get("simkl_activities_ts", "") or ""),
        "trakt_activities_ts": str(state.get("trakt_activities_ts", "") or ""),
    }


def _normalize_list_state(raw_state: dict | None) -> dict:
    if not isinstance(raw_state, dict):
        return {}
    normalized: dict[str, dict] = {}
    for row_key, value in raw_state.items():
        if not row_key or not isinstance(value, dict):
            continue
        normalized[str(row_key)] = {
            "fingerprint": str(value.get("fingerprint", "") or "").strip(),
            "activities_ts": str(value.get("activities_ts", "") or "").strip(),
            "updated_at": str(value.get("updated_at", "") or "").strip(),
            "item_count": int(value.get("item_count") or 0),
            "last_resolved_count": int(value.get("last_resolved_count") or 0),
            "write_keys": sorted({str(key) for key in (value.get("write_keys") or []) if key}) if isinstance(value.get("write_keys"), list) else [],
        }
    return normalized


def _pmdb_watchlist_key(value: object) -> str:
    """Normalize ownership evidence into SyncService's ``tmdb:type`` key.

    List Sync persisted native-watchlist writes as ``123:movie`` while the
    cross-route baseline uses ``movie:tmdb:123``.  Both identify a PMDB item
    SyncMeta wrote; other namespaces cannot prove native PMDB ownership.
    """
    text = str(value or "").strip()
    parts = text.split(":")
    if len(parts) == 2 and parts[0].isdigit() and parts[1] in {"movie", "tv"}:
        return text
    if len(parts) == 3 and parts[0] in {"movie", "tv"} and parts[1] == "tmdb" and parts[2].isdigit():
        return f"{parts[2]}:{parts[0]}"
    return ""


def _pmdb_watchlist_evidence(profile: dict) -> set[str]:
    """Return only historical records that prove a PMDB watchlist write."""
    keys: set[str] = set()
    row_keys: set[str] = set()

    def collect(row: object) -> None:
        if not isinstance(row, dict) or str(row.get("display_name") or "").strip() != "PMDB Watchlist":
            return
        row_key = str(row.get("row_key") or "").strip()
        if row_key:
            row_keys.add(row_key)
        for raw_key in [*(row.get("synced_keys") or []), *((row.get("row_state") or {}).get("write_keys") or [])]:
            if key := _pmdb_watchlist_key(raw_key):
                keys.add(key)

    for row in profile.get("last_results") or []:
        collect(row)
    for entry in (profile.get("activity_results") or {}).values():
        if isinstance(entry, dict):
            collect(entry.get("row"))
    for row in ((profile.get("last_sync_job_snapshot") or {}).get("results") or []):
        collect(row)
    for run in profile.get("sync_runs_detailed") or []:
        if isinstance(run, dict):
            for row in run.get("rows") or []:
                collect(row)
    # list_state itself has no destination identity. It becomes valid evidence
    # only after a PMDB Watchlist result has tied its opaque row key to that
    # destination.
    for row_key in row_keys:
        state = (profile.get("list_state") or {}).get(row_key)
        if isinstance(state, dict):
            for raw_key in state.get("write_keys") or []:
                if key := _pmdb_watchlist_key(raw_key):
                    keys.add(key)
    return keys


def _normalize_detailed_runs(raw_runs: list | None) -> list[dict]:
    if not isinstance(raw_runs, list):
        return []
    normalized: list[dict] = []
    for raw in raw_runs[:MAX_DETAILED_RUNS]:
        if not isinstance(raw, dict):
            continue
        rows = []
        for row in raw.get("rows", []):
            if isinstance(row, dict):
                rows.append(copy.deepcopy(row))
        normalized.append({
            "run_id": str(raw.get("run_id", "") or "").strip(),
            "timestamp": raw.get("timestamp"),
            "status": str(raw.get("status", "completed") or "completed"),
            "dry_run": bool(raw.get("dry_run", False)),
            "sync_modes": copy.deepcopy(raw.get("sync_modes", {})) if isinstance(raw.get("sync_modes"), dict) else {},
            "totals": copy.deepcopy(raw.get("totals", {})) if isinstance(raw.get("totals"), dict) else {},
            "rows": rows,
            "error_message": str(raw.get("error_message", "") or "").strip(),
        })
    return normalized


def _normalize_connection_health(raw_health: dict | None) -> dict[str, dict]:
    if not isinstance(raw_health, dict):
        return {}
    normalized = {}
    for provider, raw in raw_health.items():
        if provider not in CONNECTION_HEALTH_PROVIDERS or not isinstance(raw, dict):
            continue
        capabilities = raw.get("capabilities") if isinstance(raw.get("capabilities"), dict) else {}
        row = {
            "provider": provider,
            "status": str(raw.get("status") or "error"),
            "code": str(raw.get("code") or "unknown"),
            "message": str(raw.get("message") or ""),
            "checked_at": str(raw.get("checked_at") or ""),
            "capabilities": {
                "readable": bool(capabilities.get("readable")),
                "writable": bool(capabilities.get("writable")),
            },
            "identity": str(raw.get("identity") or ""),
            "recovery_action": str(raw.get("recovery_action") or "none"),
        }
        if isinstance(raw.get("retry_after"), int):
            row["retry_after"] = max(0, raw["retry_after"])
        normalized[provider] = row
    return normalized


def _result_totals(rows: list[dict] | None) -> dict[str, int]:
    totals = {
        "lists": 0,
        "fetched": 0,
        "resolved": 0,
        "added": 0,
        "removed": 0,
        "duplicates": 0,
        "unresolved": 0,
        "errors": 0,
    }
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("list_name", "")).strip():
            totals["lists"] += 1
        totals["fetched"] += int(row.get("items_fetched") or 0)
        totals["resolved"] += int(row.get("items_resolved") or 0)
        totals["added"] += int(row.get("items_added") or 0)
        totals["removed"] += int(row.get("items_removed") or 0)
        totals["duplicates"] += int(row.get("items_skipped_duplicate") or 0)
        totals["unresolved"] += int(row.get("items_skipped_unresolved") or 0)
        totals["errors"] += int(row.get("error_count") or 0)
    return totals


def _configured_sources_for_profile(profile: dict) -> list[str]:
    credentials = normalize_credentials(profile.get("credentials"))
    simkl_app = (get_simkl_v2_app_credentials(credentials)
                 if credentials["simkl"].get("auth_version") == "v2"
                 else get_oauth_app_credentials("simkl", credentials))
    trakt_app = get_oauth_app_credentials("trakt", credentials)
    options = normalize_profile_options(profile.get("options"))
    sources: list[str] = []

    if (
        simkl_app["client_id"]
        and credentials["simkl"]["access_token"]
        and (
            any(credentials["simkl"]["selected_statuses"].get(media_type) for media_type in ["shows", "movies", "anime"])
            or options["activity_history_source"] == "simkl"
            or options["activity_resume_source"] == "simkl"
        )
    ):
        sources.append("simkl")

    if credentials["anilist"]["username"] and (
        credentials["anilist"]["selected_statuses"]
        or options["activity_history_source"] == "anilist"
    ):
        sources.append("anilist")

    if (
        trakt_app["client_id"]
        and credentials["trakt"]["access_token"]
        and (
            credentials["trakt"]["sync_watchlist_movies"]
            or credentials["trakt"]["sync_watchlist_shows"]
            or credentials["trakt"]["sync_liked_lists"]
            or credentials["trakt"]["selected_lists"]
            or options["activity_history_source"] == "trakt"
            or options["activity_resume_source"] == "trakt"
        )
    ):
        sources.append("trakt")

    # An OAuth access token is a complete MDBList credential on its own — the
    # client prefers the bearer and never sends an api key beside it — so a
    # profile that connected through OAuth and never pasted a key still counts.
    if (
        (credentials["mdblist"]["api_key"] or credentials["mdblist"].get("access_token"))
        and credentials["mdblist"]["selected_lists"]
    ):
        sources.append("mdblist")

    return sources


class CredentialCipher:
    """Encrypts stored source credentials with a Fernet key."""

    def __init__(self, storage_dir: str | Path):
        self._storage_dir = Path(storage_dir)
        self._fernet = Fernet(self._load_or_create_key())

    def _load_or_create_key(self) -> bytes:
        env_key = str(os.getenv("SYNCMETA_MASTER_KEY", "")).strip()
        if env_key:
            return env_key.encode("utf-8")

        key_file = Path(os.getenv("SYNCMETA_MASTER_KEY_FILE", self._storage_dir / DEFAULT_KEY_FILE_NAME))
        if key_file.exists():
            return key_file.read_text(encoding="utf-8").strip().encode("utf-8")

        key_file.parent.mkdir(parents=True, exist_ok=True)
        key = Fernet.generate_key()
        key_file.write_text(key.decode("utf-8"), encoding="utf-8")
        return key

    def encrypt(self, payload: dict) -> str:
        serialized = json.dumps(payload, sort_keys=True).encode("utf-8")
        return self._fernet.encrypt(serialized).decode("utf-8")

    def decrypt(self, token: str) -> dict:
        try:
            data = self._fernet.decrypt(token.encode("utf-8"))
        except InvalidToken as exc:
            raise ValueError("Stored credentials could not be decrypted") from exc
        return json.loads(data.decode("utf-8"))


def normalize_credentials(credentials: dict | None) -> dict:
    raw = credentials or {}
    simkl = raw.get("simkl", {})
    anilist = raw.get("anilist", {})
    trakt = raw.get("trakt", {})
    mdblist = raw.get("mdblist", {})
    pmdb = raw.get("pmdb", {})
    tmdb = raw.get("tmdb", {})
    trakt_default_catalogs_initialized = bool(trakt.get("default_catalogs_initialized", False))
    trakt_selected_lists = _normalize_trakt_selected_lists(trakt.get("selected_lists", []))
    legacy_sync_watchlist = bool(trakt.get("sync_watchlist", False))
    if not trakt_default_catalogs_initialized:
        trakt_selected_lists = [item for item in trakt_selected_lists if item.get("source") != "default"]
    return {
        "simkl": {
            "client_id": str(simkl.get("client_id", "")).strip(),
            "client_secret": str(simkl.get("client_secret", "")).strip(),
            "v2_client_id": str(simkl.get("v2_client_id", "")).strip(),
            "v2_client_secret": str(simkl.get("v2_client_secret", "")).strip(),
            "access_token": str(simkl.get("access_token", "")).strip(),
            "refresh_token": str(simkl.get("refresh_token", "")).strip(),
            "access_token_expires_at": str(simkl.get("access_token_expires_at", simkl.get("expires_at", ""))).strip(),
            "auth_version": "v2" if str(simkl.get("auth_version", "")).strip().lower() == "v2" else "v1",
            "selected_statuses": _normalize_simkl_selected_statuses(simkl.get("selected_statuses")),
        },
        "anilist": {
            "username": str(anilist.get("username", "")).strip(),
            "access_token": str(anilist.get("access_token", "")).strip(),
            "client_id": str(anilist.get("client_id", "")).strip(),
            "client_secret": str(anilist.get("client_secret", "")).strip(),
            "selected_statuses": _normalize_anilist_selected_statuses(anilist.get("selected_statuses")),
        },
        "trakt": {
            "client_id": str(trakt.get("client_id", "")).strip(),
            "client_secret": str(trakt.get("client_secret", "")).strip(),
            "access_token": str(trakt.get("access_token", "")).strip(),
            "refresh_token": str(trakt.get("refresh_token", "")).strip(),
            "access_token_expires_at": str(trakt.get("access_token_expires_at", "")).strip(),
            "username": str(trakt.get("username", "")).strip(),
            "sync_watchlist": legacy_sync_watchlist,
            "sync_watchlist_movies": bool(trakt.get("sync_watchlist_movies", legacy_sync_watchlist)),
            "sync_watchlist_shows": bool(trakt.get("sync_watchlist_shows", legacy_sync_watchlist)),
            "sync_liked_lists": bool(trakt.get("sync_liked_lists", True)),
            "default_catalogs_initialized": trakt_default_catalogs_initialized,
            "selected_lists": trakt_selected_lists,
        },
        "mdblist": {
            "api_key": str(mdblist.get("api_key", "")).strip(),
            "client_id": str(mdblist.get("client_id", "")).strip(),
            "client_secret": str(mdblist.get("client_secret", "")).strip(),
            "access_token": str(mdblist.get("access_token", "")).strip(),
            "refresh_token": str(mdblist.get("refresh_token", "")).strip(),
            "access_token_expires_at": str(mdblist.get("access_token_expires_at", "")).strip(),
            "selected_lists": _normalize_mdblist_selected_lists(mdblist.get("selected_lists", [])),
        },
        "pmdb": {
            "api_key": str(pmdb.get("api_key", "")).strip(),
        },
        "tmdb": {
            "api_key": str(tmdb.get("api_key", "") if isinstance(tmdb, dict) else "").strip(),
        },
    }


def public_credentials(credentials: dict | None) -> dict:
    raw = normalize_credentials(credentials)
    return {
        "simkl": {
            "client_id": raw["simkl"]["client_id"],
            "client_secret_saved": bool(raw["simkl"]["client_secret"]),
            "v2_client_id": raw["simkl"]["v2_client_id"],
            "v2_client_secret_saved": bool(raw["simkl"]["v2_client_secret"]),
            "access_token_saved": bool(raw["simkl"]["access_token"]),
            "refresh_token_saved": bool(raw["simkl"]["refresh_token"]),
            "access_token_expires_at": raw["simkl"]["access_token_expires_at"],
            "auth_version": raw["simkl"]["auth_version"],
            "selected_statuses": copy.deepcopy(raw["simkl"]["selected_statuses"]),
        },
        "anilist": {
            "username": raw["anilist"]["username"],
            "client_id": raw["anilist"]["client_id"],
            "client_secret_saved": bool(raw["anilist"]["client_secret"]),
            "access_token_saved": bool(raw["anilist"]["access_token"]),
            "selected_statuses": list(raw["anilist"]["selected_statuses"]),
        },
        "trakt": {
            "client_id": raw["trakt"]["client_id"],
            "client_secret_saved": bool(raw["trakt"]["client_secret"]),
            "access_token_saved": bool(raw["trakt"]["access_token"]),
            "refresh_token_saved": bool(raw["trakt"]["refresh_token"]),
            "access_token_expires_at": raw["trakt"]["access_token_expires_at"],
            "username": raw["trakt"]["username"],
            "sync_watchlist": raw["trakt"]["sync_watchlist"],
            "sync_watchlist_movies": raw["trakt"]["sync_watchlist_movies"],
            "sync_watchlist_shows": raw["trakt"]["sync_watchlist_shows"],
            "sync_liked_lists": raw["trakt"]["sync_liked_lists"],
            "default_catalogs_initialized": raw["trakt"]["default_catalogs_initialized"],
            "selected_lists": copy.deepcopy(raw["trakt"]["selected_lists"]),
        },
        "mdblist": {
            "api_key_saved": bool(raw["mdblist"]["api_key"]),
            "client_id": raw["mdblist"]["client_id"],
            "client_secret_saved": bool(raw["mdblist"]["client_secret"]),
            "access_token_saved": bool(raw["mdblist"]["access_token"]),
            "refresh_token_saved": bool(raw["mdblist"]["refresh_token"]),
            "access_token_expires_at": raw["mdblist"]["access_token_expires_at"],
            "selected_lists": copy.deepcopy(raw["mdblist"]["selected_lists"]),
        },
        "pmdb": {
            "api_key_saved": bool(raw["pmdb"]["api_key"]),
        },
        "tmdb": {
            "api_key_saved": bool(raw["tmdb"]["api_key"]),
        },
    }


def _normalize_simkl_selected_statuses(raw_statuses: dict | None) -> dict[str, list[str]]:
    incoming = raw_statuses if isinstance(raw_statuses, dict) else {}
    normalized: dict[str, list[str]] = {}
    for media_type, defaults in SIMKL_DEFAULT_SELECTED_STATUSES.items():
        values = incoming.get(media_type, defaults)
        if not isinstance(values, list):
            values = defaults
        deduped: list[str] = []
        for status in values:
            candidate = str(status).strip().lower()
            if candidate in SIMKL_ALLOWED_STATUSES and candidate not in deduped:
                deduped.append(candidate)
        normalized[media_type] = deduped
    return normalized


def _normalize_anilist_selected_statuses(raw_statuses: list | None) -> list[str]:
    values = raw_statuses if isinstance(raw_statuses, list) else ANILIST_DEFAULT_SELECTED_STATUSES
    normalized: list[str] = []
    for status in values:
        candidate = str(status).strip().upper()
        if candidate in ANILIST_ALLOWED_STATUSES and candidate not in normalized:
            normalized.append(candidate)
    return normalized


def _normalize_trakt_selected_lists(raw_lists: list | None) -> list[dict]:
    if not isinstance(raw_lists, list):
        return []

    selected: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_lists:
        if not isinstance(item, dict):
            continue
        user = str(item.get("user", "")).strip()
        slug = str(item.get("slug", "")).strip()
        name = str(item.get("name", "")).strip()
        if not user or not slug or not name:
            continue
        key = (user.lower(), slug.lower())
        if key in seen:
            continue
        seen.add(key)
        try:
            likes = int(item.get("likes", 0) or 0)
        except (TypeError, ValueError):
            likes = 0
        try:
            item_count = int(item.get("item_count", 0) or 0)
        except (TypeError, ValueError):
            item_count = 0
        source = str(item.get("source", "liked")).strip().lower()
        if source not in {"liked", "discover", "default", "personal"}:
            source = "liked"
        selected.append({
            "name": name,
            "description": str(item.get("description", "")).strip(),
            "user": user,
            "slug": slug,
            "trakt_id": item.get("trakt_id"),
            "item_count": item_count,
            "likes": likes,
            "share_link": str(item.get("share_link", "")).strip(),
            "source": source,
            "catalog_key": str(item.get("catalog_key", "")).strip(),
        })
    return selected


def _normalize_mdblist_selected_lists(raw_lists: list | None) -> list[dict]:
    if not isinstance(raw_lists, list):
        return []

    selected: list[dict] = []
    seen: set[tuple[int, str]] = set()
    for item in raw_lists:
        if not isinstance(item, dict):
            continue
        try:
            list_id = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        mediatype = str(item.get("mediatype", "")).strip().lower()
        name = str(item.get("name", "")).strip()
        if mediatype not in {"movie", "show"} or not name:
            continue
        key = (list_id, mediatype)
        if key in seen:
            continue
        seen.add(key)
        try:
            items = int(item.get("items", 0) or 0)
        except (TypeError, ValueError):
            items = 0
        try:
            likes = int(item.get("likes", 0) or 0)
        except (TypeError, ValueError):
            likes = 0
        selected.append({
            "id": list_id,
            "name": name,
            "slug": str(item.get("slug", "")).strip(),
            "user_name": str(item.get("user_name", "")).strip(),
            "description": str(item.get("description", "")).strip(),
            "mediatype": mediatype,
            "items": items,
            "likes": likes,
            "type": str(item.get("type", "")).strip(),
            "private": bool(item.get("private", False)),
        })
    return selected


def _normalize_managed_lists(raw_lists: list | None) -> list[dict]:
    if not isinstance(raw_lists, list):
        return []

    selected: list[dict] = []
    seen: set[str] = set()
    for item in raw_lists:
        if not isinstance(item, dict):
            continue
        list_name = str(item.get("list_name", "")).strip()
        if not list_name or list_name in seen:
            continue
        seen.add(list_name)
        selected.append({
            "list_name": list_name,
            "list_id": str(item.get("list_id", "")).strip(),
            "display_name": str(item.get("display_name", "")).strip(),
            "source_name": str(item.get("source_name", "")).strip(),
            "selection": dict(item.get("selection", {})) if isinstance(item.get("selection"), dict) else {},
        })
    return selected


def merge_credentials(existing: dict | None, updates: dict | None) -> dict:
    current = normalize_credentials(existing)
    incoming = normalize_credentials(updates)

    def keep_secret(section: str, key: str) -> str:
        value = incoming[section][key]
        return value if value else current[section][key]

    return {
        "simkl": {
            "client_id": incoming["simkl"]["client_id"],
            "client_secret": keep_secret("simkl", "client_secret"),
            "v2_client_id": incoming["simkl"]["v2_client_id"] or current["simkl"]["v2_client_id"],
            "v2_client_secret": keep_secret("simkl", "v2_client_secret"),
            "access_token": keep_secret("simkl", "access_token"),
            "refresh_token": keep_secret("simkl", "refresh_token"),
            "access_token_expires_at": incoming["simkl"]["access_token_expires_at"] or current["simkl"]["access_token_expires_at"],
            "auth_version": incoming["simkl"]["auth_version"] if incoming["simkl"]["access_token"] or incoming["simkl"]["refresh_token"] else current["simkl"]["auth_version"],
            "selected_statuses": incoming["simkl"]["selected_statuses"],
        },
        "anilist": {
            "username": incoming["anilist"]["username"],
            "client_id": incoming["anilist"]["client_id"],
            "client_secret": keep_secret("anilist", "client_secret"),
            "access_token": keep_secret("anilist", "access_token"),
            "selected_statuses": incoming["anilist"]["selected_statuses"],
        },
        "trakt": {
            "client_id": incoming["trakt"]["client_id"],
            "client_secret": keep_secret("trakt", "client_secret"),
            "access_token": keep_secret("trakt", "access_token"),
            "refresh_token": keep_secret("trakt", "refresh_token"),
            "access_token_expires_at": incoming["trakt"]["access_token_expires_at"] or current["trakt"]["access_token_expires_at"],
            "username": incoming["trakt"]["username"],
            "sync_watchlist": incoming["trakt"]["sync_watchlist"],
            "sync_watchlist_movies": incoming["trakt"]["sync_watchlist_movies"],
            "sync_watchlist_shows": incoming["trakt"]["sync_watchlist_shows"],
            "sync_liked_lists": incoming["trakt"]["sync_liked_lists"],
            "default_catalogs_initialized": incoming["trakt"]["default_catalogs_initialized"],
            "selected_lists": incoming["trakt"]["selected_lists"],
        },
        "mdblist": {
            "api_key": keep_secret("mdblist", "api_key"),
            "client_id": incoming["mdblist"]["client_id"],
            "client_secret": keep_secret("mdblist", "client_secret"),
            "access_token": keep_secret("mdblist", "access_token"),
            "refresh_token": keep_secret("mdblist", "refresh_token"),
            "access_token_expires_at": incoming["mdblist"]["access_token_expires_at"] or current["mdblist"]["access_token_expires_at"],
            "selected_lists": incoming["mdblist"]["selected_lists"],
        },
        "pmdb": {
            "api_key": keep_secret("pmdb", "api_key"),
        },
        "tmdb": {
            "api_key": keep_secret("tmdb", "api_key"),
        },
    }


def _normalize_visibility(value: object, default: str) -> str:
    candidate = str(value or "").strip().lower()
    return candidate if candidate in ALLOWED_VISIBILITIES else default


def _normalize_activity_source(value: object, simkl_enabled: bool, trakt_enabled: bool) -> str:
    candidate = str(value or "").strip().lower()
    if candidate in ALLOWED_ACTIVITY_SOURCES:
        return candidate
    if simkl_enabled:
        return "simkl"
    if trakt_enabled:
        return "trakt"
    return "off"


def _normalize_resume_source(value: object, simkl_enabled: bool, trakt_enabled: bool) -> str:
    """Resolve the resume source, honouring an explicit "off".

    Both SIMKL and Trakt expose playback progress. An explicit "off" must stay
    off; only an unset value may fall back to a legacy provider boolean.
    """
    candidate = str(value or "").strip().lower()
    if candidate in {"simkl", "trakt"}:
        return candidate
    if candidate == "off":
        return "off"
    if simkl_enabled:
        return "simkl"
    return "trakt" if trakt_enabled else "off"


def _normalize_sync_pairs(raw: object) -> list[dict]:
    """Validate and normalize cross-service sync pair definitions.

    Invalid pairs are dropped rather than raising, so one malformed entry cannot
    make a profile unloadable. Pair ids are assigned when missing because the
    managed-key store is keyed on them.
    """
    from .config import SyncPair

    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen_ids: set[str] = set()
    for index, entry in enumerate(raw):
        try:
            pair = SyncPair.from_dict(entry)
        except (ValueError, TypeError) as exc:
            logger.warning("Dropping invalid sync pair at index %d: %s", index, exc)
            continue
        # Generated ids go through the same filter as supplied ones: source and
        # target are free text until an adapter is looked up by them.
        pair_id = pair.pair_id or SyncPair._clean_pair_id(
            f"{pair.source}-{pair.target}-{index + 1}"
        ) or f"pair-{index + 1}"
        # Duplicate ids would let two pairs share managed keys and delete each
        # other's items.
        while pair_id in seen_ids:
            pair_id = f"{pair_id}-{index + 1}"
        seen_ids.add(pair_id)
        pair.pair_id = pair_id
        normalized = pair.to_dict()
        if pair.source == "library" or pair.target == "library":
            normalized["enabled"] = False
            normalized["auto_sync"] = False
        # Dropped TV shows used to be grouped with collection statuses.  PMDB
        # now has a native dropped state, so retain the old collection route
        # while also enabling that state for existing PMDB-bound routes.
        source_lists = {str(key) for key in normalized.get("source_lists") or []}
        has_dropped_source = (
            (normalized["source"] == "simkl" and any(key.startswith("status:dropped:") for key in source_lists))
            or (normalized["source"] == "anilist" and "status:DROPPED" in source_lists)
        )
        if normalized["target"] in {"pmdb", "trakt"} and has_dropped_source:
            normalized["categories"] = list(dict.fromkeys([
                *(normalized.get("categories") or []), "dropped",
            ]))
        out.append(normalized)
    return out


def _static_list_sync_routes(pairs: list[dict], existing: object) -> list[dict]:
    """Return the safe List Sync view of legacy static-list pairs.

    A pair remains the execution object.  Keeping its id is intentional: the
    planner's baselines, captures, retries, tombstones, managed ownership and
    schedule are all keyed by that id.  This migration is therefore purely a
    presentation/model classification, never a destructive config rewrite.
    A named/custom/status-list source feeding a named destination is membership
    sync, regardless of which supported provider owns either end. Native
    account state (watchlist, collection, history and resume) stays in Normal
    Sync. This is classification only: pair ids and state keyed by them remain
    untouched.
    """
    previous_routes: dict[str, dict] = {}
    if isinstance(existing, list):
        for entry in existing:
            if isinstance(entry, dict) and str(entry.get("id") or "").strip():
                previous_routes[str(entry["id"])] = dict(entry)

    pairs_by_id = {str(pair.get("pair_id") or ""): pair for pair in pairs}
    # Routes authored in List Sync may use read-only semantic collections such
    # as AniList Planning or SIMKL Anime Plan to Watch.  Their backing pair is
    # still the executor, while this metadata keeps membership intent separate
    # from the generic pair editor.
    routes: list[dict] = [
        route for route_id, route in previous_routes.items()
        if route.get("managed_by_list_sync") and route_id in pairs_by_id
    ]
    route_ids = {str(route.get("id") or "") for route in routes}
    for pair in pairs:
        route_id = str(pair.get("pair_id") or "").strip()
        source = str(pair.get("source") or "").strip().lower()
        target = str(pair.get("target") or "").strip().lower()
        source_lists = [str(value).strip() for value in pair.get("source_lists") or [] if str(value).strip()]
        target_list = str(pair.get("target_list") or "").strip()
        categories = set(pair.get("categories") or [])
        explicit_list_source = bool(source_lists) and all(
            key.startswith(("list:", "custom:", "status:", "public:"))
            or (source == "pmdb" and key == "picks")
            for key in source_lists
        )
        if (
            not route_id
            or not explicit_list_source
            or not target_list.startswith("list:")
            or not categories
            or not categories.issubset({"watchlist", "collection", "dropped"})
        ):
            continue
        previous = previous_routes.get(route_id, {})
        # Preserve a user-facing name and any future List Sync fields already
        # stored by a newer app version; derive only missing identity fields.
        if route_id in route_ids:
            continue
        routes.append({
            **previous,
            "id": route_id,
            "name": str(previous.get("name") or pair.get("name") or f"{source.upper()} → {target.upper()}").strip(),
            "source": {"provider": source, "collection_type": "static_list", "collection_id": source_lists[0]},
            "destination": {"provider": target, "list_id": target_list},
            "mode": "two_way" if pair.get("mode") == "two_way" else "managed_sync",
            "pair_id": route_id,
            "managed_by_list_sync": True,
        })
    return routes


def _migrate_legacy_pipeline_pairs(credentials: dict, options: dict) -> dict:
    """Fold the former built-in PublicMetaDB pipeline into ordinary pairs.

    This runs once for stored profiles.  The old pipeline and pair runner used
    to execute independently, so merging its selections into an existing
    source -> PMDB pair preserves that combined intent without creating two
    jobs that race each other.
    """
    migrated = copy.deepcopy(options)
    pairs = list(migrated.get("sync_pairs") or [])
    interval = max(43200, int(migrated.get("interval_seconds") or 43200))
    removal_mode = "mirror" if migrated.get("remove_missing") else "additive"

    def add_or_merge(source: str, categories: list[str], source_lists: list[str], visibility: str) -> None:
        if not categories:
            return
        existing = next(
            (pair for pair in pairs if pair.get("source") == source and pair.get("target") == "pmdb"),
            None,
        )
        if existing is not None:
            existing["categories"] = list(dict.fromkeys([*(existing.get("categories") or []), *categories]))
            existing["source_lists"] = list(dict.fromkeys([*(existing.get("source_lists") or []), *source_lists]))
            return
        pairs.append({
            "pair_id": f"legacy-{source}-pmdb",
            "name": f"{source.upper() if source != 'anilist' else 'AniList'} → PublicMetaDB",
            "source": source,
            "target": "pmdb",
            "categories": categories,
            "source_lists": source_lists,
            "target_list": "",
            "removal_mode": removal_mode,
            "mode": "one_way",
            "enabled": True,
            "visibility": visibility,
            "auto_sync": bool(migrated.get("auto_sync", True)),
            "interval_seconds": interval,
        })

    simkl_lists: list[str] = []
    simkl_categories: list[str] = []
    for media_type, statuses in credentials["simkl"]["selected_statuses"].items():
        for status in statuses:
            simkl_lists.append(f"status:{status}:{media_type}")
            category = "watchlist" if status == "plantowatch" else (
                "dropped" if status == "dropped" else "collection"
            )
            if category not in simkl_categories:
                simkl_categories.append(category)
    if migrated.get("activity_history_source") == "simkl":
        simkl_categories.append("history")
    simkl_app = (get_simkl_v2_app_credentials(credentials)
                 if credentials["simkl"].get("auth_version") == "v2"
                 else get_oauth_app_credentials("simkl", credentials))
    if simkl_app["client_id"] and credentials["simkl"]["access_token"]:
        add_or_merge("simkl", simkl_categories, simkl_lists, migrated.get("simkl_visibility", "private"))

    anilist_lists = [f"status:{status}" for status in credentials["anilist"]["selected_statuses"]]
    anilist_categories: list[str] = []
    for status in credentials["anilist"]["selected_statuses"]:
        category = "watchlist" if status == "PLANNING" else (
            "dropped" if status == "DROPPED" else "collection"
        )
        if category not in anilist_categories:
            anilist_categories.append(category)
    if credentials["anilist"]["username"]:
        add_or_merge("anilist", anilist_categories, anilist_lists, migrated.get("anilist_visibility", "private"))

    trakt_lists = [
        f"list:{entry['user']}/{entry['slug']}"
        for entry in credentials["trakt"]["selected_lists"]
    ]
    trakt_categories: list[str] = []
    if credentials["trakt"].get("sync_watchlist_movies") or credentials["trakt"].get("sync_watchlist_shows"):
        trakt_lists.insert(0, "watchlist")
        trakt_categories.append("watchlist")
    if trakt_lists and "watchlist" not in trakt_categories:
        trakt_categories.append("watchlist")
    if migrated.get("activity_history_source") == "trakt":
        trakt_categories.append("history")
    if get_oauth_app_credentials("trakt", credentials)["client_id"] and credentials["trakt"]["access_token"]:
        add_or_merge("trakt", trakt_categories, trakt_lists, migrated.get("trakt_personal_visibility", "private"))

    mdblist_lists = [f"list:{entry['id']}" for entry in credentials["mdblist"]["selected_lists"]]
    if credentials["mdblist"].get("api_key") or credentials["mdblist"].get("access_token"):
        add_or_merge("mdblist", ["watchlist"] if mdblist_lists else [], mdblist_lists, migrated.get("mdblist_visibility", "public"))

    migrated["sync_pairs"] = _normalize_sync_pairs(pairs)
    # Prevent the retired schedulers from running the same work a second time.
    migrated["auto_sync"] = False
    migrated["auto_history_sync"] = False
    migrated["activity_history_source"] = "off"
    migrated["simkl_sync_watched_history"] = False
    migrated["trakt_sync_watched_history"] = False
    return migrated


def _coerce_int(value, fallback: int) -> int:
    """Best-effort int for a tolerated setting — a bad value falls back rather
    than refusing the whole save, since these are clamped anyway."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def normalize_profile_options(options: dict | None) -> dict:
    raw = options or {}
    interval_raw = raw.get("interval_seconds", DEFAULT_SYNC_INTERVAL_SECONDS)
    try:
        interval_seconds = int(interval_raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("Sync interval must be a whole number of seconds") from exc

    if interval_seconds < MIN_SYNC_INTERVAL_SECONDS:
        interval_seconds = MIN_SYNC_INTERVAL_SECONDS

    watched_interval_raw = raw.get("trakt_watched_history_interval_seconds", DEFAULT_WATCHED_HISTORY_INTERVAL_SECONDS)
    try:
        watched_history_interval_seconds = int(watched_interval_raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("Trakt watched history interval must be a whole number of seconds") from exc

    if watched_history_interval_seconds < MIN_WATCHED_HISTORY_INTERVAL_SECONDS:
        watched_history_interval_seconds = MIN_WATCHED_HISTORY_INTERVAL_SECONDS

    resume_interval_raw = raw.get("trakt_resume_progress_interval_seconds", DEFAULT_RESUME_SYNC_INTERVAL_SECONDS)
    try:
        resume_progress_interval_seconds = int(resume_interval_raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("Resume progress interval must be a whole number of seconds") from exc

    if resume_progress_interval_seconds < MIN_RESUME_SYNC_INTERVAL_SECONDS:
        resume_progress_interval_seconds = MIN_RESUME_SYNC_INTERVAL_SECONDS

    requested_types = raw.get("media_types", DEFAULT_MEDIA_TYPES)
    if not isinstance(requested_types, list):
        raise ValueError("Media types must be a list")

    media_types = []
    for media_type in requested_types:
        normalized = str(media_type).strip().lower()
        if normalized in ALLOWED_MEDIA_TYPES and normalized not in media_types:
            media_types.append(normalized)

    if not media_types:
        raise ValueError("Select at least one media type to sync")

    history_source = _normalize_activity_source(
        raw.get("activity_history_source"),
        bool(raw.get("simkl_sync_watched_history", False)),
        bool(raw.get("trakt_sync_watched_history", False)),
    )
    resume_source = _normalize_resume_source(
        raw.get("activity_resume_source"),
        bool(raw.get("simkl_sync_resume_progress", False)),
        bool(raw.get("trakt_sync_resume_progress", False)),
    )

    return {
        "remove_missing": bool(raw.get("remove_missing", False)),
        "delete_disabled_lists": bool(raw.get("delete_disabled_lists", False)),
        # Safety guard for sync pairs. On by default; the percentage is clamped
        # so a stored 0 or 900 cannot disable or trivialise the check.
        "guard_large_removals": bool(raw.get("guard_large_removals", True)),
        "guard_removal_percent": min(100, max(1, _coerce_int(raw.get("guard_removal_percent"), 20))),
        "conflict_policy": str(raw.get("conflict_policy") or "never").strip().lower()
        if str(raw.get("conflict_policy") or "never").strip().lower() in {"never", "newest", "simkl", "trakt", "pmdb"} else "never",
        "media_types": media_types,
        "auto_sync": bool(raw.get("auto_sync", True)),
        "interval_seconds": interval_seconds,
        "activity_history_source": history_source,
        "activity_resume_source": resume_source,
        "auto_history_sync": bool(raw.get("auto_history_sync", False)),
        "auto_resume_sync": bool(raw.get("auto_resume_sync", False)),
        "simkl_sync_watched_history": history_source == "simkl",
        "simkl_history_anime_only": bool(raw.get("simkl_history_anime_only", False)),
        # Re-read SIMKL's full watched state instead of only the date_from
        # window the cursor opens. Off by default: it is a whole-account read.
        "simkl_reconcile_watched_history": bool(raw.get("simkl_reconcile_watched_history", False)),
        "simkl_sync_resume_progress": resume_source == "simkl",
        "simkl_resume_use_next_up_fallback": bool(raw.get("simkl_resume_use_next_up_fallback", False)),
        "trakt_sync_watched_history": history_source == "trakt",
        "anilist_sync_watched_history": history_source == "anilist",
        "trakt_watched_history_interval_seconds": watched_history_interval_seconds,
        "trakt_sync_full_watch_counts": False,
        # Reconcile against Trakt's full /sync/watched state, not just the
        # play log the cursor walks forward. Off by default: it is a second
        # whole-account read per history run.
        "trakt_reconcile_watched_history": bool(raw.get("trakt_reconcile_watched_history", False)),
        "trakt_sync_resume_progress": resume_source == "trakt",
        "trakt_resume_progress_interval_seconds": resume_progress_interval_seconds,
        "simkl_visibility": _normalize_visibility(raw.get("simkl_visibility"), "private"),
        "anilist_visibility": _normalize_visibility(raw.get("anilist_visibility"), "private"),
        "trakt_personal_visibility": _normalize_visibility(raw.get("trakt_personal_visibility"), "private"),
        "trakt_public_visibility": _normalize_visibility(raw.get("trakt_public_visibility"), "public"),
        "mdblist_visibility": _normalize_visibility(raw.get("mdblist_visibility"), "public"),
        # New profiles created by the setup wizard opt out explicitly until
        # its final step.  Profiles from before the wizard therefore remain
        # complete and are never surprised by onboarding after an upgrade.
        "onboarding_completed": bool(raw.get("onboarding_completed", True)),
        "simkl_sync_to_pmdb_watchlist": bool(raw.get("simkl_sync_to_pmdb_watchlist", False)),
        "trakt_sync_to_pmdb_watchlist": bool(raw.get("trakt_sync_to_pmdb_watchlist", False)),
        "anilist_sync_to_pmdb_watchlist": bool(raw.get("anilist_sync_to_pmdb_watchlist", False)),
        "sync_rewatches": {
            key: isinstance(raw.get("sync_rewatches"), dict)
            and raw["sync_rewatches"].get(key) is True
            for key in ("trakt", "pmdb", "anilist", "mdblist")
        },
        "sync_pairs": _normalize_sync_pairs(raw.get("sync_pairs")),
        # Kept alongside (not instead of) sync_pairs while List Sync reuses the
        # established execution engine and its persisted safety state.
        "list_sync_routes": _static_list_sync_routes(
            _normalize_sync_pairs(raw.get("sync_pairs")), raw.get("list_sync_routes"),
        ),
    }


class ProfileStore:
    """JSON-backed profile storage with password authentication."""

    def __init__(self, path: str | Path):
        self._path = Path(path)
        self._cipher = CredentialCipher(self._path.parent)
        self._lock = threading.RLock()
        self._profiles: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        with self._lock:
            if self._path.exists():
                data = json.loads(self._path.read_text(encoding="utf-8"))
            else:
                data = {"profiles": {}}

            profiles: dict[str, dict] = {}
            changed = False
            for profile_id, raw_profile in data.get("profiles", {}).items():
                if not raw_profile.get("password_hash"):
                    continue
                try:
                    normalized_id = self._normalize_profile_id(profile_id)
                except ValueError:
                    continue
                hydrated = self._hydrate_profile(normalized_id, raw_profile)
                profiles[normalized_id] = hydrated
                if "credentials" in raw_profile and "credentials_encrypted" not in raw_profile:
                    changed = True
                if normalized_id != profile_id:
                    changed = True
                if int(raw_profile.get("options_version") or 0) != OPTIONS_SCHEMA_VERSION:
                    changed = True
                if int(raw_profile.get("pair_model_version") or 0) != PAIR_MODEL_VERSION:
                    changed = True
                if hydrated.get("options") != normalize_profile_options(raw_profile.get("options")):
                    changed = True
                # Persist rescheduled next_sync_at so restarts don't re-trigger immediately
                if hydrated.get("next_sync_at") != raw_profile.get("next_sync_at"):
                    changed = True
                if hydrated.get("next_history_sync_at") != raw_profile.get("next_history_sync_at"):
                    changed = True
                if hydrated.get("next_resume_sync_at") != raw_profile.get("next_resume_sync_at"):
                    changed = True

            self._profiles = profiles
            if changed:
                self._save_locked()

    def _hydrate_profile(self, profile_id: str, raw_profile: dict) -> dict:
        created_at = raw_profile.get("created_at") or utc_now_iso()
        credentials = self._load_credentials(raw_profile)
        options = normalize_profile_options(raw_profile.get("options"))
        if int(raw_profile.get("options_version") or 0) < 2:
            options["auto_history_sync"] = False
            options["auto_resume_sync"] = False
            options["activity_resume_source"] = "off"
            options["trakt_sync_resume_progress"] = False
            options["simkl_sync_resume_progress"] = False
        if int(raw_profile.get("pair_model_version") or 0) < PAIR_MODEL_VERSION:
            options = _migrate_legacy_pipeline_pairs(credentials, options)
        next_sync_at = raw_profile.get("next_sync_at")
        if not options["auto_sync"]:
            next_sync_at = None
        elif not next_sync_at or (parse_iso_datetime(next_sync_at) or utc_now()) <= utc_now():
            # Missing or past-due: schedule from now + interval instead of firing immediately
            next_sync_at = self._next_sync_iso(options["interval_seconds"], profile_id)
        next_resume_sync_at = raw_profile.get("next_resume_sync_at")
        if not options.get("auto_resume_sync", False) or options["activity_resume_source"] == "off":
            next_resume_sync_at = None
        elif not next_resume_sync_at or (parse_iso_datetime(next_resume_sync_at) or utc_now()) <= utc_now():
            next_resume_sync_at = self._next_resume_sync_iso(
                options["trakt_resume_progress_interval_seconds"], profile_id
            )
        next_history_sync_at = raw_profile.get("next_history_sync_at")
        if not options.get("auto_history_sync", False) or options["activity_history_source"] == "off":
            next_history_sync_at = None
        elif not next_history_sync_at or (parse_iso_datetime(next_history_sync_at) or utc_now()) <= utc_now():
            next_history_sync_at = self._next_history_sync_iso(
                options["trakt_watched_history_interval_seconds"], profile_id
            )
        raw_pair_schedule = raw_profile.get("pair_sync_schedule")
        raw_pair_schedule = raw_pair_schedule if isinstance(raw_pair_schedule, dict) else {}
        pair_sync_schedule: dict[str, dict] = {}
        for pair in options.get("sync_pairs", []):
            pair_id = str(pair.get("pair_id") or "")
            if not pair_id or not pair.get("enabled", True) or not pair.get("auto_sync", False):
                continue
            previous = raw_pair_schedule.get(pair_id) if isinstance(raw_pair_schedule.get(pair_id), dict) else {}
            next_at = previous.get("next_sync_at")
            if not next_at or (parse_iso_datetime(next_at) or utc_now()) <= utc_now():
                next_at = self._next_pair_sync_iso(pair["interval_seconds"], profile_id, pair_id)
            pair_sync_schedule[pair_id] = {
                "last_sync_at": previous.get("last_sync_at"),
                "next_sync_at": next_at,
            }

        return {
            "profile_id": profile_id,
            "password_hash": raw_profile["password_hash"],
            "credentials": credentials,
            "options": options,
            "created_at": created_at,
            "updated_at": raw_profile.get("updated_at") or created_at,
            "last_sync": raw_profile.get("last_sync"),
            "last_results": list(raw_profile.get("last_results", [])),
            "sync_live_results": list(raw_profile.get("sync_live_results", [])),
            "sync_running": False,
            "sync_cancel_requested": False,
            "sync_error": raw_profile.get("sync_error"),
            "sync_status": raw_profile.get("sync_status") or "Idle",
            "sync_started_at": raw_profile.get("sync_started_at"),
            "sync_updated_at": raw_profile.get("sync_updated_at"),
            "history": list(raw_profile.get("history", []))[:MAX_HISTORY_ITEMS],
            "next_sync_at": next_sync_at,
            "last_history_sync": raw_profile.get("last_history_sync"),
            "next_history_sync_at": next_history_sync_at,
            "last_resume_sync": raw_profile.get("last_resume_sync"),
            "next_resume_sync_at": next_resume_sync_at,
            "activity_results": _normalize_activity_results(raw_profile.get("activity_results")),
            "activity_state": _normalize_activity_state(raw_profile.get("activity_state")),
            "managed_lists": _normalize_managed_lists(raw_profile.get("managed_lists", [])),
            "last_pair_results": _redact_secret_urls(copy.deepcopy(raw_profile.get("last_pair_results", {}))) if isinstance(raw_profile.get("last_pair_results"), dict) else {},
            "pair_sync_schedule": pair_sync_schedule,
            "anime_manual_overrides": copy.deepcopy(raw_profile.get("anime_manual_overrides", {})) if isinstance(raw_profile.get("anime_manual_overrides"), dict) else {},
            "anime_negative_overrides": copy.deepcopy(raw_profile.get("anime_negative_overrides", {})) if isinstance(raw_profile.get("anime_negative_overrides"), dict) else {},
            "anime_review_decisions": copy.deepcopy(raw_profile.get("anime_review_decisions", {})) if isinstance(raw_profile.get("anime_review_decisions"), dict) else {},
            "last_sync_job_snapshot": _normalize_sync_job_snapshot(raw_profile.get("last_sync_job_snapshot")),
            "sync_job_id": str(raw_profile.get("sync_job_id", "") or "").strip(),
            "unresolved_items": copy.deepcopy(raw_profile.get("unresolved_items", [])) if isinstance(raw_profile.get("unresolved_items"), list) else [],
            "sync_runs_detailed": _normalize_detailed_runs(raw_profile.get("sync_runs_detailed")),
            "list_state": _normalize_list_state(raw_profile.get("list_state")),
            "resolution_cache": copy.deepcopy(raw_profile.get("resolution_cache", {})) if isinstance(raw_profile.get("resolution_cache"), dict) else {},
            "failed_resolution_cache": copy.deepcopy(raw_profile.get("failed_resolution_cache", {})) if isinstance(raw_profile.get("failed_resolution_cache"), dict) else {},
            "manual_resolution_cache": copy.deepcopy(raw_profile.get("manual_resolution_cache", {})) if isinstance(raw_profile.get("manual_resolution_cache"), dict) else {},
            "manual_list_additions": copy.deepcopy(raw_profile.get("manual_list_additions", {})) if isinstance(raw_profile.get("manual_list_additions"), dict) else {},
            "connection_health": _normalize_connection_health(raw_profile.get("connection_health")),
            "notification_channels": self._cipher.decrypt(raw_profile["notification_channels_encrypted"])
            if str(raw_profile.get("notification_channels_encrypted") or "").strip() else {},
            "item_activity": copy.deepcopy(raw_profile.get("item_activity", [])) if isinstance(raw_profile.get("item_activity"), list) else [],
            "conflicts": copy.deepcopy(raw_profile.get("conflicts", [])) if isinstance(raw_profile.get("conflicts"), list) else [],
            "change_snapshots": copy.deepcopy(raw_profile.get("change_snapshots", [])) if isinstance(raw_profile.get("change_snapshots"), list) else [],
        }

    def _save_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "profiles": {
                profile_id: self._serialize_profile(profile)
                for profile_id, profile in self._profiles.items()
            }
        }
        tmp_path = self._path.with_suffix(f"{self._path.suffix}.tmp")
        tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        tmp_path.replace(self._path)

    def _serialize_profile(self, profile: dict) -> dict:
        return {
            "password_hash": profile["password_hash"],
            "credentials_encrypted": self._cipher.encrypt(profile["credentials"]),
            "options_version": OPTIONS_SCHEMA_VERSION,
            "pair_model_version": PAIR_MODEL_VERSION,
            "options": copy.deepcopy(profile["options"]),
            "created_at": profile.get("created_at"),
            "updated_at": profile.get("updated_at"),
            "last_sync": profile.get("last_sync"),
            "last_results": copy.deepcopy(profile.get("last_results", [])),
            "sync_live_results": copy.deepcopy(profile.get("sync_live_results", [])),
            "sync_error": profile.get("sync_error"),
            "sync_status": profile.get("sync_status"),
            "sync_started_at": profile.get("sync_started_at"),
            "sync_updated_at": profile.get("sync_updated_at"),
            "sync_cancel_requested": bool(profile.get("sync_cancel_requested")),
            "history": copy.deepcopy(profile.get("history", []))[:MAX_HISTORY_ITEMS],
            "next_sync_at": profile.get("next_sync_at"),
            "last_history_sync": profile.get("last_history_sync"),
            "next_history_sync_at": profile.get("next_history_sync_at"),
            "last_resume_sync": profile.get("last_resume_sync"),
            "next_resume_sync_at": profile.get("next_resume_sync_at"),
            "activity_results": copy.deepcopy(profile.get("activity_results", {})),
            "activity_state": copy.deepcopy(profile.get("activity_state", {})),
            "managed_lists": copy.deepcopy(profile.get("managed_lists", [])),
            "last_pair_results": _redact_secret_urls(copy.deepcopy(profile.get("last_pair_results", {}))),
            "pair_sync_schedule": copy.deepcopy(profile.get("pair_sync_schedule", {})),
            "anime_manual_overrides": copy.deepcopy(profile.get("anime_manual_overrides", {})),
            "anime_negative_overrides": copy.deepcopy(profile.get("anime_negative_overrides", {})),
            "anime_review_decisions": copy.deepcopy(profile.get("anime_review_decisions", {})),
            "last_sync_job_snapshot": copy.deepcopy(profile.get("last_sync_job_snapshot", {})),
            "sync_job_id": profile.get("sync_job_id"),
            "unresolved_items": copy.deepcopy(profile.get("unresolved_items", [])),
            "sync_runs_detailed": copy.deepcopy(profile.get("sync_runs_detailed", []))[:MAX_DETAILED_RUNS],
            "list_state": copy.deepcopy(profile.get("list_state", {})),
            "resolution_cache": copy.deepcopy(profile.get("resolution_cache", {})),
            "failed_resolution_cache": copy.deepcopy(profile.get("failed_resolution_cache", {})),
            "manual_resolution_cache": copy.deepcopy(profile.get("manual_resolution_cache", {})),
            "manual_list_additions": copy.deepcopy(profile.get("manual_list_additions", {})),
            "connection_health": _normalize_connection_health(profile.get("connection_health")),
            "notification_channels_encrypted": self._cipher.encrypt(profile.get("notification_channels") or {}),
            "item_activity": copy.deepcopy(profile.get("item_activity", []))[:1000],
            "conflicts": copy.deepcopy(profile.get("conflicts", []))[:250],
            "change_snapshots": copy.deepcopy(profile.get("change_snapshots", []))[:25],
        }

    def _load_credentials(self, raw_profile: dict) -> dict:
        encrypted = str(raw_profile.get("credentials_encrypted", "")).strip()
        if encrypted:
            return normalize_credentials(self._cipher.decrypt(encrypted))
        return normalize_credentials(raw_profile.get("credentials"))

    @staticmethod
    def _normalize_profile_id(profile_id: str) -> str:
        try:
            return str(uuid.UUID(str(profile_id).strip()))
        except (ValueError, AttributeError, TypeError) as exc:
            raise ValueError("Invalid profile UUID") from exc

    @staticmethod
    def _schedule_jitter_seconds(profile_id: str, label: str, max_seconds: int) -> int:
        if max_seconds <= 0:
            return 0
        seed = f"{profile_id}:{label}".encode("utf-8")
        digest = hashlib.sha256(seed).digest()
        return int.from_bytes(digest[:4], "big") % (max_seconds + 1)

    @classmethod
    def _next_sync_iso(cls, interval_seconds: int, profile_id: str = "") -> str:
        jitter = cls._schedule_jitter_seconds(profile_id, "lists", LIST_SYNC_JITTER_SECONDS) if profile_id else 0
        return (utc_now() + timedelta(seconds=interval_seconds + jitter)).isoformat()

    @classmethod
    def _next_resume_sync_iso(cls, interval_seconds: int, profile_id: str = "") -> str:
        jitter = cls._schedule_jitter_seconds(profile_id, "resume", RESUME_SYNC_JITTER_SECONDS) if profile_id else 0
        return (utc_now() + timedelta(seconds=interval_seconds + jitter)).isoformat()

    @classmethod
    def _next_history_sync_iso(cls, interval_seconds: int, profile_id: str = "") -> str:
        jitter = cls._schedule_jitter_seconds(profile_id, "history", HISTORY_SYNC_JITTER_SECONDS) if profile_id else 0
        return (utc_now() + timedelta(seconds=interval_seconds + jitter)).isoformat()

    @classmethod
    def _next_pair_sync_iso(cls, interval_seconds: int, profile_id: str, pair_id: str) -> str:
        jitter = cls._schedule_jitter_seconds(profile_id, f"pair:{pair_id}", PAIR_SYNC_JITTER_SECONDS)
        return (utc_now() + timedelta(seconds=max(43200, int(interval_seconds)) + jitter)).isoformat()

    @staticmethod
    def _normalize_sync_modes(sync_modes: dict | None) -> dict[str, bool]:
        raw = sync_modes or {}
        return {
            "lists": bool(raw.get("lists", True)),
            "history": bool(raw.get("history", False)),
            "resume": bool(raw.get("resume", False)),
            "pairs": bool(raw.get("pairs", False)),
            "pair_ids": [str(value) for value in (raw.get("pair_ids") or []) if str(value)],
        }

    def _apply_next_run_schedule(self, profile: dict, sync_modes: dict[str, bool], dry_run: bool) -> None:
        if dry_run:
            return
        options = profile.get("options", {})
        auto_sync = bool(options.get("auto_sync", True))
        auto_history_sync = bool(options.get("auto_history_sync", False))
        auto_resume_sync = bool(options.get("auto_resume_sync", False))
        if sync_modes["lists"]:
            profile["last_sync"] = utc_now_iso()
            profile["next_sync_at"] = self._next_sync_iso(options["interval_seconds"], profile.get("profile_id", "")) if auto_sync else None
        elif sync_modes.get("pairs"):
            # This is the dashboard timestamp for whichever result set ran
            # latest, including pair-only jobs.
            profile["last_sync"] = utc_now_iso()
        if sync_modes["history"]:
            profile["last_history_sync"] = utc_now_iso()
            if auto_history_sync and options.get("activity_history_source") != "off":
                profile["next_history_sync_at"] = self._next_history_sync_iso(
                    options["trakt_watched_history_interval_seconds"], profile.get("profile_id", "")
                )
            else:
                profile["next_history_sync_at"] = None
        if sync_modes["resume"]:
            profile["last_resume_sync"] = utc_now_iso()
            if auto_resume_sync and options.get("activity_resume_source") != "off":
                profile["next_resume_sync_at"] = self._next_resume_sync_iso(
                    options["trakt_resume_progress_interval_seconds"], profile.get("profile_id", "")
                )
            else:
                profile["next_resume_sync_at"] = None
        if sync_modes.get("pairs"):
            schedule = dict(profile.get("pair_sync_schedule") or {})
            pairs = {str(pair.get("pair_id")): pair for pair in options.get("sync_pairs", [])}
            now = utc_now_iso()
            for pair_id in sync_modes.get("pair_ids") or []:
                pair = pairs.get(pair_id)
                if not pair or not pair.get("enabled", True) or not pair.get("auto_sync", False):
                    schedule.pop(pair_id, None)
                    continue
                schedule[pair_id] = {
                    "last_sync_at": now,
                    "next_sync_at": self._next_pair_sync_iso(
                        pair.get("interval_seconds", 43200), profile.get("profile_id", ""), pair_id,
                    ),
                }
            profile["pair_sync_schedule"] = schedule

    @staticmethod
    def _append_history_entry(
        profile: dict,
        timestamp: str,
        dry_run: bool,
        results: list[dict] | None = None,
        status: str = "completed",
        error_message: str = "",
        run_id: str = "",
    ) -> None:
        # Drop the dry_run_preview items from history — it's only useful on the
        # most recent last_results, and keeping it in N history entries bloats
        # profiles.json without adding value.
        _RESUME_NAMES = {"resume progress", "trakt resume progress"}
        trimmed_results = []
        for row in results or []:
            if not isinstance(row, dict):
                continue
            display = str(row.get("display_name") or row.get("list_name") or "").strip().lower()
            if display in _RESUME_NAMES:
                continue
            if "dry_run_preview" in row:
                row = {k: v for k, v in row.items() if k != "dry_run_preview"}
            trimmed_results.append(copy.deepcopy(row))
        history_entry = {
            "timestamp": timestamp,
            "dry_run": dry_run,
            "results": trimmed_results,
            "status": str(status or "completed"),
        }
        if run_id:
            history_entry["run_id"] = str(run_id)
        if error_message:
            history_entry["error_message"] = str(error_message)
        profile["history"].insert(0, history_entry)
        profile["history"] = profile["history"][:MAX_HISTORY_ITEMS]

    @staticmethod
    def _append_detailed_run(
        profile: dict,
        run_id: str,
        timestamp: str,
        dry_run: bool,
        sync_modes: dict[str, bool],
        status: str,
        rows: list[dict] | None = None,
        error_message: str = "",
    ) -> None:
        entry = {
            "run_id": str(run_id or "").strip(),
            "timestamp": timestamp,
            "dry_run": bool(dry_run),
            "status": str(status or "completed"),
            "sync_modes": copy.deepcopy(sync_modes or {}),
            "rows": copy.deepcopy(rows or []),
            "totals": _result_totals(rows or []),
        }
        if error_message:
            entry["error_message"] = str(error_message)
        profile["sync_runs_detailed"] = [entry] + list(profile.get("sync_runs_detailed", []))
        profile["sync_runs_detailed"] = profile["sync_runs_detailed"][:MAX_DETAILED_RUNS]

    @staticmethod
    def _apply_list_state_updates(profile: dict, rows: list[dict] | None, dry_run: bool) -> None:
        if dry_run:
            return
        current = _normalize_list_state(profile.get("list_state"))
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            row_key = str(row.get("row_key", "") or "").strip()
            row_state = row.get("row_state")
            if row_key and isinstance(row_state, dict):
                current[row_key] = {
                    "fingerprint": str(row_state.get("fingerprint", "") or "").strip(),
                    "activities_ts": str(row_state.get("activities_ts", "") or "").strip(),
                    "updated_at": str(row_state.get("updated_at", "") or "").strip(),
                    "item_count": int(row_state.get("item_count") or 0),
                    "last_resolved_count": int(row_state.get("last_resolved_count") or 0),
                    "write_keys": sorted({str(key) for key in (row_state.get("write_keys") or []) if key}) if isinstance(row_state.get("write_keys"), list) else [],
                }
        profile["list_state"] = current

    @staticmethod
    def _patch_resolved_stats(profile: dict, resolved_item: dict) -> None:
        """Decrement items_skipped_unresolved and increment items_resolved/items_added
        in the matching last_results row so the dashboard stats update immediately."""
        list_name = str(resolved_item.get("list_name") or "").strip()
        for row in profile.get("last_results", []):
            if not isinstance(row, dict):
                continue
            if list_name and str(row.get("list_name", "")).strip() != list_name:
                continue
            # Only patch the first matching row (or the only row if no list_name).
            unresolved = int(row.get("items_skipped_unresolved") or 0)
            if unresolved > 0:
                row["items_skipped_unresolved"] = unresolved - 1
            row["items_resolved"] = int(row.get("items_resolved") or 0) + 1
            row["items_added"] = int(row.get("items_added") or 0) + 1
            break

    @staticmethod
    def _replace_unresolved_items(profile: dict, results: list[dict]) -> None:
        """Replace the stored unresolved snapshot from the latest list sync.

        Items whose cache_key the user has already manually resolved are never
        re-added, even if the sync couldn't resolve them for some reason.
        """
        manually_resolved: set[str] = set(
            (profile.get("manual_resolution_cache") or {}).keys()
        )
        by_key: dict[str, dict] = {}
        for row in results:
            for item in row.get("unresolved_items", []):
                if not isinstance(item, dict):
                    continue
                key = item.get("cache_key")
                if key and key not in manually_resolved:
                    by_key[key] = item
        profile["unresolved_items"] = list(by_key.values())

    @staticmethod
    def _active_unresolved_counts(unresolved_items: list[dict]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in unresolved_items:
            if not isinstance(item, dict):
                continue
            list_name = str(item.get("list_name") or "").strip()
            if not list_name:
                continue
            counts[list_name] = counts.get(list_name, 0) + 1
        return counts

    @classmethod
    def _with_active_unresolved_counts(cls, rows: list[dict], unresolved_items: list[dict]) -> list[dict]:
        counts = cls._active_unresolved_counts(unresolved_items)
        normalized_rows: list[dict] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            next_row = copy.deepcopy(row)
            list_name = str(next_row.get("list_name") or "").strip()
            if list_name:
                next_row["items_skipped_unresolved"] = counts.get(list_name, 0)
            normalized_rows.append(next_row)
        return normalized_rows

    @staticmethod
    def _merge_activity_results(profile: dict, results: list[dict], timestamp: str) -> None:
        merged = copy.deepcopy(profile.get("activity_results", {}))
        state = _normalize_activity_state(profile.get("activity_state"))
        for row in results:
            key = ACTIVITY_RESULT_NAMES.get(str(row.get("display_name", "")).strip())
            if not key:
                continue
            merged[key] = {
                "timestamp": timestamp,
                "row": copy.deepcopy(row),
            }
            if key == "watch_history":
                source_name = str(row.get("source_name", "")).strip().lower()
                history_cursor = str(row.get("history_cursor", "") or "").strip()
                if history_cursor:
                    if "simkl" in source_name:
                        state["simkl_history_cursor"] = history_cursor
                    if "trakt" in source_name:
                        state["trakt_history_cursor"] = history_cursor
            # Persist source freshness timestamps regardless of the result type —
            # any row from a source may carry an updated activities_ts.
            source_name = str(row.get("source_name", "")).strip().lower()
            activities_ts = str(row.get("activities_ts", "") or "").strip()
            if activities_ts:
                if "simkl" in source_name:
                    state["simkl_activities_ts"] = activities_ts
                if "trakt" in source_name:
                    state["trakt_activities_ts"] = activities_ts
            # Persist watchlist managed keys so the next sync can distinguish
            # SyncMeta-added entries from manually-added ones.
            if str(row.get("display_name", "")).strip() == "PMDB Watchlist":
                synced_keys = row.get("synced_keys")
                if isinstance(synced_keys, list):
                    state["pmdb_watchlist_managed_keys"] = sorted({str(k) for k in synced_keys if k})
        profile["activity_results"] = merged
        profile["activity_state"] = state

    def _public_profile(self, profile: dict, include_credentials: bool = False) -> dict:
        # Read-only: this is only counted and aggregated below, never returned
        # (the UI fetches the items themselves from /unresolved). The list is
        # unbounded — one entry per unresolvable item — and this runs on every
        # status poll under the store lock, so copying it is pure overhead.
        unresolved_items = profile.get("unresolved_items", []) or []
        result = {
            "profile_id": profile["profile_id"],
            "created_at": profile.get("created_at"),
            "updated_at": profile.get("updated_at"),
            "last_sync": profile.get("last_sync"),
            "last_results": self._with_active_unresolved_counts(
                profile.get("last_results", []),
                unresolved_items,
            ),
            "sync_live_results": copy.deepcopy(profile.get("sync_live_results", [])),
            "sync_running": bool(profile.get("sync_running")),
            "sync_cancel_requested": bool(profile.get("sync_cancel_requested")),
            "sync_error": profile.get("sync_error"),
            "sync_status": profile.get("sync_status"),
            "sync_started_at": profile.get("sync_started_at"),
            "sync_updated_at": profile.get("sync_updated_at"),
            "history": copy.deepcopy(profile.get("history", [])),
            "next_sync_at": profile.get("next_sync_at"),
            "last_history_sync": profile.get("last_history_sync"),
            "next_history_sync_at": profile.get("next_history_sync_at"),
            "last_resume_sync": profile.get("last_resume_sync"),
            "next_resume_sync_at": profile.get("next_resume_sync_at"),
            "activity_results": copy.deepcopy(profile.get("activity_results", {})),
            "activity_state": _public_activity_state(profile.get("activity_state")),
            "options": copy.deepcopy(profile.get("options", {})),
            "last_pair_results": _redact_secret_urls(copy.deepcopy(profile.get("last_pair_results", {}))),
            "pair_sync_schedule": copy.deepcopy(profile.get("pair_sync_schedule", {})),
            "last_sync_job_snapshot": copy.deepcopy(profile.get("last_sync_job_snapshot", {})),
            "sync_job_id": profile.get("sync_job_id"),
            "latest_run_id": str(profile.get("sync_runs_detailed", [{}])[0].get("run_id", "") if profile.get("sync_runs_detailed") else ""),
            "anime_review_summary": {
                "manual_overrides": len(profile.get("anime_manual_overrides", {})),
                "reviewed": len(profile.get("anime_review_decisions", {})),
                "unresolved_anime": len([
                    item for item in unresolved_items
                    if str(item.get("simkl_type", "")).strip().lower() == "anime"
                ]),
                "ambiguous_anime": len([
                    item for item in unresolved_items
                    if str(item.get("simkl_type", "")).strip().lower() == "anime"
                    and str(item.get("match_confidence", "")).strip().lower() == "ambiguous"
                ]),
                "remapped_anime": len([
                    row for row in profile.get("last_results", [])
                    if isinstance(row, dict) and int((row.get("match_breakdown") or {}).get("root_series", 0) or 0) > 0
                ]),
            },
            "connection_health": _normalize_connection_health(profile.get("connection_health")),
            "notification_channels": {
                key: {
                    "enabled": bool((channel or {}).get("enabled")),
                    "events": list((channel or {}).get("events") or []),
                    "server_url": str((channel or {}).get("server_url") or ""),
                    "topic": str((channel or {}).get("topic") or ""),
                    "configured": bool((channel or {}).get("url") or (channel or {}).get("server_url")),
                    "secret_saved": bool((channel or {}).get("url") or (channel or {}).get("token")),
                }
                for key, channel in (profile.get("notification_channels") or {}).items()
            },
        }
        if include_credentials:
            result["credentials"] = public_credentials(profile.get("credentials", {}))
        return result

    def get_site_stats(self) -> dict:
        with self._lock:
            now = utc_now()
            cutoff_24h = now - timedelta(hours=24)
            source_usage = {"simkl": 0, "anilist": 0, "trakt": 0, "mdblist": 0}
            totals = {
                "profiles": len(self._profiles),
                "profiles_with_sync": 0,
                "profiles_syncing_now": 0,
                "managed_lists": 0,
                "current_synced_lists": 0,
                "sync_runs": 0,
            }
            current_totals = _result_totals([])
            last_24h = {
                "sync_runs": 0,
                "dry_runs": 0,
                "completed_runs": 0,
                "failed_runs": 0,
                "stopped_runs": 0,
                "lists": 0,
                "fetched": 0,
                "resolved": 0,
                "added": 0,
                "removed": 0,
                "duplicates": 0,
                "unresolved": 0,
                "errors": 0,
            }
            for profile in self._profiles.values():
                if profile.get("last_sync"):
                    totals["profiles_with_sync"] += 1
                if profile.get("sync_running"):
                    totals["profiles_syncing_now"] += 1
                totals["managed_lists"] += len(profile.get("managed_lists", []))
                profile_current_totals = _result_totals(profile.get("last_results", []))
                totals["current_synced_lists"] += profile_current_totals["lists"]
                for key in ["fetched", "resolved", "added", "removed", "duplicates", "unresolved", "errors"]:
                    current_totals[key] += profile_current_totals[key]

                for source in _configured_sources_for_profile(profile):
                    source_usage[source] += 1

                for entry in profile.get("history", []):
                    if not isinstance(entry, dict):
                        continue
                    totals["sync_runs"] += 1
                    timestamp = parse_iso_datetime(entry.get("timestamp"))
                    entry_totals = _result_totals(entry.get("results", []))
                    status = str(entry.get("status", "completed") or "completed").strip().lower()
                    if timestamp is None or timestamp < cutoff_24h:
                        continue
                    last_24h["sync_runs"] += 1
                    last_24h["dry_runs"] += int(bool(entry.get("dry_run", False)))
                    if status == "failed":
                        last_24h["failed_runs"] += 1
                    elif status == "stopped":
                        last_24h["stopped_runs"] += 1
                    else:
                        last_24h["completed_runs"] += 1
                    for key in ["lists", "fetched", "resolved", "added", "removed", "duplicates", "unresolved", "errors"]:
                        last_24h[key] += entry_totals[key]
                    if entry.get("error_message"):
                        last_24h["errors"] += 1

            return {
                "generated_at": now.isoformat(),
                "totals": {
                    **totals,
                    "current_items_fetched": current_totals["fetched"],
                    "current_items_resolved": current_totals["resolved"],
                    "current_items_added": current_totals["added"],
                    "current_items_removed": current_totals["removed"],
                    "current_items_unresolved": current_totals["unresolved"],
                    "current_errors": current_totals["errors"],
                },
                "last_24h": last_24h,
                "source_usage": source_usage,
            }

    def create_profile(self, password: str, credentials: dict, options: dict) -> dict:
        if not password:
            raise ValueError("Profile password is required")

        normalized_credentials = normalize_credentials(credentials)
        normalized_options = normalize_profile_options(options)
        profile_id = str(uuid.uuid4())
        now = utc_now_iso()
        profile = {
            "profile_id": profile_id,
            "password_hash": generate_password_hash(password, method="pbkdf2:sha256", salt_length=16),
            "credentials": normalized_credentials,
            "options": normalized_options,
            "created_at": now,
            "updated_at": now,
            "last_sync": None,
            "last_results": [],
            "sync_live_results": [],
            "sync_running": False,
            "sync_cancel_requested": False,
            "sync_error": None,
            "sync_status": "Idle",
            "sync_started_at": None,
            "sync_updated_at": None,
            "history": [],
            "next_sync_at": (
                self._next_sync_iso(normalized_options["interval_seconds"], profile_id)
                if normalized_options["auto_sync"]
                else None
            ),
            "last_history_sync": None,
            "next_history_sync_at": (
                self._next_history_sync_iso(normalized_options["trakt_watched_history_interval_seconds"], profile_id)
                if normalized_options.get("auto_history_sync") and normalized_options["activity_history_source"] != "off"
                else None
            ),
            "last_resume_sync": None,
            "next_resume_sync_at": (
                self._next_resume_sync_iso(normalized_options["trakt_resume_progress_interval_seconds"], profile_id)
                if normalized_options.get("auto_resume_sync") and normalized_options["activity_resume_source"] != "off"
                else None
            ),
            "activity_results": {},
            "activity_state": _normalize_activity_state(None),
            "managed_lists": [],
            "last_pair_results": {},
            "pair_sync_schedule": {
                pair["pair_id"]: {
                    "last_sync_at": None,
                    "next_sync_at": self._next_pair_sync_iso(
                        pair["interval_seconds"], profile_id, pair["pair_id"],
                    ),
                }
                for pair in normalized_options.get("sync_pairs", [])
                if pair.get("enabled", True) and pair.get("auto_sync", False)
            },
            "anime_manual_overrides": {},
            "anime_negative_overrides": {},
            "anime_review_decisions": {},
            "last_sync_job_snapshot": _normalize_sync_job_snapshot(None),
            "sync_job_id": "",
            "unresolved_items": [],
            "sync_runs_detailed": [],
            "list_state": {},
            "resolution_cache": {},
            "failed_resolution_cache": {},
            "manual_resolution_cache": {},
            "manual_list_additions": {},
            "connection_health": {},
            "notification_channels": {},
            "item_activity": [],
            "conflicts": [],
            "change_snapshots": [],
        }

        with self._lock:
            self._profiles[profile_id] = profile
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    def get_profile(self, profile_id: str, password: str, include_credentials: bool = True) -> dict:
        with self._lock:
            profile = self._authenticate_locked(profile_id, password)
            return self._public_profile(profile, include_credentials=include_credentials)

    def get_profile_by_id(self, profile_id: str, include_credentials: bool = True) -> dict:
        with self._lock:
            profile = self._get_profile_locked(profile_id)
            return self._public_profile(profile, include_credentials=include_credentials)

    def get_private_profile_by_id(self, profile_id: str) -> dict:
        with self._lock:
            return copy.deepcopy(self._get_profile_locked(profile_id))

    def get_readiness_context(self, profile_id: str) -> dict:
        """Copy only the fields needed to build dashboard connection readiness.

        A full private-profile copy also includes large resolution caches,
        unresolved items and run records. Status polling needs none of them.
        """
        with self._lock:
            profile = self._get_profile_locked(profile_id)
            activity = profile.get("activity_state") or {}
            return {
                "profile_id": profile["profile_id"],
                "credentials": copy.deepcopy(profile.get("credentials") or {}),
                "options": copy.deepcopy(profile.get("options") or {}),
                "activity_state": {
                    key: copy.deepcopy(activity[key])
                    for key in (
                        "simkl_history_cursor", "trakt_history_cursor",
                        "simkl_activities_ts", "trakt_activities_ts",
                        "pmdb_watchlist_managed_keys",
                    ) if key in activity
                },
                "connection_health": copy.deepcopy(profile.get("connection_health") or {}),
            }

    def update_simkl_auth(self, profile_id: str, *, access_token: str,
                          refresh_token: str, access_token_expires_at: str,
                          auth_version: str = "v2", v2_client_id: str = "",
                          v2_client_secret: str = "", selected_statuses: dict | None = None) -> None:
        """Persist a V2 token rotation without touching profile options/pairs."""
        with self._lock:
            profile = self._get_profile_locked(profile_id)
            credentials = normalize_credentials(profile.get("credentials"))
            credentials["simkl"].update({
                "access_token": str(access_token or "").strip(),
                "refresh_token": str(refresh_token or "").strip(),
                "access_token_expires_at": str(access_token_expires_at or "").strip(),
                "auth_version": "v2" if auth_version == "v2" else "v1",
            })
            if v2_client_id:
                credentials["simkl"]["v2_client_id"] = str(v2_client_id).strip()
            if v2_client_secret:
                credentials["simkl"]["v2_client_secret"] = str(v2_client_secret).strip()
            # Device authentication is a save boundary.  Persist the status
            # choices the user just made with the connection, so a V2 reconnect
            # cannot leave Movies only in the browser draft.
            if selected_statuses is not None:
                credentials["simkl"]["selected_statuses"] = _normalize_simkl_selected_statuses(selected_statuses)
            profile["credentials"] = credentials
            profile["updated_at"] = utc_now_iso()
            self._save_locked()

    def update_profile(self, profile_id: str, password: str, credentials: dict, options: dict) -> dict:
        normalized_options = normalize_profile_options(options)
        # See update_profile_by_id: an options payload that omits sync_pairs is
        # a settings-form save, not a request to delete every pair.
        keeps_existing_pairs = "sync_pairs" not in (options or {})

        with self._lock:
            profile = self._authenticate_locked(profile_id, password)
            if keeps_existing_pairs:
                normalized_options["sync_pairs"] = list(
                    (profile.get("options") or {}).get("sync_pairs") or []
                )
                normalized_options["list_sync_routes"] = _static_list_sync_routes(
                    normalized_options["sync_pairs"],
                    (profile.get("options") or {}).get("list_sync_routes"),
                )
            previous_auto_sync = bool(profile.get("options", {}).get("auto_sync", True))
            previous_next_sync_at = profile.get("next_sync_at")
            previous_auto_resume_sync = bool(profile.get("options", {}).get("auto_resume_sync", False))
            previous_resume_source = str(profile.get("options", {}).get("activity_resume_source", "off") or "off")
            previous_next_resume_sync_at = profile.get("next_resume_sync_at")
            profile["credentials"] = merge_credentials(profile.get("credentials"), credentials)
            profile["options"] = normalized_options
            profile["updated_at"] = utc_now_iso()
            profile["sync_error"] = None
            profile["sync_status"] = "Idle"
            if not profile["sync_running"]:
                profile["sync_live_results"] = []
                previous_auto_history_sync = bool(profile.get("options", {}).get("auto_history_sync", False))
                previous_history_source = str(profile.get("options", {}).get("activity_history_source", "off") or "off")
                previous_next_history_sync_at = profile.get("next_history_sync_at")
                if normalized_options["auto_sync"]:
                    profile["next_sync_at"] = (
                        previous_next_sync_at
                        if previous_auto_sync and previous_next_sync_at
                        else self._next_sync_iso(normalized_options["interval_seconds"], profile_id)
                    )
                else:
                    profile["next_sync_at"] = None
                if normalized_options.get("auto_history_sync") and normalized_options["activity_history_source"] != "off":
                    profile["next_history_sync_at"] = (
                        previous_next_history_sync_at
                        if previous_auto_history_sync and previous_history_source != "off" and previous_next_history_sync_at
                        else self._next_history_sync_iso(normalized_options["trakt_watched_history_interval_seconds"], profile_id)
                    )
                else:
                    profile["next_history_sync_at"] = None
                if normalized_options.get("auto_resume_sync") and normalized_options["activity_resume_source"] != "off":
                    profile["next_resume_sync_at"] = (
                        previous_next_resume_sync_at
                        if previous_auto_resume_sync and previous_resume_source != "off" and previous_next_resume_sync_at
                        else self._next_resume_sync_iso(normalized_options["trakt_resume_progress_interval_seconds"], profile_id)
                    )
                else:
                    profile["next_resume_sync_at"] = None
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    def update_profile_by_id(self, profile_id: str, credentials: dict, options: dict) -> dict:
        normalized_options = normalize_profile_options(options)
        # Sync pairs are edited on their own screen and are not part of the
        # settings form, so a submission that never mentions them must leave
        # them alone. Without this, every "Save Profile" silently deleted every
        # configured pair, because normalize_profile_options turns a missing
        # key into an empty list.
        keeps_existing_pairs = "sync_pairs" not in (options or {})

        with self._lock:
            profile = self._get_profile_locked(profile_id)
            if keeps_existing_pairs:
                normalized_options["sync_pairs"] = list(
                    (profile.get("options") or {}).get("sync_pairs") or []
                )
                normalized_options["list_sync_routes"] = _static_list_sync_routes(
                    normalized_options["sync_pairs"],
                    (profile.get("options") or {}).get("list_sync_routes"),
                )
            previous_auto_sync = bool(profile.get("options", {}).get("auto_sync", True))
            previous_next_sync_at = profile.get("next_sync_at")
            previous_auto_resume_sync = bool(profile.get("options", {}).get("auto_resume_sync", False))
            previous_resume_source = str(profile.get("options", {}).get("activity_resume_source", "off") or "off")
            previous_next_resume_sync_at = profile.get("next_resume_sync_at")
            profile["credentials"] = merge_credentials(profile.get("credentials"), credentials)
            profile["options"] = normalized_options
            profile["updated_at"] = utc_now_iso()
            profile["sync_error"] = None
            profile["sync_status"] = "Idle"
            if not profile["sync_running"]:
                profile["sync_live_results"] = []
                previous_auto_history_sync = bool(profile.get("options", {}).get("auto_history_sync", False))
                previous_history_source = str(profile.get("options", {}).get("activity_history_source", "off") or "off")
                previous_next_history_sync_at = profile.get("next_history_sync_at")
                if normalized_options["auto_sync"]:
                    profile["next_sync_at"] = (
                        previous_next_sync_at
                        if previous_auto_sync and previous_next_sync_at
                        else self._next_sync_iso(normalized_options["interval_seconds"], profile_id)
                    )
                else:
                    profile["next_sync_at"] = None
                if normalized_options.get("auto_history_sync") and normalized_options["activity_history_source"] != "off":
                    profile["next_history_sync_at"] = (
                        previous_next_history_sync_at
                        if previous_auto_history_sync and previous_history_source != "off" and previous_next_history_sync_at
                        else self._next_history_sync_iso(normalized_options["trakt_watched_history_interval_seconds"], profile_id)
                    )
                else:
                    profile["next_history_sync_at"] = None
                if normalized_options.get("auto_resume_sync") and normalized_options["activity_resume_source"] != "off":
                    profile["next_resume_sync_at"] = (
                        previous_next_resume_sync_at
                        if previous_auto_resume_sync and previous_resume_source != "off" and previous_next_resume_sync_at
                        else self._next_resume_sync_iso(normalized_options["trakt_resume_progress_interval_seconds"], profile_id)
                    )
                else:
                    profile["next_resume_sync_at"] = None
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    def change_profile_password(self, profile_id: str, current_password: str, new_password: str) -> dict:
        """Replace a profile's password after proving ownership of the old one.

        The profile UUID is a handle, not a secret — it is shown in the UI, kept
        in localStorage, and accepted unauthenticated by the read-only status
        endpoint. Changing a password on the UUID alone therefore let anyone who
        had ever seen a UUID take the profile over and lock its owner out, so
        the current password is always required, session or not.
        """
        if not new_password:
            raise ValueError("New profile password is required")

        with self._lock:
            profile = self._authenticate_locked(profile_id, current_password)
            profile["password_hash"] = generate_password_hash(new_password, method="pbkdf2:sha256", salt_length=16)
            profile["updated_at"] = utc_now_iso()
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    def claim_profile_for_sync(self, profile_id: str, password: str, sync_modes: dict | None = None) -> dict:
        with self._lock:
            profile = self._authenticate_locked(profile_id, password)
            if profile["sync_running"]:
                raise RuntimeError("Sync already in progress")
            now = utc_now_iso()
            profile["sync_running"] = True
            profile["sync_cancel_requested"] = False
            profile["sync_error"] = None
            profile["sync_status"] = "Queued"
            profile["sync_started_at"] = now
            profile["sync_updated_at"] = now
            profile["sync_live_results"] = []
            profile["sync_job_id"] = str(uuid.uuid4())
            profile["last_sync_job_snapshot"] = {
                "job_id": profile["sync_job_id"],
                "phase": "queued",
                "provider": "",
                "current_list": "",
                "started_at": now,
                "updated_at": now,
                "stopped_at": None,
                "results": [],
                "totals": _result_totals([]),
            }
            self._save_locked()
            claimed = copy.deepcopy(profile)
            claimed["pending_sync_modes"] = self._normalize_sync_modes(sync_modes)
            return claimed

    def claim_profile_for_sync_by_id(self, profile_id: str, sync_modes: dict | None = None) -> dict:
        with self._lock:
            profile = self._get_profile_locked(profile_id)
            if profile["sync_running"]:
                raise RuntimeError("Sync already in progress")
            now = utc_now_iso()
            profile["sync_running"] = True
            profile["sync_cancel_requested"] = False
            profile["sync_error"] = None
            profile["sync_status"] = "Queued"
            profile["sync_started_at"] = now
            profile["sync_updated_at"] = now
            profile["sync_live_results"] = []
            profile["sync_job_id"] = str(uuid.uuid4())
            profile["last_sync_job_snapshot"] = {
                "job_id": profile["sync_job_id"],
                "phase": "queued",
                "provider": "",
                "current_list": "",
                "started_at": now,
                "updated_at": now,
                "stopped_at": None,
                "results": [],
                "totals": _result_totals([]),
            }
            self._save_locked()
            claimed = copy.deepcopy(profile)
            claimed["pending_sync_modes"] = self._normalize_sync_modes(sync_modes)
            return claimed

    def claim_due_profiles(self, limit: int | None = None) -> list[dict]:
        """Claim profiles whose schedule is due, at most `limit` of them.

        A claim marks the profile as running, so claiming more than the runner
        can actually start just fills its queue while the dashboard reports work
        that has not begun. The remainder stays due for the next poll.
        """
        due_profiles: list[dict] = []
        now = utc_now()
        with self._lock:
            changed = False
            for profile in self._profiles.values():
                if limit is not None and len(due_profiles) >= limit:
                    break
                if profile["sync_running"]:
                    continue
                options = profile.get("options", {})
                auto_pairs = [
                    pair for pair in options.get("sync_pairs", [])
                    if pair.get("enabled", True) and pair.get("auto_sync", False)
                ]
                if not options.get("auto_sync", True) and not options.get("auto_history_sync", False) and not options.get("auto_resume_sync", False) and not auto_pairs:
                    continue
                due_modes = {
                    "lists": False,
                    "history": False,
                    "resume": False,
                    "pairs": False,
                    "pair_ids": [],
                }
                next_sync_at = parse_iso_datetime(profile.get("next_sync_at"))
                if options.get("auto_sync", True) and (next_sync_at is None or next_sync_at <= now):
                    due_modes["lists"] = True
                next_history_sync_at = parse_iso_datetime(profile.get("next_history_sync_at"))
                if options.get("auto_history_sync", False) and profile.get("options", {}).get("activity_history_source") != "off" and (
                    next_history_sync_at is None or next_history_sync_at <= now
                ):
                    due_modes["history"] = True
                next_resume_sync_at = parse_iso_datetime(profile.get("next_resume_sync_at"))
                if options.get("auto_resume_sync", False) and profile.get("options", {}).get("activity_resume_source") != "off" and (
                    next_resume_sync_at is None or next_resume_sync_at <= now
                ):
                    due_modes["resume"] = True
                schedule = profile.get("pair_sync_schedule") or {}
                for pair in auto_pairs:
                    pair_id = str(pair.get("pair_id") or "")
                    state = schedule.get(pair_id) if isinstance(schedule.get(pair_id), dict) else {}
                    next_pair_at = parse_iso_datetime(state.get("next_sync_at"))
                    if next_pair_at is None or next_pair_at <= now:
                        due_modes["pair_ids"].append(pair_id)
                due_modes["pairs"] = bool(due_modes["pair_ids"])
                if not any(due_modes.values()):
                    continue
                now_iso = utc_now_iso()
                profile["sync_running"] = True
                profile["sync_cancel_requested"] = False
                profile["sync_error"] = None
                profile["sync_status"] = "Queued"
                profile["sync_started_at"] = now_iso
                profile["sync_updated_at"] = now_iso
                profile["sync_live_results"] = []
                profile["sync_job_id"] = str(uuid.uuid4())
                profile["last_sync_job_snapshot"] = {
                    "job_id": profile["sync_job_id"],
                    "phase": "queued",
                    "provider": "",
                    "current_list": "",
                    "started_at": now_iso,
                    "updated_at": now_iso,
                    "stopped_at": None,
                    "results": [],
                    "totals": _result_totals([]),
                }
                claimed = copy.deepcopy(profile)
                claimed["pending_sync_modes"] = due_modes
                due_profiles.append(claimed)
                changed = True

            if changed:
                self._save_locked()

        return due_profiles

    def record_sync_success(
        self,
        profile_id: str,
        results: list[dict],
        dry_run: bool = False,
        managed_lists: list[dict] | None = None,
        sync_modes: dict | None = None,
        resolution_cache: dict | None = None,
        failed_resolution_cache: dict | None = None,
        detailed_results: list[dict] | None = None,
        list_state: dict | None = None,
    ) -> dict:
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles[normalized_id]
            now = utc_now_iso()
            normalized_modes = self._normalize_sync_modes(sync_modes)
            if normalized_modes["pairs"]:
                # Pair rows intentionally have no PMDB list_name. They still
                # belong in Latest Sync Results and the shared run history.
                profile["last_results"] = [copy.deepcopy(row) for row in results]
            elif normalized_modes["lists"]:
                profile["last_results"] = [
                    copy.deepcopy(row)
                    for row in results
                    if str(row.get("list_name", "")).strip()
                ]
            profile["sync_live_results"] = []
            if managed_lists is not None:
                profile["managed_lists"] = _normalize_managed_lists(managed_lists)
            if resolution_cache is not None and not dry_run:
                # Merge: sync-discovered entries go in, but manual entries
                # (written by resolve_item_manually) always win because they
                # are re-applied on top from manual_resolution_cache.
                merged_rc = dict(profile.get("resolution_cache") or {})
                merged_rc.update(resolution_cache)
                manual_rc = profile.get("manual_resolution_cache") or {}
                merged_rc.update(manual_rc)  # Manual always wins
                profile["resolution_cache"] = merged_rc
            if failed_resolution_cache is not None and not dry_run:
                # Don't let the sync re-add a failed entry for a key the user
                # has already manually resolved.
                manual_keys = set((profile.get("manual_resolution_cache") or {}).keys())
                merged_frc = dict(profile.get("failed_resolution_cache") or {})
                merged_frc.update(failed_resolution_cache)
                for key in manual_keys:
                    merged_frc.pop(key, None)
                profile["failed_resolution_cache"] = merged_frc
            if normalized_modes["lists"] and not dry_run:
                self._replace_unresolved_items(profile, results)
            self._merge_activity_results(profile, results, now)
            profile["sync_error"] = None
            profile["sync_running"] = False
            profile["sync_cancel_requested"] = False
            profile["sync_status"] = "Completed"
            profile["updated_at"] = now
            profile["sync_updated_at"] = now
            profile["last_sync_job_snapshot"] = {
                "job_id": profile.get("sync_job_id", ""),
                "phase": "completed",
                "provider": "",
                "current_list": "",
                "started_at": profile.get("sync_started_at"),
                "updated_at": now,
                "stopped_at": now,
                "results": copy.deepcopy(results),
                "totals": _result_totals(results),
            }

            run_id = str(profile.get("sync_job_id", "") or "")
            self._append_history_entry(profile, now, dry_run, results=results, status="completed", run_id=run_id)
            self._append_detailed_run(
                profile,
                run_id=run_id,
                timestamp=now,
                dry_run=dry_run,
                sync_modes=normalized_modes,
                status="completed",
                rows=detailed_results or results,
            )
            if list_state is not None:
                profile["list_state"] = _normalize_list_state(list_state)
            else:
                self._apply_list_state_updates(profile, detailed_results or results, dry_run)

            self._apply_next_run_schedule(profile, normalized_modes, dry_run)
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    def record_sync_error(
        self,
        profile_id: str,
        error_message: str,
        dry_run: bool = False,
        sync_modes: dict | None = None,
    ) -> dict:
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles[normalized_id]
            now = utc_now_iso()
            normalized_modes = self._normalize_sync_modes(sync_modes)
            profile["sync_running"] = False
            profile["sync_cancel_requested"] = False
            profile["sync_error"] = error_message
            profile["sync_status"] = f"Failed: {error_message}"
            profile["updated_at"] = now
            profile["sync_updated_at"] = now
            profile["sync_live_results"] = []
            profile["last_sync_job_snapshot"] = {
                "job_id": profile.get("sync_job_id", ""),
                "phase": "failed",
                "provider": "",
                "current_list": "",
                "started_at": profile.get("sync_started_at"),
                "updated_at": now,
                "stopped_at": now,
                "results": [],
                "totals": {},
            }
            run_id = str(profile.get("sync_job_id", "") or "")
            self._append_history_entry(
                profile,
                now,
                dry_run,
                results=[],
                status="failed",
                error_message=error_message,
                run_id=run_id,
            )
            self._append_detailed_run(
                profile,
                run_id=run_id,
                timestamp=now,
                dry_run=dry_run,
                sync_modes=normalized_modes,
                status="failed",
                rows=[],
                error_message=error_message,
            )
            self._apply_next_run_schedule(profile, normalized_modes, dry_run)
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    def get_unresolved_items(self, profile_id: str) -> list[dict]:
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles[normalized_id]
            return copy.deepcopy(profile.get("unresolved_items", []))

    def resolve_item_manually(self, profile_id: str, cache_key: str, tmdb_id: int) -> list[dict]:
        """Add a manual TMDB mapping and remove from unresolved.

        Manual mappings are stored in ``manual_resolution_cache`` — a separate
        key that ``record_sync_success`` never overwrites.  This prevents the
        common race where a sync finishes *after* the user clicks Map and dumps
        its own (pre-manual) resolution_cache on top, erasing the mapping and
        causing the item to reappear as unresolved on the next sync.
        """
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles[normalized_id]
            # Manual cache: never touched by sync workers.
            mrc = dict(profile.get("manual_resolution_cache") or {})
            mrc[cache_key] = tmdb_id
            profile["manual_resolution_cache"] = mrc
            negatives = dict(profile.get("anime_negative_overrides") or {})
            if cache_key in negatives:
                negatives[cache_key] = [value for value in negatives[cache_key]
                                        if str(value) != str(tmdb_id)]
                profile["anime_negative_overrides"] = negatives
            # Also write through to the live resolution_cache so the *next*
            # sync picks it up immediately without needing a full cache rebuild.
            rc = dict(profile.get("resolution_cache") or {})
            rc[cache_key] = tmdb_id
            profile["resolution_cache"] = rc
            # Remove from failed resolution cache so it gets retried.
            frc = dict(profile.get("failed_resolution_cache") or {})
            frc.pop(cache_key, None)
            profile["failed_resolution_cache"] = frc
            # Find the item being resolved so we can update the stats row.
            resolved_item = next(
                (i for i in profile.get("unresolved_items", []) if i.get("cache_key") == cache_key),
                None,
            )
            profile["unresolved_items"] = [
                item for item in profile.get("unresolved_items", [])
                if item.get("cache_key") != cache_key
            ]
            # Patch last_results so the dashboard table reflects the fix immediately
            # without waiting for the next full sync.
            if resolved_item:
                self._patch_resolved_stats(profile, resolved_item)
                if str(resolved_item.get("simkl_type", "")).strip().lower() == "anime":
                    overrides = dict(profile.get("anime_manual_overrides") or {})
                    overrides[cache_key] = {
                        "tmdb_id": tmdb_id,
                        "title": resolved_item.get("title"),
                        "media_type": resolved_item.get("media_type"),
                        "saved_at": utc_now_iso(),
                    }
                    profile["anime_manual_overrides"] = overrides
                    decisions = dict(profile.get("anime_review_decisions") or {})
                    decisions[cache_key] = "manual_map"
                    profile["anime_review_decisions"] = decisions
                # Track manual list addition so the sync worker never removes it.
                list_name = resolved_item.get("list_name") or ""
                media_type = resolved_item.get("media_type") or "movie"
                if list_name:
                    mla = dict(profile.get("manual_list_additions") or {})
                    entries = list(mla.get(list_name) or [])
                    entry = {"tmdb_id": tmdb_id, "media_type": media_type}
                    if not any(e.get("tmdb_id") == tmdb_id and e.get("media_type") == media_type for e in entries):
                        entries.append(entry)
                    mla[list_name] = entries
                    profile["manual_list_additions"] = mla
            self._save_locked()
            return copy.deepcopy(profile["unresolved_items"])

    def list_anime_mappings(self, profile_id: str) -> list[dict]:
        """Manual anime mappings this profile has confirmed, newest first.

        These are already persisted by resolve_unresolved_item and already
        re-used by the matcher through manual_resolution_cache; this only makes
        them visible so a user can review or undo one.
        """
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles[normalized_id]
            overrides = profile.get("anime_manual_overrides") or {}
            rows = []
            for cache_key, value in overrides.items():
                if not isinstance(value, dict):
                    continue
                rows.append({
                    "cache_key": str(cache_key),
                    "tmdb_id": value.get("tmdb_id"),
                    "title": value.get("title") or "",
                    "media_type": value.get("media_type") or "",
                    "saved_at": value.get("saved_at") or "",
                })
            rows.sort(key=lambda row: str(row.get("saved_at") or ""), reverse=True)
            return rows

    def remove_anime_mapping(self, profile_id: str, cache_key: str) -> list[dict]:
        """Forget one manual mapping so automatic matching applies again.

        The mapping lives in four places — the manual cache, the live resolution
        cache the next sync reads, the override record, and the review decision.
        Clearing only some of them would leave the override advertised in the UI
        while the resolver kept applying it, so all four go together.
        """
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles[normalized_id]
            key = str(cache_key or "").strip()
            if not key:
                raise ValueError("cache_key is required")
            overrides = dict(profile.get("anime_manual_overrides") or {})
            if key not in overrides:
                raise KeyError(key)
            overrides.pop(key, None)
            profile["anime_manual_overrides"] = overrides
            manual = dict(profile.get("manual_resolution_cache") or {})
            manual.pop(key, None)
            profile["manual_resolution_cache"] = manual
            live = dict(profile.get("resolution_cache") or {})
            live.pop(key, None)
            profile["resolution_cache"] = live
            decisions = dict(profile.get("anime_review_decisions") or {})
            if decisions.get(key) == "manual_map":
                decisions.pop(key, None)
            profile["anime_review_decisions"] = decisions
            self._save_locked()
            return self.list_anime_mappings(normalized_id)

    def reject_anime_mapping(self, profile_id: str, cache_key: str, tmdb_id: int) -> list[int]:
        """Persist a known-wrong candidate and evict its automatic cache hit."""
        key = str(cache_key or "").strip()
        candidate = int(tmdb_id)
        if not key or candidate <= 0:
            raise ValueError("cache_key and a positive tmdb_id are required")
        with self._lock:
            profile = self._get_profile_locked(profile_id)
            negatives = dict(profile.get("anime_negative_overrides") or {})
            blocked = {int(value) for value in negatives.get(key, []) if str(value).isdigit()}
            blocked.add(candidate)
            negatives[key] = sorted(blocked)
            profile["anime_negative_overrides"] = negatives
            for field in ("resolution_cache", "manual_resolution_cache"):
                values = dict(profile.get(field) or {})
                if str(values.get(key)) == str(candidate):
                    values.pop(key, None)
                    profile[field] = values
            manual = dict(profile.get("anime_manual_overrides") or {})
            if str((manual.get(key) or {}).get("tmdb_id")) == str(candidate):
                manual.pop(key, None)
                profile["anime_manual_overrides"] = manual
            failed = dict(profile.get("failed_resolution_cache") or {})
            failed.pop(key, None)
            profile["failed_resolution_cache"] = failed
            self._save_locked()
            return negatives[key]

    def dismiss_unresolved_item(self, profile_id: str, cache_key: str) -> list[dict]:
        """Remove an unresolved item without resolving it (user dismisses it)."""
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles[normalized_id]
            dismissed_item = next(
                (i for i in profile.get("unresolved_items", []) if i.get("cache_key") == cache_key),
                None,
            )
            profile["unresolved_items"] = [
                item for item in profile.get("unresolved_items", [])
                if item.get("cache_key") != cache_key
            ]
            if dismissed_item and str(dismissed_item.get("simkl_type", "")).strip().lower() == "anime":
                decisions = dict(profile.get("anime_review_decisions") or {})
                decisions[cache_key] = "dismissed"
                profile["anime_review_decisions"] = decisions
            self._save_locked()
            return copy.deepcopy(profile["unresolved_items"])

    def request_sync_cancel(self, profile_id: str) -> dict:
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles[normalized_id]
            if not profile.get("sync_running"):
                raise RuntimeError("No sync is currently running")
            now = utc_now_iso()
            profile["sync_cancel_requested"] = True
            profile["sync_status"] = "Stopping..."
            profile["sync_updated_at"] = now
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    def is_sync_cancel_requested(self, profile_id: str) -> bool:
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles[normalized_id]
            return bool(profile.get("sync_cancel_requested"))

    def record_sync_cancelled(self, profile_id: str, dry_run: bool = False, sync_modes: dict | None = None) -> dict:
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles[normalized_id]
            now = utc_now_iso()
            normalized_modes = self._normalize_sync_modes(sync_modes)
            profile["sync_running"] = False
            profile["sync_cancel_requested"] = False
            profile["sync_error"] = None
            profile["sync_status"] = "Stopped"
            profile["updated_at"] = now
            profile["sync_updated_at"] = now
            profile["sync_live_results"] = []
            snapshot = _normalize_sync_job_snapshot(profile.get("last_sync_job_snapshot"))
            snapshot["phase"] = "stopped"
            snapshot["updated_at"] = now
            snapshot["stopped_at"] = now
            profile["last_sync_job_snapshot"] = snapshot
            run_id = str(profile.get("sync_job_id", "") or "")
            self._append_history_entry(profile, now, dry_run, results=[], status="stopped", run_id=run_id)
            self._append_detailed_run(
                profile,
                run_id=run_id,
                timestamp=now,
                dry_run=dry_run,
                sync_modes=normalized_modes,
                status="stopped",
                rows=[],
            )
            self._apply_next_run_schedule(profile, normalized_modes, dry_run)
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    def update_sync_pairs(self, profile_id: str, pairs: list[dict]) -> dict:
        """Replace just the cross-service sync pairs.

        Deliberately narrower than update_profile_by_id, which rewrites every
        option and resets sync state — saving a pair should not disturb either.
        """
        normalized = _normalize_sync_pairs(pairs)
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles[normalized_id]
            options = dict(profile.get("options") or {})
            previous_pairs = {
                pair.get("pair_id"): pair
                for pair in options.get("sync_pairs") or []
                if isinstance(pair, dict) and pair.get("pair_id")
            }
            options["sync_pairs"] = normalized
            options["list_sync_routes"] = _static_list_sync_routes(
                normalized, options.get("list_sync_routes"),
            )
            profile["options"] = options
            previous_schedule = dict(profile.get("pair_sync_schedule") or {})
            schedule: dict[str, dict] = {}
            for pair in normalized:
                pair_id = pair["pair_id"]
                if not pair.get("enabled", True) or not pair.get("auto_sync", False):
                    continue
                prior = previous_schedule.get(pair_id)
                previous_pair = previous_pairs.get(pair_id) or {}
                interval_unchanged = int(previous_pair.get("interval_seconds") or 43200) == int(pair["interval_seconds"])
                keep_prior = isinstance(prior, dict) and prior.get("next_sync_at") and interval_unchanged
                schedule[pair_id] = prior if keep_prior else {
                    "last_sync_at": None,
                    "next_sync_at": self._next_pair_sync_iso(
                        pair["interval_seconds"], profile_id, pair_id,
                    ),
                }
            profile["pair_sync_schedule"] = schedule
            # Drop the last-run record of pairs that no longer exist. It is
            # display state keyed by pair id, and nothing pruned it before, so a
            # deleted pair kept contributing its "checked" count to the
            # dashboard's Items-synced total forever — the number could only
            # ever go up, however little the run actually did. The schedule
            # above is rebuilt from the live pairs for the same reason.
            #
            # `pair_managed_keys` is deliberately *not* pruned here: it records
            # what a pair previously wrote, and dropping it would silently turn
            # a managed pair additive if the user removed and re-added it.
            live_ids = {pair["pair_id"] for pair in normalized}
            stored_results = profile.get("last_pair_results")
            if isinstance(stored_results, dict):
                profile["last_pair_results"] = {
                    pair_id: entry
                    for pair_id, entry in stored_results.items()
                    if pair_id in live_ids
                }
            profile["updated_at"] = utc_now_iso()
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    def add_list_sync_pair(self, profile_id: str, pair: dict, route: dict) -> dict:
        """Commit the execution pair and its list metadata in one store write."""
        with self._lock:
            profile = self._get_profile_locked(self._normalize_profile_id(profile_id))
            options = dict(profile.get("options") or {})
            pair_id = str(pair.get("pair_id") or "")
            pairs = [entry for entry in options.get("sync_pairs", []) if entry.get("pair_id") != pair_id]
            options["sync_pairs"] = _normalize_sync_pairs(pairs + [pair])
            routes = [entry for entry in options.get("list_sync_routes", []) if str(entry.get("id")) != pair_id]
            routes.append({**route, "id": pair_id, "pair_id": pair_id, "managed_by_list_sync": True})
            options["list_sync_routes"] = _static_list_sync_routes(options["sync_pairs"], routes)
            profile["options"] = options
            if pair.get("enabled", True) and pair.get("auto_sync", False):
                schedule = dict(profile.get("pair_sync_schedule") or {})
                schedule.setdefault(pair_id, {
                    "last_sync_at": None,
                    "next_sync_at": self._next_pair_sync_iso(pair["interval_seconds"], profile_id, pair_id),
                })
                profile["pair_sync_schedule"] = schedule
            profile["updated_at"] = utc_now_iso()
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    def replace_pmdb_list_sync_destination(self, profile_id: str, old_id: str, new_id: str) -> bool:
        """Point SyncMeta-created list routes at a replacement PMDB list."""
        with self._lock:
            profile = self._get_profile_locked(self._normalize_profile_id(profile_id))
            options = profile.get("options") or {}
            changed = False
            for route in options.get("list_sync_routes") or []:
                destination = route.get("destination") or {}
                if (not route.get("managed_by_list_sync")
                    or destination.get("provider") != "pmdb"
                    or destination.get("list_id") != f"list:{old_id}"
                    or destination.get("visibility") not in {"private", "public"}):
                    continue
                pair_id = str(route.get("pair_id") or route.get("id") or "")
                for pair in options.get("sync_pairs") or []:
                    if pair.get("pair_id") == pair_id and pair.get("target") == "pmdb" and pair.get("target_list") == f"list:{old_id}":
                        pair["target_list"] = f"list:{new_id}"
                        pair["destination_needs_selection"] = False
                        destination["list_id"] = f"list:{new_id}"
                        changed = True
            if changed:
                profile["updated_at"] = utc_now_iso()
                self._save_locked()
            return changed

    def upsert_list_sync_route(self, profile_id: str, route: dict) -> dict:
        """Persist List Sync presentation metadata without touching pair state."""
        route_id = str((route or {}).get("id") or (route or {}).get("pair_id") or "").strip()
        if not route_id:
            raise ValueError("List Sync route needs an id")
        with self._lock:
            profile = self._profiles[self._normalize_profile_id(profile_id)]
            options = dict(profile.get("options") or {})
            existing = [entry for entry in options.get("list_sync_routes") or []
                        if isinstance(entry, dict) and str(entry.get("id") or entry.get("pair_id") or "") != route_id]
            existing.append({**dict(route), "id": route_id, "pair_id": route_id, "managed_by_list_sync": True})
            options["list_sync_routes"] = _static_list_sync_routes(
                list(options.get("sync_pairs") or []), existing,
            )
            profile["options"] = options
            profile["updated_at"] = utc_now_iso()
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    def mark_pairs_synced(self, profile_id: str, pair_ids: list[str]) -> None:
        """Advance only the schedules of pairs that actually completed."""
        with self._lock:
            profile = self._profiles[self._normalize_profile_id(profile_id)]
            self._apply_next_run_schedule(profile, {
                "lists": False, "history": False, "resume": False,
                "pairs": True, "pair_ids": list(pair_ids or []),
            }, False)
            self._save_locked()

    def update_pair_last_results(self, profile_id: str, results: list[dict], dry_run: bool = False) -> None:
        """Remember the outcome of the latest cross-service pair run per pair.

        Merged by pair_id rather than replaced, so running a single pair keeps
        the other pairs' last outcomes visible on the dashboard.
        """
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles[normalized_id]
            stored = profile.get("last_pair_results")
            merged = dict(stored) if isinstance(stored, dict) else {}
            now = utc_now_iso()
            activity = list(profile.get("item_activity") or [])
            snapshot_changes = []
            completed_snapshots: set[str] = set()
            for result in results or []:
                if not isinstance(result, dict):
                    continue
                pair_id = str(result.get("pair_id", "") or "").strip()
                if not pair_id:
                    continue
                entry = copy.deepcopy(result)
                entry["timestamp"] = now
                entry["dry_run"] = bool(dry_run)
                merged[pair_id] = entry
                if (
                    not dry_run
                    and not entry.get("error_count")
                    and not entry.get("unconfirmed")
                    and not any(category.get("unconfirmed") for category in entry.get("categories") or [])):
                    completed_snapshots.add(pair_id)
                run_id = str(profile.get("sync_job_id") or f"pair:{now}")
                for category in result.get("categories") or []:
                    for change in category.get("changes") or []:
                        activity.insert(0, {
                            "run_id": run_id, "timestamp": now,
                            "source_provider": str(result.get("source") or ""),
                            "destination_provider": str(result.get("target") or ""),
                            **copy.deepcopy(change),
                        })
                        snapshot_changes.append({
                            "source_provider": str(result.get("source") or ""),
                            "destination_provider": str(result.get("target") or ""),
                            **copy.deepcopy(change),
                        })
            profile["last_pair_results"] = merged
            # Snapshot routes are intentionally one-shot. Their execution id
            # remains the established pair id; only future scheduling is
            # paused after a fully confirmed run.
            snapshot_ids = {
                str(route.get("id") or route.get("pair_id") or "")
                for route in (profile.get("options") or {}).get("list_sync_routes") or []
                if isinstance(route, dict) and route.get("mode") == "snapshot_once"
            }
            if completed_snapshots & snapshot_ids:
                for pair in (profile.get("options") or {}).get("sync_pairs") or []:
                    if str(pair.get("pair_id") or "") in completed_snapshots & snapshot_ids:
                        pair["enabled"] = False
            if not dry_run:
                profile["item_activity"] = activity[:1000]
                if snapshot_changes:
                    snapshots = list(profile.get("change_snapshots") or [])
                    snapshots.insert(0, {
                        "run_id": str(profile.get("sync_job_id") or f"pair:{now}"),
                        "timestamp": now, "changes": snapshot_changes,
                        # We have a complete inverse description, but provider
                        # APIs differ on deletion/history reversibility. Until a
                        # capability-specific executor proves every operation
                        # safe, rollback remains deliberately hidden.
                        "rollback_available": False,
                        "rollback_reason": "Provider reversibility has not been proven for every change.",
                    })
                    profile["change_snapshots"] = snapshots[:25]
            self._save_locked()

    def recover_pmdb_watchlist_ownership(self, profile_id: str, extra_keys: object = None) -> dict:
        """Adopt provable legacy PMDB-watchlist writes before reconciliation.

        This is deliberately additive: current managed keys stay authoritative,
        and the migration only adds identifiers retained by SyncMeta's own
        write records or native-watchlist pair baselines.  It never infers
        ownership from an item merely being present in PMDB.
        """
        with self._lock:
            profile = self._profiles[self._normalize_profile_id(profile_id)]
            state = _normalize_activity_state(profile.get("activity_state"))
            recovered = _pmdb_watchlist_evidence(profile)
            for raw_key in extra_keys or []:
                if key := _pmdb_watchlist_key(raw_key):
                    recovered.add(key)
            existing = {key for raw_key in state.get("pmdb_watchlist_managed_keys") or []
                        if (key := _pmdb_watchlist_key(raw_key))}
            merged = existing | recovered
            if merged != existing:
                state["pmdb_watchlist_managed_keys"] = sorted(merged)
                profile["activity_state"] = state
                profile["updated_at"] = utc_now_iso()
                self._save_locked()
                logger.info(
                    "Recovered %d provable legacy PMDB watchlist ownership key(s)",
                    len(merged - existing),
                )
            return copy.deepcopy(profile)

    def get_item_activity(self, profile_id: str, limit: int = 200) -> list[dict]:
        with self._lock:
            profile = self._get_profile_locked(profile_id)
            return copy.deepcopy((profile.get("item_activity") or [])[:max(1, min(1000, int(limit)))])

    def replace_conflicts(self, profile_id: str, conflicts: list[dict]) -> list[dict]:
        """Persist a deduplicated snapshot while retaining prior resolutions."""
        with self._lock:
            profile = self._get_profile_locked(profile_id)
            prior = {str(row.get("conflict_id")): row for row in profile.get("conflicts") or []}
            merged = []
            for row in conflicts or []:
                item = copy.deepcopy(row)
                old = prior.get(str(item.get("conflict_id"))) or {}
                if old.get("resolution_state") == "resolved":
                    item.update({key: old.get(key) for key in ("resolution_state", "resolved_at", "winner")})
                merged.append(item)
            profile["conflicts"] = merged[:250]
            self._save_locked()
            return copy.deepcopy(profile["conflicts"])

    def resolve_conflict(self, profile_id: str, conflict_id: str, winner: str) -> dict:
        with self._lock:
            profile = self._get_profile_locked(profile_id)
            conflict = next((row for row in profile.get("conflicts") or [] if row.get("conflict_id") == conflict_id), None)
            if not conflict:
                raise KeyError(conflict_id)
            conflict["resolution_state"] = "resolved"
            conflict["resolved_at"] = utc_now_iso()
            conflict["winner"] = winner
            self._save_locked()
            return copy.deepcopy(conflict)

    def update_pair_managed_keys(self, profile_id: str, managed_keys: dict) -> None:
        """Persist which target keys each pair owns, for the managed removal mode.

        Merged rather than replaced so running a single pair does not discard
        another pair's ownership record.
        """
        cleaned = _normalize_pair_managed_keys(managed_keys)
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles[normalized_id]
            state = _normalize_activity_state(profile.get("activity_state"))
            merged = dict(state.get("pair_managed_keys") or {})
            merged.update(cleaned)
            state["pair_managed_keys"] = merged
            profile["activity_state"] = state
            self._save_locked()

    def clear_pmdb_watchlist_ownership(self, profile_id: str) -> list[str]:
        """Forget ownership only for routes writing to PMDB's native Watchlist.

        A manual Watchlist clear must not make a later managed sync infer that
        deleted entries are still present.  Other categories and destinations
        retain their independent ownership records.
        """
        with self._lock:
            profile = self._get_profile_locked(profile_id)
            state = _normalize_activity_state(profile.get("activity_state"))
            managed = dict(state.get("pair_managed_keys") or {})
            affected: list[str] = []
            for pair in (profile.get("options") or {}).get("sync_pairs") or []:
                if not isinstance(pair, dict):
                    continue
                if str(pair.get("target") or "").strip().lower() != "pmdb":
                    continue
                categories = {str(value).strip().lower() for value in pair.get("categories") or []}
                destination = str(pair.get("target_list") or "").strip().lower()
                if "watchlist" not in categories or destination not in {"", "watchlist"}:
                    continue
                pair_id = str(pair.get("pair_id") or "").strip()
                if not pair_id:
                    continue
                category_keys = dict(managed.get(pair_id) or {})
                category_keys.pop("watchlist", None)
                if category_keys:
                    managed[pair_id] = category_keys
                else:
                    managed.pop(pair_id, None)
                affected.append(pair_id)
            state["pmdb_watchlist_managed_keys"] = []
            state["pair_managed_keys"] = managed
            profile["activity_state"] = state
            profile["updated_at"] = utc_now_iso()
            self._save_locked()
            return affected

    def update_sync_status(self, profile_id: str, status: str) -> None:
        # Returns nothing on purpose: this fires from the pipeline's status
        # callback many times per run and every caller discards the result, so
        # building a whole public profile here was work no one ever read.
        # Pollers read the state back from memory via /status.
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles[normalized_id]
            now = utc_now_iso()
            profile["sync_status"] = status
            profile["sync_updated_at"] = now
            if profile["sync_started_at"] is None:
                profile["sync_started_at"] = now
            snapshot = _normalize_sync_job_snapshot(profile.get("last_sync_job_snapshot"))
            snapshot["job_id"] = str(profile.get("sync_job_id", "") or snapshot.get("job_id", ""))
            snapshot["phase"] = "running"
            snapshot["updated_at"] = now
            snapshot["started_at"] = snapshot.get("started_at") or profile.get("sync_started_at") or now
            snapshot["current_list"] = status
            provider = ""
            if "simkl" in status.lower():
                provider = "SIMKL"
            elif "anilist" in status.lower():
                provider = "AniList"
            elif "trakt" in status.lower():
                provider = "Trakt"
            elif "mdblist" in status.lower():
                provider = "MDBList"
            snapshot["provider"] = provider
            profile["last_sync_job_snapshot"] = snapshot
            # No disk save — status is in-memory only; polls read from memory.

    def update_sync_progress(self, profile_id: str, results: list[dict]) -> None:
        # See update_sync_status: fire-and-forget, no public profile built.
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles[normalized_id]
            now = utc_now_iso()
            profile["sync_live_results"] = copy.deepcopy(results or [])
            profile["sync_updated_at"] = now
            if profile["sync_started_at"] is None:
                profile["sync_started_at"] = now
            snapshot = _normalize_sync_job_snapshot(profile.get("last_sync_job_snapshot"))
            snapshot["job_id"] = str(profile.get("sync_job_id", "") or snapshot.get("job_id", ""))
            snapshot["phase"] = "running"
            snapshot["updated_at"] = now
            snapshot["started_at"] = snapshot.get("started_at") or profile.get("sync_started_at") or now
            snapshot["results"] = copy.deepcopy(results or [])
            snapshot["totals"] = _result_totals(results or [])
            profile["last_sync_job_snapshot"] = snapshot
            # No disk save — progress is in-memory only.

    def get_sync_runs(self, profile_id: str, page: int = 1, page_size: int = 25) -> dict:
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles[normalized_id]
            runs = list(profile.get("sync_runs_detailed", []))
            page = max(1, int(page or 1))
            page_size = max(1, min(int(page_size or 25), MAX_DETAILED_RUNS))
            total = len(runs)
            start = (page - 1) * page_size
            paged = runs[start:start + page_size]
            summaries = [{
                "run_id": str(run.get("run_id", "") or "").strip(),
                "timestamp": run.get("timestamp"),
                "status": str(run.get("status", "completed") or "completed"),
                "dry_run": bool(run.get("dry_run", False)),
                "sync_modes": copy.deepcopy(run.get("sync_modes", {})),
                "totals": copy.deepcopy(run.get("totals", {})),
                "error_message": str(run.get("error_message", "") or "").strip(),
            } for run in paged]
            return {"items": summaries, "total": total, "page": page, "page_size": page_size}

    def get_sync_run_detail(self, profile_id: str, run_id: str) -> dict:
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles[normalized_id]
            target = str(run_id or "").strip()
            for run in profile.get("sync_runs_detailed", []):
                if str(run.get("run_id", "")).strip() == target:
                    return copy.deepcopy(run)
            raise KeyError(run_id)

    def delete_managed_list_by_id(
        self, profile_id: str, list_name: str, credentials: dict, deleted_list_id: str = "",
    ) -> dict:
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles[normalized_id]
            if profile.get("sync_running"):
                raise RuntimeError("Cannot delete a managed list while a sync is in progress")

            normalized_credentials = normalize_credentials(credentials)
            now = utc_now_iso()
            profile["credentials"] = normalized_credentials
            profile["managed_lists"] = [
                item for item in profile.get("managed_lists", [])
                if str(item.get("list_name", "")).strip() != list_name
            ]
            profile["last_results"] = [
                item for item in profile.get("last_results", [])
                if str(item.get("list_name", "")).strip() != list_name
            ]
            self._mark_pmdb_target_list_deleted_locked(profile, deleted_list_id)

            trimmed_history = []
            for entry in profile.get("history", []):
                if not isinstance(entry, dict):
                    continue
                next_entry = copy.deepcopy(entry)
                next_entry["results"] = [
                    item for item in next_entry.get("results", [])
                    if str(item.get("list_name", "")).strip() != list_name
                ]
                trimmed_history.append(next_entry)

            profile["history"] = trimmed_history[:MAX_HISTORY_ITEMS]
            profile["updated_at"] = now
            profile["sync_status"] = "Managed list deleted"
            profile["sync_updated_at"] = now
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    @staticmethod
    def _mark_pmdb_target_list_deleted_locked(profile: dict, list_id: str) -> int:
        """Block routes still aimed at an intentionally deleted PMDB list."""
        list_id = str(list_id or "").strip()
        if not list_id:
            return 0
        affected = 0
        options = profile.get("options") if isinstance(profile.get("options"), dict) else {}
        pairs = options.get("sync_pairs") if isinstance(options.get("sync_pairs"), list) else []
        for pair in pairs:
            if not isinstance(pair, dict):
                continue
            if str(pair.get("target") or "").strip().lower() != "pmdb":
                continue
            if str(pair.get("target_list") or "").strip() != f"list:{list_id}":
                continue
            pair["destination_needs_selection"] = True
            pair["enabled"] = False
            affected += 1
        return affected

    def mark_pmdb_target_list_deleted(self, profile_id: str, list_id: str) -> int:
        """Persist that explicitly deleted PMDB destinations require replacement."""
        with self._lock:
            profile = self._profiles[self._normalize_profile_id(profile_id)]
            affected = self._mark_pmdb_target_list_deleted_locked(profile, list_id)
            if affected:
                profile["updated_at"] = utc_now_iso()
                profile["sync_status"] = "Destination selection required"
                profile["sync_updated_at"] = profile["updated_at"]
                self._save_locked()
            return affected

    def delete_profile_by_id(self, profile_id: str) -> None:
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles.get(normalized_id)
            if not profile:
                raise KeyError("Profile not found")
            if profile.get("sync_running"):
                raise RuntimeError("Cannot delete a profile while a sync is in progress")
            del self._profiles[normalized_id]
            self._save_locked()

    def delete_all_profiles(self) -> list[str]:
        """Delete every profile atomically, unless any profile is syncing."""
        with self._lock:
            if any(profile.get("sync_running") for profile in self._profiles.values()):
                raise RuntimeError("Cannot delete profiles while a sync is in progress")
            deleted_ids = list(self._profiles)
            self._profiles.clear()
            self._save_locked()
            return deleted_ids

    def reset_history_import_state_by_id(self, profile_id: str) -> dict:
        with self._lock:
            normalized_id = self._normalize_profile_id(profile_id)
            profile = self._profiles.get(normalized_id)
            if not profile:
                raise KeyError("Profile not found")

            activity_state = _normalize_activity_state(profile.get("activity_state"))
            activity_state["simkl_history_cursor"] = ""
            activity_state["trakt_history_cursor"] = ""
            activity_state["simkl_activities_ts"] = ""
            activity_state["trakt_activities_ts"] = ""
            profile["activity_state"] = activity_state

            activity_results = copy.deepcopy(profile.get("activity_results", {}))
            if "watch_history" in activity_results:
                activity_results.pop("watch_history", None)
            profile["activity_results"] = activity_results
            profile["last_history_sync"] = None
            profile["updated_at"] = utc_now_iso()
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    def reset_sync_state_by_id(self, profile_id: str) -> dict:
        """Clear derived synchronization state without touching connections."""
        with self._lock:
            profile = self._get_profile_locked(profile_id)
            if profile.get("sync_running"):
                raise RuntimeError("Cannot reset state while a sync is in progress")
            profile["activity_state"] = _normalize_activity_state(None)
            profile["list_state"] = {}
            profile["last_pair_results"] = {}
            profile["pair_sync_schedule"] = {}
            profile["last_sync"] = None
            profile["last_history_sync"] = None
            profile["last_resume_sync"] = None
            profile["sync_status"] = "Synchronization state reset"
            profile["updated_at"] = utc_now_iso()
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    def clear_mapping_cache_by_id(self, profile_id: str, *, include_manual: bool = False) -> dict:
        with self._lock:
            profile = self._get_profile_locked(profile_id)
            profile["resolution_cache"] = dict(profile.get("manual_resolution_cache") or {})
            profile["failed_resolution_cache"] = {}
            if include_manual:
                profile["manual_resolution_cache"] = {}
                profile["anime_manual_overrides"] = {}
                profile["anime_negative_overrides"] = {}
                profile["anime_review_decisions"] = {}
                profile["resolution_cache"] = {}
            profile["updated_at"] = utc_now_iso()
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    def disconnect_source_providers_by_id(self, profile_id: str) -> dict:
        """Disconnect sources while preserving PMDB destination and TMDB metadata."""
        with self._lock:
            profile = self._get_profile_locked(profile_id)
            credentials = normalize_credentials(profile.get("credentials"))
            defaults = normalize_credentials({})
            for provider in ("simkl", "trakt", "anilist", "mdblist"):
                credentials[provider] = defaults[provider]
            profile["credentials"] = credentials
            profile["connection_health"] = {
                key: value for key, value in (profile.get("connection_health") or {}).items()
                if key in {"pmdb", "tmdb"}
            }
            profile["updated_at"] = utc_now_iso()
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    def update_notification_channel(self, profile_id: str, channel: str, settings: dict) -> dict:
        with self._lock:
            profile = self._get_profile_locked(profile_id)
            channels = copy.deepcopy(profile.get("notification_channels") or {})
            channels[str(channel)] = copy.deepcopy(settings)
            profile["notification_channels"] = channels
            profile["updated_at"] = utc_now_iso()
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    def record_connection_health(self, profile_id: str, checks: list[dict]) -> dict:
        """Persist sanitized connection results for the profile dashboard."""
        with self._lock:
            profile = self._get_profile_locked(profile_id)
            merged = _normalize_connection_health(profile.get("connection_health"))
            for check in checks or []:
                if not isinstance(check, dict):
                    continue
                provider = str(check.get("provider") or "").strip().lower()
                normalized = _normalize_connection_health({provider: check})
                if provider in normalized:
                    merged[provider] = normalized[provider]
            profile["connection_health"] = merged
            profile["updated_at"] = utc_now_iso()
            self._save_locked()
            return copy.deepcopy(merged)

    def disconnect_provider(self, profile_id: str, provider: str) -> dict:
        """Remove one provider's authentication without deleting sync choices.

        Credential merging deliberately treats blank secrets as "keep the saved
        value", so disconnecting must be an explicit store operation.  Status
        selections and selected lists remain in place for a later reconnect.
        """
        auth_fields = {
            "simkl": ("client_id", "client_secret", "access_token"),
            "trakt": (
                "client_id", "client_secret", "access_token", "refresh_token",
                "access_token_expires_at", "username",
            ),
            "anilist": ("username", "client_id", "client_secret", "access_token"),
            "mdblist": (
                "api_key", "client_id", "client_secret", "access_token",
                "refresh_token", "access_token_expires_at",
            ),
            # TMDB is metadata-only, but its key still needs an explicit,
            # authenticated removal path. Profile saves intentionally treat
            # blank/omitted secret fields as "keep the saved value".
            "tmdb": ("api_key",),
        }
        normalized_provider = str(provider or "").strip().lower()
        if normalized_provider not in auth_fields:
            raise ValueError("Provider cannot be disconnected")

        with self._lock:
            profile = self._get_profile_locked(profile_id)
            credentials = normalize_credentials(profile.get("credentials"))
            for field in auth_fields[normalized_provider]:
                credentials[normalized_provider][field] = ""
            profile["credentials"] = credentials
            health = _normalize_connection_health(profile.get("connection_health"))
            health.pop(normalized_provider, None)
            profile["connection_health"] = health
            profile["updated_at"] = utc_now_iso()
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    def update_tmdb_api_key(self, profile_id: str, api_key: str) -> dict:
        """Save only the optional TMDB metadata key for an authenticated profile.

        TMDB is not a SyncMeta source, so its independent settings must remain
        savable even before the user connects a synchronization provider.
        Empty values are deliberately rejected; use disconnect_provider to
        explicitly remove a previously stored key.
        """
        value = str(api_key or "").strip()
        if not value:
            raise ValueError("TMDB API key is required")
        with self._lock:
            profile = self._get_profile_locked(profile_id)
            credentials = normalize_credentials(profile.get("credentials"))
            credentials["tmdb"]["api_key"] = value
            profile["credentials"] = credentials
            profile["updated_at"] = utc_now_iso()
            self._save_locked()
            return self._public_profile(profile, include_credentials=True)

    def _authenticate_locked(self, profile_id: str, password: str) -> dict:
        profile = self._get_profile_locked(profile_id)
        if not password or not check_password_hash(profile["password_hash"], password):
            raise PermissionError("Invalid profile password")
        return profile

    def update_trakt_tokens(self, profile_id: str, access_token: str, refresh_token: str, access_token_expires_at: str = "", *, client_id: str = "", client_secret: str = "") -> None:
        """Persist refreshed Trakt OAuth tokens without touching any other profile state."""
        with self._lock:
            try:
                profile = self._get_profile_locked(profile_id)
            except KeyError:
                return
            if client_id:
                profile["credentials"]["trakt"]["client_id"] = client_id
            if client_secret:
                profile["credentials"]["trakt"]["client_secret"] = client_secret
            profile["credentials"]["trakt"]["access_token"] = access_token
            if refresh_token:
                profile["credentials"]["trakt"]["refresh_token"] = refresh_token
            if access_token_expires_at:
                profile["credentials"]["trakt"]["access_token_expires_at"] = access_token_expires_at
            self._save_locked()

    def update_mdblist_auth(
        self,
        profile_id: str,
        client_id: str = "",
        client_secret: str = "",
        access_token: str = "",
        refresh_token: str = "",
        access_token_expires_at: str = "",
    ) -> None:
        """Persist MDBList OAuth results without touching any other profile state.

        Written the moment the exchange succeeds: the authorization code is
        single-use and short-lived, so waiting for the user to press Save would
        lose it — the same reason update_anilist_auth exists.
        """
        with self._lock:
            try:
                profile = self._get_profile_locked(profile_id)
            except KeyError:
                return
            mdblist = profile["credentials"]["mdblist"]
            if client_id:
                mdblist["client_id"] = client_id
            if client_secret:
                mdblist["client_secret"] = client_secret
            if access_token:
                mdblist["access_token"] = access_token
            if refresh_token:
                mdblist["refresh_token"] = refresh_token
            if access_token_expires_at:
                mdblist["access_token_expires_at"] = access_token_expires_at
            self._save_locked()

    def update_anilist_auth(
        self, profile_id: str, client_id: str, client_secret: str, access_token: str, username: str = "",
    ) -> None:
        """Persist AniList OAuth results without touching any other profile state.

        Written as soon as the exchange succeeds so a user who navigates away
        without pressing Save does not lose a single-use authorization code.
        """
        with self._lock:
            profile = self._get_profile_locked(profile_id)
            anilist = profile["credentials"]["anilist"]
            if client_id:
                anilist["client_id"] = client_id
            if client_secret:
                anilist["client_secret"] = client_secret
            if access_token:
                anilist["access_token"] = access_token
            if username:
                anilist["username"] = username
            profile["updated_at"] = utc_now_iso()
            self._save_locked()

    def _get_profile_locked(self, profile_id: str) -> dict:
        normalized_id = self._normalize_profile_id(profile_id)
        profile = self._profiles.get(normalized_id)
        if not profile:
            raise KeyError("Profile not found")
        return profile
