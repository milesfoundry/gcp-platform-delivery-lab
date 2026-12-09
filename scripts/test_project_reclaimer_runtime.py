"""Runtime composition tests for one GCS and provider caller identity."""

import inspect
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from gcp_project_lifecycle_adapter import GCPProjectLifecycleAdapter
from gcp_token_identity import CloudRunServiceAccountTokenSource
from project_reclaimer_runtime import (
    ProjectReclaimerConfig,
    build_cloud_run_project_reclaimer_runtime,
    build_project_reclaimer_runtime,
)
from recovery_controller import RecoveryController
from run_ledger import GcsObjectStore


def _assert_call_binds(mock, target):
    """Recorded composition arguments must bind to the real merged signature.

    The Cloud SDKs are optional and not installed in the offline environment,
    so the real adapters cannot be constructed here. Binding the recorded
    arguments still detects a renamed or removed parameter in the adapters the
    runtime composes, which mocked calls alone would miss.
    """
    args, kwargs = mock.call_args
    inspect.signature(target).bind(None, *args, **kwargs)


class ProjectReclaimerRuntimeTests(unittest.TestCase):
    def test_runtime_passes_one_token_and_identity_transport_to_both_adapters(self):
        config = ProjectReclaimerConfig(
            ledger_bucket_name="private-ledger",
            ledger_project_id="recovery-project-123",
            project_id="portfolio-lab-12345",
            run_id="lab-run-123",
            parent="folders/123456",
            billing_account_name="billingAccounts/ABCDEF-123456-GHIJKL",
            enabled_services=("compute.googleapis.com",),
            expected_email="project-reclaimer@example.com",
            expected_auditor_id="google-user-12345678901234567890",
        )
        token_source = object()
        transport = object()
        identity_transport = object()
        clock = object()
        store = object()
        ledger = object()
        provider = object()
        controller = object()

        with (
            patch("project_reclaimer_runtime.GcsObjectStore", return_value=store) as make_store,
            patch("project_reclaimer_runtime.RunLedger", return_value=ledger) as make_ledger,
            patch(
                "project_reclaimer_runtime.GCPProjectLifecycleAdapter",
                return_value=provider,
            ) as make_provider,
            patch(
                "project_reclaimer_runtime.RecoveryController",
                return_value=controller,
            ) as make_controller,
        ):
            runtime = build_project_reclaimer_runtime(
                config,
                token_source=token_source,
                transport=transport,
                identity_transport=identity_transport,
                clock=clock,
            )

        make_store.assert_called_once_with(
            "private-ledger",
            project_id="recovery-project-123",
            token_source=token_source,
            identity_transport=identity_transport,
            expected_email="project-reclaimer@example.com",
            expected_auditor_id="google-user-12345678901234567890",
        )
        make_ledger.assert_called_once_with(store, clock=clock)
        make_provider.assert_called_once_with(
            transport,
            token_source,
            project_id="portfolio-lab-12345",
            run_id="lab-run-123",
            parent="folders/123456",
            billing_account_name="billingAccounts/ABCDEF-123456-GHIJKL",
            enabled_services=["compute.googleapis.com"],
            identity_transport=identity_transport,
            project_reclaimer_email="project-reclaimer@example.com",
            project_reclaimer_auditor_id="google-user-12345678901234567890",
        )
        make_controller.assert_called_once_with(ledger, provider, clock=clock)
        self.assertIs(runtime.controller, controller)
        self.assertIs(runtime.ledger, ledger)
        self.assertIs(runtime.provider, provider)
        _assert_call_binds(make_store, GcsObjectStore.__init__)
        _assert_call_binds(make_provider, GCPProjectLifecycleAdapter.__init__)
        _assert_call_binds(make_controller, RecoveryController.__init__)

    def test_metadata_source_defers_sdk_requests_until_token_refresh(self):
        calls = []
        email = "janitor@recovery-project.iam.gserviceaccount.com"
        subject = "12345678901234567890"
        audience = "portfolio-reclaimer-v1"

        def request(phase):
            calls.append(phase)

        class AccessCredentials:
            service_account_email = email
            token = None

            def __init__(self, **kwargs):
                pass

            def refresh(self, active_request):
                active_request("access-refresh")
                self.token = "api-token"

        class IdentityCredentials:
            token = None

            def __init__(self, request, **kwargs):
                # google-auth2.62.0 performs this read if request is supplied.
                if request is not None:
                    request("constructor-metadata-read")

            def refresh(self, active_request):
                active_request("identity-refresh")
                self.token = "identity-token"

        claims = {
            "iss": "https://accounts.google.com", "aud": audience,
            "email": email, "email_verified": True,
            "sub": subject, "azp": subject, "exp": 4_000_000_000,
        }
        modules = {
            "google.auth.compute_engine": SimpleNamespace(
                Credentials=AccessCredentials, IDTokenCredentials=IdentityCredentials
            ),
            "google.oauth2": SimpleNamespace(
                id_token=SimpleNamespace(verify_token=lambda *a, **kw: claims)
            ),
        }
        with patch.dict(sys.modules, modules):
            source = CloudRunServiceAccountTokenSource.from_metadata_server(
                request=request, expected_email=email,
                expected_subject=subject, audience=audience,
            )
            self.assertEqual(calls, [])
            token = source.access_token()
            self.assertEqual(calls, ["access-refresh", "identity-refresh"])
            self.assertEqual(source.verify_principal(token).email, email)

    def test_cloud_run_runtime_constructs_one_metadata_identity_source(self):
        config = ProjectReclaimerConfig(
            ledger_bucket_name="private-ledger",
            ledger_project_id="recovery-project-123",
            project_id="portfolio-lab-12345",
            run_id="lab-run-123",
            parent="folders/123456",
            billing_account_name="billingAccounts/ABCDEF-123456-GHIJKL",
            enabled_services=("compute.googleapis.com",),
            expected_email="janitor@recovery-project.iam.gserviceaccount.com",
            expected_auditor_id="google-service-account-12345678901234567890",
            identity_audience="portfolio-reclaimer-v1",
        )
        token_source = object()
        request = object()
        transport = object()
        store, ledger, provider, controller = object(), object(), object(), object()
        with (
            patch(
                "project_reclaimer_runtime.CloudRunServiceAccountTokenSource.from_metadata_server",
                return_value=token_source,
            ) as make_source,
            patch("project_reclaimer_runtime.GcsObjectStore", return_value=store) as make_store,
            patch("project_reclaimer_runtime.RunLedger", return_value=ledger) as make_ledger,
            patch(
                "project_reclaimer_runtime.GCPProjectLifecycleAdapter",
                return_value=provider,
            ) as make_provider,
            patch(
                "project_reclaimer_runtime.RecoveryController",
                return_value=controller,
            ) as make_controller,
        ):
            runtime = build_cloud_run_project_reclaimer_runtime(
                config, transport=transport, request=request
            )

        make_source.assert_called_once_with(
            request=request,
            expected_email=config.expected_email,
            expected_subject="12345678901234567890",
            audience="portfolio-reclaimer-v1",
        )
        make_store.assert_called_once_with(
            "private-ledger",
            project_id="recovery-project-123",
            token_source=token_source,
            identity_transport=None,
            expected_email=config.expected_email,
            expected_auditor_id=config.expected_auditor_id,
        )
        make_provider.assert_called_once_with(
            transport,
            token_source,
            project_id="portfolio-lab-12345",
            run_id="lab-run-123",
            parent="folders/123456",
            billing_account_name="billingAccounts/ABCDEF-123456-GHIJKL",
            enabled_services=["compute.googleapis.com"],
            identity_transport=None,
            project_reclaimer_email=config.expected_email,
            project_reclaimer_auditor_id=config.expected_auditor_id,
        )
        make_ledger.assert_called_once_with(store, clock=None)
        make_controller.assert_called_once_with(ledger, provider, clock=None)
        self.assertIs(runtime.controller, controller)
        _assert_call_binds(make_store, GcsObjectStore.__init__)
        _assert_call_binds(make_provider, GCPProjectLifecycleAdapter.__init__)
        _assert_call_binds(make_controller, RecoveryController.__init__)
        source_args, source_kwargs = make_source.call_args
        self.assertEqual(source_args, ())
        inspect.signature(
            CloudRunServiceAccountTokenSource.from_metadata_server
        ).bind(**source_kwargs)


if __name__ == "__main__":
    unittest.main()
