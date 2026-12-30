"""Preserve original non-running downloads before publishing sport records."""

import base64
import json
from datetime import UTC, datetime
from typing import Any

from pacebase.domain.entities import RawPayload
from pacebase.domain.errors import SourcePayloadError


async def save_download(store: Any, client: Any, identity: str, sport: str) -> None:

    if not identity.isascii() or not identity.isdecimal() or int(identity) <= 0:
        raise SourcePayloadError("Invalid Garmin activity ID")
    path = f"/download-service/files/activity/{identity}"
    data = await client.get_bytes(path)
    raw = RawPayload(
        source="garmin",
        entity_type="sport_file",
        entity_external_id=identity,
        fetch_time=datetime.now(UTC),
        payload_json=json.dumps(
            {"sport": sport, "zip_base64": base64.b64encode(data).decode("ascii")}
        ),
        request_path=path,
    )
    await project_original(store, raw, archive=True)


async def project_original(store: Any, raw: RawPayload, *, archive: bool) -> str:
    from pacebase.adapters.garmin.sport_fit import decode_sport_fit

    try:
        payload = json.loads(raw.payload_json)
        sport = payload["sport"]
        data = base64.b64decode(payload["zip_base64"], validate=True)
    except (ValueError, TypeError, KeyError) as exc:
        raise SourcePayloadError("Invalid sport archive") from exc
    try:
        records = decode_sport_fit(data, sport) if data else []
    except SourcePayloadError:
        records = None
    await store.save_sport_file(raw, sport, records, archive=archive)
    return "unsupported" if records is None else "data" if records else "empty"
