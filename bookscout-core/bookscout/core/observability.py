"""Allowlisted structured events; never serialize request bodies or exceptions."""
import json
import logging
from datetime import datetime, timezone
from uuid import UUID

logger = logging.getLogger('bookscout.events')


def safe_id(value):
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError):
        return None


def event(name, *, correlation_id=None, job_id=None, operation=None, outcome=None,
          error_code=None, status=None, level='INFO', proposal_id=None, rule=None):
    record = dict(time=datetime.now(timezone.utc).isoformat(), level=level, event=name,
                  correlation_id=safe_id(correlation_id), job_id=safe_id(job_id),
                  proposal_id=safe_id(proposal_id),
                  rule=rule if rule in {'schema','action','reason','confidence','evidence','timeout','execution','busy'} else None,
                  operation=operation if operation == 'books.search' else None,
                  outcome=outcome, error_code=error_code if error_code in {
                      'STORE_TIMEOUT','STORE_UNAVAILABLE','STORE_RESPONSE_INVALID',
                      'STORE_SOURCES_FAILED','BOOK_NOT_FOUND','ISBN_FORMAT_INVALID',
                      'ISBN_CHECKSUM_INVALID','BOOK_QUERY_INVALID','INTERNAL_ERROR',
                      'agent_response_invalid','agent_timeout','agent_unavailable'} else
                      ('OTHER_ERROR' if error_code else None), status=status)
    logger.log(getattr(logging, level), json.dumps(record, ensure_ascii=False))
