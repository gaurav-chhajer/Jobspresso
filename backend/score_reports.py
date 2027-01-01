"""Compressed evidence reports, kept inside a fixed storage allowance.

Every score row is permanent. Its report explains the score and can be computed
again on the PC, so reports alone are removed when their allowance is used up.
"""

from datetime import datetime, timedelta, timezone
import json
import zlib

LIMIT_BYTES = 120 * 1024 * 1024
TRIM_TO_BYTES = 118 * 1024 * 1024  # Small steps keep the database lock short.
COMPRESS_BATCH = 1000
MAX_REPORT_BYTES = 4 * 1024 * 1024
MAX_REQUESTS = 20
REQUEST_LIFETIME = timedelta(hours=1)
# The first stored byte names the dictionary. Never edit a released dictionary:
# reports written with it would become unreadable. Add a new format instead.
FORMAT = b'\x01'
_DICTIONARY = (
    b'Deterministic fit score: /100. evidence-backed match(es). Recognized of requirement clauses. '
    b'No resume evidence was detected for mapped requirement(s). Partial resume evidence was detected for '
    b'mapped requirement(s). Review the required clauses with unmet criteria below.'
    b'{"component_points":{"education_title":10.0,"experience":30.0,"must_have":0.0,"nice_to_have":0.0,"semantic":0.0},'
    b'"components":{"education_title":1.0,"experience":1.0,"must_have":0.0,"nice_to_have":0.0,"semantic":0.0},'
    b'"experience_evidence":[{"jd":"","jd_line":0,"observed_years":0.0,"required_years":3.0,"skills":[]}],'
    b'"experience_hard_cap_applied":false,"explanation":"","hard_cap_applied":false,"inferred_must_have_skills":[],'
    b'"matched":[{"jd":"","jd_line":0,"resume":"","resume_line":0,"skill":"","type":"alias"},'
    b'"type":"education"},"type":"implies"},"type":"exact"}],"missing_inferred_skills":[],"missing_must_have":[],'
    b'"missing_must_have_criterion_count":0,"missing_must_have_fraction":0.0,'
    b'"missing_must_have_requirements":[{"jd":"","jd_line":0,"reason":"current_enrollment"},'
    b'"reason":"experience_years"},"reason":"missing_skill"}],"must_have_criterion_count":0,"must_have_skills":[],'
    b'"must_have_unknown_skills":[],"nice_to_have_skills":[],"nice_to_have_unknown_skills":[],"raw_score":0.0,'
    b'"requirement_coverage":{"needs_review":[],"ratio":1.0,"recognized":0,"total":0},"requirement_evidence":['
    b'"evidence_type":"education_enrollment","evidence_type":"education","evidence_type":"experience_duration",'
    b'"evidence_type":"implies","evidence_type":"exact",'
    b'"priority":"nice_to_have","status":"supported"},"priority":"must_have","status":"partial"},'
    b'{"criteria":[],"jd":"","jd_line":0,"priority":"inferred_must_have","status":"manual_review"},'
    b'{"criteria":[{"criterion":"","evidence_type":"","resume_evidence":"","status":"no_evidence"}],"jd":"","jd_line":0,'
    b'"priority":"inferred_must_have","status":"no_evidence"}],'
    b'"requirement_summary":{"manual_review":0,"no_evidence":0,"partial":0,"supported":0},"score":0,'
    b'"scored_as_of":"2027-01-01","scorer_version":"deterministic-v20",'
    b'"weights":{"education_title":10,"experience":30,"must_have":40,"nice_to_have":0,"semantic":20},'
    b'"weights_version":"weights-v3-clause-rubric"}')
# A removed report leaves this state; older scores without a report kept their reasoning.
REMOVED = "s.deterministic_json IS NULL AND s.evaluation_json IS NULL AND s.reasoning=''"


def _compress(text):
    writer = zlib.compressobj(9, zlib.DEFLATED, zlib.MAX_WBITS, 9, zlib.Z_DEFAULT_STRATEGY, _DICTIONARY)
    return FORMAT + writer.compress(text.encode()) + writer.flush()


def encode(report):
    return _compress(json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False))


def decode(value):
    """Return report JSON text from a stored value; older rows hold plain text."""
    if value is None or isinstance(value, str):
        return value
    if value[:1] != FORMAT:
        raise ValueError('Unknown saved score report format')
    reader = zlib.decompressobj(zdict=_DICTIONARY)
    try:
        body = reader.decompress(value[1:], MAX_REPORT_BYTES)
    except zlib.error as error:
        raise ValueError('Saved score report is damaged') from error
    if not reader.eof:
        raise ValueError('Saved score report is incomplete or too large')
    return body.decode()


def is_removed(item):
    """Pages that do not select the report columns never describe a report."""
    return ('deterministic_json' in item and item['deterministic_json'] is None and
            item.get('evaluation_json') is None and item.get('reasoning') == '')


def _rewrite(conn, score_id, **changes):
    """Replace a whole row: shrinking it with UPDATE would strand the space in half-empty pages."""
    row = dict(conn.execute('SELECT * FROM scores WHERE id=?', (score_id,)).fetchone(), **changes)
    conn.execute('DELETE FROM scores WHERE id=?', (score_id,))
    conn.execute(f"INSERT INTO scores({','.join(row)}) VALUES({','.join('?' for _ in row)})", tuple(row.values()))


def compress_batch(conn):
    """Compress reports saved as plain text by an earlier release. Caller owns the transaction."""
    rows = conn.execute("""SELECT id,deterministic_json FROM scores
        WHERE typeof(deterministic_json)='text' ORDER BY id LIMIT ?""", (COMPRESS_BATCH,)).fetchall()
    for row in rows:
        try:
            body = encode(json.loads(row['deterministic_json']))
        except ValueError:
            # Keep an unreadable report exactly as it was; the page already rejects it.
            body = _compress(row['deterministic_json'])
        _rewrite(conn, row['id'], deterministic_json=body, report_bytes=len(body))
    return len(rows)


def over_limit(conn):
    return _stored_bytes(conn) > LIMIT_BYTES


def _stored_bytes(conn):
    return conn.execute('SELECT COALESCE(SUM(report_bytes),0) FROM scores WHERE report_bytes>0').fetchone()[0]


def trim(conn):
    """Remove the least useful reports over the allowance. Caller owns the transaction."""
    total = _stored_bytes(conn)
    if total <= LIMIT_BYTES:
        return 0
    removed = []
    # Outdated reports go first, then low scores; reports a person asked for go last.
    for row in conn.execute("""SELECT id,report_bytes FROM scores WHERE report_bytes>0
            ORDER BY is_stale DESC,report_requested_at IS NOT NULL,fit_score,scored_at,id"""):
        if total <= TRIM_TO_BYTES:
            break
        removed.append(row['id'])
        total -= row['report_bytes']
    for score_id in sorted(removed):
        _rewrite(conn, score_id, deterministic_json=None, report_bytes=0, reasoning='', missing_requirements='[]')
    return len(removed)


def request(conn, user_id, job_id, now):
    """Ask the PC to rebuild a removed report. Returns False when its job text is unavailable."""
    oldest = (now - REQUEST_LIFETIME).isoformat()
    row = conn.execute(f"""SELECT s.report_requested_at,EXISTS(SELECT 1 FROM job_description_cooldowns d
            WHERE d.job_id=s.job_id AND julianday(d.retry_at)>julianday(?)) unavailable
        FROM scores s WHERE s.user_id=? AND s.job_id=? AND s.is_stale=0 AND {REMOVED}""",
        (now.isoformat(), user_id, job_id)).fetchone()
    if row is None or row['report_requested_at'] and row['report_requested_at'] > oldest:
        return row is None or not row['unavailable']
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute(f"""UPDATE scores AS s SET report_requested_at=? WHERE s.user_id=? AND s.job_id=?
            AND s.is_stale=0 AND {REMOVED}""", (now.isoformat(), user_id, job_id))
        # One person cannot fill the priority queue; the newest requests win.
        conn.execute(f"""UPDATE scores SET report_requested_at=NULL WHERE id IN (
            SELECT s.id FROM scores s WHERE s.user_id=? AND s.report_requested_at IS NOT NULL AND {REMOVED}
            ORDER BY s.report_requested_at DESC,s.id DESC LIMIT -1 OFFSET ?)""", (user_id, MAX_REQUESTS))
    return not row['unavailable']


PENDING = f"s.is_stale=0 AND s.report_requested_at>? AND {REMOVED}"


def pending_since(now=None):
    return ((now or datetime.now(timezone.utc)) - REQUEST_LIFETIME).isoformat()


def is_pending(conn, user_id, job_id):
    return conn.execute(f'SELECT 1 FROM scores s WHERE s.user_id=? AND s.job_id=? AND {PENDING}',
                        (user_id, job_id, pending_since())).fetchone() is not None
