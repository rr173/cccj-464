# -*- coding: utf-8 -*-
"""专色配方求解器。

包含两部分：
1. simplex_max —— 两阶段单纯形法（Bland 规则，保证终止），
   求解 max c·x, s.t. A x <= b, x >= 0。
2. 控制网配方搜索 —— 在三角单元内按配方比例（重心权重）对控制点
   色值误差盒做区间插值，要求整个插值误差盒落入目标允许盒；
   多目标联合求解时把各专色的油墨用量（用量 × 配方墨量比例）纳入
   印厂承诺的可用量约束，并最大化最小色值余量。
"""
from itertools import product

EPS = 1e-9
MARGIN_SHIFT = 100.0  # 诊断用：把最小余量 m 平移成非负变量 m' = m + SHIFT


# ---------------------------------------------------------------------------
# 两阶段单纯形法
# ---------------------------------------------------------------------------

def simplex_max(c, A, b):
    """求解 max c·x, s.t. A x <= b, x >= 0。

    返回 (status, x, obj)，status ∈ {'optimal', 'infeasible', 'unbounded'}。
    表式采用目标行 [-ū | v] 约定：目标行存负既约收益，右端存当前目标值。
    """
    m = len(A)
    n = len(c)
    if m == 0:
        if any(ci > 1e-10 for ci in c):
            return ('unbounded', None, None)
        return ('optimal', [0.0] * n, 0.0)

    need_phase1 = any(bi < -EPS for bi in b)
    n_art = 1 if need_phase1 else 0
    W = n + m + n_art          # 变量总列数（x + 松弛 + 人工变量）
    art = n + m                # 人工变量列号
    T = [[0.0] * (W + 1) for _ in range(m + 1)]
    for i in range(m):
        Ai = A[i]
        for j in range(n):
            T[i][j] = Ai[j]
        T[i][n + i] = 1.0
        if n_art:
            T[i][art] = -1.0
        T[i][W] = b[i]
    basis = [n + i for i in range(m)]

    def pivot(r, j):
        pr = T[r]
        inv = 1.0 / pr[j]
        T[r] = [v * inv for v in pr]
        Tr = T[r]
        for k in range(m + 1):
            if k != r:
                fk = T[k][j]
                if fk != 0.0:
                    Tk = T[k]
                    T[k] = [a - fk * bb for a, bb in zip(Tk, Tr)]
        basis[r] = j

    def run():
        # Bland 规则：入基取目标行中系数 < -eps 的最小列号；
        # 出基取最小比值，平局取基变量序号最小者。可证明不循环。
        while True:
            obj = T[m]
            entering = -1
            for j in range(W):
                if obj[j] < -1e-10:
                    entering = j
                    break
            if entering < 0:
                return 'optimal'
            leave = -1
            best = None
            for i in range(m):
                aij = T[i][entering]
                if aij > 1e-10:
                    ratio = T[i][W] / aij
                    if (best is None or ratio < best - 1e-10 or
                            (abs(ratio - best) <= 1e-10 and basis[i] < basis[leave])):
                        best = ratio
                        leave = i
            if leave < 0:
                return 'unbounded'
            pivot(leave, entering)

    if n_art:
        # 阶段一：max -x_art。目标行存 -c1 = +1（仅人工变量列）。
        T[m][art] = 1.0
        r = min(range(m), key=lambda i: b[i])   # 最负右端行
        pivot(r, art)
        run()
        if T[m][W] < -1e-7:
            return ('infeasible', None, None)
        if art in basis:
            # 人工变量以 0 值留基：把它换出；换不出说明该行冗余，删行。
            r = basis.index(art)
            inbasis = set(basis)
            col = -1
            for j in range(W):
                if j != art and j not in inbasis and abs(T[r][j]) > 1e-10:
                    col = j
                    break
            if col >= 0:
                pivot(r, col)
            else:
                del T[r]
                basis.pop(r)
                m -= 1
        # 删除人工变量列，重建阶段二目标行 [-c | 0]
        for row in T:
            del row[art]
        W -= 1
        T[m] = [0.0] * (W + 1)
        for j in range(n):
            T[m][j] = -c[j]
        for i, bv in enumerate(basis):
            if bv < n and T[m][bv] != 0.0:
                fk = T[m][bv]
                Ti = T[i]
                T[m] = [a - fk * bb for a, bb in zip(T[m], Ti)]
    else:
        for j in range(n):
            T[m][j] = -c[j]

    st = run()
    if st != 'optimal':
        return (st, None, None)
    x = [0.0] * n
    for i, bv in enumerate(basis):
        if bv < n:
            x[bv] = T[i][W]
    return ('optimal', x, T[m][W])


# ---------------------------------------------------------------------------
# 控制网配方 LP 构造
# ---------------------------------------------------------------------------

def _color_rows(pts, t_lo, t_hi, with_margin, ai, bi, mi, ncols):
    """一个目标在一个三角单元内的色值约束行。

    pts: 三个控制点，各含 'lo'/'hi'（每通道误差盒绝对下/上界）。
    变量 a,b 为前两个顶点的重心权重，第三顶点权重 = 1-a-b。
    插值误差盒 = Σ λᵢ·[loᵢ, hiᵢ]（λᵢ ≥ 0, Σλᵢ = 1，区间数运算）。
    要求整个插值盒落入目标盒 [t_lo, t_hi]；
    with_margin 时附加余量变量 m（m ≤ 各通道两侧余量）。
    """
    rows = []
    for ch in range(3):
        l1, l2, l3 = pts[0]['lo'][ch], pts[1]['lo'][ch], pts[2]['lo'][ch]
        h1, h2, h3 = pts[0]['hi'][ch], pts[1]['hi'][ch], pts[2]['hi'][ch]
        # 下盒界插值 >= t_lo:  -(l1-l3)a - (l2-l3)b (+m) <= l3 - t_lo
        row = [0.0] * ncols
        row[ai] = -(l1 - l3)
        row[bi] = -(l2 - l3)
        if with_margin:
            row[mi] = 1.0
        rows.append((row, l3 - t_lo[ch]))
        # 上盒界插值 <= t_hi:  (h1-h3)a + (h2-h3)b (+m) <= t_hi - h3
        row = [0.0] * ncols
        row[ai] = (h1 - h3)
        row[bi] = (h2 - h3)
        if with_margin:
            row[mi] = 1.0
        rows.append((row, t_hi[ch] - h3))
    # 重心权重合法性：a >= 0, b >= 0, a+b <= 1
    row = [0.0] * ncols
    row[ai] = -1.0
    rows.append((row, 0.0))
    row = [0.0] * ncols
    row[bi] = -1.0
    rows.append((row, 0.0))
    row = [0.0] * ncols
    row[ai] = 1.0
    row[bi] = 1.0
    rows.append((row, 1.0))
    return rows


def target_best_margin(t_lo, t_hi, pts):
    """单目标在单个三角单元内的最佳余量（可为负，表示最接近时仍越界多少）。

    返回 None 表示严重不可行（余量 < -MARGIN_SHIFT）。
    """
    A, b = [], []
    for row, rhs in _color_rows(pts, t_lo, t_hi, True, 0, 1, 2, 3):
        if row[2]:
            rhs += MARGIN_SHIFT      # m = m' - SHIFT
        A.append(row)
        b.append(rhs)
    st, x, obj = simplex_max([0.0, 0.0, 1.0], A, b)
    if st != 'optimal':
        return None
    return obj - MARGIN_SHIFT


def solve_joint(tgts, tri_pts, avail):
    """多目标联合 LP：每个目标固定一个三角单元，求可行且最小余量最大的权重。

    tgts: [{'qty': 剩余用量, 'lo': [...], 'hi': [...]}]
    tri_pts: 与 tgts 对齐，每项为该目标所选三角的三个控制点
             （控制点含 'lo'/'hi' 与 'inks'——该点的三墨配比）。
    avail: 三种油墨当前可用量 [A1, A2, A3]。
    返回 ('ok', weights, margin) 或 ('infeasible', None, None)。
    weights 为每目标的三个重心权重 (λ1, λ2, λ3)。
    """
    T = len(tgts)
    ncols = 2 * T + 1
    mi = 2 * T
    A, b = [], []
    for i, (tg, pts) in enumerate(zip(tgts, tri_pts)):
        for row, rhs in _color_rows(pts, tg['lo'], tg['hi'], True,
                                    2 * i, 2 * i + 1, mi, ncols):
            A.append(row)
            b.append(rhs)
    # 油墨约束：Σ_t qty_t · (Σⱼ λⱼ · uⱼₖ) <= Aₖ，uⱼₖ 为控制点 j 的第 k 墨配比
    for k in range(3):
        row = [0.0] * ncols
        rhs = avail[k]
        for i, (tg, pts) in enumerate(zip(tgts, tri_pts)):
            u = [p['inks'] for p in pts]
            row[2 * i] = tg['qty'] * (u[0][k] - u[2][k])
            row[2 * i + 1] = tg['qty'] * (u[1][k] - u[2][k])
            rhs -= tg['qty'] * u[2][k]
        A.append(row)
        b.append(rhs)
    c = [0.0] * ncols
    c[mi] = 1.0
    st, x, obj = simplex_max(c, A, b)
    if st != 'optimal':
        return ('infeasible', None, None)
    weights = [(x[2 * i], x[2 * i + 1], 1.0 - x[2 * i] - x[2 * i + 1])
               for i in range(T)]
    return ('ok', weights, obj)


def search_joint(tgts, feas_tris, avail, max_combos=4000):
    """在“每目标可选三角列表”的笛卡尔积中搜索最佳联合解。

    feas_tris: 与 tgts 对齐，每项为 [(tri_key, pts), ...]（已按单目标余量降序）。
    返回 ('ok', best) / ('infeasible', None)；
    best = {'margin', 'weights', 'tri_keys'}。
    """
    best = None
    count = 0
    for combo in product(*feas_tris):
        count += 1
        if count > max_combos:
            break
        pts = [c[1] for c in combo]
        st, w, marg = solve_joint(tgts, pts, avail)
        if st == 'ok' and (best is None or marg > best['margin'] + 1e-9):
            best = {'margin': marg, 'weights': w,
                    'tri_keys': [c[0] for c in combo]}
    return ('ok', best) if best else ('infeasible', None)


def min_ink_needs(tgts, feas_tris):
    """诊断：各油墨的最低需求量（每目标在其可行三角中独立取最小后求和）。

    若最低需求仍超过可用量，则联合签出必然不可行 —— 用作无解原因。
    """
    needs = [0.0, 0.0, 0.0]
    for tg, fts in zip(tgts, feas_tris):
        per = [None, None, None]
        for _key, pts in fts:
            A, b = [], []
            for row, rhs in _color_rows(pts, tg['lo'], tg['hi'], False, 0, 1, 2, 3):
                A.append(row[:2])
                b.append(rhs)
            u = [p['inks'] for p in pts]
            for k in range(3):
                # 最小化 qty·(u3k + a(u1k-u3k) + b(u2k-u3k))
                c = [-(u[0][k] - u[2][k]), -(u[1][k] - u[2][k])]
                st, x, obj = simplex_max(c, A, b)
                if st != 'optimal':
                    continue
                val = tg['qty'] * (u[2][k] - obj)
                if per[k] is None or val < per[k]:
                    per[k] = val
        for k in range(3):
            if per[k] is not None:
                needs[k] += per[k]
    return needs
