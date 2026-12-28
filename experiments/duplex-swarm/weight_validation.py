# 相談類型重みの合成検証（主張範囲: 配管・較正の予備確認のみ）
# タグは会話内一時記録、重みは配分係数、欠落は信頼度低下
import json, math, statistics

# 合成窓: (テキスト, 真の後押し重み 0..1, 文末, 音量差分)
CASES=[
 ("どっちを買えばいい？決めてほしい",0.9,"？",0.2),
 ("進路どっちにした方がいいか選んで",0.85,"て",0.1),
 ("おすすめ教えて、任せる",0.8,"る",0.0),
 ("眠れなくて辛い、疲れた",0.1,"い",-0.3),
 ("なんとなく不安でモヤモヤする",0.15,"る",-0.2),
 ("聞いてほしいだけ、結論はいらない",0.05,"い",-0.1),
 ("買うか悩んでるけどお金もないし疲れた",0.5,"た",-0.1),
 ("決めかねてる、どう思う？でも辛い",0.55,"い",0.0),
 ("手順を教えて、まず何個必要？",0.7,"？",0.1),
 ("意味が分からなくて不安",0.2,"い",-0.2),
 ("自分で決めた、やることにした",0.3,"た",0.1),
 ("別に、もういい、知らん",0.1,"ん",-0.4),
]
STRONG=["決めて","選んで","おすすめ","任せる","どっち","買えば","進路","手順"]
WEAK_END=["？","て"]
NEG=["辛い","疲れ","不安","モヤモヤ","眠れ","結論はいらない","聞いてほしいだけ"]
def estimate(text,end,vol,use_content=True,use_end=True,use_vol=True):
    score=0.5; conf=0.3; prov=[]
    if use_content:
        s=sum(text.count(w) for w in STRONG); n=sum(text.count(w) for w in NEG)
        score+=0.18*s-0.18*n; conf+=0.12*(s+n); prov.append(f"content s{s} n{n}")
    if use_end and end in WEAK_END:
        score+=0.05; conf+=0.05; prov.append("end")
    if use_vol:
        score+=0.1*vol; conf+=0.03; prov.append("vol")
    else:
        conf-=0.05
    if not use_content: conf-=0.15
    return max(0,min(1,score)), max(0,min(0.95,conf)), prov

def evalset(**kw):
    errs=[]; correct=0; losses=[]
    for text,true,end,vol in CASES:
        est,conf,_=estimate(text,end,vol,**kw)
        errs.append(abs(est-true))
        # 後押し判定閾値0.65、傾き言語化条件は別途
        pred=est>=0.65; actual=true>=0.65
        if pred==actual: correct+=1
        # 非対称損失: 答えなし→後押し誤判定=3、逆=1
        if pred and not actual: losses.append(3)
        elif actual and not pred: losses.append(1)
        else: losses.append(0)
    return {"mae":round(statistics.mean(errs),3),"acc":round(correct/len(CASES),3),"loss":sum(losses)}

result={
 "full":evalset(),
 "no_content":evalset(use_content=False),
 "no_end":evalset(use_end=False),
 "no_vol":evalset(use_vol=False),
 "content_only":evalset(use_end=False,use_vol=False),
 "cases":[{"text":t,"true":y,"est":round(estimate(t,e,v)[0],3),"conf":round(estimate(t,e,v)[1],3)} for t,y,e,v in CASES],
 "claim_scope":"合成12窓のみ。配管・方向確認の予備検証であり、実素材較正・人間転移・下界改善は未実証"
}
print(json.dumps(result,ensure_ascii=False,indent=2))
with open("weight-validation-result.json","w",encoding="utf-8") as f: json.dump(result,f,ensure_ascii=False,indent=2)
