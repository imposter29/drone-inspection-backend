"""
Drone Warehouse Inspection — single router Lambda.

One Lambda function backs all five API Gateway (HTTP API) routes. We dispatch on
the HTTP method + path using the `routeKey` that API Gateway's 2.0 payload format
hands us (e.g. "POST /inspections"). Each route has its own small, focused
handler function so the control flow stays readable.

Design notes
------------
* Single-table DynamoDB design. See README.md for the full key walk-through.
* Image uploads NEVER pass through Lambda. We only mint an S3 pre-signed PUT URL
  and store an image-metadata row; the client PUTs the bytes straight to S3.
* No credentials live in code. boto3 picks up the Lambda execution role, which
  the SAM template scopes to exactly this table (+ GSI) and this bucket.
* Table and bucket names come from environment variables, never hardcoded.
"""

import json
import os
import uuid
from datetime import datetime, timezone

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

# ---------------------------------------------------------------------------
# Configuration & AWS clients (initialised once per warm container)
# ---------------------------------------------------------------------------

TABLE_NAME = os.environ["TABLE_NAME"]
BUCKET_NAME = os.environ["BUCKET_NAME"]

# How long a pre-signed upload URL stays valid (seconds).
PRESIGN_EXPIRY_SECONDS = int(os.environ.get("PRESIGN_EXPIRY_SECONDS", "900"))

_dynamodb = boto3.resource("dynamodb")
_table = _dynamodb.Table(TABLE_NAME)

# Force SigV4 + the function's region so the generated URL is always signed with
# a scheme S3 accepts for presigned PUTs.
_s3 = boto3.client(
    "s3",
    config=Config(signature_version="s3v4"),
    region_name=os.environ.get("AWS_REGION"),
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


class HttpError(Exception):
    """Raised by handlers to short-circuit with a specific HTTP status code."""

    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _now_iso():
    """Current UTC time as an ISO-8601 string, e.g. 2026-07-07T12:34:56Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _response(status_code, body):
    """Build an API Gateway proxy response with a JSON body."""
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            # Allow browsers to call the API from any origin. Tighten in prod.
            "Access-Control-Allow-Origin": "*",
        },
        "body": json.dumps(body),
    }


def _parse_body(event):
    """Parse and return the JSON request body as a dict.

    Raises HttpError(400) if the body is missing or not valid JSON.
    """
    raw = event.get("body")
    if raw is None or raw == "":
        raise HttpError(400, "Request body is required.")
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        raise HttpError(400, "Request body must be valid JSON.")
    if not isinstance(parsed, dict):
        raise HttpError(400, "Request body must be a JSON object.")
    return parsed


def _require(data, *fields):
    """Ensure each named field is present and non-empty; else HttpError(400)."""
    for field in fields:
        value = data.get(field)
        if value is None or (isinstance(value, str) and value.strip() == ""):
            raise HttpError(400, "Missing required field: '{}'.".format(field))


def _path_param(event, name):
    """Fetch a required path parameter; else HttpError(400)."""
    value = (event.get("pathParameters") or {}).get(name)
    if not value:
        raise HttpError(400, "Missing path parameter: '{}'.".format(name))
    return value


# ---------------------------------------------------------------------------
# Route handlers — one per API
# ---------------------------------------------------------------------------


def create_inspection(event):
    """POST /inspections — create an inspection for a warehouse + drone.

    An inspection has *dual ownership*: it belongs to a warehouse (where it
    happened) and to a drone (which performed it). We model the primary
    ownership (warehouse) in the base table and the secondary ownership (drone)
    in GSI1 so both "list by warehouse" and "list by drone" are single queries.
    """
    body = _parse_body(event)
    _require(body, "warehouseId", "droneId")

    warehouse_id = str(body["warehouseId"]).strip()
    drone_id = str(body["droneId"]).strip()
    inspection_id = str(uuid.uuid4())
    created_at = _now_iso()

    item = {
        # Base table: grouped under the warehouse.
        "PK": "WAREHOUSE#{}".format(warehouse_id),
        "SK": "INSPECTION#{}".format(inspection_id),
        # GSI1: re-grouped under the drone.
        "GSI1PK": "DRONE#{}".format(drone_id),
        "GSI1SK": "INSPECTION#{}".format(inspection_id),
        # Plain attributes.
        "inspectionId": inspection_id,
        "warehouseId": warehouse_id,
        "droneId": drone_id,
        "status": body.get("status", "PENDING"),
        "createdAt": created_at,
    }

    _table.put_item(Item=item)
    return _response(201, _public_inspection(item))


def list_inspections_by_warehouse(event):
    """GET /warehouses/{warehouseId}/inspections — query the base table PK."""
    warehouse_id = _path_param(event, "warehouseId")

    result = _table.query(
        KeyConditionExpression=(
            boto3.dynamodb.conditions.Key("PK").eq("WAREHOUSE#{}".format(warehouse_id))
            & boto3.dynamodb.conditions.Key("SK").begins_with("INSPECTION#")
        )
    )
    inspections = [_public_inspection(i) for i in result.get("Items", [])]
    return _response(200, {"warehouseId": warehouse_id, "inspections": inspections})


def list_inspections_by_drone(event):
    """GET /drones/{droneId}/inspections — query GSI1.

    This is the payoff of the GSI: the *same* inspection rows, re-indexed by
    drone, are retrievable with one query — no scan, no duplication.
    """
    drone_id = _path_param(event, "droneId")

    result = _table.query(
        IndexName="GSI1",
        KeyConditionExpression=(
            boto3.dynamodb.conditions.Key("GSI1PK").eq("DRONE#{}".format(drone_id))
            & boto3.dynamodb.conditions.Key("GSI1SK").begins_with("INSPECTION#")
        ),
    )
    inspections = [_public_inspection(i) for i in result.get("Items", [])]
    return _response(200, {"droneId": drone_id, "inspections": inspections})


def presign_image_upload(event):
    """POST /inspections/{inspectionId}/images/presign.

    Generate a pre-signed S3 PUT URL and store an image-metadata row. The bytes
    are uploaded by the client directly to S3 — Lambda never sees them.
    """
    inspection_id = _path_param(event, "inspectionId")

    # Body is optional, but if present it may carry the content type / filename.
    body = {}
    if event.get("body"):
        body = _parse_body(event)
    content_type = body.get("contentType", "image/jpeg")

    # Verify the inspection actually exists before minting an upload URL.
    if not _inspection_exists(inspection_id):
        raise HttpError(404, "Inspection '{}' not found.".format(inspection_id))

    image_id = str(uuid.uuid4())
    # Deterministic, collision-free key namespaced under the inspection.
    s3_key = "inspections/{}/images/{}".format(inspection_id, image_id)
    uploaded_at = _now_iso()

    try:
        upload_url = _s3.generate_presigned_url(
            ClientMethod="put_object",
            Params={
                "Bucket": BUCKET_NAME,
                "Key": s3_key,
                "ContentType": content_type,
            },
            ExpiresIn=PRESIGN_EXPIRY_SECONDS,
        )
    except ClientError as exc:
        raise HttpError(500, "Could not generate upload URL: {}".format(exc))

    # Store metadata now; the row exists even before the client finishes the PUT.
    _table.put_item(
        Item={
            "PK": "INSPECTION#{}".format(inspection_id),
            "SK": "IMAGE#{}".format(image_id),
            "imageId": image_id,
            "inspectionId": inspection_id,
            "s3Key": s3_key,
            "contentType": content_type,
            "uploadedAt": uploaded_at,
        }
    )

    return _response(
        201,
        {
            "imageId": image_id,
            "inspectionId": inspection_id,
            "s3Key": s3_key,
            "uploadUrl": upload_url,
            "expiresInSeconds": PRESIGN_EXPIRY_SECONDS,
            # The client MUST send this exact Content-Type header on the PUT,
            # because it was signed into the URL.
            "requiredHeaders": {"Content-Type": content_type},
        },
    )


def list_images(event):
    """GET /inspections/{inspectionId}/images — query base table PK."""
    inspection_id = _path_param(event, "inspectionId")

    result = _table.query(
        KeyConditionExpression=(
            boto3.dynamodb.conditions.Key("PK").eq("INSPECTION#{}".format(inspection_id))
            & boto3.dynamodb.conditions.Key("SK").begins_with("IMAGE#")
        )
    )
    images = [_public_image(i) for i in result.get("Items", [])]
    return _response(200, {"inspectionId": inspection_id, "images": images})


# ---------------------------------------------------------------------------
# DynamoDB read helpers & output shaping
# ---------------------------------------------------------------------------


def _inspection_exists(inspection_id):
    """True if an inspection with this id exists.

    Inspection rows are partitioned by warehouse (PK=WAREHOUSE#...), so we
    cannot `get_item` them by inspectionId alone. We look the row up by its
    globally-unique `inspectionId` attribute instead. See `_lookup_inspection`
    for the access-pattern trade-off.
    """
    return _lookup_inspection(inspection_id) is not None


def _lookup_inspection(inspection_id):
    """Return the inspection metadata row for an id, or None if it doesn't exist.

    Because inspections are keyed by warehouse rather than by inspectionId, a
    direct key lookup isn't possible. For this assignment we resolve the row with
    a filtered `scan` on the `inspectionId` attribute, which is simple and
    correct at free-tier scale. In production the clean fix is a second GSI
    keyed on inspectionId (GSI2PK=INSPECTION#<id>) so this becomes an O(1)
    query — this trade-off is called out in the README.
    """
    # NOTE: we deliberately do NOT pass Limit=1 here. In DynamoDB, Limit caps the
    # number of items *examined* before the FilterExpression is applied, so
    # Limit=1 could skip the matching row and yield a false "not found". At
    # free-tier scale a single-page scan is inexpensive and correct.
    result = _table.scan(
        FilterExpression=boto3.dynamodb.conditions.Attr("inspectionId").eq(inspection_id)
        & boto3.dynamodb.conditions.Attr("SK").begins_with("INSPECTION#"),
    )
    items = result.get("Items", [])
    return items[0] if items else None


def _public_inspection(item):
    """Shape an inspection row into the external JSON representation.

    We deliberately hide the internal PK/SK/GSI keys from API consumers.
    """
    return {
        "inspectionId": item.get("inspectionId"),
        "warehouseId": item.get("warehouseId"),
        "droneId": item.get("droneId"),
        "status": item.get("status"),
        "createdAt": item.get("createdAt"),
    }


def _public_image(item):
    """Shape an image row into the external JSON representation."""
    return {
        "imageId": item.get("imageId"),
        "inspectionId": item.get("inspectionId"),
        "s3Key": item.get("s3Key"),
        "contentType": item.get("contentType"),
        "uploadedAt": item.get("uploadedAt"),
    }


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

# Map API Gateway routeKey -> handler function.
_ROUTES = {
    "POST /inspections": create_inspection,
    "GET /warehouses/{warehouseId}/inspections": list_inspections_by_warehouse,
    "GET /drones/{droneId}/inspections": list_inspections_by_drone,
    "POST /inspections/{inspectionId}/images/presign": presign_image_upload,
    "GET /inspections/{inspectionId}/images": list_images,
}


def lambda_handler(event, context):
    """Entry point. Dispatch on routeKey and translate errors to HTTP codes."""
    route_key = event.get("routeKey")
    handler = _ROUTES.get(route_key)

    if handler is None:
        return _response(404, {"error": "Route not found: {}".format(route_key)})

    try:
        return handler(event)
    except HttpError as exc:
        # Expected, validation-style errors carry their own status code.
        return _response(exc.status_code, {"error": exc.message})
    except ClientError as exc:
        # Any unhandled AWS SDK error is a server-side failure.
        print("AWS ClientError:", exc)
        return _response(500, {"error": "Internal server error."})
    except Exception as exc:  # noqa: BLE001 - final safety net
        print("Unhandled error:", repr(exc))
        return _response(500, {"error": "Internal server error."})
