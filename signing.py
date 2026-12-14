# ETRIEL 人間承認の署名（2026-12-12、天音の承認で導入）
# 予防は署名、検出は自動照合＋外アンカー（GitHubリポジトリ履歴）。
# 秘密鍵はパスフレーズ暗号化して天音の手元だけに置き、
# 署名は天音がこのCLIを手元で実行する。台帳側は公開鍵で検証だけを行う。
# 署名方式は OpenSSH 標準の Ed25519（ssh-keygen -Y sign / verify）。
# 外部依存は無く、Windows標準のOpenSSHクライアントとPython標準ライブラリで動く。
#
# 公開鍵と指紋は3か所に置いて自動照合する：
#   ①このファイルの定数 PINNED_PUBLIC_KEY / PINNED_FINGERPRINT
#   ②台帳と同じフォルダの設定 keyring.json
#   ③README.md の etriel-keyring ブロック
# 2026-12-12 のレビュアー役エージェント再レビューを受け、①が設定済み（configured）なら
# ②③も存在して3か所すべて一致しなければ consistent=False とする
# （1か所でも欠ける・食い違うと検証は止まる＝fail-closed）。
# 3か所全部の書き換えは GitHubリポジトリ履歴との照合（外アンカー）で検出する。
# 鍵が未生成の間は定数が空で、署名検証は「未設定」として従来動作になる。
# ただし強制有効化（signing_enforcement）を台帳に記録した後は一方向ラッチが
# 働き、定数を空に戻すダウングレードでは素通りせず停止する（swarm.py 参照）。
# 天音が鍵を生成して公開鍵を渡したら、3か所に固定して強制を有効化する。
#
# 署名の再利用防止（同レビュー）：
#   承認署名には nonce（1回限りの乱数）と expires_at（有効期限）を入れ、
#   同じ nonce／同じ署名の decision の2件目以降と期限切れは無効とする。
#   抑制解除署名には suppression_id（現在の抑制状態の元になった emotion
#   entry の id）と短い expires_at を入れ、別の抑制への流用を防ぐ。
#   既定の有効期限は承認2日・解除1時間（--expires-at／--valid-days で
#   上書き可）。署名成功時は stderr に「署名記録（手元に残す用）」1行を
#   出すので、天音が手元に残して監査時に台帳と突き合わせる。
#   チェックポイント署名には keyring の fingerprint を入れ、鍵差し替えを検出する。
#
# 鍵ローテーション（2026-12-13、天音の承認で実装）：
#   旧鍵で「旧指紋→新公開鍵・新指紋」への移行に署名し（sign-rotation）、
#   3か所を新鍵へ書き換えたうえで台帳へ key_rotation を記録する。
#   検証側（swarm.py）は enforcement を根にローテーション連鎖を辿り、
#   連鎖の先頭と現在の keyring が一致しなければ止める。
#   旧鍵を失くした場合は旧鍵署名ができないため、新鍵を生成して3か所を
#   書き換え、新しい enforcement を記録する escape hatch になる。
#   この場合は連鎖が切れるため、承認待ち画面 の即時警告と月1回監査で
#   escape hatch として検出され、人間が「本当に自分でやったか」を
#   確認する前提の運用になる（2026-12-13 レビュアー役エージェントレビュー中1）。

import argparse
import base64
import hashlib
import json
import math
import os
import re
import secrets
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 固定した公開鍵（天音の鍵生成後に設定する。未設定の間は空）
PINNED_PUBLIC_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAILLBdNxn3W/Ou7nOrR7wqOna32579ZYnT/gaFQ4ohadn"
# 固定した公開鍵の指紋（SHA256:... 形式。未設定の間は空）
PINNED_FINGERPRINT = "SHA256:qI8oLmjJk3kj8INqsPIB5nDkjrKPOkcYXYEwvfPOTWM"

# 署名の名義（allowed_signers の identity）
IDENTITY = "etriel-human"

# 用途ごとの署名名前空間（用途の取り違え・流用を防ぐ）
NAMESPACES = {
    "approval": "etriel-approval",
    "release": "etriel-release",
    "checkpoint": "etriel-checkpoint",
    "enforcement": "etriel-enforcement",
    "rotation": "etriel-rotation",
    # 軸の決定・微調整専用（2026-12-13、天音決定。approval の流用はしない）
    "axis": "etriel-axis",
}

# README の keyring ブロックを探す正規表現
_README_BLOCK = re.compile(
    r"<!-- etriel-keyring -->\s*```\s*(.*?)\s*```", re.DOTALL
)

# nonce の最小長（CLI は secrets.token_hex(16)＝32桁16進を生成する。
# 短い・推測できる nonce の手書きを検証側で弾くための下限）
NONCE_MIN_LENGTH = 16

# 承認署名の有効期限の既定（日数）。rejected 署名が台帳へ追記されずに
# 残っても、古い adopted を長く塞がないよう短めにする
# （2026-12-12 レビュアー役エージェント再レビュー。--expires-at／--valid-days で上書き可）
APPROVAL_DEFAULT_VALID_DAYS = 2

# 抑制解除署名の有効期限の既定（時間）。解除はその場で使うものなので
# 承認よりさらに短命にする（同レビュー。--expires-at／--valid-days で
# 上書き可。--valid-days は日数指定なので 1時間は 1/24 日に相当する）
RELEASE_DEFAULT_VALID_HOURS = 1

# 署名の有効期間の上限（検証側 swarm.py でも同じ値で弾く。CLI と README は
# エージェントが書き換えられるため、上限は検証側のコードに置くのが本線で、
# ここは「検証で弾かれる署名を作らせない」ための入口側の同じ上限。
# 2026-12-12 レビュアー役エージェント再レビュー中1：解除365日・未来signed_atが通った）
APPROVAL_MAX_VALID_DAYS = 7
RELEASE_MAX_VALID_HOURS = 24


# 署名対象の正規化JSON（キー順・区切りを固定し、検証側で同じバイト列を再現する。
# NaN・Infinity は JSON として不正なので allow_nan=False で ValueError にする。
# 2026-12-12 レビュアー役エージェント補足：署名の前に有限の値かを確認する）
def canonical_payload(payload: dict) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


# ISO 8601 文字列をタイムゾーン付き datetime に読む（読めなければ ValueError。
# タイムゾーン無しは UTC とみなす。末尾 Z も受ける）
def parse_iso_datetime(value) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"not an ISO datetime string: {value!r}")
    # 末尾 Z を fromisoformat が読める形に直した文字列
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    # 読み取った日時
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


# W更新の承認に署名する内容（提案id・提案ハッシュ・採否・署名時刻・
# 1回限りの nonce・有効期限。nonce／期限が無い旧形式は検証側で無効）
def approval_payload(proposal_id: str, proposal_hash: str, decision: str, signed_at: str, nonce: str, expires_at: str) -> dict:
    return {
        "purpose": "w-approval",
        "proposal_id": proposal_id,
        "proposal_hash": proposal_hash,
        "decision": decision,
        "signed_at": signed_at,
        "nonce": nonce,
        "expires_at": expires_at,
    }


# 層4抑制の解除に署名する内容（解除後の感情値・署名時刻・
# 現在の抑制状態の元になった emotion entry の id・有効期限。
# suppression_id が違う抑制への流用と期限切れは検証側で無効）
def release_payload(value: float, signed_at: str, suppression_id: str, expires_at: str) -> dict:
    # 解除値は有限の数であること（NaN・Infinity・bool・文字列は署名対象にしない）
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"release value must be a finite number: {value!r}")
    return {
        "purpose": "suppression-release",
        "value": float(value),
        "signed_at": signed_at,
        "suppression_id": suppression_id,
        "expires_at": expires_at,
    }


# 台帳 head_hash のチェックポイントに署名する内容（keyring の fingerprint を
# 含め、署名後に鍵が差し替えられたら検証側で不一致として検出する）
def checkpoint_payload(head_hash: str, signed_at: str, fingerprint: str) -> dict:
    return {
        "purpose": "ledger-checkpoint",
        "head_hash": head_hash,
        "signed_at": signed_at,
        "fingerprint": fingerprint,
    }


# 署名強制の有効化に署名する内容（一方向ラッチ。expires_at は入れない：
# 期限が切れてラッチが外れる形にしないため。nonce は記録の同定用）
def enforcement_payload(fingerprint: str, signed_at: str, nonce: str) -> dict:
    return {
        "purpose": "signing-enforcement",
        "fingerprint": fingerprint,
        "signed_at": signed_at,
        "nonce": nonce,
    }


# 鍵ローテーションに旧鍵で署名する内容（旧指紋・新公開鍵・新指紋・
# 署名時刻・1回限りの nonce・署名時点の台帳 head_hash。
# head_hash を入れるのは、同じ署名を別の台帳・別の連鎖・別の位置へ
# 貼り直せないようにするため（2026-12-13 レビュアー役エージェントレビュー小）。
# 記録側は key_rotation 記録の prev_hash（＝直前行のハッシュ）と
# ledger_head_hash が一致することも確かめる。expires_at は入れない：
# 移行記録は enforcement と同じく期限で無効化される形にしないため）
def rotation_payload(old_fingerprint: str, new_public_key: str, new_fingerprint: str, signed_at: str, nonce: str, ledger_head_hash: str) -> dict:
    return {
        "purpose": "key-rotation",
        "old_fingerprint": old_fingerprint,
        "new_public_key": new_public_key,
        "new_fingerprint": new_fingerprint,
        "signed_at": signed_at,
        "nonce": nonce,
        "ledger_head_hash": ledger_head_hash,
    }


# 軸項目の種類（設計書 層3。2026-12-14 レビュアー役エージェントレビュー：空でない dict で
# あれば何でも通る形にせず、最低限の形を署名側・記録側・監査で共通に確かめる）
AXIS_ITEM_KINDS = frozenset({"value", "prohibition", "priority", "tradeoff"})


# 軸JSONの形を確かめる（自由記述の軸文・項目一覧・未分類バケツが全部入って
# いること。axis_hash は軸JSON全体のハッシュなので、この3つが全部
# ハッシュに入る。項目は種類が4種のどれかで、題と軸文が空でないこと）
def validate_axis(axis: dict) -> None:
    if not isinstance(axis, dict) or not axis:
        raise ValueError("axis must be a non-empty JSON object")
    # 自由記述の軸文（全体像）
    if not isinstance(axis.get("free_text"), str) or not axis["free_text"].strip():
        raise ValueError("axis requires a non-empty free_text")
    # 未分類バケツ（どの項目にも当てはまらないぶれの受け皿）
    if not isinstance(axis.get("unclassified"), str) or not axis["unclassified"].strip():
        raise ValueError("axis requires a non-empty unclassified bucket")
    # 軸項目の一覧
    items = axis.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("axis requires a non-empty items list")
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("each axis item must be a JSON object")
        if item.get("kind") not in AXIS_ITEM_KINDS:
            raise ValueError(
                f"axis item kind must be one of {sorted(AXIS_ITEM_KINDS)}: {item.get('kind')!r}"
            )
        # 題（title）と軸文（text）は空でない文字列であること
        for field in ("title", "text"):
            if not isinstance(item.get(field), str) or not item[field].strip():
                raise ValueError(f"axis item requires a non-empty {field}")


# 軸の内容ハッシュ（軸項目・自由記述・未分類バケツを含む軸JSON全体の
# 正規化ハッシュ。署名対象には軸そのものではなくこのハッシュを入れ、
# 記録側で再計算して照合する）
def axis_hash_of(axis: dict) -> str:
    validate_axis(axis)
    return hashlib.sha256(canonical_payload(axis)).hexdigest()


# w_update 記録そのもののハッシュ（微調整の確定を、変更を決めた w_update に
# id だけでなく中身でも結ぶため。2026-12-14 レビュアー役エージェントレビュー M16）
def w_update_hash_of(entry: dict) -> str:
    if not isinstance(entry, dict) or entry.get("kind") != "w_update":
        raise ValueError("w_update hash requires a w_update entry")
    return hashlib.sha256(canonical_payload(entry)).hexdigest()


# 軸の決定・微調整に署名する内容（軸専用名前空間 etriel-axis。
# 2026-12-13、天音決定：approval の流用はしない。
# action は establish（決定フェーズでの確定）か adjust（微調整）。
# axis_hash で軸の内容を固定し、ledger_head_hash で別の台帳・位置への
# 貼り直しを防ぐ。nonce は再利用防止。expires_at は入れない：
# 軸の確定は期限で無効化される形にしないため）
def axis_payload(action: str, axis_hash: str, signed_at: str, nonce: str, ledger_head_hash: str,
                 prev_axis_hash: str = "", w_update_id: str = "", w_update_hash: str = "") -> dict:
    if action not in ("establish", "adjust"):
        raise ValueError(f"invalid axis action: {action!r}")
    # 微調整（adjust）は、直前の軸（prev_axis_hash）と、変更を決めた
    # w_update（id とハッシュ）を署名対象に含めて固定する（M16・要修正1）。
    # 決定（establish）には直前の軸も w_update も無いことを空文字で固定する
    if action == "adjust" and not (prev_axis_hash and w_update_id and w_update_hash):
        raise ValueError(
            "adjust requires prev_axis_hash, w_update_id and w_update_hash"
        )
    if action == "establish" and (prev_axis_hash or w_update_id or w_update_hash):
        raise ValueError(
            "establish must not carry prev_axis_hash, w_update_id or w_update_hash"
        )
    return {
        "purpose": "axis",
        "action": action,
        "axis_hash": axis_hash,
        "prev_axis_hash": prev_axis_hash,
        "w_update_id": w_update_id,
        "w_update_hash": w_update_hash,
        "signed_at": signed_at,
        "nonce": nonce,
        "ledger_head_hash": ledger_head_hash,
    }


# 台帳ファイルの現在の head_hash（最終行のバイト列の SHA-256。
# ledger.verify_chain の head_hash と同じ定義。空・無い台帳は
# GENESIS_HASH＝"0"*64）。sign-rotation が署名対象へ入れるために使う
def ledger_head_hash_of(ledger_path: str) -> str:
    path = Path(ledger_path)
    if not path.exists():
        return "0" * 64
    # 最後の空でない行（バイト列のまま）
    last = b""
    with path.open("rb") as f:
        for raw in f:
            if raw.strip():
                last = raw.rstrip(b"\r\n")
    if not last:
        return "0" * 64
    return hashlib.sha256(last).hexdigest()


# 提案エントリのハッシュ（swarm._proposal_hash と同じ正規化。
# 循環 import を避けるため計算をここにも置く。両者が一致することは
# test_signing.py で固定する）
def proposal_hash_of(proposal: dict) -> str:
    return hashlib.sha256(canonical_payload(proposal)).hexdigest()


# OpenSSH公開鍵行（"ssh-ed25519 AAAA... comment"）の指紋を ssh-keygen と同じ形式で求める
def fingerprint_of(public_key_line: str) -> str:
    # 公開鍵行の部品（種別・base64本体・コメント）
    parts = public_key_line.strip().split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        raise ValueError(f"not an ssh-ed25519 public key line: {public_key_line!r}")
    # 鍵本体のバイト列
    blob = base64.b64decode(parts[1])
    # 指紋（SHA256のbase64、末尾の = は ssh-keygen と同じく除く）
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
    return f"SHA256:{digest}"


# 公開鍵行をコメントなしの正規形（"ssh-ed25519 AAAA..."）にする
def normalize_public_key(public_key_line: str) -> str:
    parts = public_key_line.strip().split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        raise ValueError(f"not an ssh-ed25519 public key line: {public_key_line!r}")
    return f"{parts[0]} {parts[1]}"


# 3か所（コード定数・keyring.json・README）から公開鍵と指紋を集めて照合する
# config_path / readme_path が None・無い・読めない場合はその出所を None とする。
# 戻り値：configured（コード定数が設定済みか）／consistent（3か所すべてが
# 存在し、公開鍵と指紋が一致するか）／sources（出所ごとの
# {public_key, fingerprint} または None）／public_key・fingerprint
# （一致した値。未設定・不一致・出所不足なら空）
# 注意：引数なし load_keyring() はコード定数しか見られないため、configured
# でも出所不足で consistent=False になる（安全側）。台帳に紐づく判定は
# swarm._keyring_for（両パスを渡す）／monthly_audit_path を使うこと
def load_keyring(config_path=None, readme_path=None) -> dict:
    # 出所ごとの公開鍵と指紋（読めなければ None）
    sources = {"code": None, "config": None, "readme": None}
    if PINNED_PUBLIC_KEY:
        try:
            sources["code"] = {
                "public_key": normalize_public_key(PINNED_PUBLIC_KEY),
                "fingerprint": PINNED_FINGERPRINT,
            }
        except ValueError:
            # 定数の形式が壊れている場合は不一致として止める（例外で落とさない）
            sources["code"] = {"public_key": "", "fingerprint": PINNED_FINGERPRINT}
    if config_path is not None and Path(config_path).exists():
        try:
            # keyring.json の中身
            data = json.loads(Path(config_path).read_text(encoding="utf-8"))
            sources["config"] = {
                "public_key": normalize_public_key(str(data.get("public_key", ""))),
                "fingerprint": str(data.get("fingerprint", "")),
            }
        except (ValueError, OSError, AttributeError, TypeError):
            sources["config"] = {"public_key": "", "fingerprint": ""}
    if readme_path is not None and Path(readme_path).exists():
        try:
            # README の中身
            readme_text = Path(readme_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            readme_text = ""
        # README 内の etriel-keyring ブロック
        match = _README_BLOCK.search(readme_text)
        if match:
            # ブロック内の公開鍵行
            public_key = ""
            # ブロック内の指紋
            fingerprint = ""
            for line in match.group(1).splitlines():
                line = line.strip()
                if line.startswith("ssh-ed25519 "):
                    public_key = line
                elif line.startswith("fingerprint:"):
                    fingerprint = line.split(":", 1)[1].strip()
                    # "SHA256:..." のコロンを戻す
                    if fingerprint and not fingerprint.startswith("SHA256:"):
                        fingerprint = "SHA256:" + fingerprint
            if public_key:
                try:
                    sources["readme"] = {
                        "public_key": normalize_public_key(public_key),
                        "fingerprint": fingerprint,
                    }
                except ValueError:
                    sources["readme"] = {"public_key": "", "fingerprint": ""}

    # コード定数が設定済みか（署名強制の有効・無効の基準）
    configured = sources["code"] is not None
    # 一致判定：3か所すべてが存在し、公開鍵が全部同じで、
    # 指紋も3か所ともその公開鍵から計算した値と合うこと。
    # 1か所でも欠ける・空・食い違う場合は consistent=False（fail-closed）
    consistent = False
    # 一致した公開鍵（不一致・出所不足なら空）
    public_key = ""
    # 一致した指紋（不一致・出所不足なら空）
    fingerprint = ""
    if all(s is not None for s in sources.values()):
        # 3か所の公開鍵の集合
        keys = {s["public_key"] for s in sources.values()}
        if len(keys) == 1 and "" not in keys:
            # 候補の公開鍵とその指紋（base64 が壊れていれば不一致として止める）
            candidate_key = sources["code"]["public_key"]
            try:
                candidate_fingerprint = fingerprint_of(candidate_key)
            except ValueError:
                candidate_fingerprint = ""
            if candidate_fingerprint and all(
                s["fingerprint"] == candidate_fingerprint for s in sources.values()
            ):
                consistent = True
                public_key = candidate_key
                fingerprint = candidate_fingerprint
    return {
        "configured": configured,
        "consistent": consistent,
        "sources": sources,
        "public_key": public_key,
        "fingerprint": fingerprint,
    }


# ssh-keygen の絶対パスを既知の場所から固定で選ぶ（PATH 探索に頼らない。
# PATH の先頭に偽の ssh-keygen を置かれると検証結果を偽造できるため、
# 既知パスに無ければ shutil.which へ落とさず RuntimeError で止める
# ＝fail-closed。対象環境は Windows 標準 OpenSSH と POSIX の /usr/bin 等）
def _ssh_keygen_path() -> str:
    # 優先順の候補パス（Windows は System32 の OpenSSH を最優先）
    candidates = []
    if os.name == "nt":
        candidates.append(r"C:\Windows\System32\OpenSSH\ssh-keygen.exe")
        # Windows のインストール先（環境変数が指す場合の候補）
        system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR")
        if system_root:
            candidates.append(
                str(Path(system_root) / "System32" / "OpenSSH" / "ssh-keygen.exe")
            )
    else:
        candidates.extend([
            "/usr/bin/ssh-keygen",
            "/usr/local/bin/ssh-keygen",
            "/opt/homebrew/bin/ssh-keygen",
            "/bin/ssh-keygen",
        ])
    for candidate in candidates:
        if Path(candidate).is_file():
            return candidate
    raise RuntimeError(
        "ssh-keygen not found in known locations "
        f"({', '.join(candidates)}); refusing PATH lookup for signature verification"
    )


# 署名を検証し、結果を3値で返す（公開鍵・署名対象バイト列・armored署名・用途）
# 戻り値："valid"（検証OK）／"invalid"（署名が合わない・形式不正）／
# "unverifiable"（時間切れ・ssh-keygen が既知パスに無い等で検証できなかった）。
# 監査で「署名が合わない」と「検証できなかった」を分けて記録するため
# （2026-12-12 レビュアー役エージェント補足）。unverifiable は承認としては数えない
# （fail-closed）点は invalid と同じで、原因の切り分けだけが違う
def verify_signature_status(public_key_line: str, payload: bytes, signature: str, purpose: str) -> str:
    if purpose not in NAMESPACES:
        raise ValueError(f"unknown signature purpose: {purpose!r}")
    if not isinstance(signature, str) or "BEGIN SSH SIGNATURE" not in signature:
        return "invalid"
    try:
        # 使う ssh-keygen の絶対パス
        ssh_keygen = _ssh_keygen_path()
        # 公開鍵の正規形（形式が壊れていれば署名以前の問題として invalid）
        normalized_key = normalize_public_key(public_key_line)
    except RuntimeError:
        # 道具が無くて検証できない（署名の正否は不明）
        return "unverifiable"
    except ValueError:
        return "invalid"
    with tempfile.TemporaryDirectory() as tmp:
        # 一時フォルダのパス
        tmp_path = Path(tmp)
        # 許可署名者ファイル（名義と公開鍵。改行変換を避けるためバイトで書く）
        allowed = tmp_path / "allowed_signers"
        allowed.write_bytes(
            f"{IDENTITY} {normalized_key}\n".encode("utf-8")
        )
        # 署名ファイル（同上、バイトで書く）
        sig_path = tmp_path / "payload.sig"
        sig_path.write_bytes(signature.encode("utf-8"))
        # 署名対象はファイルから標準入力へ渡す（Windowsのssh-keygenは
        # パイプ入力で待ち続けることがあるため、ファイルリダイレクトにする）
        payload_path = tmp_path / "payload"
        payload_path.write_bytes(payload)
        try:
            with payload_path.open("rb") as payload_file:
                # ssh-keygen の検証結果
                result = subprocess.run(
                    [
                        ssh_keygen, "-Y", "verify",
                        "-f", str(allowed),
                        "-I", IDENTITY,
                        "-n", NAMESPACES[purpose],
                        "-s", str(sig_path),
                    ],
                    stdin=payload_file,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                )
        except subprocess.TimeoutExpired:
            # 検証不能は通さない（fail-closed）。ただし署名が合わないのとは分ける
            return "unverifiable"
        except OSError:
            # ssh-keygen を起動できない等、検証そのものができなかった
            return "unverifiable"
    return "valid" if result.returncode == 0 else "invalid"


# 署名を検証する（真偽だけが要る呼び出し用。unverifiable も False＝
# 検証不能は通さない fail-closed。区別が要る監査は
# verify_signature_status を使う）
def verify_signature(public_key_line: str, payload: bytes, signature: str, purpose: str) -> bool:
    return verify_signature_status(public_key_line, payload, signature, purpose) == "valid"


# 秘密鍵で署名する（天音の手元CLI用。パスフレーズは ssh-keygen が対話で聞く）
def sign_payload(key_path: str, payload: bytes, purpose: str) -> str:
    if purpose not in NAMESPACES:
        raise ValueError(f"unknown signature purpose: {purpose!r}")
    # 使う ssh-keygen の絶対パス
    ssh_keygen = _ssh_keygen_path()
    with tempfile.TemporaryDirectory() as tmp:
        # 署名対象ファイル（ssh-keygen -Y sign はファイルに署名して .sig を作る）
        payload_path = Path(tmp) / "payload"
        payload_path.write_bytes(payload)
        # ssh-keygen の署名結果
        result = subprocess.run(
            [
                ssh_keygen, "-Y", "sign",
                "-f", key_path,
                "-n", NAMESPACES[purpose],
                str(payload_path),
            ],
            timeout=120,
        )
        if result.returncode != 0:
            raise RuntimeError("ssh-keygen signing failed")
        return (Path(tmp) / "payload.sig").read_text(encoding="utf-8")


# 現在時刻のISO表記（署名時刻の既定値）
def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


# 有効期限を決める（--expires-at 指定が最優先、次に --valid-days、
# 無ければ署名時刻＋既定日数）。期限が署名時刻以前なら ValueError
def _resolve_expires_at(signed_at: str, expires_at_arg: str, valid_days_arg, default_days: float, max_days: float) -> str:
    # 署名時刻（datetime）
    signed_dt = parse_iso_datetime(signed_at)
    if expires_at_arg:
        # 指定された期限（datetime）
        expires_dt = parse_iso_datetime(expires_at_arg)
        # 出力する期限表記（指定どおり）
        expires_at = expires_at_arg
    else:
        # 有効日数（指定が無ければ既定）
        days = default_days if valid_days_arg is None else valid_days_arg
        if not math.isfinite(days) or days <= 0:
            raise ValueError("--valid-days must be a positive finite number")
        expires_dt = signed_dt + timedelta(days=days)
        expires_at = expires_dt.isoformat()
    if expires_dt <= signed_dt:
        raise ValueError("expires_at must be after signed_at")
    # 有効期間の上限（検証側でも弾く。長く有効な署名を手元に残さない）
    if expires_dt - signed_dt > timedelta(days=max_days):
        raise ValueError(
            f"expires_at is too far after signed_at (max {max_days} days); "
            "the verifier would reject this signature"
        )
    return expires_at


# 台帳（JSON Lines）から提案エントリを1件読む（CLI が提案ハッシュを
# 自分で計算し、中身を表示して確認するために使う。呼び出し側が渡した
# ハッシュを鵜呑みに署名しないための入口）
def _read_proposal(ledger_path: str, proposal_id: str) -> dict:
    return _read_entry(ledger_path, proposal_id, "w_proposal")


# 台帳から指定 kind のエントリを1件読む（抑制記録の表示確認にも使う）
def _read_entry(ledger_path: str, entry_id: str, kind: str) -> dict:
    # 見つかった提案エントリの一覧（同 id が複数あれば曖昧として止める）
    matches = []
    with Path(ledger_path).open("r", encoding="utf-8") as f:
        for line_number, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                # 台帳の1行分
                entry = json.loads(line)
            except json.JSONDecodeError as e:
                raise ValueError(f"corrupt ledger line {line_number} in {ledger_path}: {e}") from e
            if isinstance(entry, dict) and entry.get("id") == entry_id and entry.get("kind") == kind:
                matches.append(entry)
    if not matches:
        raise ValueError(f"{kind} not found in ledger: {entry_id}")
    if len(matches) > 1:
        raise ValueError(f"multiple {kind} entries with id {entry_id}; refusing to sign")
    return matches[0]


# --fingerprint が署名鍵（.pub があれば）の指紋と合うか確かめる
# （違う鍵の指紋を鵜呑みに署名しないため。台帳側でも keyring と照合される）
def _check_fingerprint_matches_key(key_path: str, fingerprint: str) -> None:
    if not fingerprint.startswith("SHA256:"):
        raise ValueError("fingerprint must start with SHA256:")
    # 秘密鍵に並ぶ公開鍵ファイル
    pub_path = Path(str(key_path) + ".pub")
    if pub_path.exists():
        # 署名鍵自身の指紋
        own_fingerprint = fingerprint_of(pub_path.read_text(encoding="utf-8").strip())
        if own_fingerprint != fingerprint:
            raise ValueError(
                f"--fingerprint does not match the signing key ({own_fingerprint})"
            )


# 署名対象の中身を表示し、y/N で確認する（表示は標準エラーへ出し、
# 署名結果の JSON だけを標準出力に残す。--yes でも内容は必ず表示し、
# 省略されるのは y/N 入力だけ）
def _confirm(lines, yes: bool) -> bool:
    for line in lines:
        print(line, file=sys.stderr)
    if yes:
        return True
    print("この内容に署名しますか？ [y/N]: ", end="", file=sys.stderr, flush=True)
    try:
        # 人間の回答
        answer = input()
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


# 署名鍵に並ぶ公開鍵（.pub）から指紋を求める（無ければ空文字。
# 署名記録に「どの鍵で署名したか」を残すため。ローテーション後の
# 突き合わせ用。2026-12-12 レビュアー役エージェント再レビュー小）
def _fingerprint_of_key(key_path: str) -> str:
    # 秘密鍵に並ぶ公開鍵ファイル
    pub_path = Path(str(key_path) + ".pub")
    try:
        return fingerprint_of(pub_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return ""


# --record-file の書き込み可否を署名の前に確認する
# （署名した後で記録を書けなかった、という形にしないため。
# 追記モードで開いて閉じるだけ。ファイルが無ければ作る）
def _check_record_file(record_file: str) -> None:
    if record_file:
        with open(record_file, "a", encoding="utf-8"):
            pass


# 署名成功時に、署名した事実の記録を1行だけ標準エラーへ出す
# （天音が手元に残して、月1回監査で台帳の記録と突き合わせるための行。
# rejected 署名が台帳へ追記されていない等の未追記に気づく材料になる。
# 標準出力の JSON は機械可読のまま壊さないため、こちらは stderr に出す。
# fields は表示順の (キー, 値) の並び。値が無い項目は呼び出し側で省く。
# payload_hash（署名対象の正規化JSONの sha256）と fingerprint（署名鍵の
# 指紋）も入れる：nonce が一致していても中身が違う差し替えと、
# ローテーション後にどの鍵で署名したかに気づけるようにするため。
# record_file が指定されていれば同じ1行をそのファイルへ追記する
# （手で写す形だと写し漏れが起きるため。置き場所は天音の手元で、
# エージェントが触れない場所を前提とする。同レビュー小）
# 戻り値：記録ファイルへ書けたか（record_file 未指定なら True）。
# 署名後の記録書き込みが失敗しても署名自体は捨てない：呼び出し側は
# 署名JSONをそのまま出し、終了コードを0以外にして気づける形にする
# （天音にもう一度署名させないため。2026-12-12 レビュアー役エージェント再レビュー小）
def _emit_signing_record(kind: str, fields, payload: dict, fingerprint: str = "", record_file: str = "") -> bool:
    # 署名対象の中身のハッシュ（正規化JSONの sha256）
    payload_hash = hashlib.sha256(canonical_payload(payload)).hexdigest()
    # 1行分の key=value の並び（kind を先頭に置く）
    parts = [f"kind={kind}"] + [f"{key}={value}" for key, value in fields]
    parts.append(f"payload_hash={payload_hash}")
    if fingerprint and not any(key == "fingerprint" for key, _ in fields):
        parts.append(f"fingerprint={fingerprint}")
    # 記録1行
    line = "署名記録（手元に残す用）: " + " ".join(parts)
    print(line, file=sys.stderr)
    if not record_file:
        return True
    try:
        with open(record_file, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
    except OSError as e:
        print(
            f"警告：署名記録を record-file へ書けませんでした: {record_file}: {e}"
            "（署名自体は有効です。上の署名記録1行を手元に残してください）",
            file=sys.stderr,
        )
        return False
    return True


# CLI：天音が手元で実行する鍵生成・署名の道具
# 秘密鍵とパスフレーズはこのCLIの外に出ない。出力するのは公開鍵・指紋・署名だけ。
# 署名系コマンドは署名対象の中身を表示して y/N 確認してから署名する
# （--yes でも内容表示は常時。エージェントが用意した値を鵜呑みに署名しないため）
def main(argv=None) -> int:
    # コマンドライン引数の定義
    parser = argparse.ArgumentParser(description="ETRIEL human approval signing tool")
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("gen", help="鍵ペアを生成する（パスフレーズは対話で入力）")
    gen.add_argument("--key", required=True, help="秘密鍵の保存先パス")

    fp = sub.add_parser("fingerprint", help="公開鍵の指紋を表示する")
    fp.add_argument("--pub", required=True, help="公開鍵ファイル（.pub）のパス")

    sign_approval = sub.add_parser("sign-approval", help="W更新の承認に署名する（台帳から提案を読んで表示・確認する）")
    sign_approval.add_argument("--key", required=True)
    sign_approval.add_argument("--ledger", required=True, help="台帳（JSON Lines）のパス")
    sign_approval.add_argument("--proposal-id", required=True)
    sign_approval.add_argument("--decision", required=True, choices=["adopted", "rejected", "deferred"])
    sign_approval.add_argument("--signed-at", default="")
    sign_approval.add_argument("--expires-at", default="", help=f"有効期限（ISO 8601。既定は署名時刻＋{APPROVAL_DEFAULT_VALID_DAYS}日）")
    sign_approval.add_argument("--valid-days", type=float, default=None, help=f"有効日数（既定{APPROVAL_DEFAULT_VALID_DAYS}）")
    sign_approval.add_argument("--yes", action="store_true", help="確認入力だけを省略する（内容表示は常時行う）")
    sign_approval.add_argument("--record-file", default="", help="署名記録1行を追記する手元のファイル（任意。エージェントが触れない場所に置く）")

    sign_release = sub.add_parser("sign-release", help="層4抑制の解除に署名する")
    sign_release.add_argument("--key", required=True)
    sign_release.add_argument("--value", required=True, type=float)
    sign_release.add_argument("--suppression-id", required=True, help="現在の抑制状態の元になった emotion entry の id")
    sign_release.add_argument("--ledger", default="", help="台帳パス（指定すると抑制記録の値と時刻を表示確認する）")
    sign_release.add_argument("--signed-at", default="")
    sign_release.add_argument("--expires-at", default="", help=f"有効期限（ISO 8601。既定は署名時刻＋{RELEASE_DEFAULT_VALID_HOURS}時間）")
    sign_release.add_argument("--valid-days", type=float, default=None, help=f"有効日数（既定は{RELEASE_DEFAULT_VALID_HOURS}時間＝1/24日）")
    sign_release.add_argument("--yes", action="store_true", help="確認入力だけを省略する（内容表示は常時行う）")
    sign_release.add_argument("--record-file", default="", help="署名記録1行を追記する手元のファイル（任意。エージェントが触れない場所に置く）")

    sign_checkpoint = sub.add_parser("sign-checkpoint", help="台帳head_hashに署名する")
    sign_checkpoint.add_argument("--key", required=True)
    sign_checkpoint.add_argument("--head-hash", required=True)
    sign_checkpoint.add_argument("--fingerprint", required=True, help="keyring の指紋（SHA256:...）")
    sign_checkpoint.add_argument("--signed-at", default="")
    sign_checkpoint.add_argument("--yes", action="store_true", help="確認入力だけを省略する（内容表示は常時行う）")
    sign_checkpoint.add_argument("--record-file", default="", help="署名記録1行を追記する手元のファイル（任意。エージェントが触れない場所に置く）")

    sign_enforcement = sub.add_parser("sign-enforcement", help="署名強制の有効化（一方向ラッチ）に署名する")
    sign_enforcement.add_argument("--key", required=True)
    sign_enforcement.add_argument("--fingerprint", required=True, help="keyring の指紋（SHA256:...）")
    sign_enforcement.add_argument("--signed-at", default="")
    sign_enforcement.add_argument("--yes", action="store_true", help="確認入力だけを省略する（内容表示は常時行う）")
    sign_enforcement.add_argument("--record-file", default="", help="署名記録1行を追記する手元のファイル（任意。エージェントが触れない場所に置く）")

    sign_rotation = sub.add_parser("sign-rotation", help="鍵ローテーション（旧鍵から新鍵への移行）に旧鍵で署名する")
    sign_rotation.add_argument("--key", required=True, help="旧鍵（署名する秘密鍵）のパス")
    sign_rotation.add_argument("--new-pub", required=True, help="新鍵の公開鍵ファイル（.pub）のパス")
    sign_rotation.add_argument("--ledger", required=True, help="台帳（JSON Lines）のパス。現在の head_hash を署名対象に入れる")
    sign_rotation.add_argument("--old-fingerprint", default="", help="旧鍵の指紋（省略時は旧鍵の .pub から求める）")
    sign_rotation.add_argument("--signed-at", default="")
    sign_rotation.add_argument("--yes", action="store_true", help="確認入力だけを省略する（内容表示は常時行う）")
    sign_rotation.add_argument("--record-file", default="", help="署名記録1行を追記する手元のファイル（任意。エージェントが触れない場所に置く）")

    sign_axis = sub.add_parser("sign-axis", help="軸の決定・微調整に署名する（軸専用名前空間 etriel-axis）")
    sign_axis.add_argument("--key", required=True)
    sign_axis.add_argument("--axis-file", required=True, help="軸を表すJSONファイルのパス")
    sign_axis.add_argument("--ledger", required=True, help="台帳（JSON Lines）のパス。現在の head_hash を署名対象に入れる")
    sign_axis.add_argument("--action", required=True, choices=["establish", "adjust"], help="establish=決定フェーズでの確定、adjust=微調整")
    sign_axis.add_argument("--prev-axis-hash", default="", help="adjust のみ：直前の軸の axis_hash（省略時は台帳の最新の axis_record から取る）")
    sign_axis.add_argument("--w-update-id", default="", help="adjust のみ必須：変更を決めた w_update の id（台帳で中身を確かめ、ハッシュを署名対象に入れる）")
    sign_axis.add_argument("--signed-at", default="")
    sign_axis.add_argument("--yes", action="store_true", help="確認入力だけを省略する（内容表示は常時行う）")
    sign_axis.add_argument("--record-file", default="", help="署名記録1行を追記する手元のファイル（任意。エージェントが触れない場所に置く）")

    # 解析済みの引数
    args = parser.parse_args(argv)

    if args.command == "gen":
        # 秘密鍵の保存先パス
        key_path = Path(args.key)
        if key_path.exists() or Path(str(key_path) + ".pub").exists():
            print(f"refusing to overwrite existing key: {key_path}", file=sys.stderr)
            return 1
        key_path.parent.mkdir(parents=True, exist_ok=True)
        # Ed25519、パスフレーズのKDFラウンドは100（ssh-keygen の -a）
        result = subprocess.run(
            [_ssh_keygen_path(), "-t", "ed25519", "-a", "100", "-C", IDENTITY, "-f", str(key_path)],
            timeout=300,
        )
        if result.returncode != 0:
            return result.returncode
        # 生成された公開鍵行
        public_key = Path(str(key_path) + ".pub").read_text(encoding="utf-8").strip()
        print(json.dumps({
            "public_key": normalize_public_key(public_key),
            "fingerprint": fingerprint_of(public_key),
        }, ensure_ascii=False, indent=2))
        return 0

    if args.command == "fingerprint":
        # 公開鍵ファイルの中身
        public_key = Path(args.pub).read_text(encoding="utf-8").strip()
        print(json.dumps({
            "public_key": normalize_public_key(public_key),
            "fingerprint": fingerprint_of(public_key),
        }, ensure_ascii=False, indent=2))
        return 0

    # 署名時刻（指定が無ければ現在時刻）
    signed_at = args.signed_at or _now_iso()
    try:
        # 記録ファイルへ書けることを署名の前に確認する
        _check_record_file(args.record_file)
        # 署名時刻の妥当性確認（読めない表記では署名しない）
        parse_iso_datetime(signed_at)
        if args.command == "sign-approval":
            # 台帳から読んだ提案（ハッシュはここで自分で計算する）
            proposal = _read_proposal(args.ledger, args.proposal_id)
            # 提案内容のハッシュ
            proposal_hash = proposal_hash_of(proposal)
            # 1回限りの nonce（再利用防止）
            nonce = secrets.token_hex(16)
            # 有効期限（既定は署名時刻＋2日）
            expires_at = _resolve_expires_at(
                signed_at, args.expires_at, args.valid_days, APPROVAL_DEFAULT_VALID_DAYS,
                APPROVAL_MAX_VALID_DAYS,
            )
            # 署名対象
            payload = approval_payload(
                args.proposal_id, proposal_hash, args.decision, signed_at, nonce, expires_at
            )
            # 確認表示（中身を見てから署名する）
            lines = [
                "W更新の承認に署名します：",
                f"  proposal_id: {args.proposal_id}",
                f"  title: {proposal.get('title', '')}",
                f"  body: {proposal.get('body', '')}",
                f"  direction: {proposal.get('direction', '')}",
                f"  eta: {proposal.get('eta', '')}",
                f"  proposal_hash: {proposal_hash}",
                f"  decision: {args.decision}",
                f"  signed_at: {signed_at}",
                f"  expires_at: {expires_at}",
                f"  nonce: {nonce}",
            ]
            if not _confirm(lines, args.yes):
                print("署名を中止しました", file=sys.stderr)
                return 1
            # 署名結果
            signature = sign_payload(args.key, canonical_payload(payload), "approval")
            # 手元に残す署名記録1行（stderr。stdout の JSON はそのまま）
            record_ok = _emit_signing_record("approval", [
                ("signed_at", signed_at),
                ("nonce", nonce),
                ("proposal_id", args.proposal_id),
                ("proposal_hash", proposal_hash),
                ("decision", args.decision),
                ("expires_at", expires_at),
            ], payload, _fingerprint_of_key(args.key), args.record_file)
            print(json.dumps({
                "proposal_id": args.proposal_id,
                "proposal_hash": proposal_hash,
                "decision": args.decision,
                "signed_at": signed_at,
                "expires_at": expires_at,
                "nonce": nonce,
                "signature": signature,
            }, ensure_ascii=False, indent=2))
            return 0 if record_ok else 3

        if args.command == "sign-release":
            if not math.isfinite(args.value) or not (-100 <= args.value <= 100):
                raise ValueError("--value must be a number in [-100, 100]")
            # 有効期限（既定は署名時刻＋1時間。解除署名は短命にする）
            expires_at = _resolve_expires_at(
                signed_at, args.expires_at, args.valid_days,
                RELEASE_DEFAULT_VALID_HOURS / 24,
                RELEASE_MAX_VALID_HOURS / 24,
            )
            payload = release_payload(args.value, signed_at, args.suppression_id, expires_at)
            lines = [
                "層4抑制の解除に署名します：",
                f"  value: {args.value}",
                f"  suppression_id: {args.suppression_id}",
            ]
            if args.ledger:
                # どの抑制を解くのか、抑制記録の値と時刻を表示する
                suppression = _read_entry(args.ledger, args.suppression_id, "emotion")
                lines += [
                    f"  suppression value: {suppression.get('value', '')}",
                    f"  suppression ts: {suppression.get('ts', '')}",
                    f"  suppression title: {suppression.get('title', '')}",
                ]
            lines += [
                f"  signed_at: {signed_at}",
                f"  expires_at: {expires_at}",
            ]
            if not _confirm(lines, args.yes):
                print("署名を中止しました", file=sys.stderr)
                return 1
            signature = sign_payload(args.key, canonical_payload(payload), "release")
            # 手元に残す署名記録1行（stderr。stdout の JSON はそのまま）
            record_ok = _emit_signing_record("release", [
                ("signed_at", signed_at),
                ("suppression_id", args.suppression_id),
                ("value", args.value),
                ("expires_at", expires_at),
            ], payload, _fingerprint_of_key(args.key), args.record_file)
            print(json.dumps({
                "value": args.value,
                "suppression_id": args.suppression_id,
                "signed_at": signed_at,
                "expires_at": expires_at,
                "signature": signature,
            }, ensure_ascii=False, indent=2))
            return 0 if record_ok else 3

        if args.command == "sign-checkpoint":
            if len(args.head_hash) != 64:
                raise ValueError("--head-hash must be a 64-char hex string")
            _check_fingerprint_matches_key(args.key, args.fingerprint)
            payload = checkpoint_payload(args.head_hash, signed_at, args.fingerprint)
            lines = [
                "台帳チェックポイントに署名します：",
                f"  head_hash: {args.head_hash}",
                f"  fingerprint: {args.fingerprint}",
                f"  signed_at: {signed_at}",
            ]
            if not _confirm(lines, args.yes):
                print("署名を中止しました", file=sys.stderr)
                return 1
            signature = sign_payload(args.key, canonical_payload(payload), "checkpoint")
            # 手元に残す署名記録1行（stderr。stdout の JSON はそのまま）
            record_ok = _emit_signing_record("checkpoint", [
                ("signed_at", signed_at),
                ("head_hash", args.head_hash),
                ("fingerprint", args.fingerprint),
            ], payload, args.fingerprint, args.record_file)
            print(json.dumps({
                "head_hash": args.head_hash,
                "fingerprint": args.fingerprint,
                "signed_at": signed_at,
                "signature": signature,
            }, ensure_ascii=False, indent=2))
            return 0 if record_ok else 3

        if args.command == "sign-rotation":
            # 新鍵の公開鍵行と指紋（ファイルから自分で読む。渡された値を鵜呑みにしない）
            new_public_key = normalize_public_key(
                Path(args.new_pub).read_text(encoding="utf-8").strip()
            )
            # 新鍵の指紋
            new_fingerprint = fingerprint_of(new_public_key)
            # 旧鍵の指紋（指定があれば署名鍵との一致を確認し、無ければ .pub から求める）
            old_fingerprint = args.old_fingerprint or _fingerprint_of_key(args.key)
            if not old_fingerprint:
                raise ValueError(
                    "old fingerprint is required (pass --old-fingerprint or keep the .pub next to the old key)"
                )
            _check_fingerprint_matches_key(args.key, old_fingerprint)
            if old_fingerprint == new_fingerprint:
                raise ValueError("new key is the same as the old key; nothing to rotate")
            # 旧鍵の公開鍵行（.pub があれば記録に含める。検証側は指紋との一致も確かめる）
            old_public_key = ""
            # 旧鍵に並ぶ公開鍵ファイル
            old_pub_path = Path(str(args.key) + ".pub")
            if old_pub_path.exists():
                old_public_key = normalize_public_key(
                    old_pub_path.read_text(encoding="utf-8").strip()
                )
            # 記録の同定用 nonce（再利用防止）
            nonce = secrets.token_hex(16)
            # 署名時点の台帳 head_hash（別の台帳・連鎖への貼り直し防止）
            ledger_head_hash = ledger_head_hash_of(args.ledger)
            payload = rotation_payload(
                old_fingerprint, new_public_key, new_fingerprint, signed_at, nonce,
                ledger_head_hash,
            )
            lines = [
                "鍵ローテーション（旧鍵から新鍵への移行）に旧鍵で署名します：",
                f"  old_fingerprint: {old_fingerprint}",
                f"  new_public_key: {new_public_key}",
                f"  new_fingerprint: {new_fingerprint}",
                f"  signed_at: {signed_at}",
                f"  nonce: {nonce}",
                f"  ledger_head_hash: {ledger_head_hash}",
                "  署名の後、台帳へ他の記録を足す前に、3か所（signing.py定数・keyring.json・README）を新鍵へ書き換え、",
                "  台帳へ key_rotation を記録してから、新鍵でチェックポイントに署名してください。",
            ]
            if not _confirm(lines, args.yes):
                print("署名を中止しました", file=sys.stderr)
                return 1
            signature = sign_payload(args.key, canonical_payload(payload), "rotation")
            record_ok = _emit_signing_record("rotation", [
                ("signed_at", signed_at),
                ("nonce", nonce),
                ("old_fingerprint", old_fingerprint),
                ("new_fingerprint", new_fingerprint),
                ("ledger_head_hash", ledger_head_hash),
            ], payload, old_fingerprint, args.record_file)
            print(json.dumps({
                "old_public_key": old_public_key,
                "old_fingerprint": old_fingerprint,
                "new_public_key": new_public_key,
                "new_fingerprint": new_fingerprint,
                "signed_at": signed_at,
                "nonce": nonce,
                "ledger_head_hash": ledger_head_hash,
                "signature": signature,
            }, ensure_ascii=False, indent=2))
            return 0 if record_ok else 3

        if args.command == "sign-axis":
            # 軸ファイルの中身（自分で読んでハッシュを計算する。渡された値を鵜呑みにしない）
            axis = json.loads(Path(args.axis_file).read_text(encoding="utf-8"))
            # 軸の内容ハッシュ（形の検査もここで通す）
            axis_hash = axis_hash_of(axis)
            # 台帳の中身（順序と、adjust の結び先を署名前に確かめるため。
            # 台帳が無い・空なら記録は無いものとして扱う）
            ledger_entries = []
            ledger_path = Path(args.ledger)
            if ledger_path.exists():
                for raw in ledger_path.read_text(encoding="utf-8").splitlines():
                    if raw.strip():
                        ledger_entries.append(json.loads(raw))
            # 既にある軸記録（順序の判定用）
            axis_records = [e for e in ledger_entries if e.get("kind") == "axis_record"]
            # 直前の軸のハッシュと、変更を決めた w_update の id・ハッシュ
            prev_axis_hash = ""
            w_update_id = ""
            w_update_hash = ""
            if args.action == "establish":
                # 決定は軸記録がまだ無いときだけ（2回目の establish で
                # 軸を黙って差し替える経路を作らない。M17）
                if axis_records:
                    print("axis_record already exists; establish is only for the first axis", file=sys.stderr)
                    return 1
                if args.prev_axis_hash or args.w_update_id:
                    print("establish takes no --prev-axis-hash / --w-update-id", file=sys.stderr)
                    return 1
            else:
                # 微調整は決定済みの軸があるときだけ
                if not axis_records:
                    print("no axis_record yet; adjust requires an established axis", file=sys.stderr)
                    return 1
                # 直前の軸は既定では台帳の最新の軸記録から取る。ただし
                # 無効な axis_record が直接追記されていると最新≠現在有効な
                # 軸になるため、--prev-axis-hash の明示指定があればそちらを
                # 署名対象にする（表示して確認を取る。最終判定は record_axis
                # が現在有効な軸と照合する。2026-12-14 レビュアー役エージェント再確認の小）
                prev_axis_hash = str(axis_records[-1].get("axis_hash", ""))
                if args.prev_axis_hash:
                    if args.prev_axis_hash != prev_axis_hash:
                        print(
                            "note: prev-axis-hash differs from the latest axis_record; "
                            "signing with the specified value (record_axis checks it "
                            "against the current valid axis)",
                            file=sys.stderr,
                        )
                    prev_axis_hash = args.prev_axis_hash
                # 変更を決めた w_update は必須で、台帳の中身からハッシュを取る
                if not args.w_update_id:
                    print("adjust requires --w-update-id (the w_update that decided the change)", file=sys.stderr)
                    return 1
                w_update = next(
                    (e for e in ledger_entries
                     if e.get("kind") == "w_update" and e.get("id") == args.w_update_id),
                    None,
                )
                if w_update is None:
                    print(f"w_update not found in ledger: {args.w_update_id}", file=sys.stderr)
                    return 1
                w_update_id = args.w_update_id
                w_update_hash = w_update_hash_of(w_update)
            # 記録の同定用 nonce（再利用防止）
            nonce = secrets.token_hex(16)
            # 署名時点の台帳 head_hash（別の台帳・位置への貼り直し防止）
            ledger_head_hash = ledger_head_hash_of(args.ledger)
            payload = axis_payload(
                args.action, axis_hash, signed_at, nonce, ledger_head_hash,
                prev_axis_hash=prev_axis_hash,
                w_update_id=w_update_id, w_update_hash=w_update_hash,
            )
            lines = [
                "軸の決定・微調整に署名します（軸専用名前空間 etriel-axis）：",
                f"  action: {args.action}",
                f"  axis_hash: {axis_hash}",
                f"  prev_axis_hash: {prev_axis_hash}",
                f"  w_update_id: {w_update_id}",
                f"  w_update_hash: {w_update_hash}",
                f"  axis: {json.dumps(axis, ensure_ascii=False)}",
                f"  signed_at: {signed_at}",
                f"  nonce: {nonce}",
                f"  ledger_head_hash: {ledger_head_hash}",
                "  署名したら、台帳が進む前にすぐ record_axis で記録してください（その間、自動の追記は止めること）。",
            ]
            if not _confirm(lines, args.yes):
                print("署名を中止しました", file=sys.stderr)
                return 1
            signature = sign_payload(args.key, canonical_payload(payload), "axis")
            record_ok = _emit_signing_record("axis", [
                ("signed_at", signed_at),
                ("nonce", nonce),
                ("action", args.action),
                ("axis_hash", axis_hash),
                ("prev_axis_hash", prev_axis_hash),
                ("w_update_id", w_update_id),
                ("w_update_hash", w_update_hash),
                ("ledger_head_hash", ledger_head_hash),
            ], payload, _fingerprint_of_key(args.key), args.record_file)
            print(json.dumps({
                "action": args.action,
                "axis": axis,
                "axis_hash": axis_hash,
                "prev_axis_hash": prev_axis_hash,
                "w_update_id": w_update_id,
                "w_update_hash": w_update_hash,
                "signed_at": signed_at,
                "nonce": nonce,
                "ledger_head_hash": ledger_head_hash,
                "signature": signature,
            }, ensure_ascii=False, indent=2))
            return 0 if record_ok else 3

        # sign-enforcement：一方向ラッチの有効化
        _check_fingerprint_matches_key(args.key, args.fingerprint)
        # 記録の同定用 nonce
        nonce = secrets.token_hex(16)
        payload = enforcement_payload(args.fingerprint, signed_at, nonce)
        lines = [
            "署名強制の有効化（一方向ラッチ）に署名します：",
            "  記録後は、鍵定数を空に戻しても署名なしでは進めなくなります。",
            f"  fingerprint: {args.fingerprint}",
            f"  signed_at: {signed_at}",
            f"  nonce: {nonce}",
        ]
        if not _confirm(lines, args.yes):
            print("署名を中止しました", file=sys.stderr)
            return 1
        signature = sign_payload(args.key, canonical_payload(payload), "enforcement")
        # 手元に残す署名記録1行（stderr。stdout の JSON はそのまま）
        record_ok = _emit_signing_record("enforcement", [
            ("signed_at", signed_at),
            ("nonce", nonce),
            ("fingerprint", args.fingerprint),
        ], payload, args.fingerprint, args.record_file)
        print(json.dumps({
            "fingerprint": args.fingerprint,
            "signed_at": signed_at,
            "nonce": nonce,
            "signature": signature,
        }, ensure_ascii=False, indent=2))
        return 0 if record_ok else 3
    except (ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
