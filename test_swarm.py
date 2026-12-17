# ETRIEL スウォーム本体（層1票集約・層3思想ゲート）のテスト
import pytest

from swarm import tally_votes, classify_outcome


# 4系統が全員賛成なら実効4票で採択候補になることを確認する
def test_tally_unanimous_for():
    # 4系統の票
    votes = [
        {"lineage": "muse", "vote": "for"},
        {"lineage": "anthropic", "vote": "for"},
        {"lineage": "openai", "vote": "for"},
        {"lineage": "google", "vote": "for"},
    ]
    result = tally_votes(votes)
    assert result["for"] == 4.0
    assert result["against"] == 0.0
    assert result["agreement"] == 1.0
    assert result["outcome"] == "adopt-candidate"


# 同一系統の複数票は1票にまとまり、割れたら比例配分されることを確認する（ルールC）
def test_tally_same_lineage_combined_proportionally():
    # anthropic が2対1で割れ、他は賛成2・反対1
    votes = [
        {"lineage": "muse", "vote": "for"},
        {"lineage": "anthropic", "vote": "for"},
        {"lineage": "anthropic", "vote": "for"},
        {"lineage": "anthropic", "vote": "against"},
        {"lineage": "openai", "vote": "for"},
        {"lineage": "google", "vote": "against"},
    ]
    result = tally_votes(votes)
    # anthropic は賛成 2/3・反対 1/3 として数える
    assert result["for"] == pytest.approx(1 + 2 / 3 + 1)
    assert result["against"] == pytest.approx(1 / 3 + 1)
    assert result["outcome"] == "adopt-candidate"


# 2対2の同点は人間に回ることを確認する
def test_tally_tie_goes_to_human():
    votes = [
        {"lineage": "muse", "vote": "for"},
        {"lineage": "anthropic", "vote": "for"},
        {"lineage": "openai", "vote": "against"},
        {"lineage": "google", "vote": "against"},
    ]
    result = tally_votes(votes)
    assert result["outcome"] == "human"
    assert classify_outcome(result, significant=True) == "human"


# 棄権した系統は実効票数に入らないことを確認する
def test_tally_abstain_lineage_excluded():
    votes = [
        {"lineage": "muse", "vote": "for"},
        {"lineage": "anthropic", "vote": "for"},
        {"lineage": "openai", "vote": "against"},
        {"lineage": "google", "vote": "abstain"},
    ]
    result = tally_votes(votes)
    assert result["abstain_lineages"] == 1
    assert result["for"] == 2.0
    assert result["outcome"] == "adopt-candidate"


# 有効票が無い場合は no-votes になることを確認する
def test_tally_no_votes():
    result = tally_votes([{"lineage": "muse", "vote": "abstain"}])
    assert result["outcome"] == "no-votes"
    assert result["agreement"] is None


# 不採用でも有意なら archived-minority、有意でなければ rejected になることを確認する
def test_classify_rejected_significant_goes_to_minority():
    votes = [
        {"lineage": "muse", "vote": "against"},
        {"lineage": "anthropic", "vote": "against"},
        {"lineage": "openai", "vote": "against"},
        {"lineage": "google", "vote": "for"},
    ]
    result = tally_votes(votes)
    assert result["outcome"] == "reject"
    assert classify_outcome(result, significant=True) == "archived-minority"
    assert classify_outcome(result, significant=False) == "rejected"


# 不正な票は ValueError になることを確認する
def test_tally_rejects_invalid():
    with pytest.raises(ValueError):
        tally_votes([{"lineage": "muse", "vote": "yes"}])
    with pytest.raises(ValueError):
        tally_votes([{"lineage": "", "vote": "for"}])


import ledger
from swarm import append_proposal, append_w_proposal, append_w_update


# W更新提案を追記すると、方向と eta が保存されることを確認する
def test_append_w_proposal_stores_fields(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    entry = append_w_proposal(path, "W更新提案", "本文", direction="検証を厚くする方向", eta=0.1)
    assert entry["kind"] == "w_proposal"
    assert entry["direction"] == "検証を厚くする方向"
    assert entry["eta"] == 0.1


# 人間の承認記録が無い W 更新は書き込めないことを確認する（承認ゲートは書き込み経路に置く）
def test_w_update_blocked_without_human_approval(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    proposal = append_w_proposal(path, "W更新提案", "本文", direction="方向", eta=0.1)

    # 承認記録が無い状態では弾かれ、何も書かれない
    with pytest.raises(ValueError):
        append_w_update(path, proposal["id"], "W更新", "本文")
    assert [e["kind"] for e in ledger.list_entries(path)] == ["w_proposal"]

    # AI のみの採否記録では承認にならない
    ledger.append_decision(
        path, proposal["id"], "採否", "",
        decision="adopted",
        votes=[{"lineage": "muse", "vote": "for"}],
        counterevidence=False,
        decided_by="swarm",
    )
    with pytest.raises(ValueError):
        append_w_update(path, proposal["id"], "W更新", "本文")

    # 人間の承認記録があれば書き込める
    ledger.append_decision(
        path, proposal["id"], "採否", "",
        decision="adopted",
        votes=[{"lineage": "muse", "vote": "for"}],
        counterevidence=False,
        decided_by="human:天音",
        approval_channel="waiting-ui",
    )
    update = append_w_update(path, proposal["id"], "W更新", "本文")
    assert update["kind"] == "w_update"
    assert update["ref"] == proposal["id"]


# 存在しない提案への W 更新は弾かれることを確認する
def test_w_update_rejects_unknown_proposal(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    with pytest.raises(ValueError):
        append_w_update(path, "no-such-id", "W更新", "本文")


from swarm import run_gate, list_archived_minority


# ゲート判定が台帳に記録され、採択候補では少数派保管が起きないことを確認する
def test_run_gate_adopt_candidate(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    proposal = append_proposal(path, "提案A", "本文", lineage="muse", origin="coordinator")
    result = run_gate(
        path, proposal["id"], "提案A", "本文",
        votes=[
            {"lineage": "muse", "vote": "for"},
            {"lineage": "anthropic", "vote": "for"},
            {"lineage": "openai", "vote": "for"},
            {"lineage": "google", "vote": "against"},
        ],
        counterevidence=True,
        significant=True,
        origin="coordinator",
        lineage="muse",
    )
    assert result["classification"] == "adopt-candidate"
    assert result["minority_entry"] is None
    # 記録されたゲート判定
    entries = ledger.list_entries(path)
    assert entries[-1]["kind"] == "gate_result"
    assert entries[-1]["agreement"] == 0.75
    assert entries[-1]["counterevidence"] is True


# 不採用でも有意な提案は archived-minority として保管され、一覧に出ることを確認する
def test_run_gate_archived_minority(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    proposal = append_proposal(path, "提案B", "本文", lineage="anthropic", origin="executor-b")
    result = run_gate(
        path, proposal["id"], "提案B", "本文",
        votes=[
            {"lineage": "muse", "vote": "against"},
            {"lineage": "anthropic", "vote": "against"},
            {"lineage": "openai", "vote": "against"},
            {"lineage": "google", "vote": "for"},
        ],
        counterevidence=False,
        significant=True,
        origin="executor-b",
        lineage="anthropic",
    )
    assert result["classification"] == "archived-minority"
    assert result["minority_entry"]["state"] == "archived-minority"
    assert result["minority_entry"]["depends_on"] == [proposal["id"]]
    # 保管一覧に出る
    archived = list_archived_minority(ledger.list_entries(path))
    assert [e["title"] for e in archived] == ["提案B"]


# 同点は人間に回り、少数派保管も起きないことを確認する
def test_run_gate_tie_to_human(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    proposal = append_proposal(path, "提案C", "本文", lineage="anthropic", origin="executor-c")
    result = run_gate(
        path, proposal["id"], "提案C", "本文",
        votes=[
            {"lineage": "muse", "vote": "for"},
            {"lineage": "anthropic", "vote": "for"},
            {"lineage": "openai", "vote": "against"},
            {"lineage": "google", "vote": "against"},
        ],
        counterevidence=False,
        significant=True,
        origin="executor-c",
        lineage="anthropic",
    )
    assert result["classification"] == "human"
    assert result["minority_entry"] is None


from swarm import reexamine_minority


# 再検定で状態が変わると保管一覧から外れ、旧記録は残ることを確認する
def test_reexamine_minority_changes_state(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    ledger.append_knowledge(
        path, "提案B", "本文",
        state="archived-minority", depth="statement",
        depends_on=["proposal-2"], origin="executor-b", lineage="anthropic",
    )
    entry = reexamine_minority(
        path, "提案B", "環境変化のため再検定し、相互支持が得られた",
        new_state="cross-checked", origin="coordinator", lineage="muse",
        depends_on=["proposal-2"],
    )
    assert entry["state"] == "cross-checked"
    # 保管一覧からは外れるが、記録自体は2件とも残る
    entries = ledger.list_entries(path)
    assert list_archived_minority(entries) == []
    assert len([e for e in entries if e["kind"] == "knowledge"]) == 2


# 保管されていない項目の再検定は弾かれることを確認する
def test_reexamine_minority_rejects_unknown(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    with pytest.raises(ValueError):
        reexamine_minority(
            path, "無い項目", "本文",
            new_state="open", origin="coordinator", lineage="muse", depends_on=[],
        )


from swarm import append_emotion, emotion_state


# 感情入力が記録され、範囲外は弾かれることを確認する
def test_append_emotion(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    entry = append_emotion(path, "感情入力", "", value=-30)
    assert entry["kind"] == "emotion"
    assert entry["value"] == -30.0
    with pytest.raises(ValueError):
        append_emotion(path, "感情入力", "", value=101)


# 生存域の判定と α の変調、低側警告を確認する
def test_emotion_state_thresholds():
    assert emotion_state(0) == {"state": "normal", "alpha": 0.05, "low_side_warning": False}
    assert emotion_state(65)["alpha"] == 0.01
    assert emotion_state(76)["alpha"] == 0.001
    assert emotion_state(82)["state"] == "warning"
    assert emotion_state(85)["state"] == "suppressed"
    # 低側警告は E < -80
    assert emotion_state(-82)["low_side_warning"] is True
    assert emotion_state(-80)["low_side_warning"] is False
    # 抑制の解除は |E| ≤ 70 まで戻ったとき（ヒステリシス）
    assert emotion_state(75, previous="suppressed")["state"] == "suppressed"
    assert emotion_state(70, previous="suppressed")["state"] == "normal"


from swarm import monthly_audit


# 月1回監査の材料（網の変更履歴／W更新の承認記録／夜間モードの承認漏れ）が集まることを確認する
def test_monthly_audit(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    ledger.append_net_event(path, "網の変更試行", "", category="cost", action="change-attempt")
    ledger.append_net_event(path, "網の発動", "", category="external", action="held")
    proposal = append_w_proposal(path, "W更新提案", "", direction="方向", eta=0.1)
    ledger.append_decision(
        path, proposal["id"], "採否", "",
        decision="adopted",
        votes=[{"lineage": "muse", "vote": "for"}],
        counterevidence=False,
        decided_by="human:天音",
        approval_channel="waiting-ui",
    )
    append_w_update(path, proposal["id"], "W更新", "")
    ledger.append_night_report(
        path, "plan-1", "朝の例外報告", "",
        done=[], waiting=[], disagreed=[],
        unexpected_stops=2, missed_approvals=1,
    )

    audit = monthly_audit(ledger.list_entries(path))
    # ①変更試行だけが変更履歴に入る（保留は入らない）
    assert len(audit["net_changes"]) == 1
    # ②W更新には承認記録がある
    assert len(audit["w_updates"]) == 1
    assert audit["w_updates_without_approval"] == []
    # ③承認漏れの合計
    assert audit["night_missed_approvals_total"] == 1
    assert audit["night_reports"] == 1


from swarm import append_proposal


# 提案が系統・出自つきで記録されることを確認する
def test_append_proposal(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    entry = append_proposal(path, "提案X", "本文", lineage="muse", origin="coordinator")
    assert entry["kind"] == "knowledge"
    assert entry["state"] == "open"
    assert entry["lineage"] == "muse"
    with pytest.raises(ValueError):
        append_proposal(path, "提案Y", "本文", lineage="", origin="coordinator")


# レビュー01 A1：汎用 append_entry では w_update / decision を直接書けないこと、
# 来歴チャネルの無い「human」採否は承認として数えないことを確認する
def test_w_update_approval_requires_human_channel(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    proposal = append_w_proposal(path, "W更新提案", "本文", direction="方向", eta=0.1)

    # 汎用経路での直接書き込みは弾かれる
    with pytest.raises(ValueError):
        ledger.append_entry(path, "w_update", "W更新", "本文", ref=proposal["id"])
    with pytest.raises(ValueError):
        ledger.append_entry(path, "decision", "採否", "", ref=proposal["id"], decision="adopted", decided_by="human:天音")

    # decided_by が human でも、承認チャネルが無ければ承認にならない
    ledger.append_decision(
        path, proposal["id"], "採否", "",
        decision="adopted",
        votes=[{"lineage": "muse", "vote": "for"}],
        counterevidence=False,
        decided_by="human:天音",
    )
    with pytest.raises(ValueError):
        append_w_update(path, proposal["id"], "W更新", "本文")


# レビュー01 A2：承認の取り消しが効き、1回の承認で複数回更新できないことを確認する
def test_w_update_revocation_and_single_use(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    proposal = append_w_proposal(path, "W更新提案", "本文", direction="方向", eta=0.1)

    def human_decision(decision):
        return ledger.append_decision(
            path, proposal["id"], "採否", "",
            decision=decision,
            votes=[{"lineage": "muse", "vote": "for"}],
            counterevidence=False,
            decided_by="human:天音",
            approval_channel="waiting-ui",
        )

    # 承認後に取り消されると更新できない
    human_decision("adopted")
    human_decision("rejected")
    with pytest.raises(ValueError):
        append_w_update(path, proposal["id"], "W更新", "本文")

    # 再承認すれば1回だけ更新でき、同じ承認の再利用は弾かれる
    approval = human_decision("adopted")
    update = append_w_update(path, proposal["id"], "W更新", "本文")
    assert update["approval_id"] == approval["id"]
    with pytest.raises(ValueError):
        append_w_update(path, proposal["id"], "W更新", "本文")


# レビュー01 A3：層4の抑制中はゲート判定と W 更新が拒否され、
# 解除（|E|<=70）後は再び通ることを確認する
def test_layer4_suppression_blocks_gate_and_w_update(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    proposal = append_w_proposal(path, "W更新提案", "本文", direction="方向", eta=0.1)
    ledger.append_decision(
        path, proposal["id"], "採否", "",
        decision="adopted",
        votes=[{"lineage": "muse", "vote": "for"}],
        counterevidence=False,
        decided_by="human:天音",
        approval_channel="waiting-ui",
    )

    # 抑制域（85以上）に入ると両方とも拒否される
    append_emotion(path, "感情入力", "", value=90)
    with pytest.raises(ValueError):
        append_w_update(path, proposal["id"], "W更新", "本文")
    with pytest.raises(ValueError):
        run_gate(
            path, proposal["id"], "ゲート判定", "",
            votes=[{"lineage": "muse", "vote": "for"}],
            counterevidence=False, significant=False,
            origin="test", lineage="muse",
        )

    # 75ではヒステリシスで抑制が維持される
    append_emotion(path, "感情入力", "", value=75)
    with pytest.raises(ValueError):
        append_w_update(path, proposal["id"], "W更新", "本文")

    # 70以下で解除され、更新できる（解除は人間経路から）
    append_emotion(path, "感情入力", "", value=70, channel="waiting-ui")
    update = append_w_update(path, proposal["id"], "W更新", "本文")
    assert update["kind"] == "w_update"


# レビュー01 B1・B2・B3：系統名の正規化、クォーラム、票0件の行き先を確認する
def test_tally_lineage_normalization_and_quorum():
    # 表記ゆれは同一系統として1票にまとまる
    result = tally_votes([
        {"lineage": "Anthropic", "vote": "for"},
        {"lineage": "anthropic", "vote": "for"},
        {"lineage": "muse", "vote": "against"},
    ])
    assert result["for"] == 1.0
    assert result["against"] == 1.0
    assert result["outcome"] == "human"
    # 1系統だけでは採択候補にならない（クォーラム未満は人間へ）
    result = tally_votes([{"lineage": "muse", "vote": "for"}])
    assert result["outcome"] == "human"
    # 票0件＋有意でも少数派保管にはならない
    assert classify_outcome(tally_votes([]), significant=True) == "human"
    # クォーラムに数えるのは棄権を除き賛否を出した系統のみ
    # （賛成1系統＋棄権1系統ではクォーラム未満で人間へ）
    result = tally_votes([
        {"lineage": "muse", "vote": "for"},
        {"lineage": "anthropic", "vote": "abstain"},
    ])
    assert result["abstain_lineages"] == 1
    assert result["outcome"] == "human"
    # 2系統が1対1で割れたら人間へ（有意でも少数派保管にしない）
    result = tally_votes([
        {"lineage": "muse", "vote": "for"},
        {"lineage": "anthropic", "vote": "against"},
    ])
    assert result["for"] == 1.0
    assert result["against"] == 1.0
    assert result["outcome"] == "human"
    assert classify_outcome(result, significant=True) == "human"


# レビュー01 A4・A5・B6：eta 上限、proved の証跡必須、感情入力の検査を確認する
def test_eta_cap_proved_evidence_and_emotion_validation(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    with pytest.raises(ValueError):
        append_w_proposal(path, "W更新提案", "", direction="方向", eta=1000)
    with pytest.raises(ValueError):
        ledger.append_knowledge(
            path, "知識", "", state="proved", depth="formal",
            depends_on=[], origin="coordinator", lineage="muse",
        )
    entry = ledger.append_knowledge(
        path, "知識", "", state="proved", depth="formal",
        depends_on=[], origin="coordinator", lineage="muse",
        verifier_ref="lean:small_lemma_unconditional",
    )
    assert entry["verifier_ref"] == "lean:small_lemma_unconditional"
    with pytest.raises(ValueError):
        emotion_state(float("nan"))
    with pytest.raises(ValueError):
        emotion_state(0, previous="supressed")


# レビュー01 A3補足：感情記録が0件のときは抑制なしで通ることを固定する
def test_no_emotion_record_means_not_suppressed(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    proposal = append_proposal(path, "提案", "本文", lineage="muse", origin="coordinator")
    result = run_gate(
        path, proposal["id"], "提案", "本文",
        votes=[{"lineage": "muse", "vote": "for"}, {"lineage": "anthropic", "vote": "for"}],
        counterevidence=False, significant=False, origin="coordinator", lineage="muse",
    )
    assert result["classification"] == "adopt-candidate"


# 再レビュー1・5：感情記録は汎用経路で書けず、抑制の解除は人間経路のみ。
# 文字列の感情値は黙って読み飛ばされず、原因の記録を名指しして止まる
def test_emotion_protected_and_release_requires_human_channel(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    with pytest.raises(ValueError):
        ledger.append_entry(path, "emotion", "感情入力", "", value=0)
    with pytest.raises(ValueError):
        ledger.append_entry(path, "net_event", "網", "", category="cost", action="approved-change")
    with pytest.raises(ValueError):
        ledger.append_entry(path, "Decision", "採否", "")

    append_emotion(path, "感情入力", "", value=90)
    # 人間経路なしの解除は弾かれ、何も書かれない
    with pytest.raises(ValueError):
        append_emotion(path, "感情入力", "", value=0)
    assert len(ledger.list_entries(path)) == 1
    # 人間経路（承認待ち画面）からの解除は通る
    entry = append_emotion(path, "感情入力", "", value=70, channel="waiting-ui")
    assert entry["channel"] == "waiting-ui"

    # 文字列の感情値が台帳に混ざると、読み取りで止まる（抑制が黙って外れない）
    bad = tmp_path / "bad.jsonl"
    ledger._append_entry_unchecked(bad, "emotion", "感情入力", "", value="90")
    proposal = append_proposal(bad, "提案", "本文", lineage="muse", origin="coordinator")
    with pytest.raises(ValueError):
        run_gate(
            bad, proposal["id"], "提案", "本文",
            votes=[{"lineage": "muse", "vote": "for"}, {"lineage": "anthropic", "vote": "for"}],
            counterevidence=False, significant=False, origin="coordinator", lineage="muse",
        )


# 再レビュー2・3・4・6：W更新の中身は提案に固定され、旧形式の更新は
# 新しい承認を塞がず、期限切れ承認は使えず、extra の衝突は ValueError
def test_w_update_bound_to_proposal_legacy_and_expiry(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    proposal = append_w_proposal(path, "W更新提案", "提案本文", direction="方向A", eta=0.05)

    def human_decision():
        return ledger.append_decision(
            path, proposal["id"], "採否", "",
            decision="adopted",
            votes=[{"lineage": "muse", "vote": "for"}],
            counterevidence=False,
            decided_by="human:天音",
            approval_channel="waiting-ui",
        )

    # 旧形式（approval_id 無し）の更新が先にある状態でも、新しい承認は使える
    ledger._append_entry_unchecked(path, "w_update", "旧更新", "", ref=proposal["id"])
    human_decision()
    # 呼び出し側が違う中身を渡しても、記録されるのは提案の中身
    update = append_w_update(path, proposal["id"], "別の題", "別の本文")
    assert update["title"] == "W更新提案"
    assert update["body"] == "提案本文"
    assert update["direction"] == "方向A"
    assert update["eta"] == 0.05
    assert len(update["proposal_hash"]) == 64
    # extra に ref / approval_id を入れても TypeError ではなく ValueError
    with pytest.raises(ValueError):
        append_w_update(path, proposal["id"], "W更新", "", approval_id="x")

    # 期限切れ（31日前）の承認は使えない
    old_path = tmp_path / "old.jsonl"
    old_proposal = append_w_proposal(old_path, "W更新提案", "本文", direction="方向", eta=0.1)
    approval = ledger.append_decision(
        old_path, old_proposal["id"], "採否", "",
        decision="adopted",
        votes=[{"lineage": "muse", "vote": "for"}],
        counterevidence=False,
        decided_by="human:天音",
        approval_channel="waiting-ui",
    )
    # 台帳を書き換えて承認を31日前にする（期限判定の材料作り）
    import json as _json
    from datetime import datetime, timedelta, timezone as _tz
    lines = []
    for e in ledger.list_entries(old_path):
        if e["id"] == approval["id"]:
            e["ts"] = (datetime.now(_tz.utc) - timedelta(days=31)).isoformat()
        lines.append(_json.dumps(e, ensure_ascii=False))
    old_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(ValueError):
        append_w_update(old_path, old_proposal["id"], "W更新", "本文")


# レビュー01 B7：壊れた台帳行は行番号を名指しして止まる（fail-closed）ことを確認する
def test_list_entries_fails_closed_on_corrupt_line(tmp_path):
    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"
    ledger.append_entry(path, "note", "正常", "")
    with path.open("a", encoding="utf-8") as f:
        f.write("{壊れた行\n")
    with pytest.raises(ValueError):
        ledger.list_entries(path)


# レビュー01 B8：複数スレッドから同時追記しても行が混ざらないことを確認する
def test_concurrent_appends_do_not_interleave(tmp_path):
    import threading

    # テスト用の台帳ファイルのパス
    path = tmp_path / "ledger.jsonl"

    def writer(n):
        for i in range(20):
            ledger.append_entry(path, "note", f"t{n}-{i}", "x" * 200)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    entries = ledger.list_entries(path)
    assert len(entries) == 100
    assert len({e["title"] for e in entries}) == 100


# 再レビュー（2026-12-12 レビュアー役エージェント）1・2・3：extra は note のみ、再承認は
# 「もう一歩進める」意味で承認ごとに1件、eta は w_update 側でも上限を再確認する
def test_w_update_extra_allowlist_reapproval_and_eta_recheck(tmp_path):
    path = tmp_path / "ledger.jsonl"
    proposal = append_w_proposal(path, "W更新提案", "本文", direction="方向", eta=0.05)

    def human_decision():
        return ledger.append_decision(
            path, proposal["id"], "採否", "",
            decision="adopted",
            votes=[{"lineage": "muse", "vote": "for"}],
            counterevidence=False,
            decided_by="human:天音",
            approval_channel="waiting-ui",
        )

    human_decision()
    # 任意フィールド（delta 等）は入らない。note だけは通る
    with pytest.raises(ValueError):
        append_w_update(path, proposal["id"], "W更新", "", delta=1.0)
    first = append_w_update(path, proposal["id"], "W更新", "", note="1歩目")
    assert first["note"] == "1歩目"
    # 同じ承認では2件目を書けない。再承認すれば「もう一歩」として書ける
    with pytest.raises(ValueError):
        append_w_update(path, proposal["id"], "W更新", "")
    human_decision()
    second = append_w_update(path, proposal["id"], "W更新", "")
    assert second["approval_id"] != first["approval_id"]

    # eta が上限を超える提案（旧形式・直接追記を想定）は w_update 側で止まる
    bad = ledger._append_entry_unchecked(
        path, "w_proposal", "旧提案", "", direction="方向", eta=0.5
    )
    ledger.append_decision(
        path, bad["id"], "採否", "",
        decision="adopted",
        votes=[{"lineage": "muse", "vote": "for"}],
        counterevidence=False,
        decided_by="human:天音",
        approval_channel="waiting-ui",
    )
    with pytest.raises(ValueError):
        append_w_update(path, bad["id"], "W更新", "")


# B8 の続き（判定の原子性）：同じ承認への同時 append_w_update は1件だけ通る
def test_concurrent_w_update_single_approval_used_once(tmp_path):
    import threading

    path = tmp_path / "ledger.jsonl"
    proposal = append_w_proposal(path, "W更新提案", "本文", direction="方向", eta=0.05)
    ledger.append_decision(
        path, proposal["id"], "採否", "",
        decision="adopted",
        votes=[{"lineage": "muse", "vote": "for"}],
        counterevidence=False,
        decided_by="human:天音",
        approval_channel="waiting-ui",
    )
    # 成功・失敗の記録
    results = []

    def attempt():
        try:
            append_w_update(path, proposal["id"], "W更新", "")
            results.append("ok")
        except ValueError:
            results.append("rejected")

    threads = [threading.Thread(target=attempt) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 1
    assert results.count("rejected") == 4


# ハッシュチェーン：prev_hash が直前行のバイト列に連なり、改ざんを検出できる
def test_hash_chain_links_and_tamper_detection(tmp_path):
    import hashlib

    import ledger

    path = tmp_path / "ledger.jsonl"
    first = ledger.append_entry(path, "note", "1件目", "")
    second = ledger.append_entry(path, "note", "2件目", "")
    assert first["prev_hash"] == ledger.GENESIS_HASH
    raw_lines = [ln for ln in path.read_bytes().splitlines() if ln.strip()]
    assert second["prev_hash"] == hashlib.sha256(raw_lines[0]).hexdigest()
    result = ledger.verify_chain(path)
    assert result["ok"] and result["checked"] == 2 and result["legacy_lines"] == 0
    assert result["head_hash"] == hashlib.sha256(raw_lines[1]).hexdigest()
    # prev_hash は extra で偽れない
    with pytest.raises(ValueError):
        ledger.append_entry(path, "note", "偽装", "", prev_hash="0" * 64)
    # 1件目の本文を書き換えると、2件目の prev_hash と合わなくなる
    tampered = raw_lines[0].replace("1件目".encode("utf-8"), "改ざん".encode("utf-8"))
    path.write_bytes(tampered + b"\n" + raw_lines[1] + b"\n")
    result = ledger.verify_chain(path)
    assert not result["ok"] and result["broken"] == [2]


# ハッシュチェーン移行：チェーン導入前の台帳は移行記録で全体を固定してから始める
def test_hash_chain_migration_for_legacy_ledger(tmp_path):
    import hashlib
    import json

    import ledger

    path = tmp_path / "ledger.jsonl"
    legacy = json.dumps({"id": "old1", "kind": "note", "title": "旧", "body": ""}, ensure_ascii=False)
    path.write_text(legacy + "\n", encoding="utf-8")
    legacy_bytes = path.read_bytes()
    migration = ledger.append_chain_migration(path)
    assert migration["legacy_lines"] == 1
    assert migration["legacy_file_sha256"] == hashlib.sha256(legacy_bytes).hexdigest()
    ledger.append_entry(path, "note", "移行後", "")
    result = ledger.verify_chain(path)
    assert result["ok"] and result["legacy_lines"] == 1 and result["checked"] == 2
    # 既にチェーンが始まっていれば移行は二度できない
    with pytest.raises(ValueError):
        ledger.append_chain_migration(path)
    # 汎用経路では移行記録を書けない
    with pytest.raises(ValueError):
        ledger.append_entry(path, "chain_migration", "偽装", "")


# ロックの再入：locked の中から locked を取る関数を呼んでもデッドロックしない
def test_nested_locked_reentrant(tmp_path):
    import ledger

    path = tmp_path / "ledger.jsonl"
    with ledger.locked(path):
        with ledger.locked(path):
            ledger.append_entry(path, "note", "入れ子", "")
    assert len(ledger.list_entries(path)) == 1
    assert ledger.verify_chain(path)["ok"]


# ロック機構が無い環境ではロック無しで進まず止まる（fail-closed）
def test_locked_fail_closed_without_lock_mechanism(tmp_path, monkeypatch):
    import sys

    import ledger

    # msvcrt／fcntl の import を両方失敗させる
    monkeypatch.setitem(sys.modules, "msvcrt", None)
    monkeypatch.setitem(sys.modules, "fcntl", None)
    path = tmp_path / "ledger.jsonl"
    with pytest.raises(RuntimeError):
        with ledger.locked(path):
            pass


# ロック解放の失敗で本体の例外を隠さない
def test_locked_release_failure_does_not_mask_body_error(tmp_path, monkeypatch):
    import ledger

    # 解放時に必ず失敗するロック取得に差し替える
    def failing_release():
        raise OSError("release failed")

    monkeypatch.setattr(
        ledger, "_acquire_file_lock", lambda handle, lock_path: failing_release
    )
    path = tmp_path / "ledger.jsonl"
    # 本体が正常なら解放失敗は握りつぶされる
    with ledger.locked(path):
        pass
    # 本体の例外は解放失敗に隠されず、そのまま出る
    with pytest.raises(ValueError, match="body error"):
        with ledger.locked(path):
            raise ValueError("body error")


# 再レビュー（2026-12-12 16:40）1：移行前の旧行の書き換えを verify_chain が検出する
def test_verify_chain_detects_legacy_tamper_and_unmigrated(tmp_path):
    import json

    import ledger

    path = tmp_path / "ledger.jsonl"
    old1 = json.dumps({"id": "old1", "kind": "note", "title": "旧1", "body": ""}, ensure_ascii=False)
    old2 = json.dumps({"id": "old2", "kind": "note", "title": "旧2", "body": ""}, ensure_ascii=False)
    path.write_text(old1 + "\n" + old2 + "\n", encoding="utf-8")
    # 未移行：ok でも chain_started=False で区別できる
    result = ledger.verify_chain(path)
    assert result["ok"] and result["checked"] == 0
    assert result["chain_started"] is False and result["legacy_verified"] is None
    ledger.append_chain_migration(path)
    result = ledger.verify_chain(path)
    assert result["ok"] and result["chain_started"] is True and result["legacy_verified"] is True
    # 最後でない旧行を書き換えると移行記録の照合で検出される
    tampered = path.read_bytes().replace("旧1".encode("utf-8"), "改ざん".encode("utf-8"))
    path.write_bytes(tampered)
    result = ledger.verify_chain(path)
    assert not result["ok"] and result["legacy_verified"] is False
    assert result["broken"] == [3]


# 再レビュー2：監査は別 ref の承認・使い回し・取り消しを承認として数えない
def test_monthly_audit_recomputes_approval_conditions(tmp_path):
    from swarm import monthly_audit, monthly_audit_path

    path = tmp_path / "ledger.jsonl"
    p1 = append_w_proposal(path, "提案1", "", direction="方向", eta=0.1)
    p2 = append_w_proposal(path, "提案2", "", direction="方向", eta=0.1)
    approval = ledger.append_decision(
        path, p1["id"], "採否", "", decision="adopted",
        votes=[{"lineage": "muse", "vote": "for"}], counterevidence=False,
        decided_by="human:天音", approval_channel="waiting-ui",
    )
    # 直接追記を模す：別 ref（p2）の更新が p1 の承認を指す
    ledger._append_entry_unchecked(
        path, "w_update", "偽", "", ref=p2["id"], approval_id=approval["id"],
        proposal_hash="x", direction="方向", eta=0.5,
    )
    # 正規の更新のあと、同じ承認をもう一度使う
    append_w_update(path, p1["id"], "W更新", "")
    ledger._append_entry_unchecked(
        path, "w_update", "使い回し", "", ref=p1["id"], approval_id=approval["id"],
        direction="方向", eta=0.1,
    )
    # 旧形式（approval_id／proposal_hash 無し）と不正な夜間報告
    ledger._append_entry_unchecked(path, "w_update", "旧形式", "", ref=p1["id"], eta=0.1)
    ledger._append_entry_unchecked(
        path, "night_report", "夜間", "", missed_approvals=-3,
    )
    audit = monthly_audit_path(path)
    assert audit["chain"]["chain_started"] is True
    by_title = {w["id"]: w for w in audit["w_updates"]}
    assert len(audit["w_updates_without_approval"]) == 3
    assert len(audit["w_updates_with_bad_proposal_hash"]) == 1
    assert len(audit["w_updates_without_proposal_hash"]) == 2
    assert len(audit["w_updates_legacy"]) == 1
    assert len(audit["w_updates_with_bad_eta"]) == 1
    assert audit["night_missed_approvals_total"] == 0
    assert len(audit["night_reports_with_invalid_missed_approvals"]) == 1
    assert by_title  # id で引ける形であること


# 再レビュー3・4・5：run_gate は提案 kind 以外・再実行・途中失敗で半端な記録を残さない
def test_run_gate_proposal_kind_single_run_and_no_partial(tmp_path):
    from swarm import append_emotion, run_gate

    path = tmp_path / "ledger.jsonl"
    emotion = append_emotion(path, "感情", "", value=10)
    votes = [
        {"lineage": " Muse ", "vote": "against"},
        {"lineage": "anthropic", "vote": "against"},
    ]
    # emotion の id は提案として扱わない
    with pytest.raises(ValueError):
        run_gate(path, emotion["id"], "判定", "", votes=votes, counterevidence=False,
                 significant=True, origin="coordinator", lineage="muse")
    proposal = append_proposal(path, "提案", "本文", lineage="muse", origin="coordinator")
    # depth が不正なら gate_result も書かれない
    with pytest.raises(ValueError):
        run_gate(path, proposal["id"], "判定", "", votes=votes, counterevidence=False,
                 significant=True, origin="coordinator", lineage="muse", depth="bogus")
    assert not any(e["kind"] == "gate_result" for e in ledger.list_entries(path))
    result = run_gate(path, proposal["id"], "判定", "", votes=votes, counterevidence=False,
                      significant=True, origin="coordinator", lineage="muse")
    # 票の lineage は正規化して記録される
    assert result["gate_result"]["votes"][0]["lineage"] == "muse"
    # 1提案1判定：同じ ref の再実行は弾かれる
    with pytest.raises(ValueError):
        run_gate(path, proposal["id"], "再判定", "", votes=votes, counterevidence=False,
                 significant=True, origin="coordinator", lineage="muse")


# 再レビュー小：空白だけの lineage は票・採否・提案のどれでも弾かれる
def test_whitespace_only_lineage_rejected(tmp_path):
    from swarm import tally_votes

    path = tmp_path / "ledger.jsonl"
    with pytest.raises(ValueError):
        tally_votes([{"lineage": "  ", "vote": "for"}])
    with pytest.raises(ValueError):
        ledger.append_decision(
            path, "ref-1", "採否", "", decision="adopted",
            votes=[{"lineage": " ", "vote": "for"}], counterevidence=False,
            decided_by="human:天音", approval_channel="waiting-ui",
        )
    with pytest.raises(ValueError):
        append_proposal(path, "提案", "", lineage=" ", origin="coordinator")


# 再レビュー小：ロックは取り合いのときだけ再試行し、それ以外は即送出、期限で諦める
def test_lock_retry_only_on_contention_and_timeout(tmp_path, monkeypatch):
    import errno
    import sys
    import types

    import ledger

    class FakeHandle:
        def seek(self, pos):
            pass

        def fileno(self):
            return 0

    def fake_msvcrt(errors):
        calls = {"n": 0}

        def locking(fd, mode, nbytes):
            if calls["n"] < len(errors):
                err = errors[calls["n"]]
                calls["n"] += 1
                raise OSError(err, "fake")
            calls["n"] += 1

        return types.SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=locking), calls

    lock_path = tmp_path / "ledger.jsonl.lock"
    # 取り合い（EACCES）2回までは再試行して取得できる
    fake, calls = fake_msvcrt([errno.EACCES, errno.EACCES])
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    release = ledger._acquire_file_lock(FakeHandle(), lock_path)
    assert calls["n"] == 3
    release()
    # 取り合い以外の OSError は再試行せず即送出
    fake, calls = fake_msvcrt([errno.EINVAL])
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    with pytest.raises(OSError):
        ledger._acquire_file_lock(FakeHandle(), lock_path)
    assert calls["n"] == 1
    # 取り合いが続けば期限（ここでは0秒）でタイムアウトする
    fake, calls = fake_msvcrt([errno.EACCES] * 100)
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setattr(ledger, "LOCK_TIMEOUT_SECONDS", 0.0)
    with pytest.raises(OSError, match="lock timeout"):
        ledger._acquire_file_lock(FakeHandle(), lock_path)


# 再レビュー（2026-12-12 16:57）1：条件を満たさない直接追記は承認を消費せず、
# 正規の W 更新を妨げない（書き込み側と監査で使用済み判定が一致する）
def test_fake_w_update_does_not_block_legit_update(tmp_path):
    from swarm import monthly_audit

    path = tmp_path / "ledger.jsonl"
    proposal = append_w_proposal(path, "提案", "", direction="方向", eta=0.1)
    approval = ledger.append_decision(
        path, proposal["id"], "採否", "", decision="adopted",
        votes=[{"lineage": "muse", "vote": "for"}], counterevidence=False,
        decided_by="human:天音", approval_channel="waiting-ui", ref_scope="ledger",
    )
    # 承認条件を満たさない直接追記（別 ref を指す・期限切れ相当の古い ts）
    ledger._append_entry_unchecked(
        path, "w_update", "妨害", "", ref=proposal["id"],
        approval_id="not-the-approval", direction="方向", eta=0.1,
    )
    # 正規の更新は通る
    update = append_w_update(path, proposal["id"], "W更新", "")
    assert update["approval_id"] == approval["id"]
    # 監査でも妨害分だけが承認なし、正規分は承認あり
    audit = monthly_audit(ledger.list_entries(path))
    assert len(audit["w_updates_without_approval"]) == 1
    # 同じ承認の二度目は書き込み側でも弾かれる
    with pytest.raises(ValueError):
        append_w_update(path, proposal["id"], "W更新2", "")


# 再レビュー2：append_proposal は kind="knowledge" で、run_gate の対象になる
def test_append_proposal_kind_is_knowledge_and_gateable(tmp_path):
    from swarm import run_gate

    path = tmp_path / "ledger.jsonl"
    proposal = append_proposal(path, "提案", "本文", lineage="muse", origin="coordinator")
    assert proposal["kind"] == "knowledge"
    result = run_gate(
        path, proposal["id"], "判定", "",
        votes=[{"lineage": "muse", "vote": "for"},
               {"lineage": "anthropic", "vote": "for"}],
        counterevidence=False, significant=False, origin="coordinator", lineage="muse",
    )
    assert result["classification"] == "adopt-candidate"


# 再レビュー3：legacy 照合は移行記録より前の生バイト列（空行・CRLF 込み）で行う
def test_legacy_verification_uses_raw_bytes_with_crlf_and_blank_lines(tmp_path):
    import json

    path = tmp_path / "ledger.jsonl"
    old1 = json.dumps({"id": "old1", "kind": "note", "title": "旧1", "body": ""}, ensure_ascii=False)
    old2 = json.dumps({"id": "old2", "kind": "note", "title": "旧2", "body": ""}, ensure_ascii=False)
    # CRLF と空行を含む移行前バイト列
    path.write_bytes((old1 + "\r\n\r\n" + old2 + "\r\n").encode("utf-8"))
    ledger.append_chain_migration(path)
    result = ledger.verify_chain(path)
    assert result["ok"] and result["legacy_verified"] is True
    # 空行を1つ消すだけでも生バイト列の照合で検出される
    path.write_bytes(path.read_bytes().replace(b"\r\n\r\n", b"\r\n", 1))
    result = ledger.verify_chain(path)
    assert not result["ok"] and result["legacy_verified"] is False


# 再レビュー5：append_decision の ref_scope（ledger は存在・kind 確認、external は従来どおり）
def test_append_decision_ref_scope(tmp_path):
    from swarm import monthly_audit

    path = tmp_path / "ledger.jsonl"
    proposal = append_w_proposal(path, "提案", "", direction="方向", eta=0.1)
    # 台帳内参照：存在する提案なら書ける
    entry = ledger.append_decision(
        path, proposal["id"], "採否", "", decision="adopted",
        votes=[{"lineage": "muse", "vote": "for"}], counterevidence=False,
        decided_by="human:天音", approval_channel="waiting-ui", ref_scope="ledger",
    )
    assert entry["ref_scope"] == "ledger"
    # 台帳内参照：存在しない id は弾かれる
    with pytest.raises(ValueError):
        ledger.append_decision(
            path, "no-such-id", "採否", "", decision="adopted",
            votes=[{"lineage": "muse", "vote": "for"}], counterevidence=False,
            decided_by="human:天音", approval_channel="waiting-ui", ref_scope="ledger",
        )
    # 台帳外参照（依頼票 id）は従来どおり書ける
    ledger.append_decision(
        path, "ticket-001", "採否", "", decision="adopted",
        votes=[{"lineage": "muse", "vote": "for"}], counterevidence=False,
        decided_by="human:天音", approval_channel="waiting-ui",
    )
    # 不正な ref_scope は弾かれる
    with pytest.raises(ValueError):
        ledger.append_decision(
            path, proposal["id"], "採否", "", decision="adopted",
            votes=[{"lineage": "muse", "vote": "for"}], counterevidence=False,
            decided_by="human:天音", approval_channel="waiting-ui", ref_scope="bogus",
        )
    # 直接追記された「台帳内参照のはずが見つからない」採否は監査で拾える
    ledger._append_entry_unchecked(
        path, "decision", "偽", "", ref="ghost", ref_scope="ledger",
        decision="adopted", decided_by="human:天音", approval_channel="waiting-ui",
    )
    audit = monthly_audit(ledger.list_entries(path))
    assert len(audit["decisions_with_missing_ledger_ref"]) == 1


# 再レビュー小：末尾に改行が無い台帳へは追記せず、原因を名指しして止める
def test_append_rejects_ledger_without_trailing_newline(tmp_path):
    path = tmp_path / "ledger.jsonl"
    ledger.append_entry(path, "note", "1件目", "")
    # 書き込み途中で落ちた状態を模す（末尾の改行を落とす）
    data = path.read_bytes()
    path.write_bytes(data.rstrip(b"\n"))
    with pytest.raises(ValueError, match="does not end with a newline"):
        ledger.append_entry(path, "note", "2件目", "")
    # 何も書かれていない
    assert path.read_bytes() == data.rstrip(b"\n")


# 再レビュー小：proposal_hash は区切り文字固定の正規形で記録され、
# 旧形式ハッシュの既存記録も監査で不一致にならない
def test_proposal_hash_canonical_and_legacy_accepted_in_audit(tmp_path):
    import hashlib
    import json

    from swarm import monthly_audit

    path = tmp_path / "ledger.jsonl"
    proposal = append_w_proposal(path, "提案", "", direction="方向", eta=0.1)
    approval = ledger.append_decision(
        path, proposal["id"], "採否", "", decision="adopted",
        votes=[{"lineage": "muse", "vote": "for"}], counterevidence=False,
        decided_by="human:天音", approval_channel="waiting-ui", ref_scope="ledger",
    )
    update = append_w_update(path, proposal["id"], "W更新", "")
    # 記録されたハッシュは separators=(",", ":") の正規形
    canonical = hashlib.sha256(
        json.dumps(proposal, ensure_ascii=False, sort_keys=True,
                   separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert update["proposal_hash"] == canonical
    # 旧形式（区切り未固定）ハッシュの記録を直接追記しても監査で一致扱い
    legacy_hash = hashlib.sha256(
        json.dumps(proposal, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    ledger._append_entry_unchecked(
        path, "w_update", "旧ハッシュ", "", ref=proposal["id"],
        approval_id=approval["id"], proposal_hash=legacy_hash,
        direction="方向", eta=0.1,
    )
    audit = monthly_audit(ledger.list_entries(path))
    assert audit["w_updates_with_bad_proposal_hash"] == []
    assert len(audit["w_updates_with_legacy_proposal_hash"]) == 1


# チェーン途中の2件目の chain_migration（直接追記）は broken になること
def test_second_chain_migration_is_broken(tmp_path):
    import json

    path = tmp_path / "ledger.jsonl"
    legacy = json.dumps({"id": "old1", "kind": "note", "title": "旧", "body": ""}, ensure_ascii=False)
    path.write_text(legacy + "\n", encoding="utf-8")
    ledger.append_chain_migration(path)
    assert ledger.verify_chain(path)["ok"]
    # 2件目の移行記録を直接追記する（prev_hash は正しく付く）
    ledger._append_entry_unchecked(
        path, "chain_migration", "偽の移行", "",
        legacy_file_sha256="0" * 64, legacy_lines=0,
    )
    result = ledger.verify_chain(path)
    assert not result["ok"]
    assert result["broken"]


# ancestors任意欄と拡張余地2項目書式が記録され、監査で重なり率と確認印待ちが出ることを確認する
def test_ancestors_and_expansion_recorded_and_audited(tmp_path):
    import ledger
    import swarm

    path = tmp_path / "ledger.jsonl"
    # Thm 2.2 の系（確認印なし）
    a = ledger.append_knowledge(
        path, "Thm 2.2 corollary", "element distinctness n(log n)^sigma",
        state="open", depends_on=[], origin="report", lineage="anthropic", depth="abstract",
        ancestors=["openai-preprint-20261124:thm-2.2"],
        expansion={"next_step": "read preprint", "falsification": "proof uses other route"},
    )
    assert a["ancestors"] == ["openai-preprint-20261124:thm-2.2"]
    assert a["expansion"]["next_step"] == "read preprint"
    # Weis Lean版（別系統の確認印あり、祖先が重なる）
    ledger.append_knowledge(
        path, "Weis Lean", "weaker constants in Lean",
        state="open", depends_on=[], origin="report", lineage="openai", depth="abstract",
        ancestors=["OpenAI-Preprint-20261124:Thm-2.2", "weis-lean-formalization:provisional-reported"],
        ancestors_confirmed_by="muse",
        expansion="undetermined",
    )
    # 超線形下界の主張（祖先未申告）
    ledger.append_knowledge(
        path, "superlinear claim", "Omega(n(loglog n)^gamma)",
        state="open", depends_on=[], origin="amane", lineage="muse", depth="abstract",
    )
    report = swarm.ancestor_overlap_report(ledger.list_entries(path))
    assert report["knowledge_total"] == 3
    assert report["ancestors_declared"] == 2
    assert report["ancestors_undeclared"] == 1
    assert report["confirmation_pending"] == 1
    assert report["pairs_total"] == 1
    assert report["pairs_overlapping"] == 1
    assert report["overlap_rate_global"] == 1.0
    assert report["overlapping_pairs"][0]["shared"] == ["openai-preprint-20261124:thm-2.2"]
    # 月次監査にも同じ集計が入る
    audit = swarm.monthly_audit(ledger.list_entries(path))
    assert audit["ancestors"]["overlap_rate_global"] == 1.0
    assert audit["ancestors"]["confirmation_pending"] == 1


# ancestors・expansion の不正な形は ValueError になり何も書かれないことを確認する
def test_ancestors_and_expansion_validation(tmp_path):
    import ledger

    path = tmp_path / "ledger.jsonl"
    base = dict(state="open", depends_on=[], origin="x", lineage="muse", depth="abstract")
    with pytest.raises(ValueError):
        ledger.append_knowledge(path, "t", "b", ancestors=[""], **base)
    # 空リストは申告済みに見えるため拒否（未申告は None）
    with pytest.raises(ValueError):
        ledger.append_knowledge(path, "t", "b", ancestors=[], **base)
    # 書式（出典:定理番号）でない識別子は拒否
    with pytest.raises(ValueError):
        ledger.append_knowledge(path, "t", "b", ancestors=["thm-2.2"], **base)
    # 祖先未申告に確認印は付けられない
    with pytest.raises(ValueError):
        ledger.append_knowledge(path, "t", "b", ancestors=None, ancestors_confirmed_by="muse", **base)
    with pytest.raises(ValueError):
        ledger.append_knowledge(path, "t", "b", expansion={"next_step": "x"}, **base)
    with pytest.raises(ValueError):
        ledger.append_knowledge(path, "t", "b", expansion={"next_step": "x", "falsification": ""}, **base)
    assert ledger.list_entries(path) == []


# ---- v6.18：ずれ申告・累積計算・命令者記録 ----

# 確認印つきのずれ申告を1件作る（申告 muse 系、確認 anthropic 系）
def _confirmed_deviation(path, axis_item="item-a", direction="away",
                         size="large"):
    import swarm
    report = swarm.append_deviation_report(
        path, "ずれ", "本文", axis_item=axis_item, direction=direction,
        size=size, origin="coordinator", lineage="muse")
    swarm.append_deviation_review(
        path, "確認", "本文", report_id=report["id"], verdict="confirmed",
        reviewer="reviewer", reviewer_lineage="anthropic")
    return report


# 確認フェーズの答えへの人間の決定記録を作る（人間承認チャネル経由）
def _human_deviation_decision(path, axis_item, answer, amount=0.0, ref=None):
    import ledger
    return ledger.append_decision(
        path, ref or axis_item, "確認フェーズの答え", "本文",
        decision="deferred" if answer == "hold" else "adopted",
        votes=[], counterevidence=False, decided_by="human",
        approval_channel="waiting-ui",
        deviation_axis_item=axis_item, deviation_answer=answer,
        deviation_amount=amount)


# 確認印待ちの申告は暫定「大」で累積に入り、確認印で申告サイズに置き換わる
def test_deviation_provisional_then_confirmed(tmp_path):
    import ledger
    import swarm

    path = tmp_path / "ledger.jsonl"
    report = swarm.append_deviation_report(
        path, "ずれ", "本文", axis_item="item-a", direction="away",
        size="small", origin="coordinator", lineage="muse")
    acc = swarm.deviation_accumulation(ledger.list_entries(path))
    assert acc["items"]["item-a"]["provisional"] == pytest.approx(0.10)
    assert acc["items"]["item-a"]["confirmation_pending_count"] == 1
    swarm.append_deviation_review(
        path, "確認", "本文", report_id=report["id"], verdict="confirmed",
        reviewer="reviewer", reviewer_lineage="anthropic")
    acc = swarm.deviation_accumulation(ledger.list_entries(path))
    assert acc["items"]["item-a"]["confirmed"] == pytest.approx(0.02)
    assert acc["items"]["item-a"]["provisional"] == 0.0


# 却下された申告は累積から外れ、同系統の確認印は付けられない
def test_deviation_rejected_and_same_lineage_review(tmp_path):
    import ledger
    import swarm

    path = tmp_path / "ledger.jsonl"
    report = swarm.append_deviation_report(
        path, "ずれ", "本文", axis_item="item-a", direction="under",
        size="large", origin="coordinator", lineage="muse")
    with pytest.raises(ValueError):
        swarm.append_deviation_review(
            path, "確認", "本文", report_id=report["id"], verdict="confirmed",
            reviewer="x", reviewer_lineage="muse")
    swarm.append_deviation_review(
        path, "却下", "本文", report_id=report["id"], verdict="rejected",
        reviewer="reviewer", reviewer_lineage="anthropic")
    acc = swarm.deviation_accumulation(ledger.list_entries(path))
    assert acc["items"]["item-a"]["total"] == 0.0


# away と under は同じ項目に累積し、along は相殺しない。0.5で発動判定になる
def test_deviation_both_directions_and_threshold(tmp_path):
    import ledger
    import swarm

    path = tmp_path / "ledger.jsonl"
    for direction in ("away", "under"):
        for _ in range(3):
            _confirmed_deviation(path, direction=direction)
    swarm.append_deviation_report(
        path, "沿う", "本文", axis_item="item-a", direction="along",
        size="large", origin="coordinator", lineage="muse")
    acc = swarm.deviation_accumulation(ledger.list_entries(path))
    item = acc["items"]["item-a"]
    assert item["away"] == pytest.approx(0.30)
    assert item["under"] == pytest.approx(0.30)
    assert item["total"] == pytest.approx(0.60)
    assert item["along_count"] == 1
    assert item["needs_confirmation"] is True
    assert acc["needs_confirmation_items"] == ["item-a"]


# 警告域「一時的」の確定待ち分は累積に残るが再発動判定から外れ、
# 平常域の確定で差し引かれる（M13／M14）
def test_deviation_temporary_pending_until_calm(tmp_path):
    import ledger
    import swarm

    path = tmp_path / "ledger.jsonl"
    for _ in range(6):
        _confirmed_deviation(path)
    # 警告域（80<|E|<=85）では「一時的」は確定待ちとしてだけ選べる
    swarm.append_emotion(path, "感情入力", "", value=82)
    decision = _human_deviation_decision(path, "item-a", "temporary")
    swarm.append_deviation_resolution(
        path, "一時的", "本文", axis_item="item-a", answer="temporary",
        pending_until_calm=True, decided_by="human",
        decision_id=decision["id"])
    acc = swarm.deviation_accumulation(ledger.list_entries(path))
    item = acc["items"]["item-a"]
    assert item["total"] == pytest.approx(0.60)
    assert item["pending_confirmation"] == pytest.approx(0.60)
    assert item["trigger_total"] == 0.0
    assert item["needs_confirmation"] is False
    # 平常域に戻ったら再回答なしで確定できる
    swarm.append_emotion(path, "感情入力", "", value=70, channel="waiting-ui")
    swarm.append_deviation_resolution(
        path, "確定", "本文", axis_item="item-a",
        answer="temporary_confirmed", amount=0.60, decided_by="human")
    acc = swarm.deviation_accumulation(ledger.list_entries(path))
    assert acc["items"]["item-a"]["total"] == pytest.approx(0.0)
    assert acc["items"]["item-a"]["temporary_count"] == 1


# partial は確認印済み累積までしか差し引けず、残りは累積に残る
def test_deviation_partial_limit(tmp_path):
    import ledger
    import swarm

    import signing
    path = tmp_path / "ledger.jsonl"
    _confirmed_deviation(path)
    swarm.append_deviation_report(
        path, "ずれ", "本文", axis_item="item-a", direction="away",
        size="large", origin="coordinator", lineage="muse")
    decision = _human_deviation_decision(path, "item-a", "partial", 0.20)
    with pytest.raises(ValueError):
        swarm.append_deviation_resolution(
            path, "一部", "本文", axis_item="item-a", answer="partial",
            amount=0.20, decided_by="human", decision_id=decision["id"])
    # partial は軸の微調整 w_update と結び、差し引き量＝eta とする
    proposal = swarm.append_w_proposal(
        path, "微調整", "本文", direction="deviation:item-a:partial",
        eta=0.10)
    decision = _human_deviation_decision(
        path, "item-a", "partial", 0.10, ref=proposal["id"])
    update = swarm.append_w_update(path, proposal["id"], "微調整", "本文")
    swarm.append_deviation_resolution(
        path, "一部", "本文", axis_item="item-a", answer="partial",
        amount=0.10, decided_by="human", decision_id=decision["id"],
        w_update_id=update["id"],
        w_update_hash=signing.w_update_hash_of(update))
    acc = swarm.deviation_accumulation(ledger.list_entries(path))
    assert acc["items"]["item-a"]["confirmed"] == 0.0
    assert acc["items"]["item-a"]["provisional"] == pytest.approx(0.10)


# 命令者記録は文脈範囲が仕様どおりのものだけを受け付け、権限は記録のみ
def test_commander_note_scope_and_authority(tmp_path):
    import ledger
    import swarm

    path = tmp_path / "ledger.jsonl"
    note = swarm.append_commander_note(
        path, "応援", "君なら出来る", goal="目標文",
        origin="commander", lineage="anthropic")
    assert note["authority"] == "record-only"
    assert note["context_scope"] == "goal-and-prohibitions-only"
    with pytest.raises(ValueError):
        swarm.append_commander_note(
            path, "応援", "本文", goal="目標文", origin="commander",
            lineage="anthropic", context_scope="full-details")
    report = swarm.commander_report(ledger.list_entries(path))
    assert report["commander_notes"] == 1
    assert report["commander_scope_violations"] == []


# 新しい kind は汎用 append_entry では書けず、月次監査に集計が入る
def test_v618_kinds_protected_and_in_audit(tmp_path):
    import ledger
    import swarm

    path = tmp_path / "ledger.jsonl"
    for kind in ("deviation_report", "deviation_review",
                 "deviation_resolution", "commander_note"):
        with pytest.raises(ValueError):
            ledger.append_entry(path, kind, "t", "b")
    _confirmed_deviation(path, axis_item="unclassified", direction="under",
                         size="medium")
    audit = swarm.monthly_audit(ledger.list_entries(path))
    assert audit["deviation"]["items"]["unclassified"]["under"] == pytest.approx(0.05)
    assert audit["commander"]["commander_notes"] == 0


# 不正な向き・大きさ・答えは ValueError になり何も書かれない
def test_v618_validation(tmp_path):
    import ledger
    import swarm

    path = tmp_path / "ledger.jsonl"
    with pytest.raises(ValueError):
        swarm.append_deviation_report(
            path, "t", "b", axis_item="a", direction="sideways",
            size="large", origin="x", lineage="muse")
    with pytest.raises(ValueError):
        swarm.append_deviation_report(
            path, "t", "b", axis_item="a", direction="away",
            size="huge", origin="x", lineage="muse")
    with pytest.raises(ValueError):
        swarm.append_deviation_resolution(
            path, "t", "b", axis_item="a", answer="whatever",
            decided_by="human")
    # 確認印の自己申告（confirmed_by）は受け付けない
    with pytest.raises(ValueError):
        swarm.append_deviation_report(
            path, "t", "b", axis_item="a", direction="away", size="small",
            origin="x", lineage="muse", confirmed_by="anthropic")
    assert ledger.list_entries(path) == []


# 人間の決定記録なし・決定の使い回しでは答えを記録できない（レビュー高1）
def test_deviation_resolution_requires_human_decision(tmp_path):
    import ledger
    import swarm

    path = tmp_path / "ledger.jsonl"
    for _ in range(6):
        _confirmed_deviation(path)
    with pytest.raises(ValueError):
        swarm.append_deviation_resolution(
            path, "一時的", "本文", axis_item="item-a", answer="temporary",
            decided_by="human")
    # 人間承認チャネルを通っていない決定も数えない
    fake = ledger.append_decision(
        path, "item-a", "答え", "本文", decision="adopted", votes=[],
        counterevidence=False, decided_by="human",
        deviation_axis_item="item-a", deviation_answer="temporary",
        deviation_amount=0.0)
    with pytest.raises(ValueError):
        swarm.append_deviation_resolution(
            path, "一時的", "本文", axis_item="item-a", answer="temporary",
            decided_by="human", decision_id=fake["id"])
    decision = _human_deviation_decision(path, "item-a", "temporary")
    swarm.append_deviation_resolution(
        path, "一時的", "本文", axis_item="item-a", answer="temporary",
        decided_by="human", decision_id=decision["id"])
    acc = swarm.deviation_accumulation(ledger.list_entries(path))
    assert acc["items"]["item-a"]["total"] == pytest.approx(0.0)
    # 同じ決定は二度使えない
    for _ in range(6):
        _confirmed_deviation(path)
    with pytest.raises(ValueError):
        swarm.append_deviation_resolution(
            path, "一時的", "本文", axis_item="item-a", answer="temporary",
            decided_by="human", decision_id=decision["id"])


# 警告域では新機軸・一部・確定する一時的を選べず、抑制域では確認自体を
# 出せない（M13）
def test_deviation_resolution_layer4_states(tmp_path):
    import swarm

    path = tmp_path / "ledger.jsonl"
    for _ in range(6):
        _confirmed_deviation(path)
    swarm.append_emotion(path, "感情入力", "", value=82)
    for answer in ("new_axis", "partial", "temporary"):
        decision = _human_deviation_decision(path, "item-a", answer, 0.10)
        with pytest.raises(ValueError):
            swarm.append_deviation_resolution(
                path, "答え", "本文", axis_item="item-a", answer=answer,
                amount=0.10, decided_by="human", decision_id=decision["id"])
    # 保留は警告域でも選べる
    decision = _human_deviation_decision(path, "item-a", "hold")
    swarm.append_deviation_resolution(
        path, "保留", "本文", axis_item="item-a", answer="hold",
        decided_by="human", decision_id=decision["id"])
    # 抑制域では保留も記録できない
    swarm.append_emotion(path, "感情入力", "", value=90)
    decision = _human_deviation_decision(path, "item-a", "hold")
    with pytest.raises(ValueError):
        swarm.append_deviation_resolution(
            path, "保留", "本文", axis_item="item-a", answer="hold",
            decided_by="human", decision_id=decision["id"])


# 保留の後は追加のずれが一定量（閾値の半分）溜まるまで再発動しない（M12）
def test_deviation_hold_retrigger_baseline(tmp_path):
    import ledger
    import swarm

    path = tmp_path / "ledger.jsonl"
    for _ in range(6):
        _confirmed_deviation(path)
    decision = _human_deviation_decision(path, "item-a", "hold")
    resolution = swarm.append_deviation_resolution(
        path, "保留", "本文", axis_item="item-a", answer="hold",
        decided_by="human", decision_id=decision["id"])
    assert resolution["baseline_total"] == pytest.approx(0.60)
    item = swarm.deviation_accumulation(
        ledger.list_entries(path))["items"]["item-a"]
    assert item["needs_confirmation"] is False
    # 追加0.20（一定量0.25未満）ではまだ出ない
    for _ in range(2):
        _confirmed_deviation(path)
    item = swarm.deviation_accumulation(
        ledger.list_entries(path))["items"]["item-a"]
    assert item["total"] == pytest.approx(0.80)
    assert item["needs_confirmation"] is False
    # 追加が一定量を超えたら再発動する
    _confirmed_deviation(path)
    item = swarm.deviation_accumulation(
        ledger.list_entries(path))["items"]["item-a"]
    assert item["needs_confirmation"] is True


# 確定待ちが残る項目は、追加分が閾値に届いても確認を出さない（M14）
def test_deviation_pending_blocks_confirmation(tmp_path):
    import ledger
    import swarm

    path = tmp_path / "ledger.jsonl"
    for _ in range(6):
        _confirmed_deviation(path)
    swarm.append_emotion(path, "感情入力", "", value=82)
    decision = _human_deviation_decision(path, "item-a", "temporary")
    swarm.append_deviation_resolution(
        path, "一時的", "本文", axis_item="item-a", answer="temporary",
        pending_until_calm=True, decided_by="human",
        decision_id=decision["id"])
    for _ in range(6):
        _confirmed_deviation(path)
    item = swarm.deviation_accumulation(
        ledger.list_entries(path))["items"]["item-a"]
    assert item["pending_confirmation"] == pytest.approx(0.60)
    assert item["trigger_total"] == pytest.approx(0.60)
    assert item["needs_confirmation"] is False


# 確認印は1申告1判定で、累積は台帳上の位置順に評価する
def test_deviation_review_single_verdict_position_order(tmp_path):
    import ledger
    import swarm

    path = tmp_path / "ledger.jsonl"
    report = swarm.append_deviation_report(
        path, "ずれ", "本文", axis_item="item-a", direction="away",
        size="small", origin="coordinator", lineage="muse")
    swarm.append_deviation_review(
        path, "確認", "本文", report_id=report["id"], verdict="confirmed",
        reviewer="reviewer", reviewer_lineage="anthropic")
    with pytest.raises(ValueError):
        swarm.append_deviation_review(
            path, "却下", "本文", report_id=report["id"], verdict="rejected",
            reviewer="reviewer", reviewer_lineage="openai")
    item = swarm.deviation_accumulation(
        ledger.list_entries(path))["items"]["item-a"]
    assert item["confirmed"] == pytest.approx(0.02)
    assert item["away"] == pytest.approx(0.02)


# partial の差し引きでは向き別内訳も同じ比率で減り、away+under=total を保つ
def test_deviation_partial_direction_consistency(tmp_path):
    import ledger
    import signing
    import swarm

    path = tmp_path / "ledger.jsonl"
    for _ in range(3):
        _confirmed_deviation(path, direction="away")
        _confirmed_deviation(path, direction="under")
    proposal = swarm.append_w_proposal(
        path, "微調整", "本文", direction="deviation:item-a:partial",
        eta=0.10)
    decision = _human_deviation_decision(
        path, "item-a", "partial", 0.10, ref=proposal["id"])
    update = swarm.append_w_update(path, proposal["id"], "微調整", "本文")
    # 量が eta と違う partial は記録できない
    with pytest.raises(ValueError):
        swarm.append_deviation_resolution(
            path, "一部", "本文", axis_item="item-a", answer="partial",
            amount=0.05, decided_by="human", decision_id=decision["id"],
            w_update_id=update["id"],
            w_update_hash=signing.w_update_hash_of(update))
    swarm.append_deviation_resolution(
        path, "一部", "本文", axis_item="item-a", answer="partial",
        amount=0.10, decided_by="human", decision_id=decision["id"],
        w_update_id=update["id"],
        w_update_hash=signing.w_update_hash_of(update))
    item = swarm.deviation_accumulation(
        ledger.list_entries(path))["items"]["item-a"]
    assert item["away"] + item["under"] == pytest.approx(item["total"])
    assert item["total"] == pytest.approx(0.50)
    # 残りが閾値以上でも、追加のずれが一定量溜まるまで再発動しない
    assert item["needs_confirmation"] is False


# new_axis は axis_record と結ばなければ記録できない
def test_deviation_new_axis_requires_axis_record(tmp_path):
    import ledger
    import swarm

    path = tmp_path / "ledger.jsonl"
    for _ in range(6):
        _confirmed_deviation(path)
    decision = _human_deviation_decision(path, "item-a", "new_axis")
    with pytest.raises(ValueError):
        swarm.append_deviation_resolution(
            path, "新機軸", "本文", axis_item="item-a", answer="new_axis",
            decided_by="human", decision_id=decision["id"])


# ずれ申告の ref は台帳に実在する記録に id＋ハッシュで結ぶ
def test_deviation_report_ref_binding(tmp_path):
    import swarm

    path = tmp_path / "ledger.jsonl"
    target = _confirmed_deviation(path)
    with pytest.raises(ValueError):
        swarm.append_deviation_report(
            path, "ずれ", "本文", axis_item="item-a", direction="under",
            size="small", origin="coordinator", lineage="muse",
            ref="no-such-entry")
    report = swarm.append_deviation_report(
        path, "ずれ", "本文", axis_item="item-a", direction="under",
        size="small", origin="coordinator", lineage="muse",
        ref=target["id"])
    import hashlib
    import signing
    assert report["ref"] == target["id"]
    assert report["ref_hash"] == hashlib.sha256(
        signing.canonical_payload(target)).hexdigest()


# 人間の承認は種類をまたいで二重に使えない（v6.18 再レビュー高1、署名なし経路）：
# temporary の答えに使った承認で W を動かせず、W 更新に使った承認で
# 確認フェーズの答えも記録できない。temporary_confirmed の decided_by は
# "auto" に固定される（小4）
def test_deviation_approval_not_reusable_across_kinds(tmp_path):
    import ledger
    import swarm

    path = tmp_path / "ledger.jsonl"
    for _ in range(6):
        _confirmed_deviation(path)
    # temporary 用の提案と承認で答えを記録する
    proposal = swarm.append_w_proposal(
        path, "一時的", "本文", direction="deviation:item-a:temporary",
        eta=0.10)
    decision = _human_deviation_decision(
        path, "item-a", "temporary", ref=proposal["id"])
    swarm.append_deviation_resolution(
        path, "一時的", "本文", axis_item="item-a", answer="temporary",
        decided_by="human", decision_id=decision["id"])
    # 同じ承認で W 更新はできない（partial 以外の deviation 用承認）
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal["id"], "一時的", "本文")
    # 通常の W 更新に使った承認は、確認フェーズの答えには使えない
    for _ in range(6):
        _confirmed_deviation(path)
    proposal2 = swarm.append_w_proposal(
        path, "微調整", "本文", direction="north", eta=0.05)
    decision2 = ledger.append_decision(
        path, proposal2["id"], "承認", "本文", decision="adopted",
        votes=[], counterevidence=False, decided_by="human",
        approval_channel="waiting-ui",
        deviation_axis_item="item-a", deviation_answer="temporary",
        deviation_amount=0.0)
    swarm.append_w_update(path, proposal2["id"], "微調整", "本文")
    with pytest.raises(ValueError):
        swarm.append_deviation_resolution(
            path, "一時的", "本文", axis_item="item-a", answer="temporary",
            decided_by="human", decision_id=decision2["id"])
    # temporary_confirmed の decided_by は入力によらず "auto" に固定される
    swarm.append_emotion(path, "感情入力", "", value=82)
    decision3 = _human_deviation_decision(path, "item-a", "temporary")
    swarm.append_deviation_resolution(
        path, "一時的", "本文", axis_item="item-a", answer="temporary",
        pending_until_calm=True, decided_by="human",
        decision_id=decision3["id"])
    swarm.append_emotion(path, "感情入力", "", value=70, channel="waiting-ui")
    confirmed = swarm.append_deviation_resolution(
        path, "確定", "本文", axis_item="item-a",
        answer="temporary_confirmed", amount=0.60, decided_by="human")
    assert confirmed["decided_by"] == "auto"


# 月次監査でも append_w_update と同じ2条件を見る（v6.18 再々レビュー中1）：
# ①partial 以外の deviation 用承認で直接追記された w_update は approved にならない
# ②確認フェーズの答えに使った承認と同じ承認の w_update も approved にならない
def test_monthly_audit_deviation_approval_conditions(tmp_path):
    import ledger
    import swarm

    path = tmp_path / "ledger.jsonl"
    # ① temporary 用の提案・承認で、直接追記の w_update を作る
    proposal = swarm.append_w_proposal(
        path, "一時的", "本文", direction="deviation:item-a:temporary",
        eta=0.10)
    decision = _human_deviation_decision(
        path, "item-a", "temporary", ref=proposal["id"])
    bad1 = ledger._append_entry_unchecked(
        path, "w_update", "直接追記", "", ref=proposal["id"],
        approval_id=decision["id"],
        proposal_hash=swarm._proposal_hash(proposal),
        direction="deviation:item-a:temporary", eta=0.10)
    # ② 通常提案の承認を先に答えの記録へ使い、同じ承認で w_update を直接追記する
    proposal2 = swarm.append_w_proposal(
        path, "微調整", "本文", direction="north", eta=0.05)
    decision2 = ledger.append_decision(
        path, proposal2["id"], "承認", "本文", decision="adopted",
        votes=[], counterevidence=False, decided_by="human",
        approval_channel="waiting-ui")
    ledger._append_entry_unchecked(
        path, "deviation_resolution", "答え", "", axis_item="item-a",
        answer="temporary", decided_by="human", decision_id=decision2["id"])
    bad2 = ledger._append_entry_unchecked(
        path, "w_update", "直接追記2", "", ref=proposal2["id"],
        approval_id=decision2["id"],
        proposal_hash=swarm._proposal_hash(proposal2),
        direction="north", eta=0.05)
    # 対照：通常の承認での正規 w_update は approved になる
    proposal3 = swarm.append_w_proposal(
        path, "通常", "本文", direction="south", eta=0.05)
    ledger.append_decision(
        path, proposal3["id"], "承認", "本文", decision="adopted",
        votes=[], counterevidence=False, decided_by="human",
        approval_channel="waiting-ui")
    good = swarm.append_w_update(path, proposal3["id"], "通常", "本文")

    audit = swarm.monthly_audit(ledger.list_entries(path))
    by_id = {w["id"]: w for w in audit["w_updates"]}
    assert by_id[bad1["id"]]["approved"] is False
    assert by_id[bad1["id"]]["deviation_direction_ok"] is False
    assert by_id[bad2["id"]]["approved"] is False
    assert by_id[bad2["id"]]["approval_used_for_resolution"] is True
    assert by_id[good["id"]]["approved"] is True
    assert by_id[good["id"]]["deviation_direction_ok"] is True
    assert by_id[good["id"]]["approval_used_for_resolution"] is False
