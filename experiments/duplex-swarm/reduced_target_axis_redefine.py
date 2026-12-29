# 進捗#18追加検証: 対象下げで比0.25 / 軸定義見直し（合成・数式モデル）
# 主張範囲: 合成logit混合モデルでの幾何・作用量の測定まで。
# 感情精度・回答品質・人間転移・実モデル重み作用は主張しない。
import json, math
from pathlib import Path
import numpy as np
from scipy.optimize import linprog, minimize
from minimal_proof import BASE, ADAPTERS, READOUT, softmax, scores

AXES = list(ADAPTERS)  # Aabs, Hact, Ssom
BASE_S = scores(softmax(BASE))
# v2 LP幾何限界: 比0.25以下での最大対象変化
MAX_TARGET = {"Aabs": 0.346, "Hact": 0.501, "Ssom": 0.163}
CAPS = [1.0, 1.5, 1.87, 2.0, 3.0, 5.0]  # 作用量ノルム上限（1.87=現行最大水準）
DOSES = [0.25, 0.5, 1.0]

def deltas(v, readout=READOUT, axes=AXES):
    # 基礎分布からの軸スコア変化
    p = softmax([b + x for b, x in zip(BASE, v)])
    p0 = softmax(BASE)
    return {ax: sum((p[i] - p0[i]) * readout[ax][i] for i in range(6)) for ax in axes}

def ratio(d, ax, axes=AXES):
    # クロストーク比 = 他軸変化絶対値最大 / 対象軸変化絶対値
    return max(abs(d[k]) for k in axes if k != ax) / abs(d[ax]) if d[ax] != 0 else None

def opt_min_crosstalk(ax, cap, target):
    # 対象変化=target、ノルム<=capでクロストーク最大を最小化（多点開始）
    cons = [{"type": "eq", "fun": lambda v: deltas(v)[ax] - target},
            {"type": "ineq", "fun": lambda v: cap - np.linalg.norm(v)}]
    best = None
    for seed in range(10):
        rng = np.random.default_rng(seed)
        v0 = rng.normal(scale=0.5, size=6)
        r = minimize(lambda v: max(abs(deltas(v)[k]) for k in AXES if k != ax),
                     v0, method="SLSQP", constraints=cons,
                     options={"maxiter": 600, "ftol": 1e-11})
        if abs(deltas(r.x)[ax] - target) < 2e-3 and np.linalg.norm(r.x) <= cap + 2e-3:
            if best is None or r.fun < best.fun:
                best = r
    return best

def opt_min_norm(ax, target, ratio_cap=0.25):
    # 対象変化=target、比<=ratio_capを満たす最小作用量ノルム
    cons = [{"type": "eq", "fun": lambda v: deltas(v)[ax] - target}]
    for k in AXES:
        if k != ax:
            cons.append({"type": "ineq",
                         "fun": lambda v, k=k: ratio_cap * target - abs(deltas(v)[k])})
    best = None
    for seed in range(12):
        rng = np.random.default_rng(100 + seed)
        v0 = rng.normal(scale=1.0, size=6)
        r = minimize(lambda v: float(np.linalg.norm(v)), v0, method="SLSQP",
                     constraints=cons, options={"maxiter": 600, "ftol": 1e-11})
        d = deltas(r.x)
        if abs(d[ax] - target) < 2e-3 and ratio(d, ax) <= ratio_cap + 5e-3:
            if best is None or r.fun < best.fun:
                best = r
    return best

def lp_limits(readout, axes, target=0.43, ratio_cap=0.25):
    # LP幾何限界: 対象targetでの最小比と、比ratio_cap以下での最大対象変化
    p0 = softmax(BASE)
    base = {ax: sum(p0[i] * readout[ax][i] for i in range(6)) for ax in axes}
    out = {}
    for ax in axes:
        others = [k for k in axes if k != ax]
        Aub, bub = [], []
        for k in others:
            Aub.append([readout[k][i] for i in range(6)] + [-target]); bub.append(base[k])
            Aub.append([-readout[k][i] for i in range(6)] + [-target]); bub.append(-base[k])
        r1 = linprog([0] * 6 + [1], A_ub=Aub, b_ub=bub,
                     A_eq=[[readout[ax][i] for i in range(6)] + [0], [1] * 6 + [0]],
                     b_eq=[base[ax] + target, 1],
                     bounds=[(0, None)] * 6 + [(0, None)], method="highs")
        Aub2, bub2 = [], []
        for k in others:
            Aub2.append([readout[k][i] - ratio_cap * readout[ax][i] for i in range(6)])
            bub2.append(base[k] - ratio_cap * base[ax])
            Aub2.append([-readout[k][i] - ratio_cap * readout[ax][i] for i in range(6)])
            bub2.append(-base[k] - ratio_cap * base[ax])
        r2 = linprog([-readout[ax][i] for i in range(6)], A_ub=Aub2, b_ub=bub2,
                     A_eq=[[1] * 6], b_eq=[1], bounds=[(0, None)] * 6, method="highs")
        out[ax] = {
            "対象0.43での最小クロストーク比": round(float(r1.fun), 4) if r1.success else None,
            "比0.25以下での最大対象変化": round(float(-r2.fun - base[ax]), 4) if r2.success else None,
        }
    return out

def cos(a, b):
    # 読み出し行同士の余弦（重なりの目安）
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))

res = {"主張範囲": "合成数式モデル。対象下げ・軸定義見直しの幾何と作用量まで。"
                   "感情精度・品質・人間転移・実重み作用は主張しない",
       "応答タイプ": ["共感", "具体提案", "推奨", "質問", "結論提示", "傾聴"]}

# ---- ① 対象下げで比0.25 ----
part1 = {"比0.25以下での最大対象変化_v2LP": MAX_TARGET,
         "現行アダプタノルム": {ax: round(float(np.linalg.norm(ADAPTERS[ax])), 3) for ax in AXES},
         "上限別": {}, "最小作用量": {}, "用量段階_上限5.0最適方向": {},
         "クロストーク行列_用量1.0_上限5.0": {}}
vecs5 = {}
for cap in CAPS:
    part1["上限別"][str(cap)] = {}
    for ax in AXES:
        r = opt_min_crosstalk(ax, cap, MAX_TARGET[ax])
        if r is None:
            part1["上限別"][str(cap)][ax] = {"達成不可": True}
            continue
        d = deltas(r.x)
        if cap == 5.0:
            vecs5[ax] = r.x
        part1["上限別"][str(cap)][ax] = {
            "対象変化": round(d[ax], 4), "クロストーク比": round(ratio(d, ax), 4),
            "比0.25以下": bool(ratio(d, ax) <= 0.25 + 5e-3),
            "ノルム": round(float(np.linalg.norm(r.x)), 3),
            "変化": {k: round(v, 4) for k, v in d.items()}}
for ax in AXES:
    r = opt_min_norm(ax, MAX_TARGET[ax])
    if r is None:
        part1["最小作用量"][ax] = {"達成不可": True}
    else:
        d = deltas(r.x)
        part1["最小作用量"][ax] = {"最小ノルム": round(float(r.fun), 3),
                                   "対象変化": round(d[ax], 4),
                                   "クロストーク比": round(ratio(d, ax), 4)}
    # 用量段階: 上限5.0最適方向を用量で割る
    if ax in vecs5:
        rows = {}
        for dose in DOSES:
            d = deltas([dose * x for x in vecs5[ax]])
            rows[str(dose)] = {"変化": {k: round(v, 4) for k, v in d.items()},
                               "クロストーク比": round(ratio(d, ax), 4)}
        part1["用量段階_上限5.0最適方向"][ax] = rows
        part1["クロストーク行列_用量1.0_上限5.0"][ax] = rows["1.0"]["変化"]
# シャム・ドリフト
part1["対照"] = {"作用なし": {ax: 0.0 for ax in AXES},
                 "シャム投票_作用量0": {ax: round(deltas([0] * 6)[ax], 6) for ax in AXES}}
part1["可逆性"] = {}
for ax in AXES:
    if ax not in vecs5:
        continue
    logits = np.array(BASE, float); resids = []
    for _ in range(20):  # オンオフ20サイクル、正確除去
        logits = logits + vecs5[ax]; logits = logits - vecs5[ax]
        d = deltas(list(logits - np.array(BASE)))
        resids.append(max(abs(d[k]) for k in AXES))
    part1["可逆性"][ax] = {"20サイクル正確除去_最大残留": max(resids), "累積": resids[-1]}
# 感度: 最大対象はLP境界値で極端分布を要するため、80/90/95%まで下げた場合も測る
part1["感度_最大対象の割合"] = {}
for frac in [0.8, 0.9, 0.95]:
    part1["感度_最大対象の割合"][str(frac)] = {}
    for ax in AXES:
        tgt = MAX_TARGET[ax] * frac
        r5 = opt_min_crosstalk(ax, 5.0, tgt)
        r187 = opt_min_crosstalk(ax, 1.87, tgt)
        rmin = opt_min_norm(ax, tgt)
        part1["感度_最大対象の割合"][str(frac)][ax] = {
            "対象変化": round(tgt, 4),
            "上限5.0での比": round(ratio(deltas(r5.x), ax), 4) if r5 else None,
            "上限1.87での比": round(ratio(deltas(r187.x), ax), 4) if r187 else None,
            "比0.25達成の最小ノルム": round(float(rmin.fun), 3) if rmin else None}
res["①対象下げで比0.25"] = part1

# ---- ② 軸定義見直し ----
# 応答タイプ順: 共感, 具体提案, 推奨, 質問, 結論提示, 傾聴
variants = {
    "現行": (READOUT, AXES,
             "Aabs=具体寄り（傾聴・共感が負）、Ssom=身体・傾聴寄り（具体・結論が負）でほぼ逆向き"),
    "案R1_分離型": ({
        # Aabsは話題の扱い（具体化の度合い）のみ。傾聴・共感を抽象側に強く置かない
        "Aabs": [-0.2, 1.0, 0.3, 0.2, 0.6, -0.2],
        "Hact": READOUT["Hact"],
        # Ssomは身体感覚への注意のみ。具体提案は身体ケアでもありうるので負にしない
        "Ssom": [0.8, -0.1, 0.0, -0.2, -0.3, 1.0]}, AXES,
        "具体提案は身体ケアの提案でもある、傾聴は抽象とは限らない、という意味の分離"),
    "案R2_直交寄り意味保持": ({
        # Aabsは扱いの形式、Ssomは注意の対象。具体提案に身体注意が乗りうる分を正に
        "Aabs": [-0.1, 1.0, 0.0, 0.4, 0.5, -0.1],
        "Hact": [-0.2, 0.1, 1.0, -0.3, 0.9, -0.4],
        "Ssom": [0.6, 0.2, 0.0, -0.1, 0.0, 1.0]}, AXES,
        "形式（Aabs）と対象（Ssom）を分け、重なる応答タイプの符号をそろえる"),
    "案R3_Ssomを制御軸から外す": ({
        "Aabs": READOUT["Aabs"], "Hact": READOUT["Hact"]}, ["Aabs", "Hact"],
        "Ssomは推定・観測のみで作用対象にしない。分離困難な軸を制御から外す統合案"),
    "案R4_Ssom分割": ({
        "Aabs": READOUT["Aabs"], "Hact": READOUT["Hact"],
        # 身体注意と傾聴受容を分ける
        "Body": [0.3, 0.4, 0.0, 0.0, -0.2, 0.3],
        "Listen": [1.0, -0.3, -0.4, 0.2, -0.6, 1.0]},
        ["Aabs", "Hact", "Body", "Listen"],
        "Ssomを身体注意（Body）と傾聴受容（Listen）に分割。軸が増える分、制約も増える"),
    "案R5_Aabs質問探索型": ({
        # Aabsを具体化だけでなく探索（質問）も含む扱いに広げる
        "Aabs": [-0.3, 0.9, 0.2, 0.7, 0.4, -0.4],
        "Hact": READOUT["Hact"],
        "Ssom": [0.7, -0.2, -0.2, 0.3, -0.5, 1.0]}, AXES,
        "質問は具体化の入口でも身体感覚の確認でもあるとして、両軸で正に置く"),
}
part2 = {}
for name, (readout, axes, note) in variants.items():
    entry = {"説明": note, "読み出し": readout,
             "幾何限界LP": lp_limits(readout, axes),
             "読み出し余弦": {}}
    for i, a in enumerate(axes):
        for b in axes[i + 1:]:
            entry["読み出し余弦"][f"{a}-{b}"] = round(cos(readout[a], readout[b]), 4)
    # 意味の痩せ目安: 現行読み出しとの相関（同名軸のみ）
    entry["現行読み出しとの余弦"] = {
        ax: round(cos(readout[ax], READOUT[ax]), 4) for ax in axes if ax in READOUT}
    part2[name] = entry
res["②軸定義見直し"] = part2

Path(__file__).with_name("result-v5.json").write_text(
    json.dumps(res, ensure_ascii=False, indent=2))
print(json.dumps(res, ensure_ascii=False, indent=2))
