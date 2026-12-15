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

"""Google Cloud Storage API client wrapper supporting multi-project operations."""

from concurrent.futures import ThreadPoolExecutor
import logging
import random
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Union
from urllib.parse import quote

try:
    from google.cloud import storage
    from google.cloud.storage.retry import DEFAULT_RETRY as _STORAGE_DEFAULT_RETRY
except ImportError:
    storage = None
    _STORAGE_DEFAULT_RETRY = None

try:
    from requests import exceptions as requests_exceptions
    from requests.adapters import HTTPAdapter
except ImportError:
    requests_exceptions = None
    HTTPAdapter = None

try:
    from google.auth import exceptions as auth_exceptions
except ImportError:
    auth_exceptions = None

logger = logging.getLogger(__name__)

_OBJECT_DELETE_BATCH_SIZE = 100
_HTTP_POOL_SIZE = 128
_REQUEST_TIMEOUT_SECONDS = 30
_MAX_API_ATTEMPTS = 5
_MAX_BUCKET_DELETE_ATTEMPTS = 20
_RETRYABLE_STATUS_CODES = (408, 429, 500, 502, 503, 504)
# HNS folder calls take ~1s each, so folder deletes within a bucket run in parallel.
_FOLDER_OP_PARALLELISM = 8
_FOLDER_LIST_CAP = 5000
# Trees with more folders than this, and few top-level folders, use server-side deleteRecursive.
_SEQUENTIAL_FOLDER_DELETE_LIMIT = 50
_RECURSIVE_POLL_SECONDS = 5.0
_MAX_RECURSIVE_POLLS_WITHOUT_DEADLINE = 24
_RUNNING_LRO_RETRY_SECONDS = 5.0
# GCS allows roughly one bucket create/delete request every 2 seconds per project.
DEFAULT_BUCKET_DELETE_INTERVAL_SECONDS = 2.0


class RapidCacheAttachedError(Exception):
    """Bucket cannot be deleted yet because a Rapid Cache Ultra instance is still attached."""


class EmptyingTimeoutError(TimeoutError):
    """Deadline reached while objects still remain in the bucket."""


class BucketDeleteDeferredError(Exception):
    """Bucket deletion is postponed to the next sweep (rate limit, folders, or async operation)."""


def _http_status_code(exc: Exception) -> Optional[int]:
    """Extract HTTP status code from a GCS/google-api-core exception if present."""
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code
    response = getattr(exc, "response", None)
    if response is not None:
        status = getattr(response, "status_code", None)
        if isinstance(status, int):
            return status
    return None


def _is_retryable(exc: Exception) -> bool:
    """Return True for throttling, transient server errors, and connection failures."""
    if isinstance(exc, (EmptyingTimeoutError, BucketDeleteDeferredError, RapidCacheAttachedError)):
        return False
    if _http_status_code(exc) in _RETRYABLE_STATUS_CODES:
        return True
    if isinstance(exc, ConnectionError):
        return True
    if requests_exceptions is not None and isinstance(
        exc,
        (
            requests_exceptions.ConnectionError,
            requests_exceptions.Timeout,
            requests_exceptions.ChunkedEncodingError,
        ),
    ):
        return True
    if auth_exceptions is not None and isinstance(exc, auth_exceptions.TransportError):
        return True
    return False


def _is_rapid_cache_error(exc: Exception) -> bool:
    """Return True if the error indicates an attached Rapid Cache Ultra instance."""
    msg = str(exc).lower()
    return "rapid_cache" in msg or "rapid cache" in msg


def _is_running_lro_error(exc: Exception) -> bool:
    """Return True if the bucket still has an unfinished long-running operation."""
    msg = str(exc).lower()
    return "long-running operation" in msg or "long running operation" in msg or "running_lro" in msg


def _is_hns_bucket(bucket: Any) -> bool:
    """Return True if the bucket metadata indicates Hierarchical Namespace is enabled."""
    if getattr(bucket, "hierarchical_namespace_enabled", False) is True:
        return True
    props = getattr(bucket, "_properties", None)
    if isinstance(props, dict):
        hns = props.get("hierarchicalNamespace")
        if isinstance(hns, dict) and hns.get("enabled"):
            return True
    return False


def _check_objects_deadline(deadline: Optional[float], bucket_name: str) -> None:
    """Raise EmptyingTimeoutError if the deadline elapsed while objects still remain."""
    if deadline is not None and time.monotonic() >= deadline:
        raise EmptyingTimeoutError(f"Deadline reached while objects remain in gs://{bucket_name}")


def _check_folders_deadline(deadline: Optional[float], bucket_name: str) -> None:
    """Defer to the next sweep if the deadline elapsed during folder cleanup (OLM can't help)."""
    if deadline is not None and time.monotonic() >= deadline:
        raise BucketDeleteDeferredError(f"Deadline reached while deleting folders in gs://{bucket_name}")


def _bounded_retry(deadline: Optional[float], cap: float = 60.0) -> Any:
    """Library retry policy whose total retry time stays within the remaining deadline."""
    if _STORAGE_DEFAULT_RETRY is None:
        return None
    remaining = cap if deadline is None else max(1.0, min(cap, deadline - time.monotonic()))
    with_timeout = getattr(_STORAGE_DEFAULT_RETRY, "with_timeout", None) or getattr(
        _STORAGE_DEFAULT_RETRY, "with_deadline", None
    )
    return with_timeout(remaining) if with_timeout else _STORAGE_DEFAULT_RETRY


def _parent_folder(name: str) -> Optional[str]:
    """Return the parent folder name ('a/b/' -> 'a/'), or None for a top-level folder."""
    trimmed = name.rstrip("/")
    if "/" not in trimmed:
        return None
    return trimmed.rsplit("/", 1)[0] + "/"


def _depth(name: str) -> int:
    return name.rstrip("/").count("/")


def _run_parallel(func: Callable[[Any], Any], items: List[Any]) -> List[Any]:
    """Run func over items with bounded parallelism and re-raise the first error."""
    if len(items) <= 1:
        return [func(item) for item in items]
    results: List[Any] = []
    first_error: Optional[BaseException] = None
    with ThreadPoolExecutor(max_workers=min(_FOLDER_OP_PARALLELISM, len(items))) as pool:
        for future in [pool.submit(func, item) for item in items]:
            try:
                results.append(future.result())
            except Exception as exc:  # pylint: disable=broad-except
                if first_error is None:
                    first_error = exc
    if first_error is not None:
        raise first_error
    return results


class _IntervalRateLimiter:
    """Thread-safe limiter that spaces calls at least `interval` seconds apart."""

    def __init__(self, interval: float) -> None:
        self._interval = max(0.0, float(interval))
        self._next_slot = 0.0
        self._lock = threading.Lock()

    def acquire(self, deadline: Optional[float]) -> bool:
        """Wait for the next slot. Returns False (without waiting) if it starts after deadline."""
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next_slot)
            if deadline is not None and slot >= deadline:
                return False
            self._next_slot = slot + self._interval
        wait = slot - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        return True

    def penalize(self, seconds: float) -> None:
        """Push the next slot out after throttling so all workers back off together."""
        if seconds <= 0:
            return
        with self._lock:
            self._next_slot = max(self._next_slot, time.monotonic() + seconds)


class GCSClient:
    """Wrapper around Google Cloud Storage client supporting multi-project operations."""

    def __init__(
        self,
        client_factory: Optional[Any] = None,
        bucket_delete_interval_seconds: float = DEFAULT_BUCKET_DELETE_INTERVAL_SECONDS,
    ) -> None:
        self._client_factory = client_factory or (
            lambda project_id: storage.Client(project=project_id) if storage else None
        )
        self._clients: Dict[str, Any] = {}
        self._clients_lock = threading.Lock()
        self._delete_interval = max(0.0, float(bucket_delete_interval_seconds))
        self._delete_limiters: Dict[str, _IntervalRateLimiter] = {}
        # Billing project per requester-pays bucket, sent as userProject on its raw JSON API calls.
        self._billing_projects: Dict[str, str] = {}
        self._stats_lock = threading.Lock()
        self._stats: Dict[str, int] = {
            "bucket_delete_throttled": 0,
            "api_retries": 0,
            "recursive_folder_deletes": 0,
            "folders_deleted": 0,
            "objects_deleted": 0,
        }

    def stats_snapshot(self) -> Dict[str, int]:
        """Return a copy of per-sweep API counters."""
        with self._stats_lock:
            return dict(self._stats)

    def _bump(self, key: str, amount: int = 1) -> None:
        with self._stats_lock:
            self._stats[key] = self._stats.get(key, 0) + amount

    def get_client(self, project_id: str) -> Any:
        with self._clients_lock:
            if project_id not in self._clients:
                if self._client_factory:
                    client = self._client_factory(project_id)
                    self._size_connection_pool(client)
                    self._clients[project_id] = client
                if not self._clients.get(project_id):
                    raise RuntimeError(
                        f"Google Cloud Storage client could not be initialized for project '{project_id}'. "
                        "Ensure 'google-cloud-storage' is installed and GCP credentials are configured."
                    )
            return self._clients[project_id]

    @staticmethod
    def _size_connection_pool(client: Any) -> None:
        """Raise the urllib3 pool size above worker concurrency (default pool is 10)."""
        if HTTPAdapter is None:
            return
        try:
            http_session = client._http
            existing = http_session.get_adapter("https://storage.googleapis.com")
        except Exception:  # pylint: disable=broad-except
            return
        # Keep custom adapters (for example mTLS) untouched.
        if type(existing) is HTTPAdapter:  # pylint: disable=unidiomatic-typecheck
            http_session.mount(
                "https://",
                HTTPAdapter(
                    pool_connections=_HTTP_POOL_SIZE,
                    pool_maxsize=_HTTP_POOL_SIZE,
                    max_retries=existing.max_retries,
                ),
            )

    def _resolve_bucket_client(self, bucket: Any) -> Optional[Any]:
        """Return the storage.Client associated with a Bucket object."""
        client = getattr(bucket, "client", None)
        if client is not None:
            return client
        project = getattr(bucket, "project", None)
        if project:
            return self.get_client(project)
        return None

    def _with_billing_project(self, bucket: Any, client: Any) -> Any:
        """Return a bucket handle that bills requester-pays requests to the bucket's own project.

        Requester-pays buckets need a userProject on every request from callers that can't
        assign billing on the bucket's project, such as the cleaner's service account.
        """
        if getattr(bucket, "requester_pays", False) is not True:
            return bucket
        billed = client.bucket(bucket.name, user_project=client.project)
        billed.reload(timeout=_REQUEST_TIMEOUT_SECONDS)
        with self._clients_lock:
            self._billing_projects[bucket.name] = client.project
        return billed

    def _delete_limiter(self, client: Any) -> _IntervalRateLimiter:
        key = str(getattr(client, "project", None) or "default")
        with self._clients_lock:
            limiter = self._delete_limiters.get(key)
            if limiter is None:
                limiter = _IntervalRateLimiter(self._delete_interval)
                self._delete_limiters[key] = limiter
            return limiter

    def list_buckets(self, project_id: str, prefix: str) -> List[Any]:
        """List all buckets in project matching the given prefix."""
        client = self.get_client(project_id)
        logger.info("Querying GCS buckets in '%s' matching prefix '%s'...", project_id, prefix)
        return list(client.list_buckets(prefix=prefix))

    def _api_request(
        self,
        client: Any,
        method: str,
        path: str,
        query_params: Optional[Dict[str, Any]] = None,
        deadline: Optional[float] = None,
    ) -> Any:
        """Issue a GCS JSON API v1 request, retrying throttling/transient errors with backoff."""
        connection = getattr(client, "_connection", None)
        if connection is None:
            return {}
        params = dict(query_params or {})
        parts = path.split("/")
        if len(parts) > 2 and parts[1] == "b":
            with self._clients_lock:
                billing_project = self._billing_projects.get(parts[2])
            if billing_project:
                params.setdefault("userProject", billing_project)
        for attempt in range(_MAX_API_ATTEMPTS):
            try:
                return connection.api_request(
                    method=method,
                    path=path,
                    query_params=dict(params),
                    timeout=_REQUEST_TIMEOUT_SECONDS,
                )
            except Exception as exc:
                if attempt == _MAX_API_ATTEMPTS - 1 or not _is_retryable(exc):
                    raise
                backoff = min(2.0 ** attempt, 16.0) * (0.5 + random.random() / 2)
                if deadline is not None and time.monotonic() + backoff >= deadline:
                    raise
                self._bump("api_retries")
                time.sleep(backoff)
        return {}

    def _list_resource_names(
        self,
        client: Any,
        path: str,
        deadline: Optional[float],
        extra: Optional[Dict[str, Any]] = None,
        max_items: Optional[int] = None,
    ) -> Optional[List[str]]:
        """List 'name' fields of a paginated collection; None if unsupported for this bucket.

        Stops early once max_items names were collected (the result is then truncated).
        """
        names: List[str] = []
        page_token: Optional[str] = None
        while True:
            _check_folders_deadline(deadline, path)
            params: Dict[str, Any] = {"pageSize": 1000, **(extra or {})}
            if page_token:
                params["pageToken"] = page_token
            try:
                resp = self._api_request(client, "GET", path, query_params=params, deadline=deadline)
            except Exception as exc:
                # Flat buckets answer 409/400 on the folders API.
                if _http_status_code(exc) in (400, 404, 409, 412):
                    return None
                raise
            for item in (resp or {}).get("items", []):
                name = item.get("name")
                if name:
                    names.append(name)
            page_token = (resp or {}).get("nextPageToken")
            if not page_token or (max_items is not None and len(names) >= max_items):
                return names

    def _delete_all_objects(
        self, bucket: Any, client: Any, deadline: Optional[float], root_only: bool = False
    ) -> int:
        """Manually empty objects (all versions) in batches of 100.

        Avoids google-cloud-storage's 256-object cap on bucket.delete(force=True).
        With root_only, only top-level objects are listed (folders are deleted server-side).
        """
        total_deleted = 0
        batch: List[Any] = []

        def _flush_batch(blobs_to_delete: List[Any]) -> int:
            _check_objects_deadline(deadline, bucket.name)
            try:
                with client.batch():
                    for blob in blobs_to_delete:
                        blob.delete(client=client)
                return len(blobs_to_delete)
            except Exception as batch_err:  # pylint: disable=broad-except
                # Batch sub-requests are not retried; redo per object with bounded retries,
                # ignoring objects that are already gone.
                logger.info("Batch delete on gs://%s failed (%s); retrying per object.", bucket.name, batch_err)
            for blob in blobs_to_delete:
                _check_objects_deadline(deadline, bucket.name)
                try:
                    blob.delete(client=client, timeout=_REQUEST_TIMEOUT_SECONDS, retry=_bounded_retry(deadline))
                except Exception as exc:
                    if _http_status_code(exc) != 404:
                        raise
            return len(blobs_to_delete)

        list_kwargs: Dict[str, Any] = {
            "versions": True,
            "page_size": 1000,
            "fields": "items(name,generation),nextPageToken",
            "timeout": _REQUEST_TIMEOUT_SECONDS,
            "retry": _bounded_retry(deadline),
        }
        if root_only:
            list_kwargs["delimiter"] = "/"

        for blob in client.list_blobs(bucket, **list_kwargs):
            _check_objects_deadline(deadline, bucket.name)
            batch.append(blob)
            if len(batch) >= _OBJECT_DELETE_BATCH_SIZE:
                total_deleted += _flush_batch(batch)
                batch = []

        if batch:
            total_deleted += _flush_batch(batch)

        if total_deleted > 0:
            self._bump("objects_deleted", total_deleted)
            logger.info("Deleted %d objects from gs://%s", total_deleted, bucket.name)
        return total_deleted

    def _delete_managed_folders(self, bucket: Any, client: Any, deadline: Optional[float]) -> int:
        """Delete all managed folders in the bucket deepest-first."""
        names = self._list_resource_names(client, f"/b/{bucket.name}/managedFolders", deadline)
        if not names:
            return 0

        names.sort(key=_depth, reverse=True)
        deleted = 0
        for name in names:
            _check_folders_deadline(deadline, bucket.name)
            try:
                self._api_request(
                    client,
                    "DELETE",
                    f"/b/{bucket.name}/managedFolders/{quote(name, safe='')}",
                    query_params={"allowNonEmpty": "true"},
                    deadline=deadline,
                )
                deleted += 1
            except Exception as exc:
                if _http_status_code(exc) == 404:
                    continue
                raise

        logger.info("Deleted %d managed folders from gs://%s", deleted, bucket.name)
        return deleted

    def _start_recursive_folder_delete(
        self, bucket: Any, client: Any, roots: List[str], deadline: Optional[float]
    ) -> int:
        """Start server-side deleteRecursive operations on folders (deletes nested content)."""

        def _start_one(name: str) -> int:
            _check_folders_deadline(deadline, bucket.name)
            try:
                self._api_request(
                    client,
                    "POST",
                    f"/b/{bucket.name}/folders/{quote(name, safe='')}/deleteRecursive",
                    deadline=deadline,
                )
                return 1
            except Exception as exc:
                code = _http_status_code(exc)
                if code == 404:
                    return 0
                if code in (409, 412):
                    # An earlier recursive delete on this folder is still running.
                    return 1
                raise

        started = sum(_run_parallel(_start_one, roots))
        if started:
            self._bump("recursive_folder_deletes", started)
            logger.info("Started recursive delete of %d folders on gs://%s", started, bucket.name)
        return started

    def _delete_folders_by_level(
        self, bucket: Any, client: Any, folders: List[str], deadline: Optional[float]
    ) -> bool:
        """Delete HNS folders deepest level first, in parallel within a level.

        Returns True if a recursive delete had to be started for a non-empty folder.
        """
        levels: Dict[int, List[str]] = {}
        for name in folders:
            levels.setdefault(_depth(name), []).append(name)

        def _delete_one(name: str) -> str:
            _check_folders_deadline(deadline, bucket.name)
            try:
                self._api_request(
                    client, "DELETE", f"/b/{bucket.name}/folders/{quote(name, safe='')}", deadline=deadline
                )
                return "deleted"
            except Exception as exc:
                code = _http_status_code(exc)
                if code == 404:
                    return "gone"
                if code == 409:
                    # Folder still has content; let the server remove it recursively.
                    started = self._start_recursive_folder_delete(bucket, client, [name], deadline)
                    return "recursive" if started else "gone"
                raise

        outcomes: List[str] = []
        for depth in sorted(levels, reverse=True):
            outcomes.extend(_run_parallel(_delete_one, levels[depth]))
        deleted = outcomes.count("deleted")
        if deleted:
            self._bump("folders_deleted", deleted)
            logger.info("Deleted %d HNS folders from gs://%s", deleted, bucket.name)
        return "recursive" in outcomes

    def _wait_for_folders_gone(self, bucket: Any, client: Any, deadline: Optional[float]) -> None:
        """Poll until recursive folder deletes finish; defer to the next sweep at the deadline."""
        polls = 0
        while True:
            resp = self._api_request(
                client, "GET", f"/b/{bucket.name}/folders", query_params={"pageSize": 1}, deadline=deadline
            )
            if not (resp or {}).get("items"):
                return
            polls += 1
            out_of_time = (
                deadline is not None and time.monotonic() + _RECURSIVE_POLL_SECONDS >= deadline
            ) or (deadline is None and polls >= _MAX_RECURSIVE_POLLS_WITHOUT_DEADLINE)
            if out_of_time:
                raise BucketDeleteDeferredError(
                    f"Recursive folder delete still running on gs://{bucket.name}; next sweep deletes the bucket"
                )
            time.sleep(_RECURSIVE_POLL_SECONDS)

    def _empty_hns_bucket(self, bucket: Any, client: Any, deadline: Optional[float]) -> None:
        """Empty an HNS/zonal bucket: objects, managed folders, and folders."""
        folders = (
            self._list_resource_names(client, f"/b/{bucket.name}/folders", deadline, max_items=_FOLDER_LIST_CAP)
            or []
        )
        truncated = len(folders) >= _FOLDER_LIST_CAP
        if truncated:
            roots = self._list_resource_names(
                client, f"/b/{bucket.name}/folders", deadline, extra={"delimiter": "/"}
            ) or []
        else:
            known = set(folders)
            roots = [name for name in folders if _parent_folder(name) not in known]

        use_recursive = truncated or (
            len(folders) > _SEQUENTIAL_FOLDER_DELETE_LIMIT and len(roots) * 4 <= len(folders)
        )
        if use_recursive:
            # Deep trees: the server deletes nested folders and objects; root objects remain for us.
            self._delete_managed_folders(bucket, client, deadline)
            self._start_recursive_folder_delete(bucket, client, roots, deadline)
            self._delete_all_objects(bucket, client, deadline, root_only=True)
            self._wait_for_folders_gone(bucket, client, deadline)
            return

        self._delete_all_objects(bucket, client, deadline)
        self._delete_managed_folders(bucket, client, deadline)
        if folders and self._delete_folders_by_level(bucket, client, folders, deadline):
            self._wait_for_folders_gone(bucket, client, deadline)

    def _attached_rapid_caches(self, bucket: Any, client: Any, deadline: Optional[float]) -> List[str]:
        """List Rapid Cache Ultra instances and request an async disable for active ones.

        Returns a status string per attached cache, or an empty list if none are attached.
        """
        caches: List[Dict[str, Any]] = []
        page_token: Optional[str] = None
        while True:
            params: Dict[str, Any] = {}
            if page_token:
                params["pageToken"] = page_token
            try:
                resp = self._api_request(
                    client, "GET", f"/b/{bucket.name}/rapidCaches", query_params=params, deadline=deadline
                )
            except Exception as exc:
                # Buckets without Rapid Cache answer 400 ("Rapid Cache feature is disabled").
                if _http_status_code(exc) in (400, 404):
                    return []
                raise
            caches.extend((resp or {}).get("items", []))
            page_token = (resp or {}).get("nextPageToken")
            if not page_token:
                break

        statuses: List[str] = []
        for cache in caches:
            cache_id = cache.get("rapidCacheId") or cache.get("zone")
            if not cache_id:
                continue
            state = str(cache.get("state", "")).lower()
            if state == "disabled":
                statuses.append(f"{cache_id}(disabled)")
                continue
            try:
                self._api_request(
                    client,
                    "POST",
                    f"/b/{bucket.name}/rapidCaches/{quote(str(cache_id), safe='')}/disable",
                    deadline=deadline,
                )
                logger.info(
                    "Triggered async Rapid Cache disable on gs://%s/%s (was %s)",
                    bucket.name,
                    cache_id,
                    state or "unknown",
                )
                statuses.append(f"{cache_id}(disable_requested)")
            except Exception as exc:
                if _http_status_code(exc) in (404, 409, 412):
                    statuses.append(f"{cache_id}({state or 'disabling'})")
                else:
                    raise
        return statuses

    def _raise_if_rapid_cache_attached(self, bucket: Any, client: Any, deadline: Optional[float]) -> None:
        """Raise RapidCacheAttachedError if an RCU cache is attached (requesting disable first)."""
        try:
            caches = self._attached_rapid_caches(bucket, client, deadline)
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("Could not check Rapid Caches on gs://%s: %s", bucket.name, exc)
            return
        if caches:
            raise RapidCacheAttachedError(f"RCU cache(s) still attached on gs://{bucket.name}: {', '.join(caches)}")

    def _delete_empty_bucket(self, bucket: Any, client: Any, deadline: Optional[float]) -> None:
        """Delete the bucket within the per-project rate limit, retrying transient errors."""
        limiter = self._delete_limiter(client)
        for _ in range(_MAX_BUCKET_DELETE_ATTEMPTS):
            if not limiter.acquire(deadline):
                raise BucketDeleteDeferredError(
                    f"No bucket-delete slot before the deadline for gs://{bucket.name} (rate limit)"
                )
            try:
                bucket.delete(force=False, timeout=_REQUEST_TIMEOUT_SECONDS, retry=None)
                return
            except Exception as exc:
                if _http_status_code(exc) == 404:
                    return
                if _is_running_lro_error(exc):
                    # A recursive folder delete is finishing; retry shortly or defer.
                    if deadline is not None and time.monotonic() + _RUNNING_LRO_RETRY_SECONDS >= deadline:
                        raise BucketDeleteDeferredError(
                            f"gs://{bucket.name} still has a running operation; next sweep deletes it"
                        ) from exc
                    time.sleep(_RUNNING_LRO_RETRY_SECONDS)
                    continue
                if not _is_retryable(exc):
                    raise
                if _http_status_code(exc) == 429:
                    self._bump("bucket_delete_throttled")
                limiter.penalize(self._delete_interval * 2)
        raise BucketDeleteDeferredError(f"Bucket delete kept failing transiently for gs://{bucket.name}")

    def delete_bucket(self, bucket: Any, force: bool = True, deadline: Optional[float] = None) -> None:
        """Empty and delete a bucket of any type (flat, HNS, zonal, or RCU).

        Raises:
          RapidCacheAttachedError: an RCU cache is still attached (disable was requested if needed).
          BucketDeleteDeferredError: retry next sweep (rate limit, folders, or running operation).
          EmptyingTimeoutError: deadline hit while objects remain.
        """
        if deadline is not None and time.monotonic() >= deadline:
            raise BucketDeleteDeferredError(f"Deadline reached before starting gs://{bucket.name}")

        client = self._resolve_bucket_client(bucket)
        if client is None:
            raise RuntimeError(f"No storage client available for gs://{bucket.name}")
        bucket = self._with_billing_project(bucket, client)
        is_hns = _is_hns_bucket(bucket)

        if is_hns:
            # RCU buckets are HNS. Request the (hours-long) cache disable before doing other work.
            self._raise_if_rapid_cache_attached(bucket, client, deadline)

        if force:
            if is_hns:
                self._empty_hns_bucket(bucket, client, deadline)
            else:
                self._delete_all_objects(bucket, client, deadline)
                self._delete_managed_folders(bucket, client, deadline)

        try:
            self._delete_empty_bucket(bucket, client, deadline)
        except (BucketDeleteDeferredError, RapidCacheAttachedError):
            raise
        except Exception as exc:
            if _is_rapid_cache_error(exc):
                self._raise_if_rapid_cache_attached(bucket, client, deadline)
            if force and not is_hns and _http_status_code(exc) == 409:
                # HNS flag may be missing from list metadata; clean folders and retry once.
                folders = self._list_resource_names(client, f"/b/{bucket.name}/folders", deadline)
                if folders:
                    self._raise_if_rapid_cache_attached(bucket, client, deadline)
                    self._empty_hns_bucket(bucket, client, deadline)
                    self._delete_empty_bucket(bucket, client, deadline)
                    return
            raise

    def apply_lifecycle_rule(self, bucket: Any, age_days: Union[int, float] = 1) -> None:
        """Apply an Object Lifecycle Management (OLM) rule so GCS deletes leftover objects."""
        client = self._resolve_bucket_client(bucket)
        if client is not None:
            bucket = self._with_billing_project(bucket, client)
        days_int = max(1, int(round(age_days)))
        rule = {
            "action": {"type": "Delete"},
            "condition": {"age": days_int},
        }
        existing_rules = list(getattr(bucket, "lifecycle_rules", []) or [])
        if rule in existing_rules:
            logger.info("Fallback %d-day OLM rule already present on gs://%s", days_int, bucket.name)
            return
        existing_rules.append(rule)
        bucket.lifecycle_rules = existing_rules
        bucket.patch(timeout=15)
        logger.info("Applied fallback %d-day OLM deletion rule to gs://%s", days_int, bucket.name)
