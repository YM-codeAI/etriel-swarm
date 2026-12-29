# CCRT ゲートA1 4軸推定器（テキスト特徴量ベース、たたき台実装）
# 測定定義表v2に準拠: 確信度・出所・棄権を出し、Ddefは交絡として他軸確信度を割り引く。
# 注意: 辞書と重みは未較正の初期仮説。日本語妥当性は未検証（定義表の残る未解決）。
import re
from dataclasses import dataclass, field

# 観測量辞書（初期仮説。較正対象）
LEX = {
    # 防衛・不満の兆候（文末モダリティ・絶対語・敵対的表現）
    "defense": ["別に", "で？", "なんで", "いつも", "絶対", "全然", "だめ", "ダメ", "違う", "ちがう", "やめて", "うるさい", "もういい", "知らん", "は？"],
    # 具体化の兆候（数値・期限・手順）
    "concrete": ["円", "時", "分", "日", "個", "件", "%", "手順", "まず", "次に", "具体的", "いくら", "いつまで", "何個"],
    # 抽象・感情背景の兆候
    "abstract": ["気持ち", "なんとなく", "モヤモヤ", "もやもや", "不安", "嬉しい", "つらい", "疲れ", "聞いて", "話したい", "意味"],
    # 身体語彙
    "somatic": ["眠い", "痛い", "疲れた", "だるい", "頭痛", "肩", "お腹", "寝たい", "休みたい", "体調"],
    # 委任表現（決定権を渡す）
    "delegate": ["決めて", "おすすめ", "お任せ", "任せる", "どう思う", "選んで", "やっておいて", "頼む"],
    # 自発的結論の兆候
    "self_decide": ["にする", "と決めた", "でいく", "やることにした", "自分で", "結論は"],
}

K_DDEF = 0.5  # Ddef割り引き係数の初期値（仮置き、較正対象）
CONF_MIN = 0.35  # これ未満の実効確信度は棄権（初期仮説）


@dataclass
class AxisEstimate:
    # 軸推定の結果
    axis: str
    value: float | None  # -1..1（Ddef/Ssomは0..1）。棄権時はNone
    confidence: float  # 元の確信度 0..1
    effective_confidence: float  # Ddef割り引き後
    abstain: bool
    provenance: list = field(default_factory=list)  # 出所（どの観測量が効いたか）


def _count(text: str, words: list) -> tuple:
    # 辞書語の出現回数と、実際に当たった語を返す
    hits = []
    total = 0
    for w in words:
        c = text.count(w)
        if c:
            total += c
            hits.append(f"{w}×{c}")
    return total, hits


def _squash(x: float) -> float:
    # 件数差を -1..1 に圧縮する（単調、飽和あり）
    return x / (abs(x) + 2.0)


def estimate_window(turns: list, baseline: dict | None = None) -> dict:
    """5ターン窓（ユーザー発話テキストのリスト）から4軸を推定する。

    baseline: 個人ベースライン（平均文長など）。Noneならベースライン未取得として
    Ddefは棄権し、他軸の確信度を割り引く（定義表の棄権条件）。
    """
    text = "\n".join(turns)
    n_chars = max(len(text), 1)
    mean_len = n_chars / max(len(turns), 1)

    counts, prov = {}, {}
    for key, words in LEX.items():
        counts[key], prov[key] = _count(text, words)
    # 数値トークンは具体化の観測量に加える
    num_hits = len(re.findall(r"\d", text))
    counts["concrete"] += num_hits
    if num_hits:
        prov["concrete"].append(f"数字×{num_hits}")

    # --- Ddef（0..1）: 短文化＋防衛語彙。ベースライン差分が基本 ---
    defense_rate = counts["defense"] / max(len(turns), 1)
    if baseline is None:
        # ベースライン未取得では絶対値で断定しない
        ddef_value = None
        ddef_conf = 0.2
        ddef_abstain = True
        ddef_prov = ["ベースライン未取得のため棄権"] + prov["defense"]
        ddef_for_discount = min(defense_rate / 2.0, 1.0)  # 割り引き用は暫定値と明示
    else:
        shortness = max(0.0, 1.0 - mean_len / max(baseline.get("mean_len", mean_len), 1))
        ddef_value = min(1.0, 0.5 * shortness + 0.5 * min(defense_rate, 1.0))
        ddef_conf = 0.6 if counts["defense"] or shortness > 0.3 else 0.35
        ddef_abstain = ddef_conf < CONF_MIN
        ddef_prov = [f"短文化度{shortness:.2f}"] + prov["defense"]
        ddef_for_discount = ddef_value

    def finish(axis, value, conf, provenance):
        # Ddef割り引きを適用し、閾値未満なら棄権にする
        eff = conf * (1.0 - K_DDEF * ddef_for_discount)
        abstain = eff < CONF_MIN
        return AxisEstimate(axis, None if abstain else value, conf, eff, abstain, provenance)

    # --- Aabs（-1抽象 .. +1具体） ---
    a_diff = counts["concrete"] - counts["abstract"]
    a_conf = min(0.9, 0.3 + 0.15 * (counts["concrete"] + counts["abstract"]))
    aabs = finish("Aabs", _squash(a_diff), a_conf,
                  [f"具体{counts['concrete']}件"] + prov["concrete"] + [f"抽象{counts['abstract']}件"] + prov["abstract"])

    # --- Ssom（0..1）: 身体語彙のみ。明示選好履歴がない前提では低確信に留める ---
    s_conf = min(0.55, 0.25 + 0.1 * counts["somatic"])
    ssom = finish("Ssom", min(1.0, counts["somatic"] / 3.0), s_conf,
                  [f"身体語彙{counts['somatic']}件"] + prov["somatic"])

    # --- Hact（-1依存/委任 .. +1自発） ---
    h_diff = counts["self_decide"] - counts["delegate"]
    h_conf = min(0.9, 0.3 + 0.15 * (counts["delegate"] + counts["self_decide"]))
    hact = finish("Hact", _squash(h_diff), h_conf,
                  [f"自発{counts['self_decide']}件"] + prov["self_decide"] + [f"委任{counts['delegate']}件"] + prov["delegate"])

    ddef = AxisEstimate("Ddef", ddef_value, ddef_conf,
                        ddef_conf, ddef_abstain, ddef_prov)
    return {"Ddef": ddef, "Aabs": aabs, "Ssom": ssom, "Hact": hact,
            "_meta": {"mean_len": mean_len, "counts": counts,
                      "ddef_for_discount": ddef_for_discount, "baseline_used": baseline is not None}}
