#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""启动专色周转 HTTP 后端。

本地配色/工单（印厂角色，默认）:
  python3 run_server.py --db /tmp/f1.db --port 8081 \
      --role factory --node-id f1 --keybook /tmp/keys.json

总部核账:
  python3 run_server.py --db /tmp/hq.db --port 8090 \
      --role hq --node-id hq --keybook /tmp/keys.json

不带委印参数时保持旧用法（仅原配色/工单接口）。
"""
import argparse

from spotink.server import serve

if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default='spotink.db')
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=8077)
    ap.add_argument('--role', choices=['factory', 'hq'], default='factory')
    ap.add_argument('--node-id', default=None,
                    help='本节点身份（须在密钥簿中），如 hq/f1/f2')
    ap.add_argument('--keybook', default=None,
                    help='可信节点共享密钥簿 JSON：{节点: 密钥}')
    args = ap.parse_args()
    serve(args.db, args.host, args.port, args.role,
          args.node_id, args.keybook)
