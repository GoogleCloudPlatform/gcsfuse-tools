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

"""Core orchestration logic for identifying, batching, and deleting orphan GCS buckets."""

from concurrent.futures import (
    ThreadPoolExecutor,
    TimeoutError as FuturesTimeoutError,
    as_completed,
)
import datetime
import logging
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from cleaner.config import MIN_AGE_DAYS, REQUIRED_BUCKET_PREFIX, CleanerConfig
from cleaner.gcs_client import (
    BucketDeleteDeferredError,
    EmptyingTimeoutError,
    GCSClient,
    RapidCacheAttachedError,
    _http_status_code,
)

try:
    from google.cloud import bigquery
    from google.cloud.bigquery.retry import DEFAULT_RETRY as _BQ_DEFAULT_RETRY
except ImportError:
    bigquery = None
    _BQ_DEFAULT_RETRY = None

logger = logging.getLogger(__name__)

# Extra wait beyond the per-bucket deadline before treating a delete call as hung.
_HARD_TIMEOUT_GRACE_SECONDS = 30.0
# Skip the OLM fallback this close to the sweep deadline so the sweep returns in time.
_OLM_MIN_REMAINING_SECONDS = 30.0
_BQ_TIMEOUT_SECONDS = 15
_BQ_RETRY_DEADLINE_SECONDS = 30

_PROTECTED_LABEL_KEYS = ("keep", "do_not_delete", "do-not-delete")
_TRUTHY_LABEL_VALUES = ("true", "1", "yes")


def _is_protected_bucket(bucket: Any) -> bool:
    """Return True if bucket carries a protection label (keep=true / do_not_delete=true)."""
    labels = getattr(bucket, "labels", None)
    if not isinstance(labels, dict):
        return False
    for key, value in labels.items():
        if str(key).strip().lower() in _PROTECTED_LABEL_KEYS:
            if str(value).strip().lower() in _TRUTHY_LABEL_VALUES:
                return True
    return False


class BucketProcessor:
    """Discovers, audits, and purges orphan test buckets across GCP projects."""

    def __init__(self, config: CleanerConfig, gcs_client: GCSClient) -> None:
        self.config = config
        self.client = gcs_client

    def process_all_projects(self) -> Dict[str, Any]:
        """Execute cleanup sweep across all configured target projects."""
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        # Never delete buckets younger than MIN_AGE_DAYS, even if the config asks for less.
        age_days = max(self.config.age_days, MIN_AGE_DAYS)
        cutoff_time = now_utc - datetime.timedelta(days=age_days)
        sweep_start = time.monotonic()
        sweep_deadline = sweep_start + self.config.max_runtime_seconds

        logger.info(
            "Starting Bucket Cleaner sweep: projects=%s, prefix='%s', cutoff=%s "
            "(age >= %s days, max_delete=%s, max_runtime_seconds=%d, dry_run=%s, concurrency=%d)",
            self.config.projects,
            self.config.bucket_prefix,
            cutoff_time.isoformat(),
            age_days,
            self.config.max_delete,
            self.config.max_runtime_seconds,
            self.config.dry_run,
            self.config.concurrency,
        )

        overall_summary = {
            "total_scanned": 0,
            "total_eligible": 0,
            "total_found": 0,
            "deleted_count": 0,
            "olm_count": 0,
            "rcu_disabling_count": 0,
            "deferred_count": 0,
            "failed_count": 0,
            "skipped_count": 0,
            "protected_skipped_count": 0,
            "max_delete_limit": self.config.max_delete,
            "max_runtime_seconds": self.config.max_runtime_seconds,
            "time_budget_reached": False,
            "dry_run": self.config.dry_run,
            "age_days_threshold": age_days,
            "cutoff_timestamp": cutoff_time.isoformat(),
        }

        project_results: Dict[str, Any] = {}
        total_deleted = 0

        for project_id in self.config.projects:
            if time.monotonic() >= sweep_deadline:
                logger.info(
                    "Sweep time budget (%ds) reached before project '%s'; deferring remaining projects.",
                    self.config.max_runtime_seconds,
                    project_id,
                )
                overall_summary["time_budget_reached"] = True
                project_results[project_id] = {
                    "scanned": 0, "eligible": 0, "found": 0,
                    "deleted_count": 0, "olm_count": 0, "rcu_disabling_count": 0,
                    "deferred_count": 0, "failed_count": 0, "skipped_count": 0,
                    "protected_skipped_count": 0, "time_budget_reached": True,
                    "deleted_buckets": [], "olm_buckets": [],
                    "rcu_disabling_buckets": [], "failed_buckets": [],
                    "note": "deferred_due_to_time_budget",
                }
                continue

            remaining_quota = None
            if self.config.max_delete is not None:
                remaining_quota = max(0, self.config.max_delete - total_deleted)
                if remaining_quota == 0:
                    logger.info("Reached maximum delete quota of %d buckets. Skipping project '%s'.", self.config.max_delete, project_id)
                    project_results[project_id] = {
                        "scanned": 0, "eligible": 0, "found": 0,
                        "deleted_count": 0, "olm_count": 0, "rcu_disabling_count": 0,
                        "deferred_count": 0, "failed_count": 0, "skipped_count": 0,
                        "protected_skipped_count": 0, "time_budget_reached": False,
                        "deleted_buckets": [], "olm_buckets": [],
                        "rcu_disabling_buckets": [], "failed_buckets": [],
                        "note": "skipped_due_to_max_delete_limit",
                    }
                    continue

            proj_data = self._process_single_project(
                project_id,
                cutoff_time,
                max_to_delete=remaining_quota,
                sweep_deadline=sweep_deadline,
            )
            project_results[project_id] = proj_data

            overall_summary["total_scanned"] += proj_data["scanned"]
            overall_summary["total_eligible"] += proj_data["eligible"]
            overall_summary["total_found"] += proj_data.get("found", proj_data["eligible"])
            overall_summary["deleted_count"] += proj_data["deleted_count"]
            overall_summary["olm_count"] += proj_data.get("olm_count", 0)
            overall_summary["rcu_disabling_count"] += proj_data.get("rcu_disabling_count", 0)
            overall_summary["deferred_count"] += proj_data.get("deferred_count", 0)
            overall_summary["failed_count"] += proj_data["failed_count"]
            overall_summary["skipped_count"] += proj_data["skipped_count"]
            overall_summary["protected_skipped_count"] += proj_data.get("protected_skipped_count", 0)
            if proj_data.get("time_budget_reached"):
                overall_summary["time_budget_reached"] = True

            total_deleted += proj_data["deleted_count"]

        overall_summary["elapsed_seconds"] = round(time.monotonic() - sweep_start, 2)
        stats_fn = getattr(self.client, "stats_snapshot", None)
        client_stats = stats_fn() if callable(stats_fn) else None
        overall_summary["client_stats"] = client_stats if isinstance(client_stats, dict) else {}

        logger.info(
            "Bucket Cleaner sweep finished in %.1fs: deleted=%d rcu_disabling=%d olm=%d deferred=%d "
            "failed=%d eligible=%d time_budget_reached=%s client_stats=%s",
            overall_summary["elapsed_seconds"],
            overall_summary["deleted_count"],
            overall_summary["rcu_disabling_count"],
            overall_summary["olm_count"],
            overall_summary["deferred_count"],
            overall_summary["failed_count"],
            overall_summary["total_eligible"],
            overall_summary["time_budget_reached"],
            overall_summary["client_stats"],
        )

        project_error_count = sum(1 for p in project_results.values() if p.get("error"))
        status = "success"
        if overall_summary["failed_count"] > 0 or project_error_count > 0:
            has_progress = (
                overall_summary["deleted_count"] > 0
                or overall_summary["olm_count"] > 0
                or overall_summary["rcu_disabling_count"] > 0
                or (project_error_count > 0 and project_error_count < len(project_results))
            )
            status = "partial_success" if has_progress else "error"

        # Generate simple daily CSV metrics
        today_str = now_utc.strftime("%Y-%m-%d")
        csv_header = "date,project,found,deleted,olm,failed"
        csv_lines = [csv_header]

        for project_id, proj_data in project_results.items():
            row_str = f"{today_str},{project_id},{proj_data.get('eligible', 0)},{proj_data.get('deleted_count', 0)},{proj_data.get('olm_count', 0)},{proj_data.get('failed_count', 0)}"
            csv_lines.append(row_str)

        total_row = f"{today_str},total,{overall_summary['total_eligible']},{overall_summary['deleted_count']},{overall_summary['olm_count']},{overall_summary['failed_count']}"
        csv_lines.append(total_row)

        csv_content = "\n".join(csv_lines)

        logger.info("=== DAILY BUCKET CLEANER METRICS (CSV) ===")
        for line in csv_lines:
            logger.info(line)
        logger.info("==========================================")

        if self.config.enable_bq_logging and not self.config.dry_run:
            self._record_metrics_to_bigquery(now_utc, project_results)

        return {
            "status": status,
            "service": "bucket-cleaner",
            "summary": overall_summary,
            "projects": project_results,
            "csv_metrics": csv_content,
        }

    def _record_metrics_to_bigquery(
        self, now_utc: datetime.datetime, project_results: Dict[str, Any]
    ) -> None:
        """Insert exactly 1 row per target project into BigQuery daily_metrics table."""
        today_str = now_utc.strftime("%Y-%m-%d")
        timestamp_str = now_utc.strftime("%Y-%m-%d %H:%M:%S")

        rows_to_insert = []
        for project_id, proj_data in project_results.items():
            rows_to_insert.append({
                "date": today_str,
                "project": project_id,
                "found": int(proj_data.get("eligible", 0)),
                "deleted": int(proj_data.get("deleted_count", 0)),
                "olm": int(proj_data.get("olm_count", 0)),
                "failed": int(proj_data.get("failed_count", 0)),
                "timestamp": timestamp_str,
            })

        if not rows_to_insert:
            return

        table_id = f"{self.config.bq_project}.{self.config.bq_dataset}.{self.config.bq_table}"

        if not bigquery:
            logger.warning("google-cloud-bigquery library is not installed; skipping BigQuery metrics logging.")
            return

        try:
            client = bigquery.Client(project=self.config.bq_project)
            insert_kwargs: Dict[str, Any] = {"timeout": _BQ_TIMEOUT_SECONDS}
            if _BQ_DEFAULT_RETRY is not None:
                with_timeout = getattr(_BQ_DEFAULT_RETRY, "with_timeout", None) or getattr(
                    _BQ_DEFAULT_RETRY, "with_deadline", None
                )
                if with_timeout is not None:
                    insert_kwargs["retry"] = with_timeout(_BQ_RETRY_DEADLINE_SECONDS)
            errors = client.insert_rows_json(table_id, rows_to_insert, **insert_kwargs)
            if not errors:
                logger.info("Successfully recorded %d metrics rows to BigQuery table: %s", len(rows_to_insert), table_id)
            else:
                logger.error("BigQuery SDK insert_rows_json returned errors: %s", errors)
        except Exception as bq_err:
            logger.error("Failed to record metrics to BigQuery table '%s': %s", table_id, bq_err)

    def _process_single_project(
        self,
        project_id: str,
        cutoff_time: datetime.datetime,
        max_to_delete: Optional[int] = None,
        sweep_deadline: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Discover and delete eligible buckets in a single project with concurrency."""
        try:
            buckets = self.client.list_buckets(project_id, self.config.bucket_prefix)
        except Exception as exc:
            logger.error("Failed to list buckets in project '%s': %s", project_id, exc)
            return {
                "scanned": 0,
                "eligible": 0,
                "found": 0,
                "deleted_count": 0,
                "olm_count": 0,
                "rcu_disabling_count": 0,
                "deferred_count": 0,
                "failed_count": 0,
                "skipped_count": 0,
                "protected_skipped_count": 0,
                "time_budget_reached": False,
                "error": str(exc),
                "deleted_buckets": [],
                "olm_buckets": [],
                "rcu_disabling_buckets": [],
                "failed_buckets": [],
            }

        total_scanned = len(buckets)
        eligible_buckets: List[Tuple[datetime.datetime, Any]] = []
        skipped_count = 0
        protected_skipped_count = 0

        for b in buckets:
            # Defense in depth on top of the server-side prefix filter.
            name = getattr(b, "name", "") or ""
            if not (name.startswith(REQUIRED_BUCKET_PREFIX) and name.startswith(self.config.bucket_prefix)):
                skipped_count += 1
                continue

            if _is_protected_bucket(b):
                skipped_count += 1
                protected_skipped_count += 1
                continue

            c_time = getattr(b, "time_created", None)
            if c_time is None:
                skipped_count += 1
                continue

            if c_time.tzinfo is None:
                c_time = c_time.replace(tzinfo=datetime.timezone.utc)

            if c_time < cutoff_time:
                eligible_buckets.append((c_time, b))
            else:
                skipped_count += 1

        # Process oldest buckets first so backlogs drain deterministically across sweeps.
        eligible_buckets.sort(key=lambda pair: pair[0])
        ordered_buckets = [b for _, b in eligible_buckets]
        total_eligible = len(ordered_buckets)

        if max_to_delete is not None and len(ordered_buckets) > max_to_delete:
            logger.info(
                "Applying max_delete limit: capping eligible buckets for '%s' from %d to %d.",
                project_id,
                len(ordered_buckets),
                max_to_delete,
            )
            ordered_buckets = ordered_buckets[:max_to_delete]

        logger.info(
            "Project '%s': Scanned %d buckets with prefix '%s'. Found %d eligible (older than %s days), "
            "targeted for deletion: %d, skipped: %d (protected by label: %d).",
            project_id,
            total_scanned,
            self.config.bucket_prefix,
            total_eligible,
            max(self.config.age_days, MIN_AGE_DAYS),
            len(ordered_buckets),
            skipped_count,
            protected_skipped_count,
        )

        if len(ordered_buckets) == 0:
            return {
                "scanned": total_scanned,
                "eligible": 0,
                "found": 0,
                "deleted_count": 0,
                "olm_count": 0,
                "rcu_disabling_count": 0,
                "deferred_count": 0,
                "failed_count": 0,
                "skipped_count": skipped_count,
                "protected_skipped_count": protected_skipped_count,
                "time_budget_reached": False,
                "deleted_buckets": [],
                "olm_buckets": [],
                "rcu_disabling_buckets": [],
                "failed_buckets": [],
            }

        deleted_buckets: List[str] = []
        olm_buckets: List[str] = []
        rcu_disabling_buckets: List[str] = []
        deferred_count = 0
        failed_buckets: List[Dict[str, str]] = []
        time_budget_reached = False

        counter_lock = threading.Lock()
        completed_count = 0

        # Dedicated executor so a hung API call cannot hold a worker past its deadline. It is
        # twice the worker count so a few stuck calls cannot starve new buckets.
        deleter_executor = ThreadPoolExecutor(max_workers=2 * self.config.concurrency)

        def _timed_delete(bucket: Any, timeout_seconds: float) -> None:
            """Run delete_bucket with a deadline measured from when the call actually starts."""
            start = time.monotonic()
            deadline = start + timeout_seconds
            if sweep_deadline is not None:
                deadline = min(deadline, sweep_deadline)
            self.client.delete_bucket(bucket, force=True, deadline=deadline)

        def _olm_fallback(bucket: Any, b_name: str, reason: str) -> Tuple[str, str, Optional[str]]:
            """Apply the 1-day OLM rule when objects remain; a 404 means the bucket is already gone."""
            if not self.config.apply_olm_fallback:
                return "failed", b_name, reason
            if sweep_deadline is not None and sweep_deadline - time.monotonic() < _OLM_MIN_REMAINING_SECONDS:
                return "budget", b_name, f"{reason} (OLM skipped: sweep time budget nearly used)"
            try:
                self.client.apply_lifecycle_rule(bucket, age_days=1)
                return "olm", b_name, f"{reason} (Fallback 1-day OLM rule applied)"
            except Exception as olm_err:
                if _http_status_code(olm_err) == 404:
                    return "deleted", b_name, None
                return "failed", b_name, f"{reason} (OLM fallback failed: {olm_err})"

        def _delete_worker(bucket: Any) -> Tuple[str, str, Optional[str]]:
            """Returns (status, bucket_name, error_message).

            status is one of:
            - 'deleted': Bucket was deleted (or was already gone).
            - 'rcu_disabling': RCU cache disable triggered or in progress; a later sweep deletes it.
            - 'deferred': Retry next sweep (bucket-delete rate limit, recursive folder delete, hang).
            - 'budget': Sweep time budget reached before this bucket started.
            - 'olm': Objects remained after the per-bucket timeout; 1-day OLM rule applied.
            - 'failed': Deletion and the OLM fallback both failed.
            """
            b_name = bucket.name
            now_mono = time.monotonic()
            if sweep_deadline is not None and now_mono >= sweep_deadline:
                return "budget", b_name, None

            if self.config.dry_run:
                return "deleted", b_name, None

            remaining_budget = (
                max(1.0, sweep_deadline - now_mono)
                if sweep_deadline is not None
                else float(self.config.bucket_delete_timeout)
            )
            effective_timeout = min(float(self.config.bucket_delete_timeout), remaining_budget)

            delete_future = deleter_executor.submit(_timed_delete, bucket, effective_timeout)
            try:
                delete_future.result(timeout=effective_timeout + _HARD_TIMEOUT_GRACE_SECONDS)
                return "deleted", b_name, None
            except RapidCacheAttachedError as rcu_err:
                logger.info("Deferring gs://%s until Rapid Cache detaches: %s", b_name, rcu_err)
                return "rcu_disabling", b_name, str(rcu_err)
            except BucketDeleteDeferredError as defer_err:
                logger.info("Deferring gs://%s to the next sweep: %s", b_name, defer_err)
                if sweep_deadline is not None and time.monotonic() >= sweep_deadline:
                    return "budget", b_name, str(defer_err)
                return "deferred", b_name, str(defer_err)
            except EmptyingTimeoutError as empty_err:
                # Near the end of the sweep the per-bucket timeout shrinks to the remaining budget.
                log = logger.warning if effective_timeout >= self.config.bucket_delete_timeout else logger.info
                log("Emptying gs://%s did not finish within %ds: %s", b_name, int(effective_timeout), empty_err)
                return _olm_fallback(bucket, b_name, f"Emptying timed out after {int(effective_timeout)}s")
            except Exception as del_err:
                if isinstance(del_err, (TimeoutError, FuturesTimeoutError)) and not delete_future.done():
                    # The call is stuck in the deleter thread; its state is unknown, so do not apply OLM.
                    delete_future.cancel()
                    logger.warning("Delete call for gs://%s is still running; deferring to next sweep.", b_name)
                    return "deferred", b_name, "delete call did not return before the hard timeout"
                logger.warning("Deletion failed for gs://%s: %s", b_name, del_err)
                return _olm_fallback(bucket, b_name, str(del_err))

        try:
            with ThreadPoolExecutor(max_workers=self.config.concurrency) as executor:
                future_to_bucket = {
                    executor.submit(_delete_worker, b): b for b in ordered_buckets
                }

                for future in as_completed(future_to_bucket):
                    status, name, err = future.result()
                    with counter_lock:
                        completed_count += 1
                        if status == "deleted":
                            deleted_buckets.append(name)
                        elif status == "rcu_disabling":
                            rcu_disabling_buckets.append(name)
                        elif status in ("deferred", "budget"):
                            deferred_count += 1
                            if status == "budget":
                                time_budget_reached = True
                        elif status == "olm":
                            olm_buckets.append(name)
                        else:
                            failed_buckets.append({"bucket": name, "error": err or "unknown error"})

                        if (
                            completed_count % self.config.batch_size == 0
                            or completed_count == len(ordered_buckets)
                        ):
                            logger.info(
                                "[%s Progress] Processed %d/%d targeted buckets "
                                "(deleted=%d, rcu_disabling=%d, olm=%d, deferred=%d, failed=%d)...",
                                project_id,
                                completed_count,
                                len(ordered_buckets),
                                len(deleted_buckets),
                                len(rcu_disabling_buckets),
                                len(olm_buckets),
                                deferred_count,
                                len(failed_buckets),
                            )
        finally:
            deleter_executor.shutdown(wait=False, cancel_futures=True)

        return {
            "scanned": total_scanned,
            "eligible": total_eligible,
            "found": total_eligible,
            "deleted_count": len(deleted_buckets),
            "olm_count": len(olm_buckets),
            "rcu_disabling_count": len(rcu_disabling_buckets),
            "deferred_count": deferred_count,
            "failed_count": len(failed_buckets),
            "skipped_count": skipped_count,
            "protected_skipped_count": protected_skipped_count,
            "time_budget_reached": time_budget_reached,
            "deleted_buckets": deleted_buckets,
            "olm_buckets": olm_buckets,
            "rcu_disabling_buckets": rcu_disabling_buckets,
            "failed_buckets": failed_buckets,
        }
