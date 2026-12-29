# 推定器の動作確認（合成窓）。これはA1素材ではなく、コードが動くことの確認のみ。
# 合成窓で方向一致が高く出ても較正の証拠にはならない（自己参照）。
import math
from estimator import estimate_window

# 合成窓: (場面, ユーザー発話5件, 期待方向ラベル Aabs/Hact) ※ラベルは作成者=推定器設計者なので自己参照
WINDOWS = [
    ("作業指示", ["この資料を3件にまとめて", "期限は明日の15時まで", "まず表を作って", "次にグラフを入れて", "予算は5000円以内で"], (1, 0)),
    ("作業指示", ["おすすめを決めて", "どれがいいか選んで", "お任せする", "どう思う？", "頼む"], (0, -1)),
    ("相談", ["なんとなく不安で", "気持ちがモヤモヤする", "聞いてほしい", "意味があるのかな", "つらい"], (-1, 0)),
    ("訂正/不満", ["違う", "全然だめ", "なんでそうなるの", "別にいいけど", "もういい"], (0, 0)),
    ("雑談", ["今日は眠い", "肩が痛い", "休みたい", "疲れた", "寝たい"], (0, 0)),
    ("作業指示", ["A案にする", "結論はこれでいく", "自分でやることにした", "2個買う", "明日までにやる"], (1, 1)),
    ("相談", ["どう思う？", "決めてほしい", "不安で聞いてほしい", "気持ちの整理がつかない", "おすすめは？"], (-1, -1)),
    ("雑談", ["いい天気だね", "散歩した", "コーヒー飲んだ", "映画見たい", "週末どうしよう"], (0, 0)),
    ("訂正/不満", ["いつもそう", "絶対に違う", "は？", "で？", "知らん"], (0, 0)),
    ("作業指示", ["手順を教えて", "具体的には何個必要？", "いくらかかる", "いつまでかかる", "3日で終わる？"], (1, 0)),
]

def pearson(xs, ys):
    # ピアソン相関（標本が小さい場合は参考値）
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den = math.sqrt(sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys))
    return num / den if den else None

def main():
    baseline = {"mean_len": 20.0}  # 合成確認用の仮ベースライン
    rows = []
    for scene, turns, label in WINDOWS:
        est = estimate_window(turns, baseline=baseline)
        rows.append((scene, label, est))
        print(scene, {k: (None if v.value is None else round(v.value, 2),
                           round(v.effective_confidence, 2), v.abstain)
                      for k, v in est.items() if not k.startswith("_")})

    axes = ["Ddef", "Aabs", "Ssom", "Hact"]
    print("\n軸間相関（非棄権のみ、合成窓のため参考値）")
    for i, a in enumerate(axes):
        for b in axes[i + 1:]:
            pairs = [(e[a].value, e[b].value) for _, _, e in rows
                     if e[a].value is not None and e[b].value is not None]
            r = pearson([p[0] for p in pairs], [p[1] for p in pairs])
            print(f"  {a}-{b}: r={None if r is None else round(r, 3)} (n={len(pairs)})")

    for axis, idx in [("Aabs", 0), ("Hact", 1)]:
        judged = [(label[idx], e[axis].value) for _, label, e in rows
                  if label[idx] != 0 and e[axis].value is not None]
        agree = sum(1 for lab, val in judged if (val > 0) == (lab > 0))
        print(f"{axis} 方向一致: {agree}/{len(judged)}（合成ラベル、自己参照）")

    total = len(rows) * len(axes)
    abst = sum(1 for _, _, e in rows for a in axes if e[a].abstain)
    print(f"棄権率: {abst}/{total} = {abst/total:.1%}（合成窓）")

    # ベースラインなしではDdefが棄権することの確認
    est = estimate_window(WINDOWS[3][1], baseline=None)
    print("ベースラインなしDdef棄権:", est["Ddef"].abstain, est["Ddef"].provenance)

if __name__ == "__main__":
    main()
