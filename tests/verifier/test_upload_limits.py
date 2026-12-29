"""One client cannot hold the verifier's slots; every 429 says when to retry."""
import http.client
from importlib.resources import files
import json
import re
import socket
import threading
import time
import unittest

from ariadne_mark.server import make_server


class Service:
    """A server around a verify function, stopped at the end of the block."""
    def __init__(self, verify=lambda self, path: {'label': 'ok'}, **options):
        self.server = make_server(type('SDK', (), {'verify': verify})(), port=0, **options)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown(); self.server.server_close(); self.thread.join()

    def post(self, path='/verify?format=png', body=b'fixture'):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            connection.request('POST', path, body=body)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), json.loads(response.read())
        finally:
            connection.close()

    def open_upload(self, length=1 << 20):
        connection = socket.create_connection(self.server.server_address, timeout=5)
        connection.sendall(b'POST /verify?format=png HTTP/1.0\r\nContent-Length: %d\r\n\r\nx' % length)
        return connection


class RetryAfterTests(unittest.TestCase):
    def assert_busy(self, answer):
        status, headers, _ = answer
        self.assertEqual(status, 429)
        self.assertGreater(int(headers.get('Retry-After', 0)), 0)

    def test_busy_upload_slots_say_when_to_retry(self):
        with Service(upload_slots=1, public_manifests=True, feedback_db=None) as service:
            slow = service.open_upload()
            try:
                time.sleep(.1)
                self.assert_busy(service.post())
                self.assert_busy(service.post('/matches/byBinding', b'{}'))
            finally:
                slow.close()

    def test_busy_inference_says_when_to_retry(self):
        started, finish = threading.Event(), threading.Event()
        def verify(self, path):
            started.set(); finish.wait(5)
            return {'label': 'ok'}
        with Service(verify) as service:
            first = threading.Thread(target=service.post)
            first.start()
            try:
                self.assertTrue(started.wait(5))
                self.assert_busy(service.post())
            finally:
                finish.set(); first.join()


class MinimumRateTests(unittest.TestCase):
    def trickle(self, service, seconds, first=b''):
        """Send ``first``, then one byte at a time; return seconds until the server answers."""
        connection, start = service.open_upload(), time.monotonic()
        connection.sendall(first)
        connection.settimeout(.05)
        try:
            while time.monotonic() - start < seconds:
                try:
                    connection.sendall(b'x')
                    answer = connection.recv(1024)
                    if answer:
                        elapsed = time.monotonic() - start
                        connection.settimeout(3)
                        while part := connection.recv(1024):  # headers and body may arrive apart
                            answer += part
                        return elapsed, answer
                except socket.timeout:
                    pass
                except OSError:
                    break
            return time.monotonic() - start, b''
        finally:
            connection.close()

    def test_a_trickled_upload_loses_its_slot_long_before_the_deadline(self):
        with Service(upload_timeout=6, min_upload_rate=1000, rate_grace=.3, rate_window=.3) as service:
            elapsed, answer = self.trickle(service, 5)
            self.assertIn(b'408', answer.split(b'\r\n')[0])
            self.assertIn(b'upload_too_slow', answer)
            self.assertLess(elapsed, 2)

    def test_a_fast_start_does_not_buy_time_for_a_later_trickle(self):
        with Service(upload_timeout=6, min_upload_rate=1000, rate_grace=.3, rate_window=.3) as service:
            elapsed, answer = self.trickle(service, 5, first=b'x' * 200000)  # an average would allow 200 s
            self.assertIn(b'upload_too_slow', answer)
            self.assertLess(elapsed, 2)

    def test_a_steady_upload_above_the_minimum_is_accepted(self):
        with Service(upload_timeout=6, min_upload_rate=1000, rate_grace=.2, rate_window=.2) as service:
            connection = service.open_upload(8001)
            for _ in range(16):
                time.sleep(.05)
                connection.sendall(b'x' * 500)
            connection.settimeout(3)
            self.assertIn(b'200', connection.recv(1024).split(b'\r\n')[0])
            connection.close()


class EdgeConfigurationTests(unittest.TestCase):
    """Static contract; the nginx behaviour itself is exercised with the kit."""
    def setUp(self):
        assets = files('ariadne_mark').joinpath('kit_assets')
        self.proxy = assets.joinpath('kit-proxy.conf').read_text()
        self.nginx = assets.joinpath('nginx.conf').read_text()

    def test_one_address_cannot_take_all_upload_slots(self):
        import inspect
        slots = inspect.signature(make_server).parameters['upload_slots'].default
        limits = [int(n) for n in re.findall(r'limit_conn uploads (\d+);', self.proxy)]
        self.assertTrue(limits)
        self.assertLessEqual(max(limits), 2)
        self.assertLess(max(limits), slots)
        self.assertIn('zone=uploads:', self.nginx)

    def test_edge_429_carries_retry_after(self):
        self.assertIn('"429:"', self.nginx)
        self.assertIn('add_header Retry-After $edge_retry_after always;', self.proxy)


if __name__ == '__main__':
    unittest.main()
