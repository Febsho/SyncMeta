"""SIMKL API client for fetching user watchlists."""

import json
import logging
import re
import time
import threading
import webbrowser
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import AniListConfig, SimklConfig
from . import fribb_client as _fribb
from . import anime_mapping_store as _anime_maps
from .http_timeouts import _env_timeout
from .rate_limit import RateLimiter, retry_on_rate_limit
from .media_kind import is_anime

logger = logging.getLogger(__name__)
# (connect, read). 6s was too tight for SIMKL's larger all-items responses; see
# the note in trakt_client.
REQUEST_TIMEOUT = (5, _env_timeout("SYNCMETA_SIMKL_READ_TIMEOUT", 20))
# SIMKL publishes no hard number, so this is deliberately loose: it exists to
# stop a wide parallel anime fetch from bursting, not to slow a normal sync.
RATE_LIMIT_MAX = 200
RATE_LIMIT_WINDOW = 10.0
# SIMKL recommends batching around 50 items per Sync write.  This also avoids
# fighting its per-user, single-write lock with a burst of small requests.
SIMKL_SYNC_BATCH_SIZE = 50
_CUSTOM_LIST_WRITE_LOCK = threading.Lock()
_CUSTOM_LIST_WRITE_LIMITER = RateLimiter(1, 1.0)

# Status codes from SIMKL that map to our list names
SIMKL_STATUS_WATCHING = "watching"
SIMKL_STATUS_PLAN_TO_WATCH = "plantowatch"
SIMKL_STATUS_COMPLETED = "completed"
SIMKL_STATUS_ON_HOLD = "hold"
SIMKL_STATUS_DROPPED = "dropped"

# The current Sync API uses its internal status keys and plural media segments
# in URLs: /sync/all-items/shows/plantowatch, not the legacy display labels
# such as /tv/plan%20to%20watch.
SIMKL_API_STATUS_MAP = {
    SIMKL_STATUS_WATCHING: "watching",
    SIMKL_STATUS_PLAN_TO_WATCH: "plantowatch",
    SIMKL_STATUS_COMPLETED: "completed",
    SIMKL_STATUS_ON_HOLD: "hold",
    SIMKL_STATUS_DROPPED: "dropped",
}

SIMKL_API_TYPE_MAP = {
    "shows": "shows",
    "movies": "movies",
    "anime": "anime",
}

SIMKL_APP_NAME = "syncmeta"
SIMKL_APP_VERSION = "1.0"
SIMKL_USER_AGENT = "SyncMeta/1.0"
SIMKL_V2_SCOPE = "media:read media:write"
SIMKL_V2_EXPIRY_SKEW = timedelta(minutes=5)


class SimklApiError(RuntimeError):
    """Preserves SIMKL's machine-readable API error for UI-facing callers."""

    def __init__(self, error: str, message: str = "", status_code: int = 0):
        self.error = str(error or "api_error")
        self.status_code = int(status_code or 0)
        super().__init__(message or self.error)

SIMKL_NORMALIZED_STATUS_MAP = {
    "watching": SIMKL_STATUS_WATCHING,
    "plantowatch": SIMKL_STATUS_PLAN_TO_WATCH,
    "plan to watch": SIMKL_STATUS_PLAN_TO_WATCH,
    "planning": SIMKL_STATUS_PLAN_TO_WATCH,
    "completed": SIMKL_STATUS_COMPLETED,
    "hold": SIMKL_STATUS_ON_HOLD,
    "on hold": SIMKL_STATUS_ON_HOLD,
    "dropped": SIMKL_STATUS_DROPPED,
}

SIMKL_HISTORY_STATUS_SCAN_ORDER = [
    SIMKL_STATUS_WATCHING,
    SIMKL_STATUS_COMPLETED,
    SIMKL_STATUS_ON_HOLD,
    SIMKL_STATUS_DROPPED,
    # Plan-to-watch is excluded — items on the watchlist should not
    # generate watched history entries in PMDB.
]


def _safe_lookup_int(value: object) -> int | None:
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


class SimklClient:
    """Client for SIMKL user APIs; AUTH V1 and AUTH V2 are distinct flows."""

    def __init__(self, config: SimklConfig, cancel_requested_callback=None):
        self._config = config
        self._session = self._build_session()
        self._limiter = RateLimiter(RATE_LIMIT_MAX, RATE_LIMIT_WINDOW)
        self._tmdb_season_plan_cache: dict[int, list[tuple[int, int]]] = {}
        self._anime_root_cache: dict[int, dict] = {}
        self._anime_root_client = None
        self._cancel_requested_callback = cancel_requested_callback

    def _check_cancelled(self) -> None:
        if not self._cancel_requested_callback:
            return
        try:
            if self._cancel_requested_callback():
                from .sync_service import SyncCancelled
                raise SyncCancelled("Sync stopped by user")
        except SyncCancelled:
            raise
        except Exception:
            pass

    def _build_session(self) -> requests.Session:
        session = requests.Session()
        session.headers.update({
            "Content-Type": "application/json",
            "User-Agent": SIMKL_USER_AGENT,
        })
        if self._config.access_token:
            session.headers["Authorization"] = f"Bearer {self._config.access_token}"

        # GET only — see the note in trakt_client: a retried write may
        # duplicate a play. Writes retry 429 explicitly instead.
        retry = Retry(
            total=3,
            backoff_factor=1.0,
            status_forcelist=[429, 500, 502, 503],
            allowed_methods=["GET"],
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        try:
            from .api_logger import make_requests_hook
            session.hooks["response"].append(make_requests_hook("simkl"))
        except Exception:
            pass
        return session

    def _request_params(self, params: dict | None = None) -> dict:
        """Return v2's required application-identification parameters.

        SIMKL authenticates user data through the bearer token, but also
        requires these URL parameters on every API call, including PIN auth.
        Call-specific params intentionally win only when they carry a real
        value; callers cannot accidentally omit the client identity.
        """
        merged = dict(params or {})
        merged["client_id"] = self._config.client_id
        merged["app-name"] = SIMKL_APP_NAME
        merged["app-version"] = SIMKL_APP_VERSION
        return merged

    def _get(self, path: str, params: dict | None = None) -> dict | list | None:
        self._ensure_v2_access_token()
        url = f"{self._config.base_url}{path}"
        logger.debug("GET %s params=%s", url, params)
        self._check_cancelled()
        self._limiter.wait(self._cancel_requested_callback)
        resp = self._session.get(url, params=self._request_params(params), timeout=REQUEST_TIMEOUT)
        self._check_cancelled()
        if not resp.ok:
            self._raise_api_error(resp)
        if resp.status_code == 204 or not resp.text:
            return None
        return resp.json()

    def _post(self, path: str, data: dict) -> dict | list | None:
        return retry_on_rate_limit(
            lambda: self._post_once(path, data),
            provider="SIMKL",
            check_cancelled=self._check_cancelled,
        )

    def _post_once(self, path: str, data: dict) -> dict | list | None:
        self._ensure_v2_access_token()
        url = f"{self._config.base_url}{path}"
        logger.debug("POST %s", url)
        self._check_cancelled()
        self._limiter.wait(self._cancel_requested_callback)
        resp = self._session.post(url, params=self._request_params(), json=data, timeout=REQUEST_TIMEOUT)
        self._check_cancelled()
        if not resp.ok:
            self._raise_api_error(resp)
        if resp.status_code == 204 or not resp.text:
            return None
        try:
            return resp.json()
        except ValueError:
            return None

    @staticmethod
    def _raise_api_error(resp) -> None:
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        raise SimklApiError(payload.get("error", "http_error"),
                            payload.get("message") or payload.get("error_description") or resp.text,
                            resp.status_code)

    def _oauth2_post(self, path: str, data: dict) -> dict:
        """Submit OAuth V2 form data with SIMKL's required app identity."""
        url = f"{self._config.base_url}{path}"
        response = self._session.post(
            url,
            # The normal API session defaults to JSON.  OAuth V2 device and
            # token endpoints instead require a form body; leaving that header
            # in place makes SIMKL attempt to parse form bytes as JSON.
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            params=self._request_params(),
            data={k: str(v) for k, v in data.items() if v is not None},
            timeout=REQUEST_TIMEOUT,
        )
        if not response.ok:
            self._raise_api_error(response)
        payload = response.json()
        if not isinstance(payload, dict):
            raise SimklApiError("invalid_response", "SIMKL returned an invalid OAuth response")
        return payload

    def _ensure_v2_access_token(self) -> None:
        if self._config.auth_version != "v2" or not self._config.refresh_token:
            return
        try:
            expires_at = datetime.fromisoformat(self._config.access_token_expires_at.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at > datetime.now(timezone.utc) + SIMKL_V2_EXPIRY_SKEW:
            return
        self.refresh_access_token()

    def refresh_access_token(self) -> dict:
        if not self._config.refresh_token:
            raise SimklApiError("missing_refresh_token", "SIMKL AUTH V2 refresh token is missing")
        token = self._oauth2_post("/oauth2/token", {
            "grant_type": "refresh_token", "client_id": self._config.client_id,
            "client_secret": self._config.client_secret or None,
            "refresh_token": self._config.refresh_token,
        })
        return self._apply_v2_tokens(token)

    def _apply_v2_tokens(self, token: dict) -> dict:
        access_token = str(token.get("access_token") or "").strip()
        refresh_token = str(token.get("refresh_token") or self._config.refresh_token or "").strip()
        if not access_token or not refresh_token:
            raise SimklApiError("invalid_token_response", "SIMKL did not return AUTH V2 tokens")
        try:
            expires_in = int(token.get("expires_in") or 0)
        except (TypeError, ValueError):
            expires_in = 0
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=expires_in)).isoformat() if expires_in else ""
        self._config.access_token = access_token
        self._config.refresh_token = refresh_token
        self._config.access_token_expires_at = expires_at
        self._config.auth_version = "v2"
        self._session.headers["Authorization"] = f"Bearer {access_token}"
        callback = self._config.token_refreshed_callback
        if callback:
            callback(access_token, refresh_token, expires_at)
        return {**token, "access_token_expires_at": expires_at}

    # ── Write API ──────────────────────────────────────────────────
    #
    # The access token from the existing PIN flow already permits /sync writes,
    # so no re-authentication is needed.

    # SIMKL list names, keyed by the neutral category names used by sync pairs.
    _LIST_FOR_CATEGORY = {
        "watchlist": "plantowatch",
        "collection": "completed",
    }

    @staticmethod
    def _write_ids(item: dict) -> dict:
        """Build a SIMKL `ids` object from a canonical item."""
        ids: dict = {}
        source_ids = item.get("ids") or {}

        def _first(*values):
            for value in values:
                text = str(value or "").strip()
                if text:
                    return text
            return ""

        simkl_id = _first(item.get("simkl_id"), source_ids.get("simkl"))
        if simkl_id.isdigit():
            ids["simkl"] = int(simkl_id)
        imdb_id = _first(item.get("imdb_id"), source_ids.get("imdb"))
        if imdb_id:
            ids["imdb"] = imdb_id
        tmdb_id = _first(item.get("tmdb_id"), source_ids.get("tmdb"))
        if tmdb_id:
            ids["tmdb"] = tmdb_id
        tvdb_id = _first(item.get("tvdb_id"), source_ids.get("tvdb"))
        if tvdb_id:
            ids["tvdb"] = tvdb_id
        mal_id = _first(item.get("mal_id"), source_ids.get("mal"))
        if mal_id:
            ids["mal"] = mal_id
        anilist_id = _first(item.get("anilist_id"), source_ids.get("anilist"))
        if anilist_id.isdigit():
            ids["anilist"] = int(anilist_id)
        anidb_id = _first(item.get("anidb_id"), source_ids.get("anidb"))
        if anidb_id:
            ids["anidb"] = anidb_id
        kitsu_id = _first(item.get("kitsu_id"), source_ids.get("kitsu"))
        if kitsu_id.isdigit():
            ids["kitsu"] = int(kitsu_id)
        return ids

    @classmethod
    def _build_sync_payload(
        cls,
        items: list[dict],
        *,
        to_list: str = "",
        with_watched_at: bool = False,
        episode_scoped: bool = False,
    ) -> dict:
        """Group canonical items into SIMKL's {movies, shows} payload shape.

        SIMKL groups by movies/shows like Trakt, but anime lives under `shows`
        unless it is a film, and the target list is named per item via `to`.

        ``episode_scoped`` guards the history endpoints. A show entry carrying no
        ``seasons`` tells SIMKL the whole show was watched, so a row that names
        only the series is dropped rather than sent — otherwise watching one
        episode marks every season the user has never seen.

        For a show the play timestamp belongs on the *episode*, not on the show
        entry: episodes of one show are grouped under a single entry, so a
        show-level ``watched_at`` would stamp the first episode's date onto every
        other episode in the same batch.
        """
        movies: list[dict] = []
        shows_by_key: dict[str, dict] = {}
        dropped = 0

        for item in items:
            ids = cls._write_ids(item)
            if not ids:
                continue
            media_type = str(item.get("media_type") or "").strip().lower()
            entry: dict = {"ids": ids}
            if to_list:
                # v2 requires the destination on each media object; the
                # old top-level form is rejected with ``empty_field``.
                entry["to"] = to_list
            if item.get("title"):
                entry["title"] = item["title"]
            if item.get("year"):
                entry["year"] = item["year"]
            watched_at = item.get("watched_at") if with_watched_at else None

            if media_type == "movie":
                if watched_at:
                    entry["watched_at"] = watched_at
                movies.append(entry)
                continue

            season_number = item.get("season")
            episode_number = item.get("episode")
            try:
                season_number = int(season_number)
                episode_number = int(episode_number)
            except (TypeError, ValueError):
                season_number = episode_number = None
            if season_number is None or episode_number is None:
                if episode_scoped:
                    dropped += 1
                    continue
                shows_by_key.setdefault(json.dumps(ids, sort_keys=True), entry)
                continue

            key = json.dumps(ids, sort_keys=True)
            show = shows_by_key.get(key)
            if show is None:
                show = entry
                shows_by_key[key] = show
            seasons = show.setdefault("seasons", [])
            season = next((s for s in seasons if s.get("number") == season_number), None)
            if season is None:
                season = {"number": season_number, "episodes": []}
                seasons.append(season)
            episode: dict = {"number": episode_number}
            if watched_at:
                episode["watched_at"] = watched_at
            season["episodes"].append(episode)

        payload: dict = {}
        if movies:
            payload["movies"] = movies
        if shows_by_key:
            payload["shows"] = list(shows_by_key.values())
        if dropped:
            payload["_dropped"] = dropped
        return payload

    def _sync_write(
        self,
        path: str,
        items: list[dict],
        *,
        to_list: str = "",
        with_watched_at: bool = False,
        episode_scoped: bool = False,
    ) -> dict:
        totals = {"added": 0, "not_found": 0, "batches": 0}
        for start in range(0, len(items), SIMKL_SYNC_BATCH_SIZE):
            chunk = items[start:start + SIMKL_SYNC_BATCH_SIZE]
            payload = self._build_sync_payload(
                chunk, to_list=to_list, with_watched_at=with_watched_at,
                episode_scoped=episode_scoped,
            )
            dropped = int(payload.pop("_dropped", 0) or 0)
            if dropped:
                logger.warning(
                    "SIMKL %s: skipped %d show row(s) with no episode number — "
                    "sending them would mark the whole show watched",
                    path, dropped,
                )
                totals["not_found"] += dropped
            if not payload:
                continue
            response = self._post(path, payload) or {}
            totals["batches"] += 1
            # SIMKL echoes back what it could not match; everything else is done.
            not_found = response.get("not_found") if isinstance(response, dict) else None
            missed = 0
            if isinstance(not_found, dict):
                missed = sum(len(v) for v in not_found.values() if isinstance(v, list))
            totals["not_found"] += missed
            totals["added"] += max(0, len(chunk) - dropped - missed)
        return totals

    def add_to_list(self, items: list[dict], category: str) -> dict:
        to_list = self._LIST_FOR_CATEGORY.get(category)
        if not to_list:
            raise ValueError(f"SIMKL has no list mapping for category {category!r}")
        return self._sync_write("/sync/add-to-list", items, to_list=to_list)

    def remove_from_list(self, items: list[dict], category: str) -> dict:
        if category not in self._LIST_FOR_CATEGORY:
            raise ValueError(f"SIMKL has no list mapping for category {category!r}")
        # v2's documented untrack/delete-from-list operation is
        # /sync/history/remove; /sync/remove-from-list is a legacy route.
        return self._sync_write("/sync/history/remove", items)

    def add_to_history(self, items: list[dict]) -> dict:
        return self._sync_write(
            "/sync/history", items, with_watched_at=True, episode_scoped=True,
        )

    def remove_from_history(self, items: list[dict]) -> dict:
        return self._sync_write("/sync/history/remove", items, episode_scoped=True)

    # ── Authentication ─────────────────────────────────────────────

    def request_device_authorization(self) -> dict:
        """Start AUTH V2's RFC 8628 device flow (not the legacy PIN API)."""
        data = self._oauth2_post("/oauth2/device", {
            "client_id": self._config.client_id,
            "scope": SIMKL_V2_SCOPE,
        })
        if not data.get("device_code") or not data.get("user_code"):
            raise SimklApiError("invalid_device_response", "SIMKL did not return a device code")
        return data

    def poll_device_authorization(self, device_code: str) -> dict:
        """Poll AUTH V2 and return either a pending OAuth error or saved tokens."""
        try:
            token = self._oauth2_post("/oauth2/token", {
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "client_id": self._config.client_id,
                **({"client_secret": self._config.client_secret} if self._config.client_secret else {}),
                "device_code": device_code,
            })
        except SimklApiError as exc:
            if exc.error in {"authorization_pending", "slow_down", "expired_token", "access_denied", "invalid_client"}:
                return {"status": "expired" if exc.error == "expired_token" else "failed" if exc.error in {"access_denied", "invalid_client"} else "pending", "error": exc.error, "message": str(exc)}
            raise
        return {"status": "approved", **self._apply_v2_tokens(token)}

    # AUTH V1 PIN methods are intentionally retained only for existing/manual
    # V1 connections. New connections use the V2 methods above.

    def request_pin(self) -> dict:
        """Request a SIMKL PIN/device-code payload."""
        data = self._get("/oauth/pin")
        if not data or data.get("result") != "OK":
            raise RuntimeError(f"Failed to request PIN: {data}")
        return data

    def check_pin(self, user_code: str) -> dict | None:
        """Check whether a SIMKL PIN has been approved yet."""
        return self._get(f"/oauth/pin/{quote(user_code, safe='')}")

    def authenticate_pin(self) -> str:
        """Run the SIMKL PIN authentication flow. Returns an access token."""
        data = self.request_pin()

        user_code = data["user_code"]
        verification_url = data["verification_url"]
        interval = data.get("interval", 5)
        expires_in = data.get("expires_in", 900)

        print(f"\n  1. Go to: {verification_url}")
        print(f"  2. Enter code: {user_code}\n")

        try:
            webbrowser.open(f"{verification_url}{user_code}")
        except Exception:
            pass  # Non-critical if browser doesn't open

        deadline = time.time() + expires_in
        while time.time() < deadline:
            time.sleep(interval)
            check = self.check_pin(user_code)
            if check and check.get("result") == "OK":
                token = check["access_token"]
                logger.info("Authentication successful")
                return token
            msg = check.get("message", "") if check else ""
            if msg == "Slow down":
                interval += 1
            logger.debug("Waiting for user authorization... (%s)", msg)

        raise TimeoutError("PIN authentication timed out")

    # ── Watchlist fetching ─────────────────────────────────────────

    def get_watching(self, media_types: list[str] | None = None) -> dict[str, list[dict]]:
        """Fetch items with status 'watching', grouped by media type."""
        return self.get_status(SIMKL_STATUS_WATCHING, media_types)

    def get_plan_to_watch(self, media_types: list[str] | None = None) -> dict[str, list[dict]]:
        """Fetch items with status 'plantowatch', grouped by media type."""
        return self.get_status(SIMKL_STATUS_PLAN_TO_WATCH, media_types)

    # ── Custom lists (read-only API beta) ──────────────────────────

    def _require_custom_list_write(self) -> None:
        if self._config.auth_version != "v2" or not self._config.access_token:
            raise ValueError("SIMKL Custom Lists require AUTH V2 with media:write and PRO/VIP")

    def create_custom_list(self, name: str, media_type: str, visibility: str = "private") -> dict:
        self._require_custom_list_write()
        if media_type not in {"movies", "tv", "anime"}:
            raise ValueError("Choose Movies, TV, or Anime for the SIMKL list")
        if not str(name).strip():
            raise ValueError("A list name is required")
        with _CUSTOM_LIST_WRITE_LOCK:
            _CUSTOM_LIST_WRITE_LIMITER.wait(self._cancel_requested_callback)
            result = self._post("/lists", {"name": str(name).strip(), "media_type": media_type,
                                           "privacy": "public" if visibility == "public" else "private"})
        if not isinstance(result, dict) or not result.get("id"):
            raise RuntimeError("SIMKL did not confirm the created list")
        return result

    def change_custom_list_items(self, list_id: str, items: list[dict], action: str) -> dict:
        self._require_custom_list_write()
        if action not in {"add", "remove"} or not str(list_id).isdigit():
            raise ValueError("Invalid SIMKL list action or id")
        totals = {"added": 0, "deleted": 0, "not_found": 0}
        suffix = "/remove" if action == "remove" else ""
        with _CUSTOM_LIST_WRITE_LOCK:
            for start in range(0, len(items), 100):
                payload = {"movies": [], "shows": [], "anime": []}
                for item in items[start:start + 100]:
                    ids = self._write_ids(item)
                    anime = is_anime(item)
                    if anime and any(ids.get(key) for key in ("simkl", "anilist", "mal", "anidb", "kitsu")):
                        # TMDB/TVDB may point at a whole franchise while native
                        # anime IDs identify the exact cour or film on SIMKL.
                        ids = {key: value for key, value in ids.items()
                               if key in {"simkl", "anilist", "mal", "anidb", "kitsu"}}
                    if not ids:
                        totals["not_found"] += 1
                        continue
                    key = "anime" if anime else "movies" if item.get("media_type") == "movie" else "shows"
                    payload[key].append({"ids": ids})
                if not any(payload.values()):
                    continue
                _CUSTOM_LIST_WRITE_LIMITER.wait(self._cancel_requested_callback)
                response = self._post(f"/lists/{quote(str(list_id), safe='')}/items{suffix}", payload)
                if not isinstance(response, dict) or response.get("error"):
                    raise RuntimeError("SIMKL did not confirm the custom-list write")
                if action == "add":
                    totals["added"] += sum(int(response.get(key) or 0) for key in ("added", "updated", "existing"))
                else:
                    totals["deleted"] += int(response.get("deleted") or 0)
                for key in ("not_found", "wrong_type"):
                    value = response.get(key) or []
                    totals["not_found"] += len(value) if isinstance(value, list) else int(value)
        return totals

    def get_custom_lists(self) -> list[dict]:
        """Return every custom list available to the authenticated user.

        The list index is deliberately not persisted: it is only used while an
        adapter is alive (the frontend already loads source lists lazily), while
        list contents always stay fresh for a sync run.
        """
        settings = self._get("/users/settings") or {}
        account = settings.get("account") if isinstance(settings, dict) else {}
        user_id = account.get("id") if isinstance(account, dict) else None
        if not user_id:
            raise RuntimeError("SIMKL did not return an authenticated account ID")

        lists: list[dict] = []
        page = 1
        while True:
            raw = self._get(f"/lists/user/{quote(str(user_id), safe='')}", {
                "limit": 500, "page": page,
            }) or {}
            if not isinstance(raw, dict):
                break
            if raw.get("error"):
                raise RuntimeError(str(raw.get("message") or raw.get("error")))
            batch = raw.get("lists")
            if not isinstance(batch, list):
                break
            lists.extend(entry for entry in batch if isinstance(entry, dict))
            pagination = raw.get("pagination") if isinstance(raw.get("pagination"), dict) else {}
            total_pages = _safe_lookup_int(pagination.get("total_pages")) or 1
            if page >= total_pages or not batch:
                break
            page += 1
        return lists

    def get_custom_list_items(self, list_id: str | int) -> list[dict]:
        """Fetch and normalize a custom list without caching its contents."""
        list_id = str(list_id or "").strip()
        if not list_id:
            return []
        items: list[dict] = []
        page = 1
        while True:
            raw = self._get(f"/lists/{quote(list_id, safe='')}", {
                "limit": 500, "page": page,
            }) or {}
            if not isinstance(raw, dict):
                break
            # A free account receives this as HTTP 200, without `items`.
            if raw.get("error"):
                raise RuntimeError(str(raw.get("message") or raw.get("error")))
            batch = raw.get("items")
            if not isinstance(batch, list):
                break
            for entry in batch:
                normalized = self._normalize_custom_list_item(entry)
                if normalized:
                    items.append(normalized)
            pagination = raw.get("pagination") if isinstance(raw.get("pagination"), dict) else {}
            total_pages = _safe_lookup_int(pagination.get("total_pages")) or 1
            if page >= total_pages or not batch:
                break
            page += 1
        return items

    def _normalize_custom_list_item(self, entry: object) -> dict | None:
        """Adapt the Custom Lists item shape to the regular SIMKL normalizer."""
        if not isinstance(entry, dict):
            return None
        raw_type = str(entry.get("type") or "").strip().lower()
        media_type = {"movie": "movies", "movies": "movies", "tv": "shows", "show": "shows", "shows": "shows", "anime": "anime"}.get(raw_type)
        if not media_type:
            return None
        media = dict(entry)
        ids = dict(media.get("ids") or {})
        if not ids.get("simkl") and ids.get("simkl_id"):
            ids["simkl"] = ids["simkl_id"]
        # Some custom-list responses carry the SIMKL ID at the item level.
        if not ids.get("simkl") and media.get("id"):
            ids["simkl"] = media["id"]
        media["ids"] = ids
        return self._normalize_item(
            {"movie" if media_type == "movies" else "show": media}, media_type,
        )

    def get_status(self, status: str, media_types: list[str] | None = None) -> dict[str, list[dict]]:
        """Fetch items for any SIMKL watchlist status."""
        return self._fetch_list(status, media_types)

    def _fetch_list(self, status: str, media_types: list[str] | None = None) -> dict[str, list[dict]]:
        """Fetch and normalize items for a given status, grouped by SIMKL media type."""
        grouped: dict[str, list[dict]] = {}
        types_to_process = media_types or ["shows", "movies", "anime"]
        api_status = self._api_status(status)
        requested_status = self._normalize_status(status)

        for media_type in types_to_process:
            api_type = self._api_type(media_type)
            raw = self._get(f"/sync/all-items/{api_type}/{quote(api_status, safe='')}")
            if not raw:
                logger.debug("No items found for status '%s' and type '%s'", status, media_type)
                continue
            raw_items = raw.get(media_type, [])
            items = []
            for entry in raw_items:
                normalized = self._normalize_item(entry, media_type)
                if normalized:
                    item_status = self._normalize_status(normalized.get("status"))
                    if item_status and item_status != requested_status:
                        logger.debug(
                            "Skipping SIMKL %s entry '%s' because it reported status '%s' during '%s' sync",
                            media_type,
                            normalized.get("title", "Unknown"),
                            normalized.get("status"),
                            status,
                        )
                        continue
                    items.append(normalized)
            if items:
                grouped[media_type] = items

        total = sum(len(v) for v in grouped.values())
        logger.info("Fetched %d items for status '%s' across %s", total, status, list(grouped.keys()))
        return grouped

    @staticmethod
    def _api_status(status: str) -> str:
        return SIMKL_API_STATUS_MAP.get(status, status.replace("_", " "))

    @staticmethod
    def _normalize_status(status: object) -> str:
        return SIMKL_NORMALIZED_STATUS_MAP.get(str(status or "").strip().lower(), "")

    @staticmethod
    def _api_type(media_type: str) -> str:
        if media_type not in SIMKL_API_TYPE_MAP:
            raise ValueError(f"Unsupported SIMKL media type: {media_type}")
        return SIMKL_API_TYPE_MAP[media_type]

    def _normalize_item(self, entry: dict, media_type: str) -> dict | None:
        """Normalize a SIMKL list entry to a common format."""
        # Shows and anime use "show" key, movies use "movie" key
        if media_type == "movies":
            media = entry.get("movie")
        else:
            media = entry.get("show")

        if not media:
            return None

        ids = media.get("ids", {})
        root_ids: dict[str, str] = {}
        root_title = None
        movie_like_anime = media_type == "anime" and self._is_movie_like_anime_entry(entry, media)

        # Known SIMKL anime_type values for real anime productions.
        # Non-anime content that ends up in a user's anime list (e.g. Western
        # cartoons, live-action shows) will have an unrecognised or absent type.
        _VALID_ANIME_TYPES = {"tv", "movie", "ova", "ona", "special", "music", "unknown"}

        # Only bound for anime entries below, but read unconditionally when
        # collecting title variants.
        fribb_entry: dict | None = None

        # Determine the PublicMetaDB-compatible media type
        if media_type == "movies":
            pmdb_type = "movie"
        elif media_type == "anime":
            anime_type = str(media.get("anime_type") or "").strip().lower()
            # SIMKL sometimes uses a generic "type" field instead of "anime_type".
            generic_type = str(media.get("type") or "").strip().lower()
            ids_check = media.get("ids", {})
            mal_id = ids_check.get("mal")
            anilist_id = ids_check.get("anilist")
            fribb_entry = self._lookup_exact_anime_mapping(ids_check, media, entry, resolver_mode="list_identity")

            # Gate 1: if anime_type is present it must be a recognised value.
            if anime_type and anime_type not in _VALID_ANIME_TYPES:
                logger.warning(
                    "Skipping SIMKL anime entry '%s' (%s) — unrecognised anime_type '%s'",
                    media.get("title", "Unknown"), media.get("year", ""), anime_type,
                )
                return None

            # Gate 2: exact offline anime identity must exist. This also lets us
            # recover missing AniList/MAL IDs via Fribb's simkl/anidb/imdb links.
            if fribb_entry is None and not mal_id and not anilist_id:
                logger.warning(
                    "Skipping SIMKL anime entry '%s' (%s) — no offline anime identity",
                    media.get("title", "Unknown"), media.get("year", ""),
                )
                return None

            # Gate 3: verify the entry exists in the offline anime map.
            if fribb_entry is None:
                logger.debug(
                    "Skipping SIMKL anime entry '%s' — not found in offline anime map (mal=%s anilist=%s simkl=%s)",
                    media.get("title", "Unknown"), mal_id, anilist_id, ids_check.get("simkl"),
                )
                return None
            self._enrich_ids_from_fribb(ids, fribb_entry)

            # Determine PMDB media type.
            # Determine media type. Fribb is authoritative for "Movie" —
            # SIMKL sometimes misclassifies anime movies as TV/special, so if
            # Fribb says Movie we always trust it over SIMKL's own type fields.
            fribb_type = str(fribb_entry.get("type", "")).strip().lower() if fribb_entry else ""
            if fribb_type == "movie" or movie_like_anime:
                pmdb_type = "movie"
            else:
                effective_type = anime_type or generic_type or fribb_type
                if effective_type in {"movie", "film"}:
                    pmdb_type = "movie"
                elif effective_type:
                    pmdb_type = "tv"
                else:
                    ep_count = media.get("total_episodes") or media.get("episodes")
                    try:
                        ep_count = int(ep_count)
                    except (TypeError, ValueError):
                        ep_count = None
                    pmdb_type = "movie" if ep_count == 1 else "tv"
            if pmdb_type == "tv" and self._should_resolve_anime_root_for_list_entry(entry, media, ids):
                root_ids = self._resolve_anime_root_ids(ids)
                root_title = root_ids.get("root_title")
                if root_ids.get("root_anilist"):
                    ids["root_anilist"] = root_ids["root_anilist"]
                if root_ids.get("root_mal"):
                    ids["root_mal"] = root_ids["root_mal"]
        else:
            pmdb_type = "tv"  # Shows map to "tv"

        return {
            "title": media.get("title", "Unknown"),
            "title_variants": self._title_variants(media, fribb_entry),
            "year": media.get("year"),
            "media_type": pmdb_type,
            "simkl_type": media_type,
            "simkl_id": str(ids["simkl"]) if ids.get("simkl") else None,
            "imdb_id": ids.get("imdb"),
            "tmdb_id": str(ids["tmdb"]) if ids.get("tmdb") else None,
            "mal_id": str(ids["mal"]) if ids.get("mal") else None,
            "anilist_id": str(ids["anilist"]) if ids.get("anilist") else None,
            "root_mal_id": str(root_ids["root_mal"]) if root_ids.get("root_mal") else None,
            "root_anilist_id": str(root_ids["root_anilist"]) if root_ids.get("root_anilist") else None,
            "root_title": root_title,
            "root_episode_offset": int(root_ids["root_episode_offset"]) if root_ids.get("root_episode_offset") else 0,
            # Keep root ids for history/remap helpers, but do not force anime list
            # entries onto the franchise root. Distinct sequel titles like Naruto
            # Shippuden or Fate variants should remain separate PMDB entries.
            "prefer_root_series": False,
            "anime_resolve_mode": "list_identity" if media_type == "anime" else "",
            "anime_identity": self._anime_identity_payload(
                ids,
                title=media.get("title", "Unknown"),
                year=media.get("year"),
                status=entry.get("status"),
                resolver_mode="list_identity",
                media_type=pmdb_type,
                root_ids=root_ids,
                fribb_entry=fribb_entry if media_type == "anime" else None,
            ) if media_type == "anime" else None,
            "anidb_id": str(ids["anidb"]) if ids.get("anidb") else None,
            "tvdb_id": str(ids["tvdb"]) if ids.get("tvdb") else None,
            "ids": ids,
            "status": entry.get("status"),
            "added_at": entry.get("added_to_watchlist_at"),
            "watched_episodes_count": _safe_lookup_int(entry.get("watched_episodes_count")) or 0,
            "total_episodes_count": _safe_lookup_int(
                entry.get("total_episodes_count")
                or media.get("total_episodes")
                or media.get("episodes")
            ) or 0,
        }

    @staticmethod
    def _title_variants(media: dict, fribb_entry: dict | None = None) -> list[str]:
        """Alternate titles for an item, used to widen mapping title checks.

        SIMKL reports a single localized title per item, which frequently differs
        in language from the title PMDB holds.  Any alternate SIMKL supplies —
        plus the slug-derived hint from the Fribb entry — gives the matcher more
        than one chance to recognise a correct mapping.
        """
        candidates = [
            media.get("title"),
            media.get("en_title"),
            media.get("original_title"),
        ]
        alt = media.get("alt_titles")
        if isinstance(alt, (list, tuple)):
            candidates.extend(alt)
        candidates.extend(_fribb.title_hints(fribb_entry))

        variants: list[str] = []
        seen: set[str] = set()
        for candidate in candidates:
            text = str(candidate or "").strip()
            if not text:
                continue
            key = text.casefold()
            if key in seen:
                continue
            seen.add(key)
            variants.append(text)
        return variants

    @staticmethod
    def _enrich_ids_from_fribb(ids: dict, fribb_entry: dict | None) -> None:
        if not isinstance(fribb_entry, dict):
            return
        for target_key, source_key in (
            ("anilist", "anilist_id"),
            ("mal", "mal_id"),
            ("anidb", "anidb_id"),
            ("simkl", "simkl_id"),
            ("tvdb", "tvdb_id"),
        ):
            if ids.get(target_key):
                continue
            value = fribb_entry.get(source_key)
            if value:
                ids[target_key] = value
        # imdb_id is a list upstream and themoviedb_id a media-type-keyed dict;
        # both need normalizing before they reach an external-mapping lookup,
        # which would otherwise send "['tt0286390']" / "{'tv': 1}" as the id.
        if not ids.get("imdb"):
            imdb_id = _fribb.single_imdb_id(fribb_entry.get("imdb_id"))
            if imdb_id:
                ids["imdb"] = imdb_id
        if not ids.get("tmdb"):
            tmdb_id, _media_type = _fribb.extract_tmdb(fribb_entry.get("themoviedb_id"))
            if tmdb_id:
                ids["tmdb"] = tmdb_id

    def _lookup_exact_anime_mapping(
        self,
        ids: dict,
        media: dict,
        entry: dict,
        resolver_mode: str = "list_identity",
    ) -> dict | None:
        use_soft_ids = resolver_mode in {"history_identity", "resume_identity"}
        return _anime_maps.lookup_fribb(
            anilist_id=_safe_lookup_int(ids.get("anilist") or entry.get("anilist_id") or media.get("anilist_id")),
            mal_id=_safe_lookup_int(ids.get("mal") or entry.get("mal_id") or media.get("mal_id")),
            anidb_id=_safe_lookup_int(ids.get("anidb") or entry.get("anidb_id") or media.get("anidb_id")),
            simkl_id=_safe_lookup_int(ids.get("simkl") or entry.get("simkl_id") or media.get("simkl_id")),
            tmdb_id=_safe_lookup_int(ids.get("tmdb") or entry.get("tmdb_id") or media.get("tmdb_id")) if use_soft_ids else None,
            imdb_id=(str(ids.get("imdb") or entry.get("imdb_id") or media.get("imdb_id") or "").strip() or None) if use_soft_ids else None,
        )

    @staticmethod
    def _has_anime_identity(ids: dict) -> bool:
        return bool(ids.get("anilist") or ids.get("mal") or ids.get("anidb"))

    @classmethod
    def _should_resolve_anime_root_for_list_entry(cls, entry: dict, media: dict, ids: dict) -> bool:
        if not ids.get("tmdb"):
            return True
        title = str(media.get("title") or entry.get("title") or "").strip()
        return cls._looks_like_seasoned_anime_title(title)

    @staticmethod
    def _looks_like_seasoned_anime_title(title: str) -> bool:
        normalized = title.lower()
        patterns = (
            r"\bseason\s+\d+\b",
            r"\bpart\s+\d+\b",
            r"\bcour\s+\d+\b",
            r"\b\d+(st|nd|rd|th)\s+(season|year|part|cour)\b",
            r"\bii\b|\biii\b|\biv\b|\bv\b",
        )
        return any(re.search(pattern, normalized) for pattern in patterns)

    @classmethod
    def _is_movie_like_anime_entry(cls, entry: dict, show: dict) -> bool:
        return cls._is_movie_like_anime_history(entry, show)

    def _resolve_anime_root_ids(self, ids: dict) -> dict[str, str]:
        anilist_id = ids.get("anilist")
        if not anilist_id:
            # Fallback: resolve the AniList ID from the MAL ID so we can still
            # walk the prequel chain for entries where SIMKL omits anilist.
            mal_id = ids.get("mal")
            if mal_id:
                try:
                    anilist_id = self._lookup_anilist_id_by_mal(int(mal_id))
                except (TypeError, ValueError):
                    pass
        if not anilist_id:
            return {}
        try:
            anilist_int = int(anilist_id)
        except (TypeError, ValueError):
            return {}
        if anilist_int in self._anime_root_cache:
            return dict(self._anime_root_cache[anilist_int])
        root_context = self._get_anime_root_context(anilist_int)
        root_media = root_context.get("root") if isinstance(root_context, dict) else None
        if not isinstance(root_media, dict) or root_media.get("id") == anilist_int:
            self._anime_root_cache[anilist_int] = {}
            return {}
        resolved = {
            "root_anilist": str(root_media["id"]) if root_media.get("id") else "",
            "root_mal": str(root_media["idMal"]) if root_media.get("idMal") else "",
            "root_title": self._anime_root_title(root_media),
            "root_episode_offset": str(root_context.get("episode_offset", 0) or 0) if isinstance(root_context, dict) else "0",
        }
        self._anime_root_cache[anilist_int] = resolved
        return dict(resolved)

    def _get_anime_root_context(self, anilist_id: int) -> dict | None:
        if self._anime_root_client is None:
            from .anilist_client import AniListClient

            self._anime_root_client = AniListClient(AniListConfig())
        get_context = getattr(self._anime_root_client, "_get_root_context", None)
        if callable(get_context):
            return get_context(anilist_id)
        root = self._anime_root_client._get_root_media(anilist_id)
        return {"root": root, "episode_offset": 0}

    def _lookup_anilist_id_by_mal(self, mal_id: int) -> int | None:
        """Return the AniList ID for a given MAL ID, or None if not found."""
        if self._anime_root_client is None:
            from .anilist_client import AniListClient

            self._anime_root_client = AniListClient(AniListConfig())
        get_id = getattr(self._anime_root_client, "get_anilist_id_by_mal", None)
        if callable(get_id):
            return get_id(mal_id)
        return None

    def _get_anime_root_media(self, anilist_id: int) -> dict | None:
        context = self._get_anime_root_context(anilist_id)
        return context.get("root") if isinstance(context, dict) else None

    @staticmethod
    def _anime_root_title(media: dict) -> str | None:
        if not isinstance(media, dict):
            return None
        title = media.get("title")
        if isinstance(title, dict):
            return title.get("english") or title.get("romaji")
        return None

    @staticmethod
    def _anime_identity_payload(
        ids: dict,
        *,
        title: str,
        year: int | None,
        status: str | None = None,
        resolver_mode: str = "list_identity",
        media_type: str = "tv",
        root_ids: dict | None = None,
        fribb_entry: dict | None = None,
    ) -> dict:
        root_ids = root_ids or {}
        # Read the real field name (themoviedb_id, a media-type-keyed dict).
        # The old code read "themoviedb", which does not exist upstream, so this
        # diagnostic was always None for every SIMKL anime item.
        fribb_tmdb_id: int | None = None
        if isinstance(fribb_entry, dict):
            fribb_tmdb_id, _fribb_tmdb_media_type = _fribb.extract_tmdb(
                fribb_entry.get("themoviedb_id") or fribb_entry.get("themoviedb")
            )
        return {
            "anilist_id": str(ids["anilist"]) if ids.get("anilist") else None,
            "mal_id": str(ids["mal"]) if ids.get("mal") else None,
            "anidb_id": str(ids["anidb"]) if ids.get("anidb") else None,
            "fribb_tmdb_id": str(fribb_tmdb_id) if fribb_tmdb_id else None,
            "fribb_type": str(fribb_entry.get("type") or "").strip().upper() if isinstance(fribb_entry, dict) else "",
            "root_anilist_id": str(root_ids["root_anilist"]) if root_ids.get("root_anilist") else None,
            "root_mal_id": str(root_ids["root_mal"]) if root_ids.get("root_mal") else None,
            "root_episode_offset": int(root_ids["root_episode_offset"]) if root_ids.get("root_episode_offset") else 0,
            "title": title,
            "year": year,
            "source_status": status,
            "resolver_mode": resolver_mode,
            "media_type": media_type,
        }

    # ── Activities (for delta sync) ───────────────────────────────

    def get_activities(self) -> dict | None:
        """Fetch last activity timestamps (used for incremental sync)."""
        return self._get("/sync/activities")

    def get_watched_history(self, since: str | None = None) -> list[dict]:
        """Fetch SIMKL completed history as watched-once records."""
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=3) as pool:
            f_movies = pool.submit(self._get_completed_movie_history, since=since)
            f_shows = pool.submit(self._get_show_history, "shows", since=since)
            f_anime = pool.submit(self._get_show_history, "anime", since=since)
            movie_history = f_movies.result()
            show_history = f_shows.result()
            anime_history = f_anime.result()
        history: list[dict] = []
        history.extend(movie_history)
        history.extend(show_history)
        history.extend(anime_history)
        if since:
            history = [item for item in history if self._is_history_after(item, since)]
        deduped = self._dedupe_watched_history(history)
        logger.info(
            "SIMKL watched history summary: movies=%d shows=%d anime=%d total=%d deduped=%d",
            len(movie_history),
            len(show_history),
            len(anime_history),
            len(history),
            len(deduped),
        )
        return deduped

    def get_playback_progress(self, include_next_up_fallback: bool = False) -> list[dict]:
        """Fetch SIMKL playback progress records."""
        raw = self._get("/sync/playback")
        if not raw:
            raw_items = []
        elif isinstance(raw, list):
            raw_items = raw
        elif isinstance(raw, dict):
            raw_items = list(raw.get("movies", [])) + list(raw.get("shows", [])) + list(raw.get("anime", [])) + list(raw.get("items", []))
        else:
            raw_items = []

        entries: list[dict] = []
        for entry in raw_items:
            normalized = self._normalize_playback_entry(entry)
            if normalized:
                entries.append(normalized)
        if include_next_up_fallback:
            entries = self._merge_next_up_resume_fallback(entries)
        return entries

    def save_playback_progress(self, item: dict) -> bool:
        """Store a paused playback in SIMKL's temporary playback feed."""
        tmdb_id = str(item.get("tmdb_id") or "")
        runtime = int(item.get("runtime_ms") or 0)
        position = int(item.get("position_ms") or 0)
        if not tmdb_id.isdigit() or runtime <= 0 or position <= 0:
            return False
        progress = round(100 * position / runtime, 2)
        if not 0 < progress < 80:
            return False
        if item.get("media_type") == "movie":
            media = {"movie": {"ids": {"tmdb": int(tmdb_id)}}}
        else:
            season, episode = item.get("season"), item.get("episode")
            if not str(season or "").isdigit() or not str(episode or "").isdigit():
                return False
            if int(season) < 1 or int(episode) < 1:
                return False
            media = {
                "show": {"ids": {"tmdb": int(tmdb_id), "type": "show"}},
                "episode": {"season": int(season), "number": int(episode)},
            }
        response = self._post("/scrobble/pause", {**media, "progress": progress})
        return isinstance(response, dict) and response.get("action") == "pause"

    def _merge_next_up_resume_fallback(self, entries: list[dict]) -> list[dict]:
        merged = list(entries)
        seen = {self._resume_identity_key(item) for item in entries if self._resume_identity_key(item)}
        fallback_items = self._get_next_up_resume_fallback()
        added = 0
        for item in fallback_items:
            key = self._resume_identity_key(item)
            if not key or key in seen:
                continue
            seen.add(key)
            merged.append(item)
            added += 1
        logger.info("SIMKL next-up resume fallback added %d entries", added)
        return merged

    def _get_next_up_resume_fallback(self) -> list[dict]:
        entries: list[dict] = []
        for media_key in ("shows", "anime"):
            for status in (SIMKL_STATUS_WATCHING, SIMKL_STATUS_ON_HOLD):
                entries.extend(self._get_next_up_resume_for_status(media_key, status))
        return entries

    def _get_next_up_resume_for_status(self, media_key: str, status: str) -> list[dict]:
        api_type = self._api_type(media_key)
        raw = self._get(
            f"/sync/all-items/{api_type}/{quote(self._api_status(status), safe='')}",
            params={"extended": "full"},
        )
        items = []
        if isinstance(raw, list):
            items = raw
        elif isinstance(raw, dict):
            if isinstance(raw.get(media_key), list):
                items = raw.get(media_key, [])
            elif media_key == "shows" and isinstance(raw.get("tv"), list):
                items = raw.get("tv", [])
            elif media_key == "shows" and isinstance(raw.get("shows"), list):
                items = raw.get("shows", [])
            elif media_key == "anime" and isinstance(raw.get("anime"), list):
                items = raw.get("anime", [])
            elif media_key == "anime" and isinstance(raw.get("shows"), list):
                items = raw.get("shows", [])

        progress_entries: list[dict] = []
        for entry in items:
            normalized = self._normalize_next_up_resume_entry(entry, media_key)
            if normalized:
                progress_entries.append(normalized)
        logger.info(
            "SIMKL %s next-up fallback status '%s' yielded %d resume entries",
            media_key,
            status,
            len(progress_entries),
        )
        return progress_entries

    def _normalize_next_up_resume_entry(self, entry: dict, media_key: str) -> dict | None:
        show = self._show_payload(entry)
        if not isinstance(show, dict):
            return None

        next_candidate = entry.get("next_to_watch") or show.get("next_to_watch")
        if isinstance(next_candidate, list):
            next_candidate = next((item for item in next_candidate if isinstance(item, dict)), None)
        if not isinstance(next_candidate, dict):
            return None

        season = next_candidate.get("season")
        episode = next_candidate.get("number") or next_candidate.get("episode")
        runtime_minutes = next_candidate.get("runtime") or show.get("runtime") or entry.get("runtime")
        try:
            season = int(season)
            episode = int(episode)
            runtime_minutes = float(runtime_minutes)
        except (TypeError, ValueError):
            return None
        if season <= 0 or episode <= 0 or runtime_minutes <= 0:
            return None

        ids = show.get("ids", {}) or {}
        root_ids: dict[str, str] = {}
        root_title = None
        if media_key == "anime":
            root_ids = self._resolve_anime_root_ids(ids)
            root_title = root_ids.get("root_title")
            if root_ids.get("root_anilist"):
                ids["root_anilist"] = root_ids["root_anilist"]
            if root_ids.get("root_mal"):
                ids["root_mal"] = root_ids["root_mal"]

        runtime_ms = int(runtime_minutes * 60_000)
        # PublicMetaDB ignores very tiny progress values, so keep this as a small
        # "start of next episode" bookmark rather than pretending it's exact playback.
        position_ms = max(1, int(round(runtime_ms * 0.05)))
        return {
            "tmdb_id": _safe_lookup_int(ids.get("tmdb")),
            "media_type": "tv",
            "season": season,
            "episode": episode,
            "position_ms": position_ms,
            "runtime_ms": runtime_ms,
            "progress": 5.0,
            "paused_at": (
                entry.get("last_watched_at")
                or entry.get("last_watched")
                or show.get("last_watched_at")
                or show.get("last_watched")
            ),
            "title": show.get("title", "Unknown"),
            "year": show.get("year"),
            "simkl_type": media_key,
            "imdb_id": ids.get("imdb"),
            "mal_id": str(ids["mal"]) if ids.get("mal") else None,
            "anilist_id": str(ids["anilist"]) if ids.get("anilist") else None,
            "root_mal_id": str(root_ids["root_mal"]) if root_ids.get("root_mal") else None,
            "root_anilist_id": str(root_ids["root_anilist"]) if root_ids.get("root_anilist") else None,
            "root_title": root_title,
            "root_episode_offset": int(root_ids["root_episode_offset"]) if root_ids.get("root_episode_offset") else 0,
            "anime_resolve_mode": "resume_identity" if media_key == "anime" else "",
            "anime_identity": self._anime_identity_payload(
                ids,
                title=show.get("title", "Unknown"),
                year=show.get("year"),
                status=entry.get("status"),
                resolver_mode="resume_identity",
                media_type="tv",
                root_ids=root_ids,
            ) if media_key == "anime" else None,
            "anidb_id": str(ids["anidb"]) if ids.get("anidb") else None,
            "tvdb_id": str(ids["tvdb"]) if ids.get("tvdb") else None,
            "ids": ids,
            "resume_fallback": "next_up",
        }

    @staticmethod
    def _resume_identity_key(item: dict) -> str:
        tmdb_id = item.get("tmdb_id")
        media_type = item.get("media_type")
        if not tmdb_id or not media_type:
            return ""
        season = item.get("season")
        episode = item.get("episode")
        return f"{tmdb_id}:{media_type}:{season if season is not None else ''}:{episode if episode is not None else ''}"

    def _get_completed_movie_history(self, since: str | None = None) -> list[dict]:
        params = {"extended": "full"}
        if since:
            params["date_from"] = since
        raw = self._get("/sync/all-items/movies/completed", params=params)
        items = raw.get("movies", []) if isinstance(raw, dict) else []
        history: list[dict] = []
        for entry in items:
            movie = entry.get("movie") if isinstance(entry, dict) else None
            if not isinstance(movie, dict):
                continue
            ids = movie.get("ids", {}) or {}
            watched_at = (
                entry.get("watched_at")
                or entry.get("last_watched_at")
                or entry.get("last_watched")
                or movie.get("watched_at")
            )
            history.append({
                "tmdb_id": _safe_lookup_int(ids.get("tmdb")),
                "media_type": "movie",
                "simkl_type": "movies",
                "watched_at": watched_at,
                "title": movie.get("title", "Unknown"),
                "year": movie.get("year"),
                "imdb_id": ids.get("imdb"),
                "ids": ids,
            })
        return history

    def _get_show_history(self, media_key: str, since: str | None = None) -> list[dict]:
        history: list[dict] = []
        for status in SIMKL_HISTORY_STATUS_SCAN_ORDER:
            self._check_cancelled()
            history.extend(self._get_show_history_for_status(media_key, status, since=since))
        return history

    @staticmethod
    def _fribb_confirms_anime(show: dict) -> bool:
        """Return True if the show is present in the offline anime map."""
        ids = show.get("ids", {}) or {}
        entry = _anime_maps.lookup_fribb(
            anilist_id=_safe_lookup_int(ids.get("anilist")),
            mal_id=_safe_lookup_int(ids.get("mal")),
            anidb_id=_safe_lookup_int(ids.get("anidb")),
            simkl_id=_safe_lookup_int(ids.get("simkl")),
            tmdb_id=_safe_lookup_int(ids.get("tmdb")),
            imdb_id=str(ids.get("imdb") or "").strip() or None,
        )
        if entry is not None:
            return True
        return bool(ids.get("anilist") or ids.get("mal") or ids.get("anidb"))

    @classmethod
    def _history_entry_can_be_treated_as_anime(cls, entry: dict, show: dict) -> bool:
        if cls._fribb_confirms_anime(show):
            return True
        ids = show.get("ids", {}) or {}
        if ids.get("tmdb"):
            return bool(
                show.get("anime_type")
                or entry.get("anime_type")
                or cls._history_seasons(entry, show)
                or cls._history_episodes(entry, show)
                or cls._history_last_watched_episodes(entry, show)
                or entry.get("watched_episodes_count")
                or entry.get("total_episodes_count")
                or entry.get("last_watched_at")
                or entry.get("last_watched")
            )
        return False

    def _get_show_history_for_status(self, media_key: str, status: str, since: str | None = None) -> list[dict]:
        api_type = self._api_type(media_key)
        params = {"extended": "full", "episode_watched_at": "yes"}
        # Completed and dropped entries omit episode rows unless this is set;
        # without it SyncMeta would miss a user's full watched baseline.
        if status in {SIMKL_STATUS_COMPLETED, SIMKL_STATUS_DROPPED}:
            params["include_all_episodes"] = "yes"
        if since:
            params["date_from"] = since
        raw = self._get(
            f"/sync/all-items/{api_type}/{quote(self._api_status(status), safe='')}",
            params=params,
        )
        items = []
        if isinstance(raw, list):
            items = raw
        elif isinstance(raw, dict):
            if isinstance(raw.get(media_key), list):
                items = raw.get(media_key, [])
            elif media_key == "shows" and isinstance(raw.get("tv"), list):
                items = raw.get("tv", [])
            elif media_key == "shows" and isinstance(raw.get("shows"), list):
                items = raw.get("shows", [])
            elif media_key == "anime" and isinstance(raw.get("anime"), list):
                items = raw.get("anime", [])
            elif media_key == "anime" and isinstance(raw.get("shows"), list):
                items = raw.get("shows", [])
        history: list[dict] = []
        for entry in items:
            show = self._show_payload(entry)
            if not isinstance(show, dict):
                continue
            # Apply the same Fribb anime gate used for list sync — skip non-anime
            # content (Soccer Aid, Popeye, etc.) that ended up in the anime history.
            if media_key == "anime" and not self._history_entry_can_be_treated_as_anime(entry, show):
                logger.debug(
                    "Skipping SIMKL anime history entry '%s' — no trusted anime identity",
                    show.get("title", "Unknown"),
                )
                continue
            history.extend(self._extract_episode_history(entry, show, media_key))
        logger.info(
            "  SIMKL %s / %s: %d shows → %d episode entries",
            media_key,
            status,
            len(items),
            len(history),
        )
        if items:
            logger.debug(
                "  SIMKL %s / %s sample: %s",
                media_key,
                status,
                self._describe_history_entry(items[0]),
            )
        return history

    def _extract_episode_history(self, entry: dict, show: dict, media_key: str) -> list[dict]:
        history: list[dict] = []
        seen: set[tuple[int, int]] = set()
        ids = show.get("ids", {}) or {}
        if media_key == "anime":
            fribb_entry = self._lookup_exact_anime_mapping(ids, show, entry, resolver_mode="history_identity")
            self._enrich_ids_from_fribb(ids, fribb_entry)
        title = show.get("title", "Unknown")
        tmdb_id = _safe_lookup_int(ids.get("tmdb"))
        root_ids = self._resolve_anime_root_ids(ids) if media_key == "anime" else {}
        if root_ids.get("root_anilist"):
            ids["root_anilist"] = root_ids["root_anilist"]
        if root_ids.get("root_mal"):
            ids["root_mal"] = root_ids["root_mal"]
        fallback_watched_at = (
            entry.get("last_watched_at")
            or entry.get("last_watched")
            or show.get("last_watched_at")
            or show.get("last_watched")
        )

        if media_key == "anime" and self._is_movie_like_anime_history(entry, show):
            return [{
                "tmdb_id": tmdb_id,
                "media_type": "movie",
                "watched_at": fallback_watched_at,
                "title": title,
                "year": show.get("year"),
                "simkl_type": media_key,
                "imdb_id": ids.get("imdb"),
                "mal_id": str(ids["mal"]) if ids.get("mal") else None,
                "anilist_id": str(ids["anilist"]) if ids.get("anilist") else None,
                "root_mal_id": str(root_ids["root_mal"]) if root_ids.get("root_mal") else None,
                "root_anilist_id": str(root_ids["root_anilist"]) if root_ids.get("root_anilist") else None,
                "root_title": root_ids.get("root_title"),
                "root_episode_offset": int(root_ids["root_episode_offset"]) if root_ids.get("root_episode_offset") else 0,
                "anime_resolve_mode": "history_identity",
                "anime_identity": self._anime_identity_payload(
                    ids,
                    title=title,
                    year=show.get("year"),
                    status=entry.get("status"),
                    resolver_mode="history_identity",
                    media_type="movie",
                    root_ids=root_ids,
                ),
                "anidb_id": str(ids["anidb"]) if ids.get("anidb") else None,
                "tvdb_id": str(ids["tvdb"]) if ids.get("tvdb") else None,
                "ids": ids,
            }]

        def add_episode(
            season: int | None, episode: int | None, watched_at: str | None,
            replaces_episode: str | None = None, coordinates_are_tmdb: bool = False,
        ) -> None:
            if season is None or episode is None:
                return
            key = (int(season), int(episode))
            if key in seen:
                return
            seen.add(key)
            row = {
                "tmdb_id": tmdb_id,
                "media_type": "tv",
                "season": int(season),
                "episode": int(episode),
                "watched_at": watched_at,
                "title": title,
                "year": show.get("year"),
                "simkl_type": media_key,
                "imdb_id": ids.get("imdb"),
                "mal_id": str(ids["mal"]) if ids.get("mal") else None,
                "anilist_id": str(ids["anilist"]) if ids.get("anilist") else None,
                "root_mal_id": str(root_ids["root_mal"]) if root_ids.get("root_mal") else None,
                "root_anilist_id": str(root_ids["root_anilist"]) if root_ids.get("root_anilist") else None,
                "root_title": root_ids.get("root_title"),
                "root_episode_offset": int(root_ids["root_episode_offset"]) if root_ids.get("root_episode_offset") else 0,
                "anime_resolve_mode": "history_identity" if media_key == "anime" else "",
                "anime_identity": self._anime_identity_payload(
                    ids,
                    title=title,
                    year=show.get("year"),
                    status=entry.get("status"),
                    resolver_mode="history_identity",
                    media_type="tv",
                    root_ids=root_ids,
                ) if media_key == "anime" else None,
                "anidb_id": str(ids["anidb"]) if ids.get("anidb") else None,
                "tvdb_id": str(ids["tvdb"]) if ids.get("tvdb") else None,
                "ids": ids,
            }
            if replaces_episode:
                row["_syncmeta_replaces_episode"] = str(replaces_episode)
            if coordinates_are_tmdb:
                row["_syncmeta_tmdb_coordinates"] = True
            history.append(row)

        for season_entry in self._history_seasons(entry, show):
            season_number = season_entry.get("number") or season_entry.get("season")
            for episode_entry in season_entry.get("episodes", []) or []:
                add_episode(
                    season_number,
                    episode_entry.get("number") or episode_entry.get("episode"),
                    episode_entry.get("watched_at") or episode_entry.get("last_watched_at") or fallback_watched_at,
                )

        for episode_entry in self._history_episodes(entry, show):
            add_episode(
                episode_entry.get("season"),
                episode_entry.get("number") or episode_entry.get("episode"),
                episode_entry.get("watched_at") or episode_entry.get("last_watched_at") or fallback_watched_at,
            )

        for episode_entry in self._history_last_watched_episodes(entry, show):
            add_episode(
                episode_entry.get("season"),
                episode_entry.get("number") or episode_entry.get("episode"),
                episode_entry.get("watched_at") or episode_entry.get("last_watched_at") or fallback_watched_at,
            )

        synthesized = self._synthesize_episode_history_from_counts(entry, show, media_key)
        if not history:
            for episode in synthesized:
                if episode.get("aggregate_watched_count"):
                    history.append(episode)
                    continue
                add_episode(
                    episode.get("season"),
                    episode.get("number") or episode.get("episode"),
                    episode.get("watched_at") or episode.get("last_watched_at"),
                    episode.get("_syncmeta_replaces_episode"),
                    bool(episode.get("_syncmeta_tmdb_coordinates")),
                )
        elif media_key == "anime":
            for episode in synthesized:
                if episode.get("aggregate_watched_count"):
                    continue
                add_episode(
                    episode.get("season"),
                    episode.get("number") or episode.get("episode"),
                    episode.get("watched_at") or episode.get("last_watched_at") or fallback_watched_at,
                    episode.get("_syncmeta_replaces_episode"),
                    bool(episode.get("_syncmeta_tmdb_coordinates")),
                )

        return history

    @staticmethod
    def _is_movie_like_anime_history(entry: dict, show: dict) -> bool:
        # Check every field SIMKL might use to signal "this is a movie".
        type_str = str(
            entry.get("anime_type")
            or show.get("anime_type")
            or entry.get("type")
            or show.get("type")
            or ""
        ).strip().lower()
        if type_str in {"movie", "film"}:
            return True
        episodes = entry.get("episodes") or show.get("episodes")
        seasons = entry.get("seasons") or show.get("seasons")
        try:
            total_episodes = int(entry.get("total_episodes_count") or show.get("total_episodes_count") or 0)
        except (TypeError, ValueError):
            total_episodes = 0
        if total_episodes == 1 and not episodes and not seasons:
            return True
        return False

    def _normalize_playback_entry(self, entry: dict) -> dict | None:
        if not isinstance(entry, dict):
            return None

        movie = entry.get("movie")
        show = self._show_payload(entry)
        episode = entry.get("episode")
        anime_mapping = None

        if isinstance(movie, dict):
            ids = movie.get("ids", {}) or {}
            anime_mapping = self._lookup_exact_anime_mapping(ids, movie, entry, resolver_mode="resume_identity")
            self._enrich_ids_from_fribb(ids, anime_mapping)
            tmdb_id = ids.get("tmdb")
            runtime_minutes = entry.get("runtime") or movie.get("runtime")
            progress = self._playback_progress_percent(entry)
            if not tmdb_id or runtime_minutes in (None, 0) or progress is None:
                return None
            runtime_ms = int(float(runtime_minutes) * 60_000)
            position_ms = int(round(runtime_ms * (progress / 100.0)))
            return {
                "tmdb_id": _safe_lookup_int(tmdb_id),
                "media_type": "movie",
                "position_ms": position_ms,
                "runtime_ms": runtime_ms,
                "progress": progress,
                "paused_at": entry.get("updated_at") or entry.get("paused_at"),
                "title": movie.get("title", "Unknown"),
                "year": movie.get("year"),
                "imdb_id": ids.get("imdb"),
                "mal_id": str(ids["mal"]) if ids.get("mal") else None,
                "anilist_id": str(ids["anilist"]) if ids.get("anilist") else None,
                "anidb_id": str(ids["anidb"]) if ids.get("anidb") else None,
                "tvdb_id": str(ids["tvdb"]) if ids.get("tvdb") else None,
                "anime_resolve_mode": "resume_identity" if anime_mapping else "",
                "anime_identity": self._anime_identity_payload(
                    ids,
                    title=movie.get("title", "Unknown"),
                    year=movie.get("year"),
                    resolver_mode="resume_identity",
                    media_type="movie",
                    fribb_entry=anime_mapping,
                ) if anime_mapping else None,
                "ids": ids,
            }

        if isinstance(show, dict) and isinstance(episode, dict):
            show_ids = show.get("ids", {}) or {}
            if str(entry.get("type") or show.get("type") or show.get("anime_type") or "").strip():
                anime_mapping = self._lookup_exact_anime_mapping(show_ids, show, entry, resolver_mode="resume_identity")
                self._enrich_ids_from_fribb(show_ids, anime_mapping)
            tmdb_id = show_ids.get("tmdb")
            runtime_minutes = entry.get("runtime") or episode.get("runtime")
            progress = self._playback_progress_percent(entry)
            season = episode.get("season")
            number = episode.get("number") or episode.get("episode")
            if runtime_minutes in (None, 0) or progress is None or season is None or number is None:
                return None
            runtime_ms = int(float(runtime_minutes) * 60_000)
            position_ms = int(round(runtime_ms * (progress / 100.0)))
            return {
                "tmdb_id": _safe_lookup_int(tmdb_id),
                "media_type": "tv",
                "season": int(season),
                "episode": int(number),
                "position_ms": position_ms,
                "runtime_ms": runtime_ms,
                "progress": progress,
                "paused_at": entry.get("updated_at") or entry.get("paused_at"),
                "title": show.get("title", "Unknown"),
                "year": show.get("year"),
                "imdb_id": show_ids.get("imdb"),
                "mal_id": str(show_ids["mal"]) if show_ids.get("mal") else None,
                "anilist_id": str(show_ids["anilist"]) if show_ids.get("anilist") else None,
                "anidb_id": str(show_ids["anidb"]) if show_ids.get("anidb") else None,
                "tvdb_id": str(show_ids["tvdb"]) if show_ids.get("tvdb") else None,
                "anime_resolve_mode": "resume_identity" if anime_mapping else "",
                "anime_identity": self._anime_identity_payload(
                    show_ids,
                    title=show.get("title", "Unknown"),
                    year=show.get("year"),
                    resolver_mode="resume_identity",
                    media_type="tv",
                    fribb_entry=anime_mapping,
                ) if anime_mapping else None,
                "ids": show_ids,
            }

        return None

    @staticmethod
    def _watched_history_key(item: dict) -> tuple:
        return (
            item.get("tmdb_id"),
            item.get("media_type"),
            item.get("season"),
            item.get("episode"),
            item.get("title"),
            item.get("watched_at"),
        )

    def _dedupe_watched_history(self, history: list[dict]) -> list[dict]:
        deduped: list[dict] = []
        seen: set[tuple] = set()
        for item in history:
            key = self._watched_history_key(item)
            if key in seen:
                continue
            seen.add(key)
            deduped.append(item)
        return deduped

    @staticmethod
    def _parse_history_datetime(value: str | None) -> datetime | None:
        if not value:
            return None
        candidate = str(value).strip()
        if not candidate:
            return None
        try:
            if candidate.endswith("Z"):
                candidate = candidate[:-1] + "+00:00"
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    def _is_history_after(self, item: dict, since: str) -> bool:
        if item.get("cursor_exempt"):
            return True
        watched_at = self._parse_history_datetime(item.get("watched_at"))
        since_dt = self._parse_history_datetime(since)
        if since_dt is None:
            return True
        if watched_at is None:
            return False
        return watched_at > since_dt

    @staticmethod
    def _describe_history_entry(entry: dict) -> dict:
        show = SimklClient._show_payload(entry) if isinstance(entry, dict) else None
        return {
            "entry_keys": sorted(entry.keys()) if isinstance(entry, dict) else [],
            "show_keys": sorted(show.keys()) if isinstance(show, dict) else [],
            "title": show.get("title") if isinstance(show, dict) else None,
            "status": entry.get("status") if isinstance(entry, dict) else None,
            "has_seasons": bool(entry.get("seasons")) if isinstance(entry, dict) else False,
            "season_count": len(entry.get("seasons", []) or []) if isinstance(entry, dict) else 0,
            "has_episodes": bool(entry.get("episodes")) if isinstance(entry, dict) else False,
            "episode_count": len(entry.get("episodes", []) or []) if isinstance(entry, dict) else 0,
            "first_season_keys": sorted((entry.get("seasons", [{}]) or [{}])[0].keys()) if isinstance(entry, dict) and entry.get("seasons") else [],
            "first_episode_keys": sorted((entry.get("episodes", [{}]) or [{}])[0].keys()) if isinstance(entry, dict) and entry.get("episodes") else [],
        }

    @staticmethod
    def _show_payload(entry: dict) -> dict | None:
        for key in ("show", "anime", "series", "tv_show"):
            value = entry.get(key)
            if isinstance(value, dict):
                return value
        if isinstance(entry, dict) and isinstance(entry.get("ids"), dict):
            if entry.get("title") or entry.get("name"):
                return entry
        return None

    @staticmethod
    def _history_seasons(entry: dict, show: dict) -> list[dict]:
        sources = [entry.get("seasons"), show.get("seasons")]
        for value in sources:
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        return []

    @staticmethod
    def _history_episodes(entry: dict, show: dict) -> list[dict]:
        sources = [entry.get("episodes"), show.get("episodes")]
        for value in sources:
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        return []

    @staticmethod
    def _history_last_watched_episodes(entry: dict, show: dict) -> list[dict]:
        # Only use actual last-watched fields — next_to_watch is the NEXT
        # unwatched episode, not a watched one, so it must NOT be included here.
        #
        # "last_episode" is SIMKL show metadata — the most recently aired episode
        # of the series (e.g. S15E20 "Carry On" for Supernatural), NOT the last
        # episode the user watched.  We must only include it when it carries an
        # explicit watched_at timestamp, which proves the user actually watched it.
        def _episode_is_user_watched(ep: dict) -> bool:
            return bool(ep.get("watched_at") or ep.get("last_watched_at"))

        episodes: list[dict] = []
        for candidate in [entry.get("last_watched_episode"), show.get("last_watched_episode")]:
            if isinstance(candidate, dict):
                episodes.append(candidate)
            elif isinstance(candidate, list):
                episodes.extend(item for item in candidate if isinstance(item, dict))

        for candidate in [entry.get("last_episode"), show.get("last_episode")]:
            if isinstance(candidate, dict):
                if _episode_is_user_watched(candidate):
                    episodes.append(candidate)
            elif isinstance(candidate, list):
                episodes.extend(
                    item for item in candidate
                    if isinstance(item, dict) and _episode_is_user_watched(item)
                )
        return episodes

    def _synthesize_episode_history_from_counts(self, entry: dict, show: dict, media_key: str) -> list[dict]:
        if media_key != "anime":
            return []

        ids = show.get("ids", {}) or {}
        root_ids = self._resolve_anime_root_ids(ids)
        if root_ids.get("root_anilist"):
            ids["root_anilist"] = root_ids["root_anilist"]
        if root_ids.get("root_mal"):
            ids["root_mal"] = root_ids["root_mal"]
        watched_count = entry.get("watched_episodes_count")
        total_count = entry.get("total_episodes_count")
        try:
            watched_total = int(watched_count or 0)
        except (TypeError, ValueError):
            return []
        if watched_total <= 0:
            return []

        try:
            total_episodes = int(total_count or watched_total)
        except (TypeError, ValueError):
            total_episodes = watched_total

        watched_total = min(watched_total, total_episodes) if total_episodes > 0 else watched_total
        if watched_total <= 0:
            return []

        watched_at = (
            entry.get("last_watched_at")
            or entry.get("last_watched")
            or show.get("last_watched_at")
            or show.get("last_watched")
        )
        tmdb_raw = ids.get("tmdb")
        try:
            tmdb_id = int(tmdb_raw) if tmdb_raw else None
        except (TypeError, ValueError):
            tmdb_id = None

        if tmdb_id:
            episodes = self._episode_rows_from_tmdb_plan(tmdb_id, watched_total, watched_at)
            if episodes:
                return episodes

        # TMDB plan scraping failed or TMDB ID is missing.  Fall back to
        # synthesising individual Season 1 episode rows directly so that these
        # entries are added even when history already has a last_watched_episode
        # record (the elif-anime branch in _extract_episode_history skips
        # aggregate items, which caused the "only 1 episode imported" bug).
        # _remap_simkl_anime_history_item will later fix season mapping for
        # multi-season shows via Fribb/anime-seasons data.
        common = {
            "tmdb_id": tmdb_id,
            "media_type": "tv",
            "simkl_type": media_key,
            "watched_at": watched_at,
            "title": show.get("title", "Unknown"),
            "year": show.get("year"),
            "imdb_id": ids.get("imdb"),
            "mal_id": str(ids["mal"]) if ids.get("mal") else None,
            "anilist_id": str(ids["anilist"]) if ids.get("anilist") else None,
            "root_mal_id": str(root_ids["root_mal"]) if root_ids.get("root_mal") else None,
            "root_anilist_id": str(root_ids["root_anilist"]) if root_ids.get("root_anilist") else None,
            "root_title": root_ids.get("root_title"),
            "root_episode_offset": int(root_ids["root_episode_offset"]) if root_ids.get("root_episode_offset") else 0,
            "anime_resolve_mode": "history_identity",
            "anime_identity": self._anime_identity_payload(
                ids,
                title=show.get("title", "Unknown"),
                year=show.get("year"),
                status=entry.get("status"),
                resolver_mode="history_identity",
                media_type="tv",
                root_ids=root_ids,
            ),
            "anidb_id": str(ids["anidb"]) if ids.get("anidb") else None,
            "tvdb_id": str(ids["tvdb"]) if ids.get("tvdb") else None,
            "ids": ids,
            "cursor_exempt": True,
        }
        return [
            {**common, "season": 1, "number": i}
            for i in range(1, watched_total + 1)
        ]

    def expand_aggregate_history_item(self, item: dict) -> list[dict]:
        watched_total = item.get("aggregate_watched_count")
        if watched_total in (None, "", 0):
            return []
        try:
            tmdb_id = int(item.get("tmdb_id") or 0)
            watched_total = int(watched_total)
        except (TypeError, ValueError):
            return []
        if tmdb_id <= 0 or watched_total <= 0:
            return []
        watched_at = item.get("watched_at")
        expanded = self._episode_rows_from_tmdb_plan(tmdb_id, watched_total, watched_at)
        return [
            {
                **item,
                "season": row["season"],
                "episode": row["number"],
                "_syncmeta_tmdb_coordinates": True,
                **({"_syncmeta_replaces_episode": row["_syncmeta_replaces_episode"]}
                   if row.get("_syncmeta_replaces_episode") else {}),
            }
            for row in expanded
        ]

    def _episode_rows_from_tmdb_plan(self, tmdb_id: int, watched_total: int, watched_at: str | None) -> list[dict]:
        season_plan = self._get_tmdb_season_plan_cached(tmdb_id)
        if not season_plan:
            return []
        episodes: list[dict] = []
        remaining = watched_total
        for season_number, season_episodes in season_plan:
            if season_number <= 0 or season_episodes <= 0:
                continue
            take = min(remaining, season_episodes)
            episodes.extend(
                {
                    "season": season_number, "number": episode_number,
                    "watched_at": watched_at, "_syncmeta_tmdb_coordinates": True,
                }
                for episode_number in range(1, take + 1)
            )
            remaining -= take
            if remaining <= 0:
                break
        if remaining > 0:
            pending_seasons = [
                season_number for season_number, season_episodes in season_plan
                if season_number > 0 and season_episodes == 0
            ]
            if pending_seasons:
                # TMDB creates a season before its episode records are filled.
                # A process that checked during that window used to cache the
                # zero forever and deliberately append the new episodes to S1,
                # producing rows such as Frieren 1x29..1x38. The presence of a
                # later TMDB season is a stronger boundary than that fallback:
                # put the remaining watched episodes into the first pending
                # season, starting at episode 1.
                pending_season = pending_seasons[0]
                logger.info(
                    "Using pending TMDB season %d for aggregate SIMKL anime history on TMDB %s (%d remaining watched episodes)",
                    pending_season,
                    tmdb_id,
                    remaining,
                )
                known_positive = [
                    row for row in season_plan if row[0] > 0 and row[1] > 0
                ]
                legacy_overflow_base = (
                    known_positive[0][1]
                    if len(known_positive) == 1 and known_positive[0][0] == 1
                    else None
                )
                episodes.extend(
                    {
                        "season": pending_season,
                        "number": episode_number,
                        "watched_at": watched_at,
                        "_syncmeta_tmdb_coordinates": True,
                        **({
                            "_syncmeta_replaces_episode": f"1x{legacy_overflow_base + episode_number}",
                        } if legacy_overflow_base is not None else {}),
                    }
                    for episode_number in range(1, remaining + 1)
                )
                return episodes
            logger.info(
                "Skipping aggregate SIMKL anime history for TMDB %s because TMDB season plan only covered %d/%d episodes",
                tmdb_id,
                watched_total - remaining,
                watched_total,
            )
            return []
        return episodes

    @classmethod
    def _get_tmdb_season_plan_cached(cls, tmdb_id: int) -> list[tuple[int, int]]:
        # Season placeholders change as episodes air. A process may run for
        # months, so this cache must expire instead of preserving `(2, 0)` for
        # the lifetime of the instance.
        cache_ttl_seconds = 6 * 60 * 60
        cache = getattr(cls, "_shared_tmdb_season_plan_cache", None)
        if cache is None:
            cache = {}
            setattr(cls, "_shared_tmdb_season_plan_cache", cache)
        cached = cache.get(tmdb_id)
        if isinstance(cached, tuple) and len(cached) == 2:
            cached_at, cached_plan = cached
            if time.time() - float(cached_at) < cache_ttl_seconds:
                return list(cached_plan)
        elif isinstance(cached, list):
            # Values written by an older process/test are treated as stale once
            # so they are upgraded to the timestamped format.
            cached = None
        plan = cls._fetch_tmdb_season_plan(tmdb_id)
        cache[tmdb_id] = (time.time(), list(plan))
        return list(plan)

    @staticmethod
    def _fetch_tmdb_season_plan(tmdb_id: int) -> list[tuple[int, int]]:
        url = f"https://www.themoviedb.org/tv/{tmdb_id}/seasons?language=en-US"
        try:
            response = requests.get(
                url,
                timeout=20,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; SyncMeta/1.0)",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            response.raise_for_status()
        except Exception as exc:
            logger.info("Failed to load TMDB season plan for %s: %s", tmdb_id, exc)
            return []

        html = response.text
        blocks = html.split('<div class="season_wrapper">')
        plan: list[tuple[int, int]] = []
        for block in blocks[1:]:
            season_match = re.search(rf'/tv/{tmdb_id}/season/(\d+)(?:\?language=en-US)?', block)
            episodes_match = re.search(r'(\d+)\s+Episodes?', block, re.IGNORECASE)
            if not season_match or not episodes_match:
                continue
            try:
                season_number = int(season_match.group(1))
                episode_count = int(episodes_match.group(1))
            except (TypeError, ValueError):
                continue
            if episode_count <= 0:
                continue
            plan.append((season_number, episode_count))
        plan.sort(key=lambda item: item[0])
        logger.info("TMDB season plan for %s: %s", tmdb_id, plan)
        return plan

    @staticmethod
    def _playback_progress_percent(entry: dict) -> float | None:
        for key in ("progress", "percent"):
            value = entry.get(key)
            if value is None:
                continue
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
        position = entry.get("position")
        duration = entry.get("duration") or entry.get("runtime")
        try:
            if position is not None and duration not in (None, 0):
                return (float(position) / float(duration)) * 100.0
        except (TypeError, ValueError, ZeroDivisionError):
            return None
        return None
