"""Trakt API client for watchlist and list syncing."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import TraktConfig
from .http_timeouts import _env_timeout
from .rate_limit import RateLimiter, retry_on_rate_limit

logger = logging.getLogger(__name__)
# (connect, read). The read timeout was 6s, which a large watchlist fetched with
# extended=full routinely exceeds — every one of those turned into three retries
# and then a failed sync. Lower it on a fast link if you would rather fail early.
REQUEST_TIMEOUT = (5, _env_timeout("SYNCMETA_TRAKT_READ_TIMEOUT", 20))
# Trakt documents 1000 GET calls per 5 minutes. Pace under it rather than
# discovering the limit as a 429 mid-sync; the headroom keeps a parallel fetch
# from tripping it. At ~3/s this never slows a normal sync.
RATE_LIMIT_MAX = 900
RATE_LIMIT_WINDOW = 300.0
# Trakt accepts large /sync payloads; batch so one failure costs less work.
TRAKT_SYNC_BATCH_SIZE = 100
# Common Trakt cap; the endpoint may enforce a smaller effective limit.
TRAKT_PAGE_SIZE = 250
# Guard against servers that ignore page numbers or never signal completion.
TRAKT_WATCHLIST_MAX_PAGES = 1000
TOKEN_REFRESH_SKEW_SECONDS = 3600

DEFAULT_CATALOGS = {
    "trending-movies": {
        "name": "Trending Movies",
        "path": "/movies/trending",
        "media_kind": "movie",
    },
    "trending-series": {
        "name": "Trending Series",
        "path": "/shows/trending",
        "media_kind": "show",
    },
    "popular-movies": {
        "name": "Popular Movies",
        "path": "/movies/popular",
        "media_kind": "movie",
    },
    "popular-series": {
        "name": "Popular Series",
        "path": "/shows/popular",
        "media_kind": "show",
    },
    "recommended-movies": {
        "name": "Recommended Movies",
        "path": "/recommendations/movies",
        "media_kind": "movie",
    },
    "recommended-series": {
        "name": "Recommended Series",
        "path": "/recommendations/shows",
        "media_kind": "show",
    },
}


class TraktAuthenticationError(RuntimeError):
    """Raised when Trakt rejects the saved access token."""


class TraktClient:
    """Client for the Trakt API."""

    def __init__(self, config: TraktConfig, cancel_requested_callback=None, token_refreshed_callback=None):
        self._config = config
        self._session = self._build_session()
        self._cancel_requested_callback = cancel_requested_callback
        self._token_refreshed_callback = token_refreshed_callback
        self._limiter = RateLimiter(RATE_LIMIT_MAX, RATE_LIMIT_WINDOW)
        self._refresh_lock = threading.Lock()
        self._refresh_attempted = False
        self._refresh_succeeded = False

    @staticmethod
    def _parse_datetime(value: str | None) -> datetime | None:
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

    @staticmethod
    def _expires_at_from_token_payload(data: dict) -> str:
        try:
            expires_in = int(data.get("expires_in") or 0)
        except (TypeError, ValueError):
            expires_in = 0
        if expires_in <= 0:
            return ""
        try:
            created_at = int(data.get("created_at") or 0)
        except (TypeError, ValueError):
            created_at = 0
        base = datetime.fromtimestamp(created_at, timezone.utc) if created_at > 0 else datetime.now(timezone.utc)
        return (base + timedelta(seconds=expires_in)).isoformat()

    def _access_token_expiring_soon(self) -> bool:
        expires_at = self._parse_datetime(getattr(self._config, "access_token_expires_at", ""))
        if expires_at is None:
            return False
        return expires_at <= datetime.now(timezone.utc) + timedelta(seconds=TOKEN_REFRESH_SKEW_SECONDS)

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
            "trakt-api-version": "2",
        })
        if self._config.client_id:
            session.headers["trakt-api-key"] = self._config.client_id
        if self._config.access_token:
            session.headers["Authorization"] = f"Bearer {self._config.access_token}"

        # GET only. A POST that timed out or 5xx'd may already have been
        # applied, and /sync/history is not idempotent — an automatic retry
        # turns one play into two. Writes handle 429 explicitly instead, via
        # retry_on_rate_limit, because a 429 provably did no work.
        retry = Retry(
            total=3,
            backoff_factor=1.5,
            status_forcelist=[429, 500, 502, 503],
            allowed_methods=["GET"],
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        try:
            from .api_logger import make_requests_hook
            session.hooks["response"].append(make_requests_hook("trakt"))
        except Exception:
            pass
        return session

    def _attempt_token_refresh(self) -> bool:
        """Try to refresh the access token using the stored refresh_token.

        Uses a lock so concurrent calls only attempt one refresh; subsequent
        callers get the result of the first attempt.  Returns True if the
        session now has a valid access token.
        """
        if not (self._config.refresh_token and self._config.client_id and self._config.client_secret):
            return False
        with self._refresh_lock:
            if self._refresh_attempted:
                return self._refresh_succeeded
            self._refresh_attempted = True
            try:
                resp = self._session.post(
                    f"{self._config.base_url}/oauth/token",
                    json={
                        "refresh_token": self._config.refresh_token,
                        "client_id": self._config.client_id,
                        "client_secret": self._config.client_secret,
                        "grant_type": "refresh_token",
                    },
                    timeout=REQUEST_TIMEOUT,
                )
                resp.raise_for_status()
                data = resp.json() or {}
                new_access = str(data.get("access_token") or "").strip()
                new_refresh = str(data.get("refresh_token") or "").strip()
                new_expires_at = self._expires_at_from_token_payload(data)
                if not new_access:
                    logger.warning("Trakt token refresh returned no access_token")
                    return False
                self._config.access_token = new_access
                if new_refresh:
                    self._config.refresh_token = new_refresh
                if new_expires_at:
                    self._config.access_token_expires_at = new_expires_at
                self._session.headers["Authorization"] = f"Bearer {new_access}"
                logger.info("Trakt access token refreshed automatically")
                if self._token_refreshed_callback:
                    try:
                        self._token_refreshed_callback(new_access, new_refresh or self._config.refresh_token, new_expires_at)
                    except TypeError:
                        self._token_refreshed_callback(new_access, new_refresh or self._config.refresh_token)
                    except Exception as cb_exc:
                        logger.warning("Trakt token refresh callback failed: %s", cb_exc)
                self._refresh_succeeded = True
                return True
            except Exception as exc:
                logger.warning("Trakt token refresh failed: %s", exc)
                return False

    def _request_response(self, method: str, path: str, **kwargs) -> requests.Response:
        url = f"{self._config.base_url}{path}"
        self._check_cancelled()
        # Stay under Trakt's published ceiling instead of finding it as a 429.
        # The device flow runs before a sync and must not be paced behind it.
        if not path.startswith("/oauth/"):
            self._limiter.wait(self._cancel_requested_callback)
        if not path.startswith("/oauth/") and self._access_token_expiring_soon():
            self._attempt_token_refresh()
        response = self._session.request(method, url, timeout=REQUEST_TIMEOUT, **kwargs)
        self._check_cancelled()
        # 401 = expired/invalid token; 403 = invalid Client ID, unapproved app,
        # or revoked access.  Both are auth failures a retry cannot fix, so try
        # one token refresh and otherwise surface a reconnect message instead of
        # a bare HTTPError.  /oauth/ endpoints keep their raw status codes —
        # the device flow inspects them.
        if response.status_code in (401, 403) and not path.startswith("/oauth/"):
            if self._attempt_token_refresh():
                response = self._session.request(method, url, timeout=REQUEST_TIMEOUT, **kwargs)
                self._check_cancelled()
            if response.status_code == 401:
                raise TraktAuthenticationError("Trakt token expired, reconnect Trakt.")
            if response.status_code == 403:
                raise TraktAuthenticationError(
                    "Trakt returned 403 Forbidden — the Trakt Client ID is invalid, "
                    "the API app was deleted or is unapproved, or its access was "
                    "revoked. Verify the Client ID/Secret in Connections and "
                    "reconnect Trakt."
                )
        if response.status_code == 420:
            raise RuntimeError(
                "Trakt account limit reached (HTTP 420). The native collection or "
                "list is over the account tier limit; reduce it or use Trakt VIP."
            )
        response.raise_for_status()
        return response

    def _request(self, method: str, path: str, **kwargs) -> dict | list | None:
        response = self._request_response(method, path, **kwargs)
        if response.status_code == 204 or not response.text:
            return None
        return response.json()

    def _get(self, path: str, params: dict | None = None) -> dict | list | None:
        return self._request("GET", path, params=params)

    def _post(self, path: str, data: dict) -> dict | list | None:
        return retry_on_rate_limit(
            lambda: self._request("POST", path, json=data),
            provider="Trakt",
            check_cancelled=self._check_cancelled,
        )

    def get_last_activities(self) -> dict:
        """Return Trakt /sync/last_activities.  Raises on auth/network errors."""
        data = self._get("/sync/last_activities")
        return data if isinstance(data, dict) else {}

    def request_device_code(self) -> dict:
        data = self._post("/oauth/device/code", {"client_id": self._config.client_id})
        if not data:
            raise RuntimeError("Failed to start Trakt device authentication")
        return data

    def poll_device_token(self, device_code: str) -> dict:
        # Device polling owns its retry interval. Generic POST retry would hide
        # slow_down from the browser and re-poll inside the same HTTP request.
        try:
            data = self._request("POST", "/oauth/device/token", json={
                "code": device_code, "client_id": self._config.client_id,
                "client_secret": self._config.client_secret,
            })
            if not data:
                raise RuntimeError("Failed to retrieve Trakt device token")
            return data
        except requests.HTTPError as exc:
            response = exc.response
            if response is None:
                raise
            try:
                payload = response.json() or {}
            except ValueError:
                payload = {}
            defaults = {400: "authorization_pending", 404: "invalid_grant", 409: "invalid_grant",
                        410: "expired_token", 418: "access_denied", 429: "slow_down",
                        401: "invalid_client", 403: "invalid_client"}
            if response.status_code in defaults:
                return {**payload, "error": payload.get("error") or defaults[response.status_code]}
            raise

    def get_watchlist(self) -> list[dict]:
        """Return the complete watchlist, fetching every Trakt pagination page.

        A failed or interrupted later page deliberately raises instead of
        returning the items collected so far: callers mirror this snapshot,
        and treating a partial snapshot as authoritative could remove valid
        entries from another service.
        """
        entries: list[dict] = []
        seen: set[tuple[str, str, str]] = set()
        page_count = item_count = effective_limit = None

        def pagination_int(response: requests.Response, name: str, minimum: int) -> int | None:
            value = response.headers.get(f"X-Pagination-{name}")
            if value is None:
                return None
            try:
                number = int(value)
            except (TypeError, ValueError):
                number = -1
            if number < minimum:
                raise ValueError(f"Trakt watchlist returned invalid pagination {name}")
            return number

        def stable(previous: int | None, current: int | None) -> int | None:
            if current is None:
                return previous
            if previous is not None and current != previous:
                raise ValueError("Trakt watchlist changed during pagination; retry the sync")
            return current

        for page in range(1, TRAKT_WATCHLIST_MAX_PAGES + 1):
            response = self._request_response("GET", "/sync/watchlist", params={
                "extended": "full",
                "page": page,
                "limit": TRAKT_PAGE_SIZE,
            })
            raw = response.json()
            if not isinstance(raw, list) or not all(isinstance(entry, dict) for entry in raw):
                raise ValueError(f"Trakt watchlist returned an invalid page ({page})")

            if pagination_int(response, "Page", 1) not in (None, page):
                raise ValueError(f"Trakt watchlist did not return requested page {page}")
            page_count = stable(page_count, pagination_int(response, "Page-Count", 0))
            item_count = stable(item_count, pagination_int(response, "Item-Count", 0))
            effective_limit = stable(effective_limit, pagination_int(response, "Limit", 1))
            if effective_limit is not None and len(raw) > effective_limit:
                raise ValueError(f"Trakt watchlist exceeded its declared page size on page {page}")

            for entry in raw:
                kind = str(entry.get("type") or "")
                media = entry.get(kind)
                ids = media.get("ids") if isinstance(media, dict) else None
                entry_key = None
                if isinstance(ids, dict):
                    for key in ("trakt", "tmdb", "imdb", "tvdb"):
                        if ids.get(key):
                            entry_key = (kind, key, str(ids[key]))
                            break
                if entry_key is None:
                    entry_key = (kind, "row", json.dumps(entry, sort_keys=True))
                if entry_key in seen:
                    raise ValueError(f"Trakt watchlist repeated an entry on page {page}; retry the sync")
                seen.add(entry_key)

            entries.extend(raw)
            total = len(entries)
            if item_count is not None and total > item_count:
                raise ValueError("Trakt watchlist exceeded its declared item count")
            if page_count is not None:
                if page_count == 0 and page == 1 and not raw:
                    if item_count not in (None, 0):
                        raise ValueError("Trakt watchlist pagination counts disagree")
                    break
                if page > page_count or (not raw and (page > 1 or page < page_count)):
                    raise ValueError("Trakt watchlist pagination ended before the requested page")
                if page == page_count:
                    if item_count is not None and total != item_count:
                        raise ValueError("Trakt watchlist ended before reaching its declared item count")
                    break
                if item_count is not None and total == item_count:
                    raise ValueError("Trakt watchlist pagination counts disagree")
            elif item_count is not None:
                if total == item_count:
                    break
                if not raw:
                    raise ValueError("Trakt watchlist ended before reaching its declared item count")
            elif not raw or (effective_limit is not None and len(raw) < effective_limit):
                # If the server does not publish an effective limit, even a
                # short page can have been clamped. Confirm with the next page.
                break
        else:
            raise ValueError("Trakt watchlist pagination did not complete within the safety limit")

        return [item for item in (self._normalize_watchlist_entry(entry) for entry in entries) if item]

    def get_collection(self) -> list[dict]:
        """Return the user's Trakt collection as canonical items.

        Unlike the watchlist, collection entries carry no `type` field — the key
        present (`movie` or `show`) is what identifies the kind.
        """
        items: list[dict] = []
        for media_kind in ("movies", "shows"):
            raw = self._get(f"/sync/collection/{media_kind}", params={"extended": "full"}) or []
            singular = "movie" if media_kind == "movies" else "show"
            for entry in raw:
                if not isinstance(entry, dict):
                    continue
                normalized = self._normalize_watchlist_entry({**entry, "type": singular})
                if normalized:
                    items.append(normalized)
        return items

    def get_dropped_shows(self) -> list[dict]:
        """Return Trakt's native dropped-show state from hidden items."""
        items: list[dict] = []
        page = 1
        while True:
            self._check_cancelled()
            raw = self._get("/users/hidden/dropped", params={
                "page": page, "limit": 100, "extended": "full",
            }) or []
            if not isinstance(raw, list) or not raw:
                break
            for entry in raw:
                normalized = self._normalize_watchlist_entry(entry)
                if normalized and normalized.get("media_type") == "tv":
                    items.append(normalized)
            if len(raw) < 100:
                break
            page += 1
        return items

    def get_liked_lists(self) -> list[dict]:
        liked_lists = []
        for meta in self.get_liked_lists_metadata():
            items = self.get_list_items(meta["user"], meta["slug"])
            liked_lists.append({**meta, "items": items})
        return liked_lists

    def get_personal_lists(self) -> list[dict]:
        personal_lists = []
        for meta in self.get_personal_lists_metadata():
            items = self.get_list_items(meta["user"], meta["slug"])
            personal_lists.append({**meta, "items": items})
        return personal_lists

    def get_liked_lists_metadata(self) -> list[dict]:
        raw = self._get("/users/likes/lists", params={"extended": "full", "limit": 100}) or []
        metadata = []
        for entry in raw:
            normalized = self._normalize_list_metadata(entry, source="liked")
            if normalized:
                metadata.append(normalized)
        return metadata

    def get_personal_lists_metadata(self) -> list[dict]:
        raw = self._get("/users/me/lists", params={"extended": "full", "limit": 100}) or []
        metadata = []
        for entry in raw:
            normalized = self._normalize_list_metadata(entry, source="personal")
            if normalized:
                metadata.append(normalized)
        return metadata

    def get_or_create_personal_list(
        self, name: str, description: str = "", privacy: str = "private",
        fresh: bool = False,
    ) -> dict:
        """Return a personal list by name, creating it when necessary.

        Cross-service status sync deliberately uses personal lists instead of
        Trakt's collection: the collection has account-tier size limits and is
        not semantically equivalent to SIMKL's Watching/On Hold/Dropped states.
        """
        wanted = str(name or "").strip()
        if not wanted:
            raise ValueError("Trakt list name is required")
        for meta in ([] if fresh else self.get_personal_lists_metadata()):
            if str(meta.get("name") or "").strip().casefold() == wanted.casefold():
                return meta
        raw = self._post("/users/me/lists", {
            "name": wanted,
            "description": str(description or ""),
            # Only applied at creation. An existing list keeps whatever
            # privacy the user set on Trakt itself.
            "privacy": "public" if str(privacy).strip().lower() == "public" else "private",
            "display_numbers": False,
            "allow_comments": False,
            "sort_by": "rank",
            "sort_how": "asc",
        }) or {}
        normalized = self._normalize_list_metadata(raw, source="personal")
        if not normalized:
            raise RuntimeError(f"Trakt created {wanted!r} but returned no usable list id")
        return normalized

    def get_list_metadata(self, username: str, slug: str) -> dict:
        from urllib.parse import quote
        raw = self._get(f"/users/{quote(username, safe='')}/lists/{quote(slug, safe='')}")
        entry = self._normalize_list_metadata(raw, source="discover")
        if entry is None:
            raise ValueError("Trakt did not return valid custom-list metadata")
        return entry

    def search_lists(self, query: str) -> list[dict]:
        query = str(query or "").strip()
        if not query:
            return []
        raw = self._get("/search/list", params={
            "query": query,
            "extended": "full",
            "limit": 20,
            "page": 1,
        }) or []
        results = []
        for entry in raw:
            normalized = self._normalize_list_metadata(entry, source="discover")
            if normalized:
                results.append(normalized)
        return results

    def get_list_items(self, username: str, slug: str) -> list[dict]:
        from urllib.parse import quote
        path = f"/users/{quote(username, safe='')}/lists/{quote(slug, safe='')}/items/movie,show"
        items = []
        page = 1
        while True:
            self._check_cancelled()
            raw = self._get(path, params={"extended": "full", "page": page, "limit": 100})
            if not isinstance(raw, list):
                raise ValueError("Trakt custom list returned an invalid page")
            for entry in raw:
                normalized = self._normalize_watchlist_entry(entry)
                if normalized:
                    items.append(normalized)
            if len(raw) < 100:
                return items
            page += 1

    def get_default_catalog(self, catalog_key: str) -> list[dict]:
        catalog = DEFAULT_CATALOGS.get(catalog_key)
        if not catalog:
            return []

        raw = self._get(catalog["path"], params={"limit": 20, "extended": "full"}) or []
        items = []
        for entry in raw:
            normalized = self._normalize_catalog_entry(entry, catalog["media_kind"])
            if normalized:
                items.append(normalized)
        return items

    def get_watched_history(self, since: str | None = None, status_callback=None) -> list[dict]:
        history: list[dict] = []
        history.extend(self._get_paginated_history("/sync/history/movies", self._normalize_movie_history_entry, since=since, status_callback=status_callback, label="movies"))
        history.extend(self._get_paginated_history("/sync/history/episodes", self._normalize_episode_history_entry, since=since, status_callback=status_callback, label="episodes"))
        if since:
            history = [item for item in history if self._is_history_after(item, since)]
        return history

    def get_watched_state(self, status_callback=None) -> list[dict]:
        """Return the full watched state as episode/movie rows.

        /sync/history is a *play log*: it is paginated and filtered by
        start_at, so an incremental run only ever sees plays newer than the
        cursor and a play missed on an earlier run is never revisited.
        /sync/watched is the opposite — one unpaginated response carrying every
        watched episode of every show, grouped season by season. That makes it
        the only complete answer to "which episodes of this multi-season show
        have I watched", which is what the reconciliation pass needs.

        It carries only ``last_watched_at`` per episode, never the individual
        play timestamps, so one row means "this episode has been watched", not
        "this episode was watched once". Trakt's own play count rides along as
        ``plays`` for reporting; it cannot be expanded into records, because
        every copy would carry the same timestamp and PMDB's deduping write
        would collapse them anyway.
        """
        items: list[dict] = []
        if status_callback:
            status_callback("Fetching Trakt watched state (movies)…")
        items.extend(self._get_watched_movies())
        if status_callback:
            status_callback(f"Fetching Trakt watched state (shows: {len(items)} rows so far)…")
        items.extend(self._get_watched_shows())
        logger.info("Trakt watched state: %d row(s) across movies and episodes", len(items))
        return items

    @staticmethod
    def _watched_plays(entry: dict) -> int:
        try:
            return max(1, int(entry.get("plays") or 1))
        except (TypeError, ValueError):
            return 1

    def _get_paginated_watched(self, media_type: str) -> list[dict]:
        # Since July 2026 watched endpoints return only the first 100 rows by
        # default. Request the progress-safe page size explicitly and traverse
        # the whole snapshot rather than treating page one as the account.
        items = []
        page = 1
        while True:
            self._check_cancelled()
            params = {"page": page, "limit": 100}
            if media_type == "shows":
                params["extended"] = "progress"
            rows = self._get(f"/sync/watched/{media_type}", params=params)
            if not isinstance(rows, list):
                raise ValueError("Trakt watched history returned an invalid page")
            items.extend(rows)
            if len(rows) < 100:
                return items
            page += 1

    def _get_watched_movies(self) -> list[dict]:
        self._check_cancelled()
        raw = self._get_paginated_watched("movies")
        if not isinstance(raw, list):
            return []
        items: list[dict] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            movie = entry.get("movie")
            if not isinstance(movie, dict):
                continue
            tmdb_id = (movie.get("ids") or {}).get("tmdb")
            if not tmdb_id:
                continue
            watched_at = entry.get("last_watched_at")
            items.append({
                "tmdb_id": int(tmdb_id),
                "media_type": "movie",
                "watched_at": watched_at,
                "title": movie.get("title", "Unknown"),
                "plays": self._watched_plays(entry),
                "watched_state": True,
                "cursor_exempt": True,
            })
        return items

    def _get_watched_shows(self) -> list[dict]:
        self._check_cancelled()
        raw = self._get_paginated_watched("shows")
        if not isinstance(raw, list):
            return []
        items: list[dict] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            show = entry.get("show")
            if not isinstance(show, dict):
                continue
            tmdb_id = (show.get("ids") or {}).get("tmdb")
            if not tmdb_id:
                continue
            title = show.get("title", "Unknown")
            show_watched_at = entry.get("last_watched_at")
            seasons = entry.get("seasons")
            if not isinstance(seasons, list):
                continue
            for season in seasons:
                if not isinstance(season, dict):
                    continue
                try:
                    season_number = int(season.get("number"))
                except (TypeError, ValueError):
                    continue
                # Season 0 = Trakt specials, matching _normalize_episode_history_entry.
                if season_number == 0:
                    continue
                episodes = season.get("episodes")
                if not isinstance(episodes, list):
                    continue
                for episode in episodes:
                    if not isinstance(episode, dict):
                        continue
                    try:
                        episode_number = int(episode.get("number"))
                    except (TypeError, ValueError):
                        continue
                    if episode_number == 0:
                        continue
                    items.append({
                        "tmdb_id": int(tmdb_id),
                        "tvdb_id": str((show.get("ids") or {}).get("tvdb") or "") or None,
                        "media_type": "tv",
                        "season": season_number,
                        "episode": episode_number,
                        "watched_at": episode.get("last_watched_at") or show_watched_at,
                        "title": title,
                        "plays": self._watched_plays(episode),
                        "watched_state": True,
                        "cursor_exempt": True,
                    })
        return items

    def get_playback_progress(self) -> list[dict]:
        progress: list[dict] = []
        progress.extend(self._get_paginated_playback("/sync/playback/movies", self._normalize_movie_playback_entry))
        progress.extend(self._get_paginated_playback("/sync/playback/episodes", self._normalize_episode_playback_entry))
        return progress

    def save_playback_progress(self, item: dict) -> bool:
        """Save a resume point without marking the title watched."""
        tmdb_id = str(item.get("tmdb_id") or "")
        runtime = int(item.get("runtime_ms") or 0)
        position = int(item.get("position_ms") or 0)
        if not tmdb_id.isdigit() or runtime <= 0 or position <= 0:
            return False
        progress = round(100 * position / runtime, 2)
        if not 1 <= progress < 80:
            return False
        if item.get("media_type") == "movie":
            media = {"movie": {"ids": {"tmdb": int(tmdb_id)}}}
        else:
            season, episode = item.get("season"), item.get("episode")
            if not str(season or "").isdigit() or not str(episode or "").isdigit():
                return False
            if int(season) < 1 or int(episode) < 1:
                return False
            # Scrobble accepts an episode ID, not a show ID plus S/E numbers.
            matches = self._get(f"/search/tmdb/{tmdb_id}", params={"type": "show"}) or []
            if not isinstance(matches, list):
                return False
            show_id = next((row.get("show", {}).get("ids", {}).get("trakt") for row in matches
                            if isinstance(row, dict) and isinstance(row.get("show"), dict)
                            and str(row["show"].get("ids", {}).get("tmdb")) == tmdb_id), None)
            if not show_id:
                return False
            resolved = self._get(f"/shows/{show_id}/seasons/{int(season)}/episodes/{int(episode)}")
            episode_id = (resolved or {}).get("ids", {}).get("trakt") if isinstance(resolved, dict) else None
            if not episode_id:
                return False
            media = {"episode": {"ids": {"trakt": episode_id}}}
        response = self._post("/scrobble/pause", {**media, "progress": progress})
        return isinstance(response, dict) and response.get("action") == "pause"

    def _get_paginated_history(self, path: str, normalizer, since: str | None = None, status_callback=None, label: str = "") -> list[dict]:
        items: list[dict] = []
        page = 1
        while True:
            self._check_cancelled()
            if status_callback:
                desc = label or path.split("/")[-1]
                status_callback(f"Fetching Trakt history ({desc}: {len(items)} fetched, page {page}…)")
            params: dict = {"page": page, "limit": 100, "extended": "full"}
            if since:
                params["start_at"] = since
            raw = self._get(path, params=params) or []
            if not raw:
                break
            for entry in raw:
                normalized = normalizer(entry)
                if normalized:
                    items.append(normalized)
            if not isinstance(raw, list) or len(raw) < 100:
                break
            page += 1
        return items

    def _get_paginated_playback(self, path: str, normalizer) -> list[dict]:
        items: list[dict] = []
        page = 1
        while True:
            self._check_cancelled()
            raw = self._get(path, params={"page": page, "limit": 100, "extended": "full"}) or []
            if not raw:
                break
            for entry in raw:
                normalized = normalizer(entry)
                if normalized:
                    items.append(normalized)
            if not isinstance(raw, list) or len(raw) < 100:
                break
            page += 1
        return items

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
        watched_at = self._parse_history_datetime(item.get("watched_at"))
        since_dt = self._parse_history_datetime(since)
        if since_dt is None:
            return True
        if watched_at is None:
            return False
        return watched_at > since_dt

    def _normalize_list_metadata(self, entry: dict, source: str) -> dict | None:
        list_data = entry.get("list") if isinstance(entry, dict) and entry.get("list") else entry
        if not isinstance(list_data, dict):
            return None

        user = list_data.get("user") or {}
        ids = list_data.get("ids") or {}
        username = (
            user.get("ids", {}).get("slug")
            or user.get("username")
            or self._config.username
            or "me"
        )
        slug = ids.get("slug") or ids.get("trakt")
        if not username or not slug:
            return None

        return {
            "name": list_data.get("name") or f"List {slug}",
            "description": list_data.get("description") or "",
            "user": str(username),
            "slug": str(slug),
            "trakt_id": ids.get("trakt"),
            "item_count": int(list_data.get("item_count") or 0),
            "likes": int(list_data.get("likes") or 0),
            "share_link": list_data.get("share_link") or "",
            "source": source,
            "catalog_key": "",
        }

    @staticmethod
    def _normalize_catalog_entry(entry: dict, media_kind: str) -> dict | None:
        media = entry.get(media_kind) if isinstance(entry, dict) and entry.get(media_kind) else entry
        if not isinstance(media, dict):
            return None

        ids = media.get("ids", {})
        if media_kind == "movie":
            media_type = "movie"
            trakt_type = "movies"
        else:
            media_type = "tv"
            trakt_type = "shows"

        return {
            "title": media.get("title", "Unknown"),
            "year": media.get("year"),
            "media_type": media_type,
            "simkl_type": trakt_type,
            "imdb_id": ids.get("imdb"),
            "tmdb_id": str(ids["tmdb"]) if ids.get("tmdb") else None,
            "mal_id": None,
            "anilist_id": None,
            "anidb_id": None,
            "tvdb_id": str(ids["tvdb"]) if ids.get("tvdb") else None,
            "ids": ids,
            "status": None,
            "added_at": entry.get("listed_at"),
        }

    @staticmethod
    def _normalize_watchlist_entry(entry: dict) -> dict | None:
        entry_type = entry.get("type")
        if entry_type == "movie":
            media = entry.get("movie")
            media_type = "movie"
            trakt_type = "movies"
        elif entry_type == "show":
            media = entry.get("show")
            media_type = "tv"
            trakt_type = "shows"
        else:
            return None

        if not media:
            return None

        ids = media.get("ids", {})
        return {
            "title": media.get("title", "Unknown"),
            "year": media.get("year"),
            "media_type": media_type,
            "simkl_type": trakt_type,
            "imdb_id": ids.get("imdb"),
            "tmdb_id": str(ids["tmdb"]) if ids.get("tmdb") else None,
            "mal_id": None,
            "anilist_id": None,
            "anidb_id": None,
            "tvdb_id": str(ids["tvdb"]) if ids.get("tvdb") else None,
            "ids": ids,
            "status": entry.get("listed_at"),
            "added_at": entry.get("listed_at"),
        }

    @staticmethod
    def _normalize_movie_history_entry(entry: dict) -> dict | None:
        movie = entry.get("movie") if isinstance(entry, dict) else None
        if not isinstance(movie, dict):
            return None
        ids = movie.get("ids", {})
        tmdb_id = ids.get("tmdb")
        if not tmdb_id:
            return None
        return {
            "tmdb_id": int(tmdb_id),
            "media_type": "movie",
            "watched_at": entry.get("watched_at"),
            **({"_syncmeta_event_id": f"trakt:{entry['id']}"} if entry.get("id") is not None else {}),
            "title": movie.get("title", "Unknown"),
        }

    @staticmethod
    def _normalize_episode_history_entry(entry: dict) -> dict | None:
        show = entry.get("show") if isinstance(entry, dict) else None
        episode = entry.get("episode") if isinstance(entry, dict) else None
        if not isinstance(show, dict) or not isinstance(episode, dict):
            return None
        show_ids = show.get("ids", {})
        tmdb_id = show_ids.get("tmdb")
        season = episode.get("season")
        number = episode.get("number")
        if not tmdb_id or season is None or number is None:
            return None
        # Season 0 = Trakt specials — PMDB has no S0 concept, skip them.
        # Episode 0 = pre-season specials/pilots stored as E0 — skip these too.
        if int(season) == 0 or int(number) == 0:
            return None
        return {
            "tmdb_id": int(tmdb_id),
            "tvdb_id": str(show_ids.get("tvdb") or "") or None,
            "media_type": "tv",
            "season": int(season),
            "episode": int(number),
            "watched_at": entry.get("watched_at"),
            **({"_syncmeta_event_id": f"trakt:{entry['id']}"} if entry.get("id") is not None else {}),
            "title": show.get("title", "Unknown"),
        }

    @staticmethod
    def _normalize_movie_playback_entry(entry: dict) -> dict | None:
        movie = entry.get("movie") if isinstance(entry, dict) else None
        if not isinstance(movie, dict):
            return None
        ids = movie.get("ids", {})
        tmdb_id = ids.get("tmdb")
        runtime = movie.get("runtime")
        progress = entry.get("progress")
        if not tmdb_id or runtime in (None, 0) or progress is None:
            return None
        runtime_ms = int(runtime) * 60_000
        position_ms = int(round(runtime_ms * (float(progress) / 100.0)))
        # No useful resume point if position is zero (just started or rounding).
        if position_ms <= 0:
            return None
        return {
            "tmdb_id": int(tmdb_id),
            "media_type": "movie",
            "position_ms": position_ms,
            "runtime_ms": runtime_ms,
            "progress": float(progress),
            "paused_at": entry.get("paused_at"),
            "title": movie.get("title", "Unknown"),
        }

    @staticmethod
    def _normalize_episode_playback_entry(entry: dict) -> dict | None:
        show = entry.get("show") if isinstance(entry, dict) else None
        episode = entry.get("episode") if isinstance(entry, dict) else None
        if not isinstance(show, dict) or not isinstance(episode, dict):
            return None
        show_ids = show.get("ids", {})
        tmdb_id = show_ids.get("tmdb")
        runtime = episode.get("runtime")
        progress = entry.get("progress")
        season = episode.get("season")
        number = episode.get("number")
        if not tmdb_id or runtime in (None, 0) or progress is None or season is None or number is None:
            return None
        # Season 0 = Trakt specials — PMDB has no S0 concept, skip them.
        # Episode 0 = pre-season specials/pilots stored as E0 — skip these too.
        if int(season) == 0 or int(number) == 0:
            return None
        runtime_ms = int(runtime) * 60_000
        position_ms = int(round(runtime_ms * (float(progress) / 100.0)))
        # No useful resume point if position is zero (just started or rounding).
        if position_ms <= 0:
            return None
        return {
            "tmdb_id": int(tmdb_id),
            "tvdb_id": str(show_ids.get("tvdb") or "") or None,
            "media_type": "tv",
            "season": int(season),
            "episode": int(number),
            "position_ms": position_ms,
            "runtime_ms": runtime_ms,
            "progress": float(progress),
            "paused_at": entry.get("paused_at"),
            "title": show.get("title", "Unknown"),
        }

    # ── Write API ──────────────────────────────────────────────────────────
    #
    # Trakt's /sync endpoints take items grouped by media kind, each identified
    # by whatever external ids are known.  The OAuth token obtained by the
    # existing device flow already carries write scope, so no re-authentication
    # is needed to use these.

    @staticmethod
    def _write_ids(item: dict) -> dict:
        """Build a Trakt `ids` object from a canonical item.

        Trakt matches on any provided id, so send every one we know and let it
        pick.  Sending an empty object would silently match nothing.
        """
        ids: dict = {}
        source_ids = item.get("ids") or {}

        def _first(*values):
            for value in values:
                text = str(value or "").strip()
                if text:
                    return text
            return ""

        trakt_id = _first(item.get("trakt_id"), source_ids.get("trakt"))
        if trakt_id.isdigit():
            ids["trakt"] = int(trakt_id)
        imdb_id = _first(item.get("imdb_id"), source_ids.get("imdb"))
        if imdb_id:
            ids["imdb"] = imdb_id
        tmdb_id = _first(item.get("tmdb_id"), source_ids.get("tmdb"))
        if tmdb_id.isdigit():
            ids["tmdb"] = int(tmdb_id)
        tvdb_id = _first(item.get("tvdb_id"), source_ids.get("tvdb"))
        if tvdb_id.isdigit():
            ids["tvdb"] = int(tvdb_id)
        return ids

    @classmethod
    def _build_sync_payload(
        cls,
        items: list[dict],
        *,
        with_watched_at: bool = False,
        episode_scoped: bool = False,
    ) -> dict:
        """Group canonical items into Trakt's {movies: [...], shows: [...]} shape.

        When an item carries season/episode numbers the show is expressed as a
        nested seasons/episodes tree, which is how Trakt scopes history to
        individual episodes rather than a whole show.

        ``episode_scoped`` is the guard that makes a history write safe. To Trakt
        a show entry with no ``seasons`` means *the entire show*, so a row that
        names only the series would mark every season watched because one
        episode was. Those rows are dropped rather than sent; the caller counts
        them as not written.
        """
        movies: list[dict] = []
        shows_by_key: dict[str, dict] = {}
        dropped = 0

        for item in items:
            ids = cls._write_ids(item)
            if not ids:
                continue
            media_type = str(item.get("media_type") or "").strip().lower()
            watched_at = item.get("watched_at") if with_watched_at else None

            if media_type == "movie":
                entry: dict = {"ids": ids}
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
                # Watchlist/collection genuinely mean the whole show here.
                shows_by_key.setdefault(json.dumps(ids, sort_keys=True), {"ids": ids})
                continue

            # Group episodes of the same show under one show entry.
            key = json.dumps(ids, sort_keys=True)
            show = shows_by_key.setdefault(key, {"ids": ids})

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
        with_watched_at: bool = False,
        episode_scoped: bool = False,
    ) -> dict:
        """POST canonical items to a Trakt /sync endpoint in batches."""
        totals: dict = {"added": 0, "deleted": 0, "not_found": 0, "batches": 0}
        for start in range(0, len(items), TRAKT_SYNC_BATCH_SIZE):
            chunk = items[start:start + TRAKT_SYNC_BATCH_SIZE]
            payload = self._build_sync_payload(
                chunk, with_watched_at=with_watched_at, episode_scoped=episode_scoped,
            )
            dropped = int(payload.pop("_dropped", 0) or 0)
            if dropped:
                logger.warning(
                    "Trakt %s: skipped %d show row(s) with no episode number — "
                    "sending them would mark the whole show watched",
                    path, dropped,
                )
                totals["not_found"] += dropped
            if not payload:
                continue
            response = self._post(path, payload) or {}
            totals["batches"] += 1
            for bucket in ("added", "deleted", "existing", "updated"):
                counts = response.get(bucket)
                if isinstance(counts, dict):
                    key = "deleted" if bucket == "deleted" else "added"
                    totals[key] += sum(int(v or 0) for v in counts.values() if isinstance(v, (int, float)))
            not_found = response.get("not_found")
            if isinstance(not_found, dict):
                totals["not_found"] += sum(
                    len(v) for v in not_found.values() if isinstance(v, list)
                )
        return totals

    def _dropped_shows_write(self, path: str, items: list[dict]) -> dict:
        """Write Trakt's native dropped state; it only accepts TV shows."""
        totals: dict = {"added": 0, "deleted": 0, "not_found": 0, "batches": 0}
        valid: list[dict] = []
        for item in items:
            if str(item.get("media_type") or "").strip().lower() != "tv":
                totals["not_found"] += 1
                continue
            tmdb_id = str(item.get("tmdb_id") or "").strip()
            if not tmdb_id.isdigit():
                totals["not_found"] += 1
                continue
            valid.append({"ids": {"tmdb": int(tmdb_id)}})
        for start in range(0, len(valid), TRAKT_SYNC_BATCH_SIZE):
            response = self._post(path, {"shows": valid[start:start + TRAKT_SYNC_BATCH_SIZE]}) or {}
            totals["batches"] += 1
            added = response.get("added") or {}
            deleted = response.get("deleted") or {}
            totals["added"] += int(added.get("shows") or 0) if isinstance(added, dict) else 0
            totals["deleted"] += int(deleted.get("shows") or 0) if isinstance(deleted, dict) else 0
            not_found = response.get("not_found") or {}
            if isinstance(not_found, dict):
                totals["not_found"] += len(not_found.get("shows") or [])
        return totals

    def add_dropped_shows(self, items: list[dict]) -> dict:
        return self._dropped_shows_write("/users/hidden/dropped", items)

    def remove_dropped_shows(self, items: list[dict]) -> dict:
        return self._dropped_shows_write("/users/hidden/dropped/remove", items)

    def add_to_watchlist(self, items: list[dict]) -> dict:
        return self._sync_write("/sync/watchlist", items)

    def remove_from_watchlist(self, items: list[dict]) -> dict:
        return self._sync_write("/sync/watchlist/remove", items)

    def add_to_collection(self, items: list[dict]) -> dict:
        return self._sync_write("/sync/collection", items)

    def remove_from_collection(self, items: list[dict]) -> dict:
        return self._sync_write("/sync/collection/remove", items)

    def add_to_history(self, items: list[dict]) -> dict:
        return self._sync_write(
            "/sync/history", items, with_watched_at=True, episode_scoped=True,
        )

    def remove_from_history(self, items: list[dict]) -> dict:
        return self._sync_write("/sync/history/remove", items, episode_scoped=True)

    def add_to_custom_list(self, user: str, slug: str, items: list[dict]) -> dict:
        """Add items to one of the user's own Trakt lists."""
        return self._sync_write(f"/users/{user}/lists/{slug}/items", items)

    def remove_from_custom_list(self, user: str, slug: str, items: list[dict]) -> dict:
        return self._sync_write(f"/users/{user}/lists/{slug}/items/remove", items)
