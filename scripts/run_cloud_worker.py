"""Daily cloud worker; hosted SQLite stays on PythonAnywhere.

All work is bounded, and uncertain writes/sends are never automatically retried.
No private response bodies or external exception messages are logged.
"""

import argparse
from concurrent.futures import Future, ThreadPoolExecutor
from collections import deque
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import threading
import time
import uuid

import requests

from backend import hosting, pipeline_skeleton as pipeline
from backend import career_sources, groq_limits, job_text, role_titles, tavily_search, web_discovery
from backend.cloud_worker import MAX_BODY_BYTES, MAX_COMPANIES, MAX_WORK_ITEMS, MAX_JOBS, MAX_SCORE_BATCH, worker_key
from backend.job_ingestion import deduplicate, mode_for_source, observation_batches

from scripts import job_text_cache

logger = logging.getLogger(__name__)
MATCHING_SECONDS = 50 * 60
FETCH_SECONDS = 20 * 60
EMAIL_SECONDS = 7 * 60
MAX_SCORES = 100
MAX_ACCOUNTS = 1000
MAX_DETERMINISTIC_SCORE_WORKERS = 2
MAX_FETCH_WORKERS = 4
CANDIDATE_HTTP_STATUSES = frozenset({400, 413, 422})
GROQ_EVALUATION_RESERVE = 240  # Status reports, one evaluation, hosted save and headroom.
TAVILY_CYCLE_SECONDS = 300
TAVILY_KEY_ENV_NAMES = ('TAVILY_API_KEY', 'TAVILY_API_KEY_2', 'TAVILY_API_KEY_3')


def configured_tavily_keys():
    keys = tuple(os.environ.get(name, '').strip() for name in TAVILY_KEY_ENV_NAMES)
    configured = tuple(key for key in keys if key)
    if len(configured) != len(set(configured)):
        raise ValueError('Configured Tavily key slots must be distinct')
    return configured


class HostedInputsChanged(ValueError):
    """The server rejected a stale input fingerprint before applying the write."""


class HostedOperationError(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__("Hosted operation failed (HTTP %s)" % status)


class ScoringContractMismatch(RuntimeError):
    """Worker and hosted scoring code must be deployed together before scoring."""


def verify_scoring_contract(client):
    from backend.deterministic_scoring import worker_contract
    expected = worker_contract()
    actual = client.call('scoring-contract')
    if not isinstance(actual, dict) or actual != expected:
        raise ScoringContractMismatch('Worker and hosted scoring contracts differ')


class GroqKeyPool:
    """Run-local key selection and credential-free, revisioned status reporting."""
    requires_groq = True

    def __init__(self, client, deadline, *, quota=None):
        self.client, self.deadline = client, deadline
        self.quota = quota if quota is not None else groq_limits.QuotaState()
        self.keys = (pipeline.GROQ_API_KEY.strip(), os.environ.get("GROQ_API_KEY_2", "").strip(),
                     os.environ.get("GROQ_API_KEY_3", "").strip(),
                     os.environ.get("GROQ_API_KEY_4", "").strip(),
                     os.environ.get("GROQ_API_KEY_5", "").strip(),
                     os.environ.get("GROQ_API_KEY_6", "").strip(),
                     os.environ.get("GROQ_API_KEY_7", "").strip())
        configured = [key for key in self.keys if key]
        if not self.keys[0]:
            raise ValueError("Configure GROQ_API_KEY before matching")
        if len(configured) != len(set(configured)):
            raise ValueError("Configured Groq key slots must be distinct")
        self.slot = 0
        self.run_id = uuid.uuid4().hex
        self.states = ["not_attempted" if key else "not_configured" for key in self.keys]
        self.job_counts = [0] * len(self.keys)
        self.revision = 0
        self.reporting_failed = False
        self.publish("running")

    def publish(self, outcome):
        started = time.monotonic()
        try:
            reply = self.client.call("groq-status", dict(run_id=self.run_id, revision=self.revision,
                states=list(self.states), job_counts=list(self.job_counts), outcome=outcome))
            if (reply.get("saved") is not True or type(reply.get("revision")) is not int or
                    reply["revision"] != self.revision):
                raise RuntimeError("Hosted key status was not acknowledged")
        except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError) as error:
            self.reporting_failed = True
            response = error.response if isinstance(error, requests.RequestException) else None
            status = (response.status_code if response is not None else
                      error.status if isinstance(error, HostedOperationError) else 'unavailable')
            logger.error(
                'Groq status acknowledgement failed: run_id=%s revision=%s error=%s cause=%s '
                'http_status=%s elapsed_seconds=%.3f; work stopped without retry',
                self.run_id, self.revision, type(error).__name__,
                type(error.__cause__).__name__ if error.__cause__ is not None else 'unavailable',
                status, time.monotonic() - started)
            raise RuntimeError("Could not record Groq key status; work stopped") from error
        self.revision += 1

    def state(self, value):
        if self.states[self.slot] != value:
            self.states[self.slot] = value
            self.publish("running")

    def observe_limits(self, headers):
        metrics=groq_limits.capture(headers)
        if 'retry_at' in metrics:
            self.quota.record(self.slot, metrics)
        self._report_limits(metrics)

    def _report_limits(self, metrics):
        if metrics:
            reply=self.client.call('groq-limits',dict(key_slot=self.slot+1,model=pipeline.GROQ_MODEL,metrics=metrics))
            if reply.get('saved') is not True:
                raise RuntimeError('Groq limits were not acknowledged')

    def score(self, user, job, company_name):
        result = self._request(lambda key: pipeline.score_job_for_user(user, job, company_name,
            api_key=key, response_observer=self.observe_limits))
        self.job_counts[self.slot] += 1
        self.publish("running")
        return result

    def suggest_titles(self, user):
        return self._request(lambda key: role_titles.generate(user, api_key=key,
            response_observer=self.observe_limits))

    def _request(self, operation):
        last_error = None
        for slot in range(self.slot, len(self.keys)):
            if not self.keys[slot]:
                continue
            if self.quota.delay(slot) > 0:
                continue
            self.slot = slot
            if time.monotonic() >= self.deadline - GROQ_EVALUATION_RESERVE:
                raise RuntimeError("Matching time budget reached before Groq evaluation")
            if self.states[slot] in ("not_attempted", "failed"):
                self.state("attempting")
            try:
                result = operation(None if slot == 0 else self.keys[slot])
            except requests.HTTPError as error:
                limited = error.response is not None and error.response.status_code == 429
                if error.response is not None and error.response.status_code in (413, 429):
                    metrics = groq_limits.rejection(error.response)
                    if limited:
                        self.quota.record(slot, metrics)
                    if metrics['rejection_detail'] == 'parsed' or len(metrics) > 3:
                        self._report_limits(metrics)
                    logger.warning('Groq rejection: key_slot=%s dimension=%s limit=%s requested=%s fit=%s retry_at=%s',
                        slot + 1, metrics.get('limited_dimension', 'unavailable'),
                        metrics.get('rejected_limit', 'unavailable'), metrics.get('rejected_requested', 'unavailable'),
                        metrics['request_fit'], metrics.get('retry_at', 'unavailable'))
                self.state("rate_limited" if limited else "failed")
                if not limited:
                    raise
                logger.warning("Groq Key %s rate limited; recorded in admin history", slot + 1)
                last_error = error
                continue
            except (requests.RequestException, ValueError, KeyError, TypeError, RuntimeError):
                self.state("failed")
                raise
            self.state("succeeded")
            return result
        delays = [self.quota.delay(slot) for slot, key in enumerate(self.keys) if key]
        if all(delay > 0 for delay in delays):
            raise groq_limits.CooldownPending(min(delays))
        if last_error is not None:
            raise last_error
        # An earlier key may have become ready while this batch's later key cooled.
        raise groq_limits.CooldownPending(0)


class DeterministicScoringPool:
    """Parallel local fit scoring with model-assisted title profiles."""
    requires_groq = False
    local_only = False

    def __init__(self, client, deadline, scorer=None):
        from backend.local_embeddings import LocalScorer
        self.client, self.deadline = client, deadline
        self.scorer = scorer if scorer is not None else LocalScorer()
        self.owns_scorer = scorer is None
        self.title_pool = None
        self.parallel_enabled = getattr(self.scorer, "model", None) is not None
        self.executor = (ThreadPoolExecutor(max_workers=MAX_DETERMINISTIC_SCORE_WORKERS,
                                            thread_name_prefix="deterministic-score")
                         if self.parallel_enabled else None)
        self.worker_scorers = []
        self.worker_scorers_lock = threading.Lock()
        self.worker_state = threading.local()

    def score(self, user, job, company_name):
        return self.submit(user, job, company_name).result()

    def submit(self, user, job, company_name):
        if not self.parallel_enabled:
            future = Future()
            try:
                future.set_result(self._evaluate(user, job, company_name, self.scorer))
            except Exception as error:
                future.set_exception(error)
            return future
        return self.executor.submit(self._score, user, job, company_name)

    def _score(self, user, job, company_name):
        scorer = getattr(self.worker_state, "scorer", None)
        if scorer is None:
            from backend.local_embeddings import LocalScorer
            scorer = LocalScorer(model=self.scorer.model, check_same_thread=False)
            self.worker_state.scorer = scorer
            with self.worker_scorers_lock:
                self.worker_scorers.append(scorer)
        return self._evaluate(user, job, company_name, scorer)

    def _evaluate(self,user,job,company_name,scorer):
        if self.local_only:
            return pipeline.score_job_deterministic(user,job,company_name,scorer,local_only=True)
        return pipeline.score_job_deterministic(user,job,company_name,scorer)

    def suggest_titles(self, user):
        if self.local_only:
            return role_titles.local_profile(user)
        if os.environ.get("GEMINI_API_KEY", "").strip() and os.environ.get("GEMINI_MODEL", "").strip():
            try:
                return role_titles.generate_gemini(user)
            except (requests.RequestException, ValueError) as error:
                logger.warning("Gemini role suggestions unavailable (%s); trying Groq", type(error).__name__)
        try:
            if self.title_pool is None:
                self.title_pool = GroqKeyPool(self.client, self.deadline)
            return self.title_pool.suggest_titles(user)
        except (requests.RequestException, ValueError, groq_limits.CooldownPending) as error:
            logger.warning("Role suggestions unavailable (%s); continuing matching", type(error).__name__)
            return {"status": "insufficient_evidence",
                    "reason": "Resume suggestions are unavailable. Matching uses your saved preferences.",
                    "families": []}

    def close(self, result):
        if self.executor is not None:
            self.executor.shutdown(wait=True, cancel_futures=result != 0)
        cleanup_error = None
        for scorer in self.worker_scorers:
            try:
                scorer.close()
            except Exception as error:
                if cleanup_error is None:
                    cleanup_error = error
        try:
            if self.title_pool is not None and not self.title_pool.reporting_failed:
                self.title_pool.publish("complete" if result == 0 else "deferred")
        except Exception as error:
            if cleanup_error is None:
                cleanup_error = error
        finally:
            if self.owns_scorer:
                try:
                    self.scorer.close()
                except Exception as error:
                    if cleanup_error is None:
                        cleanup_error = error
        if cleanup_error is not None:
            raise cleanup_error


class HostedClient:
    def __init__(self):
        self.origin = hosting.site_origin()
        key = worker_key()
        if not self.origin.startswith("https://") or not key:
            raise ValueError("Configure the HTTPS site origin and worker key")
        self.session = requests.Session()
        self.session.headers.update(Authorization="Bearer " + key)

    def close(self):
        self.session.close()

    def call(self, path, data=None):
        encoded = None if data is None else json.dumps(data, allow_nan=False).encode()
        if encoded is not None and len(encoded) > MAX_BODY_BYTES:
            raise ValueError("Hosted request exceeds transfer limit")
        # Worker endpoints reject cookies, including any set by the hosting proxy.
        self.session.cookies.clear()
        # Requests uses the connection socket timeout while uploading the body.
        # Large feed batches need more than ten seconds on slower connections.
        timeout = (30, 90) if data is not None and path in ("snapshot", "observations") else (10, 90)
        if path == "groq-status":
            timeout = (10, 20)
        with self.session.request("GET" if data is None else "POST",
                                  self.origin + "/internal/worker/" + path,
                                  data=encoded,
                                  headers={"Content-Type": "application/json"},
                                  timeout=timeout,
                                  allow_redirects=False, stream=True) as response:
            if response.status_code == 409:
                raise HostedInputsChanged("Hosted inputs changed; work deferred")
            if response.status_code != 200:
                raise HostedOperationError(response.status_code)
            chunks, size = [], 0
            for chunk in response.iter_content(65536):
                size += len(chunk)
                if size > MAX_BODY_BYTES:
                    raise ValueError("Hosted response exceeds transfer limit")
                chunks.append(chunk)
            payload = json.loads(b"".join(chunks))
            if not isinstance(payload, dict):
                raise ValueError("Hosted response must be an object")
            return payload


def cursor(value, previous):
    if value is None:
        return None
    if type(value) is not int or not previous < value <= 2147483647:
        raise ValueError("Hosted cursor did not advance")
    return value


def fetch_and_score(client, deadline, fetch_only=False, *, provider="groq"):
    if provider not in ("groq", "similarity", "deterministic"):
        raise ValueError("Choose groq, similarity, or deterministic as the scoring provider")
    if fetch_only:
        return _fetch_and_score(client, deadline, fetch_only=True, pool=None)
    if provider == "similarity":
        from backend.local_embeddings import LocalScorer
        from scripts.run_similarity import score_pending
        scorer = LocalScorer()  # Fail before external work if the local model is unavailable.
        try:
            status = _fetch_and_score(client, deadline, fetch_only=True, pool=None, allow_partial=True)
            return status if status else score_pending(client, deadline, scorer)
        finally:
            scorer.close()
    if provider == "deterministic":
        from backend.local_embeddings import LocalScorer
        scorer = LocalScorer()
        try:
            status = _fetch_and_score(client, deadline, fetch_only=True, pool=None, allow_partial=True)
            return status if status else score_pending_deterministic(client, deadline, scorer)
        finally:
            scorer.close()
    pool = GroqKeyPool(client, deadline)
    result = 1
    try:
        result = _fetch_and_score(client, deadline, fetch_only=False, pool=pool)
        return result
    finally:
        # An uncertain status write must not be retried, including during cleanup.
        if not pool.reporting_failed:
            pool.publish("complete" if result == 0 else "deferred")


def report_health(client, worker, state, company_id=0, job_count=0, error_code=''):
    """Telemetry failure is visible but must not replay or block job operations."""
    try:
        client.call('health', dict(worker=worker, state=state, company_id=company_id,
                                  job_count=job_count, error_code=error_code))
    except (requests.RequestException, RuntimeError, ValueError) as error:
        logger.warning('Worker telemetry unavailable: worker=%s error=%s', worker, type(error).__name__)


def _download_company(company, deadline, stop):
    if stop is not None and stop.is_set() or time.monotonic() >= deadline - 120:
        raise RuntimeError('Fetch cancelled or time budget exhausted')
    if (not isinstance(company, dict) or type(company.get('id')) is not int or
            company.get('ats_type') not in ('greenhouse', 'lever', 'ashby') or
            not isinstance(company.get('board_slug'), str) or
            not 1 <= len(company['board_slug']) <= 300 or
            not (all(char.isascii() and (char.isalnum() or char in '-_') for char in company['board_slug'])
                 or company['ats_type'] == 'ashby' and company['board_slug'] == 'mecka.ai')):
        raise ValueError('Invalid board configuration')
    source = company.get('career_source')
    if source is not None and source not in career_sources.SOURCES:
        raise ValueError('Unknown career source')
    if source:
        return career_sources.fetch(source, deadline - 120)
    for attempt in range(career_sources.SOURCE_READ_ATTEMPTS):
        if stop is not None and stop.is_set() or time.monotonic() >= deadline - 120:
            raise RuntimeError('Fetch cancelled or time budget exhausted')
        try:
            return pipeline.fetch_jobs_for_company(company)
        except requests.exceptions.SSLError:
            raise
        except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as error:
            delay = 2 ** attempt
            if (attempt == career_sources.SOURCE_READ_ATTEMPTS - 1 or
                    deadline - time.monotonic() <= delay + 120):
                raise
            logger.warning('Board read interrupted: company_id=%s error=%s attempt=%s retry_seconds=%s',
                           company['id'], type(error).__name__, attempt + 1, delay)
            if stop is None:
                time.sleep(delay)
            elif stop.wait(delay):
                raise RuntimeError('Fetch cancelled during read recovery') from error


@contextmanager
def parallel_downloads(companies, deadline, stop):
    """Bound downloads and buffered results; the caller alone writes snapshots."""
    executor = ThreadPoolExecutor(max_workers=MAX_FETCH_WORKERS, thread_name_prefix='company-fetch')
    pending = deque()
    iterator = iter(companies)

    def submit_next():
        company = next(iterator, None)
        if company is not None:
            pending.append((company, executor.submit(_download_company, company, deadline, stop)))

    def results():
        while pending:
            company, future = pending.popleft()
            yield company, future
            if stop is None or not stop.is_set():
                submit_next()

    try:
        for _ in range(MAX_FETCH_WORKERS):
            submit_next()
        yield results()
    finally:
        executor.shutdown(wait=True, cancel_futures=True)


def _fetch_and_score(client, deadline, fetch_only, pool, stop=None, *, allow_partial=False,
                     start_after_company_id=None, progress_callback=None):
    if not fetch_only and getattr(pool, "requires_groq", True) and not pipeline.GROQ_API_KEY.strip():
        raise ValueError("Configure Groq before matching")
    if (start_after_company_id is not None and
            (type(start_after_company_id) is not int or start_after_company_id <= 0)):
        raise ValueError("Fetch cursor must be a positive company ID")
    if progress_callback is not None and not callable(progress_callback):
        raise ValueError("Fetch progress callback must be callable")
    report_health(client, "fetch", "running")
    companies = client.call("companies").get("companies")
    if not isinstance(companies, list) or len(companies) > MAX_COMPANIES:
        raise ValueError("Invalid company list")
    if start_after_company_id is not None:
        start = next((index for index, company in enumerate(companies)
                      if isinstance(company, dict) and type(company.get("id")) is int and
                      company["id"] > start_after_company_id), 0)
        companies = companies[start:] + companies[:start]
    successful = set()
    failed = False
    budget_exhausted = False
    tavily_keys = configured_tavily_keys()
    logger.info('Role-title web discovery enabled=%s configured_key_slots=%s',
                bool(tavily_keys), len(tavily_keys))
    if tavily_keys and (stop is None or not stop.is_set()):
        # This pass has its own budget; ATS fetching remains independent of search coverage.
        try:
            discover_roles(client, tavily_keys, min(deadline - 120, time.monotonic() + TAVILY_CYCLE_SECONDS), stop)
        except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError) as error:
            # Do not replay uncertain discovery writes or block independent career feeds.
            logger.error('Web discovery stopped: error=%s; direct career sources will continue', type(error).__name__)
            failed = True
    with parallel_downloads(companies, deadline, stop) as downloads:
        for company, downloaded in downloads:
            if stop is not None and stop.is_set():
                return 1
            if time.monotonic() >= deadline - 120:
                logger.error("Fetching time budget reached; unfinished work waits until the next scheduled run")
                failed = True
                budget_exhausted = True
                break
            stage = "configuration"
            try:
                if (not isinstance(company, dict) or type(company.get("id")) is not int or
                        company.get("ats_type") not in ("greenhouse", "lever", "ashby") or
                        not isinstance(company.get("board_slug"), str) or
                        not company["board_slug"] or len(company["board_slug"]) > 300 or
                        not (all(character.isascii() and (character.isalnum() or character in "-_")
                                 for character in company["board_slug"])
                             or company['ats_type'] == 'ashby' and company['board_slug'] == 'mecka.ai')):
                    raise ValueError("Invalid board configuration")
                report_health(client, "fetch", "running", company["id"])
                stage = "fetch"
                source = company.get('career_source')
                if source is not None and source not in career_sources.SOURCES:
                    raise ValueError('Unknown career source')
                jobs = downloaded.result()
                stage = "snapshot"
                mode = mode_for_source(source)
                jobs = job_text_cache.store_and_slim(deduplicate(jobs, mode))
                envelope = dict(company_id=company['id'], fingerprint=company['fingerprint'], mode=mode)
                # A large complete feed cannot be split into closing snapshots:
                # each part would close jobs from the other parts. Transfer it
                # additively instead, retaining unseen jobs for a later full read.
                oversized = (mode == 'snapshot' and
                             (len(jobs) > MAX_JOBS or len(json.dumps(
                                 dict(envelope, jobs=jobs), allow_nan=False).encode()) > MAX_BODY_BYTES))
                endpoint = 'snapshot'
                if oversized:
                    mode = 'observed'
                    envelope['mode'] = mode
                    endpoint = 'observations'
                    logger.warning('Large feed transferred additively: company_id=%s jobs=%s; unseen jobs retained',
                                   company['id'], len(jobs))
                batches = (observation_batches(envelope, jobs, MAX_JOBS, MAX_BODY_BYTES)
                           if mode == 'observed' else [dict(envelope, jobs=jobs)])
                for batch in batches:
                    if time.monotonic() >= deadline:
                        raise ValueError('Observation transfer time budget exhausted')
                    client.call(endpoint, batch)
                report_health(client, "fetch", "success", company["id"], len(jobs))
                successful.add(company["id"])
                logger.info("Fetched company_id=%s jobs=%s", company["id"], len(jobs))
            except (requests.RequestException, ValueError, KeyError, TypeError, RuntimeError) as error:
                response = error.response if isinstance(error, requests.RequestException) else None
                company_id = company.get("id") if isinstance(company, dict) else None
                logger.error("Board operation failed: company_id=%s stage=%s error=%s http_status=%s; previous jobs retained if snapshot was not accepted",
                             company_id if type(company_id) is int else "invalid", stage, type(error).__name__,
                             response.status_code if response is not None else
                             error.status if isinstance(error, HostedOperationError) else "unavailable")
                report_health(client, "fetch", "failed", company_id, error_code="source_error" if stage == "fetch" else "transfer_error")
                failed = True
            if (progress_callback is not None and isinstance(company, dict) and
                    type(company.get("id")) is int and company["id"] > 0):
                progress_callback(company["id"])
    if not budget_exhausted and (stop is None or not stop.is_set()) and progress_callback is not None:
        progress_callback(None)
    report_health(client, "fetch", "failed" if failed else "idle", job_count=len(successful), error_code="worker_error" if failed else "")
    logger.info("Fetch summary: boards_succeeded=%s boards_total=%s partial_failure=%s",
                len(successful), len(companies), failed)
    if budget_exhausted and not successful:
        return 1
    if not successful:
        raise RuntimeError("No boards fetched successfully")
    if fetch_only:
        if failed and allow_partial:
            logger.warning("Some boards failed; continuing with persisted eligible jobs for local scoring and email. Failed boards retain previous data.")
            return 0
        return int(failed)
    return _score_pending(client, deadline, pool, successful, failed)


def discover_roles(client, api_keys, deadline, stop=None):
    """Each charged reservation permits exactly one basic search, with no retries."""
    if isinstance(api_keys, str):
        api_keys = (api_keys,)
    if (not isinstance(api_keys, (tuple, list)) or not 1 <= len(api_keys) <= 3 or
            any(not isinstance(key, str) or not key.strip() for key in api_keys)):
        raise ValueError('One or more Tavily API keys are required')
    api_keys = tuple(api_keys)
    for _ in range(web_discovery.MONTHLY_CREDITS * len(api_keys) // 30):
        if time.monotonic() >= deadline - 45 or stop is not None and stop.is_set():
            return
        reservation = client.call('discovery/reserve', {'key_count': len(api_keys)})
        search = reservation.get('search')
        if search is None:
            if reservation.get('reason') not in ('budget_exhausted', 'no_ready_role_titles'):
                raise ValueError('Invalid discovery reservation response')
            logger.info('Web discovery deferred: reason=%s daily_used=%s monthly_used=%s',
                        reservation['reason'], reservation.get('daily_used'), reservation.get('monthly_used'))
            return
        if (not isinstance(search, dict) or set(search) != {'id', 'title', 'platform', 'domain'} or
                type(search['id']) is not int or search['id'] <= 0 or search['platform'] not in web_discovery.PLATFORMS or
                search['domain'] != web_discovery.PLATFORMS[search['platform']] or
                not isinstance(search['title'], str) or not 1 <= len(search['title']) <= role_titles.MAX_TITLE_LENGTH or
                any(ord(c) < 32 for c in search['title'])):
            raise ValueError('Invalid discovery reservation')
        key_slot = reservation.get('key_slot')
        if type(key_slot) is not int or not 1 <= key_slot <= len(api_keys):
            raise ValueError('Invalid reserved Tavily key slot')
        key_slot -= 1
        postings, rejected, status = [], 0, 'complete'
        quota_exhausted = False
        try:
            urls = tavily_search.search(search['title'], api_keys[key_slot], domains=[search['domain']], deadline=deadline)
        except (requests.RequestException, ValueError, TypeError) as error:
            quota_exhausted = (isinstance(error, requests.HTTPError) and error.response is not None
                               and error.response.status_code in (432, 433))
            http_status = (error.response.status_code if isinstance(error, requests.HTTPError)
                           and error.response is not None else 'unavailable')
            logger.error('Web search failed: search_id=%s platform=%s key_slot=%s error=%s http_status=%s quota_exhausted=%s; reservation retained, no retry',
                         search['id'], search['platform'], key_slot + 1, type(error).__name__, http_status, quota_exhausted)
            status = 'failed'
            urls = []
        for url in urls:
            if time.monotonic() >= deadline - 1 or stop is not None and stop.is_set():
                rejected += 1
                continue
            try:
                posting = web_discovery.verify(url, search['platform'], deadline)
                payload = dict(id=search['id'], status=status, postings=[*postings, posting], rejected=tavily_search.MAX_RESULTS)
                if len(json.dumps(payload, allow_nan=False).encode()) > MAX_BODY_BYTES:
                    raise ValueError('Verified postings exceed transfer budget')
                postings.append(posting)
            except (requests.RequestException, ValueError, KeyError, TypeError, UnicodeError) as error:
                rejected += 1
                logger.warning('Web posting unverified: search_id=%s platform=%s error=%s',
                               search['id'], search['platform'], type(error).__name__)
        job_text_cache.put(job_text.parts(posting['raw_json']) for posting in postings)
        # A hosted write failure propagates; uncertain saves are never replayed here.
        outcome = dict(id=search['id'], status=status, postings=postings, rejected=rejected)
        if quota_exhausted:
            outcome['quota_exhausted'] = True
        reply = client.call('discovery/results', outcome)
        if type(reply.get('saved')) is not int or not 0 <= reply['saved'] <= len(postings):
            raise RuntimeError('Discovery results were not acknowledged')
        logger.info('Web discovery checked: search_id=%s platform=%s verified=%s rejected=%s saved=%s',
                    search['id'], search['platform'], len(postings), rejected, reply['saved'])
        if status == 'failed' and not quota_exhausted:
            return  # Provider failure must not consume the rest of the daily budget.


def score_pending(client, deadline, stop, *, quota=None):
    """Consume persisted pending jobs without fetching; bounded batches keep email moving."""
    pool = GroqKeyPool(client, deadline, quota=quota)
    result = 1
    try:
        result = _score_pending(client, deadline, pool, stop=stop)
        return result
    finally:
        if not pool.reporting_failed and not stop.is_set():
            pool.publish("complete" if result == 0 else "deferred")


def score_pending_deterministic(client, deadline, scorer, stop=None):
    """Process hosted fit-score work with the local model and no Groq score request."""
    pool = DeterministicScoringPool(client, deadline, scorer=scorer)
    pool.local_only = True
    result = 1
    try:
        result = _score_pending(client, deadline, pool, stop=stop)
        return result
    finally:
        pool.close(result)


def save_score_result(client, item, result, text_parts=None):
    payload = dict(user_id=item["user"]["id"], job_id=item["job"]["id"],
                   fingerprint=item["fingerprint"], result=result)
    if text_parts:
        payload["text_parts"] = text_parts  # Quoted evidence is checked against this text, never stored.
    reply = client.call("score", payload)
    if reply.get("saved") is True:
        logger.info("Saved score user_id=%s job_id=%s", item["user"]["id"], item["job"]["id"])
        return True
    if reply.get("saved") is False and reply.get("already_scored") is True:
        return False
    raise ValueError("Invalid hosted score acknowledgement")


def save_score_batch(client, items):
    if not 1<=len(items)<=MAX_SCORE_BATCH:
        raise ValueError('Invalid local score batch')
    request={'items':items}
    if len(json.dumps(request,allow_nan=False).encode())>MAX_BODY_BYTES:
        if len(items)==1:
            raise ValueError('Score exceeds hosted transfer limit')
        middle=len(items)//2
        return save_score_batch(client,items[:middle])+save_score_batch(client,items[middle:])
    response=client.call('score-batch',request)
    results=response.get('results') if isinstance(response,dict) else None
    if not isinstance(results,list) or len(results)!=len(items):
        raise ValueError('Incomplete score batch acknowledgement')
    saved=0
    for item,result in zip(items,results):
        if (not isinstance(result,dict) or result.get('user_id')!=item['user_id']
                or result.get('job_id')!=item['job_id']):
            raise ValueError('Score batch identity mismatch')
        if result.get('status')==409:
            logger.info('Changed scoring inputs discarded, latest version remains queued')
        elif result.get('status')==200 and result.get('saved') is True:
            saved+=1
        elif not (result.get('status')==200 and result.get('saved') is False
                  and result.get('already_scored') is True):
            raise ValueError('Invalid score batch acknowledgement')
    return saved


def _score_pending(client, deadline, pool, successful=None, failed=False, stop=None):
    queued = successful is None
    batched = queued and isinstance(pool,DeterministicScoringPool) and pool.local_only
    queue = 'first' if batched else ''
    after, scores, accounts, skipped = 0, 0, 0, 0
    saved, candidate_failures, title_requests = 0, 0, 0
    company_query = "" if queued else "".join("&company_id=" + str(company_id) for company_id in sorted(successful))
    for _ in range(MAX_ACCOUNTS):
        if stop is not None and stop.is_set():
            return 1
        if time.monotonic() >= deadline - 120:
            if queued:
                logger.info("Queue batch time budget reached; pending jobs remain stored for the next batch.")
                return 0
            logger.error("Matching time budget reached; remaining scores deferred")
            return 1
        route = "work?after=" + str(after) + company_query + ('&queue='+queue if queue else '')
        payload = client.call(route)
        if "role_profile_required" in payload:
            required = payload["role_profile_required"]
            if (not isinstance(required, dict) or not isinstance(required.get("user"), dict) or
                    type(required["user"].get("id")) is not int or required["user"]["id"] <= after or
                    required["user"]["id"] != payload.get("next") or payload.get("items") != [] or
                    not isinstance(required.get("fingerprint"), str) or
                    len(required["fingerprint"]) != 64 or required.get("version") != role_titles.VERSION or
                    required.get("model") != pipeline.GROQ_MODEL):
                raise ValueError("Invalid resume title work item")
            if scores + title_requests >= MAX_SCORES:
                logger.info("Groq request budget reached; title suggestions remain pending.")
                return 0 if queued else 1
            if stop is not None and stop.is_set():
                return 1
            title_requests += 1
            profile = role_titles.validate(pool.suggest_titles(required["user"]), required["user"]["resume_text"])
            if stop is not None and stop.is_set():
                return 1
            reply = client.call("role-titles", dict(user_id=required["user"]["id"],
                fingerprint=required["fingerprint"], version=role_titles.VERSION,
                model=pipeline.GROQ_MODEL, profile=profile))
            if reply.get("saved") is not True:
                raise RuntimeError("Resume title profile was not acknowledged")
            logger.info("Resume role-family profile saved: user_id=%s families=%s status=%s",
                        required["user"]["id"], len(profile["families"]), profile["status"])
            payload = client.call(route)
            if "role_profile_required" in payload:
                raise RuntimeError("Resume title profile changed; restart the scoring batch")
        if "next" not in payload:
            raise ValueError("Missing work cursor")
        next_id = cursor(payload["next"], after)
        items = payload.get("items")
        if not isinstance(items, list) or len(items) > (MAX_SCORE_BATCH if batched else MAX_WORK_ITEMS):
            raise ValueError("Invalid work batch")
        if next_id is None:
            if items:
                raise ValueError("Work without an account cursor")
            if queue=='first':
                queue='backlog'
                after=0
                continue
            logger.info("Scoring summary: eligible_accounts=%s evaluations_attempted=%s candidates_skipped_failed_boards=%s scores_saved=%s candidates_failed=%s partial_failure=%s title_profiles_attempted=%s",
                        accounts, scores, skipped, saved, candidate_failures, failed, title_requests)
            return 0 if queued else int(failed)
        after = next_id
        accounts += 1
        if not items and queued and 'empty_task' in payload:
            acknowledgement = payload['empty_task']
            if not isinstance(acknowledgement, dict) or acknowledgement.get('user_id') != after:
                raise ValueError('Invalid empty-task acknowledgement')
            reply = client.call('complete-empty', acknowledgement)
            if type(reply.get('completed')) is not bool:
                raise ValueError('Invalid empty-task completion response')
        pending_scores = []
        budget_reached = False
        for item in items:
            if stop is not None and stop.is_set():
                return 1
            if scores + title_requests >= MAX_SCORES or time.monotonic() >= deadline - 120:
                if queued:
                    if pending_scores:
                        budget_reached = True
                        break
                    logger.info("Queue batch budget reached; pending jobs remain stored for the next batch.")
                    return 0
                logger.error("Scoring budget reached; remaining scores deferred")
                return 1
            if (not isinstance(item, dict) or not isinstance(item.get("user"), dict) or
                    not isinstance(item.get("job"), dict) or item["user"].get("id") != after or
                    type(item["job"].get("id")) is not int or item["job"]["id"] <= 0 or
                    not isinstance(item["user"].get("resume_text"), str) or
                    not isinstance(item.get("company_name"), str) or
                    not isinstance(item.get("fingerprint"), str) or len(item["fingerprint"]) != 64):
                raise ValueError("Invalid scoring work item")
            if not queued and item["job"]["company_id"] not in successful:
                skipped += 1
                continue
            scores += 1
            try:
                item = dict(item, job=job_text_cache.hydrate(item['job']))
                prepared = career_sources.prepare_job(item['job'], deadline - 120)
                job_text_cache.require_text(prepared)
            except career_sources.CareerJobUnavailable as unavailable:
                try:
                    reply = client.call('job-unavailable', dict(user_id=after, job_id=item['job']['id'],
                        fingerprint=item['fingerprint'], reason=unavailable.reason))
                    if reply.get('saved') is not True:
                        raise RuntimeError('Unavailable posting was not acknowledged')
                except HostedInputsChanged:
                    logger.info('Unavailable posting inputs changed: job_id=%s; latest state remains authoritative.',
                                item['job']['id'])
                    continue
                except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError) as error:
                    logger.error('Unavailable posting update failed: job_id=%s error=%s; remaining work deferred',
                                 item['job']['id'], type(error).__name__)
                    return 1
                logger.info('Verified unavailable posting removed from active scoring queue: job_id=%s', item['job']['id'])
                continue
            except (requests.RequestException, ValueError, KeyError, TypeError) as error:
                response = error.response if isinstance(error, requests.RequestException) else None
                if response is not None and response.status_code == 410:
                    try:
                        reply = client.call('job-unavailable', dict(user_id=after,
                            job_id=item['job']['id'], fingerprint=item['fingerprint'],
                            reason='official_detail_410'))
                        if reply.get('saved') is not True:
                            raise RuntimeError('Unavailable posting was not acknowledged')
                    except HostedInputsChanged:
                        logger.info('Unavailable posting inputs changed: job_id=%s; latest state remains authoritative.',
                                    item['job']['id'])
                    except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError) as update_error:
                        logger.error('Unavailable posting update failed: job_id=%s error=%s; remaining work deferred',
                                     item['job']['id'], type(update_error).__name__)
                        return 1
                    else:
                        logger.info('Officially unavailable posting removed from active scoring queue: job_id=%s',
                                    item['job']['id'])
                    continue
                logger.error('Career description failed: user_id=%s job_id=%s error=%s http_status=%s; candidate deferred',
                             after, item['job']['id'], type(error).__name__,
                             response.status_code if response is not None else 'unavailable')
                reason = ('transport' if isinstance(error, requests.RequestException) else
                          'incomplete' if isinstance(error, career_sources.CareerDescriptionIncomplete) else
                          'invalid_detail')
                try:
                    reply = client.call('description-deferred', dict(
                        user_id=after, job_id=item['job']['id'], fingerprint=item['fingerprint'], reason=reason))
                    if reply.get('saved') is not True:
                        raise RuntimeError('Description cooldown was not acknowledged')
                except HostedInputsChanged:
                    logger.info('Description inputs changed; latest posting remains eligible')
                except (requests.RequestException, RuntimeError, ValueError, KeyError, TypeError) as write_error:
                    logger.error('Description cooldown failed (%s); remaining work deferred',
                                 type(write_error).__name__)
                    return 1
                failed = True
                candidate_failures += 1
                continue
            stage = "description"
            try:
                if prepared != item['job']:
                    raw = json.loads(prepared['raw_json'])
                    detail = client.call('description', dict(user_id=after, job_id=prepared['id'],
                        fingerprint=item['fingerprint'], description=raw['descriptionHtml'],
                        title=prepared['title'], location=prepared.get('location'), employment_type=raw.get('employmentType'),
                        title_gate=True))
                    if type(detail.get('eligible')) is not bool or not isinstance(detail.get('job'), dict):
                        raise ValueError('Invalid description response')
                    if (detail['job'].get('id') != prepared['id'] or
                            detail['job'].get('company_id') != prepared['company_id'] or
                            not isinstance(detail.get('fingerprint'), str) or len(detail['fingerprint']) != 64):
                        raise ValueError('Description response identity changed')
                    if not detail['eligible']:
                        continue
                    item = dict(item, job=job_text_cache.remember(prepared, detail['job']),
                                fingerprint=detail['fingerprint'])
                stage = "evaluation"
                if isinstance(pool, DeterministicScoringPool):
                    pending_scores.append((item, pool.submit(item["user"], item["job"], item["company_name"])))
                    continue
                # Only an explicit Groq rate-limit rejection permits advancing a key.
                result = pool.score(item["user"], item["job"], item["company_name"])
                stage = "save"
                if save_score_result(client, item, result,
                                     text_parts=job_text.parts(job_text.load(item["job"]["raw_json"]))):
                    saved += 1
            except groq_limits.CooldownPending:
                raise
            except (requests.RequestException, ValueError, KeyError, TypeError, RuntimeError) as error:
                response = error.response if isinstance(error, requests.RequestException) else None
                status = (response.status_code if response is not None else
                          error.status if isinstance(error, HostedOperationError) else None)
                if queued and isinstance(error, HostedInputsChanged) and stage in ("description", "save"):
                    logger.info("Queue inputs changed: user_id=%s job_id=%s stage=%s; rejected result discarded, latest job remains pending.",
                                after, item["job"]["id"], stage)
                    continue
                # Only known evaluation rejections are local to this candidate.
                # Hosted writes and service availability failures remain stop conditions.
                candidate_failure = stage == "evaluation" and (
                    isinstance(error, (ValueError, KeyError, TypeError)) or
                    (isinstance(error, requests.HTTPError) and status in CANDIDATE_HTTP_STATUSES))
                logger.error("Scoring operation failed: user_id=%s job_id=%s stage=%s error=%s http_status=%s; %s",
                             after, item["job"]["id"], stage, type(error).__name__,
                             status if status is not None else "unavailable",
                             "candidate deferred; continuing" if candidate_failure else "remaining work deferred")
                if candidate_failure:
                    failed = True
                    candidate_failures += 1
                    continue
                return 1
        completed_scores=[]
        for item, future in pending_scores:
            if stop is not None and stop.is_set():
                return 1
            stage = "evaluation"
            try:
                result = future.result()
                stage = "save"
                if batched:
                    completed_scores.append(dict(user_id=item['user']['id'],job_id=item['job']['id'],
                                                 fingerprint=item['fingerprint'],result=result))
                    continue
                if save_score_result(client, item, result):
                    saved += 1
            except groq_limits.CooldownPending:
                raise
            except (requests.RequestException, ValueError, KeyError, TypeError, RuntimeError) as error:
                response = error.response if isinstance(error, requests.RequestException) else None
                status = (response.status_code if response is not None else
                          error.status if isinstance(error, HostedOperationError) else None)
                if queued and isinstance(error, HostedInputsChanged) and stage == "save":
                    logger.info("Queue inputs changed: user_id=%s job_id=%s stage=%s; rejected result discarded, latest job remains pending.",
                                after, item["job"]["id"], stage)
                    continue
                candidate_failure = stage == "evaluation" and (
                    isinstance(error, (ValueError, KeyError, TypeError)) or
                    (isinstance(error, requests.HTTPError) and status in CANDIDATE_HTTP_STATUSES))
                logger.error("Scoring operation failed: user_id=%s job_id=%s stage=%s error=%s http_status=%s; %s",
                             after, item["job"]["id"], stage, type(error).__name__,
                             status if status is not None else "unavailable",
                             "candidate deferred; continuing" if candidate_failure else "remaining work deferred")
                if candidate_failure:
                    failed = True
                    candidate_failures += 1
                    continue
                return 1
        if completed_scores:
            if stop is not None and stop.is_set():
                return 1
            saved+=save_score_batch(client,completed_scores)
        if budget_reached:
            logger.info("Queue batch budget reached; pending jobs remain stored for the next batch.")
            return 0
    if queued:
        logger.info("Queue account budget reached; remaining work stays stored for the next batch.")
        return 0
    logger.error("Account budget reached; remaining work deferred")
    return 1


def send_emails(client, deadline, immediate=False, matches_only=False, similarity_only=False):
    after = 0
    for _ in range(MAX_ACCOUNTS):
        if time.monotonic() >= deadline - 100:
            logger.error("Email time budget reached; remaining accounts deferred")
            return 1
        path = ("email/similarity" if similarity_only else "email/matches" if matches_only else
                "email/immediate" if immediate else "email")
        payload = client.call(path, dict(after=after))
        if "next" not in payload or type(payload.get("sent")) is not bool:
            raise ValueError("Invalid email response")
        next_id = cursor(payload["next"], after)
        if next_id is None:
            break
        logger.info("Email checked user_id=%s accepted=%s", next_id, payload.get("sent") is True)
        after = next_id
    else:
        logger.error("Email account budget reached; remaining accounts deferred")
        return 1
    if immediate or matches_only or similarity_only:
        return 0
    return send_onboarding_reminders(client, deadline)


def send_onboarding_reminders(client, deadline):
    for _ in range(MAX_ACCOUNTS):
        if time.monotonic() >= deadline - 100:
            logger.error("Onboarding reminder time budget reached; remaining reminders deferred")
            return 1
        payload = client.call("email/onboarding-reminder", {})
        if type(payload.get("sent")) is not bool or type(payload.get("done")) is not bool:
            raise ValueError("Invalid onboarding reminder response")
        if payload["done"]:
            return 0
        if not payload["sent"]:
            raise ValueError("Onboarding reminder response made no progress")
    logger.error("Onboarding reminder account budget reached; remaining reminders deferred")
    return 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("matching", "fetch", "email"))
    parser.add_argument("--provider", choices=("groq", "deterministic"), default="deterministic",
                        help="matching score provider; deterministic uses the prepared local model")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    client = None
    try:
        budgets = {"matching": MATCHING_SECONDS, "fetch": FETCH_SECONDS, "email": EMAIL_SECONDS}
        deadline = time.monotonic() + budgets[args.mode]
        client = HostedClient()
        if args.mode == "email":
            return send_emails(client, deadline)
        return fetch_and_score(client, deadline, fetch_only=args.mode == "fetch", provider=args.provider)
    except (requests.RequestException, ValueError, RuntimeError, KeyError, TypeError) as error:
        logger.error("Cloud worker stopped (%s); inspect hosted logs before retrying uncertain sends", type(error).__name__)
        return 1
    finally:
        if client is not None:
            client.close()


if __name__ == "__main__":
    job_text_cache.configure(Path(__file__).resolve().parents[1] / "data")
    raise SystemExit(main())
