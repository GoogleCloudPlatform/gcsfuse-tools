# Google Cloud Storage Orphan Bucket Cleaner (`bucket-cleaner`)

An enterprise-grade Cloud Run / Cloud Functions (Gen 2) microservice designed to sweep and delete orphaned `gcsfuse-e2e-*` test buckets across Google Cloud Storage projects (`gcs-fuse-test` and `gcs-fuse-test-ml`).

Orphan test buckets accumulate when Kokoro CI runs or developer presubmits are interrupted, cancelled, or aborted (such as when new commits supersede previous presubmit jobs with `SIGKILL`). `bucket-cleaner` runs on a scheduled cadence (Daily at 00:00 UTC) to identify buckets older than the retention threshold (default: 3 days) and destroy them.

---

## Key Features

1. **Per-Project Deployment**: Each project (`gcs-fuse-test`, `gcs-fuse-test-ml`) runs its own `bucket-cleaner` service and scheduler, and sweeps only its own buckets.
2. **Server-Side Prefix Filtering**: Queries Cloud Storage directly with prefix `gcsfuse-e2e-` to eliminate unnecessary listing overhead.
3. **Age-Based Retention Policy**: Only buckets older than `age_days` (default and minimum: 3 days) are targeted, oldest first, so running CI jobs are never touched. The `gcsfuse-e2e-` prefix and the 3-day minimum are enforced in code.
4. **All Bucket Types**: Flat, HNS, zonal, and RCU buckets. Objects (all versions) are deleted in batches of 100 (no 256-object limit), then managed folders, then HNS folders. Folder trees with more than 50 folders are removed with server-side `deleteRecursive`.
5. **Stateless RCU Handling**: If a Rapid Cache Ultra cache is attached, the sweep requests an async cache disable and moves on. A later sweep deletes the bucket once GCS detaches the cache. Nothing is stored between sweeps.
6. **Rate Limit Aware**: GCS allows about one bucket create/delete every 2 seconds per project, so bucket deletes are spaced `bucket_delete_interval_seconds` (default 2s) apart and retried on 429. Buckets that miss their slot are retried on the next sweep.
7. **OLM Fallback**: If objects are still left when the per-bucket timeout expires, a 1-day **Object Lifecycle Management (OLM)** delete rule is added so GCS removes them before the next sweep.
8. **Label Guard**: Buckets labeled `keep=true`, `do_not_delete=true`, or `do-not-delete=true` are skipped.
9. **Zero-Trust Security**: Cloud Run endpoint requires strict OIDC bearer token authentication via Cloud Scheduler.

## Limits and Timeouts

| Setting | Value | Notes |
| :--- | :--- | :--- |
| Schedule | `0 0 * * *` UTC | Once a day. |
| Cloud Scheduler attempt deadline | 1800s | Maximum for HTTP targets. |
| Sweep time budget (`max_runtime_seconds`) | 1700s | No new bucket starts after this; in-flight buckets finish within their own timeout. |
| Per-bucket timeout (`bucket_delete_timeout`) | 120s | Plus a 45s grace before a stuck call is treated as hung. |
| Bucket delete spacing (`bucket_delete_interval_seconds`) | 2s | Caps one sweep at roughly 850 bucket deletes per project. |
| Cloud Run | `--timeout=3600s --max-instances=1 --concurrency=1` | Prevents overlapping sweeps. |

Sweep results are reported as `deleted`, `rcu_disabling` (cache disable in progress), `deferred` (retried next sweep), `olm`, and `failed`.

---

## Architecture & Invocation Flow

```
+-----------------------------------------------------------------------------------------+
|                                  gcs-fuse-test                                          |
|                                                                                         |
|  +------------------------+      OIDC Bearer Token       +---------------------------+  |
|  |    Cloud Scheduler     | ---------------------------> |     Cloud Run Service     |  |
|  | (bucket-cleaner-sched) |    (Audience: Cloud Run)     |    (bucket-cleaner-sa)    |  |
|  |     [0 0 * * *]        |                              |   [concurrency: 16]       |  |
|  +------------------------+                              +-------------+-------------+  |
|                                                                        |                |
|                                           +----------------------------+------------+   |
|                                           |                                         |   |
|                                           v                                         v   |
|                                +---------------------+                   +--------------------+
|                                |    gcs-fuse-test    |                   |  gcs-fuse-test-ml  |
|                                | (gcsfuse-e2e-* >3d) |                   | (gcsfuse-e2e-* >3d)|
|                                +---------------------+                   +--------------------+
+-----------------------------------------------------------------------------------------+
```

---

## IAM Roles & Permissions

| Identity | Recommended Service Account | Roles Required | Purpose |
| :--- | :--- | :--- | :--- |
| **Cloud Run Runner** | `bucket-cleaner-sa@gcs-fuse-test.iam.gserviceaccount.com` | `roles/storage.admin`<br/>`roles/logging.logWriter`<br/>`roles/serviceusage.serviceUsageConsumer` | List, inspect, and delete buckets across target projects; bill requester-pays bucket requests to the bucket's own project; write structured logs. |
| **Cloud Scheduler Invoker** | `bucket-cleaner-sched@gcs-fuse-test.iam.gserviceaccount.com` | `roles/run.invoker` | Generate OIDC token to invoke Cloud Run endpoint. |

> [!NOTE]
> To allow the runner SA to clean `gcs-fuse-test-ml`, grant `roles/storage.admin` on `gcs-fuse-test-ml`:
> ```bash
> gcloud projects add-iam-policy-binding gcs-fuse-test-ml \
>     --member="serviceAccount:bucket-cleaner-sa@gcs-fuse-test.iam.gserviceaccount.com" \
>     --role="roles/storage.admin"
> ```

---

## Deployment Quickstart

### Automated Deployment via `deploy.sh`

```bash
cd cloud-run-services/bucket-cleaner

# Deploy to gcs-fuse-test with automatic IAM role assignment
./deploy.sh --project gcs-fuse-test -y
```

### Options Supported by `deploy.sh`
* `-p, --project`: Target host project ID (default: `gcs-fuse-test`).
* `-r, --region`: GCP region (default: `us-central1`).
* `-s, --schedule`: Cron schedule expression (default: `0 0 * * *` — daily at midnight UTC).
* `--age-days`: Retention threshold in days (default: `3`).
* `-d, --dry-run`: Deploy with default invocation in simulation mode.

---

## Configuration & API Reference

### Request Payload Schema

```json
{
  "projects": ["gcs-fuse-test", "gcs-fuse-test-ml"],
  "bucket_prefix": "gcsfuse-e2e-",
  "age_days": 3,
  "dry_run": false,
  "concurrency": 16,
  "batch_size": 50,
  "apply_olm_fallback": true
}
```

### Manual Triggering

#### 1. Via Cloud Scheduler (On-Demand Sweep)
```bash
gcloud scheduler jobs run bucket-cleaner-scheduler \
    --project gcs-fuse-test \
    --location us-central1
```

#### 2. Via Authenticated Cloud Run Proxy (with Dry-Run)
```bash
gcloud run services proxy bucket-cleaner \
    --project gcs-fuse-test \
    --region us-central1 \
    -- http://localhost:8080/ \
    -H "Content-Type: application/json" \
    -d '{"dry_run": true, "age_days": 3}'
```

---

## Local Development & Testing

Run unit tests 100% offline (no cloud dependencies required):

```bash
cd cloud-run-services/bucket-cleaner
python3 -m unittest discover -s tests -v
```
