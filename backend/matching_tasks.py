"""Coalesced matching tasks; callers own transactions and worker ownership."""

from datetime import timezone
import logging

logger = logging.getLogger(__name__)

MAX_TASKS_PER_CYCLE = 100
CHANGED_JOB_BATCH_SIZE = 500
REASONS = {'companies', 'preferences', 'resume', 'postings', 'backlog'}
STATES = {'pending', 'running', 'complete', 'failed'}


def enqueue(conn, user_id, reason, now):
    if type(user_id) is not int or user_id <= 0 or reason not in REASONS:
        raise ValueError("Invalid matching task")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Matching task timestamps must be timezone-aware")
    conn.execute("""INSERT INTO matching_tasks(user_id,reason,updated_at) VALUES(?,?,?)
        ON CONFLICT(user_id) DO UPDATE SET revision=matching_tasks.revision+1,
        reason=excluded.reason,status='pending',last_error=NULL,updated_at=excluded.updated_at""",
        (user_id, reason, now.astimezone(timezone.utc).isoformat()))


def companies_for_user(conn, user_id):
    return {row[0] for row in conn.execute("""SELECT id FROM companies c WHERE active=1
        AND (NOT EXISTS(SELECT 1 FROM user_settings WHERE user_id=? AND subscriptions_configured=1)
             OR EXISTS(SELECT 1 FROM company_subscriptions WHERE user_id=? AND company_id=c.id))""",
        (user_id, user_id))}


def enqueue_company(conn, company_id, now):
    users = conn.execute("""SELECT u.id FROM users u JOIN accounts a ON a.user_id=u.id
        WHERE u.active=1 AND a.email_verified=1
        AND (NOT EXISTS(SELECT 1 FROM user_settings WHERE user_id=u.id AND subscriptions_configured=1)
             OR EXISTS(SELECT 1 FROM company_subscriptions WHERE user_id=u.id AND company_id=?))""",
        (company_id,)).fetchall()
    for user in users:
        enqueue(conn, user[0], 'postings', now)


def enqueue_company_jobs(conn, company_id, external_ids, now):
    """Queue users only when changed active postings can enter their work set.

    Missing role profiles still queue bootstrap work. Callers own the same
    transaction as the posting changes, so input edits cannot race this check.
    """
    from backend import pipeline_skeleton as pipeline, role_titles
    jobs = []
    for start in range(0, len(external_ids), CHANGED_JOB_BATCH_SIZE):
        batch = external_ids[start:start + CHANGED_JOB_BATCH_SIZE]
        placeholders = ','.join('?' for _ in batch)
        cursor = conn.execute('SELECT * FROM jobs WHERE company_id=? AND is_active=1 '
                              'AND company_id IN (SELECT id FROM companies WHERE active=1) '
                              'AND external_id IN (' + placeholders + ')', (company_id, *batch))
        columns = [column[0] for column in cursor.description]
        jobs.extend(dict(zip(columns, row)) for row in cursor.fetchall())
    if not jobs:
        return
    users = conn.execute("""SELECT u.id,u.resume_text,u.preferences_json FROM users u
        JOIN accounts a ON a.user_id=u.id WHERE u.active=1 AND a.email_verified=1
        AND (NOT EXISTS(SELECT 1 FROM user_settings WHERE user_id=u.id AND subscriptions_configured=1)
             OR EXISTS(SELECT 1 FROM company_subscriptions WHERE user_id=u.id AND company_id=?))""",
        (company_id,))
    for row in users:
        user = dict(id=row[0], resume_text=row[1], preferences_json=row[2])
        try:
            profile = role_titles.current(conn, user)
            if profile is not None:
                candidates = role_titles.select(jobs, profile)
                if not candidates:
                    continue
                filtering_user = pipeline.account_filtering_user(conn, role_titles.filtering_user(user, profile))
                if not pipeline.filter_jobs_for_user(candidates, filtering_user):
                    continue
        except ValueError as error:
            # Invalid account matching data must not reject valid provider jobs.
            # Keep matching queued for review rather than claiming no work exists.
            logger.warning('Changed-posting eligibility requires review: company_id=%s user_id=%s error=%s; matching queued',
                           company_id, user['id'], type(error).__name__)
        enqueue(conn, user['id'], 'postings', now)


def ready(conn):
    return conn.execute("""SELECT t.* FROM matching_tasks t JOIN users u ON u.id=t.user_id
        JOIN accounts a ON a.user_id=u.id WHERE t.status IN ('pending','running','failed')
        AND u.active=1 AND a.email_verified=1 AND trim(u.resume_text)<>''
        ORDER BY t.updated_at,t.user_id LIMIT ?""", (MAX_TASKS_PER_CYCLE,)).fetchall()


def claim(conn):
    # The pipeline's OS lock must be held. 'running' includes work abandoned
    # after a crash; revisions prevent completion from erasing a newer edit.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        tasks = ready(conn)
        for task in tasks:
            conn.execute("UPDATE matching_tasks SET status='running',last_error=NULL WHERE user_id=? AND revision=?",
                         (task['user_id'], task['revision']))
    return tasks


def finish(conn, task, state, now, error=None):
    if state not in STATES or error not in (None, 'fetch_failed', 'scoring_failed'):
        raise ValueError("Invalid matching task result")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Matching task timestamps must be timezone-aware")
    with conn:
        conn.execute("""UPDATE matching_tasks SET status=?,last_error=?,updated_at=?
            WHERE user_id=? AND revision=? AND status='running'""",
            (state, error, now.astimezone(timezone.utc).isoformat(), task['user_id'], task['revision']))


def status(conn, user_id):
    task = conn.execute("SELECT status,last_error FROM matching_tasks WHERE user_id=?", (user_id,)).fetchone()
    return dict(task) if task else None
