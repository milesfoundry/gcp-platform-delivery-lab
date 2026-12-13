"""Tests for the explicit, confirmation-bound project launcher CLI."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import unittest
from unittest.mock import patch

import launch_gcp_run
from launch_gcp_run import _parser, main


class _Snapshot:
    run_id = "lab-run-12345"
    generation = 9
    metadata = {"intent_sha256": "a" * 64}

    def __init__(self, *, project_id="sample-lab-123"):
        self.manifest = {
            "scope": {
                "ledger_bucket_name": "portfolio-ledger-private",
                "recovery_project_id": "recovery-lab-456",
                "project_id": project_id,
            },
            "state": "prepared",
        }


class _Ledger:
    def __init__(self, snapshot):
        self.snapshot = snapshot

    def read(self, run_id):
        assert run_id == self.snapshot.run_id
        return self.snapshot


class _Result:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.status = "ready_for_workload_provisioning"


class LaunchGCPRunTests(unittest.TestCase):
    def arguments(self, *, confirm_project_id="sample-lab-123", confirm_intent_sha256="a" * 64):
        return [
            "--run-id", "lab-run-12345",
            "--credentials-file", "/tmp/operator.json",
            "--ledger-bucket", "portfolio-ledger-private",
            "--ledger-project-id", "recovery-lab-456",
            "--expected-email", "operator@example.com",
            "--expected-google-user", "google-user-1234567890",
            "--confirm-project-id", confirm_project_id,
            "--confirm-intent-sha256", confirm_intent_sha256,
        ]

    def test_retry_requires_the_explicit_flag(self):
        self.assertFalse(
            _parser().parse_args(self.arguments()).retry_failed
        )
        self.assertTrue(
            _parser().parse_args(self.arguments() + ["--retry-failed"]).retry_failed
        )

    def test_invalid_run_id_fails_before_credentials_or_network_are_constructed(self):
        arguments = self.arguments()
        arguments[1] = "../unbounded"
        stderr = io.StringIO()
        with patch("launch_gcp_run._load_token_source") as load_credentials:
            with redirect_stderr(stderr), self.assertRaises(SystemExit):
                main(arguments)
        load_credentials.assert_not_called()
        self.assertIn("bounded lab-prefixed identifier", stderr.getvalue())

    def test_confirmation_mismatch_stops_before_any_provider_runtime_is_built(self):
        ledger = _Ledger(_Snapshot())
        for override in (
            {"confirm_project_id": "another-lab-456"},
            {"confirm_intent_sha256": "b" * 64},
        ):
            stderr = io.StringIO()
            with (
                patch.object(launch_gcp_run, "_load_token_source", return_value=(object(), object())),
                patch.object(launch_gcp_run, "GcsObjectStore", return_value=object()),
                patch.object(launch_gcp_run, "RunLedger", return_value=ledger),
                patch.object(launch_gcp_run, "_build_runtime") as build_runtime,
                redirect_stderr(stderr),
            ):
                result = main(self.arguments(**override))
            self.assertEqual(result, 2)
            build_runtime.assert_not_called()
            self.assertIn("run activation stopped", stderr.getvalue())

    def test_confirmed_run_resumes_through_the_bootstrapper_and_passes_the_retry_flag(self):
        snapshot = _Snapshot()
        ledger = _Ledger(snapshot)
        captured = {}

        class _FakeBootstrapper:
            def __init__(self, ledger_argument, provider, finance):
                captured["provider"] = provider
                captured["finance"] = finance

            def run(self, run_id, **kwargs):
                captured["run"] = (run_id, kwargs)
                return _Result(ledger.snapshot)

        stdout = io.StringIO()
        with (
            patch.object(launch_gcp_run, "_load_token_source", return_value=(object(), object())),
            patch.object(launch_gcp_run, "GcsObjectStore", return_value=object()),
            patch.object(launch_gcp_run, "RunLedger", return_value=ledger),
            patch.object(
                launch_gcp_run, "_build_runtime", return_value=("provider", "finance")
            ) as build_runtime,
            patch.object(launch_gcp_run, "GCPProjectBootstrapper", _FakeBootstrapper),
            redirect_stdout(stdout),
        ):
            result = main(self.arguments() + ["--retry-failed"])

        self.assertEqual(result, 0)
        build_runtime.assert_called_once()
        self.assertEqual(
            captured["run"],
            (
                "lab-run-12345",
                {
                    "confirm_project_id": "sample-lab-123",
                    "confirm_intent_sha256": "a" * 64,
                    "retry_failed": True,
                },
            ),
        )
        receipt = json.loads(stdout.getvalue())
        self.assertEqual(receipt["run_id"], "lab-run-12345")
        self.assertEqual(receipt["status"], "ready_for_workload_provisioning")
        self.assertNotIn("credentials", receipt)


if __name__ == "__main__":
    unittest.main()
