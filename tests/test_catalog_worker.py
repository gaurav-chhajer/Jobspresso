"""Catalog and legacy recovery share download bounds and independent lifecycles."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3
import threading
import time
import unittest
from unittest.mock import MagicMock,patch

from scripts import catalog_recovery,fetch_recovery,watch_hosted_jobs


class CatalogWorkerTests(unittest.TestCase):
    def test_legacy_and_catalog_downloads_share_four_slots_and_release_after_failure(self):
        slots=threading.BoundedSemaphore(4)
        stop=threading.Event()
        barrier=threading.Barrier(4,timeout=5)
        lock=threading.Lock()
        active=peak=0
        def source(*args):
            nonlocal active,peak
            with lock:
                active+=1
                peak=max(peak,active)
            try:
                barrier.wait()
                return []
            finally:
                with lock:active-=1
        deadline=time.monotonic()+1000
        with patch.object(fetch_recovery,'prepare',side_effect=source),patch.object(catalog_recovery.catalog_sources,'fetch',side_effect=source),ThreadPoolExecutor(max_workers=8) as executor:
            futures=[]
            for _ in range(4):
                futures.append(executor.submit(fetch_recovery.prepare_with_slots,{},deadline,stop,slots))
                futures.append(executor.submit(catalog_recovery.download,
                                               {'id': 1, 'platform': 'ashby'},[],deadline,stop,slots))
            for future in futures:future.result(timeout=10)
        self.assertEqual(peak,4)
        with patch.object(fetch_recovery,'prepare',side_effect=ValueError('Synthetic source failure')):
            with self.assertRaises(ValueError):fetch_recovery.prepare_with_slots({},deadline,stop,slots)
        for _ in range(4):self.assertTrue(slots.acquire(blocking=False))
        self.assertFalse(slots.acquire(blocking=False))
        for _ in range(4):slots.release()

    def test_catalog_and_fetch_supervisors_receive_same_limiter_and_close_clients(self):
        entered=threading.Event()
        clients=[]
        limits=[]
        def factory(*args):
            client=MagicMock();clients.append(client);return client
        def fetch(client,stop,slots):
            limits.append(slots)
            self.assertTrue(entered.wait(3))
            stop.set()
            return 0
        def catalog(client,stop,slots):
            limits.append(slots)
            entered.set()
            stop.wait(3)
            return 0
        with patch.object(watch_hosted_jobs,'exclusive_cycle',return_value=MagicMock()),patch.object(watch_hosted_jobs,'_QueuedClient',side_effect=factory),patch.object(watch_hosted_jobs,'_fetch_loop',side_effect=fetch),patch.object(watch_hosted_jobs,'_catalog_loop',side_effect=catalog),patch.object(watch_hosted_jobs,'_scoring_supervisor',return_value=0):
            self.assertEqual(watch_hosted_jobs.run_queued('deterministic'),0)
        self.assertEqual(len(limits),2)
        self.assertIs(limits[0],limits[1])
        self.assertEqual(len(clients),2)
        for client in clients:client.close.assert_called_once()

    def test_catalog_local_database_error_is_reported_and_does_not_lose_queue(self):
        stop=threading.Event()
        client=MagicMock()
        with patch.object(catalog_recovery,'run_round',side_effect=sqlite3.OperationalError('Synthetic locked database')),patch.object(stop,'wait',return_value=True),patch.object(watch_hosted_jobs.worker,'report_health') as health,self.assertLogs(watch_hosted_jobs.logger,level='ERROR'):
            self.assertEqual(watch_hosted_jobs._catalog_loop(client,stop,threading.BoundedSemaphore(4)),0)
        self.assertEqual(health.call_args_list[-1].args,(client,'catalog','failed'))
        self.assertEqual(health.call_args_list[-1].kwargs,dict(error_code='worker_error'))
