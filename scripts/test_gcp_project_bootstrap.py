"""Mocked resumable GCP project, billing, and API activation tests."""

from datetime import datetime, timedelta, timezone
import unittest

from gcp_project_bootstrap import GCPProjectBootstrapper
from gcp_project_lifecycle_adapter import BILLING_TYPE, PROJECT_TYPE, SERVICE_TYPE
from recovery_controller import ProviderReceipt
from run_contract import is_launcher_lease, launcher_lease_owner
from run_ledger import LeaseBusy, LedgerConflict, RunLedger
from test_run_contract import RUN_ID
from test_run_ledger import FakeObjectStore, current_intent, prepare_control_bootstrap


PROJECT = "sample-lab-123"


class FakeFinancePreflight:
    def __init__(self, error=None):
        self.error = error
        self.calls = []
        self.budget_missing = False

    def verify(self, manifest, *, observed_at):
        self.calls.append((manifest["run_id"], observed_at))
        if self.error:
            raise self.error

    def verify_project_budget(self, manifest, *, observed_at):
        if self.error:
            raise self.error
        if self.budget_missing:
            return None
        return {
            "project_number": "123456789012",
            "budget_name": (
                f"{manifest['finance']['billing_account_id']}/budgets/test-budget"
            ),
            "observed_at": observed_at,
            "budget_response_sha256": "a" * 64,
            "alert_receipt_sha256": "b" * 64,
            "credit_receipt_sha256": "c" * 64,
            "verified_by": "google-user-test-subject",
        }


class FakeProjectProvider:
    def __init__(self):
        self.resources = set()
        self.submit_calls = []
        self.inspect_calls = []
        self.poll_calls = []
        self.lose_project_create_response = False
        self.async_service = None
        self.async_submitted = False

    def authorize_actor(self, lease_owner, action, resource_type):
        if action == "create" and not is_launcher_lease(lease_owner):
            raise AssertionError("create operation did not use launcher lease")
        return None

    def submit(self, action, resource_type, resource_id, request):
        self.submit_calls.append((action, resource_type, resource_id, request))
        if action != "create":
            raise AssertionError("bootstrap submitted a non-create operation")
        self.resources.add((resource_type, resource_id))
        if resource_type == PROJECT_TYPE and self.lose_project_create_response:
            self.lose_project_create_response = False
            raise ConnectionError("simulated lost project-create response")
        if resource_type == SERVICE_TYPE and resource_id == self.async_service:
            self.async_submitted = True
            return ProviderReceipt("running", "a" * 64, "operations/service-1")
        return ProviderReceipt("succeeded", "b" * 64)

    def inspect_resource(self, resource_type, resource_id):
        self.inspect_calls.append((resource_type, resource_id))
        state = (
            "present" if (resource_type, resource_id) in self.resources else "absent"
        )
        return ProviderReceipt(state, "c" * 64)

    def poll_operation(self, operation_name):
        self.poll_calls.append(operation_name)
        return ProviderReceipt("succeeded", "d" * 64, operation_name)


class GCPProjectBootstrapperTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.ledger = RunLedger(FakeObjectStore(), clock=lambda: self.now)
        created = self.ledger.create(current_intent())
        leased = self.ledger.acquire_lease(
            RUN_ID,
            expected_generation=created.generation,
            owner="launcher",
            now=self.now,
        )
        prepared = prepare_control_bootstrap(self.ledger, leased, self.now)
        # Control verification completes before activation: hand the run back
        # unleased so each launch invocation takes its own acquisition.
        self.prepared = self.ledger.release_lease(
            RUN_ID,
            expected_generation=prepared.generation,
            owner=prepared.metadata["lease"]["owner"],
            now=self.now + timedelta(milliseconds=500),
        )
        self.intent_sha256 = self.prepared.metadata["intent_sha256"]
        self.provider = FakeProjectProvider()
        self.finance = FakeFinancePreflight()
        self.bootstrapper = GCPProjectBootstrapper(
            self.ledger,
            self.provider,
            self.finance,
            clock=lambda: self.now + timedelta(seconds=1),
        )

    def run_bootstrap(self, *, retry_failed=False):
        return self.bootstrapper.run(
            RUN_ID,
            confirm_project_id=PROJECT,
            confirm_intent_sha256=self.intent_sha256,
            retry_failed=retry_failed,
        )

    def test_happy_path_records_exact_project_billing_and_all_api_results(self):
        result = self.run_bootstrap()
        self.assertEqual(result.status, "ready_for_workload_provisioning")
        self.assertEqual(result.snapshot.manifest["state"], "provisioning")
        self.assertEqual(len(self.finance.calls), 1)
        self.assertEqual(
            sum(call[1] == PROJECT_TYPE for call in self.provider.submit_calls), 1
        )
        self.assertEqual(
            sum(call[1] == BILLING_TYPE for call in self.provider.submit_calls), 1
        )
        api_services = [
            call[2].rsplit("/", 1)[-1]
            for call in self.provider.submit_calls
            if call[1] == SERVICE_TYPE
        ]
        self.assertEqual(api_services, sorted(api_services))
        self.assertEqual(
            api_services,
            self.prepared.manifest["scope"]["enabled_api_services"],
        )
        stored = self.ledger.read(RUN_ID)
        self.assertIsNone(stored.metadata["lease"]["owner"])

    def test_wrong_project_or_registered_intent_confirmation_fails_before_lease(self):
        with self.assertRaisesRegex(RuntimeError, "exact run project"):
            self.bootstrapper.run(
                RUN_ID,
                confirm_project_id="another-lab-456",
                confirm_intent_sha256=self.intent_sha256,
            )
        with self.assertRaisesRegex(RuntimeError, "registered run intent"):
            self.bootstrapper.run(
                RUN_ID,
                confirm_project_id=PROJECT,
                confirm_intent_sha256="0" * 64,
            )
        self.assertEqual(self.provider.submit_calls, [])
        self.assertEqual(self.ledger.read(RUN_ID).manifest["state"], "prepared")

    def test_retry_flag_must_be_a_boolean(self):
        with self.assertRaisesRegex(RuntimeError, "explicit boolean"):
            self.bootstrapper.run(
                RUN_ID,
                confirm_project_id=PROJECT,
                confirm_intent_sha256=self.intent_sha256,
                retry_failed="yes",
            )
        self.assertEqual(self.provider.submit_calls, [])

    def test_finance_preflight_failure_prevents_even_project_inspection(self):
        self.bootstrapper.finance_preflight.error = RuntimeError("review rejected")
        with self.assertRaisesRegex(RuntimeError, "review rejected"):
            self.run_bootstrap()
        self.assertEqual(self.provider.inspect_calls, [])
        self.assertEqual(self.provider.submit_calls, [])
        self.assertEqual(self.ledger.read(RUN_ID).manifest["state"], "prepared")
        self.assertIsNone(self.ledger.read(RUN_ID).metadata["lease"]["owner"])

    def test_project_must_be_absent_at_activation_preflight(self):
        self.provider.resources.add((PROJECT_TYPE, f"projects/{PROJECT}"))
        result = self.run_bootstrap()
        self.assertEqual(result.status, "project_preflight_not_absent")
        self.assertEqual(result.snapshot.manifest["state"], "prepared")
        self.assertEqual(self.provider.submit_calls, [])

    def test_missing_run_budget_holds_before_any_run_api_is_enabled(self):
        self.finance.budget_missing = True

        waiting = self.run_bootstrap()

        self.assertEqual(
            waiting.status, "awaiting_project_budget"
        )
        self.assertEqual(waiting.snapshot.manifest["state"], "budget_verification")
        self.assertFalse(any(call[1] == SERVICE_TYPE for call in self.provider.submit_calls))
        self.assertIsNone(self.ledger.read(RUN_ID).metadata["lease"]["owner"])

    def test_lost_project_create_response_reconciles_without_duplicate_create(self):
        self.provider.lose_project_create_response = True
        uncertain = self.run_bootstrap()
        self.assertEqual(uncertain.status, "provider_response_uncertain")
        self.assertEqual(uncertain.snapshot.manifest["state"], "project_create_requested")
        self.assertEqual(len(self.provider.submit_calls), 1)

        resumed = self.run_bootstrap()
        self.assertEqual(resumed.status, "ready_for_workload_provisioning")
        self.assertEqual(
            sum(call[1] == PROJECT_TYPE for call in self.provider.submit_calls), 1
        )

    def test_interrupted_intent_without_provider_request_stays_fail_closed(self):
        # Simulate interruption after the durable intent was written but before
        # the provider applied the request: no response and no project exists.
        self.provider.lose_project_create_response = True
        first = self.run_bootstrap()
        self.assertEqual(first.status, "provider_response_uncertain")
        self.provider.resources.discard((PROJECT_TYPE, f"projects/{PROJECT}"))

        blocked = self.run_bootstrap()
        self.assertEqual(blocked.status, "provider_reconciliation_required")
        self.assertEqual(blocked.snapshot.manifest["state"], "project_create_requested")
        # The unresolved exact intent is never resubmitted, even with the retry
        # flag: the ledger contract requires operator/Codex disposition first.
        retried = self.run_bootstrap(retry_failed=True)
        self.assertEqual(retried.status, "provider_reconciliation_required")
        self.assertEqual(
            sum(call[1] == PROJECT_TYPE for call in self.provider.submit_calls), 1
        )
        attempts = [
            event["attempt"]
            for event in retried.snapshot.manifest["operations"]
            if event["kind"] == "intent" and event["resource_type"] == PROJECT_TYPE
        ]
        self.assertEqual(attempts, [1])

    def test_async_api_enablement_is_polled_on_resume_without_resubmission(self):
        service = self.prepared.manifest["scope"]["enabled_api_services"][0]
        self.provider.async_service = f"projects/{PROJECT}/services/{service}"
        waiting = self.run_bootstrap()
        self.assertEqual(waiting.status, "waiting_for_provider_operation")
        self.assertEqual(waiting.snapshot.manifest["state"], "api_enablement")
        submitted = sum(call[1] == SERVICE_TYPE for call in self.provider.submit_calls)

        resumed = self.run_bootstrap()
        self.assertEqual(resumed.status, "ready_for_workload_provisioning")
        self.assertEqual(self.provider.poll_calls, ["operations/service-1"])
        self.assertEqual(
            sum(call[1] == SERVICE_TYPE for call in self.provider.submit_calls),
            submitted + len(self.prepared.manifest["scope"]["enabled_api_services"]) - 1,
        )

    def test_failed_operation_requires_explicit_retry_review(self):
        self.provider.submit = lambda *args: ProviderReceipt("failed", "e" * 64)
        result = self.run_bootstrap()
        self.assertEqual(result.status, "provider_operation_failed")
        self.assertEqual(result.snapshot.manifest["state"], "project_create_requested")
        self.assertEqual(len(self.provider.submit_calls), 0)

    def test_repeated_acquire_for_same_acquisition_is_idempotent(self):
        owner = launcher_lease_owner("c" * 32)
        base = self.now + timedelta(seconds=2)
        current = self.ledger.read(RUN_ID)
        first = self.ledger.acquire_lease(
            RUN_ID,
            expected_generation=current.generation,
            owner=owner,
            now=base,
            ttl=timedelta(minutes=1),
        )
        again = self.ledger.acquire_lease(
            RUN_ID,
            expected_generation=current.generation,
            owner=owner,
            now=base + timedelta(seconds=5),
        )
        self.assertEqual(again.generation, first.generation)
        self.assertEqual(again.metadata["lease"]["owner"], owner)

    def test_actual_launcher_holds_exclusive_lease_during_finance_check(self):
        second_finance = FakeFinancePreflight()
        second = GCPProjectBootstrapper(
            self.ledger, self.provider, second_finance,
            clock=self.bootstrapper.clock,
        )
        original_verify = self.finance.verify

        def interleave(manifest, *, observed_at):
            original_verify(manifest, observed_at=observed_at)
            held = self.ledger.read(RUN_ID)
            with self.assertRaises(LeaseBusy):
                second.run(
                    RUN_ID, confirm_project_id=PROJECT,
                    confirm_intent_sha256=self.intent_sha256,
                )
            self.assertEqual(self.ledger.read(RUN_ID).generation, held.generation)

        self.finance.verify = interleave
        result = self.run_bootstrap()
        self.assertEqual(result.status, "ready_for_workload_provisioning")
        self.assertEqual(second_finance.calls, [])

    def test_actual_expired_launcher_finally_preserves_successor(self):
        now = [self.now + timedelta(seconds=1)]
        self.bootstrapper.clock = lambda: now[0]
        self.bootstrapper.controller.clock = lambda: now[0]
        successor = launcher_lease_owner("e" * 32)
        saved = {}

        def reclaim(manifest, *, observed_at):
            now[0] += timedelta(minutes=6)
            latest = self.ledger.read(RUN_ID)
            saved["lease"] = self.ledger.acquire_lease(
                RUN_ID, expected_generation=latest.generation,
                owner=successor, now=now[0], ttl=timedelta(minutes=5),
            )

        self.finance.verify = reclaim
        with self.assertRaises(LedgerConflict):
            self.run_bootstrap()
        stored = self.ledger.read(RUN_ID)
        self.assertEqual(stored.metadata["lease"]["owner"], successor)
        self.assertEqual(stored.generation, saved["lease"].generation)
        self.assertEqual(self.provider.submit_calls, [])

    def test_concurrent_second_launcher_is_refused_before_provider_work(self):
        owner_a = launcher_lease_owner("a" * 32)
        base = self.now + timedelta(seconds=2)
        current = self.ledger.read(RUN_ID)
        held = self.ledger.acquire_lease(
            RUN_ID,
            expected_generation=current.generation,
            owner=owner_a,
            now=base,
            ttl=timedelta(minutes=5),
        )
        second = GCPProjectBootstrapper(
            self.ledger,
            self.provider,
            self.finance,
            clock=lambda: base + timedelta(seconds=1),
            acquisition_id_factory=lambda: "b" * 32,
        )
        with self.assertRaisesRegex(LedgerConflict, "unexpired owner"):
            second.run(
                RUN_ID,
                confirm_project_id=PROJECT,
                confirm_intent_sha256=self.intent_sha256,
            )
        self.assertEqual(self.provider.submit_calls, [])
        stored = self.ledger.read(RUN_ID)
        self.assertEqual(stored.metadata["lease"]["owner"], owner_a)
        self.assertEqual(stored.generation, held.generation)

    def test_expired_launcher_cannot_release_or_advance_successor(self):
        owner_a = launcher_lease_owner("a" * 32)
        owner_b = launcher_lease_owner("b" * 32)
        base = self.now + timedelta(seconds=2)
        current = self.ledger.read(RUN_ID)
        self.ledger.acquire_lease(
            RUN_ID,
            expected_generation=current.generation,
            owner=owner_a,
            now=base,
            ttl=timedelta(minutes=1),
        )
        later = base + timedelta(minutes=2)
        reclaimed = self.ledger.acquire_lease(
            RUN_ID,
            expected_generation=self.ledger.read(RUN_ID).generation,
            owner=owner_b,
            now=later,
            ttl=timedelta(minutes=5),
        )
        self.assertEqual(reclaimed.metadata["lease"]["owner"], owner_b)
        with self.assertRaisesRegex(LedgerConflict, "current lease owner"):
            self.ledger.release_lease(
                RUN_ID,
                expected_generation=reclaimed.generation,
                owner=owner_a,
                now=later,
            )
        with self.assertRaisesRegex(LedgerConflict, "current lease owner"):
            self.ledger.heartbeat(
                RUN_ID,
                expected_generation=reclaimed.generation,
                owner=owner_a,
                now=later,
            )
        stored = self.ledger.read(RUN_ID)
        self.assertEqual(stored.metadata["lease"]["owner"], owner_b)


if __name__ == "__main__":
    unittest.main()
