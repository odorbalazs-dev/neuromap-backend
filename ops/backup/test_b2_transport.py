"""Offline checks for redacted B2 error diagnostics and bounded error bodies."""
import io
import json
import unittest
from unittest.mock import MagicMock, patch
import backup


class TransportTests(unittest.TestCase):
    def request_failure(self, status, body, read_error=None):
        response = MagicMock(status=status)
        if read_error:
            response.read.side_effect = read_error
        else:
            response.read.return_value = body
        connection = MagicMock()
        connection.getresponse.return_value = response
        with patch('backup.http.client.HTTPSConnection', return_value=connection) as factory, \
                patch('sys.stdout', new_callable=io.StringIO) as output:
            with self.assertRaises(backup.B2HTTPError) as caught:
                backup.request_json('https://api.backblazeb2.com/b2api/v4/b2_authorize_account',
                                    {'Authorization': 'Basic synthetic-private-credential'}, method='GET')
            self.assertEqual(str(caught.exception), 'B2_HTTP_' + str(status))
            self.assertNotIn('synthetic-private', repr(caught.exception.__dict__))
            self.assertEqual(output.getvalue(), '')
            self.assertTrue(factory.call_args.kwargs['context'].check_hostname)
            connection.request.assert_called_once()
            connection.close.assert_called_once()
            response.read.assert_called_once_with(8193)
        return caught.exception

    def test_allowlisted_code_retained_without_free_text_message(self):
        body = json.dumps({'code': 'unauthorized', 'message': 'synthetic-private-message'}).encode()
        error = self.request_failure(401, body)
        self.assertEqual(error.provider_code, 'unauthorized')

    def test_untrusted_error_code_discarded(self):
        for value in ('synthetic-private-code', ['unauthorized'], None):
            with self.subTest(code=value):
                body = json.dumps({'code': value, 'message': 'synthetic-private-message'}).encode()
                self.assertEqual(self.request_failure(401, body).provider_code, 'unspecified')

    def test_malformed_oversized_or_nonobject_body_does_not_replace_http_status(self):
        for body in (b'not json', b'x' * 8193, b'[]'):
            with self.subTest(size=len(body)):
                self.assertEqual(self.request_failure(401, body).provider_code, 'unspecified')

    def test_error_body_read_failure_does_not_replace_http_status(self):
        error = self.request_failure(401, b'', read_error=OSError('synthetic-private-message'))
        self.assertEqual(error.provider_code, 'unspecified')

    def test_redirect_is_not_followed(self):
        self.assertEqual(self.request_failure(302, b'{}').status, 302)


if __name__ == '__main__':
    unittest.main()
