# 軸別閾値固定と作用量上限下の実測（合成モデル）
import json, math, time
from pathlib import Path
import numpy as np
from scipy.optimize import minimize
from minimal_proof import BASE, ADAPTERS, READOUT, softmax, scores
AXES=list(ADAPTERS); BASE_S=scores(softmax(BASE))
GEO={"Aabs":0.298,"Hact":0.146,"Ssom":0.666}  # v2幾何最小比(対象0.43)
# 軸別閾値: 幾何最小比+余裕。Hactは従来0.25維持、Aabs+0.052、Ssom+0.084
TH={"Aabs":0.35,"Hact":0.25,"Ssom":0.75}
CAPS=[1.5,2.0,3.0,5.0]
def deltas(v):
    sc=scores(softmax([b+x for b,x in zip(BASE,v)]))
    return {ax:sc[ax]-BASE_S[ax] for ax in AXES}
def ratio(d,ax): return max(abs(d[k]) for k in AXES if k!=ax)/abs(d[ax]) if d[ax]!=0 else None
def opt(ax,cap,target=0.43):
    # 対象変化=target、ノルム<=capでクロストーク最大を最小化
    cons=[{"type":"eq","fun":lambda v: deltas(v)[ax]-target},
          {"type":"ineq","fun":lambda v: cap-np.linalg.norm(v)}]
    best=None
    for seed in range(8):
        rng=np.random.default_rng(seed); v0=rng.normal(scale=0.5,size=6)
        r=minimize(lambda v: max(abs(deltas(v)[k]) for k in AXES if k!=ax),v0,method="SLSQP",constraints=cons,options={"maxiter":500,"ftol":1e-10})
        if abs(deltas(r.x)[ax]-target)<1e-3 and np.linalg.norm(r.x)<=cap+1e-3:
            if best is None or r.fun<best.fun: best=r
    return best
res={"主張範囲":"合成数式モデル。軸別閾値と作用量上限下の達成比まで。実重み・品質・人間転移は主張しない",
 "軸別閾値":{ax:{"幾何最小比":GEO[ax],"閾値":TH[ax],"余裕":round(TH[ax]-GEO[ax],3)} for ax in AXES},
 "作用量ノルム上限候補":CAPS,"現行アダプタノルム":{ax:round(float(np.linalg.norm(ADAPTERS[ax])),3) for ax in AXES},
 "上限別":{},"対照":{},"可逆性":{},"処理時間":{}}
vecs={}
for cap in CAPS:
    res["上限別"][str(cap)]={}
    for ax in AXES:
        r=opt(ax,cap)
        if r is None: res["上限別"][str(cap)][ax]={"達成不可":True}; continue
        d=deltas(r.x); vecs[(cap,ax)]=r.x
        res["上限別"][str(cap)][ax]={"対象変化":round(d[ax],4),"クロストーク比":round(ratio(d,ax),4),
          "閾値":TH[ax],"合格":bool(ratio(d,ax)<=TH[ax]),"ノルム":round(float(np.linalg.norm(r.x)),3),
          "変化":{k:round(v,4) for k,v in d.items()}}
# シャム対照
res["対照"]={"作用なし":{ax:0.0 for ax in AXES},"シャム投票_作用量0":{ax:round(deltas([0]*6)[ax],6) for ax in AXES}}
# 複数サイクル可逆性(cap3採用想定)
for ax in AXES:
    v=vecs.get((3.0,ax))
    if v is None: continue
    logits=np.array(BASE,float); resids=[]
    for _ in range(20):
        logits=logits+v; logits=logits-v
        sc=scores(softmax(list(logits))); resids.append(max(abs(sc[k]-BASE_S[k]) for k in AXES))
    res["可逆性"][ax]={"20サイクル正確除去_最大残留":max(resids),"累積":resids[-1]}
# p95処理時間: 推定相当の作用計算1000回
times=[]
for i in range(1000):
    t0=time.perf_counter(); deltas(vecs[(3.0,"Aabs")]); times.append((time.perf_counter()-t0)*1000)
times.sort(); res["処理時間"]={"作用計算ms_p50":round(times[500],4),"p95":round(times[950],4),"max":round(times[-1],4),"注":"合成計算のみ。実LLM投票・Moshi含まず"}
Path(__file__).with_name("result-v3.json").write_text(json.dumps(res,ensure_ascii=False,indent=2))
print(json.dumps(res,ensure_ascii=False,indent=2))
