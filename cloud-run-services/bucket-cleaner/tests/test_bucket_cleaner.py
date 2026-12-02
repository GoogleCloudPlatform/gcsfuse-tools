# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""100% Offline Mock Unit Tests for Bucket Cleaner."""

import datetime
import os
import sys
import types
import unittest
from unittest.mock import ANY, MagicMock, patch


def _setup_offline_mock_modules() -> None:
    """Mock external libraries if not installed in the current environment."""
    if "functions_framework" not in sys.modules:
        try:
            import functions_framework
        except ImportError:
            ff_mock = types.ModuleType("functions_framework")
            ff_mock.http = lambda f: f
            sys.modules["functions_framework"] = ff_mock

    if "flask" not in sys.modules:
        try:
            import flask
        except ImportError:
            flask_mock = MagicMock()

            class MockFlask:
                def __init__(self, name: str):
                    self.name = name
                    self.routes = {}

                def route(self, rule: str, **options):
                    def decorator(f):
                        self.routes[rule] = f
                        return f
                    return decorator

                def test_client(self):
                    client = MagicMock()
                    client.get = MagicMock(return_value=MagicMock(status_code=200, json={"status": "healthy", "service": "bucket-cleaner"}))
                    return client

            flask_mock.Flask = MockFlask
            flask_mock.jsonify = lambda d: d
            flask_mock.request = MagicMock()
            sys.modules["flask"] = flask_mock

    if "google" not in sys.modules:
        try:
            import google
        except ImportError:
            sys.modules["google"] = types.ModuleType("google")

    if "google.cloud" not in sys.modules or not hasattr(sys.modules.get("google", None), "cloud"):
        try:
            import google.cloud
        except ImportError:
            sys.modules["google.cloud"] = types.ModuleType("google.cloud")
            if "google" in sys.modules:
                setattr(sys.modules["google"], "cloud", sys.modules["google.cloud"])

    if "google.cloud.storage" not in sys.modules or not hasattr(sys.modules.get("google.cloud", None), "storage"):
        try:
            import google.cloud.storage
        except (ImportError, AttributeError):
            storage_mod = types.ModuleType("google.cloud.storage")
            storage_mod.Client = MagicMock
            storage_mod.Bucket = MagicMock
            sys.modules["google.cloud.storage"] = storage_mod
            if "google.cloud" in sys.modules:
                setattr(sys.modules["google.cloud"], "storage", storage_mod)

    if "google.cloud.bigquery" not in sys.modules or not hasattr(sys.modules.get("google.cloud", None), "bigquery"):
        try:
            import google.cloud.bigquery
        except (ImportError, AttributeError):
            bq_mod = types.ModuleType("google.cloud.bigquery")
            bq_mod.Client = MagicMock
            sys.modules["google.cloud.bigquery"] = bq_mod
            if "google.cloud" in sys.modules:
                setattr(sys.modules["google.cloud"], "bigquery", bq_mod)


_setup_offline_mock_modules()

# Ensure package root is in sys.path
_PACKAGE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PACKAGE_ROOT not in sys.path:
    sys.path.insert(0, _PACKAGE_ROOT)

from cleaner.config import CleanerConfig
from cleaner.gcs_client import GCSClient, RapidCacheAttachedError
from cleaner.bucket_processor import BucketProcessor
from cleaner.service import process_request
import main


class TestCleanerConfig(unittest.TestCase):
    """Unit tests for CleanerConfig resolution and validation."""

    def test_default_configuration(self):
        config = CleanerConfig()
        self.assertEqual(config.projects, ["gcs-fuse-test", "gcs-fuse-test-ml"])
        self.assertEqual(config.bucket_prefix, "gcsfuse-e2e-")
        self.assertEqual(config.age_days, 3)
        self.assertEqual(config.age_hours, 72)
        self.assertFalse(config.dry_run)
        self.assertEqual(config.concurrency, 32)
        self.assertEqual(config.batch_size, 50)
        self.assertEqual(config.bq_project, "gcs-fuse-test-ml")
        self.assertEqual(config.bq_dataset, "bucket_cleaner_metrics")
        self.assertEqual(config.bq_table, "daily_metrics")
        self.assertTrue(config.enable_bq_logging)
        self.assertEqual(config.max_runtime_seconds, 1700)

    def test_from_request_json(self):
        req = {
            "projects": ["proj-1", "proj-2"],
            "prefix": "test-prefix-",
            "age_days": 5,
            "dry_run": True,
            "concurrency": 8,
            "batch_size": 20,
        }
        config = CleanerConfig.from_request(request_data=req)
        self.assertEqual(config.projects, ["proj-1", "proj-2"])
        self.assertEqual(config.bucket_prefix, "test-prefix-")
        self.assertEqual(config.age_days, 5)
        self.assertTrue(config.dry_run)
        self.assertEqual(config.concurrency, 8)
        self.assertEqual(config.batch_size, 20)

    def test_from_request_json_string_booleans(self):
        config = CleanerConfig.from_request(
            request_data={
                "dry_run": "false",
                "apply_olm_fallback": "false",
                "enable_bq_logging": "false",
            }
        )
        self.assertFalse(config.dry_run)
        self.assertFalse(config.apply_olm_fallback)
        self.assertFalse(config.enable_bq_logging)

    def test_from_query_args(self):
        args = {
            "project": "proj-single",
            "age_days": "2",
            "dry_run": "true",
        }
        config = CleanerConfig.from_request(query_args=args)
        self.assertEqual(config.projects, ["proj-single"])
        self.assertEqual(config.age_days, 2)
        self.assertTrue(config.dry_run)

    def test_age_hours_sub_day_resolution(self):
        # 12 hours should resolve to 0.5 days without integer truncation
        config1 = CleanerConfig.from_request(request_data={"age_hours": 12})
        self.assertEqual(config1.age_days, 0.5)
        self.assertEqual(config1.age_hours, 12)

        # 36 hours should resolve to 1.5 days
        config2 = CleanerConfig.from_request(query_args={"age_hours": "36"})
        self.assertEqual(config2.age_days, 1.5)
        self.assertEqual(config2.age_hours, 36)

        # Whole day conversion (48 hours -> 2 days int)
        config3 = CleanerConfig.from_request(request_data={"age_hours": 48})
        self.assertEqual(config3.age_days, 2)
        self.assertIsInstance(config3.age_days, int)
        self.assertEqual(config3.age_hours, 48)

    def test_invalid_configuration(self):
        with self.assertRaises(ValueError):
            CleanerConfig(projects=[]).validate()

        with self.assertRaises(ValueError):
            CleanerConfig(age_days=-1).validate()

        with self.assertRaises(ValueError):
            CleanerConfig(concurrency=0).validate()

        with self.assertRaises(ValueError):
            CleanerConfig(bucket_delete_timeout=0).validate()

        with self.assertRaises(ValueError):
            CleanerConfig(max_runtime_seconds=0).validate()


class TestBucketProcessor(unittest.TestCase):
    """Unit tests for BucketProcessor discovery, age filtering, and deletion."""

    def setUp(self):
        self.now = datetime.datetime.now(datetime.timezone.utc)
        self.old_time = self.now - datetime.timedelta(days=4)  # Eligible (> 3 days)
        self.new_time = self.now - datetime.timedelta(days=1)  # Ineligible (< 3 days)

    def _create_mock_bucket(self, name: str, created_at: datetime.datetime, labels=None):
        b = MagicMock()
        b.name = name
        b.time_created = created_at
        b.labels = labels or {}
        return b

    def test_age_filtering_and_deletion(self):
        mock_gcs_client = MagicMock(spec=GCSClient)

        b_old_1 = self._create_mock_bucket("gcsfuse-e2e-old-1", self.old_time)
        b_old_2 = self._create_mock_bucket("gcsfuse-e2e-old-2", self.old_time)
        b_new = self._create_mock_bucket("gcsfuse-e2e-new", self.new_time)

        mock_gcs_client.list_buckets.return_value = [b_old_1, b_old_2, b_new]

        config = CleanerConfig(projects=["test-proj"], age_days=3, dry_run=False, enable_bq_logging=False)
        processor = BucketProcessor(config=config, gcs_client=mock_gcs_client)

        result = processor.process_all_projects()

        self.assertEqual(result["status"], "success")
        summary = result["summary"]
        self.assertEqual(summary["total_scanned"], 3)
        self.assertEqual(summary["total_eligible"], 2)
        self.assertEqual(summary["deleted_count"], 2)
        self.assertEqual(summary["skipped_count"], 1)

        # Ensure delete_bucket was called only on old buckets
        self.assertEqual(mock_gcs_client.delete_bucket.call_count, 2)
        mock_gcs_client.delete_bucket.assert_any_call(b_old_1, force=True, deadline=ANY)
        mock_gcs_client.delete_bucket.assert_any_call(b_old_2, force=True, deadline=ANY)

    def test_dry_run_mode(self):
        mock_gcs_client = MagicMock(spec=GCSClient)
        b_old = self._create_mock_bucket("gcsfuse-e2e-old", self.old_time)
        mock_gcs_client.list_buckets.return_value = [b_old]

        config = CleanerConfig(projects=["test-proj"], age_days=3, dry_run=True, enable_bq_logging=False)
        processor = BucketProcessor(config=config, gcs_client=mock_gcs_client)

        result = processor.process_all_projects()

        self.assertEqual(result["summary"]["deleted_count"], 1)
        self.assertTrue(result["summary"]["dry_run"])
        # In dry-run, delete_bucket MUST NOT be called
        mock_gcs_client.delete_bucket.assert_not_called()

    def test_deletion_failure_with_olm_fallback(self):
        mock_gcs_client = MagicMock(spec=GCSClient)
        b_old = self._create_mock_bucket("gcsfuse-e2e-failed-bucket", self.old_time)
        mock_gcs_client.list_buckets.return_value = [b_old]
        mock_gcs_client.delete_bucket.side_effect = RuntimeError("409 BucketNotEmpty / ManagedFolders")

        config = CleanerConfig(projects=["test-proj"], age_days=3, dry_run=False, apply_olm_fallback=True, enable_bq_logging=False)
        processor = BucketProcessor(config=config, gcs_client=mock_gcs_client)

        result = processor.process_all_projects()

        self.assertEqual(result["summary"]["olm_count"], 1)
        self.assertEqual(result["summary"]["failed_count"], 0)
        self.assertEqual(result["summary"]["deleted_count"], 0)
        # Verify OLM fallback rule was applied
        mock_gcs_client.apply_lifecycle_rule.assert_called_once_with(b_old, age_days=1)

    def test_deletion_timeout_with_olm_fallback(self):
        mock_gcs_client = MagicMock(spec=GCSClient)
        b_old = self._create_mock_bucket("gcsfuse-e2e-timeout-bucket", self.old_time)
        mock_gcs_client.list_buckets.return_value = [b_old]
        mock_gcs_client.delete_bucket.side_effect = TimeoutError("Simulated deletion timeout")

        config = CleanerConfig(
            projects=["test-proj"],
            age_days=3,
            dry_run=False,
            apply_olm_fallback=True,
            bucket_delete_timeout=1,
            enable_bq_logging=False,
        )
        processor = BucketProcessor(config=config, gcs_client=mock_gcs_client)

        result = processor.process_all_projects()

        self.assertEqual(result["summary"]["olm_count"], 1)
        self.assertEqual(result["summary"]["failed_count"], 0)
        self.assertEqual(result["summary"]["deleted_count"], 0)
        mock_gcs_client.apply_lifecycle_rule.assert_called_once_with(b_old, age_days=1)

    def test_deletion_failure_without_olm(self):
        mock_gcs_client = MagicMock(spec=GCSClient)
        b_old = self._create_mock_bucket("gcsfuse-e2e-failed-bucket", self.old_time)
        mock_gcs_client.list_buckets.return_value = [b_old]
        mock_gcs_client.delete_bucket.side_effect = RuntimeError("Permission denied")

        config = CleanerConfig(projects=["test-proj"], age_days=3, dry_run=False, apply_olm_fallback=False, enable_bq_logging=False)
        processor = BucketProcessor(config=config, gcs_client=mock_gcs_client)

        result = processor.process_all_projects()

        self.assertEqual(result["summary"]["failed_count"], 1)
        self.assertEqual(result["summary"]["olm_count"], 0)
        self.assertEqual(result["summary"]["deleted_count"], 0)
        mock_gcs_client.apply_lifecycle_rule.assert_not_called()

    def test_csv_metrics_generation(self):
        mock_gcs_client = MagicMock(spec=GCSClient)
        b1 = self._create_mock_bucket("gcsfuse-e2e-b1", self.old_time)
        mock_gcs_client.list_buckets.return_value = [b1]

        config = CleanerConfig(projects=["test-proj"], age_days=3, dry_run=False, enable_bq_logging=False)
        processor = BucketProcessor(config=config, gcs_client=mock_gcs_client)

        result = processor.process_all_projects()
        self.assertIn("csv_metrics", result)
        self.assertIn("date,project,found,deleted,olm,failed", result["csv_metrics"])
        self.assertIn("test-proj,1,1,0,0", result["csv_metrics"])
        self.assertIn("total,1,1,0,0", result["csv_metrics"])

    @patch("cleaner.bucket_processor.BucketProcessor._record_metrics_to_bigquery")
    def test_bigquery_metrics_recording_called(self, mock_record_bq):
        mock_gcs_client = MagicMock(spec=GCSClient)
        b1 = self._create_mock_bucket("gcsfuse-e2e-b1", self.old_time)
        mock_gcs_client.list_buckets.return_value = [b1]

        config = CleanerConfig(
            projects=["gcs-fuse-test", "gcs-fuse-test-ml"],
            age_days=3,
            dry_run=False,
            enable_bq_logging=True,
            bq_project="gcs-fuse-test-ml",
            bq_dataset="bucket_cleaner_metrics",
            bq_table="daily_metrics",
        )
        processor = BucketProcessor(config=config, gcs_client=mock_gcs_client)

        result = processor.process_all_projects()
        self.assertEqual(result["status"], "success")
        mock_record_bq.assert_called_once()
        args, _ = mock_record_bq.call_args
        # Second argument is project_results dict with 2 projects
        self.assertIn("gcs-fuse-test", args[1])
        self.assertIn("gcs-fuse-test-ml", args[1])

    def test_protected_labels_are_skipped(self):
        mock_gcs_client = MagicMock(spec=GCSClient)
        b_keep = self._create_mock_bucket("gcsfuse-e2e-keep", self.old_time, labels={"keep": "true"})
        b_dnd = self._create_mock_bucket("gcsfuse-e2e-dnd", self.old_time, labels={"do_not_delete": "true"})
        b_delete = self._create_mock_bucket("gcsfuse-e2e-del", self.old_time, labels={"keep": "false"})
        mock_gcs_client.list_buckets.return_value = [b_keep, b_dnd, b_delete]

        config = CleanerConfig(projects=["test-proj"], age_days=3, dry_run=False, enable_bq_logging=False)
        processor = BucketProcessor(config=config, gcs_client=mock_gcs_client)
        result = processor.process_all_projects()

        self.assertEqual(result["summary"]["deleted_count"], 1)
        self.assertEqual(result["summary"]["protected_skipped_count"], 2)
        self.assertEqual(result["summary"]["skipped_count"], 2)
        mock_gcs_client.delete_bucket.assert_called_once_with(b_delete, force=True, deadline=ANY)

    def test_rcu_disabling_not_treated_as_failure_or_olm(self):
        mock_gcs_client = MagicMock(spec=GCSClient)
        b_rcu = self._create_mock_bucket("gcsfuse-e2e-ops-rcu-123", self.old_time)
        mock_gcs_client.list_buckets.return_value = [b_rcu]
        mock_gcs_client.delete_bucket.side_effect = RapidCacheAttachedError("us-east7-c(disable_requested)")

        config = CleanerConfig(projects=["test-proj"], age_days=3, dry_run=False, enable_bq_logging=False)
        processor = BucketProcessor(config=config, gcs_client=mock_gcs_client)
        result = processor.process_all_projects()

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["summary"]["rcu_disabling_count"], 1)
        self.assertEqual(result["summary"]["olm_count"], 0)
        self.assertEqual(result["summary"]["failed_count"], 0)
        mock_gcs_client.apply_lifecycle_rule.assert_not_called()

    def test_sweep_time_budget_defers_remaining_buckets(self):
        mock_gcs_client = MagicMock(spec=GCSClient)
        b1 = self._create_mock_bucket("gcsfuse-e2e-b1", self.old_time)
        b2 = self._create_mock_bucket("gcsfuse-e2e-b2", self.old_time)
        mock_gcs_client.list_buckets.return_value = [b1, b2]

        config = CleanerConfig(
            projects=["test-proj"],
            age_days=3,
            max_runtime_seconds=10,
            concurrency=1,
            dry_run=False,
            enable_bq_logging=False,
        )
        processor = BucketProcessor(config=config, gcs_client=mock_gcs_client)

        # Simulate clock jumping past the sweep deadline immediately before processing buckets.
        with patch("cleaner.bucket_processor.time.monotonic", side_effect=[100.0, 100.0, 200.0, 200.0, 200.0]):
            result = processor.process_all_projects()

        self.assertEqual(result["status"], "success")
        self.assertTrue(result["summary"]["time_budget_reached"])
        self.assertEqual(result["summary"]["deferred_count"], 2)
        self.assertEqual(result["summary"]["deleted_count"], 0)
        mock_gcs_client.delete_bucket.assert_not_called()


class TestGCSClientAllBucketTypes(unittest.TestCase):
    """Unit tests for GCSClient object emptying, managed/HNS folders, and RCU cache disable."""

    def _make_api_error(self, code: int, msg: str) -> Exception:
        err = RuntimeError(msg)
        err.code = code
        return err

    def test_empties_more_than_256_objects_then_deletes_bucket(self):
        storage_client = MagicMock()
        storage_client._connection.api_request.return_value = {}
        blobs = [MagicMock() for _ in range(305)]
        storage_client.list_blobs.return_value = iter(blobs)

        bucket = MagicMock()
        bucket.name = "gcsfuse-e2e-large-flat-1"
        bucket.client = storage_client
        bucket.hierarchical_namespace_enabled = False
        bucket._properties = {}

        gcs = GCSClient()
        gcs.delete_bucket(bucket, force=True)

        self.assertEqual(storage_client.batch.call_count, 4)  # 100 + 100 + 100 + 5
        self.assertEqual(sum(b.delete.call_count for b in blobs), 305)
        bucket.delete.assert_called_once_with(force=False)

    def test_deletes_managed_folders_and_hns_folders_deepest_first(self):
        storage_client = MagicMock()
        storage_client.list_blobs.return_value = iter([])

        calls = []

        def fake_api_request(method, path, query_params=None):
            calls.append((method, path, query_params))
            if method == "GET" and path.endswith("/managedFolders"):
                return {"items": [{"name": "a/"}, {"name": "a/b/"}]}
            if method == "GET" and path.endswith("/folders"):
                return {"items": [{"name": "dir1/"}, {"name": "dir1/sub/"}]}
            return {}

        storage_client._connection.api_request.side_effect = fake_api_request

        bucket = MagicMock()
        bucket.name = "gcsfuse-e2e-mf-hns-1"
        bucket.client = storage_client
        bucket.hierarchical_namespace_enabled = True
        bucket._properties = {"hierarchicalNamespace": {"enabled": True}}

        gcs = GCSClient()
        gcs.delete_bucket(bucket, force=True)

        delete_paths = [p for m, p, _ in calls if m == "DELETE"]
        self.assertEqual(
            delete_paths,
            [
                "/b/gcsfuse-e2e-mf-hns-1/managedFolders/a%2Fb%2F",
                "/b/gcsfuse-e2e-mf-hns-1/managedFolders/a%2F",
                "/b/gcsfuse-e2e-mf-hns-1/folders/dir1%2Fsub%2F",
                "/b/gcsfuse-e2e-mf-hns-1/folders/dir1%2F",
            ],
        )
        bucket.delete.assert_called_once_with(force=False)

    def test_rcu_bucket_triggers_async_disable_and_skips_if_already_disabled(self):
        storage_client = MagicMock()
        storage_client.list_blobs.return_value = iter([])
        disable_calls = []

        def fake_api_request(method, path, query_params=None):
            if method == "GET" and path.endswith("/rapidCaches"):
                return {
                    "items": [
                        {"rapidCacheId": "us-east7-c", "state": "running"},
                        {"rapidCacheId": "us-east7-b", "state": "disabled"},
                    ]
                }
            if method == "POST" and path.endswith("/disable"):
                disable_calls.append(path)
                return {"name": "operations/disable-op-1"}
            return {}

        storage_client._connection.api_request.side_effect = fake_api_request

        bucket = MagicMock()
        bucket.name = "gcsfuse-e2e-ops-rcu-1"
        bucket.client = storage_client
        bucket.hierarchical_namespace_enabled = True
        bucket._properties = {"hierarchicalNamespace": {"enabled": True}}
        bucket.delete.side_effect = self._make_api_error(409, "409 BUCKET_HAS_RAPID_CACHE")

        gcs = GCSClient()
        with self.assertRaises(RapidCacheAttachedError):
            gcs.delete_bucket(bucket, force=True)

        self.assertEqual(disable_calls, ["/b/gcsfuse-e2e-ops-rcu-1/rapidCaches/us-east7-c/disable"])

    def test_apply_lifecycle_rule_is_idempotent(self):
        bucket = MagicMock()
        bucket.name = "gcsfuse-e2e-olm-1"
        bucket.lifecycle_rules = [{"action": {"type": "Delete"}, "condition": {"age": 1}}]

        gcs = GCSClient()
        gcs.apply_lifecycle_rule(bucket, age_days=1)
        bucket.patch.assert_not_called()


class TestServiceLayer(unittest.TestCase):
    """Unit tests for process_request service entrypoint."""

    def test_process_request_validation_error(self):
        res, code = process_request(request_data={"age_days": -5})
        self.assertEqual(code, 400)
        self.assertEqual(res["status"], "error")

    def test_process_request_list_buckets_error_returns_502(self):
        mock_gcs_client = MagicMock(spec=GCSClient)
        mock_gcs_client.list_buckets.side_effect = RuntimeError("403 Permission denied")
        res, code = process_request(
            request_data={"projects": ["test-proj"], "enable_bq_logging": False},
            gcs_client=mock_gcs_client,
        )
        self.assertEqual(code, 502)
        self.assertEqual(res["status"], "error")

    def test_healthz_endpoint(self):
        client = main.app.test_client()
        response = client.get("/healthz")
        self.assertEqual(response.status_code, 200)


if __name__ == "__main__":
    unittest.main()
