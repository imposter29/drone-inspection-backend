# Drone Warehouse Inspection Backend

A serverless backend for managing **drone warehouse inspections** on AWS. Drones
fly inspections of warehouses and capture images; this service records who
inspected what, lets you list inspections by warehouse or by drone, and lets
clients upload inspection images directly to object storage via pre-signed URLs.

The entire backend runs without a single managed server: API Gateway routes HTTP
requests to one Lambda function, which persists structured data in DynamoDB and
stores image bytes in S3.

---

## Table of Contents

- [Architecture](#architecture)
- [Tech Stack](#tech-stack)
- [Data Model — How Associations Are Modeled in DynamoDB](#data-model--how-associations-are-modeled-in-dynamodb)
- [Access Patterns](#access-patterns)
- [API Endpoints](#api-endpoints)
- [Presigned URL Upload Flow](#presigned-url-upload-flow)
- [Security](#security)
- [Design Decisions & Trade-offs](#design-decisions--trade-offs)
- [Deployment](#deployment)
- [Testing](#testing)

---

## Architecture

A client talks only to API Gateway. API Gateway invokes a single Lambda router,
which reads and writes DynamoDB (structured metadata) and mints pre-signed S3
URLs (image bytes). Image bytes are uploaded by the client **straight to S3** and
never traverse Lambda.

```
                                   ┌───────────────────────────┐
                                   │         AWS Cloud         │
                                   │                           │
  ┌──────────┐   HTTPS   ┌─────────┴──────────┐   invoke   ┌────┴──────────┐
  │          │ ────────► │    API Gateway     │ ─────────► │               │
  │  Client  │           │   (HTTP API, v2)   │            │    Lambda     │
  │ (curl /  │ ◄──────── │   5 routes         │ ◄───────── │  (router,     │
  │  app)    │   JSON    └─────────┬──────────┘   response  │  Python 3.13) │
  │          │                     │                        └───┬───────┬───┘
  └────┬─────┘                     │                            │       │
       │                           │              Query/Put/Scan│       │ generate
       │                           │                            ▼       │ presigned
       │                           │                    ┌───────────┐   │ PUT URL
       │                           │                    │ DynamoDB  │   │
       │                           │                    │  single   │   │
       │                           │                    │  table +  │   │
       │                           │                    │   GSI1    │   │
       │                           │                    └───────────┘   │
       │                           │                                    ▼
       │   PUT bytes (presigned URL, direct)                     ┌───────────┐
       └───────────────────────────────────────────────────────►│    S3     │
                                                                 │  bucket   │
                                                                 │ (images)  │
                                                                 └───────────┘

  Auth: Lambda assumes an IAM execution role (least-privilege) — no credentials in code.
```

**Request paths:**

1. **Metadata operations** (create inspection, list inspections, list images) —
   Client → API Gateway → Lambda → DynamoDB → back to client as JSON.
2. **Image upload** — Client → API Gateway → Lambda mints a pre-signed S3 PUT URL
   and stores an image-metadata row → returns the URL → Client PUTs the raw bytes
   **directly to S3**.

---

## Tech Stack

| Layer            | Technology                                              |
| ---------------- | ------------------------------------------------------- |
| Language/Runtime | Python 3.13                                             |
| Compute          | AWS Lambda (single router function)                     |
| API              | API Gateway — **HTTP API**, payload format **v2.0**     |
| Database         | Amazon DynamoDB (single-table design + one GSI)         |
| Object storage   | Amazon S3 (inspection image bytes)                      |
| Auth / access    | AWS IAM (Lambda execution role, least-privilege policy) |
| SDK              | boto3 (bundled in the Lambda runtime)                   |

---

## Data Model — How Associations Are Modeled in DynamoDB

This service uses a **single-table design**. One DynamoDB table, named
**`DroneInspections`**, holds every entity. The table has:

- Partition key **`PK`** (string)
- Sort key **`SK`** (string)
- One global secondary index **`GSI1`** with partition key **`GSI1PK`** and sort
  key **`GSI1SK`**

Entities are distinguished by prefixing their key values with a type token
(`WAREHOUSE#`, `DRONE#`, `INSPECTION#`, `IMAGE#`). This lets a single table store
multiple entity types and multiple relationships without joins.

### Item shapes

**Inspection** — an inspection performed by a drone at a warehouse:

| Attribute   | Value                     |
| ----------- | ------------------------- |
| `PK`        | `WAREHOUSE#<warehouseId>` |
| `SK`        | `INSPECTION#<inspectionId>` |
| `GSI1PK`    | `DRONE#<droneId>`         |
| `GSI1SK`    | `INSPECTION#<inspectionId>` |
| `inspectionId`, `warehouseId`, `droneId`, `status`, `createdAt` | plain attributes |

**Image** — an image captured during an inspection:

| Attribute   | Value                       |
| ----------- | --------------------------- |
| `PK`        | `INSPECTION#<inspectionId>` |
| `SK`        | `IMAGE#<imageId>`           |
| `imageId`, `inspectionId`, `s3Key`, `contentType`, `uploadedAt` | plain attributes |

### The dual-ownership insight

An inspection is **owned by two parents at once**: the **warehouse** where it took
place, and the **drone** that performed it. A naïve relational instinct is to
duplicate the inspection into a "warehouse's inspections" list and a "drone's
inspections" list — two copies to keep in sync.

Instead, the inspection is **stored exactly once** in the base table, partitioned
under its warehouse (`PK = WAREHOUSE#<id>`). We then attach GSI keys that
**re-index that same row** under its drone (`GSI1PK = DRONE#<id>`). DynamoDB
maintains the GSI automatically as a projected view of the base row.

The result:

- **No data duplication** — one physical item, one write, one source of truth.
- **"List inspections by warehouse"** is a single `Query` on the base table.
- **"List inspections by drone"** is a single `Query` on `GSI1`.

Both parent-to-child relationships are served by O(query) reads, and neither
requires a scan. The GSI is the mechanism that lets one row participate in two
ownership hierarchies.

Images hang off inspections the same way: an image's `PK` is its parent
inspection (`INSPECTION#<id>`), so all images for an inspection form a contiguous
item collection retrievable with one `Query` and an `SK begins_with IMAGE#`.

---

## Access Patterns

Every API maps to exactly one primary DynamoDB operation:

| # | API                     | DynamoDB operation                                                                                   |
| - | ----------------------- | ---------------------------------------------------------------------------------------------------- |
| 1 | Create inspection       | **PutItem** (one row with base keys + GSI1 keys)                                                      |
| 2 | List by warehouse       | **Query** base table — `PK = WAREHOUSE#<id>` and `SK begins_with INSPECTION#`                         |
| 3 | List by drone           | **Query** `GSI1` — `GSI1PK = DRONE#<id>` and `GSI1SK begins_with INSPECTION#`                         |
| 4 | Presign image upload    | Resolve inspection (**Scan** on `inspectionId` attribute) → generate **S3 presigned PUT URL** → **PutItem** image metadata |
| 5 | List images             | **Query** base table — `PK = INSPECTION#<id>` and `SK begins_with IMAGE#`                             |

> The `Scan` in pattern 4 is a deliberate, documented trade-off for
> assignment/free-tier scale — see [Design Decisions & Trade-offs](#design-decisions--trade-offs).

---

## API Endpoints

Base URL (example): `https://{api-id}.execute-api.{region}.amazonaws.com`

### 1. Create inspection

`POST /inspections`

Request body:

```json
{
  "warehouseId": "wh-boston-01",
  "droneId": "drone-a7",
  "status": "PENDING"
}
```

`status` is optional and defaults to `PENDING`.

Response `201 Created`:

```json
{
  "inspectionId": "3f2b9c14-8d6e-4a51-b0c2-9e7a1d4f6b30",
  "warehouseId": "wh-boston-01",
  "droneId": "drone-a7",
  "status": "PENDING",
  "createdAt": "2026-07-08T14:22:10Z"
}
```

### 2. List inspections by warehouse

`GET /warehouses/{warehouseId}/inspections`

Response `200 OK`:

```json
{
  "warehouseId": "wh-boston-01",
  "inspections": [
    {
      "inspectionId": "3f2b9c14-8d6e-4a51-b0c2-9e7a1d4f6b30",
      "warehouseId": "wh-boston-01",
      "droneId": "drone-a7",
      "status": "PENDING",
      "createdAt": "2026-07-08T14:22:10Z"
    }
  ]
}
```

### 3. List inspections by drone

`GET /drones/{droneId}/inspections`

Response `200 OK`:

```json
{
  "droneId": "drone-a7",
  "inspections": [
    {
      "inspectionId": "3f2b9c14-8d6e-4a51-b0c2-9e7a1d4f6b30",
      "warehouseId": "wh-boston-01",
      "droneId": "drone-a7",
      "status": "PENDING",
      "createdAt": "2026-07-08T14:22:10Z"
    }
  ]
}
```

### 4. Presign image upload

`POST /inspections/{inspectionId}/images/presign`

Request body (optional):

```json
{
  "contentType": "image/jpeg"
}
```

`contentType` defaults to `image/jpeg`. Returns a pre-signed S3 PUT URL and
records the image metadata immediately.

Response `201 Created`:

```json
{
  "imageId": "b81f0a22-6c3d-4e77-9a10-2f5b8c6d1e44",
  "inspectionId": "3f2b9c14-8d6e-4a51-b0c2-9e7a1d4f6b30",
  "s3Key": "inspections/3f2b9c14-8d6e-4a51-b0c2-9e7a1d4f6b30/images/b81f0a22-6c3d-4e77-9a10-2f5b8c6d1e44",
  "uploadUrl": "https://drone-inspection-images.s3.amazonaws.com/inspections/3f2b.../images/b81f...?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=...",
  "expiresInSeconds": 900,
  "requiredHeaders": {
    "Content-Type": "image/jpeg"
  }
}
```

> The client **must** send the exact `Content-Type` from `requiredHeaders` on the
> PUT, because it was signed into the URL. A mismatch yields a 403 from S3.

Response `404 Not Found` if the inspection does not exist.

### 5. List images for an inspection

`GET /inspections/{inspectionId}/images`

Response `200 OK`:

```json
{
  "inspectionId": "3f2b9c14-8d6e-4a51-b0c2-9e7a1d4f6b30",
  "images": [
    {
      "imageId": "b81f0a22-6c3d-4e77-9a10-2f5b8c6d1e44",
      "inspectionId": "3f2b9c14-8d6e-4a51-b0c2-9e7a1d4f6b30",
      "s3Key": "inspections/3f2b9c14-8d6e-4a51-b0c2-9e7a1d4f6b30/images/b81f0a22-6c3d-4e77-9a10-2f5b8c6d1e44",
      "contentType": "image/jpeg",
      "uploadedAt": "2026-07-08T14:25:03Z"
    }
  ]
}
```

---

## Presigned URL Upload Flow

Image bytes are **never** sent through Lambda or API Gateway. Instead:

```
  Client                    Lambda                    S3
    │                         │                        │
    │  POST .../images/presign│                        │
    │ ───────────────────────►│                        │
    │                         │  generate_presigned_url│
    │                         │ ──────────────────────►│
    │                         │  (signed PUT URL)      │
    │                         │◄────────────────────── │
    │                         │  PutItem image metadata│
    │  { uploadUrl, ... }     │  (DynamoDB)            │
    │◄─────────────────────── │                        │
    │                                                  │
    │  PUT <uploadUrl>  (raw image bytes, direct)      │
    │ ────────────────────────────────────────────────►│
    │  200 OK                                          │
    │◄──────────────────────────────────────────────── │
    │                                                  │
    │  GET .../images  → lists the uploaded image      │
```

**Why do it this way?**

- **Security** — the URL is a short-lived (default 900 s), single-operation
  credential scoped to one bucket, one key, and one content type. The client
  never sees AWS credentials, and the URL cannot be reused for anything else.
- **No Lambda payload limits** — API Gateway caps request payloads at ~10 MB and
  Lambda at 6 MB (synchronous). Routing image bytes through Lambda would break on
  large images and burn compute time base64-decoding them. Direct-to-S3 uploads
  have none of those limits.
- **Cost & latency** — bytes flow client→S3 over one hop, not client→Gateway→
  Lambda→S3. Lambda only does the cheap metadata work.

---

## Security

- **IAM execution role only.** The Lambda assumes an execution role at runtime;
  boto3 picks up those temporary credentials automatically. **No access keys or
  secrets are stored in code, environment variables, or the repo.**
- **Least privilege.** The execution role's policy (see
  [`iam-policy.json`](./iam-policy.json)) grants only:
  - DynamoDB `PutItem`, `GetItem`, `Query`, `Scan` — scoped to **this table and
    its `GSI1` index ARN**, nothing else.
  - S3 `PutObject`, `GetObject`, `ListBucket` — scoped to **this bucket** only.
- **S3 blocks all public access.** The bucket has Block Public Access enabled;
  the only way to write an object is through a pre-signed URL minted by the
  Lambda, which itself is authorized by the execution role.
- **Uploads via presigned URLs.** Clients never get standing write access to the
  bucket — each upload is a time-boxed, single-object grant.
- **Names are not hardcoded.** The table and bucket names come from the
  `TABLE_NAME` and `BUCKET_NAME` environment variables, so the same code runs
  against different environments without edits.
- **CORS.** Responses set `Access-Control-Allow-Origin: *` for ease of testing;
  tighten this to known origins in production.

---

## Design Decisions & Trade-offs

**Single-table vs multi-table.**
DynamoDB is not a relational database — cross-table joins don't exist, and each
additional table is another thing to provision, monitor, and query separately. A
single-table design co-locates related items into *item collections* that can be
read with one `Query`. Here, one table (`DroneInspections`) holds warehouses'
inspections, drones' inspections (via GSI), and inspections' images — every
parent→child read is a single query with no application-side joins.

**GSI for the drone view instead of duplicating rows.**
An inspection belongs to both a warehouse and a drone. Rather than writing two
copies (one per parent) and paying the consistency cost of keeping them in sync,
we store the row once under the warehouse and let **`GSI1` re-index the very same
row** under the drone. The GSI is maintained by DynamoDB automatically. One
write, one source of truth, and both "by warehouse" and "by drone" are
single-query reads.

**Resolving an inspection by `inspectionId` currently uses a `Scan`.**
Because inspections are partitioned by *warehouse* (`PK = WAREHOUSE#<id>`), we
cannot fetch an inspection by its `inspectionId` alone with a direct key
lookup — we don't know the warehouse partition from the id. The presign endpoint
therefore resolves the inspection with a filtered `Scan` on the `inspectionId`
attribute. This is **simple and correct at assignment / free-tier scale**, but a
`Scan` reads the whole table and does not scale.
**The production fix** is a second GSI keyed on the inspection id
(`GSI2PK = INSPECTION#<id>`), which turns this resolution into an **O(1) `Query`**
instead of an O(n) scan. This is a conscious scope decision for the assignment,
not an oversight.

**One router Lambda vs five functions.**
A single function dispatching on `routeKey` keeps deployment, permissions, and
cold-start behavior uniform, and keeps all the shared helpers in one place. At
this size the simplicity outweighs the isolation you'd get from five separate
functions.

---

## Deployment

This backend was provisioned and deployed via the **AWS Console** (no IaC tool
was required for the assignment). The resources created:

1. **DynamoDB table** `DroneInspections`
   - Partition key `PK` (String), sort key `SK` (String)
   - Global secondary index **`GSI1`**: partition key `GSI1PK` (String), sort key
     `GSI1SK` (String)
2. **S3 bucket** for inspection images
   - Block Public Access: **on**
   - CORS configured to allow `PUT` from the client origin (so browser uploads to
     the presigned URL succeed)
3. **IAM execution role** for the Lambda, with the least-privilege inline policy
   in [`iam-policy.json`](./iam-policy.json)
4. **Lambda function** (Python 3.13) with the code in
   [`src/lambda_function.py`](./src/lambda_function.py)
5. **API Gateway HTTP API** with 5 routes wired to the Lambda:
   - `POST /inspections`
   - `GET /warehouses/{warehouseId}/inspections`
   - `GET /drones/{droneId}/inspections`
   - `POST /inspections/{inspectionId}/images/presign`
   - `GET /inspections/{inspectionId}/images`

### Environment variables

The Lambda requires these environment variables:

| Variable                  | Description                                   | Example                      |
| ------------------------- | --------------------------------------------- | ---------------------------- |
| `TABLE_NAME`              | DynamoDB table name                           | `DroneInspections`           |
| `BUCKET_NAME`             | S3 bucket name for images                     | `drone-inspection-images`    |
| `PRESIGN_EXPIRY_SECONDS`  | (optional) presigned URL lifetime, default 900 | `900`                       |

---

## Testing

Set your API base URL first:

```bash
export API="https://{api-id}.execute-api.{region}.amazonaws.com"
```

### 1. Create an inspection

```bash
curl -s -X POST "$API/inspections" \
  -H "Content-Type: application/json" \
  -d '{"warehouseId":"wh-boston-01","droneId":"drone-a7","status":"PENDING"}'
```

Capture the returned `inspectionId` for the next calls:

```bash
export INSPECTION_ID="<inspectionId from the response>"
```

### 2. List inspections by warehouse

```bash
curl -s "$API/warehouses/wh-boston-01/inspections"
```

### 3. List inspections by drone

```bash
curl -s "$API/drones/drone-a7/inspections"
```

### 4. Full presigned-upload sequence

**Step 4a — get a presigned upload URL:**

```bash
curl -s -X POST "$API/inspections/$INSPECTION_ID/images/presign" \
  -H "Content-Type: application/json" \
  -d '{"contentType":"image/jpeg"}'
```

Copy the `uploadUrl` from the response:

```bash
export UPLOAD_URL="<uploadUrl from the response>"
```

**Step 4b — PUT the image bytes directly to S3** (note the matching
`Content-Type`, which must equal what was signed into the URL):

```bash
curl -s -X PUT "$UPLOAD_URL" \
  -H "Content-Type: image/jpeg" \
  --data-binary @./sample.jpg
```

A `200` from S3 (empty body) means the upload succeeded.

**Step 4c — list the images to confirm the metadata row is present:**

```bash
curl -s "$API/inspections/$INSPECTION_ID/images"
```

### 5. List images (standalone)

```bash
curl -s "$API/inspections/$INSPECTION_ID/images"
```
