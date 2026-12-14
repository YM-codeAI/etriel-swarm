# 月1回監査の手順（ETRIEL 設計書 v5 層5）

確認頻度は月1回（2026-12-09、天音の決定）。監査項目は3点のみ。
材料は台帳から `swarm.monthly_audit_path(path)` で集め、判定は人間が行う。
（`monthly_audit(entries)` を keyring なしで呼ぶとコード定数のみで判定し、
鍵固定後は出所不足で署名が invalid 扱いになる。通常は
`monthly_audit_path` を使う。keyring.json と README も読むため）

## 監査項目
1. **網の変更履歴**：`net_event` のうち `change-attempt`（変更の試行）と
   `approved-change`（承認された変更）。承認なしの変更が成立していないかを見る
2. **W更新の承認記録**：`w_update` の全件について、対応する人間の承認記録
   （`decision`、decision=adopted、decided_by が human で始まる）があるか。
   承認のないW更新が1件でもあれば異常として報告する。
   あわせて署名まわりを見る：`keyring`（configured／consistent／
   sources_present／enforced／downgrade_detected）、
   `w_updates_invalid_signature`（nonce／署名の重複コピーを含む）と
   `w_updates_expired_signature`（期限切れ。署名不一致とは分けて出す）、
   `suppression_releases` と `checkpoints` の署名状態、
   `signing_enforcements_invalid`、`enforcement_without_checkpoint`
   （enforcement 直後の署名済みチェックポイントが無い）、
   `suppression_id_updates`（|E|>=85 記録で suppression_id が更新された
   回数。解除署名の無効化妨害の繰り返しを見る）と
   `suppression_id_update_details`（更新が起きた各 emotion 記録の
   id／ts／value／source／channel／previous_suppression_id。書き手まで
   追える形）、`signed_at_ts_skew`（signed_at が台帳 ts より未来で
   許容5分超の記録。append 側で弾かれるはずなので1件でも出たら異常。
   decision／checkpoint／signing_enforcement と signed_at を持つ
   emotion が対象で、skew_seconds は signed_at - ts）、
   `signed_at_late_append`（signed_at が過去向きで、有効期間の半分以上、
   または絶対値の上限＝承認24時間・解除1時間を超えてから追記された
   記録。期限内の通常の貼り戻しは出ない。これは要確認の一覧で、
   invalid 扱いにはしない）。
   `downgrade_detected` が true
   （enforcement 記録があるのに鍵定数が空）は異常として報告する。
   あわせて、天音が手元に残した署名CLIの「署名記録（手元に残す用）」
   1行の一覧と台帳を突き合わせ、署名したのに台帳に無い記録
   （rejected の未追記など）が無いかを見る。署名の既定有効期限は
   承認2日・抑制解除1時間（--expires-at／--valid-days で上書き可）で、
   有効期間の上限は検証側で承認7日・抑制解除24時間（上限超えは
   署名が本物でも invalid、nonce も消費しない）。
   signed_at が現在より未来でも5分以内は時計ずれとして許容される
   （5分超の未来は拒否。監査は向きで分け、未来向き5分超だけを
   signed_at_ts_skew に、過去向きは有効期間の半分超の遅い追記だけを
   signed_at_late_append に列挙する（半分の基準に加え、承認24時間・
   解除1時間の絶対値上限も併用する。有効期間を長く取るほど遅い追記が
   目立たなくなるのを防ぐため。late_append は要確認の一覧で invalid
   扱いにはしない）。なお監査の「ts＋5分」は追記時刻が
   基準で、append 側の「現在＋5分」（検証時刻が基準）とは基準が違う。
   追記直後なら一致する）。署名記録1行には payload_hash・
   結びつき先・鍵の fingerprint が入り、--record-file で手元のファイルへ
   追記できる（事前確認は実際に追記モードで開いて行い、署名後の
   書き込みが失敗しても署名JSONは出して終了コードを0以外にする。
   追記後は flush と fsync を行う）
3. **夜間モードの承認漏れ**：`night_report` の `missed_approvals` の合計。
   承認が必要だったのに承認なしに進んだケースの件数

## 補足：ref_scope 必須化の切り替え
署名つき承認は `ref_scope="ledger"` の decision だけが有効になる。
ref_scope の必須化は enforcement 有効化と同一切り替えにまとめる：
先に waiting-ui 側が w_proposal への decision に常に
`ref_scope="ledger"`（と署名フィールド）を記録するよう追随させて
動作確認し、そのうえで enforcement を記録して同時に切り替える。
UI の追随前に台帳側だけ必須化しない。

## 手順
1. 台帳（ai-mrs-ledger entries.jsonl）を読み、`monthly_audit_path` で材料を集める
2. 3項目を1画面にまとめて天音へ報告する（異常があれば先頭に明示）
3. 報告したことを台帳に記録する（kind="note"、タイトルに監査の年月）
