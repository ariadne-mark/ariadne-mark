"""Checks wait for the single model slot; one client cannot keep it for itself."""
import http.client
from importlib.resources import files
import json
from pathlib import Path
import re
import socket
import threading
import time
import unittest

from ariadne_mark.server import make_server

GROUP = 'X-Ariadne-Client-Group'
REFERENCE = Path(__file__).parents[2] / 'apps/verifier/nginx.conf'


class Service:
    """A real HTTP server whose checks run until the test finishes them."""
    def __init__(self, **options):
        self.order, self.paths, self.running = [], [], threading.Semaphore(0)
        self.finish = threading.Semaphore(0)
        service = self

        class SDK:
            def verify(self, path):
                service.order.append(Path(path).read_bytes().decode()); service.paths.append(Path(path))
                service.running.release()
                if not service.finish.acquire(timeout=10):
                    raise RuntimeError('test did not finish the check')
                if service.order[-1] == 'broken':
                    raise RuntimeError('broken')
                return {'label': 'ok'}
        self.server = make_server(SDK(), port=0, **options)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.answers, self.senders = {}, []

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        for _ in range(20):
            self.finish.release()
        for sender in self.senders:
            sender.join(10)
        self.server.shutdown(); self.server.server_close(); self.thread.join()

    def post(self, name, group=None, path='/verify?format=png', body=None):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=15)
        try:
            connection.request('POST', path, body=body or name.encode(), headers={GROUP: group} if group else {})
            response = connection.getresponse()
            self.answers[name] = (response.status, dict(response.getheaders()), json.loads(response.read()))
        finally:
            connection.close()
        return self.answers[name]

    def send(self, name, group=None):
        """Start one check in the background and let it reach the queue."""
        sender = threading.Thread(target=self.post, args=(name, group), daemon=True)
        self.senders.append(sender); sender.start(); time.sleep(.15)

    def wait_running(self):
        assert self.running.acquire(timeout=5), 'no check started'

    def run_all(self, count):
        for _ in range(count):
            self.finish.release(); time.sleep(.05)
        for sender in self.senders:
            sender.join(10)


class QueueTests(unittest.TestCase):
    def test_a_second_check_waits_and_is_answered(self):
        with Service() as service:
            service.send('first'); service.wait_running(); service.send('second')
            self.assertEqual(service.order, ['first'])
            service.run_all(2)
        self.assertEqual([service.answers[n][0] for n in ('first', 'second')], [200, 200])

    def test_one_client_gets_no_second_turn_while_another_waits(self):
        with Service() as service:
            service.send('a1', '7'); service.wait_running()
            service.send('a2', '7'); service.send('a3', '7'); service.send('b1', '8')
            service.run_all(4)
        self.assertEqual(service.order, ['a1', 'b1', 'a2', 'a3'])

    def test_other_clients_keep_their_order(self):
        with Service() as service:
            service.send('a1', '1'); service.wait_running()
            for name, group in (('b1', '2'), ('c1', '3'), ('a2', '1')):
                service.send(name, group)
            service.run_all(4)
        self.assertEqual(service.order, ['a1', 'b1', 'c1', 'a2'])

    def test_without_an_edge_the_order_is_first_come_first_served(self):
        with Service() as service:
            service.send('1'); service.wait_running()
            service.send('2'); service.send('3'); service.send('4', 'not a group')
            service.run_all(4)
        self.assertEqual(service.order, ['1', '2', '3', '4'])

    def test_the_wait_is_bounded(self):
        with Service(queue_wait=.3) as service:
            service.send('first'); service.wait_running()
            started = time.monotonic()
            status, headers, answer = service.post('late')
            self.assertLess(time.monotonic() - started, 3)
            self.assertEqual((status, answer['error']), (429, 'verifier_busy'))
            self.assertGreater(int(headers['Retry-After']), 0)
            service.run_all(1)
        self.assertEqual(service.order, ['first'])

    def test_a_client_that_left_loses_its_place_and_its_slot(self):
        with Service(upload_slots=2) as service:
            service.send('first'); service.wait_running()
            gone = socket.create_connection(service.server.server_address, timeout=5)
            gone.sendall(b'POST /verify?format=png HTTP/1.0\r\nContent-Length: 4\r\n\r\ngone')
            time.sleep(.2)
            self.assertEqual(service.post('refused')[2]['error'], 'upload_slots_busy')
            gone.close(); time.sleep(1.2)
            service.send('next'); service.run_all(2)
        self.assertEqual(service.order, ['first', 'next'])
        self.assertEqual(service.answers['next'][0], 200)

    def test_a_failed_check_hands_over_the_slot(self):
        with Service() as service:
            service.send('broken'); service.wait_running(); service.send('next')
            service.finish.release(); service.wait_running(); service.run_all(1)
        self.assertEqual((service.answers['broken'][0], service.answers['next'][0]), (503, 200))

    def test_uploaded_files_are_deleted(self):
        with Service() as service:
            service.send('first'); service.wait_running(); service.send('second'); service.run_all(2)
        self.assertEqual([p.exists() for p in service.paths], [False, False])

    def test_waiting_checks_do_not_block_small_requests(self):
        with Service(upload_slots=2, public_manifests=True) as service:
            service.send('first'); service.wait_running(); service.send('second')
            self.assertEqual(service.post('third')[2]['error'], 'upload_slots_busy')
            self.assertNotEqual(service.post('lookup', path='/matches/byBinding', body=b'{}')[0], 429)
            service.run_all(2)


class ConfigurationTests(unittest.TestCase):
    def test_the_edge_sends_a_group_and_no_address(self):
        kit = files('ariadne_mark').joinpath('kit_assets')
        nginx, proxy = kit.joinpath('nginx.conf').read_text(), kit.joinpath('kit-proxy.conf').read_text()
        self.assertIn(f'proxy_set_header {GROUP} $client_group_tens$client_group_ones;', proxy)
        for name in ('tens', 'ones'):
            block = re.search(r'split_clients "\w+ \$remote_addr" \$client_group_' + name + r' \{(.*?)\}', nginx, re.S).group(1)
            self.assertEqual(re.findall(r'(?:10%|\*) (\d);', block), [str(n) for n in range(10)])
        for line in proxy.splitlines():
            if line.strip().startswith('proxy_set_header'):
                self.assertNotIn('addr', line)

    @unittest.skipUnless(REFERENCE.is_file(), 'requires the source tree')
    def test_the_reference_proxy_outlasts_the_wait_and_the_check(self):
        from ariadne_mark.server import QUEUE_WAIT
        self.assertGreater(int(re.search(r'proxy_read_timeout (\d+)s', REFERENCE.read_text()).group(1)), QUEUE_WAIT + 180)

    def test_the_kit_proxy_and_the_page_outlast_the_wait_and_the_check(self):
        from ariadne_mark.kit import _nginx
        from ariadne_mark.server import QUEUE_WAIT
        rendered = _nginx({'mode': 'development', 'max_upload_mb': 128, 'verification_timeout': 180})
        self.assertGreater(int(re.search(r'proxy_read_timeout (\d+)s', rendered).group(1)), QUEUE_WAIT + 180)
        page = files('ariadne_mark').joinpath('verifier_assets', 'app.js').read_text()
        self.assertGreater(int(re.search(r'active\.abort\(\), (\d+)\)', page).group(1)), 1000 * (120 + QUEUE_WAIT + 180))


if __name__ == '__main__':
    unittest.main()
