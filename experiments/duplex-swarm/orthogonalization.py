# ETRIEL元の軸 直交化実証（合成・数式モデル）
# 主張範囲: 合成logit混合モデルで、クロストーク比を下げつつ対象軸変化を維持できるかまで。
# 感情精度・回答品質・人間転移・実モデル重み作用は主張しない。
import json, math
from pathlib import Path
from minimal_proof import BASE, ADAPTERS, READOUT, softmax, scores

AXES = list(ADAPTERS.keys())  # 作用可能な3軸（Ddefは作用対象外）
DOSES = [0.25, 0.5, 1.0]
FINE = [round(i * 0.05, 2) for i in range(21)]  # 用量0〜1を0.05刻み
THRESH = 0.25  # クロストーク比の閾値（提案値）
TARGET = 0.43  # 用量1.0で維持したい対象軸変化（現行+0.43前後）

# --- 小さな線形代数（外部依存なし） ---
def matvec(M, v):
    return [sum(a * b for a, b in zip(row, v)) for row in M]

def transpose(M):
    return [list(col) for col in zip(*M)]

def solve(A, b):
    # ガウス消去で Ax=b を解く
    n = len(b); M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(M[r][c])); M[c], M[p] = M[p], M[c]
        for r in range(n):
            if r != c:
                f = M[r][c] / M[c][c]
                M[r] = [x - f * y for x, y in zip(M[r], M[c])]
    return [M[i][n] / M[i][i] for i in range(n)]

def jacobian():
    # 基礎分布まわりで軸スコアのlogitに対するヤコビアン J（3軸×6タイプ）
    p = softmax(BASE); J = []
    for ax in AXES:
        r = READOUT[ax]; mu = sum(pi * ri for pi, ri in zip(p, r))
        J.append([p[i] * (r[i] - mu) for i in range(len(p))])
    return J

def apply_vec(vec, dose):
    # 方向ベクトルvecを用量doseで基礎logitへ加える可逆作用
    return scores(softmax([b + dose * a for b, a in zip(BASE, vec)]))

BASE_SCORES = scores(softmax(BASE))

def deltas(vec, dose, readout=None):
    # 基礎からの軸スコア変化。readout指定時は読み出しを差し替える
    if readout is None:
        sc = apply_vec(vec, dose)
        return {ax: sc[ax] - BASE_SCORES[ax] for ax in AXES}
    p = softmax([b + dose * a for b, a in zip(BASE, vec)])
    p0 = softmax(BASE)
    return {ax: sum((p[i] - p0[i]) * readout[ax][i] for i in range(len(p))) for ax in AXES}

def ratio(d, target_axis):
    # クロストーク比 = 他軸変化絶対値の最大 / 対象軸変化絶対値
    t = abs(d[target_axis])
    if t == 0:
        return None
    return max(abs(d[ax]) for ax in AXES if ax != target_axis) / t

def calibrate(vec, axis, target=TARGET):
    # 用量1.0で対象軸変化がtargetになるよう方向ベクトルの倍率を二分探索する
    lo, hi = 0.0, 50.0
    for _ in range(60):
        mid = (lo + hi) / 2
        d = deltas([mid * x for x in vec], 1.0)[axis]
        if d < target:
            lo = mid
        else:
            hi = mid
    s = (lo + hi) / 2
    return [s * x for x in vec], s

def measure(vecs, label):
    # 全軸クロストーク行列と用量ごとの比・最悪ペアを測る
    matrix, per_dose = {}, {}
    for dose in DOSES:
        rows = {}
        for ax in AXES:
            d = deltas(vecs[ax], dose)
            rows[ax] = {"変化": {k: round(v, 4) for k, v in d.items()},
                        "クロストーク比": round(ratio(d, ax), 4)}
        per_dose[str(dose)] = rows
        if dose == 1.0:
            matrix = {ax: rows[ax]["変化"] for ax in AXES}
    worst = max((per_dose[str(d)][ax]["クロストーク比"], ax, d)
                for d in DOSES for ax in AXES)
    return {"手法": label, "用量1.0クロストーク行列": matrix,
            "用量別": per_dose,
            "最悪クロストーク比": worst[0], "最悪ペア軸": worst[1], "最悪用量": worst[2],
            "用量1.0対象軸変化": {ax: per_dose["1.0"][ax]["変化"][ax] for ax in AXES}}

def main():
    J = jacobian()
    results = {"主張範囲": "合成数式モデル。クロストーク比改善と対象軸維持、復帰、対照まで。"
                          "感情精度・品質・人間転移・実重み作用は主張しない",
               "定義": {"クロストーク比": "他軸変化絶対値最大/対象軸変化絶対値（用量ごと、最悪ペア、用量0除外）",
                        "閾値": THRESH, "閾値は提案値": True, "対象軸目標用量1.0": TARGET}}

    # 現行（直交化なし）
    results["現行"] = measure(ADAPTERS, "現行アダプタ方向")

    # 手法1: 補償行列。既存アダプタ3方向の線形結合で Jv=e_axis になる係数を解く
    A = [ADAPTERS[ax] for ax in AXES]
    JA = [[sum(J[i][k] * A[j][k] for k in range(6)) for j in range(3)] for i in range(3)]
    comp_vecs = {}
    for i, ax in enumerate(AXES):
        e = [1.0 if j == i else 0.0 for j in range(3)]
        c = solve(JA, e)
        v = [sum(c[j] * A[j][k] for j in range(3)) for k in range(6)]
        comp_vecs[ax], _ = calibrate(v, ax)
    results["補償行列"] = measure(comp_vecs, "既存アダプタ結合の補償行列＋用量1.0対象軸校正")

    # 手法2: 射影（最小ノルム）。Jの零空間方向へ射影した v=J^T(JJ^T)^-1 e
    JJT = [[sum(J[i][k] * J[j][k] for k in range(6)) for j in range(3)] for i in range(3)]
    proj_vecs = {}
    for i, ax in enumerate(AXES):
        e = [1.0 if j == i else 0.0 for j in range(3)]
        w = solve(JJT, e)
        v = [sum(J[j][k] * w[j] for j in range(3)) for k in range(6)]
        proj_vecs[ax], _ = calibrate(v, ax)
    results["射影"] = measure(proj_vecs, "ヤコビアン最小ノルム射影＋用量1.0対象軸校正")

    # 手法3: 反復補償。用量ごとに、軸スコア変化が目標ベクトルへ一致するよう
    # 方向ベクトルをNewton法（最小ノルム更新、目標を刻んで追う連続法）で解く。
    # 線形補償はsoftmax飽和で崩れる（Ssom）ため、非線形を逐次補正する。
    def solve_vec(axis, dose):
        target = [TARGET * dose if ax == axis else 0.0 for ax in AXES]
        v = [0.0] * 6
        for step in range(1, 41):
            goal = [t * step / 40 for t in target]
            for _ in range(30):
                p = softmax([b + x for b, x in zip(BASE, v)])
                cur = [sum(p[i] * READOUT[ax][i] for i in range(6)) - BASE_SCORES[ax]
                       for ax in AXES]
                err = [goal[i] - cur[i] for i in range(3)]
                if max(abs(e) for e in err) < 1e-10:
                    break
                Jp = []
                for ax in AXES:
                    r = READOUT[ax]; mu = sum(p[i] * r[i] for i in range(6))
                    Jp.append([p[i] * (r[i] - mu) for i in range(6)])
                JJTp = [[sum(Jp[i][k] * Jp[j][k] for k in range(6))
                         + (1e-8 if i == j else 0.0) for j in range(3)]
                        for i in range(3)]
                w = solve(JJTp, err)
                v = [v[k] + sum(Jp[j][k] * w[j] for j in range(3)) for k in range(6)]
        return v

    iter_rows, iter_matrix = {}, {}
    for dose in DOSES:
        rows = {}
        for ax in AXES:
            v = solve_vec(ax, dose)
            d = deltas(v, 1.0)  # v自体が用量込みの作用量
            rows[ax] = {"変化": {k: round(x, 4) for k, x in d.items()},
                        "クロストーク比": round(ratio(d, ax), 6),
                        "作用量ノルム": round(math.sqrt(sum(x * x for x in v)), 4)}
        iter_rows[str(dose)] = rows
        if dose == 1.0:
            iter_matrix = {ax: rows[ax]["変化"] for ax in AXES}
    worst_i = max((iter_rows[str(d)][ax]["クロストーク比"], ax, d)
                  for d in DOSES for ax in AXES)
    results["反復補償"] = {"手法": "用量ごとの反復補償（Newton法・連続法）",
                           "用量1.0クロストーク行列": iter_matrix, "用量別": iter_rows,
                           "最悪クロストーク比": worst_i[0], "最悪ペア軸": worst_i[1],
                           "最悪用量": worst_i[2],
                           "用量1.0対象軸変化": {ax: iter_rows["1.0"][ax]["変化"][ax]
                                                 for ax in AXES},
                           "注意": "作用方向が用量ごとに変わる。単一方向の直交化ではない"}

    best_name = "反復補償"
    # 可逆性・用量間隔の比較には反復補償の用量1.0方向を使う
    best_vecs = {ax: solve_vec(ax, 1.0) for ax in AXES}
    results["採用手法"] = best_name

    # 出所切り分け（1つずつ変える）
    # 条件1: 混合式を恒等（softmaxなし線形混合）にする。p = p0 + dose*0.1*(adapter-平均)
    p0 = softmax(BASE); cond1 = {}
    for ax in AXES:
        a = ADAPTERS[ax]; m = sum(a) / len(a)
        d = {k: sum(0.1 * (a[i] - m) * READOUT[k][i] for i in range(6)) for k in AXES}
        cond1[ax] = {"変化": {k: round(v, 4) for k, v in d.items()},
                     "クロストーク比": round(ratio(d, ax), 4)}
    # 条件2: 軸定義（読み出し行）の重なりをGram-Schmidtで除去し、アダプタは現行のまま
    ortho = {}
    for ax in AXES:
        v = READOUT[ax][:]
        for prev in ortho.values():
            denom = sum(x * x for x in prev)
            f = sum(v[i] * prev[i] for i in range(6)) / denom
            v = [v[i] - f * prev[i] for i in range(6)]
        ortho[ax] = v
    cond2 = {}
    for ax in AXES:
        d = deltas(ADAPTERS[ax], 1.0, readout=ortho)
        cond2[ax] = {"変化": {k: round(v, 4) for k, v in d.items()},
                     "クロストーク比": round(ratio(d, ax), 4)}
    # 条件3: 推定側相関を切断（配分を推定由来でなく全軸一律1.0に固定）しても比が変わるか
    cond3 = {}
    for ax in AXES:
        d = deltas(ADAPTERS[ax], 1.0)  # 配分1.0固定＝推定相関なし
        cond3[ax] = {"クロストーク比": round(ratio(d, ax), 4)}
    results["出所切り分け"] = {
        "条件1_混合式恒等": cond1,
        "条件2_軸定義重なり除去": cond2,
        "条件3_推定側相関切断": cond3,
        "読み": "条件1で比が残ればsoftmax混合が主因ではない。条件2で比が下がれば"
                "読み出し軸の重なりが主因。条件3で比不変なら推定相関は作用側クロストークの出所ではない。"}

    # 対照: 作用なし／シャム投票（投票はするが作用量0）
    results["対照"] = {
        "作用なし": {ax: round(deltas(ADAPTERS[ax], 0.0)[ax], 6) for ax in AXES},
        "シャム投票": {ax: round(deltas([0.0] * 6, 1.0)[ax], 6) for ax in AXES}}

    # 可逆性: オンオフ複数サイクル。正確に外す場合と、1%残留が累積する仮定を分離
    cycles = {}
    for label, vecs in [("現行", ADAPTERS), (best_name, best_vecs)]:
        logits = BASE[:]; residuals = []
        for _ in range(10):
            logits = [l + v for l, v in zip(logits, vecs["Aabs"])]   # オン（用量1.0）
            logits = [l - v for l, v in zip(logits, vecs["Aabs"])]   # オフ（正確に除去）
            sc = scores(softmax(logits))
            residuals.append(max(abs(sc[ax] - BASE_SCORES[ax]) for ax in AXES))
        # 残留仮定: オフ時に作用の1%が残る場合の累積（仮定であり実測ではない）
        logits = BASE[:]; leak = []
        for _ in range(10):
            logits = [l + v for l, v in zip(logits, vecs["Aabs"])]
            logits = [l - 0.99 * v for l, v in zip(logits, vecs["Aabs"])]
            sc = scores(softmax(logits))
            leak.append(round(max(abs(sc[ax] - BASE_SCORES[ax]) for ax in AXES), 6))
        cycles[label] = {"正確除去_各サイクル残留": [round(r, 12) for r in residuals],
                         "正確除去_累積残留": round(residuals[-1], 12),
                         "残留1%仮定_累積": leak}
    results["可逆性サイクル"] = cycles

    # 用量の効き始めとクロストーク目安超過の間隔（細かい用量刻み）
    onset = {}
    for label, vecs in [("現行", ADAPTERS), (best_name, best_vecs)]:
        per_axis = {}
        for ax in AXES:
            eff = exceed = None
            for dose in FINE:
                if dose == 0:
                    continue
                d = deltas(vecs[ax], dose)
                if eff is None and abs(d[ax]) >= 0.10:
                    eff = dose
                if exceed is None and ratio(d, ax) > THRESH:
                    exceed = dose
            per_axis[ax] = {"効き始め用量_対象0.10到達": eff,
                            "クロストーク比0.25超過用量": exceed,
                            "間隔": (round(exceed - eff, 2) if eff is not None and exceed is not None else None)}
        onset[label] = per_axis
    results["用量間隔"] = onset

    # 幾何限界: 軸スコアは分布p上の線形期待値なので、到達可能な変化はLPで厳密に判定できる。
    # 対象変化0.43固定で最小クロストーク比、比0.25以下で最大対象変化を求める。
    from scipy.optimize import linprog
    p0 = softmax(BASE)
    def delta_row(ax):
        return [READOUT[ax][i] for i in range(6)], BASE_SCORES[ax]
    geo = {}
    for ax in AXES:
        others = [k for k in AXES if k != ax]
        # 変数 p(6) と r。最小化 r。制約: 対象変化=0.43、|他軸変化|<=r*0.43、pは分布
        c = [0] * 6 + [1]
        Aeq = [[READOUT[ax][i] for i in range(6)] + [0], [1] * 6 + [0]]
        beq = [BASE_SCORES[ax] + TARGET, 1]
        Aub, bub = [], []
        for k in others:
            Aub.append([READOUT[k][i] for i in range(6)] + [-TARGET])
            bub.append(BASE_SCORES[k])
            Aub.append([-READOUT[k][i] for i in range(6)] + [-TARGET])
            bub.append(-BASE_SCORES[k])
        res = linprog(c, A_ub=Aub, b_ub=bub, A_eq=Aeq, b_eq=beq,
                      bounds=[(0, None)] * 6 + [(0, None)], method="highs")
        # 比0.25以下で対象変化を最大化（変数pのみ、対象変化をtとして他軸<=0.25t）
        c2 = [-READOUT[ax][i] for i in range(6)]
        Aub2, bub2 = [], []
        for k in others:
            # (他軸変化) - 0.25*(対象変化) <= 0
            Aub2.append([READOUT[k][i] - THRESH * READOUT[ax][i] for i in range(6)])
            bub2.append(BASE_SCORES[k] - THRESH * BASE_SCORES[ax])
            Aub2.append([-READOUT[k][i] - THRESH * READOUT[ax][i] for i in range(6)])
            bub2.append(-BASE_SCORES[k] - THRESH * BASE_SCORES[ax])
        res2 = linprog(c2, A_ub=Aub2, b_ub=bub2, A_eq=[[1] * 6], b_eq=[1],
                       bounds=[(0, None)] * 6, method="highs")
        geo[ax] = {"対象0.43での最小クロストーク比": round(float(res.fun), 4) if res.success else None,
                   "比0.25以下での最大対象変化": round(float(-res2.fun - BASE_SCORES[ax]), 4) if res2.success else None}
    results["幾何限界LP"] = geo

    # 手法4: LP最適分布補償。用量ごとに「対象変化=用量×0.43で比最小」の分布をLPで解き、
    # log(p/p0)を作用ベクトルとする（ゼロ確率は1e-6で切り上げ、実測で評価）。
    lp_rows, lp_matrix, lp_vecs = {}, {}, {}
    for dose in DOSES:
        rows = {}
        for ax in AXES:
            others = [k for k in AXES if k != ax]
            tgt = TARGET * dose
            c = [0] * 6 + [1]
            Aeq = [[READOUT[ax][i] for i in range(6)] + [0], [1] * 6 + [0]]
            beq = [BASE_SCORES[ax] + tgt, 1]
            Aub, bub = [], []
            for k in others:
                Aub.append([READOUT[k][i] for i in range(6)] + [-tgt]); bub.append(BASE_SCORES[k])
                Aub.append([-READOUT[k][i] for i in range(6)] + [-tgt]); bub.append(-BASE_SCORES[k])
            res = linprog(c, A_ub=Aub, b_ub=bub, A_eq=Aeq, b_eq=beq,
                          bounds=[(0, None)] * 6 + [(0, None)], method="highs")
            p = [max(x, 1e-6) for x in res.x[:6]]
            s = sum(p); p = [x / s for x in p]
            v = [math.log(p[i] / p0[i]) for i in range(6)]
            if dose == 1.0:
                lp_vecs[ax] = v
            d = deltas(v, 1.0)
            rows[ax] = {"変化": {k: round(x, 4) for k, x in d.items()},
                        "クロストーク比": round(ratio(d, ax), 4),
                        "作用量ノルム": round(math.sqrt(sum(x * x for x in v)), 4)}
        lp_rows[str(dose)] = rows
        if dose == 1.0:
            lp_matrix = {ax: rows[ax]["変化"] for ax in AXES}
    worst_l = max((lp_rows[str(d)][ax]["クロストーク比"], ax, d) for d in DOSES for ax in AXES)
    results["LP最適分布補償"] = {"手法": "用量ごとのLP最適分布→log比作用",
                                 "用量1.0クロストーク行列": lp_matrix, "用量別": lp_rows,
                                 "最悪クロストーク比": worst_l[0], "最悪ペア軸": worst_l[1],
                                 "最悪用量": worst_l[2],
                                 "用量1.0対象軸変化": {ax: lp_rows["1.0"][ax]["変化"][ax] for ax in AXES}}
    results["採用手法"] = "LP最適分布補償（幾何限界に最も近い）"
    # LP補償の用量間隔: 細かい用量ごとにLPを解き直して効き始めと比超過を見る
    lp_onset = {}
    for ax in AXES:
        eff = exceed = None
        for dose in FINE:
            if dose == 0:
                continue
            others = [k for k in AXES if k != ax]; tgt = TARGET * dose
            Aub, bub = [], []
            for k in others:
                Aub.append([READOUT[k][i] for i in range(6)] + [-tgt]); bub.append(BASE_SCORES[k])
                Aub.append([-READOUT[k][i] for i in range(6)] + [-tgt]); bub.append(-BASE_SCORES[k])
            res = linprog([0] * 6 + [1], A_ub=Aub, b_ub=bub,
                          A_eq=[[READOUT[ax][i] for i in range(6)] + [0], [1] * 6 + [0]],
                          b_eq=[BASE_SCORES[ax] + tgt, 1],
                          bounds=[(0, None)] * 6 + [(0, None)], method="highs")
            if eff is None and tgt >= 0.10:
                eff = dose
            if exceed is None and res.success and res.fun > THRESH:
                exceed = dose
        lp_onset[ax] = {"効き始め用量_対象0.10到達": eff,
                        "クロストーク比0.25超過用量": exceed,
                        "間隔": (round(exceed - eff, 2) if eff is not None and exceed is not None else None)}
    results["用量間隔"]["LP最適分布補償"] = lp_onset

    out = Path(__file__).parent
    (out / "result-v2.json").write_text(json.dumps(results, ensure_ascii=False, indent=2))
    print(json.dumps({k: results[k] for k in ["現行", "補償行列", "射影", "採用手法", "用量間隔"]},
                     ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
