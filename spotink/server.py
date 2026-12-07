# -*- coding: utf-8 -*-
"""HTTP 层：stdlib http.server + 全局写锁 + 每请求一个事务。

多工单同时锁料/撤测时，依据与用量在同一事务内生效（BEGIN IMMEDIATE），
已作出的开机结果重查一致（prints/consumed 只增不改）。

角色：
- role=factory（默认，兼容旧用法）：原配色/工单接口 + 印厂委印接口；
- role=hq：总部核账接口（不含本地配色/工单接口）。
两类节点各自连接自己的 SQLite 库，节点间只交换签名凭据。
"""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import core, fg, shift
from .comm import factory as comm_factory
from .comm import hq as comm_hq
from .comm.crypto import CredError, KeyBook

DB_LOCK = threading.RLock()


def _legacy_routes(conn):
    return [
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


def _factory_comm_routes(conn):
    return [
        ('POST', re.compile(r'^/comm/allocations/import$'),
         lambda b, **g: comm_factory.import_allocation(conn, b)),
        ('POST', re.compile(r'^/comm/bindings$'),
         lambda b, **g: comm_factory.bind_target(conn, b)),
        ('POST', re.compile(r'^/comm/transfers/redeem$'),
         lambda b, **g: comm_factory.redeem_transfer(conn, b)),
        ('POST', re.compile(r'^/comm/handoffs$'),
         lambda b, **g: comm_factory.issue_handoff(conn, b)),
        ('GET', re.compile(r'^/comm/shares$'),
         lambda b, **g: comm_factory.get_shares(conn)),
        ('GET', re.compile(r'^/comm/handoffs$'),
         lambda b, **g: comm_factory.get_handoffs(conn)),
        ('GET', re.compile(r'^/comm/outbox$'),
         lambda b, **g: comm_factory.get_outbox(conn)),
    ]


def _query_ints(query, *names):
    """从查询串取一个或多个整数（支持 a=1,2 与 a=1&a=2 两种写法）。"""
    vals = []
    for name in names:
        for raw in query.get(name, []):
            vals.extend(x for x in raw.split(',') if x.strip())
    out = []
    for v in vals:
        try:
            out.append(int(v))
        except ValueError:
            raise ValueError('问题记录号须为整数: %r' % (v,))
    return out


def _fg_routes(conn):
    return [
        ('POST', re.compile(r'^/fg/intakes$'),
         lambda b, **g: fg.register_intake(conn, b)),
        ('GET', re.compile(r'^/fg/intakes$'),
         lambda b, **g: fg.list_intakes(conn)),
        ('POST', re.compile(r'^/fg/repacks$'),
         lambda b, **g: fg.repack(conn, b)),
        ('GET', re.compile(r'^/fg/repacks$'),
         lambda b, **g: fg.list_repacks(conn)),
        ('GET', re.compile(r'^/fg/packages$'),
         lambda b, **g: fg.list_packages(conn)),
        ('GET', re.compile(r'^/fg/inventory$'),
         lambda b, **g: fg.get_inventory(conn)),
        ('GET', re.compile(r'^/fg/packages/(?P<pid>\d+)$'),
         lambda b, pid, **g: fg.get_package(conn, int(pid))),
        ('POST', re.compile(r'^/fg/shipments$'),
         lambda b, **g: fg.create_shipment(conn, b)),
        ('GET', re.compile(r'^/fg/shipments$'),
         lambda b, **g: fg.list_shipments(conn)),
        ('GET', re.compile(r'^/fg/shipments/(?P<sid>\d+)$'),
         lambda b, sid, **g: fg.get_shipment(conn, int(sid))),
        ('POST', re.compile(r'^/fg/shipments/(?P<sid>\d+)/confirm$'),
         lambda b, sid, **g: fg.confirm_shipment(conn, int(sid), b)),
        ('POST', re.compile(r'^/fg/problems$'),
         lambda b, **g: fg.add_problem(conn, b)),
        ('GET', re.compile(r'^/fg/problems$'),
         lambda b, **g: fg.list_problems(conn)),
        ('GET', re.compile(r'^/fg/recall$'),
         lambda b, query, **g: fg.recall(
             conn, _query_ints(query, 'problem_ids', 'problem_id'))),
    ]


def _shift_routes(conn):
    return [
        ('POST', re.compile(r'^/shift$'),
         lambda b, **g: shift.open_shift(conn, b)),
        ('GET', re.compile(r'^/shift$'),
         lambda b, **g: shift.get_shift(conn)),
        ('GET', re.compile(r'^/shift/schedule$'),
         lambda b, **g: shift.get_shift(conn)),
        ('GET', re.compile(r'^/shift/plan$'),
         lambda b, **g: shift.get_shift(conn)),
        ('POST', re.compile(r'^/shift/clock$'),
         lambda b, **g: shift.advance_clock(conn, b)),
        ('POST', re.compile(r'^/shift/batches$'),
         lambda b, **g: shift.register_batch(conn, b)),
        ('POST', re.compile(r'^/shift/batches/(?P<bid>\d+)/cancel$'),
         lambda b, bid, **g: shift.cancel_batch(conn, int(bid), b)),
        ('POST', re.compile(r'^/shift/downtimes$'),
         lambda b, **g: shift.add_downtime(conn, b)),
        ('POST', re.compile(r'^/shift/washes$'),
         lambda b, **g: shift.add_wash_times(conn, b)),
        ('POST', re.compile(r'^/shift/report$'),
         lambda b, **g: shift.report_work(conn, b)),
        ('GET', re.compile(r'^/shift/reports$'),
         lambda b, **g: shift.list_reports(conn)),
        ('POST', re.compile(r'^/shift/compare$'),
         lambda b, **g: shift.compare_arrangements(conn, b)),
    ]


def _hq_routes(conn):
    return [
        ('POST', re.compile(r'^/hq/orders$'),
         lambda b, **g: comm_hq.create_order(conn, b)),
        ('GET', re.compile(r'^/hq/orders$'),
         lambda b, **g: comm_hq.list_orders(conn)),
        ('GET', re.compile(r'^/hq/orders/(?P<oid>\d+)$'),
         lambda b, oid, **g: comm_hq.get_order(conn, int(oid))),
        ('POST', re.compile(r'^/hq/allocations$'),
         lambda b, **g: comm_hq.allocate(conn, b)),
        ('POST', re.compile(r'^/hq/intake$'),
         lambda b, **g: comm_hq.ingest(conn, b)),
        ('POST', re.compile(r'^/hq/reprocess$'),
         lambda b, **g: comm_hq.reprocess(conn)),
        ('GET', re.compile(r'^/hq/pending$'),
         lambda b, **g: comm_hq.list_pending(conn)),
        ('GET', re.compile(r'^/hq/events$'),
         lambda b, **g: comm_hq.list_events(conn)),
    ]


def make_handler(conn, role='factory'):
    if role == 'hq':
        routes = _hq_routes(conn)
    elif role == 'factory':
        routes = _legacy_routes(conn) + _factory_comm_routes(conn) \
            + _fg_routes(conn) + _shift_routes(conn)
    else:
        raise ValueError('role 须为 factory 或 hq')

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
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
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
                        status, obj = fn(body, query=query, **mt.groupdict())
                        conn.commit()
                    except core.NotFound as e:
                        conn.rollback()
                        status, obj = 404, {'error': str(e)}
                    except CredError as e:
                        conn.rollback()
                        status, obj = 422, {'error': '凭据核验失败: %s' % e}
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


def serve(db_path, host, port, role='factory', node_id=None, keybook_path=None):
    from .store import connect
    conn = connect(db_path)
    if node_id and keybook_path:
        book = KeyBook.load(keybook_path, node_id)
        if role == 'hq':
            comm_hq.init_node(conn, book)
        else:
            comm_factory.init_node(conn, book)
    elif role in ('hq',) or node_id or keybook_path:
        raise ValueError('委印节点必须同时提供 --node-id 与 --keybook')
    server = ThreadingHTTPServer(
        (host, port), make_handler(conn, role))
    tag = '总部核账' if role == 'hq' else '印厂'
    print('专色周转后端[%s]已启动: http://%s:%d  (db=%s, node=%s)'
          % (tag, host, port, db_path, node_id or 'legacy'))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
