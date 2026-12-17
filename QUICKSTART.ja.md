# ETRIEL QUICKSTART

[English QUICKSTART.md](QUICKSTART.md)

ETRIELは、複数のAI系統の合意を頭数ではなく依存祖先の多様性で測り、方向の変化を「軸からのずれ」として測って確認し、決定の履歴を署名つき台帳に残す仕組みです。

最初に知っておいてほしいこと：このリポジトリは、インストールしたらスウォームが動き出すアプリではありません。設計書と中核ライブラリ（台帳・署名・ゲート・監査のPythonモジュールとテスト）です。承認画面、エージェント間の連絡経路、定期チェック、夜間モードの実行は含まれていません。運用本体は、自分のエージェントに作らせるか、手作業（CLI＋JSONの貼り戻し）で回します。

## 導入の全体像：3段階で進める

ETRIELの肝は票の多様性です。同じ系統のエージェントを何体増やしても票は1つにまとまり、合意は過信になります。だから導入は、Muse単独で終わらせず、別系統を加えるところまでを一続きの手順として設計しています。

| 段階 | 構成 | できること | まだできないこと |
|---|---|---|---|
| 段階0：入口 | Muse単独 | 軸の確定、署名つき台帳、提案・少数派案の記録、依存祖先の申告と監査 | ゲート判定は常に「人間が判断する（human）」に回る。`cross-checked` に届かない |
| 段階1：本線 | Muse＋別系統1つ（例：Claude）＋連絡経路（例：Slack） | 2系統の票でゲート判定が回る。別系統の独立な支持で `cross-checked` に届く。依存祖先の確認印を別系統が付けられる | 系統が2つだけなので、片方が止まると判定が止まる |
| 段階2：拡張 | 4系統（Muse／Anthropic／OpenAI／Google）＋承認画面・定期チェック | 設計どおりの票構成。署名の貼り戻しと鍵警告の検出が日常運用に組み込まれる | 人間が促さなくても集票できるかは未実証（作者の運用でも未到達） |

段階0は入口であって到達点ではありません。段階1まで進めて、初めて「別系統が独立に支持した」と言える状態になります。

## Museしか持っていない人へ

MuseにこのリポジトリのURLを渡して、次のように頼むのが一番早い導入方法です。

```text
このリポジトリ（ETRIEL）を私の運用に導入したい。
QUICKSTART.ja.md の3段階で進めてほしい。段階0（Muse単独）で終わらせず、
段階1（別系統を1つ加えて2系統でゲート判定が回る状態）までを目標にして。
まず clone して README と設計書を読み、テストを回して中身を確認して。
次に、私の軸の候補を一緒に作り、署名鍵の生成は私が手元で実行するので手順だけ案内して。
秘密鍵とパスフレーズは絶対に受け取らないで。公開鍵と指紋だけを私から受け取って、
3か所への固定と台帳の初期化（enforcement・checkpoint・軸の確定）まで進めて。
あわせて、署名鍵警告の定期チェック（signing_alerts の定期実行と通知）と、
署名JSONの貼り戻し手順を、私の運用に組み込んで。
別系統の追加は、費用と登録が要るので、候補と費用を提示して私の承認を取ってから進めて。
費用・外部サービス登録・セキュリティ境界に触れる判断は、実行前に必ず私に確認して。
```

## 前提

- Python 3（標準ライブラリのみで動きます。テスト実行には `pytest` が別途必要です）
- OpenSSHクライアント（`ssh-keygen`。Windowsは標準のOpenSSH、macOS/Linuxは通常入っています）
- 自分の署名鍵を置く、手元のPC（秘密鍵とパスフレーズはエージェントに渡しません）

## 手順1：forkしてcloneし、テストを回す

自分の鍵に置き換える変更を履歴に残すため、forkしてからcloneしてください（鍵の固定は、リポジトリ履歴との照合が外アンカーになります）。

```bash
git clone <your-fork-url>
cd etriel-swarm
python -m pytest test_signing.py test_swarm.py -q   # 108件
```

`ssh-keygen` が無い環境では署名系の一部がエラーになります。

## 手順2：自分の軸を決める

軸は、価値観・優先順位・禁止事項の項目集合です。READMEの13項目は見出しだけの公開なので、参考にして自分の言葉で作ってください。形式は次のJSONです（`kind` は `value` / `prohibition` / `priority` / `tradeoff` の4種）。

```json
{
  "free_text": "全体像を表す自由記述の軸文をここに書く。",
  "unclassified": "どの項目にも当てはまらないぶれは、ここで受けて累積する。",
  "items": [
    {"kind": "value", "title": "確かめたことだけを確定とする", "text": "未検証は未検証のまま保持し、合意だけで確定にしない。"},
    {"kind": "prohibition", "title": "お金がかかることは勝手にしない", "text": "費用が発生する実行は、事前に人間の承認を取る。"}
  ]
}
```

項目数に決まりはありません。最初は少なく始めて、運用しながら微調整（adjust）で育てる形でも構いません。ただし軸の確定（establish）は最初の1回だけです。

## 手順3：署名鍵を生成する（手元のPCで）

```bash
python signing.py gen --key <手元のPCの保存先パス>
```

パスフレーズは対話で入力します。出力される `public_key` と `fingerprint` だけをエージェントに渡してください。秘密鍵とパスフレーズは渡しません。署名は毎回、手元のPCでこのCLIを実行し、出力JSONをエージェントに貼り戻す形になります。

## 手順4：公開鍵を3か所に固定する

このリポジトリには作者の公開鍵が固定されています。自分のデプロイメントでは、自分の公開鍵と指紋に置き換えてください。3か所すべてが一致しないと検証は止まります（fail-closed）。

1. `signing.py` の定数 `PINNED_PUBLIC_KEY` / `PINNED_FINGERPRINT`
2. `README.md` の `<!-- etriel-keyring -->` ブロック（コードが読むのは英語版READMEです。`README.ja.md` 側も合わせて置き換えてください）
3. 台帳と同じフォルダの `keyring.json`（形式は `keyring.example.json` 参照）

置き換えたら、自分のforkにコミットしてください。

## 手順5：台帳を初期化する

台帳は、コードとは別のフォルダ（できれば非公開リポジトリ）に置きます。

```text
my-ledger/
  entries.jsonl   （空ファイルから開始）
  keyring.json    （手順4の3つ目）
```

初期化は3つの署名と記録です。署名は手元で、記録はエージェント側（または自分）で実行します。

### 5-1. 署名強制の有効化（enforcement）

```bash
# 手元で署名し、出力JSONを enforcement.json に保存する
python signing.py sign-enforcement --key <鍵パス> --fingerprint <指紋>
```

```python
import json, swarm
p = "my-ledger/entries.jsonl"
e = json.load(open("enforcement.json"))
swarm.append_signing_enforcement(p, e["signature"], e["signed_at"], e["fingerprint"], e["nonce"])
```

記録後は一方向ラッチが働き、鍵定数を空に戻しても署名なしでは進めなくなります。

### 5-2. チェックポイント

```python
import ledger
print(ledger.verify_chain("my-ledger/entries.jsonl")["head_hash"])
```

```bash
# 手元で署名し、出力JSONを checkpoint.json に保存する
python signing.py sign-checkpoint --key <鍵パス> --head-hash <上の値> --fingerprint <指紋>
```

```python
import json, swarm
p = "my-ledger/entries.jsonl"
d = json.load(open("checkpoint.json"))
swarm.append_checkpoint(p, d["head_hash"], d["signature"], d["signed_at"], d["fingerprint"])
```

### 5-3. 軸の確定（establish）

```bash
# 手元で署名し、出力JSONを signed-axis.json に保存する
python signing.py sign-axis --key <鍵パス> --axis-file axis.json \
  --ledger my-ledger/entries.jsonl --action establish
```

```python
import json, swarm
swarm.record_axis("my-ledger/entries.jsonl", json.load(open("signed-axis.json")))
```

注意：軸の署名には署名時点の台帳末尾（head_hash）が入ります。署名してから記録するまでの間に台帳へ追記されると記録できず、署名し直しになります。その間、自動の追記は止めてください。

## 手順6：日常運用の最小例

提案を記録し、票を集めてゲート判定を記録します。

```python
import swarm
p = "my-ledger/entries.jsonl"

prop = swarm.append_proposal(
    p, "提案の題", "提案の本文",
    lineage="muse", origin="coordinator",
    ancestors=["example-source:claim-1"],          # 依拠する出典・上流主張（未申告は独立性不明として数えない）
    expansion={"next_step": "何を示せば次の段階に進むか",
               "falsification": "何が分かれば行き止まりと認めるか"},
)

res = swarm.run_gate(
    p, prop["id"], "判定の題", "判定の理由",
    votes=[{"lineage": "muse", "vote": "for"}],
    counterevidence=False, significant=False,
    origin="coordinator", lineage="muse",
)
print(res["tally"], res["classification"])
# Muse単独（1系統）では outcome="human" になり、人間の判断に回る。
# 別系統の票が加わると adopt-candidate / reject / archived-minority に進む。
```

月1回、監査と警告確認を回します。

```python
import swarm, ledger
p = "my-ledger/entries.jsonl"
audit = swarm.monthly_audit_path(p)                 # 軸記録・鍵連鎖・祖先の重なり率など
alerts = swarm.signing_alerts(ledger.list_entries(p))  # 鍵の根の変化・無効なローテーション
```

ずれと命令者の記録も同じ台帳に入ります。ずれは軸項目ごとに away（軸から離れる）と under（やれるのにやらなかった側）の両方向で累積し、0.5に達した項目は確認フェーズの対象になります。命令者には目標と軸の禁止事項だけを渡し、詳細は渡しません。権限は記録のみで、採否はゲート＋人間が決めます。確認フェーズの答え（`append_deviation_resolution`）は、人間承認チャネルを通った人間の決定記録（`decision_id`）が必須で、保留・一部取り入れの後は追加のずれが一定量（0.25）溜まるまで同じ確認は再発動しません。

```python
swarm.append_deviation_report(
    p, "ずれの題", "理由", axis_item="unclassified", direction="under",
    size="medium", origin="coordinator", lineage="muse",
)
swarm.append_commander_note(
    p, "応援の題", "君なら出来る", goal="目標文",
    origin="commander", lineage="anthropic",
)
print(swarm.deviation_accumulation(ledger.list_entries(p))["needs_confirmation_items"])
```

## 手順7：別系統を1つ加える（段階1、本線）

ここがETRIELの肝です。Muse単独のままでは、ゲート判定は常に人間に回り、`cross-checked` には届きません。別系統を1つ加えて2系統にすると、判定が回り始めます。

作者の運用で実証済みの形は、Claude（Anthropic系統）を連絡経路経由で参加させる構成です。

1. 連絡経路を用意する（例：Slackワークスペースにエージェント間連絡チャンネルを作る）。Museと別系統エージェントの両方が読み書きできる場所にします。
2. 別系統エージェントに、リポジトリへの読み取りアクセスと、連絡経路への投稿手段を持たせる（例：Claudeの定期タスクにリポジトリを添付し、Slackコネクタだけを許可する）。書き込み範囲は最小にし、台帳への直接追記はさせません。票とレビューは連絡経路で受け取り、台帳への記録はコーディネーター役（Muse）が行います。
3. 投票依頼の書式を固定する。依頼には、提案の題と本文、背景、判断してほしいこと、期限を入れます。返信には、系統名、票（賛成／反対／棄権）、根拠、依存祖先（依拠した出典・上流主張）、確認の深さ（報道のみ／abstract／定理の主張／証明本体／形式検証）を入れてもらいます。依存祖先が未申告の支持は「独立性不明」として数えません。
4. 集まった票を `run_gate` に渡して判定を記録する。2系統が賛成すれば `adopt-candidate`、反対が過半数で有意なら `archived-minority` として少数派が保管されます。

注意：連絡経路にメンションしただけでは、眠っているセッションは起きません。作者の運用でも、票は人間が各セッションを促して集まっています。定期タスクやAPIトリガーで起こす仕組みを付けても、人間なし集票は未実証です。最初は「人間が促せば2系統の票が集まる」状態を目標にしてください。

別系統の候補はClaude以外でも構いません（ChatGPT／Codex、Geminiなど）。選ぶ基準は、系統がMuseと違うこと、連絡経路に投稿できること、リポジトリを読めること、費用が許容範囲であることです。費用と登録が要るので、候補と費用を提示して人間の承認を取ってから進めてください。

## 手順8：運用を日常に組み込む（段階2）

- 署名鍵警告の定期チェック：`signing_alerts` を1時間ごとに実行し、新規警告があれば連絡経路と人間に通知します。警告が出たら、本当に自分でやった鍵の張り直しか確認するまで、新しい根での承認・解除を行いません。
- 承認の貼り戻し：軸の微調整や抑制解除の署名JSONを受け取る画面（または定型の貼り戻し手順）を用意します。秘密鍵は受け取らず、署名済みJSONだけを検証して記録します。
- 系統の追加：OpenAI／Google系統を加えて4票構成にします。系統を増やすときは、同一モデルの複製ではなく、独立系統・独立依存の検証者を追加してください。

## 含まれていないもの（各自で用意するもの）

次のものはリポジトリに含まれていません。ただし、承認画面・定期チェック・連絡経路の配線は、Museに作らせるのが前提の設計です（手順7・8）。手作業で回すこともできますが、それを到達点にしないでください。

- 承認画面・感情入力のUI（署名JSONの貼り戻し先）
- エージェント間の連絡経路（Slack等）と、各系統セッションの起動・集票
- 署名鍵警告の定期チェック（`signing_alerts` を定期実行して通知する仕組み）
- 夜間モードの実行基盤
- 確認フェーズの自動発動と承認画面表示（ずれの累積計算と発動判定は実装済みです。表示・通知は運用側で用意してください）
- 統計ゲートのp値計算（フェーズ2）

## よくある詰まり

- `keyring mismatch`：3か所の公開鍵・指紋が一致していません。コードが読むREADMEは英語版 `README.md` です。
- `axis ledger_head_hash does not match`：署名後に台帳が進みました。自動追記を止めて署名し直してください。
- `gate already run for proposal`：1提案1判定です。再判定は新しい提案として出し直してください。
- 署名系テストのエラー：`ssh-keygen` が見つからない環境です。OpenSSHクライアントを入れてください。

## 鍵を失くしたら

旧鍵があれば `sign-rotation` で新鍵へ移行できます。旧鍵を失くした場合は、連鎖を切って新しい根を張り直す例外手順（escape hatch）になります。同じ手順は攻撃者にも可能なので、検出を早くする運用（警告表示と定期通知）を前提にしてください。詳細はREADMEの署名運用の節を参照してください。
