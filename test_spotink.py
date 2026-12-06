# -*- coding: utf-8 -*-
"""单元测试：单纯形法对拍、插值可行性、签出/开机/撤测/换批全流程。"""
import itertools
import random
import unittest

from spotink import core, solver
from spotink.store import connect


# ---------------------------------------------------------------------------
# 参考实现：顶点枚举暴力解 LP（用于对拍单纯形法）
# ---------------------------------------------------------------------------

def _solve_linear(M, v):
    n = len(M)
    A = [row[:] + [v[i]] for i, row in enumerate(M)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(A[r][col]))
        if abs(A[piv][col]) < 1e-11:
            return None
        A[col], A[piv] = A[piv], A[col]
        d = A[col][col]
        A[col] = [x / d for x in A[col]]
        for r in range(n):
            if r != col and abs(A[r][col]) > 1e-11:
                f = A[r][col]
                A[r] = [a - f * b for a, b in zip(A[r], A[col])]
    return [A[i][n] for i in range(n)]


def brute_lp(c, A, b):
    """max c·x, Ax<=b, x>=0 的暴力解：枚举顶点。返回 (feasible, best_obj)。"""
    n = len(c)
    m = len(A)
    # 约束平面：A 的行（取等）+ x_j = 0
    planes = [(A[i][:], b[i]) for i in range(m)]
    planes += [([1.0 if j == k else 0.0 for j in range(n)], 0.0) for k in range(n)]
    best = None
    feasible = False
    for combo in itertools.combinations(range(len(planes)), n):
        M = [planes[i][0] for i in combo]
        v = [planes[i][1] for i in combo]
        x = _solve_linear(M, v)
        if x is None:
            continue
        if any(x[j] < -1e-7 for j in range(n)):
            continue
        if any(sum(A[i][j] * x[j] for j in range(n)) > b[i] + 1e-7
               for i in range(m)):
            continue
        feasible = True
        obj = sum(c[j] * x[j] for j in range(n))
        if best is None or obj > best:
            best = obj
    return feasible, best


class TestSimplex(unittest.TestCase):
    def test_random_lp_against_brute(self):
        rng = random.Random(20261206)
        for trial in range(300):
            n = rng.choice([2, 2, 3])
            m = rng.randint(2, 8)
            A = [[rng.uniform(-5, 5) for _ in range(n)] for _ in range(m)]
            b = [rng.uniform(-3, 6) for _ in range(m)]
            # 加盒约束保证有界
            for j in range(n):
                row = [0.0] * n
                row[j] = 1.0
                A.append(row)
                b.append(10.0)
            c = [rng.uniform(-4, 4) for _ in range(n)]
            st, x, obj = solver.simplex_max(c, A, b)
            feas, best = brute_lp(c, A, b)
            if not feas:
                self.assertEqual(st, 'infeasible',
                                 'trial %d: 单纯形=%s 暴力=不可行' % (trial, st))
            else:
                self.assertEqual(st, 'optimal',
                                 'trial %d: 单纯形=%s 暴力最优=%s' % (trial, st, best))
                self.assertAlmostEqual(obj, best, places=5,
                                       msg='trial %d 目标值不一致' % trial)
                for j in range(n):
                    self.assertGreaterEqual(x[j], -1e-6)
                for i in range(m):
                    self.assertLessEqual(
                        sum(A[i][j] * x[j] for j in range(n)), b[i] + 1e-6)


def _pt(lo, hi, inks):
    return {'lo': lo, 'hi': hi, 'inks': inks}


class TestRecipeLP(unittest.TestCase):
    def test_margin_and_joint(self):
        # 三个控制点：白/品红/黄，误差盒 ±0.4
        p1 = _pt([94.7, -0.3, 1.7], [95.3, 0.3, 2.3], [1, 0, 0])
        p2 = _pt([69.6, 32.6, 3.6], [70.4, 33.4, 4.4], [0.5, 0.5, 0])
        p3 = _pt([90.6, -3.4, 46.6], [91.4, -2.6, 47.4], [0.5, 0, 0.5])
        # 目标盒过窄（±0.2 < 误差盒）→ 不可行
        m = solver.target_best_margin([77.8] * 3, [78.2] * 3, [p1, p2, p3])
        self.assertIsNotNone(m)
        self.assertLess(m, 0)
        # 目标盒放宽 → 可行且余量为正（该三角内 L=78,b=11 时 a≈21）
        m2 = solver.target_best_margin([76.0, 19.0, 9.0], [80.0, 23.0, 13.0],
                                       [p1, p2, p3])
        self.assertGreater(m2, 0)
        # 联合：两个目标共享油墨可用量
        tgts = [{'qty': 10.0, 'lo': [76.0, 19.0, 9.0], 'hi': [80.0, 23.0, 13.0]},
                {'qty': 10.0, 'lo': [76.0, 19.0, 9.0], 'hi': [80.0, 23.0, 13.0]}]
        st, w, marg = solver.solve_joint(tgts, [[p1, p2, p3]] * 2, [50, 50, 50])
        self.assertEqual(st, 'ok')
        # 白墨只够 5kg（两目标各需 ~0.52*10=5.2kg 白）→ 联合不可行
        st2, _, _ = solver.solve_joint(tgts, [[p1, p2, p3]] * 2, [5.0, 50, 50])
        self.assertEqual(st2, 'infeasible')


# ---------------------------------------------------------------------------
# 全流程测试（内存库，直接调核心层）
# ---------------------------------------------------------------------------

def build_demo(conn):
    """搭建演示控制网：三墨 + 7 控制点 + 6 三角单元。"""
    _, net = core.create_net(conn, {
        'name': '铜版纸-海德堡-三墨网', 'paper': '铜版纸157g',
        'press': '海德堡CD102', 'inks': ['白墨', '品红墨', '黄墨']})
    nid = net['id']
    _, r = core.add_points(conn, nid, {'points': [
        {'weights': [1, 0, 0], 'lab': [95, 0, 2], 'err': 0.2},      # P1 白
        {'weights': [0, 1, 0], 'lab': [48, 62, 6], 'err': 0.4},      # P2 品红
        {'weights': [0, 0, 1], 'lab': [88, -6, 92], 'err': 0.4},     # P3 黄
        {'weights': [0.5, 0.5, 0], 'lab': [70, 33, 4], 'err': 0.4},  # P4
        {'weights': [0.5, 0, 0.5], 'lab': [91, -3, 47], 'err': 0.4},  # P5
        {'weights': [0, 0.5, 0.5], 'lab': [66, 29, 50], 'err': 0.4},  # P6
        {'weights': [1/3, 1/3, 1/3], 'lab': [76, 22, 15], 'err': 0.8},  # P7
    ]})
    p = r['point_ids']
    _, r = core.add_triangles(conn, nid, {'triangles': [
        [p[0], p[3], p[4]],  # T1 白-品红黄间
        [p[3], p[1], p[5]],  # T2 品红区
        [p[4], p[5], p[2]],  # T3 黄区
        [p[3], p[4], p[6]],  # T4 中左
        [p[4], p[5], p[6]],  # T5 中右
        [p[3], p[5], p[6]],  # T6 中下
    ]})
    return nid, p, r['triangle_ids']


class TestFlow(unittest.TestCase):
    def setUp(self):
        self.conn = connect(':memory:')
        self.nid, self.p, self.tris = build_demo(self.conn)
        core.add_supply(self.conn, {'batches': [
            {'ink': '白墨', 'qty': 60}, {'ink': '品红墨', 'qty': 10},
            {'ink': '黄墨', 'qty': 40}]})

    def _mk_wo1(self):
        _, r = core.create_work_order(self.conn, {
            'name': '教材封面', 'net_id': self.nid, 'targets': [
                {'name': '浅粉', 'center': [74, 26, 11], 'tol': 1.2, 'qty': 12},
                {'name': '杏黄', 'center': [86, 0.5, 68], 'tol': 1.2, 'qty': 10},
                {'name': '荧光绿', 'center': [85, -40, 30], 'tol': 1.0, 'qty': 6},
            ]})
        return r['work_order_id'], r['target_ids']

    def test_sign_print_retract_flow(self):
        wo, tids = self._mk_wo1()
        _, r = core.sign_work_order(self.conn, wo, {})
        rep = r['report']
        signed = {s['name']: s for s in rep['signed']}
        failed = {f['name']: f for f in rep['failed']}
        # 浅粉、杏黄签出；荧光绿色域外无解
        self.assertIn('浅粉', signed)
        self.assertIn('杏黄', signed)
        self.assertIn('荧光绿', failed)
        self.assertIn('控制网内无可行配方', failed['荧光绿']['reason'])
        # 浅粉初始应落在 T1（余量最优）
        self.assertEqual(signed['浅粉']['triangle_id'], self.tris[0])
        self.assertGreater(signed['浅粉']['margins']['min'], 0.5)
        # 开机 5kg 浅粉
        _, r = core.print_target(self.conn, wo,
                                 {'target_id': tids[0], 'qty': 5})
        wo1 = r['work_order']
        t0 = wo1['targets'][0]
        self.assertEqual(t0['state'], '部分已印')
        self.assertAlmostEqual(t0['printed_qty'], 5.0)
        self.assertAlmostEqual(t0['prints'][0]['ink_used']['品红墨'],
                               5 * signed['浅粉']['ink_weights']['品红墨'], places=5)
        # 撤测 P6：杏黄(T3)失去证明且无法重证 → 待重签；浅粉(T1)不受影响
        _, r = core.retract_points(self.conn, self.nid,
                                   {'point_ids': [self.p[5]]})
        wo1 = core.get_work_order(self.conn, wo)[1]
        st = {t['name']: t['state'] for t in wo1['targets']}
        self.assertEqual(st['杏黄'], '待重签')
        self.assertEqual(st['浅粉'], '部分已印')
        self.assertAlmostEqual(
            [t for t in wo1['targets'] if t['name'] == '浅粉'][0]['printed_qty'],
            5.0)
        # 撤测 P1：浅粉未印余量失去 T1 证明 → 应由 T4 重新分配继续放行
        _, r = core.retract_points(self.conn, self.nid,
                                   {'point_ids': [self.p[0]]})
        wo1 = core.get_work_order(self.conn, wo)[1]
        t0 = [t for t in wo1['targets'] if t['name'] == '浅粉'][0]
        self.assertEqual(t0['state'], '部分已印')   # 已印 5kg 不被翻案
        self.assertAlmostEqual(t0['printed_qty'], 5.0)
        self.assertEqual(t0['recipe']['triangle_id'], self.tris[3])  # T4
        self.assertGreater(t0['recipe']['margins']['min'], 0)
        # 重测 P6（复活，新值）→ 杏黄自动重签放行
        _, r = core.remeasure_points(self.conn, self.nid, {'points': [
            {'id': self.p[5], 'lab': [66.5, 28.5, 50.5], 'err': 0.45}]})
        wo1 = core.get_work_order(self.conn, wo)[1]
        st = {t['name']: t['state'] for t in wo1['targets']}
        self.assertEqual(st['杏黄'], '已锁未印')
        self.assertEqual(st['荧光绿'], '待重签')   # 真无解，保持
        self.assertAlmostEqual(
            [t for t in wo1['targets'] if t['name'] == '浅粉'][0]['printed_qty'],
            5.0)

    def test_ink_shortage_and_batch_retract(self):
        wo1, tids1 = self._mk_wo1()
        core.sign_work_order(self.conn, wo1, {})
        core.print_target(self.conn, wo1, {'target_id': tids1[0], 'qty': 5})
        # 第二张工单：深品红 22kg，品红墨需求 ~17.8kg > 可用 → 无解原因
        _, r = core.create_work_order(self.conn, {
            'name': '海报', 'net_id': self.nid, 'targets': [
                {'name': '深品红', 'center': [55, 50, 20], 'tol': 1.5, 'qty': 22},
            ]})
        wo2 = r['work_order_id']
        _, r = core.sign_work_order(self.conn, wo2, {})
        rep = r['report']
        self.assertEqual(rep['signed'], [])
        self.assertIn('油墨可用量不足', rep['failed'][0]['reason'])
        need = rep['failed'][0]['detail']['min_need']['品红墨']
        avail = rep['failed'][0]['detail']['available']['品红墨']
        self.assertGreater(need, avail)
        # 补供料批后重签成功
        core.add_supply(self.conn, {'ink': '品红墨', 'qty': 20})
        _, r = core.sign_work_order(self.conn, wo2, {})
        self.assertEqual(len(r['report']['signed']), 1)
        # 局部换批：撤掉第一个品红墨批（10kg，含浅粉已耗部分）
        # 已印 5kg 不得被当作未印再报
        before = core.get_work_order(self.conn, wo1)[1]
        printed_before = [t for t in before['targets']
                          if t['name'] == '浅粉'][0]['printed_qty']
        _, r = core.retract_batch(self.conn, 2)
        after = core.get_work_order(self.conn, wo1)[1]
        t0 = [t for t in after['targets'] if t['name'] == '浅粉'][0]
        self.assertAlmostEqual(t0['printed_qty'], printed_before)
        self.assertIn(t0['state'], ('部分已印', '已锁未印'))  # 锁料转移成功
        # 可用量账目：各墨 locked+consumed(open 批) <= open 批总量
        sup = core.get_supply(self.conn)[1]
        for b in sup['batches']:
            if b['status'] == 'open':
                self.assertGreaterEqual(b['free'], -1e-6)

    def test_no_overallocation_under_concurrent_like_pressure(self):
        # 连续签两张工单，锁料总量不得超过承诺可用量
        wo1, _ = self._mk_wo1()
        core.sign_work_order(self.conn, wo1, {})
        _, r = core.create_work_order(self.conn, {
            'name': '包装', 'net_id': self.nid, 'targets': [
                {'name': '浅黄A', 'center': [89.5, -4.5, 70], 'tol': 1.5, 'qty': 8},
                {'name': '浅黄B', 'center': [89.5, -4.5, 70], 'tol': 1.5, 'qty': 6},
            ]})
        wo2 = r['work_order_id']
        core.sign_work_order(self.conn, wo2, {})
        sup = core.get_supply(self.conn)[1]
        for b in sup['batches']:
            self.assertGreaterEqual(b['free'], -1e-6)


if __name__ == '__main__':
    unittest.main()
