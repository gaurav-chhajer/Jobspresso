"""Explicit single PC cycle: cached MiniLM retrieval, then at most ten Qwen pairs/user."""

import logging
import time

import requests

from backend import career_sources, pipeline_skeleton as pipeline
from backend.job_relevance import MODEL_VERSION, TOP_K
from backend.qwen_relevance import Reranker, ROOT
from scripts import job_text_cache

logger = logging.getLogger(__name__)


def rerank_pending(client, reranker, deadline):
    after = 0
    for _ in range(10000):
        if time.monotonic() >= deadline - 30:
            logger.warning('Relevance cycle time budget reached')
            return 1
        payload = client.call('relevance/claim', dict(after=after, model_version=MODEL_VERSION))
        next_user, work = payload.get('next'), payload.get('work')
        if next_user is None:
            if work is not None:
                raise ValueError('Invalid relevance cursor')
            return 0
        if type(next_user) is not int or not after < next_user <= 2147483647:
            raise ValueError('Relevance cursor did not advance')
        after = next_user
        if work is None:
            continue
        if (not isinstance(work, dict) or work.get('user_id') != next_user
                or work.get('model_version') != MODEL_VERSION or not isinstance(work.get('resume'), str)
                or not isinstance(work.get('items'), list) or not 1 <= len(work['items']) <= TOP_K
                or any(not isinstance(work.get(key), str) or len(work[key]) != 64 for key in ('token', 'fingerprint'))):
            raise ValueError('Invalid relevance work')
        results = []

        def publish(failed):
            reply = client.call('relevance/result', dict(user_id=next_user, token=work['token'],
                fingerprint=work['fingerprint'], model_version=MODEL_VERSION, results=results, failed=failed))
            if reply.get('saved') is not True:
                raise RuntimeError('Relevance result was not acknowledged')

        for item in work['items']:
            try:
                if time.monotonic() >= deadline - 30:
                    raise TimeoutError('Relevance inference budget reached')
                if (not isinstance(item, dict) or type(item.get('job_id')) is not int or item['job_id'] <= 0):
                    raise ValueError('Invalid relevance pair')
                prepared = career_sources.prepare_job(job_text_cache.hydrate(item['job']), deadline - 30)
                description = pipeline.extract_job_description(prepared)
                results.append(dict(job_id=item['job_id'], score=reranker.score(work['resume'], item['title'], description)))
            except (requests.RequestException, ValueError, RuntimeError, TimeoutError, KeyError, TypeError):
                logger.error('Relevance inference failed: user_id=%s; task stopped', next_user)
                publish(True)
                return 1
            publish(False)
    raise RuntimeError('Relevance profile budget reached')


def main():
    from backend.hosting import load_hosted_environment
    from scripts.run_cloud_worker import HostedClient
    from scripts.run_similarity import score_pending
    from scripts.run_pipeline import exclusive_cycle
    from contextlib import closing
    load_hosted_environment(ROOT / '.env')
    job_text_cache.configure(ROOT / 'data')
    deadline = time.monotonic() + 3600
    with exclusive_cycle(ROOT / 'data/relevance-worker.lock'), closing(HostedClient()) as client:
        model = Reranker()  # Fail before remote work if the local artifact is unavailable.
        indexed = score_pending(client, deadline)
        reranked = rerank_pending(client, model, deadline)
        return max(indexed, reranked)


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    try:
        raise SystemExit(main())
    except Exception as error:
        # Final CLI boundary; HTTP exception text can contain private infrastructure.
        logger.error('Relevance worker stopped (%s); inspect configuration and restart explicitly.', type(error).__name__)
        raise SystemExit(1) from error
