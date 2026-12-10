"""Account import compatibility with synthetic provider URLs and no network work."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from rt_extractor.batch import BatchInputError, parse_accounts
from rt_extractor.batch_cli import parse_grouped_accounts, run_groups
from tests.test_batch import SECRET, bundle, record
from tests.web_client import browser_headers
from rt_extractor.web import create_app as create_test_app


EMAIL = "synthetic-import@example.com"
PASSWORD = r"synthetic\*password\q"
PROVIDER_URL = "https://codes.example/getcode?id=synthetic-import%40example.com&key=synthetic-provider-secret"


def provider_record(*, email=EMAIL, password=PASSWORD, url=PROVIDER_URL):
    return f"{record(email, password)}----{url}"


class AccountInputTests(unittest.TestCase):
    def parse(self, text):
        return parse_accounts({"accounts_text": text})

    def assert_private(self, value):
        text = json.dumps(value)
        for private in (PASSWORD, SECRET, "codes.example", "synthetic-provider-secret"):
            self.assertNotIn(json.dumps(private)[1:-1], text)

    def test_original_three_fields_preserve_password_backslashes_and_spaces(self):
        password = r"  synthetic\*password\q" + "\\  "
        credentials = self.parse(record(EMAIL, password))[0][1]
        self.assertEqual(credentials["password"], password)
        self.assertEqual(credentials["totp_secret"], SECRET)

    def test_plain_provider_url_is_retained_without_changing_password_or_fetching(self):
        cases = (
            (PROVIDER_URL, PROVIDER_URL), (PROVIDER_URL + "\\", PROVIDER_URL),
            ("http://codes.example:8080/getcode?id=synthetic", "http://codes.example:8080/getcode?id=synthetic"),
            ("HTTPS://codes.example/getcode", "HTTPS://codes.example/getcode"),
        )
        for url, expected in cases:
            with self.subTest(url=url), patch("socket.create_connection", side_effect=AssertionError("No provider request is permitted")):
                credentials = self.parse(provider_record(url=url))[0][1]
            self.assertEqual(credentials, {
                "email": EMAIL, "password": PASSWORD, "totp_secret": SECRET,
                "timeout": 180, "email_code_url": expected,
            })

    def test_escaped_scheme_restores_only_password_asterisk_escapes(self):
        for scheme in ("http", "https", "HTTP", "HTTPS"):
            for suffix in ("", "\\", "\\  "):
                url = f"  {scheme}\\://codes.example/getcode?id=synthetic" + suffix
                with self.subTest(scheme=scheme, suffix=suffix):
                    credentials = self.parse(provider_record(url=url))[0][1]
                self.assertEqual(credentials["password"], r"synthetic*password\q")
                self.assertEqual(credentials["email_code_url"], f"{scheme}://codes.example/getcode?id=synthetic")
                self.assertEqual(set(credentials), {"email", "password", "totp_secret", "timeout", "email_code_url"})

    def test_mixed_records_preserve_line_numbers_and_individual_password_rules(self):
        text = "\ufeff\n" + record("first@example.com", PASSWORD) + "\n\n" + provider_record(
            email="second@example.com", url=PROVIDER_URL.replace("https:", "https\\:") + "\\",
        ) + "\n" + provider_record(email="third@example.com") + "\n"
        accounts = self.parse(text)
        self.assertEqual([number for number, _ in accounts], [2, 4, 5])
        self.assertEqual([credentials["password"] for _, credentials in accounts], [PASSWORD, r"synthetic*password\q", PASSWORD])

    def test_invalid_http_fourth_fields_raise_fixed_errors_without_private_values(self):
        urls = [
            "http:", "https:/codes.example", "HTTP\\:/codes.example", "HTTPS\\:",
            "https:///getcode", "https:codes.example/getcode", "https://",
            "https://codes.example:bad/getcode", "https://codes.example:65536/getcode",
            "https://codes.example:0/getcode", "https://codes.example:-1/getcode",
            "https://[broken]/getcode", "https://user:synthetic-provider-secret@codes.example/getcode",
            "https://@codes.example/getcode", "https://codes.example/get code",
            "https://codes.exa\tmple/getcode", "https://codes.example/get\x00code",
            "https://codes.example/get\x7fcode", "https://codes.example/get\\code",
            PROVIDER_URL + "\\\\",
            "https://codes.example/getcode#fragment", "http://127.0.0.1/getcode",
            "http://localhost/getcode", "http://10.0.0.1/getcode", "http://[::1]/getcode",
        ]
        for url in urls:
            with self.subTest(url=url):
                with self.assertRaises(BatchInputError) as caught:
                    self.parse(provider_record(url=url))
                self.assertEqual([error["line"] for error in caught.exception.errors], [1])
                self.assert_private(caught.exception.errors)

    def test_non_http_annotations_and_empty_trailing_fields_remain_ignored(self):
        notes = [
            "", "extra", "  synthetic private note  ", "ftp://codes.example/getcode",
            "javascript:synthetic-provider-secret", "https\\\\://codes.example/getcode",
            "备注 https://codes.example/getcode", "----" + PROVIDER_URL,
            "extra----http://localhost/getcode----invalid-secret",
        ]
        for note in notes:
            with self.subTest(note=note):
                credentials = self.parse(provider_record(url=note))[0][1]
                self.assertEqual(credentials, {
                    "email": EMAIL, "password": PASSWORD,
                    "totp_secret": SECRET, "timeout": 180,
                })

    def test_fourth_url_is_retained_while_fifth_and_later_notes_are_ignored(self):
        for escaped in (False, True):
            url = PROVIDER_URL.replace("https:", "https\\:") + "\\" if escaped else PROVIDER_URL
            text = provider_record(url=url) + "----private-note----http://localhost/getcode----invalid-secret"
            with self.subTest(escaped=escaped):
                credentials = self.parse(text)[0][1]
                self.assertEqual(credentials["email_code_url"], PROVIDER_URL)
                self.assertEqual(credentials["password"], r"synthetic*password\q" if escaped else PASSWORD)
                self.assertNotIn("private-note", repr(credentials))
                self.assertNotIn("localhost", repr(credentials))

    def test_optional_url_does_not_bypass_totp_or_duplicate_validation(self):
        for text in (
            provider_record().replace(SECRET, "invalid-***"),
            provider_record().replace(SECRET, ""),
            record(EMAIL) + "\n" + provider_record(email=EMAIL.upper()),
        ):
            with self.subTest(text=text):
                with self.assertRaises(BatchInputError) as caught:
                    self.parse(text)
                self.assert_private(caught.exception.errors)

    def test_grouped_cli_retains_url_only_for_email_verification_without_exporting_it(self):
        text = "\n" + provider_record(url=PROVIDER_URL.replace("https:", "https\\:") + "\\") + "----ignored-note----ignored-again"
        groups = parse_grouped_accounts(text)
        self.assertEqual(groups[0][0][0], 2)
        self.assertEqual(groups[0][0][1]["email_code_url"], PROVIDER_URL)
        calls, messages = [], []

        async def extract(email, password, **kwargs):
            calls.append((email, password, kwargs))
            return bundle(email)

        with tempfile.TemporaryDirectory() as directory, patch("socket.create_connection", side_effect=AssertionError("No provider request is permitted")):
            result = run_groups(groups, Path(directory) / "results", extractor=extract, poll_interval=.005, report=messages.append)
            self.assertEqual(result["counts"]["success"], 1)
            self.assertEqual(calls[0][1], r"synthetic*password\q")
            self.assertNotIn("codes.example", repr(calls))
            for path in Path(directory).rglob("*.json"):
                self.assertNotIn("codes.example", path.read_text())
                self.assertNotIn("synthetic-provider-secret", path.read_text())
        self.assert_private(result)
        self.assert_private(messages)


class AccountInputWebTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.calls = []

        async def extract(email, password, **kwargs):
            self.calls.append((email, password, kwargs))
            return bundle(email)

        self.app = create_test_app(output_dir=Path(self.temporary.name), extractor=extract)
        self.app.config.update(TESTING=True)
        self.client = self.app.test_client()
        self.headers = browser_headers(self.app, self.client)

    def wait_for_batch(self, batch_id):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            response = self.client.get(f"/api/batches/{batch_id}", headers=self.headers)
            self.assertEqual(response.status_code, 200)
            batch = response.get_json()
            if batch["status"] in {"completed", "cancelled"}:
                return batch
            time.sleep(.01)
        self.fail("Synthetic account import did not finish")

    def test_http_batch_normalizes_escaped_password_and_excludes_fourth_field(self):
        text = record("first@example.com", PASSWORD) + "\n" + provider_record(
            url=PROVIDER_URL.replace("https:", "https\\:") + "\\",
        )
        with patch("socket.create_connection", side_effect=AssertionError("No provider request is permitted")):
            response = self.client.post("/api/batches", json={"accounts_text": text, "concurrency": 1}, headers=self.headers)
            self.assertEqual(response.status_code, 202, response.get_data(as_text=True))
            batch = response.get_json()
            done = self.wait_for_batch(batch["id"])
        self.assertEqual(done["counts"]["success"], 2)
        self.assertEqual([call[1] for call in self.calls], [PASSWORD, r"synthetic*password\q"])
        self.assertNotIn("codes.example", repr(self.calls))
        self.assertNotIn("codes.example", json.dumps(batch))
        self.assertNotIn("synthetic-provider-secret", json.dumps(done))
        results = self.client.get(f"/api/batches/{batch['id']}/results", headers=self.headers)
        self.assertEqual(results.status_code, 200)
        self.assertNotIn("codes.example", results.get_data(as_text=True))
        self.assertNotIn("synthetic-provider-secret", results.get_data(as_text=True))

    def test_invalid_fourth_field_rejects_whole_http_batch_without_extraction(self):
        text = provider_record(email="first@example.com") + "\n" + provider_record(url="https:codes.example/getcode")
        response = self.client.post("/api/batches", json={"accounts_text": text}, headers=self.headers)
        self.assertEqual(response.status_code, 400)
        self.assertEqual([error["line"] for error in response.get_json()["errors"]], [2])
        self.assertEqual(self.calls, [])
        self.assertNotIn("codes.example", response.get_data(as_text=True))
        self.assertNotIn("synthetic-provider-secret", response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
