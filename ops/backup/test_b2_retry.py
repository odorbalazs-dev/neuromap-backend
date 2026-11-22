"""Synthetic-only retry tests; no provider credentials or network access."""
import http.client
import io
import json
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch
import backup


URL = "https://api.backblazeb2.com/b2api/v4/b2_authorize_account"
HEADERS = {"Authorization": "Basic synthetic-private-credential"}


class RetryTests(unittest.TestCase):
    def test_transient_errors_then_success(self):
        with patch.object(backup, "request_json", side_effect=[
                backup.B2HTTPError(503), backup.B2HTTPError(500), {"ok": True}]) as request, \
                patch.object(backup.time, "sleep") as sleep, \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(backup.read_json_with_retry(URL, HEADERS, method="GET"), {"ok": True})
            self.assertEqual(request.call_count, 3)
            self.assertEqual(sleep.call_args_list, [call(1), call(2)])
            events = [json.loads(line) for line in output.getvalue().splitlines()]
            self.assertEqual([item["code"] for item in events], ["B2_HTTP_503", "B2_HTTP_500"])
            self.assertNotIn("synthetic-private", output.getvalue())
            self.assertNotIn("https://", output.getvalue())

    def test_retry_limit_preserves_final_http_status(self):
        for status in backup.B2_TRANSIENT_STATUSES:
            with self.subTest(status=status), \
                    patch.object(backup, "request_json", side_effect=backup.B2HTTPError(status)) as request, \
                    patch.object(backup.time, "sleep") as sleep, patch.object(backup, "emit"):
                with self.assertRaisesRegex(backup.B2HTTPError, "^B2_HTTP_" + str(status) + "$"):
                    backup.read_json_with_retry(URL, HEADERS, method="GET")
                self.assertEqual(request.call_count, 3)
                self.assertEqual(sleep.call_args_list, [call(1), call(2)])

    def test_permanent_errors_redirects_and_tls_failures_are_not_retried(self):
        errors = [backup.B2HTTPError(status) for status in (302, 400, 401, 403, 404)]
        errors += [ssl.SSLCertVerificationError("synthetic-private"),
                   backup.BackupError("B2_INVALID_JSON"), ValueError("synthetic-private")]
        for error in errors:
            with self.subTest(error=type(error).__name__), \
                    patch.object(backup, "request_json", side_effect=error) as request, \
                    patch.object(backup.time, "sleep") as sleep:
                with self.assertRaises(type(error)):
                    backup.read_json_with_retry(URL, HEADERS, method="GET")
                request.assert_called_once()
                sleep.assert_not_called()

    def test_read_only_network_errors_have_bounded_redacted_retries(self):
        for error in (TimeoutError("synthetic-private"), ConnectionResetError("synthetic-private"),
                      http.client.RemoteDisconnected("synthetic-private"),
                      http.client.IncompleteRead(b"synthetic-private")):
            with self.subTest(error=type(error).__name__), \
                    patch.object(backup, "request_json", side_effect=error) as request, \
                    patch.object(backup.time, "sleep"), \
                    patch("sys.stdout", new_callable=io.StringIO) as output:
                with self.assertRaisesRegex(backup.BackupError, "^B2_NETWORK_FAILED$"):
                    backup.read_json_with_retry(URL, HEADERS, method="GET")
                self.assertEqual(request.call_count, 3)
                self.assertNotIn("synthetic-private", output.getvalue())

    def test_write_operations_and_streams_cannot_enter_retry_loop(self):
        for operation, method, body in (("b2_upload_file", "POST", {}),
                ("b2_create_key", "POST", {}), ("b2_delete_file_version", "POST", {}),
                ("b2_authorize_account", "POST", None),
                ("b2_list_buckets", "POST", io.BytesIO(b"synthetic"))):
            with self.subTest(operation=operation), patch.object(backup, "request_json") as request:
                with self.assertRaisesRegex(backup.BackupError, "B2_UNSAFE_RETRY_OPERATION"):
                    backup.read_json_with_retry(URL.rsplit("/", 1)[0] + "/" + operation,
                                                HEADERS, body, method)
                request.assert_not_called()

    def test_untrusted_hosts_paths_and_queries_are_rejected_before_request(self):
        for url in (URL + "?private=synthetic", URL.replace("/b2api/v4/", "/other/"),
                    URL.replace("api.backblazeb2.com", "evil.test")):
            with self.subTest(url=url), patch.object(backup, "request_json") as request:
                with self.assertRaises(backup.BackupError):
                    backup.read_json_with_retry(url, HEADERS, method="GET")
                request.assert_not_called()

    def test_all_runtime_metadata_operations_use_retry_wrapper(self):
        client = object.__new__(backup.B2)
        client.storage = {"apiUrl": "https://api.backblazeb2.com"}
        client.auth = {"authorizationToken": "synthetic-private"}
        for operation in ("b2_list_buckets", "b2_list_file_names", "b2_get_upload_url"):
            with self.subTest(operation=operation), \
                    patch.object(backup, "read_json_with_retry", return_value={}) as retry:
                client.call(operation, {"bucketId": "synthetic"})
                self.assertTrue(retry.call_args.args[0].endswith("/" + operation))

    def test_file_upload_response_is_never_replayed(self):
        client = object.__new__(backup.B2)
        client.env = {"BACKUP_B2_BUCKET_ID": "synthetic"}
        for error in (backup.B2HTTPError(503), TimeoutError("synthetic-private")):
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as directory:
                target = Path(directory) / "synthetic.age"
                target.write_bytes(b"synthetic-ciphertext")
                with patch.object(client, "call", return_value={
                        "uploadUrl": "https://pod-000.backblaze.com/b2api/v4/b2_upload_file/synthetic",
                        "authorizationToken": "synthetic-private"}), \
                        patch.object(backup, "request_json", side_effect=error) as request, \
                        patch.object(backup.time, "sleep") as sleep:
                    with self.assertRaises(type(error)):
                        client.upload(target, "postgres/synthetic.dump.age")
                    request.assert_called_once()
                    sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
