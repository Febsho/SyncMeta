"""Discover custom lists and provision repeat-safe service-to-service routes."""
from __future__ import annotations

import hashlib
import re
import threading
from .config import SyncPair
from .media_kind import list_media_bucket

# Serialize provisioning per profile without holding the JSON store lock during
# network calls. A retry finds the saved deterministic route instead of creating
# another destination. These locks guard a bounded set of connected profiles.
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def profile_list_lock(profile_id: str):
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(profile_id, threading.Lock())


def validate_source(provider: str, key: str) -> None:
    patterns = {
        'trakt': r'list:[A-Za-z0-9_-]+/[A-Za-z0-9_-]+',
        'mdblist': r'list:[0-9]+',
        'simkl': r'(?:custom|list):[0-9]+',
        'pmdb': r'list:[A-Za-z0-9_-]+',
        'anilist': r'custom:.+',
    }
    if provider not in patterns or not re.fullmatch(patterns[provider], key):
        raise ValueError('Select a custom list, not a native watchlist or account status')


def describe_source(adapter, key: str, known: list[dict]) -> dict:
    """Use provider metadata, never a client-supplied title or media type."""
    validate_source(adapter.key, key)
    row = next((row for row in known if row.get('key') == key and row.get('kind') == 'list'), None)
    if row is not None:
        return dict(row)
    if adapter.key == 'trakt':
        owner, slug = key.removeprefix('list:').split('/', 1)
        meta = adapter._client.get_list_metadata(owner, slug)
        return {'key': key, 'label': meta['name'], 'category': 'watchlist', 'kind': 'list', 'read_only': True}
    if adapter.key == 'mdblist':
        meta = adapter._client.get_list_metadata(int(key.removeprefix('list:')))
        return {'key': key, 'label': meta['name'], 'category': 'watchlist', 'kind': 'list', 'read_only': True,
                'media_type': meta.get('mediatype')}
    raise ValueError('This custom list is no longer accessible on the selected account')


def provision_lists(store, profile_id: str, adapters: dict, sources: list[dict], *,
                    destination: str, visibility: str = 'private', mode: str = 'add_only',
                    auto_sync: bool = False, interval_seconds: int = 43200,
                    target_list: str = '') -> list[dict]:
    if not isinstance(sources, list) or not 1 <= len(sources) <= 20:
        raise ValueError('Select between 1 and 20 custom lists')
    if visibility not in {'private', 'public'}:
        raise ValueError('Choose private or public visibility')
    if mode not in {'add_only', 'managed_sync', 'snapshot_once', 'two_way'}:
        raise ValueError('Choose a supported sync behavior')
    target = adapters.get(destination)
    if target is None or not target.can_write() or not target.supports_target_lists:
        raise ValueError('Connect a service with writable custom lists as the destination')
    if target_list and len(sources) != 1:
        raise ValueError('An existing destination is available for one source list at a time')
    normalized = []
    for source in sources:
        if not isinstance(source, dict):
            raise ValueError('Invalid custom-list selection')
        provider, key = str(source.get('provider') or ''), str(source.get('id') or '')
        validate_source(provider, key)
        if provider == destination or provider not in adapters:
            raise ValueError('Choose accessible source lists from another service')
        if (provider, key) not in normalized:
            normalized.append((provider, key))
    results = []
    known_by_provider = {}
    with profile_list_lock(profile_id):
        for provider, key in normalized:
            created = []
            try:
                source = adapters[provider]
                if provider not in known_by_provider:
                    known_by_provider[provider] = source.list_sources()
                meta = describe_source(source, key, known_by_provider[provider])
                name = str(meta.get('name') or meta.get('label') or '').strip()
                if not name:
                    raise ValueError('The source service returned no list title')
                category = str(meta.get('category') or 'watchlist')
                if category not in {'watchlist', 'collection', 'dropped'}:
                    raise ValueError('Only custom list membership belongs in Lists')
                if mode == 'two_way':
                    source_key = 'list:' + key.split(':', 1)[1] if provider == 'simkl' else key
                    writable = {row['key'] for row in source.safe_target_lists()}
                    if source_key not in writable or meta.get('static') is False:
                        raise ValueError('Two-way sync requires a writable static source list')
                # Read once for automatic type inference. Incomplete reads may
                # never define the type or contents of a newly provisioned list.
                rows = source.fetch(category, [key]) or []
                if not source.last_read_complete():
                    raise ValueError('Source list could not be read completely; retry before connecting it')
                if destination == 'simkl':
                    from .cross_sync import CrossSyncService
                    enricher = CrossSyncService(adapters)
                    rows = [enricher._enrich_identity(row, provider) for row in rows]
                buckets = sorted({list_media_bucket(row) for row in rows})
                declared = {'movie': 'movies', 'movies': 'movies', 'show': 'tv', 'shows': 'tv', 'tv': 'tv', 'anime': 'anime'}.get(meta.get('media_type'))
                if not buckets and declared:
                    buckets = [declared]
                if destination == 'simkl' and not buckets:
                    raise ValueError('The empty source list has no detectable media type yet')
                splits = buckets if destination == 'simkl' and not target_list else ['']
                if destination == 'simkl' and target_list:
                    existing_target = next((row for row in target.safe_target_lists() if row['key'] == target_list), None)
                    target_type = existing_target.get('media_type') if existing_target else None
                    if not target_type or any(bucket != target_type for bucket in buckets):
                        raise ValueError('The source media types do not match this fixed-type SIMKL list; create matching destinations instead')
                    splits = [target_type]
                for bucket in splits:
                    identity = f'{profile_id}|{provider}|{key}|{destination}|{target_list}|{bucket}'
                    route_id = 'list-auto-' + hashlib.sha256(identity.encode()).hexdigest()[:24]
                    latest = store.get_private_profile_by_id(profile_id)
                    existing = next((pair for pair in latest['options']['sync_pairs'] if pair['pair_id'] == route_id), None)
                    if existing:
                        if existing.get('destination_needs_selection'):
                            raise ValueError('The saved destination was deleted; choose a replacement in Lists')
                        if not target_list and existing.get('visibility', 'private') != visibility:
                            raise ValueError('This list is already connected with another visibility; its saved destination was preserved')
                        created.append({'route_id': route_id, 'status': 'existing', 'destination_id': existing['target_list'], 'media_type': bucket or ('mixed' if len(buckets) != 1 else buckets[0])})
                        continue
                    title = name + (f" · { {'movies':'Movies','tv':'TV','anime':'Anime'}[bucket]}" if bucket and len(splits) > 1 else '')
                    if target_list:
                        dest = next((row for row in target.safe_target_lists() if row['key'] == target_list), None)
                        if dest is None:
                            raise ValueError('Choose a writable existing destination list')
                    else:
                        kwargs = {'media_type': bucket} if destination == 'simkl' else {'fresh': True} if destination == 'trakt' else {}
                        try:
                            dest = target.create_target_list(title, visibility, **kwargs)
                        except Exception as create_error:
                            # A create request can time out after the service has
                            # committed it. Recover the just-created PMDB list by
                            # its SyncMeta marker so a retry does not create a
                            # duplicate or strand the route without its target.
                            if destination != 'pmdb':
                                raise
                            client = getattr(target, '_client', None)
                            if client is None:
                                raise create_error
                            try:
                                rows = client.get_lists(force_refresh=True) or []
                            except TypeError:
                                try:
                                    rows = client.get_lists() or []
                                except Exception:
                                    rows = []
                            except Exception:
                                rows = []
                            recovered = next((row for row in rows
                                if str(row.get('name') or '').strip() == title
                                and str(row.get('type') or row.get('list_type') or '').lower() == 'custom'
                                and str(row.get('description') or '').strip() == 'List Sync destination'
                                and bool(row.get('is_public')) == (visibility == 'public')),
                                None)
                            if not recovered or not recovered.get('id'):
                                raise create_error
                            dest = {'key': f"list:{recovered['id']}", 'label': str(recovered.get('name') or title)}
                    if not str(dest.get('key') or '').startswith('list:'):
                        raise ValueError('The destination service did not confirm a custom list')
                    pair = SyncPair.from_dict({
                        'pair_id': route_id, 'name': f'{name} → {dest.get("label") or title}',
                        'source': provider, 'target': destination, 'source_lists': [key],
                        'target_list': dest['key'], 'categories': [category], 'list_media_type': bucket,
                        'mode': 'two_way' if mode == 'two_way' else 'one_way',
                        'removal_mode': 'managed' if mode in {'managed_sync', 'two_way'} else 'additive',
                        'visibility': visibility, 'enabled': True, 'auto_sync': auto_sync and mode != 'snapshot_once',
                        'interval_seconds': max(86400 if 'simkl' in {provider, destination} else 43200, interval_seconds),
                    }).to_dict()
                    store.add_list_sync_pair(profile_id, pair, {
                        'id': route_id, 'name': pair['name'], 'mode': mode,
                        'source': {'provider': provider, 'collection_id': key, 'collection_name': name, 'collection_type': 'static_list'},
                        'destination': {'provider': destination, 'list_id': dest['key'], 'list_name': dest.get('label') or title,
                                        'visibility': visibility if not target_list else 'existing', 'media_type': bucket or ('mixed' if len(buckets) != 1 else buckets[0])},
                    })
                    created.append({'route_id': route_id, 'status': 'created', 'destination_id': dest['key'], 'media_type': bucket or ('mixed' if len(buckets) != 1 else buckets[0])})
                results.append({'provider': provider, 'id': key, 'status': 'connected', 'routes': created})
            except Exception as exc:
                # A successful earlier list stays connected. Retrying the batch
                # reuses its deterministic id and only provisions missing routes.
                results.append({'provider': provider, 'id': key, 'status': 'error', 'error': str(exc), 'routes': created})
    return results
