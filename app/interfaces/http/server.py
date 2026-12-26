"""HTTP adapter for the local, API-key protected miner API."""
import hmac
import json
import os
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

from app import config as cfg
from app import runtime
from app.services import miner as service
from app.interfaces.http import routes

Problem = service.Problem
try:
    KEY = runtime.env_required('MINER_API_KEY')
except RuntimeError:
    raise SystemExit(cfg.MINER_API_KEY_MISSING)
if len(KEY) < 32: raise SystemExit(cfg.MINER_API_KEY_TOO_SHORT.format(min=32))
PROFILE_MISMATCH_MSG = cfg.PROFILE_MISMATCH_MSG
SERVER_BUSY_MSG = cfg.API_BUSY
MAX_CONCURRENT_REQUESTS = 16

# Routes that skip profiles.lock() + profiles.recover() are declared in the
# route registry (needs_lock=False). Everything else is serialized.
NEEDS_LOCK_READS = routes.NEEDS_LOCK_READS
BATCH_METHODS = routes.BATCH_METHODS


def needs_profile_lock(method, parts):
    """True unless (method, path) is declared lock-free in the route registry."""
    return routes.needs_profile_lock(method, parts)


def profile_matches(active, header):
    """Stale-tab check: bootstrap (no active profile) always matches; otherwise header must equal str(active)."""
    return routes.profile_matches(active, header)


def validate_batch_requests(payload):
    """Validate all generic batch items before any of them runs."""
    return routes.validate_batch_requests(payload)


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def setup(self):
        super().setup(); self.connection.settimeout(30)
    def respond(self,status,obj):
        body=json.dumps(obj,ensure_ascii=False).encode(); self.send_response(status)
        self.send_header('Content-Type','application/json; charset=utf-8'); self.send_header('Content-Length',str(len(body)))
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('X-Frame-Options','DENY')
        self.send_header('Content-Security-Policy',"default-src 'none'")
        self.end_headers(); self.wfile.write(body)
    def body(self, max_size=cfg.API_BODY_LIMIT):
        try: size=int(self.headers.get('Content-Length','0'))
        except (ValueError, TypeError): raise Problem(400,cfg.ERR_INVALID_CONTENT_LENGTH)
        if size<1 or size>max_size: raise Problem(400,cfg.ERR_JSON_BODY)
        try: obj=json.loads(self.rfile.read(size))
        except (ValueError,UnicodeError): raise Problem(400,cfg.ERR_INVALID_JSON)
        if not isinstance(obj,dict): raise Problem(400,cfg.ERR_EXPECTED_OBJECT)
        return obj
    def handle_request(self):
        # Route fakes in tests may omit body() for routes that never read one.
        return Handler.handle_route(
            self, self.command, self.path, getattr(self, 'body', None)
        )
    def handle_route(self, method, path, body_reader):
        return routes.handle_route(self, method, path, body_reader)
    def dispatch(self):
        try:
            # Single auth gate: validate X-API-Key before importing profiles or
            # touching profile lock/recovery, so unauthenticated requests have no side effects.
            if not hmac.compare_digest(self.headers.get('X-API-Key','').encode(),KEY.encode()): raise Problem(401,cfg.ERR_INVALID_API_KEY)
            u=urlsplit(self.path); parts=[unquote(x) for x in u.path.strip('/').split('/')]
            if needs_profile_lock(self.command, parts):
                from app.services import profiles
                with profiles.lock():
                    profiles.recover()
                    status,data=self.handle_request()
            else:
                status,data=self.handle_request()
            self.respond(status,data)
        except Problem as e: self.respond(e.status,{'error':e.msg})
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            self.respond(500,{'error':cfg.ERR_INTERNAL.format(error_type=type(e).__name__)})
    do_GET=do_POST=do_PUT=do_PATCH=do_DELETE=dispatch

class BoundedHTTPServer(ThreadingHTTPServer):
    """Threading server with a hard cap on concurrently served requests.

    Requests beyond ``max_concurrent`` are answered with a minimal 503 and
    closed immediately instead of queueing an unbounded number of threads.
    """
    daemon_threads = True
    max_concurrent = MAX_CONCURRENT_REQUESTS

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(self.max_concurrent)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self._reject(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            # Thread creation failed: give the slot back before propagating.
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def _reject(self, request):
        body=json.dumps({'error':SERVER_BUSY_MSG},ensure_ascii=False).encode()
        head=(b'HTTP/1.1 503 Service Unavailable\r\n'
              b'Content-Type: application/json; charset=utf-8\r\n'
              b'Content-Length: '+str(len(body)).encode()+b'\r\n'
              b'Cache-Control: no-store\r\n'
              b'X-Content-Type-Options: nosniff\r\n'
              b'Referrer-Policy: no-referrer\r\n'
              b'X-Frame-Options: DENY\r\n'
              b"Content-Security-Policy: default-src 'none'\r\n"
              b'Connection: close\r\n\r\n')
        try: request.sendall(head+body)
        except OSError: pass
        finally: self.shutdown_request(request)


def main():
    os.umask(0o077)
    from app.infrastructure.storage import Storage
    Storage(service.DB)
    threading.Thread(target=service.reconciler_loop,name='miner-reconciler',daemon=True).start()
    BoundedHTTPServer((cfg.API_HOST,cfg.API_PORT),Handler).serve_forever()


if __name__=='__main__':
    main()
