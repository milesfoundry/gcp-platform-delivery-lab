"""Credential-free contracts for the GCP delete-only provider adapter."""

from __future__ import annotations

import json
import unittest

from gcp_cleanup_adapter import (
    CleanupAdapterError,
    GCPCleanupAdapter,
)


PROJECT = "sample-lab-123"
RUN = "lab-20261018-a1b2"
TOKEN = "ephemeral-test-token"


class FakeTokenSource:
    def access_token(self):
        return TOKEN


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body or {}

    def json(self):
        return self._body


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, *, headers, body, timeout, allow_redirects):
        self.calls.append((method, url, headers, body, timeout, allow_redirects))
        if not self.responses:
            raise AssertionError("unexpected provider request")
        return self.responses.pop(0)


def adapter(transport, *, cluster_delete_authorizer=None):
    return GCPCleanupAdapter(
        transport,
        FakeTokenSource(),
        project_id=PROJECT,
        run_id=RUN,
        cluster_delete_authorizer=cluster_delete_authorizer,
    )


class GCPCleanupAdapterTests(unittest.TestCase):
    def test_delete_network_uses_exact_compute_path_and_stable_request_id(self):
        resource_id = (
            f"https://www.googleapis.com/compute/v1/projects/{PROJECT}/"
            f"global/networks/{RUN}"
        )
        transport = FakeTransport([
            FakeResponse(200, {"name": "op-1", "status": "RUNNING", "selfLink":
                f"https://www.googleapis.com/compute/v1/projects/{PROJECT}/"
                "global/operations/op-1"})
        ])
        result = adapter(transport).submit("delete", "gcp.compute.network", resource_id, {})
        self.assertEqual(result.state, "running")
        self.assertEqual(
            result.operation_name,
            f"compute/projects/{PROJECT}/global/operations/op-1",
        )
        call = transport.calls[0]
        self.assertEqual(call[0], "DELETE")
        self.assertTrue(call[1].startswith(
            f"https://compute.googleapis.com/compute/v1/projects/{PROJECT}/global/networks/{RUN}?requestId="
        ))
        self.assertEqual(call[2]["Authorization"], f"Bearer {TOKEN}")
        self.assertFalse(call[5])

    def test_pending_compute_operation_is_not_terminal(self):
        transport = FakeTransport([FakeResponse(200, {"name": "op-1", "status": "PENDING"})])
        result = adapter(transport).poll_operation(
            f"compute/projects/{PROJECT}/global/operations/op-1"
        )
        self.assertEqual(result.state, "running")

    def test_fleet_operation_without_done_remains_pending(self):
        operation = f"gkehub-v1/projects/{PROJECT}/locations/global/operations/op-1"
        transport = FakeTransport([FakeResponse(200, {
            "name": f"projects/{PROJECT}/locations/global/operations/op-1"
        })])
        self.assertEqual(adapter(transport).poll_operation(operation).state, "running")

    def test_fleet_malformed_done_is_rejected(self):
        operation = f"gkehub-v1/projects/{PROJECT}/locations/global/operations/op-1"
        for done in (None, 0, 1, "false", "true", [], {}):
            with self.subTest(done=done):
                transport = FakeTransport([FakeResponse(200, {
                    "name": f"projects/{PROJECT}/locations/global/operations/op-1",
                    "done": done,
                })])
                with self.assertRaises(CleanupAdapterError):
                    adapter(transport).poll_operation(operation)

    def test_compute_operation_poll_is_bound_to_project(self):
        transport = FakeTransport([FakeResponse(200, {"name": "op-1", "status": "DONE"})])
        result = adapter(transport).poll_operation(
            f"compute/projects/{PROJECT}/global/operations/op-1"
        )
        self.assertEqual(result.state, "succeeded")
        self.assertEqual(
            transport.calls[0][1],
            f"https://compute.googleapis.com/compute/v1/projects/{PROJECT}/global/operations/op-1",
        )

        foreign = FakeTransport([])
        with self.assertRaisesRegex(CleanupAdapterError, "outside the run project"):
            adapter(foreign).poll_operation(
                "compute/projects/other-lab-456/global/operations/op-1"
            )
        self.assertEqual(foreign.calls, [])

    def test_gke_node_pool_delete_targets_only_declared_pool(self):
        resource_id = (
            f"projects/{PROJECT}/locations/europe-west2/clusters/{RUN}/"
            "nodePools/lab"
        )
        transport = FakeTransport([
            FakeResponse(200, {
                "name": f"projects/{PROJECT}/locations/europe-west2/operations/op-2",
                "status": "RUNNING",
                "selfLink": (
                    f"https://container.googleapis.com/v1/projects/{PROJECT}/"
                    "locations/europe-west2/operations/op-2"
                ),
            })
        ])
        result = adapter(transport).submit("delete", "gcp.gke.node_pool", resource_id, {})
        self.assertEqual(result.state, "running")
        self.assertEqual(
            transport.calls[0][1],
            f"https://container.googleapis.com/v1/{resource_id}",
        )
        self.assertEqual(
            result.operation_name,
            f"container/projects/{PROJECT}/locations/europe-west2/operations/op-2",
        )

    def test_gke_operation_poll_rejects_wrong_project_before_transport(self):
        transport = FakeTransport([])
        with self.assertRaisesRegex(CleanupAdapterError, "outside the run project"):
            adapter(transport).poll_operation(
                "container/projects/other-lab-456/locations/europe-west2/operations/op-2"
            )
        self.assertEqual(transport.calls, [])

    def test_pubsub_topic_and_subscription_delete_exact_run_project_resources(self):
        topic_id = f"projects/{PROJECT}/topics/{RUN}-topic"
        subscription_id = f"projects/{PROJECT}/subscriptions/{RUN}-subscription"
        transport = FakeTransport([FakeResponse(200), FakeResponse(200, {})])
        provider = adapter(transport)

        topic_result = provider.submit("delete", "gcp.pubsub.topic", topic_id, {})
        subscription_result = provider.submit(
            "delete", "gcp.pubsub.subscription", subscription_id, {}
        )

        self.assertEqual(topic_result.state, "succeeded")
        self.assertEqual(subscription_result.state, "succeeded")
        self.assertEqual(
            [call[1] for call in transport.calls],
            [
                f"https://pubsub.googleapis.com/v1/{topic_id}",
                f"https://pubsub.googleapis.com/v1/{subscription_id}",
            ],
        )

        foreign = FakeTransport([])
        with self.assertRaisesRegex(CleanupAdapterError, "outside the exact run project"):
            adapter(foreign).submit(
                "delete",
                "gcp.pubsub.topic",
                f"projects/other-lab-456/topics/{RUN}-topic",
                {},
            )
        self.assertEqual(foreign.calls, [])

    def test_storage_generation_delete_verifies_project_bucket_and_object_identity(self):
        resource_id = (
            f"projects/{PROJECT}/buckets/{RUN}-objects/objects/"
            "active%2Freport.json@7"
        )
        transport = FakeTransport([
            FakeResponse(200, {"projectId": PROJECT, "name": "projects/123456789"}),
            FakeResponse(200, {
                "name": f"{RUN}-objects",
                "projectNumber": "123456789",
                "location": "europe-west2",
                "softDeletePolicy": {"retentionDurationSeconds": "0"},
            }),
            FakeResponse(200, {
                "bucket": f"{RUN}-objects",
                "name": "active/report.json",
                "generation": "7",
            }),
            FakeResponse(204),
        ])
        result = adapter(transport).submit(
            "delete", "gcp.storage.object", resource_id, {}
        )

        self.assertEqual(result.state, "succeeded")
        self.assertEqual(
            [(call[0], call[1]) for call in transport.calls],
            [
                ("GET", f"https://cloudresourcemanager.googleapis.com/v3/projects/{PROJECT}"),
                ("GET", f"https://storage.googleapis.com/storage/v1/b/{RUN}-objects"),
                (
                    "GET",
                    f"https://storage.googleapis.com/storage/v1/b/{RUN}-objects/o/active%2Freport.json?generation=7",
                ),
                (
                    "DELETE",
                    f"https://storage.googleapis.com/storage/v1/b/{RUN}-objects/o/active%2Freport.json?generation=7",
                ),
            ],
        )

    def test_storage_cleanup_requires_a_v3_project_name_before_deletion(self):
        resource_id = (f"projects/{PROJECT}/buckets/{RUN}-objects/objects/"
                       "active%2Freport.json@live")
        for name in (None, 123, f"projects/{PROJECT}", "projects/0123",
                     "folders/123", "projects/123/extra", "projects/123\n"):
            with self.subTest(name=name):
                transport = FakeTransport([FakeResponse(200, {
                    "projectId": PROJECT, "name": name,
                    "projectNumber": "123456789",
                })])
                with self.assertRaises(CleanupAdapterError):
                    adapter(transport).submit(
                        "delete", "gcp.storage.object", resource_id, {}
                    )
                self.assertEqual(len(transport.calls), 1)
                self.assertEqual(transport.calls[0][0], "GET")

    def test_storage_live_delete_uses_generation_precondition(self):
        resource_id = (
            f"projects/{PROJECT}/buckets/{RUN}-objects/objects/"
            "active%2Freport.json@live"
        )
        transport = FakeTransport([
            FakeResponse(200, {"projectId": PROJECT, "name": "projects/123456789"}),
            FakeResponse(200, {
                "name": f"{RUN}-objects",
                "projectNumber": "123456789",
                "location": "EUROPE-WEST2",
                "softDeletePolicy": {"retentionDurationSeconds": "0s"},
            }),
            FakeResponse(200, {
                "bucket": f"{RUN}-objects",
                "name": "active/report.json",
                "generation": "8",
            }),
            FakeResponse(204),
        ])
        result = adapter(transport).submit(
            "delete", "gcp.storage.object", resource_id, {}
        )
        self.assertEqual(result.state, "succeeded")
        self.assertTrue(transport.calls[2][1].endswith("/o/active%2Freport.json"))
        self.assertTrue(
            transport.calls[3][1].endswith(
                "/o/active%2Freport.json?ifGenerationMatch=8"
            )
        )

    def test_storage_inspection_reconciles_exact_generation_absence(self):
        resource_id = (
            f"projects/{PROJECT}/buckets/{RUN}-objects/objects/"
            "active%2Freport.json@7"
        )
        transport = FakeTransport([
            FakeResponse(200, {"projectId": PROJECT, "name": "projects/123456789"}),
            FakeResponse(200, {
                "name": f"{RUN}-objects",
                "projectNumber": "123456789",
                "location": "europe-west2",
                "softDeletePolicy": {"retentionDurationSeconds": "0"},
            }),
            FakeResponse(404),
        ])
        result = adapter(transport).inspect_resource(
            "gcp.storage.object", resource_id
        )
        self.assertEqual(result.state, "absent")
        self.assertTrue(transport.calls[2][1].endswith("?generation=7"))

    def test_storage_live_precondition_race_is_not_reported_as_success(self):
        resource_id = (
            f"projects/{PROJECT}/buckets/{RUN}-objects/objects/report.json@live"
        )
        transport = FakeTransport([
            FakeResponse(200, {"projectId": PROJECT, "name": "projects/123456789"}),
            FakeResponse(200, {
                "name": f"{RUN}-objects",
                "projectNumber": "123456789",
                "location": "europe-west2",
                "softDeletePolicy": {"retentionDurationSeconds": "0"},
            }),
            FakeResponse(200, {
                "bucket": f"{RUN}-objects",
                "name": "report.json",
                "generation": "8",
            }),
            FakeResponse(412),
        ])
        with self.assertRaisesRegex(CleanupAdapterError, "generation changed"):
            adapter(transport).submit("delete", "gcp.storage.object", resource_id, {})

    def test_storage_refuses_bucket_from_another_project_before_object_delete(self):
        resource_id = (
            f"projects/{PROJECT}/buckets/{RUN}-objects/objects/report.json@4"
        )
        transport = FakeTransport([
            FakeResponse(200, {"projectId": PROJECT, "name": "projects/123456789"}),
            FakeResponse(200, {
                "name": f"{RUN}-objects",
                "projectNumber": "987654321",
                "location": "europe-west2",
            }),
        ])
        with self.assertRaisesRegex(CleanupAdapterError, "not owned by the exact London run project"):
            adapter(transport).submit("delete", "gcp.storage.object", resource_id, {})
        self.assertEqual([call[0] for call in transport.calls], ["GET", "GET"])

    def test_storage_refuses_bucket_with_soft_delete_retention(self):
        resource_id = (
            f"projects/{PROJECT}/buckets/{RUN}-objects/objects/report.json@4"
        )
        transport = FakeTransport([
            FakeResponse(200, {"projectId": PROJECT, "name": "projects/123456789"}),
            FakeResponse(200, {
                "name": f"{RUN}-objects",
                "projectNumber": "123456789",
                "location": "europe-west2",
                "softDeletePolicy": {"retentionDurationSeconds": "604800"},
            }),
        ])
        with self.assertRaisesRegex(CleanupAdapterError, "soft delete disabled"):
            adapter(transport).submit("delete", "gcp.storage.object", resource_id, {})
        self.assertEqual([call[0] for call in transport.calls], ["GET", "GET"])

    def test_cluster_delete_requires_exact_protection_review(self):
        resource_id = (
            f"projects/{PROJECT}/locations/europe-west2/clusters/{RUN}"
        )
        transport = FakeTransport([])
        with self.assertRaisesRegex(CleanupAdapterError, "requires a separate protection review"):
            adapter(transport).submit("delete", "gcp.gke.cluster", resource_id, {})
        self.assertEqual(transport.calls, [])

        rejected_transport = FakeTransport([])
        with self.assertRaisesRegex(CleanupAdapterError, "did not authorize this exact cluster"):
            adapter(
                rejected_transport,
                cluster_delete_authorizer=lambda exact_id: False,
            ).submit("delete", "gcp.gke.cluster", resource_id, {})
        self.assertEqual(rejected_transport.calls, [])

        approved = []
        reviewed = adapter(
            FakeTransport([FakeResponse(200, {
                "name": "op-cluster",
                "status": "RUNNING",
                "selfLink": (
                    f"https://container.googleapis.com/v1/projects/{PROJECT}/"
                    "locations/europe-west2/operations/op-cluster"
                ),
            })]),
            cluster_delete_authorizer=lambda exact_id: approved.append(exact_id) or True,
        )
        result = reviewed.submit("delete", "gcp.gke.cluster", resource_id, {})
        self.assertEqual(result.state, "running")
        self.assertEqual(approved, [resource_id])

    def test_router_nat_cleanup_uses_fingerprint_and_preserves_other_nat(self):
        router_path = f"/compute/v1/projects/{PROJECT}/regions/europe-west2/routers/{RUN}"
        resource_id = f"https://www.googleapis.com{router_path}/nats/{RUN}"
        body = {
            "fingerprint": "router-version-4",
            "nats": [
                {"name": RUN, "natIpAllocateOption": "AUTO_ONLY"},
                {"name": "keep-this-nat", "natIpAllocateOption": "AUTO_ONLY"},
            ],
        }
        transport = FakeTransport([
            FakeResponse(200, body),
            FakeResponse(200, {"name": "op-nat", "status": "DONE"}),
        ])
        result = adapter(transport).submit("delete", "gcp.compute.router_nat", resource_id, {})
        self.assertEqual(result.state, "succeeded")
        self.assertEqual([call[0] for call in transport.calls], ["GET", "PATCH"])
        patch_call = transport.calls[1]
        self.assertEqual(patch_call[1], f"https://compute.googleapis.com{router_path}")
        patch_body = json.loads(patch_call[3])
        self.assertEqual(patch_body["fingerprint"], "router-version-4")
        self.assertEqual(patch_body["nats"], [{
            "name": "keep-this-nat", "natIpAllocateOption": "AUTO_ONLY"
        }])

    def test_missing_resource_is_absent_and_unsupported_types_fail_closed(self):
        network_id = f"projects/{PROJECT}/global/networks/{RUN}"
        transport = FakeTransport([FakeResponse(404)])
        result = adapter(transport).inspect_resource("gcp.compute.network", network_id)
        self.assertEqual(result.state, "absent")

        with self.assertRaisesRegex(CleanupAdapterError, "no qualified cleanup mapping"):
            adapter(FakeTransport([])).submit(
                "delete", "gcp.storage.bucket",
                f"projects/{PROJECT}/buckets/{RUN}-bucket", {},
            )

    def test_create_and_cross_project_delete_are_rejected_without_requests(self):
        transport = FakeTransport([])
        provider = adapter(transport)
        with self.assertRaisesRegex(CleanupAdapterError, "cannot create"):
            provider.submit("create", "gcp.compute.network", "unused", {})
        with self.assertRaisesRegex(CleanupAdapterError, "outside the exact run project"):
            provider.submit(
                "delete",
                "gcp.compute.network",
                "projects/other-lab-456/global/networks/lab-foreign",
                {},
            )
        self.assertEqual(transport.calls, [])

    def test_resource_ids_reject_query_fragment_and_encoded_path_segments(self):
        transport = FakeTransport([])
        provider = adapter(transport)
        unsafe_ids = [
            f"projects/{PROJECT}/global/networks/{RUN}?alt=json",
            f"projects/{PROJECT}/global/networks/{RUN}%2Fother",
            f"https://user@compute.googleapis.com/compute/v1/projects/{PROJECT}/"
            f"global/networks/{RUN}",
            f"https://compute.googleapis.com:invalid/compute/v1/projects/{PROJECT}/"
            f"global/networks/{RUN}",
            None,
        ]
        for resource_id in unsafe_ids:
            with self.subTest(resource_id=resource_id):
                with self.assertRaises(CleanupAdapterError):
                    provider.submit("delete", "gcp.compute.network", resource_id, {})
        self.assertEqual(transport.calls, [])


if __name__ == "__main__":
    unittest.main()
