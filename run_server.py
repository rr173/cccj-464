#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""启动专色周转 HTTP 后端。

用法: python3 run_server.py [--db spotink.db] [--host 127.0.0.1] [--port 8077]
"""
import argparse

from spotink.server import serve

if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default='spotink.db')
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=8077)
    args = ap.parse_args()
    serve(args.db, args.host, args.port)
