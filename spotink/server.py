# -*- coding: utf-8 -*-
"""HTTP 层：stdlib http.server + 全局写锁 + 每请求一个事务。

多工单同时锁料/撤测时，依据与用量在同一事务内生效（BEGIN IMMEDIATE），
已作出的开机结果重查一致（prints/consumed 只增不改）。
"""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from . import core

DB_LOCK = threading.RLock()


def make_handler(conn):
    routes = [
        ('POST', re.compile(r'^/nets$'),
         lambda b, **g: core.create_net(conn, b)),
        ('GET', re.compile(r'^/nets$'),
         lambda b, **g: core.list_nets(conn)),
        ('GET', re.compile(r'^/nets/(?P<net_id>\d+)$'),
         lambda b, net_id, **g: core.get_net(conn, int(net_id))),
        ('POST', re.compile(r'^/nets/(?P<net_id>\d+)/points$'),
         lambda b, net_id, **g: core.add_points(conn, int(net_id), b)),
        ('POST', re.compile(r'^/nets/(?P<net_id>\d+)/triangles$'),
         lambda b, net_id, **g: core.add_triangles(conn, int(net_id), b)),
        ('POST', re.compile(r'^/nets/(?P<net_id>\d+)/remeasure$'),
         lambda b, net_id, **g: core.remeasure_points(conn, int(net_id), b)),
        ('POST', re.compile(r'^/nets/(?P<net_id>\d+)/retract$'),
         lambda b, net_id, **g: core.retract_points(conn, int(net_id), b)),
        ('POST', re.compile(r'^/supply$'),
         lambda b, **g: core.add_supply(conn, b)),
        ('GET', re.compile(r'^/supply$'),
         lambda b, **g: core.get_supply(conn)),
        ('POST', re.compile(r'^/supply/(?P<bid>\d+)/close$'),
         lambda b, bid, **g: core.close_batch(conn, int(bid))),
        ('POST', re.compile(r'^/supply/(?P<bid>\d+)/retract$'),
         lambda b, bid, **g: core.retract_batch(conn, int(bid))),
        ('POST', re.compile(r'^/workorders$'),
         lambda b, **g: core.create_work_order(conn, b)),
        ('GET', re.compile(r'^/workorders$'),
         lambda b, **g: core.list_work_orders(conn)),
        ('GET', re.compile(r'^/workorders/(?P<wid>\d+)$'),
         lambda b, wid, **g: core.get_work_order(conn, int(wid))),
        ('POST', re.compile(r'^/workorders/(?P<wid>\d+)/sign$'),
         lambda b, wid, **g: core.sign_work_order(conn, int(wid), b)),
        ('POST', re.compile(r'^/workorders/(?P<wid>\d+)/print$'),
         lambda b, wid, **g: core.print_target(conn, int(wid), b)),
    ]

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def _send(self, status, obj):
            data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _handle(self, method):
            path = urlparse(self.path).path
            body = {}
            if method == 'POST':
                ln = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(ln) if ln else b''
                if raw:
                    try:
                        body = json.loads(raw.decode('utf-8'))
                    except Exception:
                        return self._send(400, {'error': '请求体不是合法 JSON'})
            for m, rx, fn in routes:
                if m != method:
                    continue
                mt = rx.match(path)
                if not mt:
                    continue
                with DB_LOCK:
                    try:
                        conn.execute('BEGIN IMMEDIATE')
                        status, obj = fn(body, **mt.groupdict())
                        conn.commit()
                    except core.NotFound as e:
                        conn.rollback()
                        status, obj = 404, {'error': str(e)}
                    except core.Conflict as e:
                        conn.rollback()
                        status, obj = 409, {'error': str(e)}
                    except (ValueError, KeyError, TypeError) as e:
                        conn.rollback()
                        status, obj = 400, {'error': str(e)}
                return self._send(status, obj)
            self._send(404, {'error': '接口不存在: %s %s' % (method, path)})

        def do_GET(self):
            self._handle('GET')

        def do_POST(self):
            self._handle('POST')

    return Handler


def serve(db_path, host, port):
    from .store import connect
    conn = connect(db_path)
    server = ThreadingHTTPServer((host, port), make_handler(conn))
    print('专色周转后端已启动: http://%s:%d  (db=%s)' % (host, port, db_path))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
