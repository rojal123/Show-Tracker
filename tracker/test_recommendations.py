import json
import time
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, Client
from django.urls import reverse

from tracker import recommendations as recs
from tracker.models import Show, Season, DismissedRecommendation


def make_show(user, title, status=Show.STATUS_COMPLETED, rating=8.0, genres='', platform='', watched=10, total=10):
    show = Show.objects.create(
        user=user, title=title, status=status, rating=rating,
        genres=genres, platform=platform, total_seasons=1,
    )
    Season.objects.create(show=show, season_number=1, total_episodes=total, episodes_watched=watched)
    return Show.objects.prefetch_related('seasons').get(pk=show.pk)


def cand(show_id, title, genres, rating=8.0, year=2020, platform='', running=False, poster='https://img.example/p.jpg'):
    return {
        'id': show_id, 'title': title, 'year': year, 'rating': rating,
        'poster_url': poster, 'platform': platform, 'genres': genres,
        'summary': '', 'running': running,
    }


def titles(result):
    return [r['title'] for r in result['recommendations']]


class RecommendationTestBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('alex', email='alex@example.com', password='pw12345!')
        recs._POOL_CACHE.update({'pool': None, 'timestamp': 0.0})


class TasteProfileTests(RecommendationTestBase):
    def test_completed_high_rated_outweighs_plan_to_watch(self):
        shows = [
            make_show(self.user, 'Loved', Show.STATUS_COMPLETED, 9.5, 'Drama'),
            make_show(self.user, 'Someday', Show.STATUS_PLAN_TO_WATCH, 7.0, 'Comedy', watched=0),
        ]
        profile = recs.build_taste_profile(shows)
        self.assertEqual(profile.genres['drama'], 1.0)
        self.assertGreater(profile.genres['comedy'], 0)
        self.assertLess(profile.genres['comedy'], profile.genres['drama'])

    def test_dropped_shows_count_against_their_genres(self):
        shows = [
            make_show(self.user, 'Good', Show.STATUS_COMPLETED, 9.0, 'Drama'),
            make_show(self.user, 'Bad', Show.STATUS_DROPPED, 4.0, 'Reality', watched=1),
        ]
        profile = recs.build_taste_profile(shows)
        self.assertLess(profile.genres['reality'], 0)
        self.assertEqual(profile.top_genres(), ['Drama'])

    def test_watching_progress_strengthens_signal(self):
        shows = [
            make_show(self.user, 'Deep in', Show.STATUS_WATCHING, 8.0, 'Drama', watched=9),
            make_show(self.user, 'Just started', Show.STATUS_WATCHING, 8.0, 'Comedy', watched=0),
        ]
        profile = recs.build_taste_profile(shows)
        self.assertGreater(profile.genres['drama'], profile.genres['comedy'])

    def test_user_genre_spellings_map_to_tvmaze_genres(self):
        shows = [make_show(self.user, 'Dark', genres='Sci-Fi, drama')]
        profile = recs.build_taste_profile(shows)
        self.assertIn('science-fiction', profile.genres)
        self.assertEqual(profile.labels['science-fiction'], 'Science-Fiction')
        self.assertEqual(profile.labels['drama'], 'Drama')

    def test_profile_is_empty_without_genres_or_positive_shows(self):
        self.assertTrue(recs.build_taste_profile([]).is_empty)
        self.assertTrue(recs.build_taste_profile([make_show(self.user, 'No genres')]).is_empty)
        only_dropped = [make_show(self.user, 'Nope', Show.STATUS_DROPPED, 3, 'Reality', watched=0)]
        self.assertTrue(recs.build_taste_profile(only_dropped).is_empty)


class RecommendEngineTests(RecommendationTestBase):
    def library(self):
        return [
            make_show(self.user, 'Severance', Show.STATUS_WATCHING, 9.4, 'Science-Fiction, Thriller, Drama', 'Apple TV+', watched=4),
            make_show(self.user, 'Dark', Show.STATUS_COMPLETED, 8.8, 'Drama, Science-Fiction, Mystery', 'Netflix'),
            make_show(self.user, 'Black Mirror', Show.STATUS_COMPLETED, 8.7, 'Science-Fiction, Drama, Thriller', 'Netflix'),
        ]

    def test_matching_genres_rank_above_unrelated(self):
        pool = [
            cand(1, 'Cozy Sitcom', ['Comedy'], rating=9.0),
            cand(2, 'Space Thriller', ['Science-Fiction', 'Thriller'], rating=8.2),
        ]
        result = recs.recommend(self.library(), pool)
        self.assertEqual(result['mode'], 'personalized')
        self.assertEqual(titles(result)[0], 'Space Thriller')

    def test_excludes_shows_already_in_library(self):
        shows = self.library() + [make_show(self.user, 'Doctor Who', genres='Drama')]
        pool = [
            cand(1, 'Severance', ['Drama']),
            cand(2, 'doctor who (2005)', ['Drama']),
            cand(3, 'Fresh Pick', ['Drama']),
        ]
        self.assertEqual(titles(recs.recommend(shows, pool)), ['Fresh Pick'])

    def test_excludes_dropped_titles_too(self):
        shows = self.library() + [make_show(self.user, 'Abandoned', Show.STATUS_DROPPED, 5, 'Drama', watched=1)]
        result = recs.recommend(shows, [cand(1, 'Abandoned', ['Drama']), cand(2, 'Other', ['Drama'])])
        self.assertEqual(titles(result), ['Other'])

    def test_excludes_dismissed_low_rated_and_posterless(self):
        pool = [
            cand(1, 'Dismissed', ['Drama']),
            cand(2, 'Poorly Rated', ['Drama'], rating=5.9),
            cand(3, 'No Poster', ['Drama'], poster=''),
            cand(4, 'Keeper', ['Drama']),
        ]
        result = recs.recommend(self.library(), pool, dismissed_ids={1})
        self.assertEqual(titles(result), ['Keeper'])

    def test_excludes_genres_the_user_drops(self):
        shows = self.library() + [
            make_show(self.user, 'Reality 1', Show.STATUS_DROPPED, 4, 'Reality', watched=0),
            make_show(self.user, 'Reality 2', Show.STATUS_DROPPED, 4, 'Reality', watched=0),
        ]
        pool = [cand(1, 'Reality Hit', ['Reality'], rating=9.5), cand(2, 'Space Thriller', ['Science-Fiction'])]
        self.assertEqual(titles(recs.recommend(shows, pool)), ['Space Thriller'])

    def test_reason_names_the_library_shows_that_drove_it(self):
        pool = [cand(1, 'Space Thriller', ['Science-Fiction', 'Thriller'])]
        item = recs.recommend(self.library(), pool)['recommendations'][0]
        self.assertTrue(item['reason'].startswith('Because you watched '))
        self.assertTrue(set(item['because']) <= {'Severance', 'Dark', 'Black Mirror'})
        self.assertTrue(item['because'])

    def test_platform_affinity_breaks_ties(self):
        pool = [
            cand(1, 'On Hulu', ['Drama', 'Science-Fiction'], platform='Hulu'),
            cand(2, 'On Netflix', ['Drama', 'Science-Fiction'], platform='Netflix'),
        ]
        self.assertEqual(titles(recs.recommend(self.library(), pool))[0], 'On Netflix')

    def test_running_and_recent_shows_get_a_small_boost(self):
        pool = [
            cand(1, 'Old', ['Drama'], year=1995),
            cand(2, 'Running', ['Drama'], year=1995, running=True),
        ]
        self.assertEqual(titles(recs.recommend(self.library(), pool, now_year=2026))[0], 'Running')

    def test_diversity_pass_keeps_one_genre_from_taking_every_slot(self):
        shows = [
            make_show(self.user, 'Drama A', rating=9.0, genres='Drama'),
            make_show(self.user, 'Comedy A', rating=9.0, genres='Comedy'),
        ]
        pool = [cand(i, f'Drama {i}', ['Drama'], rating=8.8) for i in range(10, 15)]
        pool.append(cand(99, 'The Comedy', ['Comedy'], rating=8.7))  # a hair lower than every drama

        with patch.object(recs, 'DIVERSITY_PENALTY', 0):
            self.assertNotIn('The Comedy', titles(recs.recommend(shows, pool, limit=3)))
        self.assertIn('The Comedy', titles(recs.recommend(shows, pool, limit=3)))

    def test_empty_library_falls_back_to_top_rated(self):
        pool = [cand(1, 'Good', ['Drama'], rating=7.5), cand(2, 'Great', ['Comedy'], rating=9.1)]
        result = recs.recommend([], pool)
        self.assertEqual(result['mode'], 'popular')
        self.assertEqual(result['based_on'], [])
        self.assertEqual(titles(result), ['Great', 'Good'])
        self.assertTrue(result['recommendations'][0]['reason'].startswith('Highly rated'))

    def test_limit_is_respected_and_clamped(self):
        library = self.library()
        pool = [cand(i, f'Show {i}', ['Drama']) for i in range(1, 40)]
        self.assertEqual(len(recs.recommend(library, pool, limit=5)['recommendations']), 5)
        self.assertEqual(len(recs.recommend(library, pool, limit=500)['recommendations']), recs.MAX_LIMIT)
        self.assertEqual(len(recs.recommend(library, pool, limit=0)['recommendations']), 1)

    def test_results_are_deterministic_and_sorted_by_match(self):
        pool = [cand(i, f'Show {i}', ['Drama'], rating=7 + (i % 3)) for i in range(1, 15)]
        library = self.library()
        first = recs.recommend(library, pool)
        self.assertEqual(first, recs.recommend(library, pool))
        matches = [r['match'] for r in first['recommendations']]
        self.assertEqual(matches, sorted(matches, reverse=True))
        self.assertTrue(all(0 <= m <= 100 for m in matches))

    def test_response_items_hide_internal_fields(self):
        item = recs.recommend(self.library(), [cand(1, 'X', ['Drama'])])['recommendations'][0]
        self.assertFalse([k for k in item if k.startswith('_')])


class CandidatePoolTests(RecommendationTestBase):
    RAW = {
        'id': 7, 'name': 'Some Show', 'premiered': '2019-05-01', 'status': 'Running',
        'rating': {'average': 8.3}, 'genres': ['Drama', 'Crime'],
        'image': {'medium': 'http://static.tvmaze.com/a.jpg', 'original': 'http://static.tvmaze.com/b.jpg'},
        'network': {'name': 'HBO'}, 'webChannel': None,
        'summary': '<p>A <b>bold</b> story.</p>',
    }

    def test_normalize_tvmaze_show(self):
        out = recs.normalize_tvmaze_show(self.RAW)
        self.assertEqual(out['id'], 7)
        self.assertEqual(out['year'], 2019)
        self.assertEqual(out['rating'], 8.3)
        self.assertEqual(out['platform'], 'HBO')
        self.assertEqual(out['summary'], 'A bold story.')
        self.assertTrue(out['poster_url'].startswith('https://'))
        self.assertTrue(out['running'])

    def test_normalize_handles_sparse_and_invalid_data(self):
        out = recs.normalize_tvmaze_show({'id': 1, 'name': 'Bare', 'rating': {'average': None}, 'image': None})
        self.assertEqual((out['rating'], out['poster_url'], out['year'], out['genres']), (0.0, '', None, []))
        for bad in (None, 'x', {}, {'id': 'abc', 'name': 'x'}, {'id': 3, 'name': ''}, {'id': True, 'name': 'x'}):
            self.assertIsNone(recs.normalize_tvmaze_show(bad))

    def test_long_summaries_are_truncated(self):
        raw = dict(self.RAW, summary='<p>' + 'word ' * 200 + '</p>')
        self.assertLessEqual(len(recs.normalize_tvmaze_show(raw)['summary']), 221)

    def test_pool_merges_sources_dedupes_and_flags_running(self):
        ended = dict(self.RAW, id=8, name='Ended Show', status='Ended')
        third = dict(self.RAW, id=9, name='Network Show', status='Ended')

        def fake_get(url):
            if url.endswith('/shows?page=0'):
                return [self.RAW, ended]
            if '/schedule/web' in url:
                return [{'_embedded': {'show': ended}}]
            if '/schedule?country=US' in url:
                return [{'show': third}]
            raise RuntimeError('upstream down')  # every other index page fails

        with patch('tracker.recommendations._http_get_json', side_effect=fake_get):
            pool = {c['id']: c for c in recs._build_candidate_pool()}
        self.assertEqual(set(pool), {7, 8, 9})
        self.assertTrue(pool[8]['running'])  # ended per index, but airing per the schedule
        self.assertTrue(pool[9]['running'])

    def test_pool_is_cached(self):
        with patch('tracker.recommendations._build_candidate_pool', return_value=[cand(1, 'A', [])]) as build:
            recs.get_candidate_pool()
            recs.get_candidate_pool()
        self.assertEqual(build.call_count, 1)

    def test_pool_refreshes_after_ttl(self):
        recs._POOL_CACHE.update({'pool': [cand(1, 'Old', [])], 'timestamp': time.time() - recs.POOL_TTL_SECONDS - 1})
        with patch('tracker.recommendations._build_candidate_pool', return_value=[cand(2, 'New', [])]):
            self.assertEqual(recs.get_candidate_pool()[0]['title'], 'New')

    def test_stale_pool_served_when_refresh_fails(self):
        recs._POOL_CACHE.update({'pool': [cand(1, 'Stale', [])], 'timestamp': time.time() - recs.POOL_TTL_SECONDS - 1})
        with patch('tracker.recommendations._build_candidate_pool', return_value=[]):
            self.assertEqual(recs.get_candidate_pool()[0]['title'], 'Stale')

    def test_empty_when_upstream_down_and_nothing_cached(self):
        with patch('tracker.recommendations._http_get_json', side_effect=RuntimeError('down')):
            self.assertEqual(recs.get_candidate_pool(), [])


class RecommendationApiTests(RecommendationTestBase):
    def setUp(self):
        super().setUp()
        self.client = Client()
        self.client.force_login(self.user)
        make_show(self.user, 'Severance', Show.STATUS_WATCHING, 9.4, 'Science-Fiction, Drama', watched=4)
        self.pool = [
            cand(1, 'Space Drama', ['Science-Fiction', 'Drama']),
            cand(2, 'Severance', ['Drama', 'Science-Fiction']),
            cand(3, 'Slow Burn', ['Drama']),
        ]
        patcher = patch('tracker.recommendations.get_candidate_pool', return_value=self.pool)
        patcher.start()
        self.addCleanup(patcher.stop)

    def get(self, **params):
        return self.client.get(reverse('tracker:api_get_recommendations'), params)

    def dismiss(self, payload, client=None, raw=None):
        return (client or self.client).post(
            reverse('tracker:api_dismiss_recommendation'),
            data=raw if raw is not None else json.dumps(payload),
            content_type='application/json',
        )

    def test_requires_authentication(self):
        anon = Client()
        self.assertEqual(anon.get(reverse('tracker:api_get_recommendations')).status_code, 401)
        self.assertEqual(self.dismiss({'id': 1}, client=anon).status_code, 401)

    def test_returns_personalised_recommendations(self):
        data = self.get().json()
        self.assertTrue(data['success'])
        self.assertEqual(data['mode'], 'personalized')
        self.assertIn('Science-Fiction', data['based_on'])
        names = [r['title'] for r in data['recommendations']]
        self.assertNotIn('Severance', names)  # already in the library
        self.assertEqual(names[0], 'Space Drama')
        for key in ('id', 'title', 'poster_url', 'match', 'reason', 'genres'):
            self.assertIn(key, data['recommendations'][0])

    def test_limit_parameter(self):
        self.assertEqual(len(self.get(limit=1).json()['recommendations']), 1)
        self.assertEqual(len(self.get(limit='nonsense').json()['recommendations']), 2)

    def test_503_when_no_candidates_available(self):
        with patch('tracker.recommendations.get_candidate_pool', return_value=[]):
            response = self.get()
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()['success'])

    def test_dismissed_shows_are_not_returned_again(self):
        self.assertEqual(self.dismiss({'id': 1, 'title': 'Space Drama'}).status_code, 200)
        names = [r['title'] for r in self.get().json()['recommendations']]
        self.assertEqual(names, ['Slow Burn'])

    def test_dismiss_is_idempotent(self):
        self.dismiss({'id': 1, 'title': 'Space Drama'})
        self.assertTrue(self.dismiss({'id': 1, 'title': 'Space Drama'}).json()['success'])
        self.assertEqual(DismissedRecommendation.objects.filter(user=self.user).count(), 1)

    def test_dismiss_validates_input(self):
        for payload in ({}, {'id': 'abc'}, {'id': -4}, {'id': 0}, {'id': True}, {'id': 1.5}, ['x']):
            self.assertEqual(self.dismiss(payload).status_code, 400, payload)
        self.assertEqual(self.dismiss(None, raw='not json').status_code, 400)
        self.assertEqual(DismissedRecommendation.objects.count(), 0)

    def test_dismissals_are_private_to_each_user(self):
        other = User.objects.create_user('sam', password='pw12345!')
        other_client = Client()
        other_client.force_login(other)
        self.dismiss({'id': 1, 'title': 'Space Drama'}, client=other_client)
        names = [r['title'] for r in self.get().json()['recommendations']]
        self.assertIn('Space Drama', names)

    def test_each_user_is_scored_from_their_own_library_only(self):
        other = User.objects.create_user('sam', password='pw12345!')
        make_show(other, 'Slow Burn', Show.STATUS_COMPLETED, 9, 'Drama')
        names = [r['title'] for r in self.get().json()['recommendations']]
        self.assertIn('Slow Burn', names)  # sam owning it must not hide it from alex

    def test_dismiss_endpoint_enforces_csrf(self):
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        self.assertEqual(self.dismiss({'id': 1}, client=strict).status_code, 403)

    def test_dashboard_renders_recommendation_section(self):
        html = self.client.get(reverse('tracker:index')).content.decode()
        self.assertIn('id="recs-section"', html)
        self.assertIn('id="recs-track"', html)
