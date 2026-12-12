"""Explicit offline real-model smoke test on a disposable database/cache."""

import time
import unittest
from contextlib import closing
from pathlib import Path

from backend.local_embeddings import LocalScorer
from backend.qwen_relevance import Reranker
from backend import job_relevance
from scripts.run_similarity import score_pending
from scripts.run_relevance_worker import rerank_pending
from tests import test_job_relevance


class RelevanceModelChecks(unittest.TestCase):
    setUp = test_job_relevance.RelevanceTests.setUp
    user = test_job_relevance.RelevanceTests.user

    def test_local_models_through_authenticated_worker_contract(self):
        owner = self

        class LocalClient:
            def call(self, path, data=None):
                url = '/internal/worker/' + path
                response = (owner.worker.get(url, headers=test_job_relevance.HEADERS) if data is None else
                            owner.worker.post(url, json=data, headers=test_job_relevance.HEADERS))
                try:
                    owner.assertEqual(response.status_code, 200, response.json)
                    return response.json
                finally:
                    response.close()
                    response.request.input_stream.close()

        client = LocalClient()
        deadline = time.monotonic() + 240
        with closing(LocalScorer(cache_path=Path(self.directory.name) / 'embeddings.db')) as scorer:
            self.assertEqual(score_pending(client, deadline, scorer), 0)
        self.assertEqual(rerank_pending(client, Reranker(), deadline), 0)
        state = job_relevance.snapshot(self.conn, self.user())
        self.assertEqual((state['status'], state['indexed'], state['completed']), ('complete', 2, 2))
