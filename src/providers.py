"""Provider adapters that let any service act as a sync source or target.

The rest of the codebase syncs in one direction: providers are read, and
PublicMetaDB is written.  Cross-service sync pairs need every service to be
usable at both ends, so this module wraps each client in a uniform adapter.

Items are passed around in the same normalized dict shape the provider clients
already emit (``title``, ``year``, ``media_type``, ``tmdb_id``, ``imdb_id``,
``mal_id``, ``anilist_id``, ``ids``, ...), so there is no separate translation
layer to keep in step.

Identity across services is keyed on TMDB id where known, because that is what
``ItemMatcher`` already resolves everything to.  Anything without one falls back
to the next most portable id.  The key is what pair diffing and the managed-key
removal mode are recorded against, so it must be stable across runs.
"""

from __future__ import annotations

import bisect
import logging
import os
from datetime import datetime, timezone
from urllib.parse import quote, unquote

import requests

from .media_kind import is_anime

logger = logging.getLogger(__name__)

# ── Categories ─────────────────────────────────────────────────────────────
# Neutral names; each adapter maps them onto whatever its service calls them.
CATEGORY_WATCHLIST = "watchlist"
CATEGORY_HISTORY = "history"
CATEGORY_COLLECTION = "collection"
CATEGORY_RESUME = "resume"
CATEGORY_DROPPED = "dropped"

ALL_CATEGORIES = (
    CATEGORY_WATCHLIST, CATEGORY_HISTORY, CATEGORY_COLLECTION, CATEGORY_RESUME,
    CATEGORY_DROPPED,
)

CATEGORY_LABELS = {
    CATEGORY_WATCHLIST: "Watchlist / Plan to Watch",
    CATEGORY_HISTORY: "Watch History",
    CATEGORY_COLLECTION: "Completed / Collection",
    CATEGORY_RESUME: "Continue Watching",
    CATEGORY_DROPPED: "Dropped Shows",
}

# ── Removal modes ──────────────────────────────────────────────────────────
# additive: only ever add to the target (default; cannot damage a library)
# managed:  may remove, but only keys this pair previously wrote
# mirror:   may remove anything on the target that is not in the source
REMOVAL_ADDITIVE = "additive"
REMOVAL_MANAGED = "managed"
REMOVAL_MIRROR = "mirror"

ALL_REMOVAL_MODES = (REMOVAL_ADDITIVE, REMOVAL_MANAGED, REMOVAL_MIRROR)

REMOVAL_MODE_LABELS = {
    REMOVAL_ADDITIVE: "Additive only — never remove from the target",
    REMOVAL_MANAGED: "Mirror, but only items this pair added",
    REMOVAL_MIRROR: "Full mirror — may remove items added manually on the target",
}

# Direction of a pair.
#
# one_way: read the source, write the target. Unambiguous, no conflicts.
# two_way: both services end up holding the union of the two. This is NOT two
#   one-way passes run back to back — that would let the order decide whether a
#   deletion propagates or gets resurrected by the opposite direction. Instead
#   the pair's managed-key set is treated as *the state both sides last agreed
#   on*, which is what makes a one-sided item interpretable: present on one side
#   and previously synced means it was deleted on the other, while present on one
#   side and never synced means it is new. See CrossSyncService._run_category.
MODE_ONE_WAY = "one_way"
MODE_TWO_WAY = "two_way"

ALL_PAIR_MODES = (MODE_ONE_WAY, MODE_TWO_WAY)

PAIR_MODE_LABELS = {
    MODE_ONE_WAY: "One-way — copy from the first service to the second",
    MODE_TWO_WAY: "Two-way — keep both services holding the same items",
}

#: Removal modes that mean something in two-way. `mirror` is "make the target
#: match the source", which cannot hold in both directions at once — applied
#: bidirectionally it just means whichever side ran first wins and the other's
#: unique items are destroyed. It is downgraded rather than offered.
TWO_WAY_REMOVAL_MODES = (REMOVAL_ADDITIVE, REMOVAL_MANAGED)

# Privacy of a list a pair *creates* on its target. Only two providers can act
# on this — PublicMetaDB and Trakt are the only ones that both accept writes and
# have a notion of list privacy — so `supports_visibility` gates the control
# rather than showing a setting that silently does nothing.
VISIBILITY_PRIVATE = "private"
VISIBILITY_PUBLIC = "public"

ALL_VISIBILITIES = (VISIBILITY_PRIVATE, VISIBILITY_PUBLIC)

VISIBILITY_LABELS = {
    VISIBILITY_PRIVATE: "Private — only you can see it",
    VISIBILITY_PUBLIC: "Public — anyone with the link can see it",
}


#: Marker an adapter puts on a watchlist item to say whether it is genuinely
#: *planned* — something the user intends to watch — rather than merely a member
#: of some list that happens to map onto the watchlist category.
#:
#: The two are not the same thing, and conflating them is what filled a
#: PublicMetaDB watchlist with thousands of entries nobody planned to watch. A
#: curated MDBList list, a Trakt personal list and PMDB's Picks all answer
#: ``CATEGORY_WATCHLIST`` because that is the only category they fit, but none of
#: them means "plan to watch". Only a real plan-to-watch source does: SIMKL
#: ``plantowatch``, AniList ``PLANNING``, Trakt's own watchlist, MDBList's own
#: ``/watchlist``, PMDB's native watchlist.
PLANNED_FLAG = "_syncmeta_planned"
SIMKL_CUSTOM_LIST_FLAG = "_syncmeta_simkl_custom_list"

#: Statuses that mean plan-to-watch, across the providers that name one.
PLANNED_STATUSES = frozenset({
    "plantowatch", "plan_to_watch", "plan-to-watch", "planning", "planned",
})


def mark_planned(items: list[dict], planned: bool) -> list[dict]:
    """Stamp a batch of items with whether their source means plan-to-watch."""
    return [{**item, PLANNED_FLAG: bool(planned)} for item in items or []]


def is_planned(item: dict) -> bool | None:
    """True, False, or None when the source never said.

    None matters: an item stored before this flag existed, or produced by a
    third-party adapter, must not be silently dropped. Only an explicit False —
    a source that positively is not plan-to-watch — is refused.
    """
    if not isinstance(item, dict) or PLANNED_FLAG not in item:
        return None
    return bool(item.get(PLANNED_FLAG))


def plan_to_watch_only(items: list[dict]) -> tuple[list[dict], int]:
    """Split watchlist items into the plan-to-watch ones and a count of the rest."""
    kept = [item for item in items or [] if is_planned(item) is True]
    return kept, len(items or []) - len(kept)


def item_key(item: dict) -> str:
    """Return a stable cross-provider identity key for an item.

    TMDB is preferred because every provider either supplies it or can be mapped
    to it, which is what makes an id from one service comparable with an id from
    another.  Episodes are keyed down to season/episode so history diffs work at
    episode granularity.
    """
    ids = item.get("ids") or {}

    def _first(*values) -> str:
        for value in values:
            text = str(value or "").strip()
            if text and text.lower() not in {"none", "null"}:
                return text
        return ""

    media_type = str(item.get("media_type") or "").strip().lower() or "unknown"

    namespace = ""
    value = ""
    for candidate_namespace, candidate_value in (
        ("tmdb", _first(item.get("tmdb_id"), ids.get("tmdb"))),
        ("imdb", _first(item.get("imdb_id"), ids.get("imdb"))),
        ("anilist", _first(item.get("anilist_id"), ids.get("anilist"))),
        ("mal", _first(item.get("mal_id"), ids.get("mal"))),
        ("tvdb", _first(item.get("tvdb_id"), ids.get("tvdb"))),
        ("anidb", _first(item.get("anidb_id"), ids.get("anidb"))),
        ("simkl", _first(item.get("simkl_id"), ids.get("simkl"))),
    ):
        if candidate_value:
            namespace, value = candidate_namespace, candidate_value
            break

    if not value:
        # Last resort so unidentifiable items still diff against themselves
        # rather than colliding with every other unidentifiable item.
        namespace = "title"
        value = f"{_first(item.get('title'))}:{_first(item.get('year'))}".lower()

    key = f"{media_type}:{namespace}:{value}"

    season = item.get("season")
    episode = item.get("episode")
    if season is not None and episode is not None:
        try:
            key = f"{key}:s{int(season)}e{int(episode)}"
        except (TypeError, ValueError):
            pass
    return key


def _write_resume_points(client, items: list[dict]) -> dict:
    """Keep exact receipts because each scrobble is a separate API call."""
    confirmed, rejected = [], []
    for item in items:
        key = item_key(item)
        try:
            saved = client.save_playback_progress(item)
        except Exception:
            logger.warning("Could not save resume point for %s", key, exc_info=True)
            continue  # No receipt: leave this action outstanding for a retry.
        if saved:
            confirmed.append(key)
        else:
            rejected.append(key)
    return {
        "added": len(confirmed), "not_found": len(rejected),
        "confirmed_keys": confirmed, "not_found_keys": rejected,
    }


#: The canonical shape a play timestamp is compared in. Providers report the
#: same instant with different spellings ("2024-01-02T03:04:05.000Z",
#: "2024-01-02T03:04:05+00:00"), and two spellings of one play must not read as
#: two plays — that is how a rewatch sync turns into an endless re-add loop.
_PLAY_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def normalize_watched_at(value) -> str:
    """Return a play timestamp as UTC seconds, or "" when there is none.

    Sub-second precision is deliberately dropped: no provider round-trips it
    faithfully, and keeping it would make the same play compare unequal to
    itself after one hop.
    """
    text = str(value or "").strip()
    if not text or text.lower() in {"none", "null"}:
        return ""
    candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime(_PLAY_TIME_FORMAT)


def watched_at_epoch(value) -> int | None:
    """A play timestamp as epoch seconds, or None when there is none."""
    text = normalize_watched_at(value)
    if not text:
        return None
    return int(
        datetime.strptime(text, _PLAY_TIME_FORMAT)
        .replace(tzinfo=timezone.utc)
        .timestamp()
    )


def _env_play_window() -> int:
    raw = os.getenv("SYNCMETA_PLAY_MATCH_WINDOW", "").strip()
    if not raw:
        return _DEFAULT_PLAY_MATCH_WINDOW
    try:
        return max(0, min(86400, int(float(raw))))
    except ValueError:
        logger.warning(
            "Ignoring invalid SYNCMETA_PLAY_MATCH_WINDOW %r; using %d",
            raw, _DEFAULT_PLAY_MATCH_WINDOW,
        )
        return _DEFAULT_PLAY_MATCH_WINDOW


#: How far apart two records of the same episode have to be before they count as
#: two viewings rather than one.
#:
#: Services do not agree on *when* a play happened. Trakt stamps the scrobble,
#: SIMKL stamps when its server recorded it, an importer stamps whatever it was
#: given — the same viewing routinely arrives seconds or minutes apart. Matched
#: on the exact second, every hop then looked like a fresh rewatch, so one
#: viewing multiplied into one play per service and kept growing.
#:
#: Fifteen minutes is comfortably wider than that drift and still narrower than
#: a real repeat viewing, which cannot happen faster than the runtime: a 20-plus
#: minute episode watched twice back to back is still two plays. Something very
#: short rewatched immediately collapses into one, which is the accepted cost.
_DEFAULT_PLAY_MATCH_WINDOW = 900
PLAY_MATCH_WINDOW_SECONDS = _env_play_window()


class PlaySet:
    """The play times known for one episode, compared with tolerance.

    Kept sorted and bisected because a real history is large — this is consulted
    once per source row per run.
    """

    __slots__ = ("_epochs", "_window", "_had_presence")

    def __init__(self, stamps=(), window: int | None = None):
        self._window = PLAY_MATCH_WINDOW_SECONDS if window is None else max(0, int(window))
        self._epochs: list[int] = sorted(
            epoch for epoch in (watched_at_epoch(value) for value in stamps or ())
            if epoch is not None
        )
        self._had_presence = False

    def __bool__(self) -> bool:
        return bool(self._epochs)

    @property
    def stamped(self) -> bool:
        """Whether anything here carries a usable time at all."""
        return bool(self._epochs)

    def matches(self, value) -> bool:
        """Whether ``value`` is one of the viewings already recorded."""
        epoch = watched_at_epoch(value)
        if epoch is None:
            # A row with no time of its own is presence, not a distinct play.
            return self._had_presence or bool(self._epochs)
        index = bisect.bisect_left(self._epochs, epoch)
        for neighbour in self._epochs[max(0, index - 1):index + 1]:
            if abs(neighbour - epoch) <= self._window:
                return True
        return False

    def add(self, value) -> None:
        epoch = watched_at_epoch(value)
        if epoch is None:
            self._had_presence = True
            return
        bisect.insort(self._epochs, epoch)


def history_play_key(item: dict) -> str:
    """Identity of one *play*, as opposed to one watched episode.

    ``item_key`` answers "which episode is this", which is the right question
    for a watchlist and the wrong one for history: watching an episode twice is
    two rows that share an episode key, so keying history on identity alone
    collapses every rewatch into the first play and no second watch is ever
    synced anywhere.  A row with no timestamp keys as presence-only, which is
    what providers that record watched *state* rather than plays report.
    """
    return f"{item_key(item)}@{normalize_watched_at(item.get('watched_at'))}"


def is_episode_scoped(item: dict) -> bool:
    """Whether a history row names what was actually watched.

    A movie is one thing and needs no coordinates.  A show row without a season
    and episode names only the series, and every service's history API reads a
    bare show as *the whole show* — writing one because a single episode was
    watched marks seasons the user has never seen.  Such a row is dropped, never
    guessed at, the same rule the Library applies to its own store.
    """
    media_type = str(item.get("media_type") or "").strip().lower()
    if media_type == "movie":
        return True
    try:
        return int(item.get("season")) >= 0 and int(item.get("episode")) >= 0
    except (TypeError, ValueError):
        return False


def episode_scoped_history(items: list[dict], action: str = "write") -> tuple[list[dict], int]:
    """Split history rows into the usable ones and a count of the rest.

    The rule cuts both ways. Sent as a write, a bare show entry marks every
    season watched; sent as a delete, it erases the show's entire watch history.
    Either way the row names something far larger than what it meant.
    """
    kept = [item for item in items or [] if is_episode_scoped(item)]
    dropped = len(items or []) - len(kept)
    if dropped:
        logger.warning(
            "Dropping %d history row(s) that name a show but no episode; "
            "the %s would have covered the whole show",
            dropped, action,
        )
    return kept, dropped


def has_portable_identity(item: dict) -> bool:
    """Whether an item carries an id that can be matched on another service.

    Items that fall back to a title/year key cannot be compared across providers
    with any confidence, so callers count them as unmapped rather than acting on
    them.
    """
    if str(item.get("match_confidence") or "").lower() in {"probable", "unresolved", "ambiguous"}:
        return False
    return ":title:" not in item_key(item)


def _map_tvdb_episode_with_anime_seasons(
    seasons: list[dict], tvdb_season: int, tvdb_episode: int,
) -> tuple[int, int] | None:
    """Translate one TVDB episode only when the PMDB arc identifies one target."""
    matches: set[tuple[int, int]] = set()
    for row in seasons:
        try:
            if int(row["season_number"]) != tvdb_season:
                continue
            season = int(row["tmdb_season"])
            start = int(row["tmdb_episode_start"])
            count = row.get("episode_count")
            end = row.get("tmdb_episode_end")
            if season <= 0 or start <= 0 or tvdb_episode <= 0:
                continue
            if count is not None:
                if int(count) <= 0 or tvdb_episode > int(count):
                    continue
            episode = start + tvdb_episode - 1
            if end is not None:
                if int(end) < start or episode > int(end):
                    continue
            matches.add((season, episode))
        except (TypeError, ValueError, KeyError):
            continue
    return next(iter(matches)) if len(matches) == 1 else None


def enrich_identity(item: dict, anime_seasons_lookup=None, infer_anime_from_tvdb: bool = False) -> dict:
    """Map anime identity and episode coordinates into TMDB's structure.

    AniList reports AniList/MAL ids and no TMDB id, while Trakt and PMDB report
    TMDB.  Without this the same show read from two services would produce two
    different keys, every item would look new on every run, and a pair would
    re-add its whole source list forever.

    SIMKL and AniList model each anime season/cour as its own title, while TMDB
    commonly stores the whole series under one id with several seasons.  The
    exact AniList/MAL/AniDB mapping is therefore authoritative for anime: it may
    replace a provider's season-title TMDB id with the mapped series id and, for
    history rows, translate local episode numbers to TMDB season/episode.

    Returns the item unchanged when no exact anime mapping is available.
    """
    ids = item.get("ids") or {}
    has_tmdb = bool(str(item.get("tmdb_id") or ids.get("tmdb") or "").strip())
    looks_anime = is_anime(item)
    if infer_anime_from_tvdb and has_tmdb and not looks_anime:
        tvdb_id = item.get("tvdb_id") or ids.get("tvdb")
        if tvdb_id:
            try:
                from . import fribb_client
                mapped = fribb_client.lookup_tvdb_series(int(tvdb_id))
                mapped_tmdb, namespace = fribb_client.extract_tmdb(
                    (mapped or {}).get("themoviedb_id") or (mapped or {}).get("themoviedb")
                )
                if mapped_tmdb and namespace == "tv":
                    if str(mapped_tmdb) != str(item.get("tmdb_id") or ids.get("tmdb")):
                        return {**item, "match_confidence": "ambiguous"}
                    item = {**item, "is_anime": True}
                    looks_anime = True
            except (TypeError, ValueError):
                pass
            except Exception:
                logger.debug("TVDB anime identification failed for %r", item.get("title"), exc_info=True)
    if has_tmdb and not looks_anime:
        return item

    canonical = item.get("canonical_identity") or {}
    if (looks_anime and has_tmdb and isinstance(canonical, dict)
            and canonical.get("confidence") in {"exact", "verified"}
            and str(canonical.get("tmdb_id")) == str(item.get("tmdb_id") or ids.get("tmdb"))
            and canonical.get("namespace") == str(item.get("media_type") or "").lower()):
        return {**item, "match_confidence": canonical["confidence"]}

    from . import fribb_client

    candidates: list[tuple[str, dict, int, str | None]] = []
    try:
        for source_name, value, lookup in (
            ("anilist", item.get("anilist_id") or ids.get("anilist"), fribb_client.lookup_by_anilist),
            ("mal", item.get("mal_id") or ids.get("mal"), fribb_client.lookup_by_mal),
            ("anidb", item.get("anidb_id") or ids.get("anidb"), fribb_client.lookup_by_anidb),
            ("simkl", item.get("simkl_id") or ids.get("simkl"), fribb_client.lookup_by_simkl),
        ):
            if not value:
                continue
            try:
                entry = lookup(int(value))
            except (TypeError, ValueError):
                entry = None
            if isinstance(entry, dict):
                candidate, namespace = fribb_client.extract_tmdb(
                    entry.get("themoviedb_id") or entry.get("themoviedb")
                )
                if candidate:
                    candidates.append((source_name, entry, candidate, namespace))
        # A TVDB id alone does not prove that a show is anime. Once the source
        # explicitly says it is, a *unique* Fribb TVDB match can still give a
        # portable series identity for watchlist and collection sync. Shared
        # TVDB ids span multiple cours, so lookup_by_tvdb refuses those.
        if looks_anime and not candidates:
            tvdb_id = item.get("tvdb_id") or ids.get("tvdb")
            try:
                tvdb_entry = (
                    fribb_client.lookup_by_tvdb(int(tvdb_id))
                    or fribb_client.lookup_tvdb_series(int(tvdb_id))
                ) if tvdb_id else None
            except (TypeError, ValueError):
                tvdb_entry = None
            if isinstance(tvdb_entry, dict):
                candidate, namespace = fribb_client.extract_tmdb(
                    tvdb_entry.get("themoviedb_id") or tvdb_entry.get("themoviedb")
                )
                if candidate:
                    candidates.append(("tvdb", tvdb_entry, candidate, namespace))
    except Exception:
        logger.debug("Identity enrichment failed for %r", item.get("title"), exc_info=True)
        return {**item, "match_confidence": "probable"} if looks_anime else item

    if not candidates:
        return {**item, "match_confidence": "probable"} if looks_anime else item
    native = [candidate for candidate in candidates if candidate[0] in {"anilist", "mal", "anidb"}]
    counted = native or candidates
    grouped: dict[tuple[int, str | None], list[tuple[str, dict, int, str | None]]] = {}
    for candidate in counted:
        grouped.setdefault((candidate[2], candidate[3]), []).append(candidate)
    ranked = sorted(grouped.values(), key=lambda group: -len(group))
    if len(ranked) > 1 and len(ranked[0]) == len(ranked[1]):
        return {**item, "match_confidence": "ambiguous",
                "mapping_evidence": [f"{source}:tmdb:{namespace or ''}:{tmdb}"
                                     for source, _, tmdb, namespace in candidates]}
    chosen = ranked[0]
    source_name, entry, tmdb_id, mapped_media_type = chosen[0]

    item_media_type = str(item.get("media_type") or "").strip().lower()
    if mapped_media_type and item_media_type and item_media_type != mapped_media_type:
        # The mapping is for the other TMDB namespace; adopting it would key the
        # item as the wrong thing entirely.
        return {**item, "match_confidence": "ambiguous"}

    enriched = dict(item)
    enriched["tmdb_id"] = str(tmdb_id)
    enriched["match_confidence"] = "verified" if len(chosen) > 1 else "exact"
    enriched["anime_mapping_source"] = "fribb_exact"
    enriched["mapping_evidence"] = [source for source, _, _, _ in chosen]
    enriched_ids = dict(ids)
    enriched_ids["tmdb"] = str(tmdb_id)
    mapped_tvdb_id = entry.get("tvdb_id")
    if mapped_tvdb_id and not (item.get("tvdb_id") or ids.get("tvdb")):
        enriched["tvdb_id"] = str(mapped_tvdb_id)
        enriched_ids["tvdb"] = str(mapped_tvdb_id)
    # The same Fribb entry usually carries the IMDB id too. Trakt and SIMKL
    # match on IMDB more reliably than on a TMDB tv id, so an anime-native item
    # gains the id the target's writer actually wants.
    if not str(item.get("imdb_id") or ids.get("imdb") or "").strip():
        imdb_id = fribb_client.single_imdb_id(entry.get("imdb_id"))
        if imdb_id:
            enriched["imdb_id"] = imdb_id
            enriched_ids.setdefault("imdb", imdb_id)

    # Prefer direct TMDB episode coordinates from Anime-Lists XML. They cover
    # entries whose TVDB numbering has splits/offsets that a simple season
    # number cannot express.
    episode_raw = item.get("episode")
    if episode_raw is None:
        episode_raw = item.get("number")
    try:
        episode = int(episode_raw) if episode_raw is not None else None
    except (TypeError, ValueError):
        episode = None
    try:
        source_season = int(item.get("season") or 1)
    except (TypeError, ValueError):
        source_season = 1

    direct_coordinates = None
    anidb_raw = item.get("anidb_id") or ids.get("anidb") or entry.get("anidb_id")
    if episode is not None and anidb_raw:
        try:
            from . import anime_mapping_store
            direct_coordinates = anime_mapping_store.resolve_tvdb_episode_from_anidb_episode(
                int(anidb_raw), episode, anidb_season=max(1, source_season),
            )
        except (TypeError, ValueError):
            direct_coordinates = None
        except Exception:
            logger.debug("Anime episode-coordinate lookup failed for %r", item.get("title"), exc_info=True)

    coordinates_are_tmdb = bool(item.get("_syncmeta_tmdb_coordinates"))
    mapped_season = source_season if coordinates_are_tmdb else None
    mapped_episode = episode if coordinates_are_tmdb else None
    mapped_tmdb_id = None
    if source_name == "tvdb" and episode is not None and not coordinates_are_tmdb:
        try:
            from . import anime_mapping_store
            tvdb_id = int(item.get("tvdb_id") or ids.get("tvdb"))
            tvdb_mapping = anime_mapping_store.resolve_tmdb_episode_from_tvdb_episode(
                tvdb_id, source_season, episode,
            )
            if (tvdb_mapping and int(tvdb_mapping["tmdb_id"]) == tmdb_id):
                mapped_season = int(tvdb_mapping["tmdb_season"])
                mapped_episode = int(tvdb_mapping["tmdb_episode"])
        except (TypeError, ValueError, KeyError):
            pass
        except Exception:
            logger.debug("TVDB episode lookup failed for %r", item.get("title"), exc_info=True)
    if mapped_season is None and isinstance(direct_coordinates, dict):
        if direct_coordinates.get("tmdb_season") is not None and direct_coordinates.get("tmdb_episode") is not None:
            mapped_season = direct_coordinates.get("tmdb_season")
            mapped_episode = direct_coordinates.get("tmdb_episode")
            mapped_tmdb_id = direct_coordinates.get("tmdb_id")

    season_map = entry.get("season")
    offset_map = entry.get("episode_offset")
    # AniDB-backed Anime-Lists entries are normally remapped one episode at a
    # time.  Persist a cour range as well when its two endpoints prove that the
    # mapping is contiguous.  That gives a restarted Library enough evidence
    # for reverse projection even if Anime-Lists/Fribb is unavailable later.
    if anidb_raw and (enriched.get("anilist_id") or ids.get("anilist")):
        try:
            episode_count = int(item.get("anilist_episode_count") or 0)
            anidb_id = int(anidb_raw)
        except (TypeError, ValueError):
            episode_count = anidb_id = 0
        if 0 < episode_count <= 500 and anidb_id:
            try:
                from . import anime_mapping_store
                first_coordinate = anime_mapping_store.resolve_tvdb_episode_from_anidb_episode(
                    anidb_id, 1, anidb_season=max(1, source_season),
                ) or {}
                last_coordinate = anime_mapping_store.resolve_tvdb_episode_from_anidb_episode(
                    anidb_id, episode_count, anidb_season=max(1, source_season),
                ) or {}
                first_season = int(first_coordinate.get("tmdb_season"))
                last_season = int(last_coordinate.get("tmdb_season"))
                first_episode = int(first_coordinate.get("tmdb_episode"))
                last_episode = int(last_coordinate.get("tmdb_episode"))
                first_tmdb_id = first_coordinate.get("tmdb_id")
                last_tmdb_id = last_coordinate.get("tmdb_id")
                canonical_tmdb_id = int(tmdb_id)
                same_title = (
                    first_tmdb_id in (None, "", canonical_tmdb_id, str(canonical_tmdb_id))
                    and last_tmdb_id in (None, "", canonical_tmdb_id, str(canonical_tmdb_id))
                )
                if (same_title and first_season == last_season
                        and last_episode - first_episode == episode_count - 1):
                    enriched.setdefault("season", first_season)
                    enriched["local_season"] = source_season
                    enriched["episode_start"] = first_episode
                    enriched["episode_end"] = last_episode
                    enriched["episode_offset"] = first_episode - 1
            except (TypeError, ValueError):
                pass
            except Exception:
                logger.debug("Anime AniDB cour-range lookup failed for %r", item.get("title"), exc_info=True)
    if enriched.get("anilist_id") or ids.get("anilist"):
        try:
            simple_season = int(season_map.get("tmdb")) if isinstance(season_map, dict) else 0
            simple_offset = int(offset_map.get("tmdb", 0)) if isinstance(offset_map, dict) else 0
            episode_count = int(item.get("anilist_episode_count") or 0)
        except (TypeError, ValueError):
            simple_season = simple_offset = episode_count = 0
        if (simple_season > 0 and 0 <= simple_offset < 10000
                and 0 < episode_count <= 500 and not anidb_raw):
            enriched.setdefault("season", simple_season)
            enriched["local_season"] = source_season
            enriched["episode_start"] = simple_offset + 1
            enriched["episode_end"] = simple_offset + episode_count
            enriched["episode_offset"] = simple_offset
    if mapped_season is None and source_name != "tvdb" and isinstance(season_map, dict):
        mapped_season = season_map.get("tmdb")
        if mapped_season is not None and episode is not None:
            offset = offset_map.get("tmdb", 0) if isinstance(offset_map, dict) else 0
            try:
                mapped_episode = int(offset or 0) + episode
            except (TypeError, ValueError):
                mapped_episode = episode

    # Keep TVDB coordinates in their own namespace. A TVDB season/episode is
    # not a TMDB season/episode, even when the numbers happen to coincide.
    tvdb_season = source_season if source_name == "tvdb" else (
        direct_coordinates.get("tvdb_season") if isinstance(direct_coordinates, dict) else None
    )
    tvdb_episode = episode if source_name == "tvdb" else (
        direct_coordinates.get("tvdb_episode") if isinstance(direct_coordinates, dict) else None
    )
    if tvdb_season is None and isinstance(season_map, dict):
        tvdb_season = season_map.get("tvdb")
        if tvdb_season is not None and episode is not None:
            offset = offset_map.get("tvdb", 0) if isinstance(offset_map, dict) else 0
            try:
                tvdb_episode = int(offset or 0) + episode
            except (TypeError, ValueError):
                tvdb_episode = episode
    if (mapped_season is None and tvdb_season is not None
            and tvdb_episode is not None and anime_seasons_lookup is not None):
        try:
            translated = _map_tvdb_episode_with_anime_seasons(
                anime_seasons_lookup(tmdb_id), int(tvdb_season), int(tvdb_episode),
            )
            if translated:
                mapped_season, mapped_episode = translated
        except Exception:
            logger.debug("PMDB anime season lookup failed for %r", item.get("title"), exc_info=True)
    try:
        if tvdb_season is not None and int(tvdb_season) > 0:
            enriched["tvdb_season"] = int(tvdb_season)
            if tvdb_episode is not None and int(tvdb_episode) > 0:
                enriched["tvdb_episode"] = int(tvdb_episode)
    except (TypeError, ValueError):
        pass

    # A TVDB-only mapping establishes the series but cannot justify a history
    # or resume write to a TMDB-keyed destination. Leave it unresolved until a
    # direct TMDB mapping (or a verified manual mapping) is available.
    native_episode_structure = bool(
        item.get("anilist_id") or ids.get("anilist")
        or item.get("mal_id") or ids.get("mal")
        or item.get("anidb_id") or ids.get("anidb")
        or source_name == "simkl"
        or str(item.get("simkl_type") or "").lower() == "anime"
    )
    if (episode is not None and not coordinates_are_tmdb
            and mapped_season is None
            and (source_name == "tvdb" or native_episode_structure)):
        enriched["match_confidence"] = "probable"

    try:
        if mapped_tmdb_id:
            enriched["tmdb_id"] = str(int(mapped_tmdb_id))
            enriched_ids["tmdb"] = str(int(mapped_tmdb_id))
        if mapped_season is not None and int(mapped_season) > 0:
            enriched["season"] = int(mapped_season)
            if mapped_episode is not None and int(mapped_episode) > 0:
                enriched["episode"] = int(mapped_episode)
                enriched["_syncmeta_tmdb_coordinates"] = True
    except (TypeError, ValueError):
        logger.debug("Ignoring invalid mapped anime coordinates for %r", item.get("title"))
    enriched["ids"] = enriched_ids
    return enriched


class ProviderAdapter:
    """Uniform read/write surface over one service."""

    key: str = ""
    label: str = ""
    instance_id: str = "default"

    @property
    def identity(self) -> str:
        instance = str(getattr(self, "instance_id", "default") or "default")
        return self.key if instance == "default" else f"{self.key}@{instance}"

    #: Categories this adapter can read and write. A category present in
    #: ``writes`` still requires ``can_write()`` to be true at runtime.
    reads: tuple[str, ...] = ()
    writes: tuple[str, ...] = ()

    #: Whether this provider's watch history is a *play log* — it stores one
    #: record per viewing and reports them all back — as opposed to watched
    #: *state*, which is one flag or one progress count per episode.
    #:
    #: This gates rewatch propagation, and it has to be declared rather than
    #: guessed: writing a second play to a service that only reports state means
    #: the next run reads back the same single row, sees the extra play missing
    #: again, and writes it again, forever.  So a rewatch is only carried to a
    #: target that can actually hold it.
    records_plays: bool = False
    sync_rewatches: bool = True

    #: Whether this provider has named lists worth offering per pair. False for
    #: providers whose categories are single fixed lists (SIMKL/AniList statuses).
    supports_list_selection: bool = False

    #: Whether items can be written into a *named list* on this provider rather
    #: than only its fixed watchlist/collection. SIMKL and AniList have no
    #: writable custom lists, so a custom-list destination must not be offered
    #: for them at all.
    # None means an older/third-party adapter did not declare the capability;
    # built-in adapters always declare True or False explicitly.
    supports_target_lists: bool | None = None
    #: True when this provider can create a list and be told whether it is
    #: public. False everywhere else, and the pair editor hides the control.
    supports_visibility: bool = False

    #: Whether ``search_lists`` actually queries the provider. Only Trakt and
    #: MDBList expose a public list search; offering the box elsewhere invites a
    #: search that can only ever come back empty.
    supports_list_search: bool = False
    # Categories for which a named destination is meaningful.  This is exposed
    # explicitly so clients do not offer a custom-list picker for watch history.
    target_list_categories: tuple[str, ...] = ()

    def can_write(self) -> bool:
        """Whether the configured credentials permit writing at all."""
        return True

    def write_blocked_reason(self) -> str:
        """Human-readable explanation when ``can_write()`` is False."""
        return ""

    def last_read_complete(self) -> bool:
        """Whether this adapter's most recent read returned everything.

        False turns a successful fetch into one that may be added from but never
        deleted from — a page that never arrived is indistinguishable from a
        page whose contents were removed.

        Only providers that can actually detect truncation report it: today
        PublicMetaDB (a promised page that came back empty) and MDBList (a
        pagination cursor that stops advancing). Trakt, SIMKL and AniList end
        their reads on an unambiguous signal and have no known silent-truncation
        path, so they answer True.
        """
        client = getattr(self, "_client", None)
        return bool(getattr(client, "last_read_complete", True)) and getattr(self, "_selected_read_complete", True)

    def accepts(self, category: str, item: dict, target_list: str = "") -> bool:
        """Whether this target will actually store ``item`` in ``category``.

        Declared rather than discovered after the fact, because it has to shape
        the *diff*, not just the write: an item the target refuses must not sit
        in the source set pretending to be present, or a stale entry the target
        already holds could never be recognised as stale and removed.
        """
        return True

    def readable_categories(self) -> tuple[str, ...]:
        return self.reads

    def writable_categories(self) -> tuple[str, ...]:
        return self.writes if self.can_write() else ()

    def fetch(self, category: str, source_lists: list[str] | None = None) -> list[dict]:
        """Read a category.

        ``source_lists`` narrows the read to specific named lists when the
        provider has them (see ``list_sources``).  Empty or None means the
        provider's default for that category — e.g. Trakt's own watchlist.
        """
        raise NotImplementedError

    def fetch_target(self, category: str, target_list: str = "") -> list[dict]:
        """Read the exact destination that ``add``/``remove`` will mutate."""
        lists = [target_list] if str(target_list or "").strip() else None
        return self.fetch(category, lists)

    def list_sources(self) -> list[dict]:
        """Named lists this provider can read, for per-pair selection.

        Returns ``[{"key", "label", "categories"}]``.  Providers whose
        categories are single fixed lists (SIMKL statuses, AniList statuses)
        return nothing, and their pairs simply sync the whole category.
        """
        return []

    def target_lists(self) -> list[dict]:
        """Named lists items can be written into. Empty unless supported."""
        return []

    def create_target_list(self, name: str, visibility: str = VISIBILITY_PRIVATE) -> dict:
        """Create a writable static destination list when the provider supports it."""
        raise ValueError(f"{self.label} cannot create destination lists")

    def search_lists(self, query: str) -> list[dict]:
        """Public lists matching a query, for adding one not already selected."""
        return []

    def safe_search_lists(self, query: str) -> list[dict]:
        if not str(query or "").strip():
            return []
        try:
            return list(self.search_lists(query))
        except Exception:
            logger.warning("%s: list search failed", self.label, exc_info=True)
            return []

    def safe_target_lists(self) -> list[dict]:
        if not self.supports_target_lists or not self.can_write():
            return []
        try:
            return list(self.target_lists())
        except Exception:
            logger.warning("%s: could not enumerate writable lists", self.label, exc_info=True)
            return []

    def add(
        self, category: str, items: list[dict], target_list: str = "",
        visibility: str = VISIBILITY_PRIVATE,
    ) -> dict:
        """Write ``items``. ``visibility`` applies only to a list this call has
        to create; an existing list is never re-flagged."""
        raise NotImplementedError

    def remove(self, category: str, items: list[dict], target_list: str = "") -> dict:
        raise NotImplementedError

    # ── helpers ────────────────────────────────────────────────────────────

    def describe(self) -> dict:
        """Capability summary for the UI."""
        return {
            "key": self.key,
            "label": self.label,
            "supports_rewatches": self.records_plays or self.key == "anilist",
            "rewatch_mode": "count" if self.key == "anilist" else "plays" if self.records_plays else "none",
            "sync_rewatches": (self.records_plays or self.key == "anilist") and self.sync_rewatches,
            "reads": list(self.readable_categories()),
            "writes": list(self.writable_categories()),
            "write_blocked_reason": "" if self.can_write() else self.write_blocked_reason(),
            # Named lists are deliberately NOT included: enumerating them hits
            # every provider's API, which made opening the pair editor wait on
            # live network calls. They are fetched on demand instead.
            "has_lists": bool(self.reads) and self.supports_list_selection,
            "has_target_lists": self.supports_target_lists and self.can_write(),
            "target_list_categories": list(self.target_list_categories),
            "has_list_search": bool(self.supports_list_search),
            "has_visibility": bool(self.supports_visibility) and self.can_write(),
        }

    def safe_list_sources(self) -> list[dict]:
        """list_sources() but never raising — it hits the network for some
        providers, and a capability report must not fail because one is down."""
        try:
            return list(self.list_sources())
        except Exception:
            logger.warning("%s: could not enumerate lists", self.label, exc_info=True)
            return []

    def _unsupported(self, category: str, action: str) -> dict:
        raise ValueError(f"{self.label} cannot {action} {category!r}")


class TraktAdapter(ProviderAdapter):
    key = "trakt"
    label = "Trakt"
    # /sync/history is a play log: every viewing is its own record, and the
    # paginated read hands all of them back.
    records_plays = True
    reads = (CATEGORY_WATCHLIST, CATEGORY_HISTORY, CATEGORY_COLLECTION, CATEGORY_RESUME, CATEGORY_DROPPED)
    writes = (CATEGORY_WATCHLIST, CATEGORY_HISTORY, CATEGORY_COLLECTION, CATEGORY_RESUME, CATEGORY_DROPPED)
    supports_list_selection = True
    supports_target_lists = True
    supports_visibility = True
    supports_list_search = True
    target_list_categories = (CATEGORY_WATCHLIST, CATEGORY_COLLECTION, CATEGORY_DROPPED)

    _SIMKL_STATUS_LABELS = {
        "watching": "Watching",
        "completed": "Completed",
        "hold": "On Hold",
        "dropped": "Dropped",
    }

    def __init__(self, client):
        self._client = client

    def list_sources(self) -> list[dict]:
        """Trakt's own watchlist plus the user's personal and liked lists."""
        out = [
            {"key": "watchlist", "label": "Watchlist", "category": CATEGORY_WATCHLIST, "kind": "status"},
            {"key": "collection", "label": "Collection", "category": CATEGORY_COLLECTION, "kind": "status"},
            {"key": "history", "label": "Watch History", "category": CATEGORY_HISTORY, "kind": "status"},
            {"key": "dropped", "label": "Dropped Shows", "category": CATEGORY_DROPPED, "kind": "status"},
        ]
        try:
            personal_lists = self._client.get_personal_lists_metadata() or []
        except Exception:
            personal_lists = []
            logger.warning("Trakt: could not enumerate personal lists", exc_info=True)
        for meta in personal_lists:
            out.append({
                "key": f"list:{meta.get('user')}/{meta.get('slug')}",
                "label": f"{meta.get('name')} (personal)",
                "category": CATEGORY_WATCHLIST,
                "kind": "list",
            })
        try:
            liked_lists = self._client.get_liked_lists_metadata() or []
        except Exception:
            liked_lists = []
            logger.warning("Trakt: could not enumerate liked lists", exc_info=True)
        for meta in liked_lists:
            out.append({
                "key": f"list:{meta.get('user')}/{meta.get('slug')}",
                "label": f"{meta.get('name')} (liked)",
                "category": CATEGORY_WATCHLIST,
                "kind": "list",
            })
        return out

    def _watchlist_items(self, source_lists: list[str] | None) -> list[dict]:
        """Native watchlist by default, or exactly the sources chosen.

        A selection that names only other categories (say `collection`) must not
        silently fall back to the whole watchlist, so it yields nothing here.
        """
        selected = [str(key) for key in (source_lists or []) if str(key).strip()]
        if selected and not any(
            key == "watchlist" or key.startswith("list:") for key in selected
        ):
            return []
        items: list[dict] = []
        seen: set[str] = set()

        def _extend(fetched, destination_key: str = ""):
            for item in fetched or []:
                if destination_key:
                    item = {**item, "_syncmeta_target_list": destination_key}
                key = item_key(item)
                if key in seen:
                    continue
                seen.add(key)
                items.append(item)

        if not selected or "watchlist" in selected:
            # Trakt's own watchlist is the plan-to-watch list.
            _extend(mark_planned(self._client.get_watchlist(), True))
        for key in selected:
            if not key.startswith("list:"):
                continue
            reference = key.split(":", 1)[1]
            if "/" not in reference:
                continue
            user, slug = reference.split("/", 1)
            # A personal or liked list is a list, not an intention to watch.
            _extend(mark_planned(self._client.get_list_items(user, slug), False), key)
        return items

    def fetch(self, category: str, source_lists: list[str] | None = None) -> list[dict]:
        selected_lists = [str(k) for k in (source_lists or []) if str(k).startswith("list:")]
        if selected_lists and category in (CATEGORY_WATCHLIST, CATEGORY_COLLECTION):
            return self._watchlist_items(selected_lists)
        if category == CATEGORY_WATCHLIST:
            return self._watchlist_items(source_lists)
        if category == CATEGORY_HISTORY:
            return list(self._client.get_watched_history() or [])
        if category == CATEGORY_COLLECTION:
            return list(self._client.get_collection() or [])
        if category == CATEGORY_RESUME:
            return list(self._client.get_playback_progress() or [])
        if category == CATEGORY_DROPPED:
            return list(self._client.get_dropped_shows() or [])
        return self._unsupported(category, "read")

    def _automatic_simkl_destinations(self, target_list: str) -> list[tuple[str, str]]:
        prefix = "auto:simkl:"
        if not str(target_list or "").startswith(prefix):
            return []
        statuses = [part for part in str(target_list)[len(prefix):].split(",") if part]
        existing = self._client.get_personal_lists_metadata() or []
        by_name = {str(meta.get("name") or "").strip().casefold(): meta for meta in existing}
        out: list[tuple[str, str]] = []
        for status in statuses:
            label = self._SIMKL_STATUS_LABELS.get(status, status.replace("_", " ").title())
            name = f"SyncMeta · SIMKL {label}"
            meta = by_name.get(name.casefold())
            if meta and meta.get("user") and meta.get("slug"):
                out.append((status, f"list:{meta['user']}/{meta['slug']}"))
        return out

    def fetch_target(self, category: str, target_list: str = "") -> list[dict]:
        automatic = self._automatic_simkl_destinations(target_list)
        if str(target_list or "").startswith("auto:simkl:"):
            # Missing lists correctly read as empty; creation happens only when
            # there is something to write, so dry runs remain side-effect free.
            items: list[dict] = []
            seen: set[tuple[str, str]] = set()
            for status, destination_key in automatic:
                destination = self._parse_list_key(destination_key)
                if not destination:
                    continue
                for raw in self._client.get_list_items(destination[0], destination[1]) or []:
                    identity = (status, item_key(raw))
                    if identity in seen:
                        continue
                    seen.add(identity)
                    items.append({
                        **raw,
                        "_syncmeta_source_status": status,
                        "_syncmeta_target_list": destination_key,
                    })
            return items
        return super().fetch_target(category, target_list)

    def _ensure_automatic_simkl_list(
        self, status: str, visibility: str = VISIBILITY_PRIVATE,
    ) -> tuple[str, str]:
        label = self._SIMKL_STATUS_LABELS.get(status, status.replace("_", " ").title())
        name = f"SyncMeta · SIMKL {label}"
        meta = self._client.get_or_create_personal_list(
            name, f"Maintained by SyncMeta from the SIMKL {label} status.",
            privacy=visibility,
        )
        return str(meta["user"]), str(meta["slug"])

    def target_lists(self) -> list[dict]:
        """The user's own Trakt lists. Liked lists belong to someone else and
        cannot be written to, so they are not offered."""
        return [
            {
                "key": f"list:{meta.get('user')}/{meta.get('slug')}",
                "label": str(meta.get("name") or meta.get("slug") or "Trakt list"),
            }
            for meta in (self._client.get_personal_lists_metadata() or [])
            if meta.get("user") and meta.get("slug")
        ]

    def create_target_list(self, name: str, visibility: str = VISIBILITY_PRIVATE, *, fresh: bool = False) -> dict:
        meta = self._client.get_or_create_personal_list(name, privacy=visibility, **({"fresh": True} if fresh else {}))
        if not meta.get("user") or not meta.get("slug"):
            raise RuntimeError("Trakt did not return a usable list reference")
        return {
            "key": f"list:{meta['user']}/{meta['slug']}",
            "label": str(meta.get("name") or name),
        }

    def search_lists(self, query: str) -> list[dict]:
        return [
            {
                "key": f"list:{meta.get('user')}/{meta.get('slug')}",
                "label": f"{meta.get('name')} (by {meta.get('user')})",
                "category": CATEGORY_WATCHLIST,
                "kind": "list",
            }
            for meta in (self._client.search_lists(query) or [])
            if meta.get("user") and meta.get("slug")
        ]

    @staticmethod
    def _parse_list_key(target_list: str) -> tuple[str, str] | None:
        reference = str(target_list or "").strip()
        if not reference.startswith("list:"):
            return None
        reference = reference.split(":", 1)[1]
        if "/" not in reference:
            return None
        user, slug = reference.split("/", 1)
        return (user, slug) if user and slug else None

    def add(
        self, category: str, items: list[dict], target_list: str = "",
        visibility: str = VISIBILITY_PRIVATE,
    ) -> dict:
        if str(target_list or "").startswith("auto:simkl:"):
            totals = {"added": 0, "not_found": 0, "batches": 0}
            grouped: dict[str, list[dict]] = {}
            for item in items:
                status = str(item.get("_syncmeta_source_status") or "completed")
                grouped.setdefault(status, []).append(item)
            for status, status_items in grouped.items():
                user, slug = self._ensure_automatic_simkl_list(status, visibility)
                result = self._client.add_to_custom_list(user, slug, status_items) or {}
                for key in totals:
                    totals[key] += int(result.get(key) or 0)
            return totals
        destination = self._parse_list_key(target_list)
        if destination:
            return self._client.add_to_custom_list(destination[0], destination[1], items)
        if category == CATEGORY_WATCHLIST:
            return self._client.add_to_watchlist(items)
        if category == CATEGORY_HISTORY:
            return self._client.add_to_history(items)
        if category == CATEGORY_RESUME:
            return _write_resume_points(self._client, items)
        if category == CATEGORY_COLLECTION:
            return self._client.add_to_collection(items)
        if category == CATEGORY_DROPPED:
            return self._client.add_dropped_shows(items)
        return self._unsupported(category, "write")

    def remove(self, category: str, items: list[dict], target_list: str = "") -> dict:
        if str(target_list or "").startswith("auto:simkl:"):
            totals = {"deleted": 0, "not_found": 0, "batches": 0}
            grouped: dict[str, list[dict]] = {}
            for item in items:
                destination_key = str(item.get("_syncmeta_target_list") or "")
                grouped.setdefault(destination_key, []).append(item)
            for destination_key, status_items in grouped.items():
                destination = self._parse_list_key(destination_key)
                if not destination:
                    totals["not_found"] += len(status_items)
                    continue
                result = self._client.remove_from_custom_list(destination[0], destination[1], status_items) or {}
                for key in totals:
                    totals[key] += int(result.get(key) or 0)
            return totals
        destination = self._parse_list_key(target_list)
        if destination:
            return self._client.remove_from_custom_list(destination[0], destination[1], items)
        if category == CATEGORY_WATCHLIST:
            return self._client.remove_from_watchlist(items)
        if category == CATEGORY_HISTORY:
            return self._client.remove_from_history(items)
        if category == CATEGORY_COLLECTION:
            return self._client.remove_from_collection(items)
        if category == CATEGORY_DROPPED:
            return self._client.remove_dropped_shows(items)
        return self._unsupported(category, "remove from")


class SimklAdapter(ProviderAdapter):
    key = "simkl"
    label = "SIMKL"
    # SIMKL accepts plays but reads back /sync/all-items, which is watched
    # *state* — one last-watched date per episode. A second play written here
    # is invisible on the next read, so rewatches are not carried to it.
    records_plays = False
    reads = (CATEGORY_WATCHLIST, CATEGORY_HISTORY, CATEGORY_COLLECTION, CATEGORY_RESUME, CATEGORY_DROPPED)
    writes = (CATEGORY_WATCHLIST, CATEGORY_HISTORY, CATEGORY_COLLECTION, CATEGORY_RESUME)
    supports_list_selection = True
    supports_target_lists = True
    supports_visibility = True
    target_list_categories = (CATEGORY_WATCHLIST, CATEGORY_COLLECTION)

    def __init__(self, client, media_types: list[str] | None = None):
        self._client = client
        # SIMKL is queried per media type; default to everything it supports.
        self._media_types = list(media_types or ["shows", "movies", "anime"])
        # Discovery is metadata for a rendered picker, not sync data.  Keep it
        # only for this adapter lifetime so repeated rendering does not make
        # another index request, while a later adapter can see renamed lists.
        self._custom_lists_cache: list[dict] | None = None
        self.custom_lists_error = ""

    #: SIMKL's own list names, with the neutral category each maps onto.
    _STATUSES = (
        ("watching", "Watching", CATEGORY_COLLECTION),
        ("plantowatch", "Plan to Watch", CATEGORY_WATCHLIST),
        ("completed", "Completed", CATEGORY_COLLECTION),
        ("hold", "On Hold", CATEGORY_COLLECTION),
        ("dropped", "Dropped", CATEGORY_DROPPED),
    )
    _MEDIA_LABELS = {"shows": "Series", "movies": "Movies", "anime": "Anime"}

    def _custom_list_error_message(self, exc: Exception) -> str:
        error = str(getattr(exc, "error", "") or "").lower()
        text = str(exc).lower()
        if error == "oauth2_token_required" or "oauth2_token_required" in text:
            return "SIMKL Custom Lists require reconnecting SIMKL with AUTH V2."
        if error == "premium_only" or "premium_only" in text:
            return "Custom Lists require SIMKL PRO or VIP."
        if error in {"missing_refresh_token", "invalid_token", "expired_token", "user_token_required"} or "token" in text:
            return "SIMKL Custom Lists need a valid SIMKL connection."
        return "SIMKL Custom Lists could not be loaded."

    def list_sources(self) -> list[dict]:
        out = []
        for status, status_label, category in self._STATUSES:
            for media_type in self._media_types:
                out.append({
                    "key": f"status:{status}:{media_type}",
                    "label": f"{status_label} — {self._MEDIA_LABELS.get(media_type, media_type.title())}",
                    "category": category,
                    "kind": "status",
                })
        # Custom Lists require AUTH V2 and PRO/VIP access.  Do not let an
        # unavailable/premium-only index hide SIMKL's established status chips.
        if self._custom_lists_cache is None:
            try:
                self._custom_lists_cache = list(self._client.get_custom_lists() or [])
                self.custom_lists_error = ""
            except Exception as exc:
                logger.warning("SIMKL: could not enumerate custom lists", exc_info=True)
                self._custom_lists_cache = []
                self.custom_lists_error = self._custom_list_error_message(exc)
        custom_lists = self._custom_lists_cache
        seen: set[str] = set()
        for entry in custom_lists:
            if not isinstance(entry, dict):
                continue
            list_id = str(entry.get("id") or "").strip()
            if not list_id or list_id in seen:
                continue
            seen.add(list_id)
            label = str(entry.get("name") or entry.get("slug") or f"List {list_id}").strip()
            out.append({
                "key": f"custom:{list_id}",
                "label": label,
                "category": CATEGORY_WATCHLIST,
                "kind": "list",
                "group": "custom",
                "read_only": not self._custom_list_writable(entry),
                "static": str(entry.get("type") or "regular") != "auto",
                "media_type": entry.get("media_type"),
            })
        return out

    def _custom_list_writable(self, entry: dict) -> bool:
        config = getattr(self._client, "_config", None)
        return bool(config and config.auth_version == "v2" and config.access_token
                    and entry.get("role") == "owner"
                    and str(entry.get("type") or "regular") != "auto")

    def target_lists(self) -> list[dict]:
        self.list_sources()
        return [{"key": f"list:{entry['id']}", "label": str(entry.get("name") or entry['id']),
                 "media_type": entry.get("media_type")}
                for entry in self._custom_lists_cache or []
                if entry.get("id") and self._custom_list_writable(entry)]

    def create_target_list(self, name: str, visibility: str = VISIBILITY_PRIVATE, *, media_type: str = "movies") -> dict:
        created = self._client.create_custom_list(name, media_type, visibility)
        self._custom_lists_cache = None
        return {"key": f"list:{created['id']}", "label": created.get("name") or name,
                "media_type": created.get("media_type") or media_type}

    def fetch_target(self, category: str, target_list: str = "") -> list[dict]:
        if target_list.startswith("list:"):
            return self._client.get_custom_list_items(target_list.split(":", 1)[1])
        return super().fetch_target(category, target_list)

    def _fetch_status(self, status: str) -> list[dict]:
        out: list[dict] = []
        planned = str(status or "").strip().lower() in PLANNED_STATUSES
        for media_type in self._media_types:
            grouped = self._client.get_status(status, [media_type]) or {}
            for item in grouped.get(media_type, []) or []:
                out.append({
                    **item,
                    "_syncmeta_source_status": status,
                    PLANNED_FLAG: planned,
                })
        return out

    def fetch(self, category: str, source_lists: list[str] | None = None) -> list[dict]:
        # Watch history is a fixed account-level source on SIMKL. Status chips
        # scope list/collection reads only; older pairs commonly contain those
        # chips alongside the History category, and treating them as a history
        # filter made the adapter return an empty list without ever calling the
        # history endpoint.
        if category == CATEGORY_HISTORY:
            return list(self._client.get_watched_history() or [])
        if category == CATEGORY_RESUME:
            return list(self._client.get_playback_progress() or [])

        selected_statuses = self._selected_statuses(category, source_lists)
        selected_custom = self._selected_custom_list_ids(category, [
            ("custom:" + str(key).split(":", 1)[1]) if str(key).startswith("list:") else key
            for key in (source_lists or [])
        ])
        if selected_statuses or selected_custom:
            items: list[dict] = []
            seen: set[str] = set()

            def add(item: dict) -> None:
                key = item_key(item)
                if key in seen:
                    return
                seen.add(key)
                items.append(item)

            for status, media_type in selected_statuses:
                planned = str(status or "").strip().lower() in PLANNED_STATUSES
                for item in self._client.get_status(status, [media_type]).get(media_type, []) or []:
                    item = {
                        **item,
                        "_syncmeta_source_status": status,
                        PLANNED_FLAG: planned,
                    }
                    add(item)
            for list_id in selected_custom:
                for item in self._client.get_custom_list_items(list_id) or []:
                    add({**item, PLANNED_FLAG: False, SIMKL_CUSTOM_LIST_FLAG: True})
            return items

        if source_lists:
            # A non-empty selection belonging only to another category means
            # this category was intentionally not selected; never fall back to
            # the full default status in that case.
            return []

        if category == CATEGORY_WATCHLIST:
            return self._fetch_status("plantowatch")
        if category == CATEGORY_COLLECTION:
            return self._fetch_status("completed")
        if category == CATEGORY_DROPPED:
            return self._fetch_status("dropped")
        return self._unsupported(category, "read")

    def _selected_statuses(self, category: str, source_lists: list[str] | None) -> list[tuple[str, str]]:
        """Parse `status:<name>:<media_type>` keys belonging to this category."""
        by_status = {status: cat for status, _label, cat in self._STATUSES}
        out: list[tuple[str, str]] = []
        for key in source_lists or []:
            parts = str(key).split(":")
            if len(parts) != 3 or parts[0] != "status":
                continue
            status, media_type = parts[1], parts[2]
            if by_status.get(status) != category:
                continue
            out.append((status, media_type))
        return out

    @staticmethod
    def _selected_custom_list_ids(category: str, source_lists: list[str] | None) -> list[str]:
        """Return selected SIMKL Custom List IDs only for their watchlist source."""
        if category != CATEGORY_WATCHLIST:
            return []
        out: list[str] = []
        seen: set[str] = set()
        for key in source_lists or []:
            text = str(key or "")
            if not text.startswith("custom:"):
                continue
            list_id = text.removeprefix("custom:").strip()
            if not list_id or list_id in seen:
                continue
            seen.add(list_id)
            out.append(list_id)
        return out

    def add(
        self, category: str, items: list[dict], target_list: str = "",
        visibility: str = VISIBILITY_PRIVATE,
    ) -> dict:
        if target_list.startswith("list:"):
            return self._client.change_custom_list_items(target_list.split(":", 1)[1], items, "add")
        if category == CATEGORY_HISTORY:
            return self._client.add_to_history(items)
        if category == CATEGORY_RESUME:
            return _write_resume_points(self._client, items)
        if category in (CATEGORY_WATCHLIST, CATEGORY_COLLECTION):
            return self._client.add_to_list(items, category)
        return self._unsupported(category, "write")

    def remove(self, category: str, items: list[dict], target_list: str = "") -> dict:
        if target_list.startswith("list:"):
            return self._client.change_custom_list_items(target_list.split(":", 1)[1], items, "remove")
        if category == CATEGORY_HISTORY:
            return self._client.remove_from_history(items)
        if category in (CATEGORY_WATCHLIST, CATEGORY_COLLECTION):
            return self._client.remove_from_list(items, category)
        return self._unsupported(category, "remove from")


class AniListAdapter(ProviderAdapter):
    key = "anilist"
    label = "AniList"
    # History is readable but never writable, and the asymmetry is the point.
    #
    # Reading: AniList records no plays, so `get_watched_history()` derives
    # episodes from each entry's progress count and stamps them with the
    # entry's own date (see its docstring). Those rows are an approximation and
    # are labelled `anilist_derived`, so a pair carrying them to another service
    # is exporting a derived watch date, not an observed one. That is a trade
    # the user opts into by building the pair; prefer Trakt or SIMKL as the
    # history source for anything they track.
    #
    # Writing: a history row arriving here is TMDB-keyed season/episode, while
    # AniList stores one absolute progress number per cour, and `save_entry`
    # sets that number absolutely — a wrong answer rewrites the user's real
    # progress rather than adding a stray row. `anilist_progress` inverts the
    # Fribb/offset mapping by running the forward mapper over the user's own
    # entries, so the inverse cannot disagree with it, and refuses to write
    # anything it cannot justify: no entry the user does not already have, no
    # ambiguous coordinate, nothing past a contiguous run from episode 1, and
    # never a count lower than AniList already holds. Read that module before
    # loosening any of it.
    reads = (CATEGORY_WATCHLIST, CATEGORY_COLLECTION, CATEGORY_HISTORY, CATEGORY_DROPPED)
    writes = (CATEGORY_WATCHLIST, CATEGORY_COLLECTION, CATEGORY_HISTORY)
    supports_list_selection = True
    supports_target_lists = False

    _STATUS_FOR_CATEGORY = {
        CATEGORY_WATCHLIST: "PLANNING",
        CATEGORY_COLLECTION: "COMPLETED",
    }

    #: AniList's own list statuses, with the category each maps onto. Only
    #: PLANNING and COMPLETED can be written to; the rest are read-only sources.
    _STATUSES = (
        ("PLANNING", "Planning", CATEGORY_WATCHLIST),
        ("CURRENT", "Watching", CATEGORY_COLLECTION),
        ("COMPLETED", "Completed", CATEGORY_COLLECTION),
        ("PAUSED", "Paused", CATEGORY_COLLECTION),
        ("DROPPED", "Dropped", CATEGORY_DROPPED),
    )

    def list_sources(self) -> list[dict]:
        sources = [
            {
                "key": f"status:{status}",
                "label": label,
                "category": category,
                "kind": "status",
            }
            for status, label, category in self._STATUSES
        ]
        # Account-level, like SIMKL's and Trakt's history sources: it spans
        # every status rather than scoping to one.
        sources.append({
            "key": "history",
            "label": "Watch History (derived from progress)",
            "category": CATEGORY_HISTORY,
            "kind": "status",
        })
        custom_names: set[str] = set()
        for status, _label, _category in self._STATUSES:
            try:
                for item in self._client.get_status(status) or []:
                    custom_names.update(
                        str(name).strip() for name in (item.get("anilist_custom_lists") or [])
                        if str(name).strip()
                    )
            except Exception:
                logger.warning("AniList: could not discover custom lists from %s", status, exc_info=True)
        sources.extend({
            "key": f"custom:{quote(name, safe='')}",
            "label": name,
            "category": CATEGORY_WATCHLIST,
            "kind": "list",
        } for name in sorted(custom_names, key=str.casefold))
        return sources

    def __init__(self, client):
        self._client = client

    def can_write(self) -> bool:
        return bool(self._client.can_write())

    def write_blocked_reason(self) -> str:
        return self._client.write_blocked_reason()

    def fetch(self, category: str, source_lists: list[str] | None = None) -> list[dict]:
        # Watch history is a fixed account-level source, as on SIMKL and Trakt:
        # status chips scope list/collection reads only, and treating them as a
        # history filter would return nothing without ever deriving the rows.
        if category == CATEGORY_HISTORY:
            return list(self._client.get_watched_history() or [])

        selected_custom = {
            unquote(str(key).split(":", 1)[1])
            for key in (source_lists or []) if str(key).startswith("custom:")
        }
        if selected_custom:
            items: list[dict] = []
            seen: set[str] = set()
            for status, _label, _category in self._STATUSES:
                planned = status.strip().lower() in PLANNED_STATUSES
                for item in self._client.get_status(status) or []:
                    if not selected_custom.intersection(item.get("anilist_custom_lists") or []):
                        continue
                    key = item_key(item)
                    if key in seen:
                        continue
                    seen.add(key)
                    items.append({**item, PLANNED_FLAG: planned})
            return items

        by_status = {status: cat for status, _label, cat in self._STATUSES}
        public_selected = [
            (parts[1], parts[2]) for key in (source_lists or [])
            if (parts := str(key).split(":", 2)) and len(parts) == 3
            and parts[0] == "public" and by_status.get(parts[2]) == category
        ]
        if public_selected:
            items: list[dict] = []
            seen: set[str] = set()
            for username, status in public_selected:
                for item in self._client.get_public_status(username, status) or []:
                    key = item_key(item)
                    if key not in seen:
                        seen.add(key)
                        items.append({**item, PLANNED_FLAG: status == "PLANNING"})
            return items
        selected = [
            str(key).split(":", 1)[1]
            for key in (source_lists or [])
            if str(key).startswith("status:")
            and by_status.get(str(key).split(":", 1)[1]) == category
        ]
        if selected:
            items: list[dict] = []
            seen: set[str] = set()
            for status in selected:
                planned = status.strip().lower() in PLANNED_STATUSES
                for item in self._client.get_status(status) or []:
                    key = item_key(item)
                    if key in seen:
                        continue
                    seen.add(key)
                    items.append({**item, PLANNED_FLAG: planned})
            return items

        status = self._STATUS_FOR_CATEGORY.get(category)
        if not status:
            return self._unsupported(category, "read")
        return mark_planned(
            self._client.get_status(status) or [],
            status.strip().lower() in PLANNED_STATUSES,
        )

    def add(
        self, category: str, items: list[dict], target_list: str = "",
        visibility: str = VISIBILITY_PRIVATE,
    ) -> dict:
        if category == CATEGORY_HISTORY:
            return self._client.apply_history_progress(items)
        if category not in self._STATUS_FOR_CATEGORY:
            return self._unsupported(category, "write")
        return self._client.add_to_list(items, category)

    def remove(self, category: str, items: list[dict], target_list: str = "") -> dict:
        if category == CATEGORY_HISTORY:
            # Removing history would mean lowering a progress count, which is
            # the one edit that destroys data the user cannot get back. A
            # mirror/managed pair therefore reports this rather than acting.
            return self._unsupported(category, "remove from")
        if category not in self._STATUS_FOR_CATEGORY:
            return self._unsupported(category, "remove from")
        return self._client.remove_from_list(items, category)


class PmdbAdapter(ProviderAdapter):
    key = "pmdb"
    label = "PublicMetaDB"
    # /api/external/watched keeps one row per play unless `dedupe` is asked
    # for, and the history write deliberately does not ask for it.
    records_plays = True
    reads = (CATEGORY_WATCHLIST, CATEGORY_HISTORY, CATEGORY_COLLECTION, CATEGORY_RESUME, CATEGORY_DROPPED)
    # PMDB has no native collection write; named lists remain available only
    # through an explicitly selected `list:` destination.
    writes = (CATEGORY_WATCHLIST, CATEGORY_HISTORY, CATEGORY_RESUME, CATEGORY_DROPPED)
    supports_list_selection = True
    supports_target_lists = True
    supports_visibility = True
    target_list_categories = (CATEGORY_WATCHLIST, CATEGORY_COLLECTION, CATEGORY_DROPPED)

    _COLLECTION_LIST_NAME = "SyncMeta · Collection"
    _PICKS_LIST_TYPE = "picks"
    #: Typed singletons offered by their own key, so the generic list loop must
    #: not offer them a second time under their current name.
    _NATIVE_LIST_TYPES = ("watchlist", "picks")

    def __init__(self, client, recover_missing_target=None):
        self._client = client
        self._missing_target_lists: set[str] = set()
        self._recovered_target_lists: dict[str, str] = {}
        self._recover_missing_target = recover_missing_target

    def can_write(self) -> bool:
        return bool(getattr(self._client, "_config", None) and self._client._config.api_key)

    def write_blocked_reason(self) -> str:
        if self.can_write():
            return ""
        return "PublicMetaDB needs an API key before it can be written to."

    def _watchlist_id(self, visibility: str = VISIBILITY_PRIVATE) -> str | None:
        existing = self._client.find_list_by_type("watchlist")
        if isinstance(existing, dict) and existing.get("id"):
            return str(existing["id"])
        created = self._client.get_or_create_list(
            "Watchlist", "SyncMeta cross-service watchlist",
            visibility == VISIBILITY_PUBLIC, "watchlist",
        )
        if isinstance(created, dict) and created.get("id"):
            return str(created["id"])
        return None

    def _picks_id(
        self, *, create: bool = False, visibility: str = VISIBILITY_PRIVATE,
    ) -> str | None:
        """Return PMDB's native Picks list, creating it only for a write.

        Picks is a typed singleton like the watchlist, so it is found by type —
        the user may have renamed it, and matching on our label would create a
        second Picks beside theirs. Reads must not create: a pair that only
        *reads* picks should report an empty source, not conjure a list on an
        account that never had one.
        """
        existing = self._client.find_list_by_type(self._PICKS_LIST_TYPE)
        if isinstance(existing, dict) and existing.get("id"):
            return str(existing["id"])
        if not create:
            return None
        created = self._client.get_or_create_list(
            "Picks", "Picks managed by SyncMeta",
            visibility == VISIBILITY_PUBLIC, self._PICKS_LIST_TYPE,
        )
        if isinstance(created, dict) and created.get("id"):
            return str(created["id"])
        return None

    def _collection_id(
        self, *, create: bool = False, visibility: str = VISIBILITY_PRIVATE,
    ) -> str | None:
        """Return the managed default collection list without creating on reads."""
        existing = self._client.find_list_by_name(self._COLLECTION_LIST_NAME)
        if isinstance(existing, dict) and existing.get("id"):
            return str(existing["id"])
        if not create:
            return None
        created = self._client.get_or_create_list(
            self._COLLECTION_LIST_NAME,
            "Completed and collection items managed by SyncMeta pairs",
            visibility == VISIBILITY_PUBLIC,
            "custom",
        )
        if isinstance(created, dict) and created.get("id"):
            return str(created["id"])
        return None

    @staticmethod
    def _normalize_pmdb_entry(entry: dict) -> dict | None:
        tmdb_id = entry.get("tmdb_id") or (entry.get("media") or {}).get("tmdb_id")
        if not tmdb_id:
            return None
        media_type = str(entry.get("media_type") or (entry.get("media") or {}).get("media_type") or "").lower()
        return {
            "title": entry.get("title") or (entry.get("media") or {}).get("title") or "Unknown",
            "year": entry.get("year") or (entry.get("media") or {}).get("year"),
            "media_type": media_type or "movie",
            "tmdb_id": str(tmdb_id),
            "ids": {"tmdb": str(tmdb_id)},
            "pmdb_item_id": entry.get("id"),
        }

    def list_sources(self) -> list[dict]:
        """PublicMetaDB's own lists, so a pair can read one custom list."""
        out = [{
            "key": "watchlist",
            "label": "Watchlist",
            "category": CATEGORY_WATCHLIST,
            "kind": "status",
        }, {
            "key": "picks",
            "label": "Picks",
            "category": CATEGORY_WATCHLIST,
            "kind": "status",
        }, {
            "key": "collection",
            "label": "SyncMeta Collection",
            "category": CATEGORY_COLLECTION,
            "kind": "status",
        }, {
            "key": "dropped",
            "label": "Dropped Shows",
            "category": CATEGORY_DROPPED,
            "kind": "status",
        }]
        for entry in self._client.get_lists() or []:
            list_id = entry.get("id")
            if not list_id:
                continue
            if str(entry.get("type") or entry.get("list_type") or "").strip().lower() in self._NATIVE_LIST_TYPES:
                continue  # already offered above by type
            if str(entry.get("name") or "").strip() == self._COLLECTION_LIST_NAME:
                continue  # offered above as the default collection
            out.append({
                "key": f"list:{list_id}",
                "label": str(entry.get("name") or f"List {list_id}"),
                "category": CATEGORY_WATCHLIST,
                "kind": "list",
            })
        return out

    def _pmdb_watchlist_items(self, source_lists: list[str] | None) -> list[dict]:
        selected = [str(key) for key in (source_lists or []) if str(key).strip()]
        # (list id, whether that list means plan-to-watch). Only the native
        # watchlist does: Picks is a curated shelf and a custom list is a list.
        list_ids: list[tuple[str, bool]] = []
        if not selected or "watchlist" in selected:
            native = self._watchlist_id()
            if native:
                list_ids.append((native, True))
        # Picks is only read when it was actually asked for. Folding it into the
        # default would make every plain watchlist pair quietly sync a second
        # list the user never selected.
        if "picks" in selected:
            picks = self._picks_id()
            if picks:
                list_ids.append((picks, False))
        for key in selected:
            if key.startswith("list:"):
                list_ids.append((key.split(":", 1)[1], False))

        items: list[dict] = []
        seen: set[str] = set()
        for list_id, planned in list_ids:
            for raw in self._client.get_list_items(list_id) or []:
                normalized = self._normalize_pmdb_entry(raw)
                if not normalized:
                    continue
                key = item_key(normalized)
                if key in seen:
                    continue
                seen.add(key)
                items.append({**normalized, PLANNED_FLAG: planned})
        return items

    def _pmdb_collection_items(self, source_lists: list[str] | None) -> list[dict]:
        selected = [str(key) for key in (source_lists or []) if str(key).strip()]
        list_ids: list[str] = []
        if not selected or "collection" in selected:
            default_id = self._collection_id(create=False)
            if default_id:
                list_ids.append(default_id)
        for key in selected:
            if key.startswith("list:"):
                list_ids.append(key.split(":", 1)[1])

        items: list[dict] = []
        seen: set[str] = set()
        for list_id in list_ids:
            for raw in self._client.get_list_items(list_id) or []:
                normalized = self._normalize_pmdb_entry(raw)
                if not normalized:
                    continue
                key = item_key(normalized)
                if key in seen:
                    continue
                seen.add(key)
                items.append(normalized)
        return items

    def fetch(self, category: str, source_lists: list[str] | None = None) -> list[dict]:
        if category == CATEGORY_WATCHLIST:
            return self._pmdb_watchlist_items(source_lists)
        if category == CATEGORY_HISTORY:
            raw = self._client.get_watched_history() or []
            out: list[dict] = []
            for entry in raw:
                normalized = self._normalize_pmdb_entry(entry)
                if not normalized:
                    continue
                for field in ("season", "episode", "watched_at"):
                    if entry.get(field) is not None:
                        normalized[field] = entry[field]
                out.append(normalized)
            return out
        if category == CATEGORY_COLLECTION:
            return self._pmdb_collection_items(source_lists)
        if category == CATEGORY_RESUME:
            out = []
            for entry in self._client.get_resume_points() or []:
                normalized = self._normalize_pmdb_entry(entry)
                if not normalized:
                    continue
                for field in ("season", "episode", "position_ms", "runtime_ms", "progress"):
                    if entry.get(field) is not None:
                        normalized[field] = entry[field]
                normalized["resume_id"] = entry.get("id") or entry.get("resume_id")
                out.append(normalized)
            return out
        if category == CATEGORY_DROPPED:
            out = []
            for entry in self._client.get_dropped_shows() or []:
                normalized = self._normalize_pmdb_entry(entry)
                if normalized:
                    # This endpoint represents TV shows even if older server
                    # rows omit their media type.
                    normalized["media_type"] = "tv"
                    out.append(normalized)
            return out
        return self._unsupported(category, "read")

    def fetch_target(self, category: str, target_list: str = "") -> list[dict]:
        """Read a named PMDB target without mistaking a deleted list for empty."""
        destination = str(target_list or "").strip()
        if not destination.startswith("list:"):
            return super().fetch_target(category, destination)
        list_id = destination.split(":", 1)[1].strip()
        list_id = self._recovered_target_lists.get(list_id, list_id)
        if not list_id:
            raise RuntimeError("PublicMetaDB destination list no longer exists. Select another destination list.")
        if list_id in self._missing_target_lists:
            raise RuntimeError("PublicMetaDB destination list no longer exists. Select another destination list.")
        try:
            raw_items = self._client.get_list_items(list_id) or []
        except requests.HTTPError as exc:
            response = getattr(exc, "response", None)
            if getattr(response, "status_code", None) != 404:
                raise
            # A 404 may be a stale API edge, so refresh the index exactly once
            # before declaring the saved reference dead.
            try:
                lists = self._client.get_lists(force_refresh=True) or []
            except TypeError:  # Compatibility with older client adapters.
                lists = self._client.get_lists() or []
            exists = any(str(entry.get("id") or "").strip() == list_id for entry in lists if isinstance(entry, dict))
            if exists:
                raise
            if self._recover_missing_target:
                replacement = str(self._recover_missing_target(list_id) or "").strip()
                if replacement and replacement != list_id:
                    self._recovered_target_lists[list_id] = replacement
                    return self.fetch_target(category, f"list:{replacement}")
            self._missing_target_lists.add(list_id)
            raise RuntimeError(
                "PublicMetaDB destination list no longer exists. Select another destination list."
            ) from exc
        items: list[dict] = []
        seen: set[str] = set()
        for raw in raw_items:
            normalized = self._normalize_pmdb_entry(raw)
            if not normalized:
                continue
            key = item_key(normalized)
            if key not in seen:
                seen.add(key)
                items.append(normalized)
        return items

    def target_lists(self) -> list[dict]:
        out = [{"key": "watchlist", "label": "Watchlist"}, {"key": "picks", "label": "Picks"}]
        for entry in self._client.get_lists() or []:
            list_id = entry.get("id")
            if not list_id:
                continue
            if str(entry.get("type") or entry.get("list_type") or "").strip().lower() in self._NATIVE_LIST_TYPES:
                continue
            out.append({"key": f"list:{list_id}", "label": str(entry.get("name") or f"List {list_id}")})
        return out

    def create_target_list(self, name: str, visibility: str = VISIBILITY_PRIVATE) -> dict:
        title = str(name).strip()
        # Reconnect an earlier SyncMeta destination instead of trying to create
        # another list with the same name after a failed route save.
        for entry in self._client.get_lists() or []:
            if (str(entry.get("name") or "").strip() == title
                and str(entry.get("description") or "").strip() == "List Sync destination"
                and str(entry.get("type") or "").lower() == "custom"
                and bool(entry.get("is_public")) == (visibility == VISIBILITY_PUBLIC)
                and entry.get("id")):
                return {"key": f"list:{entry['id']}", "label": title}
        created = self._client.create_list(
            title, "List Sync destination",
            is_public=visibility == VISIBILITY_PUBLIC, list_type="custom",
        )
        list_id = created.get("id") if isinstance(created, dict) else None
        if not list_id:
            raise RuntimeError("PublicMetaDB did not return the created list id")
        return {"key": f"list:{list_id}", "label": str(created.get("name") or name)}

    def accepts(self, category: str, item: dict, target_list: str = "") -> bool:
        """PublicMetaDB's native watchlist is a plan-to-watch list.

        A named destination is exempt — there the user chose the list — but the
        native watchlist takes only what a source actually declared as planned.
        Unknown planning state is refused so a broad catalog or a new adapter
        cannot silently turn into a plan-to-watch source.
        """
        destination = str(target_list or "").strip()
        if category != CATEGORY_WATCHLIST:
            return True
        if destination.startswith("list:") or destination == "picks":
            return True
        return is_planned(item) is True

    def add(
        self, category: str, items: list[dict], target_list: str = "",
        visibility: str = VISIBILITY_PRIVATE,
    ) -> dict:
        totals = {"added": 0, "not_found": 0, "batches": 1 if items else 0}
        destination = str(target_list or "").strip()
        if destination.startswith("list:"):
            old_id = destination.split(":", 1)[1]
            destination = f"list:{self._recovered_target_lists.get(old_id, old_id)}"
        if destination.startswith("list:") or destination == "picks":
            if destination == "picks":
                list_id = self._picks_id(create=True, visibility=visibility)
                if not list_id:
                    totals["not_found"] = len(items)
                    return totals
            else:
                list_id = destination.split(":", 1)[1]
            payload = []
            for item in items:
                tmdb_id = str(item.get("tmdb_id") or "").strip()
                if not tmdb_id.isdigit():
                    totals["not_found"] += 1
                    continue
                payload.append({"tmdb_id": int(tmdb_id), "media_type": item.get("media_type") or "movie"})
            if payload:
                results = self._client.add_items_to_list_batch(list_id, payload)
                if isinstance(results, list):
                    added = sum(1 for result in results if isinstance(result, dict) and result.get("success"))
                    totals["added"] += added
                    totals["not_found"] += max(0, len(payload) - added)
                    if added != len(payload):
                        raise RuntimeError(f"PublicMetaDB added {added} of {len(payload)} items to the selected list")
                else:  # Compatibility with older API client stubs.
                    totals["added"] += len(payload)
            return totals
        if category == CATEGORY_WATCHLIST:
            # The native watchlist is a plan-to-watch list, so only plan-to-watch
            # sources may write to it. Custom lists belong in named destinations.
            # Several things map onto this category
            # without meaning it — a curated MDBList list, a Trakt personal list,
            # Picks — and letting them through is what filled a watchlist with
            # thousands of titles nobody planned to watch. An item whose source
            # never declared either way is not safe to interpret as planned.
            # A named destination list is exempt; there the user chose the list.
            original_items = items
            items = [
                item for item in original_items
                if is_planned(item) is True
            ]
            not_planned = len(original_items) - len(items)
            if not_planned:
                logger.info(
                    "PublicMetaDB watchlist: skipped %d item(s) that are not "
                    "plan-to-watch; the native watchlist only takes planned items",
                    not_planned,
                )
                totals["not_found"] += not_planned
            list_id = self._watchlist_id(visibility) if items else None
            if items and not list_id:
                totals["not_found"] += len(items)
                return totals
            payload = []
            for item in items:
                tmdb_id = str(item.get("tmdb_id") or "").strip()
                if not tmdb_id.isdigit():
                    totals["not_found"] += 1
                    continue
                payload.append({"tmdb_id": int(tmdb_id), "media_type": item.get("media_type") or "movie"})
            if payload:
                results = self._client.add_items_to_list_batch(list_id, payload)
                if isinstance(results, list):
                    added = sum(1 for result in results if isinstance(result, dict) and result.get("success"))
                    totals["added"] += added
                    totals["not_found"] += max(0, len(payload) - added)
                    if added != len(payload):
                        raise RuntimeError(f"PublicMetaDB added {added} of {len(payload)} items to its watchlist")
                else:  # Compatibility with older API client stubs.
                    totals["added"] += len(payload)
            return totals
        if category == CATEGORY_HISTORY:
            # A show row with no episode would be stored as a series-level play
            # and read back as the whole show being watched.
            writable, dropped = episode_scoped_history(items)
            totals["not_found"] += dropped
            for item in writable:
                tmdb_id = str(item.get("tmdb_id") or "").strip()
                if not tmdb_id.isdigit():
                    totals["not_found"] += 1
                    continue
                self._client.mark_watched(
                    int(tmdb_id),
                    item.get("media_type") or "movie",
                    season=item.get("season"),
                    episode=item.get("episode"),
                    watched_at=item.get("watched_at"),
                )
                totals["added"] += 1
            return totals
        if category == CATEGORY_COLLECTION:
            # PMDB has no native collection endpoint. Do not silently create a
            # SyncMeta-named custom list when a route selects Completed / Collection;
            # a custom destination is supported only when the user chose it.
            totals["not_found"] = len(items)
            return totals
        if category == CATEGORY_RESUME:
            payload = []
            for item in items:
                tmdb_id = str(item.get("tmdb_id") or "").strip()
                if not tmdb_id.isdigit():
                    totals["not_found"] += 1
                    continue
                row = {
                    "tmdb_id": int(tmdb_id),
                    "media_type": item.get("media_type") or "movie",
                    "position_ms": int(item.get("position_ms") or 0),
                    "runtime_ms": int(item.get("runtime_ms") or 0),
                }
                if item.get("season") is not None:
                    row["season"] = int(item["season"])
                if item.get("episode") is not None:
                    row["episode"] = int(item["episode"])
                payload.append(row)
            if payload:
                self._client.save_resume_points_batch(payload)
                totals["added"] += len(payload)
            return totals
        if category == CATEGORY_DROPPED:
            for item in items:
                tmdb_id = str(item.get("tmdb_id") or "").strip()
                media_type = str(item.get("media_type") or "tv").strip().lower()
                if not tmdb_id.isdigit() or media_type != "tv":
                    totals["not_found"] += 1
                    continue
                self._client.drop_show(int(tmdb_id))
                totals["added"] += 1
            return totals
        return self._unsupported(category, "write")

    def remove(self, category: str, items: list[dict], target_list: str = "") -> dict:
        totals = {"deleted": 0, "not_found": 0, "batches": 1 if items else 0}
        destination = str(target_list or "").strip()
        if destination.startswith("list:"):
            old_id = destination.split(":", 1)[1]
            destination = f"list:{self._recovered_target_lists.get(old_id, old_id)}"
        if destination.startswith("list:") or destination == "picks":
            # Never create on a remove: nothing can be deleted from a list that
            # does not exist, and conjuring one to empty it is pure noise.
            list_id = self._picks_id() if destination == "picks" else destination.split(":", 1)[1]
            if not list_id:
                totals["not_found"] = len(items)
                return totals
            for item in items:
                pmdb_item_id = item.get("pmdb_item_id")
                if not pmdb_item_id:
                    totals["not_found"] += 1
                    continue
                self._client.remove_item_from_list(list_id, str(pmdb_item_id))
                totals["deleted"] += 1
            return totals
        if category == CATEGORY_WATCHLIST:
            list_id = self._watchlist_id()
            if not list_id:
                totals["not_found"] = len(items)
                return totals
            for item in items:
                pmdb_item_id = item.get("pmdb_item_id")
                if not pmdb_item_id:
                    totals["not_found"] += 1
                    continue
                self._client.remove_item_from_list(list_id, str(pmdb_item_id))
                totals["deleted"] += 1
            return totals
        if category == CATEGORY_COLLECTION:
            # The implicit SyncMeta Collection destination is retired. Removing
            # from a custom list is allowed only through the explicit list: branch.
            totals["not_found"] = len(items)
            return totals
        if category == CATEGORY_HISTORY:
            # PublicMetaDB does support this — DELETE /api/external/watched
            # removes every play matching a filter — so refusing it here made a
            # pair that validated fine fail halfway through its first run.
            #
            # The unit removed is the *episode*, not one play, which is what
            # every other provider does: Trakt's /sync/history/remove takes a
            # seasons/episodes tree and clears each episode's plays outright.
            # Deleting a single record would also leave the episode's rewatches
            # behind, so the next run would find it still present and try again.
            #
            # A row that names a show but no episode is dropped rather than
            # sent: without season/episode the same call wipes the show's entire
            # watch history, which is the deleting counterpart of the bug that
            # marked whole shows watched.
            writable, dropped = episode_scoped_history(items, "delete")
            totals["not_found"] += dropped
            for item in writable:
                tmdb_id = str(item.get("tmdb_id") or "").strip()
                if not tmdb_id.isdigit():
                    totals["not_found"] += 1
                    continue
                media_type = str(item.get("media_type") or "movie").strip().lower()
                is_movie = media_type == "movie"
                if self._client.bulk_delete_watched(
                    int(tmdb_id),
                    "movie" if is_movie else "tv",
                    season=None if is_movie else item.get("season"),
                    episode=None if is_movie else item.get("episode"),
                ):
                    totals["deleted"] += 1
                else:
                    totals["not_found"] += 1
            return totals
        if category == CATEGORY_RESUME:
            for item in items:
                resume_id = item.get("resume_id") or item.get("id")
                if not resume_id:
                    totals["not_found"] += 1
                    continue
                if self._client.delete_resume_point(str(resume_id)):
                    totals["deleted"] += 1
            return totals
        if category == CATEGORY_DROPPED:
            for item in items:
                tmdb_id = str(item.get("tmdb_id") or "").strip()
                media_type = str(item.get("media_type") or "tv").strip().lower()
                if not tmdb_id.isdigit() or media_type != "tv":
                    totals["not_found"] += 1
                    continue
                if self._client.undrop_show(int(tmdb_id)):
                    totals["deleted"] += 1
                else:
                    totals["not_found"] += 1
            return totals
        return self._unsupported(category, "remove from")


class MdbListAdapter(ProviderAdapter):
    """Read/write adapter over MDBList's own sync surface and the user's lists.

    Two different things live behind this one provider:

    * MDBList's account-level APIs — ``/watchlist/items``, ``/sync/collection``
      and ``/sync/watched`` — which are Trakt-shaped and both readable and
      writable.
    * The user's curated static lists, read through ``/lists/{id}/items`` and
      written through ``/lists/{id}/items/{add|remove}``. A curated list has no
      watched/unwatched semantics, so the same items answer both the watchlist
      and collection categories, letting a user push a curation into either.

    Writing needs either an OAuth access token or an API key; a profile with
    neither can still be constructed but reports why it cannot be a target.
    """

    key = "mdblist"
    label = "MDBList"
    # GET /sync/watched?plays=all exposes stable per-play identifiers.
    records_plays = True
    # MDBList's sync API has watchlist, collection, and watched-history
    # endpoints. It has no dropped-status endpoint; advertising one lets routes
    # be saved that can only fail at runtime.
    reads = (CATEGORY_WATCHLIST, CATEGORY_COLLECTION, CATEGORY_HISTORY, CATEGORY_RESUME)
    writes = (CATEGORY_WATCHLIST, CATEGORY_COLLECTION, CATEGORY_HISTORY, CATEGORY_RESUME)
    supports_list_selection = True
    supports_list_search = True
    supports_target_lists = True
    # A named MDBList list is a curation; watch history has no such destination,
    # the same split Trakt makes.
    target_list_categories = (CATEGORY_WATCHLIST, CATEGORY_COLLECTION)

    #: Sync sources that are not one of the user's static lists.
    _NATIVE_SOURCES = (
        ("watchlist", "Watchlist", CATEGORY_WATCHLIST),
        ("collection", "Collection", CATEGORY_COLLECTION),
        ("history", "Watch History", CATEGORY_HISTORY),
    )

    def __init__(self, client, selected_lists: list[dict] | None = None):
        self._client = client
        self._selected_lists = list(selected_lists or [])
        self._cache: list[dict] | None = None
        self._cache_key: str = ""

    def can_write(self) -> bool:
        return bool(self._client.has_write_auth())

    def write_blocked_reason(self) -> str:
        return (
            "MDBList needs an API key or an OAuth connection before it can be "
            "written to. Add one in Connections to use it as a sync target."
        )

    def list_sources(self) -> list[dict]:
        """Native feeds plus every list owned by the authenticated account."""
        sources = [
            {"key": key, "label": label, "category": category, "kind": "status"}
            for key, label, category in self._NATIVE_SOURCES
        ]
        try:
            user_lists = list(self._client.get_user_lists() or [])
        except Exception:
            user_lists = []
            logger.warning("MDBList: could not enumerate account lists", exc_info=True)
        by_id = {
            str(entry.get("id")): entry
            for entry in [*user_lists, *self._selected_lists]
            if entry.get("id")
        }
        sources.extend(
            {
                "key": f"list:{entry.get('id')}",
                "label": str(entry.get("name") or f"List {entry.get('id')}"),
                "category": CATEGORY_WATCHLIST,
                "kind": "list",
                "static": str(entry.get("type") or "").lower() not in {"auto", "dynamic", "external"},
                "media_type": {"movie": "movies", "show": "tv"}.get(entry.get("mediatype"), entry.get("mediatype")),
            }
            for entry in by_id.values()
            if entry.get("id")
        )
        return sources

    def target_lists(self) -> list[dict]:
        """The user's own static lists — the only ones this app can write to."""
        try:
            user_lists = self._client.get_user_lists() or []
        except Exception:
            user_lists = []
            logger.warning("MDBList: could not enumerate writable account lists", exc_info=True)
        by_id = {
            str(entry.get("id")): entry
            for entry in user_lists
            if entry.get("id")
        }
        return [
            {
                "key": f"list:{entry.get('id')}",
                "label": str(entry.get("name") or f"List {entry.get('id')}"),
            }
            for entry in by_id.values()
            if entry.get("id") and str(entry.get("type") or "").lower() not in {"auto", "dynamic", "external"}
        ]

    def create_target_list(self, name: str, visibility: str = VISIBILITY_PRIVATE) -> dict:
        created = self._client.create_list(str(name).strip(), private=visibility != VISIBILITY_PUBLIC)
        list_id = created.get("id") if isinstance(created, dict) else None
        if not list_id:
            raise RuntimeError("MDBList did not return the created list id")
        return {"key": f"list:{list_id}", "label": str(created.get("name") or name)}

    def search_lists(self, query: str) -> list[dict]:
        return [
            {
                "key": f"list:{entry.get('id')}",
                "label": f"{entry.get('name')} (by {entry.get('user_name') or 'unknown'})",
                "category": CATEGORY_WATCHLIST,
                "kind": "list",
            }
            for entry in (self._client.search_public_lists(query) or [])
            if entry.get("id")
        ]

    def _selected_items(self, source_lists: list[str] | None = None) -> list[dict]:
        chosen = {
            str(key).split(":", 1)[1]
            for key in (source_lists or [])
            if str(key).startswith("list:")
        }
        cache_key = ",".join(sorted(chosen))
        if self._cache is not None and self._cache_key == cache_key:
            return self._cache
        self._selected_read_complete = True
        items: list[dict] = []
        seen: set[str] = set()
        selected_ids = {
            str(entry.get("id")) for entry in self._selected_lists if entry.get("id")
        }
        list_ids = chosen or selected_ids
        for list_id in sorted(list_ids):
            try:
                fetched = self._client.get_list_items(int(list_id)) or []
            except Exception:
                logger.warning(
                    "MDBList: could not read list %s", list_id, exc_info=True,
                )
                self._selected_read_complete = False
                continue
            if not getattr(self._client, "last_read_complete", True):
                self._selected_read_complete = False
            for item in fetched:
                key = item_key(item)
                if key in seen:
                    continue
                seen.add(key)
                items.append(item)
        self._cache = items
        self._cache_key = cache_key
        return items

    @staticmethod
    def _list_id(target_list: str):
        reference = str(target_list or "").strip()
        if not reference.startswith("list:"):
            return None
        return reference.split(":", 1)[1] or None

    def _wants_native(self, category: str, source_lists: list[str] | None) -> bool:
        """Whether this read should come from the account-level sync API.

        A selection naming only static lists must never fall back to the whole
        account, and vice versa — that would silently sync far more than asked.
        With nothing selected the account-level category is the sensible default.
        """
        selected = [str(key) for key in (source_lists or []) if str(key).strip()]
        if category == CATEGORY_HISTORY:
            # Like SIMKL, Trakt and PMDB, MDBList history is one fixed account
            # feed. Curated-list selections cannot scope it and must not turn a
            # checked History category into a silent no-op.
            return True
        if not selected:
            return True
        return category in selected

    def fetch(self, category: str, source_lists: list[str] | None = None) -> list[dict]:
        if category not in self.reads:
            return self._unsupported(category, "read")

        if category == CATEGORY_RESUME:
            return self._client.get_playback_progress()

        selected = [str(key) for key in (source_lists or []) if str(key).strip()]
        picked_lists = [key for key in selected if key.startswith("list:")]

        items: list[dict] = []
        seen: set[str] = set()

        if self._wants_native(category, source_lists):
            # MDBList's own /watchlist is a plan-to-watch list; /sync/collection
            # and /sync/watched are not.
            native_planned = category == CATEGORY_WATCHLIST
            for row in self._client.get_sync_items(category) or []:
                key = item_key(row)
                if category == CATEGORY_HISTORY or key not in seen:
                    seen.add(key)
                    items.append({**row, PLANNED_FLAG: native_planned})

        # History is account-level only: a curated list carries no watch dates,
        # so folding one in would invent history that never happened.
        if category != CATEGORY_HISTORY and picked_lists:
            # A curated list is a list. It answers both watchlist and collection
            # because it has no watched/unwatched semantics — which is exactly
            # why it cannot mean "plan to watch" either.
            for row in self._selected_items(picked_lists or None):
                key = item_key(row)
                if key not in seen:
                    seen.add(key)
                    items.append({**row, PLANNED_FLAG: False})
        return items

    def fetch_target(self, category: str, target_list: str = "") -> list[dict]:
        list_id = self._list_id(target_list)
        if list_id:
            return list(self._selected_items([f"list:{list_id}"]))
        return self.fetch(category, None)

    def add(
        self, category: str, items: list[dict], target_list: str = "",
        visibility: str = VISIBILITY_PRIVATE,
    ) -> dict:
        if not self.can_write():
            raise ValueError(self.write_blocked_reason())
        if category not in self.writes:
            return self._unsupported(category, "write")
        if category == CATEGORY_RESUME:
            return _write_resume_points(self._client, items)
        list_id = self._list_id(target_list)
        if list_id:
            if category == CATEGORY_HISTORY:
                return self._unsupported(category, "write to a named list on")
            return self._client.change_list_items(list_id, items, "add")
        return self._client.add_sync_items(category, items)

    def remove(self, category: str, items: list[dict], target_list: str = "") -> dict:
        if not self.can_write():
            raise ValueError(self.write_blocked_reason())
        if category not in self.writes:
            return self._unsupported(category, "write")
        list_id = self._list_id(target_list)
        if list_id:
            if category == CATEGORY_HISTORY:
                return self._unsupported(category, "write to a named list on")
            return self._client.change_list_items(list_id, items, "remove")
        return self._client.remove_sync_items(category, items)


class LibraryAdapter(ProviderAdapter):
    """SyncMeta's own local library, exposed as a provider.

    It is the only provider that is always writable and never rate limited, so
    it is the natural hub: point every service at it once and any other pair can
    read from it without touching a remote API again. The store keeps one entry
    per *series* with seasons inside, which is what lets SIMKL's per-season and
    AniList's per-cour entries land on the same row instead of three.
    """

    key = "library"
    label = "Library"
    # The Library keeps every play it is told about, which is what lets it sit
    # in the middle of a fan-in/fan-out without flattening a rewatch.
    records_plays = True
    reads = (CATEGORY_WATCHLIST, CATEGORY_HISTORY, CATEGORY_COLLECTION, CATEGORY_RESUME)
    writes = (CATEGORY_WATCHLIST, CATEGORY_HISTORY, CATEGORY_COLLECTION, CATEGORY_RESUME)
    supports_list_selection = True
    # Named lists inside the library would be a second grouping on top of the
    # sections, with no provider on the other side able to address them.
    supports_target_lists = False
    supports_visibility = False

    def __init__(self, store):
        self._store = store

    def can_write(self) -> bool:
        return self._store is not None

    def write_blocked_reason(self) -> str:
        return "" if self.can_write() else "The local library is unavailable."

    def list_sources(self) -> list[dict]:
        return [
            {"key": "section:all", "label": "Library — all titles", "category": CATEGORY_WATCHLIST, "kind": "list"},
            {"key": "section:watchlist", "label": "Library watchlist", "category": CATEGORY_WATCHLIST},
            {"key": "section:collection", "label": "Library collection", "category": CATEGORY_COLLECTION},
            {"key": "section:history", "label": "Library watch history", "category": CATEGORY_HISTORY},
            {"key": "section:resume", "label": "Library resume progress", "category": CATEGORY_RESUME},
        ]

    @staticmethod
    def _section_for(category: str, source_lists: list[str] | None) -> str | None:
        """Which library section a category should read.

        A selection naming only *other* categories must read nothing rather than
        falling back to the whole category — the same rule every other adapter
        follows, and the one that stops a pair syncing far more than asked.
        """
        selected = [str(value).strip() for value in (source_lists or []) if str(value).strip()]
        if selected:
            wanted = f"section:{category}"
            # `section:all` is a broad catalog shortcut, not another name for
            # Plan to Watch.  When the real category section is selected too,
            # it must win; otherwise a route containing both "Library — all
            # titles" and "Library watchlist" sends every watched/collected
            # title into a target's native watchlist.
            if wanted in selected:
                return category
            if category == CATEGORY_WATCHLIST and "section:all" in selected:
                return "all"
            return None
        return category

    def fetch(self, category: str, source_lists: list[str] | None = None) -> list[dict]:
        if category not in self.reads or self._store is None:
            return []
        section = self._section_for(category, source_lists)
        if section is None:
            return []
        return self._store.fetch(section)

    def fetch_target(self, category: str, target_list: str = "") -> list[dict]:
        if category not in self.writes or self._store is None:
            return []
        return self._store.fetch(category)

    def add(
        self, category: str, items: list[dict], target_list: str = "",
        visibility: str = VISIBILITY_PRIVATE,
    ) -> dict:
        if self._store is None:
            return self._unsupported(category, "write")
        if category == CATEGORY_HISTORY:
            return self._store.mark_watched(items, source="pair")
        if category == CATEGORY_RESUME:
            return self._store.save_resume(items, source="pair")
        if category in (CATEGORY_WATCHLIST, CATEGORY_COLLECTION):
            return self._store.add(category, items, source="pair")
        return self._unsupported(category, "write")

    def remove(self, category: str, items: list[dict], target_list: str = "") -> dict:
        if self._store is None:
            return self._unsupported(category, "remove from")
        if category == CATEGORY_HISTORY:
            return self._store.unmark_watched(items)
        if category == CATEGORY_RESUME:
            return self._store.remove_resume(items)
        if category in (CATEGORY_WATCHLIST, CATEGORY_COLLECTION):
            return self._store.remove(category, items)
        return self._unsupported(category, "remove from")


#: Every provider, in the order the UI lists them. Library is first: it is the
#: hub the others are meant to feed, and it is the one that always works.
#:
#: This tuple is the *only* place a provider is enrolled. The order, the key
#: lookup and the labels are all derived from it, because the alternative —
#: a second hand-written mapping somewhere else — is what let `/pairs/save`
#: reject every Library pair as an "unknown provider" while the pair editor
#: happily offered Library at both ends.
_ADAPTER_CLASSES = (
    TraktAdapter,
    SimklAdapter,
    AniListAdapter,
    MdbListAdapter,
    PmdbAdapter,
)

#: provider key -> adapter class. Class attributes (`reads`, `writes`,
#: `supports_target_lists`, ...) are enough to validate a pair, so callers that
#: only need capabilities do not have to build a credentialed instance.
ADAPTER_TYPES: dict[str, type[ProviderAdapter]] = {
    cls.key: cls for cls in _ADAPTER_CLASSES
}

PROVIDER_ORDER = tuple(ADAPTER_TYPES)

#: Display names, taken from the adapters so a provider is named once.
PROVIDER_LABELS = {key: cls.label for key, cls in ADAPTER_TYPES.items()}
