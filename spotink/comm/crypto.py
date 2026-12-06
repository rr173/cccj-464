# -*- coding: utf-8 -*-
"""可信节点凭据：共享密钥簿 + HMAC-SHA256 签名。

凭据是自描述的信封，转交接凭据内嵌完整来源链（basis），因此：
- 收方在总部、原转出方都离线时也能凭密钥簿核验来源后接收；
- 凭据只允许被指定收方接收一次（见 factory.redeem_transfer 的
  cred_id 唯一约束与状态机）。

密钥簿格式（普通 JSON 文件）：{"hq": "密钥", "f1": "密钥", ...}。
只模拟可信节点，不做公钥体系。
"""
import hashlib
import hmac
import json


class CredError(Exception):
    """凭据签名/来源链核验失败。"""


def canonical(payload):
    """规范化 JSON：键排序、无空白、分隔符固定，保证签名/哈希可复算。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'))


def digest(payload):
    return hashlib.sha256(canonical(payload).encode('utf-8')).hexdigest()


def _sign(payload_b64, node_id, secret):
    mac = hmac.new(secret.encode('utf-8'),
                   (node_id + '|' + payload_b64).encode('utf-8'),
                   hashlib.sha256)
    return mac.hexdigest()


class KeyBook:
    """节点自身身份 + 各可信节点密钥。"""

    def __init__(self, keys, self_id):
        if self_id not in keys:
            raise ValueError('密钥簿中没有本节点身份: %s' % self_id)
        self.keys = dict(keys)
        self.self_id = self_id

    @classmethod
    def load(cls, path, self_id):
        with open(path, 'r', encoding='utf-8') as f:
            keys = json.load(f)
        if not isinstance(keys, dict) or not keys:
            raise ValueError('密钥簿须为 {节点: 密钥} 的非空 JSON 对象')
        return cls(keys, self_id)


def seal(book, payload):
    """由本节点签发凭据信封。payload 须为可 JSON 化的字典。"""
    body = canonical(payload).encode('utf-8')
    import base64
    payload_b64 = base64.urlsafe_b64encode(body).decode('ascii')
    return {
        'version': 1,
        'from': book.self_id,
        'payload_b64': payload_b64,
        'alg': 'HS256',
        'sig': _sign(payload_b64, book.self_id, book.keys[book.self_id]),
    }


def _envelope_payload(env):
    import base64
    if not isinstance(env, dict) or env.get('alg') != 'HS256':
        raise CredError('凭据格式不被支持')
    try:
        raw = base64.urlsafe_b64decode(env['payload_b64'].encode('ascii'))
        payload = json.loads(raw.decode('utf-8'))
    except Exception as e:
        raise CredError('凭据载荷无法解析: %s' % e)
    return payload


def verify(book, env, expected_recipient=None):
    """核验信封签名（可顺带限定收方），返回载荷字典。失败抛 CredError。"""
    payload = _envelope_payload(env)
    frm = env.get('from')
    secret = book.keys.get(frm)
    if secret is None:
        raise CredError('未知节点，无法核验: %s' % frm)
    expect_sig = _sign(env['payload_b64'], frm, secret)
    if not hmac.compare_digest(expect_sig, env.get('sig', '')):
        raise CredError('凭据签名核验失败: %s' % frm)
    if expected_recipient is not None and payload.get('to_node') != expected_recipient:
        raise CredError('凭据收方不是本节点（应为 %s，实际 %s）'
                        % (expected_recipient, payload.get('to_node')))
    return payload


def payload_of(env):
    """不验签读取载荷（仅用于展示/排障，业务核验必须走 verify）。"""
    return _envelope_payload(env)
