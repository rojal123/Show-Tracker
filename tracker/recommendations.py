"""
Recommendation engine for Show Tracker.

Approach: content-based filtering.

1. A *taste profile* is built from the user's own library. Every show
   contributes to the genres (and platform) it carries, weighted by how the
   user treats it:

       status      Completed  +1.0   Watching +0.8   Plan to Watch +0.4
                   On Hold    +0.15  Dropped  -0.8
       rating      higher-rated shows pull harder (unrated gets a neutral prior)
       progress    for shows being watched, more progress = stronger signal

2. Candidate shows come from TVMaze (the same source the add-show autocomplete
   uses): a few pages of the show index plus what is currently on the
   streaming/TV schedules. The pool is cached in memory and shared by all users.

3. Each candidate is scored against the profile::

       score = 0.55 * genre affinity
             + 0.30 * quality (TVMaze rating)
             + 0.10 * platform affinity
             + 0.05 * recency (new or still running)

   Shows already in the library, previously dismissed, poorly rated, without a
   poster, or in genres the user clearly dislikes are dropped.

4. A greedy diversity pass keeps the final list from being twelve near-identical
   shows, and each recommendation carries a human-readable reason.

With an empty library the engine falls back to a "top rated" list.

Everything here is deterministic (no randomness) so results are stable and
testable. Only ``get_candidate_pool`` touches the network.
"""
import logging
import math
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import requests
from django.conf import settings

from .models import Show

logger = logging.getLogger('tracker.recommendations')

# -----------------------------------------------------------------------------
# Tunables
# -----------------------------------------------------------------------------
TVMAZE_BASE = 'https://api.tvmaze.com'
USER_AGENT = 'ShowTrackerApp/2.0'
REQUEST_TIMEOUT = 4  # seconds, per upstream request

POOL_TTL_SECONDS = 6 * 60 * 60
# TVMaze index pages (250 shows each, ordered by TVMaze id). Early pages hold the
# long-established, widely tracked shows. Override with RECOMMENDATION_INDEX_PAGES
# in settings to widen the pool. Keep the total request count under TVMaze's
# rate limit (20 calls / 10 seconds per IP).
DEFAULT_INDEX_PAGES = (0, 1, 2, 3, 4, 5)
SCHEDULE_DAYS = 3  # days of the streaming schedule to scan for current shows

STATUS_WEIGHTS = {
    Show.STATUS_COMPLETED: 1.0,
    Show.STATUS_WATCHING: 0.8,
    Show.STATUS_PLAN_TO_WATCH: 0.4,
    Show.STATUS_ON_HOLD: 0.15,
    Show.STATUS_DROPPED: -0.8,
}
UNRATED_PRIOR = 0.7  # treat an unrated show as roughly a 7/10

W_GENRE = 0.55
W_QUALITY = 0.30
W_PLATFORM = 0.10
W_RECENCY = 0.05
GENRE_SCALE = 1.5  # keeps summed multi-genre affinity inside [-1, 1]

MIN_CANDIDATE_RATING = 6.5
DIVERSITY_PENALTY = 0.04
DEFAULT_LIMIT = 12
MAX_LIMIT = 24

# User-typed genre spellings -> TVMaze's canonical genre key
GENRE_ALIASES = {
    'sci-fi': 'science-fiction',
    'scifi': 'science-fiction',
    'sci fi': 'science-fiction',
    'science fiction': 'science-fiction',
    'sf': 'science-fiction',
    'doc': 'documentary',
    'docs': 'documentary',
}
ALIAS_LABELS = {'science-fiction': 'Science-Fiction', 'documentary': 'Documentary'}


# -----------------------------------------------------------------------------
# Text helpers
# -----------------------------------------------------------------------------
def normalize_title(title):
    """Lower-case, drop a trailing '(2005)' style year and punctuation."""
    t = (title or '').lower()
    t = re.sub(r'\(\s*(?:19|20)\d{2}\s*\)', ' ', t)
    t = re.sub(r'[\W_]+', ' ', t)
    return t.strip()


def _genre_pairs(values):
    """Turn a list of genre strings into [(key, label)], de-duplicated."""
    pairs, seen = [], set()
    for raw in values:
        for part in re.split(r'[,/;|]', raw or ''):
            part = part.strip()
            if not part:
                continue
            key = GENRE_ALIASES.get(part.lower(), part.lower())
            if key in seen:
                continue
            seen.add(key)
            label = ALIAS_LABELS.get(key) or (part if any(c.isupper() for c in part) else part.title())
            pairs.append((key, label))
    return pairs


def parse_genres(value):
    """Parse a user's comma-separated genre field into [(key, label)]."""
    return _genre_pairs([value or ''])


def _strip_html(text):
    return re.sub(r'<[^>]+>', '', text or '').strip()


def _truncate(text, limit):
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(' ', 1)[0].rstrip(',.;: ') + '…'


def _natural_join(items):
    items = list(items)
    if len(items) <= 1:
        return ''.join(items)
    return ', '.join(items[:-1]) + ' and ' + items[-1]


# -----------------------------------------------------------------------------
# Taste profile
# -----------------------------------------------------------------------------
class TasteProfile:
    """Normalised genre/platform affinities in [-1, 1] plus explanation data."""

    def __init__(self, genres, platforms, labels, contributions):
        self.genres = genres
        self.platforms = platforms
        self.labels = labels
        # [(weight, show title, {genre keys})] for positively weighted shows
        self.contributions = contributions

    @property
    def is_empty(self):
        return not any(v > 0 for v in self.genres.values())

    def top_genres(self, n=3):
        ranked = sorted(
            ((v, k) for k, v in self.genres.items() if v > 0),
            key=lambda item: (-item[0], item[1]),
        )
        return [self.labels.get(k, k.title()) for _, k in ranked[:n]]


def _normalise(weights):
    peak = max((abs(v) for v in weights.values()), default=0.0)
    if peak == 0:
        return {}
    return {k: v / peak for k, v in weights.items()}


def build_taste_profile(shows):
    genre_w = defaultdict(float)
    platform_w = defaultdict(float)
    labels = {}
    contributions = []

    for show in shows:
        base = STATUS_WEIGHTS.get(show.status, 0.0)
        if base == 0:
            continue

        if base > 0:
            rating = float(show.rating or 0)
            quality = rating / 10 if rating > 0 else UNRATED_PRIOR
            weight = base * (0.5 + quality)
            if show.status == Show.STATUS_WATCHING:
                weight *= 0.5 + 0.5 * (show.progress_percentage / 100)
        else:
            weight = base

        pairs = parse_genres(show.genres)
        for key, label in pairs:
            genre_w[key] += weight
            labels.setdefault(key, label)

        platform_key = (show.platform or '').strip().lower()
        if platform_key:
            platform_w[platform_key] += weight

        if weight > 0 and pairs:
            contributions.append((weight, show.title, {k for k, _ in pairs}))

    return TasteProfile(_normalise(genre_w), _normalise(platform_w), labels, contributions)


# -----------------------------------------------------------------------------
# Scoring
# -----------------------------------------------------------------------------
def _genre_affinity(profile, keys):
    if not keys:
        return 0.0
    total = sum(profile.genres.get(k, 0.0) for k in keys)
    return max(-1.0, min(1.0, total / math.sqrt(len(keys)) / GENRE_SCALE))


def _quality(rating):
    return max(0.0, min(1.0, (rating - 5.0) / 5.0))


def _recency(candidate, now_year):
    if candidate['running']:
        return 1.0
    year = candidate['year']
    if not year:
        return 0.0
    return max(0.0, 1.0 - max(0, now_year - year - 5) / 20.0)


def _because(profile, candidate_keys, n=2):
    ranked = []
    for weight, title, keys in profile.contributions:
        overlap = len(keys & candidate_keys)
        if overlap:
            ranked.append((weight * overlap / len(keys | candidate_keys), title))
    ranked.sort(key=lambda item: (-item[0], item[1].lower()))
    return [title for _, title in ranked[:n]]


def _reason(candidate, because):
    if because:
        return f"Because you watched {_natural_join(because)}"
    return f"Highly rated ({candidate['rating']:.1f})"


def _diversify(scored, limit):
    """Greedy selection that discounts genres already picked, then re-sorts by raw score."""
    remaining = list(scored)
    chosen = []
    seen = defaultdict(int)
    while remaining and len(chosen) < limit:
        def adjusted(item):
            keys = item['_keys']
            repeat = sum(seen[k] for k in keys) / len(keys) if keys else 0.0
            return (item['_raw'] - DIVERSITY_PENALTY * repeat, item['rating'], item['title'].lower())

        best = max(remaining, key=adjusted)
        remaining.remove(best)
        chosen.append(best)
        for k in best['_keys']:
            seen[k] += 1
    chosen.sort(key=lambda c: (-c['_raw'], -c['rating'], c['title'].lower()))
    return chosen


def recommend(shows, pool, dismissed_ids=(), limit=DEFAULT_LIMIT, now_year=None):
    """
    Score ``pool`` against the taste profile built from ``shows``.

    Returns ``{'mode': 'personalized'|'popular', 'based_on': [genre labels],
    'recommendations': [...]}``.
    """
    now_year = now_year or date.today().year
    limit = max(1, min(int(limit), MAX_LIMIT))
    profile = build_taste_profile(shows)
    personalized = not profile.is_empty
    owned = {normalize_title(s.title) for s in shows}
    dismissed = set(dismissed_ids)

    scored = []
    for cand in pool:
        if cand['id'] in dismissed or normalize_title(cand['title']) in owned:
            continue
        if cand['rating'] < MIN_CANDIDATE_RATING or not cand['poster_url']:
            continue

        pairs = _genre_pairs(cand['genres'])
        keys = {k for k, _ in pairs}
        quality = _quality(cand['rating'])
        recency = _recency(cand, now_year)

        if personalized:
            genre = _genre_affinity(profile, keys)
            if genre < 0:
                continue  # clearly in genres the user drops
            platform = profile.platforms.get((cand['platform'] or '').strip().lower(), 0.0)
            raw = W_GENRE * genre + W_QUALITY * quality + W_PLATFORM * platform + W_RECENCY * recency
        else:
            raw = 0.85 * quality + 0.15 * recency

        because = _because(profile, keys) if personalized else []
        scored.append({
            **cand,
            '_raw': max(0.0, min(1.0, raw)),
            '_keys': keys,
            '_because': because,
            '_reason': _reason(cand, because),
        })

    picks = _diversify(scored, limit)
    recommendations = [{
        'id': c['id'],
        'title': c['title'],
        'year': c['year'],
        'rating': c['rating'],
        'poster_url': c['poster_url'],
        'platform': c['platform'],
        'genres': c['genres'],
        'summary': c['summary'],
        'match': int(round(c['_raw'] * 100)),
        'reason': c['_reason'],
        'because': c['_because'],
    } for c in picks]

    return {
        'mode': 'personalized' if personalized else 'popular',
        'based_on': profile.top_genres(3) if personalized else [],
        'recommendations': recommendations,
    }


# -----------------------------------------------------------------------------
# Candidate pool (TVMaze)
# -----------------------------------------------------------------------------
def normalize_tvmaze_show(raw, running_hint=False):
    """Reduce a TVMaze show object to the fields the engine needs, or None."""
    if not isinstance(raw, dict):
        return None
    show_id = raw.get('id')
    name = (raw.get('name') or '').strip()
    if not isinstance(show_id, int) or isinstance(show_id, bool) or not name:
        return None

    rating = (raw.get('rating') or {}).get('average')
    image = raw.get('image') or {}
    poster = (image.get('medium') or image.get('original') or '').replace('http://', 'https://', 1)
    premiered = raw.get('premiered') or ''
    year = int(premiered[:4]) if len(premiered) >= 4 and premiered[:4].isdigit() else None

    platform = ''
    if raw.get('webChannel'):
        platform = raw['webChannel'].get('name', '') or ''
    elif raw.get('network'):
        platform = raw['network'].get('name', '') or ''

    return {
        'id': show_id,
        'title': name,
        'year': year,
        'rating': float(rating) if isinstance(rating, (int, float)) else 0.0,
        'poster_url': poster,
        'platform': platform,
        'genres': [g for g in (raw.get('genres') or []) if isinstance(g, str)],
        'summary': _truncate(_strip_html(raw.get('summary')), 220),
        'running': running_hint or raw.get('status') == 'Running',
    }


def _http_get_json(url):
    resp = requests.get(url, headers={'User-Agent': USER_AGENT}, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    return resp.json()


def _fetch_source(source):
    kind, url = source
    try:
        payload = _http_get_json(url)
    except Exception as exc:  # network errors, 404 past the last index page, bad JSON
        logger.warning("Recommendation source failed (%s): %s", url, exc)
        return kind, []
    return kind, payload if isinstance(payload, list) else []


def _build_candidate_pool():
    pages = getattr(settings, 'RECOMMENDATION_INDEX_PAGES', DEFAULT_INDEX_PAGES)
    sources = [('index', f'{TVMAZE_BASE}/shows?page={p}') for p in pages]
    today = date.today()
    for offset in range(SCHEDULE_DAYS):
        day = (today - timedelta(days=offset)).isoformat()
        sources.append(('schedule', f'{TVMAZE_BASE}/schedule/web?date={day}'))
    sources.append(('schedule', f'{TVMAZE_BASE}/schedule?country=US&date={today.isoformat()}'))

    with ThreadPoolExecutor(max_workers=6) as executor:
        results = list(executor.map(_fetch_source, sources))

    pool = {}
    for kind, payload in results:
        for item in payload:
            if not isinstance(item, dict):
                continue
            if kind == 'schedule':
                raw = item.get('show') or (item.get('_embedded') or {}).get('show')
                candidate = normalize_tvmaze_show(raw, running_hint=True)
            else:
                candidate = normalize_tvmaze_show(item)
            if not candidate:
                continue
            existing = pool.get(candidate['id'])
            if existing:
                existing['running'] = existing['running'] or candidate['running']
            else:
                pool[candidate['id']] = candidate
    return list(pool.values())


_POOL_LOCK = threading.Lock()
_POOL_CACHE = {'pool': None, 'timestamp': 0.0}


def get_candidate_pool():
    """Cached candidate pool. On upstream failure, serves a stale pool if one exists."""
    with _POOL_LOCK:
        cached = _POOL_CACHE['pool']
        if cached and time.time() - _POOL_CACHE['timestamp'] < POOL_TTL_SECONDS:
            return cached

        pool = _build_candidate_pool()
        if pool:
            _POOL_CACHE['pool'] = pool
            _POOL_CACHE['timestamp'] = time.time()
            return pool
        return cached or []
