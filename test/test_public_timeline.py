"""Offline coverage of public profile and post pages, pagination and recoverable missing posts."""
import unittest
from contextlib import closing
from unittest.mock import patch

from instaloader import (BadResponseException, ConnectionException, InstaloaderContext, LoginRequiredException,
                        Post, Profile, ProfileNotExistsException, QueryReturnedNotFoundException)


def timeline(*codes, cursor=None):
    page_info = {'has_next_page': cursor is not None}
    if cursor is not None:
        page_info['end_cursor'] = cursor
    return {'edges': [{'node': {'code': code}} for code in codes], 'page_info': page_info}


def profile_page(posts, pk='1', **fields):
    # Instagram embeds one query for the profile's details and one for its posts.
    return [{'xig_user_by_username': {'id': 'page-id', 'pk': pk, 'username': 'example', **fields}},
            {'xig_user_by_username': {'id': 'page-id', 'pk': pk, 'polaris_ordered_timeline_connection': posts}}]


def post_page(code, **fields):
    media = {'media_type': 1, 'code': code, 'pk': '123', 'taken_at': 1, 'user': {'pk': '1'}, **fields}
    return [{'other_query': {}}, {'xig_polaris_media': {'if_not_gated_logged_out': media}}]


GATED = [{'xig_polaris_media': {'if_not_gated_logged_out': None}}]


class PublicTimelineTests(unittest.TestCase):
    def setUp(self):
        # Any unexpected network request fails the test.
        patch('requests.sessions.Session.request', side_effect=AssertionError('Unexpected network request')).start()
        self.addCleanup(patch.stopall)

    @staticmethod
    def pages(context, pages):
        """Serve the given pages by path, raising those that are exceptions."""
        def get_page_data(path):
            page = pages[path]
            if isinstance(page, Exception):
                raise page
            return page
        return patch.object(context, 'get_page_data', side_effect=get_page_data)

    def test_missing_post_does_not_prevent_pagination(self):
        with closing(InstaloaderContext(sleep=False, quiet=True)) as context:
            next_page = {'data': {'node': {'polaris_ordered_timeline_connection': timeline('kept')}}}
            with self.pages(context, {
                'example/': profile_page(timeline('gone', 'bad', 'malformed', 'gated', cursor='next')),
                'p/gone/': QueryReturnedNotFoundException('404 Not Found'),
                'p/bad/': [{'xig_polaris_media': None}],
                'p/malformed/': [{'xig_polaris_media': {'if_not_gated_logged_out': {'media_type': 1}}}],
                'p/gated/': GATED,
                'p/kept/': post_page('kept'),
            }) as get_page, patch.object(context, 'doc_id_graphql_query', return_value=next_page) as query:
                iterator = Profile.from_username(context, 'example').get_posts()
                self.assertEqual([post.shortcode for post in iterator], ['kept'])
                self.assertEqual(iterator.total_index, 1)
                self.assertEqual(len(context.error_log), 4)
                self.assertEqual([call.args[0] for call in get_page.call_args_list].count('example/'), 1)
                query.assert_called_once()
                self.assertEqual(query.call_args.args[1]['after'], 'next')
                self.assertTrue(query.call_args.kwargs["web_api"])

    def test_throttle_and_login_redirect_stop_iteration(self):
        for error in (ConnectionException('throttled'), LoginRequiredException('Redirected to login page')):
            with self.subTest(error=error), closing(InstaloaderContext(sleep=False, quiet=True)) as context:
                profile = Profile(context, {'username': 'example', 'id': '1'})
                with self.pages(context, {'example/': profile_page(timeline('post')), 'p/post/': error}):
                    with self.assertRaisesRegex(type(error), str(error)):
                        next(profile.get_posts())

    def test_gated_post_requires_login(self):
        with closing(InstaloaderContext(sleep=False, quiet=True)) as context:
            with self.pages(context, {'p/gated/': GATED}), self.assertRaises(LoginRequiredException):
                Post.from_shortcode(context, 'gated')

    def test_post_page_omits_embedded_owner_timeline(self):
        user = {'pk': '1', 'username': 'example', 'polaris_ordered_timeline_connection': timeline('other')}
        with closing(InstaloaderContext(sleep=False, quiet=True)) as context:
            with self.pages(context, {'p/ABC/': post_page('ABC', user=user)}):
                post = Post.from_shortcode(context, 'ABC')
            self.assertEqual(post.owner_username, 'example')
            self.assertNotIn('polaris_ordered_timeline_connection', post._node['user'])
            self.assertIn('polaris_ordered_timeline_connection', user)

    def test_each_iteration_after_the_first_loads_a_fresh_timeline(self):
        with closing(InstaloaderContext(sleep=False, quiet=True)) as context:
            with patch.object(context, 'get_page_data', side_effect=[
                profile_page(timeline('old')), profile_page(timeline('new', 'old')),
            ]) as get_page:
                profile = Profile.from_username(context, 'example')
                self.assertEqual([post.shortcode for post in profile.get_posts(metadata=False)], ['old'])
                self.assertEqual([post.shortcode for post in profile.get_posts(metadata=False)], ['new', 'old'])
                self.assertEqual(get_page.call_count, 2)

    def test_metadata_page_is_reused_for_posts(self):
        with closing(InstaloaderContext(sleep=False, quiet=True)) as context:
            profile = Profile(context, {'username': 'example', 'id': '1'})
            with self.pages(context, {'example/': profile_page(timeline('post'), follower_count=5)}) as get_page:
                self.assertEqual(profile.followers, 5)
                self.assertIsNone(profile.mediacount)
                self.assertEqual([post.shortcode for post in profile.get_posts(metadata=False)], ['post'])
                get_page.assert_called_once_with('example/')

    def test_reassigned_username_is_rejected(self):
        for access in (lambda profile: profile.followers, lambda profile: profile.get_posts()):
            with closing(InstaloaderContext(sleep=False, quiet=True)) as context:
                profile = Profile(context, {'username': 'example', 'id': '1'})
                with self.pages(context, {'example/': profile_page(timeline('post'), pk='2', follower_count=5)}):
                    with self.assertRaisesRegex(BadResponseException, 'expected profile ID'):
                        access(profile)
                self.assertEqual(profile.userid, 1)

    def test_private_profile_requires_login(self):
        with closing(InstaloaderContext(sleep=False, quiet=True)) as context:
            with self.pages(context, {'example/': profile_page(timeline(), is_private=True)}):
                with self.assertRaises(LoginRequiredException):
                    Profile.from_username(context, 'example').get_posts()

    def test_public_metadata_is_completed_after_login(self):
        user = {'pk': '1', 'username': 'example', 'external_url': 'https://example.com/'}
        with closing(InstaloaderContext(sleep=False, quiet=True)) as context:
            with self.pages(context, {'example/': profile_page(timeline())}):
                profile = Profile.from_username(context, 'example')
            with self.assertRaises(LoginRequiredException):
                _ = profile.external_url
            context.username = 'viewer'
            with patch.object(context, 'doc_id_graphql_query', return_value={'data': {'user': user}}) as query:
                self.assertEqual(profile.external_url, 'https://example.com/')
                profile._obtain_metadata()
                query.assert_called_once()
                self.assertTrue(query.call_args.kwargs['web_api'])

    def test_anonymous_iteration_keeps_logged_in_relationship(self):
        with closing(InstaloaderContext(sleep=False, quiet=True)) as context:
            context.username = 'viewer'
            profile = Profile(context, {'username': 'example', 'id': '1', 'is_private': True,
                                        'followed_by_viewer': True})
            with self.pages(context, {'example/': profile_page(timeline(), is_private=True)}):
                with context.anonymous_copy(), self.assertRaises(LoginRequiredException):
                    profile.get_posts()
            self.assertTrue(profile.followed_by_viewer)

    def test_public_metadata_of_known_profile_is_completed_after_login(self):
        user = {'pk': '1', 'username': 'example', 'external_url': 'https://example.com/'}
        with closing(InstaloaderContext(sleep=False, quiet=True)) as context:
            profile = Profile(context, {'username': 'example', 'id': '1'})
            with self.pages(context, {'example/': profile_page(timeline(), follower_count=5)}):
                self.assertEqual(profile.followers, 5)
            context.username = 'viewer'
            with patch.object(context, 'doc_id_graphql_query', return_value={'data': {'user': user}}):
                self.assertEqual(profile.external_url, 'https://example.com/')


class LoggedInQueryTests(unittest.TestCase):
    def test_post_query_uses_web_api_and_reports_unavailable_posts(self):
        with closing(InstaloaderContext(sleep=False, quiet=True)) as context:
            context.username = 'viewer'
            response = {'data': {'xdt_api__v1__media__shortcode__web_info': {'items': []}}}
            with patch.object(context, 'doc_id_graphql_query', return_value=response) as query:
                with self.assertRaises(QueryReturnedNotFoundException):
                    Post.from_shortcode(context, 'gone')
                self.assertTrue(query.call_args.kwargs['web_api'])

    def test_null_profile_response_is_recoverable(self):
        with closing(InstaloaderContext(sleep=False, quiet=True)) as context:
            context.username = 'viewer'
            with patch.object(context, 'doc_id_graphql_query', return_value={'data': None}):
                with self.assertRaises(ProfileNotExistsException):
                    _ = Profile(context, {'username': 'example', 'id': '1'}).followers

    def test_own_profile_resolves_session_user(self):
        with closing(InstaloaderContext(sleep=False, quiet=True)) as context:
            context.username = 'viewer'
            with self.assertRaises(LoginRequiredException):
                Profile.own_profile(context)
            context.update_cookies({'ds_user_id': '42'})
            response = {'data': {'user': {'pk': '42', 'username': 'viewer'}}}
            with patch.object(context, 'doc_id_graphql_query', return_value=response) as query:
                self.assertEqual(Profile.own_profile(context).userid, 42)
                self.assertEqual(query.call_args.args[1]['id'], '42')


class LoginCheckTests(unittest.TestCase):
    def test_login_state(self):
        logged_in = {'fb_dtsg': 'token', 'lsd': 'lsd', 'av': '1'}
        for tokens, response, expected in (
            (logged_in, {'data': {'user': {'username': 'viewer'}}}, 'viewer'),
            (logged_in, {'data': {'user': None}}, None),
            (logged_in, {'data': None}, None),
            ({'lsd': 'lsd', 'av': '0'}, None, None),
        ):
            with self.subTest(response=response), closing(InstaloaderContext(sleep=False, quiet=True)) as context:
                context.update_cookies({'ds_user_id': '1'})
                with patch.object(context, '_web_api_tokens', return_value=tokens), \
                        patch.object(context, 'doc_id_graphql_query', return_value=response) as query:
                    self.assertEqual(context.test_login(), expected)
                    self.assertEqual(query.called, response is not None)

    def test_no_request_without_session(self):
        with closing(InstaloaderContext(sleep=False, quiet=True)) as context:
            with patch.object(context, '_web_api_tokens') as tokens:
                self.assertIsNone(context.test_login())
                tokens.assert_not_called()


if __name__ == '__main__':
    unittest.main()
