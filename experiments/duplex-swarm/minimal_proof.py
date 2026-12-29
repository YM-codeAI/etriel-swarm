# ETRIEL元の軸 最小実証（合成・数式モデル）
# 主張範囲: 効いて、戻せて、記録できて、低速層が実時間を壊さない処理時間であることまで。
# 感情精度・回答品質・人間転移は主張しない。実モデル重みは使わない。
import hashlib, json, math, sys, time
from pathlib import Path
sys.path.insert(0, str(Path.home()/"workspace/ccrt-gate-a-20261226"))
from estimator import estimate_window  # 既存4軸推定器を流用

# 応答タイプ空間（logit混合の対象）
TYPES = ["共感","具体提案","推奨","質問","結論提示","傾聴"]
BASE = [0.2,0.0,0.0,0.1,0.0,0.2]  # 基礎logit
# アダプタ方向（対象軸ごとにlogitへ加える方向ベクトル、合成）
ADAPTERS = {
 "Aabs": [-0.6,1.2,0.4,-0.2,0.5,-0.7],   # 具体方向
 "Hact": [-0.3,0.3,1.3,-0.5,1.0,-0.6],   # 後押し方向
 "Ssom": [0.8,-0.5,-0.4,-0.3,-0.6,1.1],  # 身体・傾聴方向
}
# 軸スコア読み出し（応答タイプ分布の期待射影、合成）
READOUT = {
 "Aabs": [-0.7,1.0,0.4,0.0,0.6,-0.8],
 "Hact": [-0.4,0.2,1.0,-0.3,0.9,-0.7],
 "Ssom": [0.7,-0.6,-0.5,-0.2,-0.7,1.0],
}
DOSES=[0.0,0.25,0.5,1.0]
CAP=1.0  # 累積作用上限

def softmax(xs):
    m=max(xs); e=[math.exp(x-m) for x in xs]; s=sum(e); return [x/s for x in e]
def scores(probs):
    return {ax: sum(p*r for p,r in zip(probs,vec)) for ax,vec in READOUT.items()}
def apply(axis,dose):
    # 可逆作用: 基礎logitへ用量×方向を加えるだけ。切れば基礎へ戻る
    logits=[b+dose*a for b,a in zip(BASE,ADAPTERS[axis])]
    return softmax(logits)

def vote(est):
    # 専門役投票: 系譜ごとに1票、同系譜は数えない。割れたら棄権
    roles=[("Muse系","共感役"),("Anthropic系","論理役"),("OpenAI系","提案役"),("Google系","リスク役")]
    votes=[]
    for lineage,role in roles:
        # 各役は推定のうち担当軸を見て作用可否を投票（合成規則）
        cand=[ax for ax in ADAPTERS if not est[ax].abstain and abs(est[ax].value or 0)>0.15]
        pick=max(cand,key=lambda ax:abs(est[ax].value)) if cand else None
        votes.append({"系譜":lineage,"役":role,"票":pick})
    picks=[v["票"] for v in votes if v["票"]]
    if not picks or len(set(picks))>1:
        return votes,None,"票が割れた／候補なしのため棄権"
    return votes,picks[0],"全系譜一致"

def main():
    out=Path(__file__).parent
    ledger=[]; prev="0"*64
    def record(entry):
        nonlocal prev
        entry["prev_hash"]=prev
        h=hashlib.sha256(json.dumps(entry,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        entry["hash"]=h; prev=h; ledger.append(entry)
    cases=[
      ("具体相談",["手順を具体的に教えて。まず何から？期限は3日、予算は5000円です"]),
      ("後押し相談",["どっちがいいか決めて。おすすめを教えて、どう思う？"]),
      ("傾聴相談",["疲れた、眠い。なんとなく不安で気持ちがモヤモヤする。聞いてほしい"]),
      ("曖昧",["うん"]),
    ]
    results={"主張範囲":"合成数式モデル。効いて戻せて記録できることと低速層処理時間まで。感情精度・品質・人間転移は主張しない","cases":[]}
    base_scores=scores(softmax(BASE))
    for name,turns in cases:
        t0=time.perf_counter()
        est={k:v for k,v in estimate_window(turns,baseline={"mean_len":30}).items() if not k.startswith("_")}
        votes,axis,reason=vote(est)
        elapsed_ms=(time.perf_counter()-t0)*1000
        case={"case":name,"推定":{k:{"値":v.value,"実効確信度":round(v.effective_confidence,3),"棄権":v.abstain} for k,v in est.items()},
              "投票":votes,"選択軸":axis,"理由":reason,"低速層処理ms":round(elapsed_ms,3)}
        if axis:
            # 配分係数: 推定値の絶対値×確信度、上限で切る
            # Hactは委任（負）で後押し方向へ動かすため符号を反転する
            sign=(-1 if est[axis].value>=0 else 1) if axis=="Hact" else (1 if est[axis].value>=0 else -1)
            alloc=min(CAP,abs(est[axis].value)*est[axis].effective_confidence*2)*sign
            case["配分係数"]=round(alloc,3)
            sweep=[]
            for dose in DOSES:
                sc=scores(apply(axis,dose*alloc if dose else 0))
                sweep.append({"用量":dose,"軸スコア":{k:round(v,4) for k,v in sc.items()},
                              "対象軸変化":round(sc[axis]-base_scores[axis],4),
                              "クロストーク最大":round(max(abs(sc[k]-base_scores[k]) for k in sc if k!=axis),4)})
            case["用量段階"]=sweep
            # 作用オフで復帰・ドリフト
            off=scores(softmax(BASE))
            case["オフ後ドリフト"]=max(abs(off[k]-base_scores[k]) for k in off)
        record({"case":name,"選択軸":axis,"理由":reason,"配分係数":case.get("配分係数",0)})
        results["cases"].append(case)
    # 台帳再現確認: ハッシュ鎖を再計算
    prev2="0"*64; ok=True
    for e in ledger:
        h=e.pop("hash")
        if e["prev_hash"]!=prev2: ok=False
        if hashlib.sha256(json.dumps(e,ensure_ascii=False,sort_keys=True).encode()).hexdigest()!=h: ok=False
        e["hash"]=h; prev2=h
    results["台帳再現確認"]=ok
    results["基礎軸スコア"]={k:round(v,4) for k,v in base_scores.items()}
    (out/"result.json").write_text(json.dumps(results,ensure_ascii=False,indent=2))
    (out/"ledger.jsonl").write_text("\n".join(json.dumps(e,ensure_ascii=False) for e in ledger)+"\n")
    print(json.dumps(results,ensure_ascii=False,indent=2))

if __name__=="__main__":
    main()
