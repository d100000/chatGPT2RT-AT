"""Automatic email-code job contracts with synthetic URLs and mocked fetches."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, patch

from tests.test_abuse import policy
from tests.test_email_skip import bundle, wait_gate
from tests.web_client import browser_headers, workspace_for
from rt_extractor.web import create_app as create_test_app


EMAIL = "synthetic-code@example.com"
PASSWORD = "synthetic-code-password"
SECRET = "JBSWY3DPEHPK3PXP"
URL = "https://provider.example/getcode?id=synthetic-mailbox&key=synthetic-code-link-secret"
AUTO_CODE = "621005"
MANUAL_CODE = "840129"


class EmailCodeJobTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.output = Path(self.temporary.name) / "must-not-be-created"
        self.calls = []
        self.received = []
        self.gates = []

        async def challenged(email, **kwargs):
            self.received.append(await kwargs["otp_fetcher"](email))
            return bundle(email)

        self.behavior = challenged

        async def dispatch(email, **kwargs):
            self.calls.append((email, kwargs))
            return await self.behavior(email, **kwargs)

        self.fetch_patch = patch("rt_extractor.web_jobs.fetch_email_code", new=AsyncMock(return_value=AUTO_CODE))
        self.fetch = self.fetch_patch.start()
        self.addCleanup(self.fetch_patch.stop)
        self.app = create_test_app(self.output, extractor=dispatch, abuse_policy=policy())
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()
        self.headers = browser_headers(self.app, self.client)

    def tearDown(self):
        for gate in self.gates:
            gate.set()
        workspaces = list(self.app.extensions["rt_workspaces"].workspaces.values())
        for workspace in workspaces:
            for batch in list(workspace.batches.batches.values()):
                workspace.batches.cancel(batch.id)
            for job in list(workspace.jobs.jobs.values()):
                workspace.jobs.cancel(job.id)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if all(not workspace.jobs.active_batch and all(
                job.task is None for job in workspace.jobs.jobs.values()
            ) for workspace in workspaces):
                break
            time.sleep(.005)
        self.temporary.cleanup()

    def post(self, path, payload):
        return self.client.post(path, json=payload, headers=self.headers)

    def start(self, **settings):
        response = self.post("/api/batches", {
            "accounts_text": f"{EMAIL}----{PASSWORD}----{SECRET}----{URL}",
            "concurrency": 1, **settings,
        })
        self.assertEqual(response.status_code, 202, response.get_data(as_text=True))
        self.assert_private(response.get_json())
        return response.get_json()["id"]

    def wait(self, batch_id, predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            response = self.client.get(f"/api/batches/{batch_id}", headers=self.headers)
            self.assertEqual(response.status_code, 200)
            state = response.get_json()
            self.assert_private(state)
            if predicate(state):
                return state
            time.sleep(.005)
        self.fail("Synthetic email-code job did not reach the expected state")

    def finished(self, batch_id):
        return self.wait(batch_id, lambda state: state["status"] in {"completed", "cancelled"})

    def challenge(self, batch_id):
        state = self.wait(batch_id, lambda value: value["counts"]["awaiting_code"] == 1)
        job = state["active_jobs"][0]
        self.assertEqual(job["challenge"]["kind"], "email")
        return job

    def assert_private(self, payload):
        serialized = json.dumps(payload)
        for value in (URL, "provider.example", "synthetic-code-link-secret", PASSWORD, SECRET, AUTO_CODE, MANUAL_CODE):
            self.assertNotIn(value, serialized)

    def assert_cleaned(self, batch_id):
        workspace = workspace_for(self.app, self.client)
        batch = workspace.batches.batches[batch_id]
        self.assertEqual(batch.credential_records, [])
        for row in batch.rows:
            self.assertIsNone(row.code_future)
            self.assertIsNone(row.challenge)
            self.assertIsNone(row.task)
        self.assertFalse(self.output.exists())

    def install_pending_fetch(self):
        started, cancelled, release = threading.Event(), threading.Event(), threading.Event()
        self.gates.append(release)

        async def pending(*_args, **_kwargs):
            started.set()
            try:
                await wait_gate(release)
                return AUTO_CODE
            except asyncio.CancelledError:
                cancelled.set()
                raise

        self.fetch.side_effect = pending
        return started, cancelled

    def submit_manual(self, job):
        response = self.post(f"/api/jobs/{job['id']}/code", {
            "challenge_id": job["challenge"]["id"], "code": MANUAL_CODE,
        })
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assert_private(response.get_json())

    def test_url_is_not_requested_before_an_email_challenge(self):
        async def unchallenged(email, **kwargs):
            self.assertNotIn("email_code_url", kwargs)
            return bundle(email)

        self.behavior = unchallenged
        batch_id = self.start()
        done = self.finished(batch_id)
        self.assertEqual(done["counts"]["success"], 1)
        self.fetch.assert_not_awaited()
        self.assert_cleaned(batch_id)

    def test_auto_code_is_delivered_only_through_email_callback_and_not_exported(self):
        batch_id = self.start()
        done = self.finished(batch_id)
        self.assertEqual(done["counts"]["success"], 1)
        self.assertEqual(self.received, [AUTO_CODE])
        self.fetch.assert_awaited_once()
        supplied = list(self.fetch.await_args.args) + list(self.fetch.await_args.kwargs.values())
        self.assertIn(URL, supplied)
        self.assertNotIn("email_code_url", self.calls[0][1])
        self.assertEqual(self.calls[0][1]["totp_secret"], SECRET)
        response = self.client.get(f"/api/batches/{batch_id}/results", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assert_private(response.get_json())
        self.assert_cleaned(batch_id)

    def test_no_code_and_fetch_exception_leave_manual_challenge_available(self):
        for failure in (None, RuntimeError(f"private provider response {URL} {AUTO_CODE}")):
            with self.subTest(failure_type=type(failure).__name__):
                fetch_finished = threading.Event()

                async def failing(*_args, **_kwargs):
                    fetch_finished.set()
                    if isinstance(failure, Exception):
                        raise failure
                    return failure

                self.fetch.side_effect = failing
                batch_id = self.start()
                self.assertTrue(fetch_finished.wait(2))
                job = self.challenge(batch_id)
                self.assertIsNone(job["error"])
                self.submit_manual(job)
                done = self.finished(batch_id)
                self.assertEqual(done["counts"]["success"], 1)
                self.assertEqual(self.received[-1], MANUAL_CODE)
                self.assert_cleaned(batch_id)
                results = self.client.get(f"/api/batches/{batch_id}/results", headers=self.headers)
                self.assertEqual(results.status_code, 200)
                self.assert_private(results.get_json())
                acknowledged = self.post(f"/api/batches/{batch_id}/ack", {
                    "ids": [row["id"] for row in done["rows"]], "complete": True,
                })
                self.assertEqual(acknowledged.status_code, 200)

    def test_manual_input_cancels_pending_fetch_and_cannot_be_overwritten(self):
        started, cancelled = self.install_pending_fetch()
        batch_id = self.start()
        self.assertTrue(started.wait(2))
        job = self.challenge(batch_id)
        self.submit_manual(job)
        done = self.finished(batch_id)
        self.assertEqual(done["counts"]["success"], 1)
        self.assertEqual(self.received, [MANUAL_CODE])
        self.assertTrue(cancelled.is_set())
        self.assertEqual(self.post(f"/api/jobs/{job['id']}/code", {
            "challenge_id": job["challenge"]["id"], "code": AUTO_CODE,
        }).status_code, 409)
        self.assert_cleaned(batch_id)

    def test_skip_enabled_before_challenge_prevents_fetch(self):
        batch_id = self.start(skip_email_verification=True)
        done = self.finished(batch_id)
        self.assertEqual(done["counts"]["skipped"], 1)
        self.assertEqual(done["counts"]["success"], 0)
        self.fetch.assert_not_awaited()
        self.assertEqual(self.received, [])
        self.assert_cleaned(batch_id)

    def test_enabling_skip_during_fetch_cancels_request_and_clears_challenge(self):
        started, cancelled = self.install_pending_fetch()
        batch_id = self.start()
        self.assertTrue(started.wait(2))
        self.challenge(batch_id)
        response = self.post(f"/api/batches/{batch_id}/settings", {"skip_email_verification": True})
        self.assertEqual(response.status_code, 200)
        done = self.finished(batch_id)
        self.assertEqual(done["counts"]["skipped"], 1)
        self.assertEqual(self.received, [])
        self.assertTrue(cancelled.is_set())
        self.assert_cleaned(batch_id)

    def test_cancelling_batch_cancels_fetch_without_emitting_a_code_or_export(self):
        started, cancelled = self.install_pending_fetch()
        batch_id = self.start()
        self.assertTrue(started.wait(2))
        self.challenge(batch_id)
        response = self.post(f"/api/batches/{batch_id}/cancel", {})
        self.assertEqual(response.status_code, 200)
        done = self.finished(batch_id)
        self.assertEqual(done["status"], "cancelled")
        self.assertEqual(done["counts"]["cancelled"], 1)
        self.assertEqual(done["counts"]["success"], 0)
        self.assertEqual(self.received, [])
        self.assertTrue(cancelled.is_set())
        self.assertIsNone(done["rows"][0]["result"])
        self.assert_cleaned(batch_id)


if __name__ == "__main__":
    unittest.main()
