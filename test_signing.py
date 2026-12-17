# ETRIEL 人間承認の署名（signing.py と swarm.py の署名検証）のテスト
# テスト用の一時鍵だけを使う（実鍵は天音が手元で生成する）
import hashlib
import json
import secrets
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import ledger
import signing
import swarm


# テスト用の一時鍵ペアを作り、(秘密鍵パス, 公開鍵行) を返す
@pytest.fixture()
def temp_key(tmp_path):
    key_path = tmp_path / "etriel-test-key"
    subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", signing.IDENTITY, "-f", str(key_path)],
        check=True, capture_output=True,
    )
    public_key = Path(str(key_path) + ".pub").read_text(encoding="utf-8").strip()
    return str(key_path), public_key


# keyring の3か所（コード定数・keyring.json・README）を揃えた状態にする
# 台帳は tmp_path 直下に置く前提（keyring.json が台帳と同じフォルダになる）。
# README は swarm.py と同じフォルダを指すため、swarm.__file__ を tmp_path へ向ける
@pytest.fixture()
def pinned(temp_key, tmp_path, monkeypatch):
    key_path, public_key = temp_key
    monkeypatch.setattr(signing, "PINNED_PUBLIC_KEY", signing.normalize_public_key(public_key))
    monkeypatch.setattr(signing, "PINNED_FINGERPRINT", signing.fingerprint_of(public_key))
    monkeypatch.setattr(swarm, "__file__", str(tmp_path / "swarm.py"))
    write_keyring_files(tmp_path, public_key)
    return key_path, public_key


# keyring.json と README の etriel-keyring ブロックを書く
def write_keyring_files(folder, public_key):
    (folder / "keyring.json").write_text(json.dumps({
        "public_key": signing.normalize_public_key(public_key),
        "fingerprint": signing.fingerprint_of(public_key),
    }), encoding="utf-8")
    (folder / "README.md").write_text(
        "# etriel\n\n<!-- etriel-keyring -->\n```\n"
        + signing.normalize_public_key(public_key) + "\n"
        + "fingerprint: " + signing.fingerprint_of(public_key) + "\n```\n",
        encoding="utf-8",
    )


# 現在時刻のISO表記
def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat()


# 署名時刻から指定日数後のISO表記
def iso_after(signed_at, days):
    return (signing.parse_iso_datetime(signed_at) + timedelta(days=days)).isoformat()


# 署名つき承認 decision に渡す extra（proposal_hash・signed_at・expires_at・nonce・signature）
def signed_approval_fields(key_path, proposal, decision="adopted", signed_at=None, expires_at=None, nonce=None):
    signed_at = signed_at or now_iso()
    expires_at = expires_at or iso_after(signed_at, signing.APPROVAL_DEFAULT_VALID_DAYS)
    nonce = nonce or secrets.token_hex(16)
    proposal_hash = swarm._proposal_hash(proposal)
    signature = signing.sign_payload(
        key_path,
        signing.canonical_payload(signing.approval_payload(
            proposal["id"], proposal_hash, decision, signed_at, nonce, expires_at
        )),
        "approval",
    )
    return {
        "proposal_hash": proposal_hash,
        "signed_at": signed_at,
        "expires_at": expires_at,
        "nonce": nonce,
        "signature": signature,
    }


# 人間の承認 decision を1件記録する
def append_human_decision(path, proposal, decision="adopted", **extra):
    return ledger.append_decision(
        path, proposal["id"], "承認", "", decision=decision,
        votes=[{"lineage": "human", "vote": "for" if decision == "adopted" else "against"}],
        counterevidence=False,
        decided_by="human", approval_channel="waiting-ui", ref_scope="ledger",
        **extra,
    )


# 指紋が ssh-keygen -lf の表示と一致すること
def test_fingerprint_matches_ssh_keygen(temp_key, tmp_path):
    key_path, public_key = temp_key
    out = subprocess.run(
        ["ssh-keygen", "-lf", key_path + ".pub"], check=True, capture_output=True, text=True
    ).stdout
    assert signing.fingerprint_of(public_key) in out


# 署名と検証が往復し、内容を変えると検証に落ちること。
# CLI 側の提案ハッシュ計算が swarm 側と一致すること
def test_sign_verify_roundtrip(temp_key):
    key_path, public_key = temp_key
    signed_at = now_iso()
    expires_at = iso_after(signed_at, 7)
    nonce = secrets.token_hex(16)
    payload = signing.canonical_payload(
        signing.approval_payload("p1", "ab" * 32, "adopted", signed_at, nonce, expires_at)
    )
    signature = signing.sign_payload(key_path, payload, "approval")
    assert signing.verify_signature(public_key, payload, signature, "approval")
    # 採否を書き換えた内容では通らない
    forged = signing.canonical_payload(
        signing.approval_payload("p1", "ab" * 32, "rejected", signed_at, nonce, expires_at)
    )
    assert not signing.verify_signature(public_key, forged, signature, "approval")
    # nonce を書き換えた内容でも通らない
    forged_nonce = signing.canonical_payload(
        signing.approval_payload("p1", "ab" * 32, "adopted", signed_at, secrets.token_hex(16), expires_at)
    )
    assert not signing.verify_signature(public_key, forged_nonce, signature, "approval")
    # 用途（名前空間）が違う流用も通らない
    assert not signing.verify_signature(public_key, payload, signature, "checkpoint")
    # 提案ハッシュの計算が signing と swarm で一致する
    proposal = {"id": "p1", "kind": "w_proposal", "title": "提案", "eta": 0.05}
    assert signing.proposal_hash_of(proposal) == swarm._proposal_hash(proposal)


# ssh-keygen は既知の絶対パスから選ばれ、検証の時間切れは False（fail-closed）
def test_ssh_keygen_path_and_verify_timeout(temp_key, monkeypatch):
    key_path, public_key = temp_key
    resolved = Path(signing._ssh_keygen_path())
    assert resolved.is_absolute() and resolved.is_file()
    assert "ssh-keygen" in resolved.name

    # ssh-keygen が時間切れになる状況
    def timing_out(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=30)

    monkeypatch.setattr(signing.subprocess, "run", timing_out)
    payload = signing.canonical_payload(signing.enforcement_payload(
        signing.fingerprint_of(public_key), now_iso(), secrets.token_hex(16)
    ))
    assert not signing.verify_signature(public_key, payload, "-----BEGIN SSH SIGNATURE-----\nx", "enforcement")


# keyring の3か所照合：3か所揃って一致すれば consistent、
# 1か所違う・欠ける・引数なし（出所不足）では consistent=False になること
def test_keyring_three_sources(pinned, tmp_path):
    key_path, public_key = pinned
    config = tmp_path / "keyring.json"
    readme = tmp_path / "README.md"
    result = signing.load_keyring(config_path=config, readme_path=readme)
    assert result["configured"] and result["consistent"]
    assert result["fingerprint"] == signing.fingerprint_of(public_key)

    # 引数なしはコード定数のみで出所不足のため consistent=False（安全側）
    result = signing.load_keyring()
    assert result["configured"] and not result["consistent"]

    # keyring.json を消すと consistent=False
    config.unlink()
    result = signing.load_keyring(config_path=config, readme_path=readme)
    assert result["configured"] and not result["consistent"]
    assert not swarm._keyring_for(tmp_path / "ledger.jsonl")["consistent"]

    # README を消しても consistent=False
    write_keyring_files(tmp_path, public_key)
    readme.unlink()
    result = signing.load_keyring(config_path=config, readme_path=readme)
    assert result["configured"] and not result["consistent"]

    # 設定だけ別の鍵に差し替えると不一致になる
    write_keyring_files(tmp_path, public_key)
    other = tmp_path / "other-key"
    subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(other)],
        check=True, capture_output=True,
    )
    other_pub = Path(str(other) + ".pub").read_text(encoding="utf-8").strip()
    config.write_text(json.dumps({
        "public_key": signing.normalize_public_key(other_pub),
        "fingerprint": signing.fingerprint_of(other_pub),
    }), encoding="utf-8")
    result = signing.load_keyring(config_path=config, readme_path=readme)
    assert result["configured"] and not result["consistent"]


# 署名設定後：未署名の承認では W更新できず、署名つき承認ではできること
def test_w_update_requires_signed_approval(pinned, tmp_path):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    proposal = swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    # 未署名の人間承認（旧形式）
    append_human_decision(path, proposal)
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal["id"], "", "")

    # 署名つき承認
    append_human_decision(path, proposal, **signed_approval_fields(key_path, proposal))
    update = swarm.append_w_update(path, proposal["id"], "", "")
    assert update["kind"] == "w_update"

    # 監査で署名状態が valid と出ること
    audit = swarm.monthly_audit_path(path)
    assert audit["keyring"]["consistent"]
    assert audit["keyring"]["sources_present"] == {"code": True, "config": True, "readme": True}
    assert audit["w_updates"][0]["approval_signature"] == "valid"
    assert audit["w_updates"][0]["approved"]
    assert audit["w_updates_invalid_signature"] == []


# 署名設定後：偽の rejected（未署名）で正規の署名つき承認を塞げないこと
def test_forged_rejection_does_not_block(pinned, tmp_path):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    proposal = swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    append_human_decision(path, proposal, **signed_approval_fields(key_path, proposal))
    # 後から未署名の rejected を足しても、署名つき承認が最新として残る
    append_human_decision(path, proposal, decision="rejected")
    update = swarm.append_w_update(path, proposal["id"], "", "")
    assert update["kind"] == "w_update"


# 同じ署名の decision をコピーしても承認は1回分で、2回目のW更新は通らないこと。
# 監査でもコピー側を使った更新は invalid になること
def test_copied_approval_signature_counts_once(pinned, tmp_path):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    proposal = swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    fields = signed_approval_fields(key_path, proposal)
    append_human_decision(path, proposal, **fields)
    first = swarm.append_w_update(path, proposal["id"], "", "")
    assert first["kind"] == "w_update"

    # 同じ nonce・同じ署名の decision をコピーして再承認のふりをする
    copied = append_human_decision(path, proposal, **fields)
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal["id"], "", "")

    # 直接追記でコピー側を使った w_update も監査で invalid になる
    ledger._append_entry_unchecked(
        path, "w_update", "偽の更新", "", ref=proposal["id"],
        approval_id=copied["id"], proposal_hash=fields["proposal_hash"],
        direction="north", eta=0.05,
    )
    audit = swarm.monthly_audit_path(path)
    assert audit["w_updates"][0]["approval_signature"] == "valid"
    assert audit["w_updates"][0]["approved"]
    assert audit["w_updates"][1]["approval_signature"] == "invalid"
    assert not audit["w_updates"][1]["approved"]
    assert len(audit["w_updates_invalid_signature"]) == 1


# nonce／expires_at が欠けた署名や、期限切れの承認は無効であること
def test_expired_or_incomplete_approval_is_invalid(pinned, tmp_path):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    proposal = swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)

    # 期限切れ（8日前に署名し、期限は1日前）の承認
    signed_at = iso_after(now_iso(), -8)
    fields = signed_approval_fields(
        key_path, proposal, signed_at=signed_at, expires_at=iso_after(signed_at, 7)
    )
    append_human_decision(path, proposal, **fields)
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal["id"], "", "")

    # nonce を落とした記録（署名自体は本物でも形式不備で無効）
    fields = signed_approval_fields(key_path, proposal)
    fields.pop("nonce")
    append_human_decision(path, proposal, **fields)
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal["id"], "", "")

    # 正しい署名つき承認なら通る
    append_human_decision(path, proposal, **signed_approval_fields(key_path, proposal))
    assert swarm.append_w_update(path, proposal["id"], "", "")["kind"] == "w_update"


# 署名設定後：抑制解除には現在の抑制に結びついた署名が要ること。
# 別の抑制に対する解除署名・期限切れ署名は通らないこと
def test_suppression_release_requires_signature(pinned, tmp_path):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    suppression = swarm.append_emotion(path, "感情", "", value=90)
    # 署名なしの解除は拒否される
    with pytest.raises(ValueError):
        swarm.append_emotion(path, "感情", "", value=10, channel="waiting-ui")

    signed_at = now_iso()
    expires_at = iso_after(signed_at, 1)
    # 別の抑制（存在しない suppression_id）に対する解除署名は通らない
    wrong_signature = signing.sign_payload(
        key_path,
        signing.canonical_payload(signing.release_payload(10.0, signed_at, "other-suppression", expires_at)),
        "release",
    )
    with pytest.raises(ValueError):
        swarm.append_emotion(
            path, "感情", "", value=10, channel="waiting-ui",
            signature=wrong_signature, signed_at=signed_at,
            suppression_id="other-suppression", expires_at=expires_at,
        )

    # 期限切れの解除署名は通らない
    old_signed_at = iso_after(now_iso(), -2)
    old_expires_at = iso_after(old_signed_at, 1)
    expired_signature = signing.sign_payload(
        key_path,
        signing.canonical_payload(signing.release_payload(
            10.0, old_signed_at, suppression["id"], old_expires_at
        )),
        "release",
    )
    with pytest.raises(ValueError):
        swarm.append_emotion(
            path, "感情", "", value=10, channel="waiting-ui",
            signature=expired_signature, signed_at=old_signed_at,
            suppression_id=suppression["id"], expires_at=old_expires_at,
        )

    # 現在の抑制に対する期限内の署名つき解除は通る
    signature = signing.sign_payload(
        key_path,
        signing.canonical_payload(signing.release_payload(
            10.0, signed_at, suppression["id"], expires_at
        )),
        "release",
    )
    entry = swarm.append_emotion(
        path, "感情", "", value=10, channel="waiting-ui",
        signature=signature, signed_at=signed_at,
        suppression_id=suppression["id"], expires_at=expires_at,
    )
    assert entry["kind"] == "emotion"
    audit = swarm.monthly_audit_path(path)
    assert audit["suppression_releases"][0]["signature"] == "valid"
    assert audit["suppression_releases"][0]["suppression_id"] == suppression["id"]

    # 再び抑制に入ったら、前の解除署名は新しい抑制には使えない
    swarm.append_emotion(path, "感情", "", value=90)
    with pytest.raises(ValueError):
        swarm.append_emotion(
            path, "感情", "", value=10, channel="waiting-ui",
            signature=signature, signed_at=signed_at,
            suppression_id=suppression["id"], expires_at=expires_at,
        )


# チェックポイント：fingerprint 一致＋署名検証を通るものだけ書け、監査で valid と出ること
def test_checkpoint_signed(pinned, tmp_path):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    head_hash = ledger.verify_chain(path)["head_hash"]
    fingerprint = signing.fingerprint_of(public_key)
    signed_at = now_iso()
    signature = signing.sign_payload(
        key_path,
        signing.canonical_payload(signing.checkpoint_payload(head_hash, signed_at, fingerprint)),
        "checkpoint",
    )
    entry = swarm.append_checkpoint(path, head_hash, signature, signed_at, fingerprint)
    assert entry["kind"] == "checkpoint"
    assert entry["fingerprint"] == fingerprint
    # 別の head_hash への署名流用は書けない
    with pytest.raises(ValueError):
        swarm.append_checkpoint(path, "0" * 64, signature, signed_at, fingerprint)
    # fingerprint が keyring と違うものは書けない
    with pytest.raises(ValueError):
        swarm.append_checkpoint(path, head_hash, signature, signed_at, "SHA256:other")
    audit = swarm.monthly_audit_path(path)
    assert audit["checkpoints"][0]["signature"] == "valid"
    assert audit["checkpoints_invalid"] == []


# 署名強制の記録後は、定数を空に戻すダウングレードで素通りできないこと
def test_enforcement_latch_blocks_downgrade(pinned, tmp_path, monkeypatch, capsys):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    proposal = swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    append_human_decision(path, proposal)
    fingerprint = signing.fingerprint_of(public_key)

    # CLI で enforcement に署名して記録する（--yes で確認省略）
    assert signing.main([
        "sign-enforcement", "--key", key_path, "--fingerprint", fingerprint, "--yes",
    ]) == 0
    # CLI の出力 JSON
    out = json.loads(capsys.readouterr().out)
    entry = swarm.append_signing_enforcement(
        path, out["signature"], out["signed_at"], out["fingerprint"], out["nonce"]
    )
    assert entry["kind"] == "signing_enforcement"
    # 同じ enforcement の再記録と、汎用経路での記録は拒否される
    with pytest.raises(ValueError):
        swarm.append_signing_enforcement(
            path, out["signature"], out["signed_at"], out["fingerprint"], out["nonce"]
        )
    with pytest.raises(ValueError):
        ledger.append_entry(path, "signing_enforcement", "偽", "")
    audit = swarm.monthly_audit_path(path)
    assert audit["keyring"]["enforced"] and not audit["keyring"]["downgrade_detected"]
    assert audit["signing_enforcements"][0]["signature"] == "valid"

    # 抑制状態を作ってから、定数を空に戻す（ダウングレード）
    swarm.append_emotion(path, "感情", "", value=90)
    monkeypatch.setattr(signing, "PINNED_PUBLIC_KEY", "")
    monkeypatch.setattr(signing, "PINNED_FINGERPRINT", "")
    # W更新・抑制解除・チェックポイントはすべて停止する
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal["id"], "", "")
    with pytest.raises(ValueError):
        swarm.append_emotion(path, "感情", "", value=10, channel="waiting-ui")
    with pytest.raises(ValueError):
        swarm.append_checkpoint(path, "0" * 64, "dummy-signature", now_iso(), fingerprint)
    # 監査でも enforced／downgrade_detected が出る
    audit = swarm.monthly_audit_path(path)
    assert audit["keyring"]["enforced"] and audit["keyring"]["downgrade_detected"]
    assert not audit["keyring"]["configured"]


# CLI sign-approval：台帳から提案を読み、中身を表示して確認してから署名すること
def test_cli_sign_approval_shows_proposal_and_confirms(pinned, tmp_path, monkeypatch, capsys):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    proposal = swarm.append_w_proposal(
        path, "北へ進む提案", "本文", direction="north", eta=0.05
    )
    argv = [
        "sign-approval", "--key", key_path, "--ledger", str(path),
        "--proposal-id", proposal["id"], "--decision", "adopted",
    ]

    # 確認で n と答えたら署名しない
    monkeypatch.setattr("builtins.input", lambda: "n")
    assert signing.main(argv) == 1
    captured = capsys.readouterr()
    assert "北へ進む提案" in captured.err
    assert "north" in captured.err and "0.05" in captured.err
    assert "nonce:" in captured.err and "expires_at:" in captured.err
    assert "signature" not in captured.out

    # --yes なら確認を省略して署名し、出力の nonce／expires_at で承認が通る
    assert signing.main(argv + ["--yes"]) == 0
    captured = capsys.readouterr()
    assert "北へ進む提案" in captured.err
    out = json.loads(captured.out)
    assert out["proposal_hash"] == swarm._proposal_hash(proposal)
    assert len(out["nonce"]) >= signing.NONCE_MIN_LENGTH
    # 既定の期限は署名時刻＋2日
    assert signing.parse_iso_datetime(out["expires_at"]) - signing.parse_iso_datetime(out["signed_at"]) == timedelta(days=2)
    append_human_decision(
        path, proposal,
        proposal_hash=out["proposal_hash"], signed_at=out["signed_at"],
        expires_at=out["expires_at"], nonce=out["nonce"], signature=out["signature"],
    )
    assert swarm.append_w_update(path, proposal["id"], "", "")["kind"] == "w_update"

    # 存在しない提案には署名しない
    assert signing.main([
        "sign-approval", "--key", key_path, "--ledger", str(path),
        "--proposal-id", "no-such-proposal", "--decision", "adopted", "--yes",
    ]) == 2
    capsys.readouterr()


# CLI sign-release／sign-checkpoint：対象を表示し、必須引数と出力形式を守ること
def test_cli_sign_release_and_checkpoint(pinned, tmp_path, capsys):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    suppression = swarm.append_emotion(path, "感情", "", value=90)

    # --suppression-id が無いと引数エラーになる
    with pytest.raises(SystemExit):
        signing.main(["sign-release", "--key", key_path, "--value", "10", "--yes"])
    capsys.readouterr()

    assert signing.main([
        "sign-release", "--key", key_path, "--value", "10",
        "--suppression-id", suppression["id"], "--yes",
    ]) == 0
    captured = capsys.readouterr()
    assert suppression["id"] in captured.err
    out = json.loads(captured.out)
    # 既定の期限は署名時刻＋1時間
    assert signing.parse_iso_datetime(out["expires_at"]) - signing.parse_iso_datetime(out["signed_at"]) == timedelta(hours=1)
    entry = swarm.append_emotion(
        path, "感情", "", value=10, channel="waiting-ui",
        signature=out["signature"], signed_at=out["signed_at"],
        suppression_id=out["suppression_id"], expires_at=out["expires_at"],
    )
    assert entry["kind"] == "emotion"

    # --fingerprint が無いと引数エラーになる
    head_hash = ledger.verify_chain(path)["head_hash"]
    with pytest.raises(SystemExit):
        signing.main([
            "sign-checkpoint", "--key", key_path, "--head-hash", head_hash, "--yes",
        ])
    capsys.readouterr()

    fingerprint = signing.fingerprint_of(public_key)
    assert signing.main([
        "sign-checkpoint", "--key", key_path, "--head-hash", head_hash,
        "--fingerprint", fingerprint, "--yes",
    ]) == 0
    captured = capsys.readouterr()
    assert head_hash in captured.err and fingerprint in captured.err
    out = json.loads(captured.out)
    entry = swarm.append_checkpoint(
        path, out["head_hash"], out["signature"], out["signed_at"], out["fingerprint"]
    )
    assert entry["kind"] == "checkpoint"


# 鍵未設定の間は従来動作（未署名承認でW更新でき、監査は not-configured と示す）
def test_unconfigured_legacy_behavior(tmp_path, monkeypatch):
    monkeypatch.setattr(signing, "PINNED_PUBLIC_KEY", "")
    monkeypatch.setattr(signing, "PINNED_FINGERPRINT", "")
    path = tmp_path / "ledger.jsonl"
    proposal = swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    append_human_decision(path, proposal)
    update = swarm.append_w_update(path, proposal["id"], "", "")
    assert update["kind"] == "w_update"
    audit = swarm.monthly_audit_path(path)
    assert not audit["keyring"]["configured"]
    assert not audit["keyring"]["enforced"]
    assert not audit["keyring"]["downgrade_detected"]
    assert audit["w_updates"][0]["approval_signature"] == "not-configured"
    assert audit["w_updates"][0]["approved"]


# 署名は本物でも署名外の項目（approval_channel 等）が不正なコピーを
# 先に追記しても、nonce を消費せず正規の承認が通ること
def test_invalid_outside_fields_copy_does_not_consume_nonce(pinned, tmp_path):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    proposal = swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    fields = signed_approval_fields(key_path, proposal)
    # 署名コピー＋署名外の項目だけ不正（人間チャネルでない・ref_scope 外部）
    ledger.append_decision(
        path, proposal["id"], "妨害コピー", "", decision="adopted",
        votes=[{"lineage": "human", "vote": "for"}],
        counterevidence=False, decided_by="human",
        approval_channel="", ref_scope="external", **fields,
    )
    append_human_decision(path, proposal, **fields)
    assert swarm.append_w_update(path, proposal["id"], "", "")["kind"] == "w_update"


# adopted／rejected を逆順に追記しても signed_at の新しいほうが正になること
def test_latest_decision_by_signed_at_not_append_order(pinned, tmp_path):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    proposal = swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    older = iso_after(now_iso(), -0.01)
    newer = now_iso()
    # 新しい rejected を先に、古い adopted を後に追記する（順序の入れ替え）
    append_human_decision(
        path, proposal, decision="rejected",
        **signed_approval_fields(key_path, proposal, decision="rejected", signed_at=newer),
    )
    append_human_decision(
        path, proposal, decision="adopted",
        **signed_approval_fields(key_path, proposal, decision="adopted", signed_at=older),
    )
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal["id"], "", "")


# 71〜84 の維持記録では解除署名が無効にならず、|E|>=85 の記録では
# suppression_id が更新されて再署名が要ること。監査に更新回数が出ること
def test_suppression_id_updates_only_at_85(pinned, tmp_path):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    suppression = swarm.append_emotion(path, "感情", "", value=90)
    # 75 は抑制を維持するが suppression_id は更新しない
    swarm.append_emotion(path, "感情", "", value=75)
    signed_at = now_iso()
    expires_at = iso_after(signed_at, 1)
    signature = signing.sign_payload(
        key_path,
        signing.canonical_payload(signing.release_payload(
            10.0, signed_at, suppression["id"], expires_at
        )),
        "release",
    )
    entry = swarm.append_emotion(
        path, "感情", "", value=10, channel="waiting-ui",
        signature=signature, signed_at=signed_at,
        suppression_id=suppression["id"], expires_at=expires_at,
    )
    assert entry["kind"] == "emotion"
    # 再抑制後に |E|>=85 が続くと suppression_id が更新される
    first = swarm.append_emotion(path, "感情", "", value=90)
    second = swarm.append_emotion(path, "感情", "", value=92)
    audit = swarm.monthly_audit_path(path)
    assert audit["suppression_id_updates"] == 1
    assert audit["suppression_releases"][0]["signature"] == "valid"
    # 古い suppression_id への解除署名は通らない
    old_signature = signing.sign_payload(
        key_path,
        signing.canonical_payload(signing.release_payload(
            10.0, signed_at, first["id"], expires_at
        )),
        "release",
    )
    with pytest.raises(ValueError):
        swarm.append_emotion(
            path, "感情", "", value=10, channel="waiting-ui",
            signature=old_signature, signed_at=signed_at,
            suppression_id=first["id"], expires_at=expires_at,
        )
    assert second["id"] != first["id"]


# 正しい approval_id で中身だけ違う直接追記が先にあっても、
# 正規の更新が通ること（監査でも妨害側は approved にならない）
def test_fake_w_update_does_not_consume_approval(pinned, tmp_path):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    proposal = swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    fields = signed_approval_fields(key_path, proposal)
    approval = append_human_decision(path, proposal, **fields)
    ledger._append_entry_unchecked(
        path, "w_update", "妨害", "", ref=proposal["id"],
        approval_id=approval["id"], proposal_hash="0" * 64,
        direction="south", eta=0.05,
    )
    assert swarm.append_w_update(path, proposal["id"], "", "")["kind"] == "w_update"
    audit = swarm.monthly_audit_path(path)
    assert not audit["w_updates"][0]["approved"]
    assert audit["w_updates"][1]["approved"]


# release_payload と正規化JSONは NaN・Infinity を署名対象にしないこと
# （2026-12-12 レビュアー役エージェント補足）
def test_release_payload_rejects_non_finite():
    signed_at = now_iso()
    expires_at = iso_after(signed_at, 1)
    for bad in (float("nan"), float("inf"), float("-inf"), True, "10"):
        with pytest.raises(ValueError):
            signing.release_payload(bad, signed_at, "suppression-1", expires_at)
    with pytest.raises(ValueError):
        signing.canonical_payload({"value": float("nan")})
    # 有限の値は従来どおり
    payload = signing.release_payload(10, signed_at, "suppression-1", expires_at)
    assert payload["value"] == 10.0


# 検証結果は valid／invalid／unverifiable に分かれ、監査でも
# 「署名が合わない」と「検証できなかった」が混ざらないこと
# （2026-12-12 レビュアー役エージェント補足）
def test_verify_status_distinguishes_unverifiable(pinned, tmp_path, monkeypatch):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    head_hash = ledger.verify_chain(path)["head_hash"]
    fingerprint = signing.fingerprint_of(public_key)
    signed_at = now_iso()
    payload = signing.canonical_payload(
        signing.checkpoint_payload(head_hash, signed_at, fingerprint)
    )
    signature = signing.sign_payload(key_path, payload, "checkpoint")
    assert signing.verify_signature_status(public_key, payload, signature, "checkpoint") == "valid"
    # 内容が違う署名は invalid
    forged = signing.canonical_payload(
        signing.checkpoint_payload("0" * 64, signed_at, fingerprint)
    )
    assert signing.verify_signature_status(public_key, forged, signature, "checkpoint") == "invalid"
    swarm.append_checkpoint(path, head_hash, signature, signed_at, fingerprint)

    # ssh-keygen が時間切れになる状況では unverifiable（invalid と分ける）
    def timing_out(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=30)

    monkeypatch.setattr(signing.subprocess, "run", timing_out)
    assert signing.verify_signature_status(public_key, payload, signature, "checkpoint") == "unverifiable"
    # 真偽だけの入口では従来どおり False（fail-closed）
    assert not signing.verify_signature(public_key, payload, signature, "checkpoint")
    audit = swarm.monthly_audit_path(path)
    assert audit["checkpoints"][0]["signature"] == "unverifiable"
    assert audit["checkpoints_invalid"] == []
    assert len(audit["checkpoints_unverifiable"]) == 1


# 同じ signed_at で adopted／rejected が食い違うと W更新は拒否され、
# 後刻の新しい nonce の再承認では通ること（2026-12-12 レビュアー役エージェント再レビュー）。
# 食い違う2件はどちらも完全有効なので各々の nonce は「1回目」として
# 消費される（重複扱いにはならない）が、新しい nonce の再承認は塞がれない
def test_same_signed_at_conflict_then_reapproval(pinned, tmp_path):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    proposal = swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    # 食い違う2件の共通の署名時刻（少し過去）
    base_dt = datetime.now(timezone.utc) - timedelta(seconds=60)
    same_signed_at = base_dt.isoformat()
    append_human_decision(
        path, proposal, decision="adopted",
        **signed_approval_fields(key_path, proposal, decision="adopted", signed_at=same_signed_at),
    )
    append_human_decision(
        path, proposal, decision="rejected",
        **signed_approval_fields(key_path, proposal, decision="rejected", signed_at=same_signed_at),
    )
    # どちらも重複（2件目）扱いにはならない＝各 nonce は1回目として消費される
    entries = ledger.list_entries(path)
    assert swarm._duplicate_decision_indices(entries, swarm._keyring_for(path)) == set()
    # 同時刻で採否が食い違うため意図を特定できず、W更新は拒否される
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal["id"], "", "")

    # 後刻に新しい nonce で再承認すれば通る（消費済み nonce に塞がれない）
    later_signed_at = (base_dt + timedelta(seconds=30)).isoformat()
    append_human_decision(
        path, proposal, decision="adopted",
        **signed_approval_fields(key_path, proposal, decision="adopted", signed_at=later_signed_at),
    )
    assert swarm.append_w_update(path, proposal["id"], "", "")["kind"] == "w_update"


# 監査の suppression_id_update_details に、更新した記録の書き手
# （source／channel）と直前の suppression_id が出ること
def test_audit_suppression_id_update_details(pinned, tmp_path):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    first = swarm.append_emotion(path, "感情", "", value=90, source="agent-a", channel="chat")
    second = swarm.append_emotion(path, "感情", "", value=92, source="agent-b", channel="cron")
    audit = swarm.monthly_audit_path(path)
    assert audit["suppression_id_updates"] == 1
    assert audit["suppression_id_update_details"] == [{
        "id": second["id"],
        "ts": second["ts"],
        "value": 92.0,
        "source": "agent-b",
        "channel": "cron",
        "previous_suppression_id": first["id"],
    }]


# 監査の signed_at_ts_skew は向きで分ける（2026-12-12 レビュアー役エージェント中）：
# signed_at が ts より未来で許容5分超だけを拾い、過去向きは skew に
# 出さず、有効期間の半分以上たってから追記されたものだけ
# signed_at_late_append に出すこと
def test_audit_signed_at_ts_skew(tmp_path, monkeypatch):
    monkeypatch.setattr(signing, "PINNED_PUBLIC_KEY", "")
    monkeypatch.setattr(signing, "PINNED_FINGERPRINT", "")
    # 基準時刻
    base_dt = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)

    def iso(minutes):
        return (base_dt + timedelta(minutes=minutes)).isoformat()

    entries = [
        # 11分未来（拾う。append 側で弾かれるはずの形）
        {"id": "d1", "kind": "decision", "ts": iso(0), "signed_at": iso(11)},
        # 3分未来（許容5分以内。拾わない）
        {"id": "d2", "kind": "decision", "ts": iso(0), "signed_at": iso(3)},
        # ちょうど5分未来（拾わない）
        {"id": "c1", "kind": "checkpoint", "ts": iso(0), "signed_at": iso(5)},
        # 6分未来（拾う）
        {"id": "s1", "kind": "signing_enforcement", "ts": iso(0), "signed_at": iso(6)},
        # signed_at が20分過去・有効期間60分（半分=30分以内。どちらにも出ない）
        {"id": "e1", "kind": "emotion", "ts": iso(0), "signed_at": iso(-20),
         "expires_at": iso(40), "value": 10},
        # signed_at が40分過去・有効期間60分（半分超。late_append に出る）
        {"id": "d3", "kind": "decision", "ts": iso(0), "signed_at": iso(-40),
         "expires_at": iso(20)},
        # signed_at が数時間過去でも expires_at 無し（対象外）
        {"id": "c2", "kind": "checkpoint", "ts": iso(0), "signed_at": iso(-600)},
        # signed_at 無しの emotion（対象外）
        {"id": "e2", "kind": "emotion", "ts": iso(0), "value": 10},
        # 承認：遅れ25時間・有効期間7日（半分=3.5日以内だが絶対値24時間超。
        # late_append に出る。2026-12-12 レビュアー役エージェント小）
        {"id": "d4", "kind": "decision", "ts": iso(0), "signed_at": iso(-25 * 60),
         "expires_at": iso(5 * 24 * 60 + 23 * 60)},
        # 承認：遅れ23時間・有効期間7日（どちらも超えない。出ない）
        {"id": "d5", "kind": "decision", "ts": iso(0), "signed_at": iso(-23 * 60),
         "expires_at": iso(6 * 24 * 60 + 60)},
        # 解除：遅れ70分・有効期間約24時間（半分以内だが絶対値1時間超。出る）
        {"id": "e3", "kind": "emotion", "ts": iso(0), "signed_at": iso(-70),
         "expires_at": iso(23 * 60 - 10), "value": 10},
        # 解除：遅れ50分・有効期間約24時間（どちらも超えない。出ない）
        {"id": "e4", "kind": "emotion", "ts": iso(0), "signed_at": iso(-50),
         "expires_at": iso(23 * 60 + 10), "value": 10},
    ]
    audit = swarm.monthly_audit(entries)
    assert audit["signed_at_ts_skew"] == [
        {"id": "d1", "kind": "decision", "ts": iso(0), "signed_at": iso(11), "skew_seconds": 660.0},
        {"id": "s1", "kind": "signing_enforcement", "ts": iso(0), "signed_at": iso(6), "skew_seconds": 360.0},
    ]
    assert audit["signed_at_late_append"] == [
        {"id": "d3", "kind": "decision", "ts": iso(0), "signed_at": iso(-40),
         "expires_at": iso(20), "delay_seconds": 2400.0, "validity_seconds": 3600.0},
        {"id": "d4", "kind": "decision", "ts": iso(0), "signed_at": iso(-25 * 60),
         "expires_at": iso(5 * 24 * 60 + 23 * 60),
         "delay_seconds": 25 * 3600.0, "validity_seconds": 7 * 24 * 3600.0},
        {"id": "e3", "kind": "emotion", "ts": iso(0), "signed_at": iso(-70),
         "expires_at": iso(23 * 60 - 10),
         "delay_seconds": 4200.0, "validity_seconds": 24 * 3600.0},
    ]


# signed_at が4分未来の承認は時計ずれ許容（5分）で通り、
# 30分未来の承認は従来どおり拒否されること。監査でも4分未来は承認済みになる
def test_signed_at_future_tolerance(pinned, tmp_path):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    proposal = swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    # 4分未来の署名時刻
    signed_at = (datetime.now(timezone.utc) + timedelta(minutes=4)).isoformat()
    append_human_decision(
        path, proposal,
        **signed_approval_fields(key_path, proposal, signed_at=signed_at),
    )
    assert swarm.append_w_update(path, proposal["id"], "", "")["kind"] == "w_update"
    audit = swarm.monthly_audit_path(path)
    assert audit["w_updates"][0]["approved"]
    assert audit["w_updates"][0]["approval_signature"] == "valid"

    # 30分未来は許容を超えるため拒否される
    proposal2 = swarm.append_w_proposal(path, "提案2", "本文", direction="north", eta=0.05)
    far_signed_at = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
    append_human_decision(
        path, proposal2,
        **signed_approval_fields(key_path, proposal2, signed_at=far_signed_at),
    )
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal2["id"], "", "")


# CLI の既定有効期限は承認2日・解除1時間で、上書きが効くこと。
# 署名成功時は stderr に「署名記録（手元に残す用）」1行が出て、
# stdout の JSON は機械可読のままであること（4コマンド全て）
def test_cli_default_expiry_and_signing_record_line(pinned, tmp_path, capsys):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    proposal = swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    suppression = swarm.append_emotion(path, "感情", "", value=90)
    fingerprint = signing.fingerprint_of(public_key)

    # 既定値の定数と、上書き（--expires-at 最優先、次に --valid-days）
    assert signing.APPROVAL_DEFAULT_VALID_DAYS == 2
    assert signing.RELEASE_DEFAULT_VALID_HOURS == 1
    signed_at = now_iso()
    assert signing._resolve_expires_at(signed_at, "", 5, signing.APPROVAL_DEFAULT_VALID_DAYS, signing.APPROVAL_MAX_VALID_DAYS) == iso_after(signed_at, 5)
    # 上限7日以内の上書き（上限超えは検証側でも弾かれるため作らせない）
    override = iso_after(signed_at, 6)
    assert signing._resolve_expires_at(signed_at, override, 5, signing.APPROVAL_DEFAULT_VALID_DAYS, signing.APPROVAL_MAX_VALID_DAYS) == override

    # sign-approval：既定2日＋署名記録1行（nonce／decision／expires_at を含む）
    assert signing.main([
        "sign-approval", "--key", key_path, "--ledger", str(path),
        "--proposal-id", proposal["id"], "--decision", "rejected", "--yes",
    ]) == 0
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert signing.parse_iso_datetime(out["expires_at"]) - signing.parse_iso_datetime(out["signed_at"]) == timedelta(days=2)
    # 署名記録はちょうど1行
    record_lines = [l for l in captured.err.splitlines() if l.startswith("署名記録（手元に残す用）:")]
    assert len(record_lines) == 1
    assert "kind=approval" in record_lines[0]
    assert f"signed_at={out['signed_at']}" in record_lines[0]
    assert f"nonce={out['nonce']}" in record_lines[0]
    assert "decision=rejected" in record_lines[0]
    assert f"expires_at={out['expires_at']}" in record_lines[0]
    # payload_hash（署名対象の正規化JSONの sha256）と鍵の指紋も入る
    expected_payload = signing.approval_payload(
        proposal["id"], out["proposal_hash"], "rejected",
        out["signed_at"], out["nonce"], out["expires_at"],
    )
    expected_hash = signing.hashlib.sha256(
        signing.canonical_payload(expected_payload)
    ).hexdigest()
    assert f"payload_hash={expected_hash}" in record_lines[0]
    assert f"fingerprint={fingerprint}" in record_lines[0]

    # sign-release：既定1時間＋署名記録1行（suppression_id／expires_at を含む）
    assert signing.main([
        "sign-release", "--key", key_path, "--value", "10",
        "--suppression-id", suppression["id"], "--yes",
    ]) == 0
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert signing.parse_iso_datetime(out["expires_at"]) - signing.parse_iso_datetime(out["signed_at"]) == timedelta(hours=1)
    record_lines = [l for l in captured.err.splitlines() if l.startswith("署名記録（手元に残す用）:")]
    assert len(record_lines) == 1
    assert "kind=release" in record_lines[0]
    assert f"suppression_id={suppression['id']}" in record_lines[0]
    assert f"expires_at={out['expires_at']}" in record_lines[0]
    assert "payload_hash=" in record_lines[0]
    assert f"fingerprint={fingerprint}" in record_lines[0]

    # sign-checkpoint：署名記録1行（head_hash／fingerprint を含む）
    head_hash = ledger.verify_chain(path)["head_hash"]
    assert signing.main([
        "sign-checkpoint", "--key", key_path, "--head-hash", head_hash,
        "--fingerprint", fingerprint, "--yes",
    ]) == 0
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    record_lines = [l for l in captured.err.splitlines() if l.startswith("署名記録（手元に残す用）:")]
    assert len(record_lines) == 1
    assert "kind=checkpoint" in record_lines[0]
    assert f"head_hash={head_hash}" in record_lines[0]
    assert f"fingerprint={fingerprint}" in record_lines[0]
    assert "payload_hash=" in record_lines[0]
    # fingerprint は重複しない
    assert record_lines[0].count("fingerprint=") == 1

    # sign-enforcement：署名記録1行（nonce／fingerprint を含む）
    assert signing.main([
        "sign-enforcement", "--key", key_path, "--fingerprint", fingerprint, "--yes",
    ]) == 0
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    record_lines = [l for l in captured.err.splitlines() if l.startswith("署名記録（手元に残す用）:")]
    assert len(record_lines) == 1
    assert "kind=enforcement" in record_lines[0]
    assert f"nonce={out['nonce']}" in record_lines[0]
    assert f"fingerprint={fingerprint}" in record_lines[0]
    assert "payload_hash=" in record_lines[0]

    # --record-file：同じ1行が手元のファイルへ追記される（写し漏れ防止）
    record_file = tmp_path / "signing-records.txt"
    assert signing.main([
        "sign-release", "--key", key_path, "--value", "10",
        "--suppression-id", suppression["id"], "--yes",
        "--record-file", str(record_file),
    ]) == 0
    captured = capsys.readouterr()
    record_lines = [l for l in captured.err.splitlines() if l.startswith("署名記録（手元に残す用）:")]
    assert len(record_lines) == 1
    assert record_file.read_text(encoding="utf-8") == record_lines[0] + "\n"


# 期限切れ承認は監査で invalid と混ぜず expired として別枠に出ること
# （2026-12-12 レビュアー役エージェント小指摘。未確認の expires_at で原因を混ぜない）
def test_expired_approval_is_separate_in_audit(pinned, tmp_path):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    proposal = swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    # 期限切れ（3日前に署名し、期限は1日前）の承認
    signed_at = iso_after(now_iso(), -3)
    fields = signed_approval_fields(
        key_path, proposal, signed_at=signed_at, expires_at=iso_after(signed_at, 2)
    )
    approval = append_human_decision(path, proposal, **fields)
    # 期限切れ承認を指す直接追記の w_update（通常経路では書けない）
    ledger._append_entry_unchecked(
        path, "w_update", proposal["title"], proposal["body"],
        ref=proposal["id"], approval_id=approval["id"],
        proposal_hash=swarm._proposal_hash(proposal),
        direction=proposal["direction"], eta=proposal["eta"],
    )
    audit = swarm.monthly_audit_path(path)
    assert audit["w_updates"][0]["approval_signature"] == "expired"
    assert not audit["w_updates"][0]["approved"]
    assert len(audit["w_updates_expired_signature"]) == 1
    assert audit["w_updates_invalid_signature"] == []


# 署名の有効期間の上限は検証側にあること（CLI 既定に頼らない）。
# 長すぎる解除署名（365日）と未来の signed_at の解除署名は拒否され、
# 長すぎる承認署名（上限7日超）は承認に数えず nonce も消費しないこと。
# 2026-12-12 レビュアー役エージェント再レビュー中1
def test_signature_validity_caps_enforced_by_verifier(pinned, tmp_path):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    suppression = swarm.append_emotion(path, "感情", "", value=90)
    signed_at = now_iso()

    # 有効期間365日の解除署名は拒否される
    long_expires = iso_after(signed_at, 365)
    long_signature = signing.sign_payload(
        key_path,
        signing.canonical_payload(signing.release_payload(
            10.0, signed_at, suppression["id"], long_expires
        )),
        "release",
    )
    with pytest.raises(ValueError):
        swarm.append_emotion(
            path, "感情", "", value=10, channel="waiting-ui",
            signature=long_signature, signed_at=signed_at,
            suppression_id=suppression["id"], expires_at=long_expires,
        )

    # signed_at が2日先の解除署名は拒否される
    future_signed = iso_after(signed_at, 2)
    future_expires = iso_after(future_signed, 1 / 24)
    future_signature = signing.sign_payload(
        key_path,
        signing.canonical_payload(signing.release_payload(
            10.0, future_signed, suppression["id"], future_expires
        )),
        "release",
    )
    with pytest.raises(ValueError):
        swarm.append_emotion(
            path, "感情", "", value=10, channel="waiting-ui",
            signature=future_signature, signed_at=future_signed,
            suppression_id=suppression["id"], expires_at=future_expires,
        )

    # 上限ちょうど（24時間）の解除署名は通る
    cap_expires = iso_after(signed_at, 1)
    cap_signature = signing.sign_payload(
        key_path,
        signing.canonical_payload(signing.release_payload(
            10.0, signed_at, suppression["id"], cap_expires
        )),
        "release",
    )
    entry = swarm.append_emotion(
        path, "感情", "", value=10, channel="waiting-ui",
        signature=cap_signature, signed_at=signed_at,
        suppression_id=suppression["id"], expires_at=cap_expires,
    )
    assert entry["kind"] == "emotion"
    assert swarm.monthly_audit_path(path)["suppression_releases"][0]["signature"] == "valid"

    # 有効期間が上限7日を超える承認署名は承認に数えない。
    # nonce を消費しないので、後から正規の承認を出せば通る
    proposal = swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    long_fields = signed_approval_fields(
        key_path, proposal, signed_at=signed_at, expires_at=iso_after(signed_at, 30)
    )
    append_human_decision(path, proposal, **long_fields)
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal["id"], "", "")
    append_human_decision(path, proposal, **signed_approval_fields(key_path, proposal))
    assert swarm.append_w_update(path, proposal["id"], "", "")["kind"] == "w_update"

    # 承認の境界：ちょうど7日は通り、7日＋1秒は承認に数えない
    # （< と ≤ の取り違え検出。2026-12-12 レビュアー役エージェント小）
    proposal_cap = swarm.append_w_proposal(path, "提案・境界", "本文", direction="north", eta=0.05)
    append_human_decision(path, proposal_cap, **signed_approval_fields(
        key_path, proposal_cap, signed_at=signed_at, expires_at=iso_after(signed_at, 7),
    ))
    assert swarm.append_w_update(path, proposal_cap["id"], "", "")["kind"] == "w_update"
    proposal_over = swarm.append_w_proposal(path, "提案・境界超え", "本文", direction="north", eta=0.05)
    append_human_decision(path, proposal_over, **signed_approval_fields(
        key_path, proposal_over, signed_at=signed_at,
        expires_at=iso_after(signed_at, 7 + 1 / 86400),
    ))
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal_over["id"], "", "")

    # CLI 側も上限を超える期限では署名を作らせない
    with pytest.raises(ValueError):
        signing._resolve_expires_at(
            signed_at, "", 365, signing.RELEASE_DEFAULT_VALID_HOURS / 24,
            signing.RELEASE_MAX_VALID_HOURS / 24,
        )
    with pytest.raises(ValueError):
        signing._resolve_expires_at(
            signed_at, iso_after(signed_at, 30), None,
            signing.APPROVAL_DEFAULT_VALID_DAYS, signing.APPROVAL_MAX_VALID_DAYS,
        )


# --record-file の事前確認は実際に追記モードで開く形で、署名後の記録
# 書き込みが失敗しても署名JSONは出て、終了コードは0以外になること
# （署名を捨てて再署名させない。2026-12-12 レビュアー役エージェント再レビュー小）
def test_record_file_failure_keeps_signature(pinned, tmp_path, capsys, monkeypatch):
    key_path, public_key = pinned
    path = tmp_path / "ledger.jsonl"
    suppression = swarm.append_emotion(path, "感情", "", value=90)
    # 事前確認の後に書けなくなった状況を再現する（確認だけ無効化し、
    # record-file にはディレクトリを渡して追記を失敗させる）
    monkeypatch.setattr(signing, "_check_record_file", lambda record_file: None)
    rc = signing.main([
        "sign-release", "--key", key_path, "--value", "10",
        "--suppression-id", suppression["id"], "--yes",
        "--record-file", str(tmp_path),
    ])
    captured = capsys.readouterr()
    assert rc == 3
    # 署名JSONはそのまま出る（機械可読のまま）
    out = json.loads(captured.out)
    assert out["signature"]
    # 記録1行と警告が stderr に出る
    assert "署名記録（手元に残す用）:" in captured.err
    assert "record-file へ書けませんでした" in captured.err


# テスト用の一時鍵ペアをもう1つ作る（ローテーション先の新鍵用）
def make_temp_key(folder, name):
    key_path = folder / name
    subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", signing.IDENTITY, "-f", str(key_path)],
        check=True, capture_output=True,
    )
    public_key = Path(str(key_path) + ".pub").read_text(encoding="utf-8").strip()
    return str(key_path), public_key


# enforcement を記録した状態にする（旧鍵 pinned 前提）
def record_enforcement(path, key_path, public_key):
    signed_at = now_iso()
    nonce = secrets.token_hex(16)
    fingerprint = signing.fingerprint_of(public_key)
    signature = signing.sign_payload(
        key_path,
        signing.canonical_payload(signing.enforcement_payload(fingerprint, signed_at, nonce)),
        "enforcement",
    )
    return swarm.append_signing_enforcement(
        path, signature=signature, signed_at=signed_at,
        fingerprint=fingerprint, nonce=nonce,
    )


# ローテーション署名JSON（sign-rotation 出力相当）を作る。
# 署名対象には署名時点の台帳 head_hash が入る（path の現在の末尾）
def rotation_fields(path, old_key_path, old_public_key, new_public_key, signed_at=None, nonce=None):
    signed_at = signed_at or now_iso()
    nonce = nonce or secrets.token_hex(16)
    old_fingerprint = signing.fingerprint_of(old_public_key)
    new_fingerprint = signing.fingerprint_of(new_public_key)
    ledger_head_hash = ledger.verify_chain(path)["head_hash"]
    signature = signing.sign_payload(
        old_key_path,
        signing.canonical_payload(signing.rotation_payload(
            old_fingerprint,
            signing.normalize_public_key(new_public_key),
            new_fingerprint, signed_at, nonce, ledger_head_hash,
        )),
        "rotation",
    )
    return {
        "old_public_key": signing.normalize_public_key(old_public_key),
        "new_public_key": signing.normalize_public_key(new_public_key),
        "old_fingerprint": old_fingerprint,
        "new_fingerprint": new_fingerprint,
        "signed_at": signed_at,
        "nonce": nonce,
        "ledger_head_hash": ledger_head_hash,
        "signature": signature,
    }


# 3か所を新鍵へ書き換えた状態にする（ローテーション手順の3）
def repin(tmp_path, monkeypatch, public_key):
    monkeypatch.setattr(signing, "PINNED_PUBLIC_KEY", signing.normalize_public_key(public_key))
    monkeypatch.setattr(signing, "PINNED_FINGERPRINT", signing.fingerprint_of(public_key))
    write_keyring_files(tmp_path, public_key)


# 鍵ローテーション：旧鍵署名で新鍵へ移行でき、移行前の承認も
# 連鎖上の旧鍵で検証され、監査でも invalid にならないこと
def test_key_rotation_chain(pinned, tmp_path, monkeypatch):
    old_key_path, old_public_key = pinned
    path = tmp_path / "entries.jsonl"
    record_enforcement(path, old_key_path, old_public_key)
    # 移行前の承認つきW更新
    proposal = swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    append_human_decision(path, proposal, **signed_approval_fields(old_key_path, proposal))
    swarm.append_w_update(path, proposal["id"], "更新", "")
    # 新鍵生成→旧鍵でローテーション署名→3か所書き換え→記録
    new_key_path, new_public_key = make_temp_key(tmp_path, "etriel-test-key-new")
    fields = rotation_fields(path, old_key_path, old_public_key, new_public_key)
    repin(tmp_path, monkeypatch, new_public_key)
    entry = swarm.append_key_rotation(path, **fields)
    assert entry["kind"] == "key_rotation"
    # 同じローテーションの再記録は拒否される
    with pytest.raises(ValueError):
        swarm.append_key_rotation(path, **fields)
    # 新鍵での承認が通り、W更新まで進める
    proposal2 = swarm.append_w_proposal(path, "提案2", "本文", direction="south", eta=0.05)
    append_human_decision(path, proposal2, **signed_approval_fields(new_key_path, proposal2))
    swarm.append_w_update(path, proposal2["id"], "更新2", "")
    # 監査：連鎖の先頭は新指紋、escape hatch ではなく、invalid も無い。
    # 移行前のW更新も承認済みとして数えられる
    audit = swarm.monthly_audit_path(path)
    assert audit["keyring"]["key_chain_head_fingerprint"] == signing.fingerprint_of(new_public_key)
    assert audit["keyring"]["key_rotation_escape_hatch"] is False
    assert audit["key_rotations_invalid"] == []
    assert audit["keyring"]["enforcement_fingerprint_mismatch"] is False
    assert all(w["approved"] for w in audit["w_updates"])
    assert audit["signing_enforcements_invalid"] == []


# 鍵ローテーションの異常系：3か所が新鍵でない・連鎖の先頭と合わない・
# 旧鍵でない鍵の署名は記録できないこと。汎用経路でも書けないこと
def test_key_rotation_rejects_invalid(pinned, tmp_path, monkeypatch):
    old_key_path, old_public_key = pinned
    path = tmp_path / "entries.jsonl"
    record_enforcement(path, old_key_path, old_public_key)
    new_key_path, new_public_key = make_temp_key(tmp_path, "etriel-test-key-new")
    fields = rotation_fields(path, old_key_path, old_public_key, new_public_key)
    # 3か所がまだ旧鍵のままでは記録できない
    with pytest.raises(ValueError):
        swarm.append_key_rotation(path, **fields)
    repin(tmp_path, monkeypatch, new_public_key)
    # 署名を壊すと記録できない
    broken = dict(fields, signature=fields["signature"].replace("AAAA", "BBBB", 1))
    with pytest.raises(ValueError):
        swarm.append_key_rotation(path, **broken)
    # 汎用の append_entry では key_rotation を書けない
    with pytest.raises(ValueError):
        ledger.append_entry(path, "key_rotation", "偽", "")
    # 正規の記録後は、別の新鍵への二重ローテーション（先頭不一致）も弾く
    swarm.append_key_rotation(path, **fields)
    third_key_path, third_public_key = make_temp_key(tmp_path, "etriel-test-key-third")
    stale = rotation_fields(path, old_key_path, old_public_key, third_public_key)
    repin(tmp_path, monkeypatch, third_public_key)
    with pytest.raises(ValueError):
        swarm.append_key_rotation(path, **stale)


# 旧鍵紛失時の escape hatch：3か所書き換え＋新しい enforcement で
# 進めるようになるが、監査で escape hatch として検出されること
def test_key_rotation_escape_hatch_detected_in_audit(pinned, tmp_path, monkeypatch):
    old_key_path, old_public_key = pinned
    path = tmp_path / "entries.jsonl"
    record_enforcement(path, old_key_path, old_public_key)
    # 旧鍵を失くした想定：新鍵へ3か所を書き換えただけでは止まる
    new_key_path, new_public_key = make_temp_key(tmp_path, "etriel-test-key-new")
    repin(tmp_path, monkeypatch, new_public_key)
    proposal = swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    append_human_decision(path, proposal, **signed_approval_fields(new_key_path, proposal))
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal["id"], "更新", "")
    # 新しい enforcement を記録しても、それより前に記録された承認は
    # 位置基準で数えない（新しい根の前に持ち込んだ承認を通さない）
    record_enforcement(path, new_key_path, new_public_key)
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal["id"], "更新", "")
    # enforcement の後に改めて承認を記録すれば進める
    append_human_decision(path, proposal, **signed_approval_fields(new_key_path, proposal))
    swarm.append_w_update(path, proposal["id"], "更新", "")
    # 監査では escape hatch として検出され、即時警告にも出る
    audit = swarm.monthly_audit_path(path)
    assert audit["keyring"]["key_rotation_escape_hatch"] is True
    assert audit["keyring"]["key_chain_head_fingerprint"] == signing.fingerprint_of(new_public_key)
    assert len(audit["keyring"]["key_root_changes"]) == 1
    alerts = swarm.signing_alerts(ledger.list_entries(path))
    assert [a["kind"] for a in alerts] == ["key_root_changed"]


# sign-rotation CLI：旧鍵で署名したJSONが出力され、そのまま
# append_key_rotation に渡せること
def test_sign_rotation_cli(pinned, tmp_path, monkeypatch, capsys):
    old_key_path, old_public_key = pinned
    path = tmp_path / "entries.jsonl"
    record_enforcement(path, old_key_path, old_public_key)
    new_key_path, new_public_key = make_temp_key(tmp_path, "etriel-test-key-new")
    rc = signing.main([
        "sign-rotation", "--key", old_key_path,
        "--new-pub", new_key_path + ".pub", "--ledger", str(path), "--yes",
    ])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["old_fingerprint"] == signing.fingerprint_of(old_public_key)
    assert data["new_fingerprint"] == signing.fingerprint_of(new_public_key)
    assert data["ledger_head_hash"] == ledger.verify_chain(path)["head_hash"]
    repin(tmp_path, monkeypatch, new_public_key)
    entry = swarm.append_key_rotation(path, **data)
    assert entry["kind"] == "key_rotation"


# ローテーション後の旧鍵署名の持ち込み防止（2026-12-13 レビュアー役エージェント
# レビュー高1）：A→B→C の連鎖で、A 時代に記録された承認は監査で
# valid のまま、B／C 時代に A・B で新しく署名した承認は、貼り戻しでも
# 直接追記でも数えない。signed_at を過去に偽っても位置基準で弾く
def test_key_rotation_old_key_new_approval_rejected(pinned, tmp_path, monkeypatch):
    a_key_path, a_public_key = pinned
    path = tmp_path / "entries.jsonl"
    record_enforcement(path, a_key_path, a_public_key)
    # A 時代の承認つきW更新
    proposal_a = swarm.append_w_proposal(path, "提案A", "本文", direction="north", eta=0.05)
    append_human_decision(path, proposal_a, **signed_approval_fields(a_key_path, proposal_a))
    swarm.append_w_update(path, proposal_a["id"], "更新A", "")
    # A→B
    b_key_path, b_public_key = make_temp_key(tmp_path, "etriel-test-key-b")
    fields_ab = rotation_fields(path, a_key_path, a_public_key, b_public_key)
    repin(tmp_path, monkeypatch, b_public_key)
    swarm.append_key_rotation(path, **fields_ab)
    # B→C
    c_key_path, c_public_key = make_temp_key(tmp_path, "etriel-test-key-c")
    fields_bc = rotation_fields(path, b_key_path, b_public_key, c_public_key)
    repin(tmp_path, monkeypatch, c_public_key)
    swarm.append_key_rotation(path, **fields_bc)
    # C 時代に A／B で署名した承認の貼り戻しは、signed_at が
    # ローテーション前でも拒否される
    proposal_c = swarm.append_w_proposal(path, "提案C", "本文", direction="south", eta=0.05)
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    for old_key_path in (a_key_path, b_key_path):
        data = {
            "proposal_id": proposal_c["id"],
            "decision": "adopted",
            **signed_approval_fields(
                old_key_path, proposal_c, signed_at=past,
                expires_at=iso_after(past, 2),
            ),
        }
        with pytest.raises(ValueError):
            swarm.record_signed_approval(path, data)
    # 直接追記した A 署名の decision も承認に数えない
    append_human_decision(path, proposal_c, **signed_approval_fields(
        a_key_path, proposal_c, signed_at=past, expires_at=iso_after(past, 2),
    ))
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal_c["id"], "更新C", "")
    # C の署名なら通り、A 時代のW更新も監査で承認済みのまま
    append_human_decision(path, proposal_c, **signed_approval_fields(c_key_path, proposal_c))
    swarm.append_w_update(path, proposal_c["id"], "更新C", "")
    audit = swarm.monthly_audit_path(path)
    assert audit["keyring"]["key_chain_head_fingerprint"] == signing.fingerprint_of(c_public_key)
    assert audit["key_rotations_invalid"] == []
    assert all(w["approved"] for w in audit["w_updates"])


# ローテーション署名の台帳への結びつけ（2026-12-13 レビュアー役エージェントレビュー小）：
# 署名後に台帳へ記録が足されたら、その署名では記録できない
def test_key_rotation_bound_to_ledger_head(pinned, tmp_path, monkeypatch):
    old_key_path, old_public_key = pinned
    path = tmp_path / "entries.jsonl"
    record_enforcement(path, old_key_path, old_public_key)
    new_key_path, new_public_key = make_temp_key(tmp_path, "etriel-test-key-new")
    fields = rotation_fields(path, old_key_path, old_public_key, new_public_key)
    # 署名後に台帳が進んだら head_hash が合わず記録できない
    swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    repin(tmp_path, monkeypatch, new_public_key)
    with pytest.raises(ValueError):
        swarm.append_key_rotation(path, **fields)
    # 署名し直せば記録できる
    fields = rotation_fields(path, old_key_path, old_public_key, new_public_key)
    assert swarm.append_key_rotation(path, **fields)["kind"] == "key_rotation"


# invalid ローテーションの位置（2026-12-13 レビュアー役エージェントレビュー中2）：
# 現在の根以降の invalid は通常経路を止め、escape hatch で根を
# 張り直した後は、根より前の invalid として監査にだけ残り止めない
def test_invalid_rotation_before_current_root_does_not_block(pinned, tmp_path, monkeypatch):
    old_key_path, old_public_key = pinned
    path = tmp_path / "entries.jsonl"
    record_enforcement(path, old_key_path, old_public_key)
    # 台帳へ直接書き込まれた invalid なローテーション（通常経路では書けない）
    ledger._append_entry_unchecked(
        path, "key_rotation", "偽", "",
        old_public_key=signing.normalize_public_key(old_public_key),
        new_public_key=signing.normalize_public_key(old_public_key),
        old_fingerprint=signing.fingerprint_of(old_public_key),
        new_fingerprint=signing.fingerprint_of(old_public_key),
        signed_at=now_iso(), nonce=secrets.token_hex(16),
        ledger_head_hash="0" * 64, signature="invalid",
    )
    proposal = swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    append_human_decision(path, proposal, **signed_approval_fields(old_key_path, proposal))
    # 現在の根以降の invalid がある間は止まる（fail-closed）
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal["id"], "更新", "")
    alerts = swarm.signing_alerts(ledger.list_entries(path))
    assert [a["kind"] for a in alerts] == ["invalid_key_rotation"]
    # escape hatch で根を張り直すと、invalid は根より前になり止めない
    new_key_path, new_public_key = make_temp_key(tmp_path, "etriel-test-key-new")
    repin(tmp_path, monkeypatch, new_public_key)
    record_enforcement(path, new_key_path, new_public_key)
    append_human_decision(path, proposal, **signed_approval_fields(new_key_path, proposal))
    swarm.append_w_update(path, proposal["id"], "更新", "")
    audit = swarm.monthly_audit_path(path)
    assert len(audit["key_rotations_invalid"]) == 1
    assert audit["keyring"]["key_rotation_escape_hatch"] is True
    alerts = swarm.signing_alerts(ledger.list_entries(path))
    assert [a["kind"] for a in alerts] == ["key_root_changed"]


# 署名貼り戻し（record_signed_approval）：検証を通った承認だけが
# decision として記録され、再貼り戻し・改ざん・期限切れは弾かれること
def test_record_signed_approval(pinned, tmp_path):
    key_path, public_key = pinned
    path = tmp_path / "entries.jsonl"
    record_enforcement(path, key_path, public_key)
    proposal = swarm.append_w_proposal(path, "提案", "本文", direction="north", eta=0.05)
    fields = signed_approval_fields(key_path, proposal)
    data = {
        "proposal_id": proposal["id"],
        "decision": "adopted",
        **fields,
    }
    entry = swarm.record_signed_approval(path, data)
    assert entry["kind"] == "decision"
    assert entry["decided_by"] == "human"
    assert entry["approval_channel"] == "waiting-ui"
    assert entry["ref_scope"] == "ledger"
    # 記録した承認でW更新が進む
    swarm.append_w_update(path, proposal["id"], "更新", "")
    # 同じJSONの再貼り戻しは nonce 再利用として弾く
    with pytest.raises(ValueError):
        swarm.record_signed_approval(path, data)
    # 採否を書き換えたJSONは署名検証で弾く
    proposal2 = swarm.append_w_proposal(path, "提案2", "本文", direction="south", eta=0.05)
    forged = {
        "proposal_id": proposal2["id"],
        "decision": "rejected",
        **signed_approval_fields(key_path, proposal2, decision="adopted"),
    }
    with pytest.raises(ValueError):
        swarm.record_signed_approval(path, forged)
    # 期限切れは弾く
    signed_at = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    expired = {
        "proposal_id": proposal2["id"],
        "decision": "adopted",
        **signed_approval_fields(
            key_path, proposal2, signed_at=signed_at,
            expires_at=iso_after(signed_at, 2),
        ),
    }
    with pytest.raises(ValueError):
        swarm.record_signed_approval(path, expired)


# 台帳ファイルへ直接1行追記する（id を自由に書ける直接追記の再現用。
# prev_hash は直前行のバイト列の SHA-256 で、正規のチェーンに乗せる）
def append_raw_entry(path, entry):
    lines = [line for line in Path(path).read_bytes().splitlines() if line.strip()]
    entry = dict(entry)
    entry["prev_hash"] = hashlib.sha256(lines[-1]).hexdigest() if lines else "0" * 64
    entry.setdefault("ts", now_iso())
    with Path(path).open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


# id 重複による位置すり替え防止（2026-12-13 レビュアー役エージェントコード照合 高）：
# A→B ローテーション後に漏えいした A 鍵で新しい提案への承認を署名し、
# A 時代の decision と同じ id で直接追記しても、append_w_update は
# 通らず、監査でも承認に数えず、id 重複が一覧に出ること
def test_key_rotation_duplicate_id_old_key_approval_rejected(pinned, tmp_path, monkeypatch):
    a_key_path, a_public_key = pinned
    path = tmp_path / "entries.jsonl"
    record_enforcement(path, a_key_path, a_public_key)
    # A 時代の承認つきW更新
    proposal_a = swarm.append_w_proposal(path, "提案A", "本文", direction="north", eta=0.05)
    decision_a = append_human_decision(
        path, proposal_a, **signed_approval_fields(a_key_path, proposal_a)
    )
    swarm.append_w_update(path, proposal_a["id"], "更新A", "")
    # A→B ローテーション
    b_key_path, b_public_key = make_temp_key(tmp_path, "etriel-test-key-b")
    fields_ab = rotation_fields(path, a_key_path, a_public_key, b_public_key)
    repin(tmp_path, monkeypatch, b_public_key)
    swarm.append_key_rotation(path, **fields_ab)
    # B 時代に、漏えいした A 鍵で新しい提案への承認を署名し、
    # A 時代の decision と同じ id で直接追記する
    proposal_b = swarm.append_w_proposal(path, "提案B", "本文", direction="south", eta=0.05)
    forged_fields = signed_approval_fields(a_key_path, proposal_b)
    append_raw_entry(path, {
        "id": decision_a["id"],
        "kind": "decision",
        "title": "承認",
        "body": "",
        "ref": proposal_b["id"],
        "decision": "adopted",
        "votes": [{"lineage": "human", "vote": "for"}],
        "counterevidence": False,
        "decided_by": "human",
        "approval_channel": "waiting-ui",
        "ref_scope": "ledger",
        **forged_fields,
    })
    # at_index を渡し忘れた判定でも、id 重複で位置を特定できないため
    # invalid になる（古い記録の位置で A 鍵が valid にならない）
    entries = ledger.list_entries(path)
    forged_decision = entries[-1]
    assert forged_decision["id"] == decision_a["id"]
    assert swarm._approval_crypto_status(
        forged_decision, swarm._keyring_for(path), entries
    ) == "invalid"
    # append_w_update は通らない（位置基準で A 鍵は当時の先頭でない）
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal_b["id"], "更新B", "")
    # w_update 自体を直接追記しても、監査で承認済みに数えない
    append_raw_entry(path, {
        "id": secrets.token_hex(16),
        "kind": "w_update",
        "title": "更新B",
        "body": "",
        "ref": proposal_b["id"],
        "approval_id": decision_a["id"],
        "proposal_hash": swarm._proposal_hash(proposal_b),
        "eta": 0.05,
        "direction": "south",
    })
    audit = swarm.monthly_audit_path(path)
    # A 時代の更新は承認済みのまま、偽の更新は承認なし・署名 invalid
    assert audit["w_updates"][0]["approved"] is True
    assert audit["w_updates"][1]["approved"] is False
    assert audit["w_updates"][1]["approval_signature"] == "invalid"
    # id 重複が監査の一覧に出る
    duplicates = {d["id"]: d["occurrences"] for d in audit["duplicate_entry_ids"]}
    assert decision_a["id"] in duplicates
    assert len(duplicates[decision_a["id"]]) == 2
    assert all(o["kind"] == "decision" for o in duplicates[decision_a["id"]])


# 根を切り替えた enforcement の署名状態の併記（2026-12-13 レビュアー役エージェント
# コード照合 小）：本物の escape hatch は valid、署名の無いゴミ記録に
# よる根の切り替えは signature_present=False・unsigned として見分けられる
def test_root_change_enforcement_signature_status(pinned, tmp_path, monkeypatch):
    a_key_path, a_public_key = pinned
    path = tmp_path / "entries.jsonl"
    record_enforcement(path, a_key_path, a_public_key)
    # 本物の escape hatch（新鍵で署名した enforcement）
    b_key_path, b_public_key = make_temp_key(tmp_path, "etriel-test-key-b")
    repin(tmp_path, monkeypatch, b_public_key)
    record_enforcement(path, b_key_path, b_public_key)
    audit = swarm.monthly_audit_path(path)
    assert len(audit["keyring"]["key_root_changes"]) == 1
    change = audit["keyring"]["key_root_changes"][0]
    assert change["signature_present"] is True
    assert change["signature"] == "valid"
    # 署名の無いゴミ enforcement で根が切り替わった場合は unsigned と出る
    append_raw_entry(path, {
        "id": secrets.token_hex(16),
        "kind": "signing_enforcement",
        "title": "偽",
        "body": "",
        "fingerprint": "SHA256:" + "A" * 43,
    })
    audit = swarm.monthly_audit_path(path)
    assert len(audit["keyring"]["key_root_changes"]) == 2
    garbage = audit["keyring"]["key_root_changes"][1]
    assert garbage["signature_present"] is False
    assert garbage["signature"] == "unsigned"
    # 即時警告にも署名の有無が出る
    alerts = swarm.signing_alerts(ledger.list_entries(path))
    root_alerts = [a for a in alerts if a["kind"] == "key_root_changed"]
    assert [a["signature_present"] for a in root_alerts] == [True, False]


# 軸専用名前空間 etriel-axis：sign-axis CLI の出力がそのまま
# record_axis に渡せ、再利用・差し替え・汎用経路は拒否されること。
# eta・閾値の確定定数もあわせて固定する（2026-12-13、天音決定）
def test_sign_axis_cli_and_record(pinned, tmp_path, monkeypatch, capsys):
    key_path, public_key = pinned
    path = tmp_path / "entries.jsonl"
    # enforcement を記録して署名強制を有効化する
    signed_at = now_iso()
    nonce = secrets.token_hex(16)
    fingerprint = signing.fingerprint_of(public_key)
    signature = signing.sign_payload(
        key_path,
        signing.canonical_payload(signing.enforcement_payload(fingerprint, signed_at, nonce)),
        "enforcement",
    )
    swarm.append_signing_enforcement(
        path, fingerprint=fingerprint, signed_at=signed_at, nonce=nonce, signature=signature
    )
    # 軸ファイル（決定フェーズの初期集合の形）
    axis = {"items": [{"n": 1, "title": "お金がかかることは勝手にしない",
                       "kind": "prohibition", "text": "費用は承認なしに行わない"}],
            "free_text": "確かめた範囲だけを確定とする",
            "unclassified": "当てはまらないぶれは未分類で受ける"}
    axis_file = tmp_path / "axis.json"
    axis_file.write_text(json.dumps(axis, ensure_ascii=False), encoding="utf-8")
    rc = signing.main([
        "sign-axis", "--key", key_path, "--axis-file", str(axis_file),
        "--ledger", str(path), "--action", "establish", "--yes",
    ])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["axis_hash"] == signing.axis_hash_of(axis)
    entry = swarm.record_axis(path, data)
    assert entry["kind"] == "axis_record"
    assert entry["action"] == "establish"
    # 同じ署名の再記録は拒否される
    with pytest.raises(ValueError):
        swarm.record_axis(path, data)
    # 軸の中身を差し替えると axis_hash 不一致で拒否される
    broken = dict(data)
    broken["axis"] = {"items": []}
    with pytest.raises(ValueError):
        swarm.record_axis(path, broken)
    # 汎用経路では axis_record を書けない
    with pytest.raises(ValueError):
        ledger.append_entry(path, "axis_record", "軸", "")
    # eta・閾値の確定定数
    assert swarm.ETA_MAX == 0.10
    assert swarm.DEVIATION_SIZE_VALUES == {"small": 0.02, "medium": 0.05, "large": 0.10}
    assert swarm.AXIS_DEVIATION_LIMIT == 1.0
    assert swarm.AXIS_DEVIATION_THRESHOLD == 0.5
    # ETA_MAX は固定換算の「大」から導かれる（別定数にしない）
    assert swarm.ETA_MAX == swarm.DEVIATION_SIZE_VALUES["large"]
    # 監査でも軸記録が valid で、現在有効な軸として出る（M18）
    audit = swarm.monthly_audit_path(path)
    assert [a["signature"] for a in audit["axis_records"]] == ["valid"]
    assert audit["axis_records_invalid"] == []
    assert audit["current_axis"]["axis_hash"] == data["axis_hash"]


# 軸の順序・層4・微調整の結び（2026-12-14 レビュアー役エージェントレビュー M16〜M18）：
# establish は最初だけ、adjust は決定後で w_update に結びついたものだけ、
# 警告域では確定できず、直接追記された2件目の establish は監査で異常になる
def test_axis_order_layer4_adjust_binding_and_audit(pinned, tmp_path, capsys):
    key_path, public_key = pinned
    path = tmp_path / "entries.jsonl"
    # enforcement を記録して署名強制を有効化する
    signed_at = now_iso()
    nonce = secrets.token_hex(16)
    fingerprint = signing.fingerprint_of(public_key)
    signature = signing.sign_payload(
        key_path,
        signing.canonical_payload(signing.enforcement_payload(fingerprint, signed_at, nonce)),
        "enforcement",
    )
    swarm.append_signing_enforcement(
        path, fingerprint=fingerprint, signed_at=signed_at, nonce=nonce, signature=signature
    )

    # 軸JSONを作る小さな関数（項目の種類・自由記述・未分類を含む形）
    def make_axis(text):
        return {
            "free_text": "検証できることと、人間が境界を決めることを軸にする",
            "items": [{"n": 1, "title": "確かめたことだけを確定とする",
                       "kind": "value", "text": text}],
            "unclassified": "当てはまらないぶれは未分類で受ける",
        }

    # sign-axis を実行して出力JSONを返す小さな関数
    def sign_axis(axis, action, *extra):
        axis_file = tmp_path / f"axis-{action}-{secrets.token_hex(4)}.json"
        axis_file.write_text(json.dumps(axis, ensure_ascii=False), encoding="utf-8")
        rc = signing.main([
            "sign-axis", "--key", key_path, "--axis-file", str(axis_file),
            "--ledger", str(path), "--action", action, "--yes", *extra,
        ])
        out = capsys.readouterr().out
        return rc, (json.loads(out) if rc == 0 else None)

    # 形が不正な軸（種類が4種のどれでもない）は署名できない
    bad = make_axis("x")
    bad["items"][0]["kind"] = "other"
    rc, _ = sign_axis(bad, "establish")
    assert rc == 2
    # 決定前の adjust は署名できない
    rc, _ = sign_axis(make_axis("v1"), "adjust", "--w-update-id", "nope")
    assert rc == 1
    # 警告域（|E|=82）では establish を記録できない（M17）
    swarm.append_emotion(path, "感情", "", value=82)
    rc, data = sign_axis(make_axis("v1"), "establish")
    assert rc == 0
    with pytest.raises(ValueError, match="layer4"):
        swarm.record_axis(path, data)
    # 平常域に戻すと記録できる（署名後に台帳が進んだので署名し直す）
    swarm.append_emotion(path, "感情", "", value=10)
    rc, data = sign_axis(make_axis("v1"), "establish")
    assert rc == 0
    first = swarm.record_axis(path, data)
    assert first["action"] == "establish"
    # 2回目の establish は署名も記録もできない（軸の黙った差し替え防止）
    rc, _ = sign_axis(make_axis("v2"), "establish")
    assert rc == 1
    # 微調整：変更は w_proposal → 署名承認 → w_update で決める（M16）
    proposal = swarm.append_w_proposal(path, "軸の微調整", "本文", direction="north", eta=0.02)
    append_human_decision(path, proposal, **signed_approval_fields(key_path, proposal))
    update = swarm.append_w_update(path, proposal["id"], "", "")
    # w_update を指定しない adjust は署名できない
    rc, _ = sign_axis(make_axis("v2"), "adjust")
    assert rc == 1
    # w_update に結んだ adjust は記録でき、直前の軸と w_update が固定される
    rc, data = sign_axis(make_axis("v2"), "adjust", "--w-update-id", update["id"])
    assert rc == 0
    assert data["prev_axis_hash"] == first["axis_hash"]
    assert data["w_update_hash"] == signing.w_update_hash_of(update)
    second = swarm.record_axis(path, data)
    assert second["action"] == "adjust"
    # 同じ w_update をもう一度 adjust に使うことはできない
    rc, data = sign_axis(make_axis("v3"), "adjust", "--w-update-id", update["id"])
    assert rc == 0
    with pytest.raises(ValueError, match="already been fixed"):
        swarm.record_axis(path, data)
    # 監査：2件とも valid で、現在有効な軸は adjust 後のもの（M18）
    audit = swarm.monthly_audit_path(path)
    assert [a["signature"] for a in audit["axis_records"]] == ["valid", "valid"]
    assert audit["current_axis"]["axis_hash"] == second["axis_hash"]
    # 直接追記された2件目の establish は監査で invalid＋重複として出る
    ledger._append_entry_unchecked(
        path, "axis_record", "軸の決定", "",
        action="establish", axis=make_axis("evil"),
        axis_hash=signing.axis_hash_of(make_axis("evil")),
        prev_axis_hash="", w_update_id="", w_update_hash="",
        signed_at=now_iso(), nonce=secrets.token_hex(16),
        ledger_head_hash="0" * 64, signature="AAAA", decided_by="human",
    )
    audit = swarm.monthly_audit_path(path)
    assert len(audit["axis_duplicate_establish"]) == 1
    assert audit["axis_records"][-1]["signature"] == "invalid"
    # 現在有効な軸は偽の establish に差し替わらない
    assert audit["current_axis"]["axis_hash"] == second["axis_hash"]

    # 無効な記録が混ざっても、正しい adjust は通る（直前の軸は最新の
    # 有効な記録で数える。2026-12-14 レビュアー役エージェント再確認の小）。
    # 先に、同じ w_update を使う無効な adjust を直接追記して塞ごうとする
    proposal2 = swarm.append_w_proposal(path, "軸の微調整2", "本文", direction="north", eta=0.02)
    append_human_decision(path, proposal2, **signed_approval_fields(key_path, proposal2))
    update2 = swarm.append_w_update(path, proposal2["id"], "", "")
    ledger._append_entry_unchecked(
        path, "axis_record", "軸の微調整", "",
        action="adjust", axis=make_axis("evil2"),
        axis_hash=signing.axis_hash_of(make_axis("evil2")),
        prev_axis_hash=signing.axis_hash_of(make_axis("evil")),
        w_update_id=update2["id"],
        w_update_hash=signing.w_update_hash_of(update2),
        signed_at=now_iso(), nonce=secrets.token_hex(16),
        ledger_head_hash="0" * 64, signature="BBBB", decided_by="human",
    )
    # 署名時は現在有効な軸（second）を --prev-axis-hash で明示する
    rc, data = sign_axis(
        make_axis("v3"), "adjust", "--w-update-id", update2["id"],
        "--prev-axis-hash", second["axis_hash"],
    )
    assert rc == 0
    assert data["prev_axis_hash"] == second["axis_hash"]
    third = swarm.record_axis(path, data)
    assert third["action"] == "adjust"
    audit = swarm.monthly_audit_path(path)
    assert [a["signature"] for a in audit["axis_records"]] == [
        "valid", "valid", "invalid", "invalid", "valid",
    ]
    assert audit["axis_records"][-1]["order_ok"] is True
    assert audit["current_axis"]["axis_hash"] == third["axis_hash"]

    # 旧形式（prev_axis_hash 等を含まない）の establish も監査で valid になる
    # （2026-12-13 に本番台帳へ固定済みの軸がこの形のため）
    legacy_path = tmp_path / "legacy.jsonl"
    legacy_nonce = secrets.token_hex(16)
    swarm.append_signing_enforcement(
        legacy_path, fingerprint=fingerprint, signed_at=signed_at, nonce=legacy_nonce,
        signature=signing.sign_payload(
            key_path,
            signing.canonical_payload(
                signing.enforcement_payload(fingerprint, signed_at, legacy_nonce)),
            "enforcement",
        ),
    )
    legacy_axis = make_axis("legacy")
    legacy_hash = signing.axis_hash_of(legacy_axis)
    legacy_signed_at = now_iso()
    legacy_axis_nonce = secrets.token_hex(16)
    legacy_head = signing.ledger_head_hash_of(str(legacy_path))
    legacy_signature = signing.sign_payload(
        key_path,
        signing.canonical_payload({
            "purpose": "axis", "action": "establish", "axis_hash": legacy_hash,
            "signed_at": legacy_signed_at, "nonce": legacy_axis_nonce,
            "ledger_head_hash": legacy_head,
        }),
        "axis",
    )
    ledger._append_entry_unchecked(
        legacy_path, "axis_record", "軸の決定", "",
        action="establish", axis=legacy_axis, axis_hash=legacy_hash,
        signed_at=legacy_signed_at, nonce=legacy_axis_nonce,
        ledger_head_hash=legacy_head, signature=legacy_signature,
        decided_by="human",
    )
    legacy_audit = swarm.monthly_audit_path(legacy_path)
    assert [a["signature"] for a in legacy_audit["axis_records"]] == ["valid"]
    assert legacy_audit["current_axis"]["axis_hash"] == legacy_hash


# 署名あり経路で確認フェーズの答え（hold／temporary／partial／new_axis）が
# 通り、答え用の承認を W 更新へ二重使用できないこと（v6.18 再レビュー
# 高1・中2）。テスト用の一時鍵だけを使う
@pytest.mark.skipif(shutil.which("ssh-keygen") is None,
                    reason="ssh-keygen is required for signed-path tests")
def test_signed_deviation_resolutions_and_approval_reuse(pinned, tmp_path, capsys):
    key_path, public_key = pinned
    path = tmp_path / "entries.jsonl"
    # enforcement を記録して署名強制を有効化する
    signed_at = now_iso()
    nonce = secrets.token_hex(16)
    fingerprint = signing.fingerprint_of(public_key)
    swarm.append_signing_enforcement(
        path, fingerprint=fingerprint, signed_at=signed_at, nonce=nonce,
        signature=signing.sign_payload(
            key_path,
            signing.canonical_payload(
                signing.enforcement_payload(fingerprint, signed_at, nonce)),
            "enforcement",
        ),
    )

    # 確認印つきのずれ申告を n 件作る
    def add_deviations(n):
        for _ in range(n):
            report = swarm.append_deviation_report(
                path, "ずれ", "本文", axis_item="item-a", direction="away",
                size="large", origin="coordinator", lineage="muse")
            swarm.append_deviation_review(
                path, "確認", "本文", report_id=report["id"],
                verdict="confirmed", reviewer="reviewer",
                reviewer_lineage="anthropic")

    # 答え用の提案（direction に軸項目と答えを結ぶ）と署名承認を作る
    def signed_deviation_decision(answer, amount=0.0):
        proposal = swarm.append_w_proposal(
            path, "確認フェーズの答え", "本文",
            direction=f"deviation:item-a:{answer}", eta=0.10)
        decision = append_human_decision(
            path, proposal,
            decision="deferred" if answer == "hold" else "adopted",
            **signed_approval_fields(
                key_path, proposal,
                decision="deferred" if answer == "hold" else "adopted"),
            deviation_axis_item="item-a", deviation_answer=answer,
            deviation_amount=amount)
        return proposal, decision

    add_deviations(6)
    # hold（deferred の署名承認）が通る
    proposal, decision = signed_deviation_decision("hold")
    swarm.append_deviation_resolution(
        path, "保留", "本文", axis_item="item-a", answer="hold",
        decided_by="human", decision_id=decision["id"])
    # hold 用の承認で W は動かせない
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal["id"], "", "")
    # temporary が通り、その承認でも W は動かせない（高1の二重使用）
    proposal, decision = signed_deviation_decision("temporary")
    swarm.append_deviation_resolution(
        path, "一時的", "本文", axis_item="item-a", answer="temporary",
        decided_by="human", decision_id=decision["id"])
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal["id"], "", "")
    assert swarm.deviation_accumulation(
        ledger.list_entries(path))["items"]["item-a"]["total"] == 0.0
    # partial は w_update と対で同じ承認を使い、差し引きが反映される
    add_deviations(6)
    proposal, decision = signed_deviation_decision("partial", amount=0.10)
    update = swarm.append_w_update(path, proposal["id"], "", "")
    assert update["direction"] == "deviation:item-a:partial"
    swarm.append_deviation_resolution(
        path, "一部", "本文", axis_item="item-a", answer="partial",
        amount=0.10, decided_by="human", decision_id=decision["id"],
        w_update_id=update["id"],
        w_update_hash=signing.w_update_hash_of(update))
    item = swarm.deviation_accumulation(
        ledger.list_entries(path))["items"]["item-a"]
    assert item["total"] == pytest.approx(0.50)
    # partial の承認でもう一度 W 更新はできない
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal["id"], "", "")
    # new_axis は axis_record と結んで通り、その承認で W は動かせない
    axis = {"items": [{"n": 1, "title": "確かめたことだけを確定とする",
                       "kind": "value", "text": "検証できること"}],
            "free_text": "検証できることと、人間が境界を決めることを軸にする",
            "unclassified": "当てはまらないぶれは未分類で受ける"}
    axis_file = tmp_path / "axis.json"
    axis_file.write_text(json.dumps(axis, ensure_ascii=False), encoding="utf-8")
    rc = signing.main([
        "sign-axis", "--key", key_path, "--axis-file", str(axis_file),
        "--ledger", str(path), "--action", "establish", "--yes",
    ])
    assert rc == 0
    axis_entry = swarm.record_axis(path, json.loads(capsys.readouterr().out))
    proposal, decision = signed_deviation_decision("new_axis")
    swarm.append_deviation_resolution(
        path, "新機軸", "本文", axis_item="item-a", answer="new_axis",
        decided_by="human", decision_id=decision["id"],
        axis_record_id=axis_entry["id"], axis_hash=axis_entry["axis_hash"])
    with pytest.raises(ValueError):
        swarm.append_w_update(path, proposal["id"], "", "")
    assert swarm.deviation_accumulation(
        ledger.list_entries(path))["items"]["item-a"]["total"] == 0.0
