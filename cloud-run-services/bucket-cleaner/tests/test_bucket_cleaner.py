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
import itertools
import os
import sys
import time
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
from cleaner.gcs_client import (
    BucketDeleteDeferredError,
    EmptyingTimeoutError,
    GCSClient,
    RapidCacheAttachedError,
)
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
            "prefix": "gcsfuse-e2e-operations-",
            "age_days": 5,
            "dry_run": True,
            "concurrency": 8,
            "batch_size": 20,
        }
        config = CleanerConfig.from_request(request_data=req)
        self.assertEqual(config.projects, ["proj-1", "proj-2"])
        self.assertEqual(config.bucket_prefix, "gcsfuse-e2e-operations-")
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
            "age_days": "4",
            "dry_run": "true",
        }
        config = CleanerConfig.from_request(query_args=args)
        self.assertEqual(config.projects, ["proj-single"])
        self.assertEqual(config.age_days, 4)
        self.assertTrue(config.dry_run)

    def test_age_hours_resolution_and_three_day_minimum(self):
        # Anything younger than 3 days is rejected so running e2e jobs never lose their buckets.
        for hours in (12, 48):
            with self.assertRaises(ValueError):
                CleanerConfig.from_request(request_data={"age_hours": hours})

        # 84 hours should resolve to 3.5 days without integer truncation
        config2 = CleanerConfig.from_request(query_args={"age_hours": "84"})
        self.assertEqual(config2.age_days, 3.5)
        self.assertEqual(config2.age_hours, 84)

        # Whole day conversion (72 hours -> 3 days int)
        config3 = CleanerConfig.from_request(request_data={"age_hours": 72})
        self.assertEqual(config3.age_days, 3)
        self.assertIsInstance(config3.age_days, int)
        self.assertEqual(config3.age_hours, 72)

    def test_prefix_must_stay_within_gcsfuse_e2e(self):
        for prefix in ("gcs", "gcsfuse-", "other-team-", "gcsfuse-e2e"):
            with self.assertRaises(ValueError):
                CleanerConfig.from_request(request_data={"bucket_prefix": prefix})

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

        with self.assertRaises(ValueError):
            CleanerConfig(bucket_delete_interval_seconds=-1).validate()

    def test_bucket_delete_interval_resolution(self):
        self.assertEqual(CleanerConfig().bucket_delete_interval_seconds, 2.0)
        config = CleanerConfig.from_request(request_data={"bucket_delete_interval_seconds": "0.5"})
        self.assertEqual(config.bucket_delete_interval_seconds, 0.5)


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

    def test_only_prefixed_buckets_older_than_three_days_are_deleted(self):
        mock_gcs_client = MagicMock(spec=GCSClient)
        old = self._create_mock_bucket("gcsfuse-e2e-old", self.old_time)
        young = self._create_mock_bucket("gcsfuse-e2e-young", self.now - datetime.timedelta(days=2))
        foreign = self._create_mock_bucket("other-team-bucket", self.now - datetime.timedelta(days=30))
        mock_gcs_client.list_buckets.return_value = [old, young, foreign]

        # age_days=0 skips validate(); the processor still enforces the prefix and the 3-day minimum.
        config = CleanerConfig(projects=["test-proj"], age_days=0, dry_run=False, enable_bq_logging=False)
        result = BucketProcessor(config=config, gcs_client=mock_gcs_client).process_all_projects()

        mock_gcs_client.delete_bucket.assert_called_once_with(old, force=True, deadline=ANY)
        self.assertEqual(result["summary"]["skipped_count"], 2)
        self.assertEqual(result["summary"]["age_days_threshold"], 3)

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
        clock = itertools.chain([100.0, 100.0], itertools.repeat(200.0))
        with patch("cleaner.bucket_processor.time.monotonic", side_effect=lambda: next(clock)):
            result = processor.process_all_projects()

        self.assertEqual(result["status"], "success")
        self.assertTrue(result["summary"]["time_budget_reached"])
        self.assertEqual(result["summary"]["deferred_count"], 2)
        self.assertEqual(result["summary"]["deleted_count"], 0)
        mock_gcs_client.delete_bucket.assert_not_called()

    def test_deferred_bucket_is_not_failed_or_olm(self):
        mock_gcs_client = MagicMock(spec=GCSClient)
        b1 = self._create_mock_bucket("gcsfuse-e2e-ratelimited", self.old_time)
        mock_gcs_client.list_buckets.return_value = [b1]
        mock_gcs_client.delete_bucket.side_effect = BucketDeleteDeferredError("rate limit")

        config = CleanerConfig(projects=["test-proj"], age_days=3, dry_run=False, enable_bq_logging=False)
        result = BucketProcessor(config=config, gcs_client=mock_gcs_client).process_all_projects()

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["summary"]["deferred_count"], 1)
        self.assertFalse(result["summary"]["time_budget_reached"])
        self.assertEqual(result["summary"]["olm_count"], 0)
        self.assertEqual(result["summary"]["failed_count"], 0)
        mock_gcs_client.apply_lifecycle_rule.assert_not_called()

    def test_emptying_timeout_applies_olm(self):
        mock_gcs_client = MagicMock(spec=GCSClient)
        b1 = self._create_mock_bucket("gcsfuse-e2e-huge", self.old_time)
        mock_gcs_client.list_buckets.return_value = [b1]
        mock_gcs_client.delete_bucket.side_effect = EmptyingTimeoutError("objects remain")

        config = CleanerConfig(projects=["test-proj"], age_days=3, dry_run=False, enable_bq_logging=False)
        result = BucketProcessor(config=config, gcs_client=mock_gcs_client).process_all_projects()

        self.assertEqual(result["summary"]["olm_count"], 1)
        mock_gcs_client.apply_lifecycle_rule.assert_called_once_with(b1, age_days=1)

    def test_olm_patch_404_counts_as_deleted(self):
        mock_gcs_client = MagicMock(spec=GCSClient)
        b1 = self._create_mock_bucket("gcsfuse-e2e-gone", self.old_time)
        mock_gcs_client.list_buckets.return_value = [b1]
        mock_gcs_client.delete_bucket.side_effect = RuntimeError("409 not empty")
        not_found = RuntimeError("404 Not Found")
        not_found.code = 404
        mock_gcs_client.apply_lifecycle_rule.side_effect = not_found

        config = CleanerConfig(projects=["test-proj"], age_days=3, dry_run=False, enable_bq_logging=False)
        result = BucketProcessor(config=config, gcs_client=mock_gcs_client).process_all_projects()

        self.assertEqual(result["summary"]["deleted_count"], 1)
        self.assertEqual(result["summary"]["failed_count"], 0)

    def test_olm_skipped_when_sweep_budget_nearly_used(self):
        mock_gcs_client = MagicMock(spec=GCSClient)
        b1 = self._create_mock_bucket("gcsfuse-e2e-late", self.old_time)
        mock_gcs_client.list_buckets.return_value = [b1]
        mock_gcs_client.delete_bucket.side_effect = EmptyingTimeoutError("objects remain")

        config = CleanerConfig(
            projects=["test-proj"], age_days=3, max_runtime_seconds=20, dry_run=False, enable_bq_logging=False
        )
        result = BucketProcessor(config=config, gcs_client=mock_gcs_client).process_all_projects()

        self.assertEqual(result["summary"]["olm_count"], 0)
        self.assertEqual(result["summary"]["deferred_count"], 1)
        self.assertTrue(result["summary"]["time_budget_reached"])
        mock_gcs_client.apply_lifecycle_rule.assert_not_called()

    def test_hung_delete_call_is_deferred_without_olm(self):
        mock_gcs_client = MagicMock(spec=GCSClient)
        b1 = self._create_mock_bucket("gcsfuse-e2e-hung", self.old_time)
        mock_gcs_client.list_buckets.return_value = [b1]
        mock_gcs_client.delete_bucket.side_effect = lambda *args, **kwargs: time.sleep(2)

        config = CleanerConfig(
            projects=["test-proj"], age_days=3, bucket_delete_timeout=1, dry_run=False, enable_bq_logging=False
        )
        with patch("cleaner.bucket_processor._HARD_TIMEOUT_GRACE_SECONDS", 0.1):
            result = BucketProcessor(config=config, gcs_client=mock_gcs_client).process_all_projects()

        self.assertEqual(result["summary"]["deferred_count"], 1)
        self.assertEqual(result["summary"]["olm_count"], 0)
        mock_gcs_client.apply_lifecycle_rule.assert_not_called()


def _api_error(code: int, msg: str) -> Exception:
    err = RuntimeError(msg)
    err.code = code
    return err


def _mock_bucket(name: str, storage_client: MagicMock, hns: bool) -> MagicMock:
    bucket = MagicMock()
    bucket.name = name
    bucket.client = storage_client
    bucket.hierarchical_namespace_enabled = hns
    bucket._properties = {"hierarchicalNamespace": {"enabled": True}} if hns else {}
    return bucket


class TestGCSClientAllBucketTypes(unittest.TestCase):
    """Unit tests for GCSClient object emptying, managed/HNS folders, and RCU cache disable."""

    def _make_api_error(self, code: int, msg: str) -> Exception:
        return _api_error(code, msg)

    def test_empties_more_than_256_objects_then_deletes_bucket(self):
        storage_client = MagicMock()
        storage_client._connection.api_request.return_value = {}
        blobs = [MagicMock() for _ in range(305)]
        storage_client.list_blobs.return_value = iter(blobs)

        bucket = _mock_bucket("gcsfuse-e2e-large-flat-1", storage_client, hns=False)

        gcs = GCSClient(bucket_delete_interval_seconds=0)
        gcs.delete_bucket(bucket, force=True)

        self.assertEqual(storage_client.batch.call_count, 4)  # 100 + 100 + 100 + 5
        self.assertEqual(sum(b.delete.call_count for b in blobs), 305)
        self.assertTrue(storage_client.list_blobs.call_args.kwargs["versions"])
        bucket.delete.assert_called_once_with(force=False, timeout=ANY, retry=None)

    def test_batch_error_falls_back_to_per_object_delete(self):
        storage_client = MagicMock()
        storage_client._connection.api_request.return_value = {}
        storage_client.batch.side_effect = _api_error(503, "503 backend error")
        blobs = [MagicMock() for _ in range(3)]
        storage_client.list_blobs.return_value = iter(blobs)

        bucket = _mock_bucket("gcsfuse-e2e-batch-flat-1", storage_client, hns=False)

        GCSClient(bucket_delete_interval_seconds=0).delete_bucket(bucket, force=True)

        for blob in blobs:
            blob.delete.assert_called_once()
            self.assertIn("timeout", blob.delete.call_args.kwargs)
        bucket.delete.assert_called_once_with(force=False, timeout=ANY, retry=None)

    def test_requester_pays_bucket_bills_its_own_project(self):
        storage_client = MagicMock()
        storage_client.project = "gcs-fuse-test"
        storage_client.list_blobs.return_value = iter([])
        calls = []

        def fake_api_request(method, path, query_params=None, **_kwargs):
            calls.append((method, path, query_params))
            return {}

        storage_client._connection.api_request.side_effect = fake_api_request
        bucket = _mock_bucket("gcsfuse-e2e-requester_pays_bucket-flat-1", storage_client, hns=False)
        bucket.requester_pays = True
        billed = _mock_bucket(bucket.name, storage_client, hns=False)
        storage_client.bucket.return_value = billed

        GCSClient(bucket_delete_interval_seconds=0).delete_bucket(bucket, force=True)

        storage_client.bucket.assert_called_once_with(bucket.name, user_project="gcs-fuse-test")
        billed.reload.assert_called_once()
        self.assertIs(storage_client.list_blobs.call_args.args[0], billed)
        billed.delete.assert_called_once_with(force=False, timeout=ANY, retry=None)
        bucket.delete.assert_not_called()
        self.assertTrue(calls)
        for _, path, params in calls:
            self.assertEqual(params.get("userProject"), "gcs-fuse-test", path)

    def test_bucket_without_requester_pays_sends_no_user_project(self):
        storage_client = MagicMock()
        storage_client.project = "gcs-fuse-test"
        storage_client.list_blobs.return_value = iter([])
        calls = []

        def fake_api_request(method, path, query_params=None, **_kwargs):
            calls.append((method, path, query_params))
            return {}

        storage_client._connection.api_request.side_effect = fake_api_request
        bucket = _mock_bucket("gcsfuse-e2e-plain-flat-1", storage_client, hns=False)
        bucket.requester_pays = False

        GCSClient(bucket_delete_interval_seconds=0).delete_bucket(bucket, force=True)

        storage_client.bucket.assert_not_called()
        bucket.delete.assert_called_once_with(force=False, timeout=ANY, retry=None)
        self.assertTrue(calls)
        for _, path, params in calls:
            self.assertNotIn("userProject", params, path)

    def test_deletes_managed_folders_and_hns_folders_deepest_first(self):
        storage_client = MagicMock()
        storage_client.list_blobs.return_value = iter([])

        calls = []

        def fake_api_request(method, path, query_params=None, **_kwargs):
            calls.append((method, path, query_params))
            if method == "GET" and path.endswith("/managedFolders"):
                return {"items": [{"name": "a/"}, {"name": "a/b/"}]}
            if method == "GET" and path.endswith("/folders"):
                return {"items": [{"name": "dir1/"}, {"name": "dir1/sub/"}]}
            return {}

        storage_client._connection.api_request.side_effect = fake_api_request

        bucket = _mock_bucket("gcsfuse-e2e-mf-hns-1", storage_client, hns=True)

        gcs = GCSClient(bucket_delete_interval_seconds=0)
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
        bucket.delete.assert_called_once_with(force=False, timeout=ANY, retry=None)

    def test_large_hns_tree_uses_recursive_delete_then_deletes_bucket(self):
        storage_client = MagicMock()
        storage_client.list_blobs.return_value = iter([])
        folders = [{"name": "top/"}] + [{"name": f"top/c{i}/"} for i in range(60)]
        polls = iter([{"items": [{"name": "top/"}]}, {}])
        calls = []

        def fake_api_request(method, path, query_params=None, **_kwargs):
            calls.append((method, path))
            if method == "GET" and path.endswith("/folders"):
                if (query_params or {}).get("pageSize") == 1:
                    return next(polls)
                return {"items": folders}
            return {}

        storage_client._connection.api_request.side_effect = fake_api_request
        bucket = _mock_bucket("gcsfuse-e2e-big-hns-1", storage_client, hns=True)

        with patch("cleaner.gcs_client._RECURSIVE_POLL_SECONDS", 0.01):
            GCSClient(bucket_delete_interval_seconds=0).delete_bucket(bucket, force=True)

        recursive = [p for m, p in calls if m == "POST" and p.endswith("/deleteRecursive")]
        self.assertEqual(recursive, ["/b/gcsfuse-e2e-big-hns-1/folders/top%2F/deleteRecursive"])
        self.assertFalse([p for m, p in calls if m == "DELETE" and "/folders/" in p])
        self.assertEqual(storage_client.list_blobs.call_args.kwargs["delimiter"], "/")
        bucket.delete.assert_called_once_with(force=False, timeout=ANY, retry=None)

    def test_recursive_delete_still_running_at_deadline_is_deferred(self):
        storage_client = MagicMock()
        storage_client.list_blobs.return_value = iter([])
        folders = [{"name": "root/"}] + [{"name": f"root/d{i}/"} for i in range(60)]

        def fake_api_request(method, path, query_params=None, **_kwargs):
            if method == "GET" and path.endswith("/folders"):
                return {"items": folders[:1]} if (query_params or {}).get("pageSize") == 1 else {"items": folders}
            return {}

        storage_client._connection.api_request.side_effect = fake_api_request
        bucket = _mock_bucket("gcsfuse-e2e-slow-hns-1", storage_client, hns=True)

        with patch("cleaner.gcs_client._RECURSIVE_POLL_SECONDS", 5.0):
            with self.assertRaises(BucketDeleteDeferredError):
                GCSClient(bucket_delete_interval_seconds=0).delete_bucket(
                    bucket, force=True, deadline=time.monotonic() + 2.0
                )
        bucket.delete.assert_not_called()

    def test_many_top_level_folders_are_deleted_in_parallel_without_recursive(self):
        storage_client = MagicMock()
        storage_client.list_blobs.return_value = iter([])
        folders = [{"name": f"Test{i}/"} for i in range(60)]
        calls = []

        def fake_api_request(method, path, query_params=None, **_kwargs):
            calls.append((method, path))
            if method == "GET" and path.endswith("/folders"):
                return {"items": folders}
            return {}

        storage_client._connection.api_request.side_effect = fake_api_request
        bucket = _mock_bucket("gcsfuse-e2e-flat-tree-hns-1", storage_client, hns=True)

        gcs = GCSClient(bucket_delete_interval_seconds=0)
        gcs.delete_bucket(bucket, force=True)

        self.assertEqual(len([p for m, p in calls if m == "DELETE" and "/folders/" in p]), 60)
        self.assertFalse([p for m, p in calls if p.endswith("/deleteRecursive")])
        self.assertEqual(gcs.stats_snapshot()["folders_deleted"], 60)
        bucket.delete.assert_called_once_with(force=False, timeout=ANY, retry=None)

    def test_rapid_cache_check_failure_does_not_block_delete(self):
        storage_client = MagicMock()
        storage_client.list_blobs.return_value = iter([])

        def fake_api_request(method, path, query_params=None, **_kwargs):
            if path.endswith("/rapidCaches"):
                raise _api_error(403, "403 missing storage.rapidCaches.list")
            return {}

        storage_client._connection.api_request.side_effect = fake_api_request
        bucket = _mock_bucket("gcsfuse-e2e-hns-403-1", storage_client, hns=True)

        GCSClient(bucket_delete_interval_seconds=0).delete_bucket(bucket, force=True)
        bucket.delete.assert_called_once()

    def test_rcu_detected_from_delete_error_when_hns_flag_missing(self):
        storage_client = MagicMock()
        storage_client.list_blobs.return_value = iter([])

        def fake_api_request(method, path, query_params=None, **_kwargs):
            if method == "GET" and path.endswith("/rapidCaches"):
                return {"items": [{"rapidCacheId": "us-east7-c", "state": "running"}]}
            return {}

        storage_client._connection.api_request.side_effect = fake_api_request
        bucket = _mock_bucket("gcsfuse-e2e-rcu-noflag-1", storage_client, hns=False)
        bucket.delete.side_effect = _api_error(412, "The bucket you tried to delete has Rapid Cache Ultra.")

        with self.assertRaises(RapidCacheAttachedError):
            GCSClient(bucket_delete_interval_seconds=0).delete_bucket(bucket, force=True)

    def test_running_operation_on_bucket_delete_is_deferred(self):
        storage_client = MagicMock()
        storage_client.list_blobs.return_value = iter([])
        storage_client._connection.api_request.return_value = {}
        bucket = _mock_bucket("gcsfuse-e2e-lro-1", storage_client, hns=False)
        bucket.delete.side_effect = _api_error(
            400, "The bucket you tried to delete contains uncompleted long-running operations."
        )

        with self.assertRaises(BucketDeleteDeferredError):
            GCSClient(bucket_delete_interval_seconds=0).delete_bucket(
                bucket, force=True, deadline=time.monotonic() + 1.0
            )

    def test_flat_bucket_folders_api_409_means_no_folders(self):
        storage_client = MagicMock()
        storage_client._connection.api_request.side_effect = _api_error(409, "409 not an HNS bucket")
        names = GCSClient()._list_resource_names(storage_client, "/b/flat/folders", deadline=None)
        self.assertIsNone(names)

    def test_bucket_delete_retries_throttling_then_succeeds(self):
        storage_client = MagicMock()
        storage_client.project = "test-proj"
        bucket = _mock_bucket("gcsfuse-e2e-429-1", storage_client, hns=False)
        bucket.delete.side_effect = [_api_error(429, "429 rateLimitExceeded"), None]

        gcs = GCSClient(bucket_delete_interval_seconds=0)
        gcs._delete_empty_bucket(bucket, storage_client, deadline=None)

        self.assertEqual(bucket.delete.call_count, 2)
        self.assertEqual(gcs.stats_snapshot()["bucket_delete_throttled"], 1)

    def test_bucket_delete_rate_limit_defers_when_no_slot_before_deadline(self):
        storage_client = MagicMock()
        storage_client.project = "test-proj"
        first = _mock_bucket("gcsfuse-e2e-slot-1", storage_client, hns=False)
        second = _mock_bucket("gcsfuse-e2e-slot-2", storage_client, hns=False)

        gcs = GCSClient(bucket_delete_interval_seconds=100)
        gcs._delete_empty_bucket(first, storage_client, deadline=None)
        with self.assertRaises(BucketDeleteDeferredError):
            gcs._delete_empty_bucket(second, storage_client, deadline=time.monotonic() + 1.0)
        second.delete.assert_not_called()

    def test_api_request_retries_transient_errors(self):
        storage_client = MagicMock()
        storage_client._connection.api_request.side_effect = [_api_error(503, "503"), {"items": []}]
        gcs = GCSClient()
        with patch("cleaner.gcs_client.time.sleep"):
            resp = gcs._api_request(storage_client, "GET", "/b/x/folders")
        self.assertEqual(resp, {"items": []})
        self.assertEqual(gcs.stats_snapshot()["api_retries"], 1)

    def test_rcu_bucket_triggers_async_disable_and_skips_if_already_disabled(self):
        storage_client = MagicMock()
        storage_client.list_blobs.return_value = iter([])
        disable_calls = []

        def fake_api_request(method, path, query_params=None, **_kwargs):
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

        bucket = _mock_bucket("gcsfuse-e2e-ops-rcu-1", storage_client, hns=True)

        gcs = GCSClient(bucket_delete_interval_seconds=0)
        with self.assertRaises(RapidCacheAttachedError):
            gcs.delete_bucket(bucket, force=True)

        self.assertEqual(disable_calls, ["/b/gcsfuse-e2e-ops-rcu-1/rapidCaches/us-east7-c/disable"])
        # The cache is checked first, so no emptying or rate-limited delete call is wasted.
        storage_client.list_blobs.assert_not_called()
        bucket.delete.assert_not_called()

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

    def test_process_request_status_codes(self):
        old = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=5)
        ok_bucket, bad_bucket = MagicMock(), MagicMock()
        ok_bucket.name, bad_bucket.name = "gcsfuse-e2e-ok", "gcsfuse-e2e-bad"
        ok_bucket.time_created = bad_bucket.time_created = old
        ok_bucket.labels = bad_bucket.labels = {}

        mock_gcs_client = MagicMock(spec=GCSClient)
        mock_gcs_client.list_buckets.return_value = [ok_bucket, bad_bucket]
        mock_gcs_client.delete_bucket.side_effect = lambda b, **_kw: (
            (_ for _ in ()).throw(RuntimeError("403 denied")) if b is bad_bucket else None
        )
        request = {"projects": ["p"], "enable_bq_logging": False, "apply_olm_fallback": False}
        res, code = process_request(request_data=request, gcs_client=mock_gcs_client)
        self.assertEqual((res["status"], code), ("partial_success", 200))

        mock_gcs_client.list_buckets.return_value = [bad_bucket]
        res, code = process_request(request_data=request, gcs_client=mock_gcs_client)
        self.assertEqual((res["status"], code), ("error", 502))

    @patch("cleaner.bucket_processor.BucketProcessor._record_metrics_to_bigquery")
    def test_dry_run_does_not_write_bigquery_metrics(self, mock_record_bq):
        mock_gcs_client = MagicMock(spec=GCSClient)
        mock_gcs_client.list_buckets.return_value = []
        process_request(request_data={"projects": ["p"], "dry_run": True}, gcs_client=mock_gcs_client)
        mock_record_bq.assert_not_called()

    def test_healthz_endpoint(self):
        client = main.app.test_client()
        response = client.get("/healthz")
        self.assertEqual(response.status_code, 200)


if __name__ == "__main__":
    unittest.main()
