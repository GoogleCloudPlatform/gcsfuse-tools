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

import logging
import threading
import time
from typing import Any, Dict, List, Optional, Union
from urllib.parse import quote

try:
    from google.cloud import storage
except ImportError:
    storage = None

try:
    from requests.adapters import HTTPAdapter
except ImportError:
    HTTPAdapter = None

logger = logging.getLogger(__name__)

_OBJECT_DELETE_BATCH_SIZE = 100
_HTTP_POOL_SIZE = 64


class RapidCacheAttachedError(Exception):
    """Raised when a bucket cannot be deleted yet because a Rapid Cache Ultra instance is still attached."""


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


def _is_rapid_cache_error(exc: Exception) -> bool:
    """Return True if the error indicates an attached Rapid Cache Ultra instance."""
    msg = str(exc).lower()
    return "rapid_cache" in msg or "rapid cache" in msg or "bucket_has_rapid_cache" in msg


def _is_hns_bucket(bucket: Any) -> bool:
    """Return True if the bucket metadata indicates Hierarchical Namespace is enabled."""
    if getattr(bucket, "hierarchical_namespace_enabled", False):
        return True
    props = getattr(bucket, "_properties", None)
    if isinstance(props, dict):
        hns = props.get("hierarchicalNamespace")
        if isinstance(hns, dict) and hns.get("enabled"):
            return True
    return False


def _check_deadline(deadline: Optional[float], bucket_name: str) -> None:
    """Raise TimeoutError if the per-bucket or sweep deadline has elapsed."""
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError(f"Deletion deadline reached while emptying gs://{bucket_name}")


class GCSClient:
    """Wrapper around Google Cloud Storage client supporting multi-project operations."""

    def __init__(self, client_factory: Optional[Any] = None) -> None:
        self._client_factory = client_factory or (
            lambda project_id: storage.Client(project=project_id) if storage else None
        )
        self._clients: Dict[str, Any] = {}
        self._clients_lock = threading.Lock()

    def get_client(self, project_id: str) -> Any:
        with self._clients_lock:
            if project_id not in self._clients:
                if self._client_factory:
                    client = self._client_factory(project_id)
                    # Size urllib3 connection pool above max concurrency to avoid pool churn.
                    http_session = getattr(client, "_http", None)
                    if HTTPAdapter is not None and http_session is not None and hasattr(http_session, "mount"):
                        adapter = HTTPAdapter(pool_connections=_HTTP_POOL_SIZE, pool_maxsize=_HTTP_POOL_SIZE)
                        http_session.mount("https://", adapter)
                        http_session.mount("http://", adapter)
                    self._clients[project_id] = client
                if not self._clients.get(project_id):
                    raise RuntimeError(
                        f"Google Cloud Storage client could not be initialized for project '{project_id}'. "
                        "Ensure 'google-cloud-storage' is installed and GCP credentials are configured."
                    )
            return self._clients[project_id]

    def _resolve_bucket_client(self, bucket: Any) -> Optional[Any]:
        """Return the storage.Client associated with a Bucket object."""
        client = getattr(bucket, "client", None)
        if client is not None:
            return client
        project = getattr(bucket, "project", None)
        if project:
            return self.get_client(project)
        return None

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
    ) -> Any:
        """Issue an authenticated GCS JSON API v1 request using the storage client's connection."""
        connection = getattr(client, "_connection", None)
        if connection is None:
            return {}
        return connection.api_request(
            method=method,
            path=path,
            query_params=query_params or {},
        )

    def _delete_all_objects(self, bucket: Any, deadline: Optional[float] = None) -> int:
        """Manually empty all objects (including non-current versions) in batches of 100.

        Avoids google-cloud-storage's 256-object cap on bucket.delete(force=True).
        """
        client = self._resolve_bucket_client(bucket)
        if client is None:
            return 0

        total_deleted = 0
        batch: List[Any] = []

        def _flush_batch(blobs_to_delete: List[Any]) -> int:
            if not blobs_to_delete:
                return 0
            _check_deadline(deadline, bucket.name)
            try:
                with client.batch():
                    for blob in blobs_to_delete:
                        blob.delete(client=client)
            except Exception as batch_err:
                if _http_status_code(batch_err) == 404:
                    # Fall back to per-blob deletion ignoring already-deleted objects.
                    bucket.delete_blobs(
                        blobs_to_delete,
                        on_error=lambda _b: None,
                        client=client,
                        preserve_generation=True,
                    )
                else:
                    raise
            return len(blobs_to_delete)

        for blob in client.list_blobs(bucket, versions=True, page_size=1000):
            _check_deadline(deadline, bucket.name)
            batch.append(blob)
            if len(batch) >= _OBJECT_DELETE_BATCH_SIZE:
                total_deleted += _flush_batch(batch)
                batch = []

        if batch:
            total_deleted += _flush_batch(batch)

        if total_deleted > 0:
            logger.info("Deleted %d objects from gs://%s", total_deleted, bucket.name)
        return total_deleted

    def _delete_managed_folders(self, bucket: Any, deadline: Optional[float] = None) -> int:
        """Delete all managed folders in the bucket deepest-first."""
        client = self._resolve_bucket_client(bucket)
        if client is None or getattr(client, "_connection", None) is None:
            return 0

        folder_names: List[str] = []
        page_token: Optional[str] = None
        while True:
            _check_deadline(deadline, bucket.name)
            params: Dict[str, Any] = {}
            if page_token:
                params["pageToken"] = page_token
            try:
                resp = self._api_request(
                    client, "GET", f"/b/{bucket.name}/managedFolders", query_params=params
                )
            except Exception as exc:
                if _http_status_code(exc) in (400, 404, 412):
                    return 0
                raise
            for item in (resp or {}).get("items", []):
                name = item.get("name")
                if name:
                    folder_names.append(name)
            page_token = (resp or {}).get("nextPageToken")
            if not page_token:
                break

        if not folder_names:
            return 0

        # Delete child managed folders before parent folders.
        folder_names.sort(key=lambda n: n.rstrip("/").count("/"), reverse=True)
        deleted = 0
        for name in folder_names:
            _check_deadline(deadline, bucket.name)
            encoded = quote(name, safe="")
            try:
                self._api_request(
                    client,
                    "DELETE",
                    f"/b/{bucket.name}/managedFolders/{encoded}",
                    query_params={"allowNonEmpty": "true"},
                )
                deleted += 1
            except Exception as exc:
                if _http_status_code(exc) == 404:
                    continue
                raise

        if deleted > 0:
            logger.info("Deleted %d managed folders from gs://%s", deleted, bucket.name)
        return deleted

    def _delete_hns_folders(self, bucket: Any, deadline: Optional[float] = None) -> int:
        """Delete all Hierarchical Namespace (HNS) folders in the bucket deepest-first."""
        client = self._resolve_bucket_client(bucket)
        if client is None or getattr(client, "_connection", None) is None:
            return 0

        folder_names: List[str] = []
        page_token: Optional[str] = None
        while True:
            _check_deadline(deadline, bucket.name)
            params: Dict[str, Any] = {}
            if page_token:
                params["pageToken"] = page_token
            try:
                resp = self._api_request(
                    client, "GET", f"/b/{bucket.name}/folders", query_params=params
                )
            except Exception as exc:
                if _http_status_code(exc) in (400, 404, 412):
                    return 0
                raise
            for item in (resp or {}).get("items", []):
                name = item.get("name")
                if name:
                    folder_names.append(name)
            page_token = (resp or {}).get("nextPageToken")
            if not page_token:
                break

        if not folder_names:
            return 0

        # Delete deepest child folders first so parent deletions succeed cleanly.
        folder_names.sort(key=lambda n: n.rstrip("/").count("/"), reverse=True)
        deleted = 0
        for name in folder_names:
            _check_deadline(deadline, bucket.name)
            encoded = quote(name, safe="")
            try:
                self._api_request(client, "DELETE", f"/b/{bucket.name}/folders/{encoded}")
                deleted += 1
            except Exception as exc:
                code = _http_status_code(exc)
                if code == 404:
                    continue
                if code == 409:
                    # Fallback to server-side recursive folder delete if non-empty.
                    try:
                        self._api_request(
                            client, "POST", f"/b/{bucket.name}/folders/{encoded}/deleteRecursive"
                        )
                        deleted += 1
                        continue
                    except Exception as rec_exc:
                        if _http_status_code(rec_exc) == 404:
                            continue
                        raise
                raise

        if deleted > 0:
            logger.info("Deleted %d HNS folders from gs://%s", deleted, bucket.name)
        return deleted

    def _disable_rapid_caches(self, bucket: Any) -> List[str]:
        """List attached Rapid Cache Ultra instances and trigger async disable for active ones.

        Returns a list of cache status strings for all attached caches, or empty list if none.
        """
        client = self._resolve_bucket_client(bucket)
        if client is None or getattr(client, "_connection", None) is None:
            return []

        caches: List[Dict[str, Any]] = []
        page_token: Optional[str] = None
        while True:
            params: Dict[str, Any] = {}
            if page_token:
                params["pageToken"] = page_token
            try:
                resp = self._api_request(
                    client, "GET", f"/b/{bucket.name}/rapidCaches", query_params=params
                )
            except Exception as exc:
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
            encoded = quote(str(cache_id), safe="")
            try:
                self._api_request(
                    client, "POST", f"/b/{bucket.name}/rapidCaches/{encoded}/disable"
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

    def delete_bucket(
        self, bucket: Any, force: bool = True, deadline: Optional[float] = None
    ) -> None:
        """Empty and delete a bucket of any type (flat, HNS, zonal, or RCU).

        For RCU buckets with an attached cache, empties objects/folders, triggers
        asynchronous cache disable if still active, and raises RapidCacheAttachedError
        so a subsequent sweep deletes the bucket once GCS detaches the cache.
        """
        _check_deadline(deadline, bucket.name)
        is_hns = _is_hns_bucket(bucket)

        if force:
            self._delete_all_objects(bucket, deadline=deadline)
            self._delete_managed_folders(bucket, deadline=deadline)
            if is_hns:
                self._delete_hns_folders(bucket, deadline=deadline)

        _check_deadline(deadline, bucket.name)
        try:
            bucket.delete(force=False)
            return
        except Exception as exc:
            code = _http_status_code(exc)
            if code == 404:
                return

            if code == 409 or _is_rapid_cache_error(exc):
                caches = self._disable_rapid_caches(bucket)
                if caches:
                    raise RapidCacheAttachedError(
                        f"RCU cache(s) still attached on gs://{bucket.name}: {', '.join(caches)}"
                    ) from exc

                # If HNS flag was omitted in list metadata, attempt HNS folder cleanup and retry once.
                if force and not is_hns and self._delete_hns_folders(bucket, deadline=deadline) > 0:
                    _check_deadline(deadline, bucket.name)
                    try:
                        bucket.delete(force=False)
                        return
                    except Exception as retry_exc:
                        if _http_status_code(retry_exc) == 404:
                            return
                        raise
            raise

    def apply_lifecycle_rule(self, bucket: Any, age_days: Union[int, float] = 1) -> None:
        """Apply an Object Lifecycle Management (OLM) rule to auto-delete objects."""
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
        bucket.patch()
        logger.info("Applied fallback %d-day OLM deletion rule to gs://%s", days_int, bucket.name)
