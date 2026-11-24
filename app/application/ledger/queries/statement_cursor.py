"""The statement cursor: opaque to callers, but nothing secret.

It is the key of the last line of a page, so the next page can ask for
"everything strictly older than this".
"""

import base64
import binascii
import json
from datetime import UTC, datetime
from uuid import UUID

from app.application.ledger.exceptions import InvalidStatementCursorError
from app.domain.ledger import StatementKey


def encode_cursor(key: StatementKey) -> str:
    posted_at, entry_id, line_no = key
    payload = json.dumps([posted_at.astimezone(UTC).isoformat(), entry_id.hex, line_no])
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")


def decode_cursor(cursor: str) -> StatementKey:
    try:
        payload = base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True)
        posted_at, entry_id_hex, line_no = json.loads(payload.decode("utf-8"))
        if not isinstance(posted_at, str) or not isinstance(entry_id_hex, str):
            raise TypeError("cursor fields are not strings")
        if not isinstance(line_no, int) or isinstance(line_no, bool):
            raise TypeError("cursor line number is not an integer")
        moment = datetime.fromisoformat(posted_at)
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError("cursor timestamp is not timezone-aware")
        key = (moment.astimezone(UTC), UUID(hex=entry_id_hex), line_no)
    except (ValueError, TypeError, binascii.Error, UnicodeError) as error:
        raise InvalidStatementCursorError("not a valid statement cursor") from error
    if key[2] < 1:
        raise InvalidStatementCursorError("not a valid statement cursor")
    return key
