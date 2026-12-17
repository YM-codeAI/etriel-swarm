# ETRIEL スウォーム本体：層1の票集約と層3の思想ゲート判定（設計書 v5 層1・層3）
# 票の構成は Muse 1／Anthropic 1／OpenAI 1／Google 1 の4票（2026-12-09、天音の決定）。
# 同一モデルの票は投票前に1票にまとめる（ルールC）。系統内で割れた場合は比例配分で割り、
# 同点は人間に回す。思想ゲートは実効票数の過半数（> 1/2）の支持で採択候補とし、
# 不採用でも有意だったものは archived-minority に保管する（保管自体は台帳側の記録）

import hashlib
import json
from datetime import datetime, timedelta, timezone
from fractions import Fraction

from pathlib import Path

import ledger
import signing


# 票として認める値（賛成／反対／棄権）
VOTE_VALUES = frozenset({"for", "against", "abstain"})

# クォーラム：判定に必要な最低系統数（暫定値。1系統だけでは採択候補にしない）
# 数えるのは棄権を除き賛否を出した系統のみ。PILOT-02 の実票が出たら見直す
# （2026-12-12、レビュアー役エージェントのレビュー回答を受けて明記）
MIN_LINEAGES = 2

# eta の上限（確定値。2026-12-13、天音決定）。
# eta は軸からの許容ずれの予算であり、1回の採択で消費してよいずれの上限。
# 軸項目ごとのずれ累積の上限を1.0とし、累積が0.5（50%）に達したら
# 確認フェーズを発動する。これが「50%のずれ」の分母の定義である。
# 標準換算は小=0.02・中=0.05・大=0.10を確定値とし、ETA_MAX は大の値。
# 全体（全項目合計）の閾値も同じ考え方で見るが、項目ごとの50%を主とし、
# 全体は補助として扱う
# ずれの大きさの固定換算（確定値）
DEVIATION_SIZE_VALUES = {"small": 0.02, "medium": 0.05, "large": 0.10}
# eta の上限は固定換算の「大」から導く（別々の定数にすると片方だけ
# 変えたときに食い違うため。2026-12-14 レビュアー役エージェントレビュー小）
ETA_MAX = DEVIATION_SIZE_VALUES["large"]
# 軸項目ごとのずれ累積の上限（分母）
AXIS_DEVIATION_LIMIT = 1.0
# 確認フェーズ発動の閾値（上限1.0の50%）
AXIS_DEVIATION_THRESHOLD = 0.5
# 保留・一部取り入れの後の再発動に必要な追加のずれ（M12）。発動閾値の
# 半分を「一定量」とする：閾値そのものだと残りが上限近くまで溜まってから
# でないと再確認できず、小さすぎると保留のたびに確認が乱発するため。
# 累積が上限 AXIS_DEVIATION_LIMIT に達した場合は基準によらず発動する
# （上限は分母であると同時に、再発動を先送りできる限界でもある）
DEVIATION_RETRIGGER_DELTA = AXIS_DEVIATION_THRESHOLD / 2
# ずれ申告の記録と累積計算は v6.18 で実装した（append_deviation_report／
# deviation_accumulation。away＝軸から離れる、under＝やれるのにやらなかった側）

# 人間承認の有効期限（暫定値。使われていない adopted が何か月後でも有効なまま
# 残らないようにする。署名つき承認は署名内の expires_at（CLI既定2日）が
# これより短く効き、こちらは未署名の旧形式承認への上限として残す）
APPROVAL_MAX_AGE_DAYS = 30

# signed_at が現在（または w_update の ts）より未来でも許容する時計ずれ
# （天音の手元時計と台帳側の時計の数分のずれで正規の承認を弾かないため。
# 2026-12-12 レビュアー役エージェント再レビュー。これを超える未来は従来どおり拒否する）
SIGNED_AT_FUTURE_TOLERANCE = timedelta(minutes=5)

# 監査の signed_at_ts_skew は向きで分ける（2026-12-12 レビュアー役エージェント再レビュー中）：
# signed_at が ts より未来の向きは、許容5分を超えたら append 側で弾かれるはず
# なので、監査で1件でも出たら異常（時計の狂いか、検証を通らない経路での追記）。
# signed_at が ts より過去の向きは「署名してから貼り戻す」通常の流れで、
# 期限内なら正常。skew には出さず、有効期間の半分以上たってから追記された
# ものだけ signed_at_late_append に絞って出す（下の monthly_audit 参照）。
# 半分の基準だけだと、有効期間を長く取った署名ほど遅い追記が目立たなく
# なる（承認7日なら3.5日まで出ない）ため、絶対値の上限も併用する：
# 承認（decision）は24時間、解除（emotion）は1時間を超える遅れでも出す。
# late_append は要確認の一覧で、invalid 扱いにはしない
# （2026-12-12 レビュアー役エージェント再レビュー小）
LATE_APPEND_ABSOLUTE_DELAY = {
    "decision": timedelta(hours=24),
    "emotion": timedelta(hours=1),
}

# 署名の有効期間の上限（検証側の上限。CLI の既定・README はエージェントが
# 書き換えられるため、長く有効な署名や未来の signed_at はここで弾く。
# 承認は既定2日に対して上限7日、解除は既定1時間に対して上限24時間。
# 2026-12-12 レビュアー役エージェント再レビュー中1：解除365日・signed_at 2日先が通った）
APPROVAL_SIGNATURE_MAX_VALIDITY = timedelta(days=signing.APPROVAL_MAX_VALID_DAYS)
RELEASE_SIGNATURE_MAX_VALIDITY = timedelta(hours=signing.RELEASE_MAX_VALID_HOURS)


# 票のリストを系統ごとに1票へ集約し、実効票数と判定を返す
# votes は {"lineage": 系統名, "vote": "for"|"against"|"abstain"} のリスト。
# 系統の重みは合計1で、棄権を除いた票の割合で賛成・反対に比例配分する。
# 全員棄権の系統は棄権として数え、実効票数には入れない
# 戻り値：{"for": 実効賛成票, "against": 実効反対票, "abstain_lineages": 棄権系統数,
#          "agreement": 賛成割合（票が無ければ None）, "outcome": 判定}
# 判定は "adopt-candidate"（過半数の支持）／"reject"（過半数の反対）／
#        "human"（同点、または過半数に届かない）／"no-votes"（有効票なし）
# 値が不正な場合は ValueError を送出する
def tally_votes(votes) -> dict:
    if not isinstance(votes, (list, tuple)):
        raise ValueError("votes must be a list of {'lineage': str, 'vote': str}")
    # 系統ごとの票の集計（系統名 → {"for": n, "against": n, "abstain": n}）
    by_lineage: dict = {}
    for v in votes:
        if not isinstance(v, dict) or not isinstance(v.get("lineage"), str) or not v["lineage"].strip():
            raise ValueError("each vote needs a non-empty 'lineage' string")
        if v.get("vote") not in VOTE_VALUES:
            raise ValueError(f"invalid vote: {v.get('vote')!r}")
        # その系統の集計（初出なら0で作る）
        counts = by_lineage.setdefault(v["lineage"].strip().casefold(), {"for": 0, "against": 0, "abstain": 0})
        counts[v["vote"]] += 1

    # 実効賛成票・実効反対票・棄権した系統数
    # 比例配分（1/3 等）の境目で丸め誤差が出ないよう Fraction で数える
    eff_for = Fraction(0)
    eff_against = Fraction(0)
    abstain_lineages = 0
    for counts in by_lineage.values():
        # その系統の有効票（棄権を除く）
        cast = counts["for"] + counts["against"]
        if cast == 0:
            abstain_lineages += 1
            continue
        # 系統の重み1を比例配分する
        eff_for += Fraction(counts["for"], cast)
        eff_against += Fraction(counts["against"], cast)

    # 実効票数の合計
    total = eff_for + eff_against
    if total == 0:
        return {
            "for": 0.0,
            "against": 0.0,
            "abstain_lineages": abstain_lineages,
            "agreement": None,
            "outcome": "no-votes",
        }

    # 賛成割合（一致度）
    agreement = float(eff_for / total)
    # 判定（過半数 > 1/2。同点・過半数未満・クォーラム未満は人間に回す）
    if len(by_lineage) - abstain_lineages < MIN_LINEAGES:
        outcome = "human"
    elif eff_for > total / 2:
        outcome = "adopt-candidate"
    elif eff_against > total / 2:
        outcome = "reject"
    else:
        outcome = "human"

    return {
        "for": float(eff_for),
        "against": float(eff_against),
        "abstain_lineages": abstain_lineages,
        "agreement": agreement,
        "outcome": outcome,
    }


# 集約結果と有意性から、提案の行き先を決める（層3 思想ゲート）
# significant は統計ゲートで「有意なぶれ」と判定されたか。
# 戻り値："adopt-candidate"／"archived-minority"（不採用だが有意）／"rejected"／"human"
def classify_outcome(tally: dict, significant: bool) -> str:
    # 集約の判定
    outcome = tally.get("outcome")
    if outcome == "adopt-candidate":
        return "adopt-candidate"
    if outcome in ("human", "no-votes"):
        return "human"
    # 不採用（reject）：有意だったものは少数派として保管する
    if significant:
        return "archived-minority"
    return "rejected"


# 台帳パスから keyring（公開鍵の3か所照合）を読み込む
# 設定は台帳と同じフォルダの keyring.json、READMEはこのファイルと同じフォルダ。
# 常に両パスを渡す（configured のときは3か所すべてが必須のため）
def _keyring_for(path) -> dict:
    return signing.load_keyring(
        config_path=Path(path).parent / "keyring.json",
        readme_path=Path(__file__).parent / "README.md",
    )


# ISO文字列を datetime に読む（読めなければ None）
def _parse_time_or_none(value):
    try:
        return signing.parse_iso_datetime(value)
    except (ValueError, TypeError):
        return None


# 台帳内の署名強制（signing_enforcement）記録の一覧
def _enforcement_entries(entries: list) -> list:
    return [e for e in entries if e.get("kind") == "signing_enforcement"]


# 台帳内の鍵ローテーション（key_rotation）記録の一覧
def _rotation_entries(entries: list) -> list:
    return [e for e in entries if e.get("kind") == "key_rotation"]


# enforcement を根に鍵ローテーション連鎖を辿り、現在の有効鍵と
# 過去の鍵（指紋→公開鍵）を決める（2026-12-13、天音の承認で実装）。
# 連鎖の規則：enforcement が根（指紋）を作り、key_rotation は
# 「現在の先頭指紋＝old_fingerprint」で、旧鍵署名が検証でき、
# 新公開鍵の指紋が new_fingerprint と合い、nonce／署名が未使用の
# ときだけ先頭を新指紋へ進める。規則に合わないローテーションは
# invalid として数え、先頭は進めない（偽記録は止める方向にしか働かない）。
# 旧鍵紛失時の escape hatch（3か所書き換え＋新しい enforcement）は、
# 先頭と違う指紋の enforcement として現れる。これを新しい根として
# 受け入れる代わりに escape_hatch=True で監査に残し、人間が確認する。
# 戻り値：keys（指紋→公開鍵。過去の承認・チェックポイントの検証用。
# 根の公開鍵はローテーションの old_public_key か現在の keyring で
# 分かる範囲だけ入る）／head_fingerprint（連鎖の先頭。enforcement が
# 無ければ None）／invalid_rotation_ids（全期間）／
# invalid_rotation_ids_current（現在の根以降）／escape_hatch／
# rotation_status（id→"valid"／"invalid"／"unverifiable"）
def _key_chain(entries: list, keyring: dict) -> dict:
    # 指紋から公開鍵への対応（分かった範囲）
    keys = {}
    if keyring.get("configured") and keyring.get("consistent"):
        keys[keyring["fingerprint"]] = keyring["public_key"]
    # 連鎖の先頭指紋（enforcement が出るまでは None）
    head = None
    # escape hatch（先頭と違う指紋の enforcement）があったか
    escape_hatch = False
    # 規則に合わなかったローテーションの id（全期間／現在の根以降）
    invalid_all = []
    invalid_current = []
    # ローテーションごとの状態
    rotation_status = {}
    # 使用済み nonce／署名（再利用防止）
    seen_nonces = set()
    seen_signatures = set()
    # 先頭指紋の履歴（記録位置 index の直後からその指紋が先頭になる）。
    # 承認・解除・チェックポイントの検証は「その記録が台帳へ入った
    # 時点で先頭だった鍵」でだけ行うために使う（2026-12-13 レビュアー役エージェント
    # レビュー高1：ローテーション後に旧鍵で新しく署名した承認を、
    # signed_at を過去に偽って通す経路を、台帳上の位置で閉じる）
    head_history = []
    # 連鎖の根が変わった記録（escape hatch）の一覧（即時表示用）
    root_changes = []
    for index, e in enumerate(entries):
        if e.get("kind") == "signing_enforcement":
            # enforcement の指紋（根）
            fingerprint = e.get("fingerprint")
            if not isinstance(fingerprint, str) or not fingerprint.startswith("SHA256:"):
                continue
            if head is not None and fingerprint != head:
                # 連鎖と切れた新しい根＝旧鍵紛失時の escape hatch として扱う
                escape_hatch = True
                invalid_current = []
                root_changes.append({
                    "id": e.get("id"),
                    "index": index,
                    "previous_fingerprint": head,
                    "fingerprint": fingerprint,
                    # 根を切り替えた enforcement に署名があるか。
                    # _key_chain は署名を検証せず根の切り替えとして
                    # 受け付けるため、署名の無いゴミ記録による切り替えと
                    # 本物の escape hatch を監査・警告で見分けられるよう
                    # 併記する（2026-12-13 レビュアー役エージェントコード照合 小）
                    "signature_present": bool(e.get("signature")),
                })
            head = fingerprint
            head_history.append((index, head))
            continue
        if e.get("kind") != "key_rotation":
            continue
        # ローテーション記録の各項目
        old_fingerprint = e.get("old_fingerprint")
        new_fingerprint = e.get("new_fingerprint")
        nonce = e.get("nonce")
        signature = e.get("signature")
        status = "invalid"
        try:
            # 旧鍵・新鍵の公開鍵（正規形。指紋との一致も確かめる）
            old_public_key = signing.normalize_public_key(str(e.get("old_public_key", "")))
            new_public_key = signing.normalize_public_key(str(e.get("new_public_key", "")))
            fields_ok = (
                head is not None
                and old_fingerprint == head
                and isinstance(new_fingerprint, str)
                and new_fingerprint.startswith("SHA256:")
                and new_fingerprint != old_fingerprint
                and signing.fingerprint_of(old_public_key) == old_fingerprint
                and signing.fingerprint_of(new_public_key) == new_fingerprint
                and isinstance(nonce, str)
                and len(nonce) >= signing.NONCE_MIN_LENGTH
                and nonce not in seen_nonces
                and isinstance(signature, str)
                and signature not in seen_signatures
                and _parse_time_or_none(e.get("signed_at")) is not None
                # 署名対象の台帳 head_hash が、この記録の直前行
                # （prev_hash）と一致すること。別の台帳・連鎖・位置へ
                # 貼り直したローテーション署名は invalid になる
                and isinstance(e.get("ledger_head_hash"), str)
                and len(e.get("ledger_head_hash")) == 64
                and e.get("ledger_head_hash") == e.get("prev_hash")
            )
        except ValueError:
            fields_ok = False
        if fields_ok:
            # 署名対象（旧指紋・新公開鍵・新指紋・署名時刻・nonce・台帳 head_hash）
            payload = signing.canonical_payload(signing.rotation_payload(
                old_fingerprint, new_public_key, new_fingerprint,
                str(e.get("signed_at", "")), nonce,
                str(e.get("ledger_head_hash", "")),
            ))
            status = signing.verify_signature_status(
                old_public_key, payload, signature, "rotation"
            )
        rotation_status[e.get("id")] = status
        if status == "valid":
            seen_nonces.add(nonce)
            seen_signatures.add(signature)
            keys[old_fingerprint] = old_public_key
            keys[new_fingerprint] = new_public_key
            head = new_fingerprint
            head_history.append((index, head))
        else:
            invalid_all.append(e.get("id"))
            invalid_current.append(e.get("id"))
    return {
        "keys": keys,
        "head_fingerprint": head,
        "invalid_rotation_ids": invalid_all,
        "invalid_rotation_ids_current": invalid_current,
        "escape_hatch": escape_hatch,
        "rotation_status": rotation_status,
        "head_history": head_history,
        "root_changes": root_changes,
    }


# 台帳位置 index の記録が入った時点で連鎖の先頭だった指紋
# （その記録より前に enforcement／有効な key_rotation が無ければ None）
def _head_fingerprint_before(chain: dict, index: int):
    # index より前で最後に先頭が決まった指紋
    head = None
    for changed_at, fingerprint in chain["head_history"]:
        if changed_at >= index:
            break
        head = fingerprint
    return head


# 署名まわりの即時警告（承認待ち画面 の常時表示用。2026-12-13 レビュアー役エージェント
# レビュー中1：escape hatch の検出を月1回監査だけにしない）。
# 連鎖の根が変わった記録と、現在の根以降の invalid ローテーションを
# 返す。月次監査を待たず、承認待ち画面 を開いた時点で気づけるようにする
def signing_alerts(entries: list) -> list:
    # keyring なしでも連鎖の形（根の変化・invalid）は辿れる
    chain = _key_chain(entries, {})
    alerts = []
    for change in chain["root_changes"]:
        alerts.append({
            "kind": "key_root_changed",
            "id": change["id"],
            "previous_fingerprint": change["previous_fingerprint"],
            "fingerprint": change["fingerprint"],
            "signature_present": change.get("signature_present", False),
        })
    for rotation_id in chain["invalid_rotation_ids_current"]:
        alerts.append({"kind": "invalid_key_rotation", "id": rotation_id})
    return alerts


# 署名を検証する（2026-12-13 レビュアー役エージェントレビュー高1で位置基準に変更）。
# at_index（台帳内の記録位置）を渡した場合は、その記録が入った時点で
# 連鎖の先頭だった鍵でだけ検証する：ローテーション前の承認・解除・
# チェックポイントは当時の鍵で検証できるが、ローテーション後に旧鍵で
# 新しく署名して追記した記録は、signed_at を過去に偽っても invalid。
# current_only=True は新規記録用で、現在の keyring（＝連鎖の先頭）の
# 鍵でだけ検証する。どちらも無い呼び出しは従来どおり連鎖上の全鍵で
# 検証する（新規記録・既存記録の判定には使わないこと）
def _verify_with_chain(entries, keyring: dict, payload: bytes, signature: str, purpose: str, *, at_index: int = None, current_only: bool = False) -> str:
    # 検証に使う公開鍵の一覧
    public_keys = []
    if current_only:
        if keyring.get("public_key"):
            public_keys = [keyring["public_key"]]
    elif at_index is not None and entries is not None:
        # 連鎖と、その記録の時点で先頭だった指紋
        chain = _key_chain(entries, keyring)
        head = _head_fingerprint_before(chain, at_index)
        if head is None:
            # 最初の enforcement より前の記録は、その最初の根の鍵で
            # だけ検証する（鍵固定が先・enforcement 記録が後の導入
            # 手順を壊さないため。根が一度でも決まった後の記録は
            # 上の位置基準どおりで、旧鍵の持ち込みは通らない）
            head = (
                chain["head_history"][0][1] if chain["head_history"]
                else keyring.get("fingerprint")
            )
        if head is None:
            return "invalid"
        # 先頭指紋の公開鍵（連鎖から分かる範囲。現在の keyring と
        # 同じ指紋なら keyring の公開鍵を使う）
        public_key = chain["keys"].get(head)
        if public_key is None and keyring.get("fingerprint") == head:
            public_key = keyring.get("public_key")
        if public_key is None:
            # 当時の公開鍵が分からない（escape hatch 前の根など）
            return "unverifiable"
        public_keys = [public_key]
    else:
        if entries is not None:
            public_keys = list(_key_chain(entries, keyring)["keys"].values())
        if keyring.get("public_key") and keyring["public_key"] not in public_keys:
            public_keys.append(keyring["public_key"])
    if not public_keys:
        return "invalid"
    # 各鍵での検証結果
    statuses = [
        signing.verify_signature_status(pk, payload, signature, purpose)
        for pk in public_keys
    ]
    if "valid" in statuses:
        return "valid"
    if "unverifiable" in statuses:
        return "unverifiable"
    return "invalid"


# 署名強制の一方向ラッチを確認する（ダウングレード防止）
# enforcement 記録が台帳にあるのに keyring が未設定（定数を空に戻した等）
# なら、署名なしの素通りを許さず ValueError で止める。記録の署名検証は
# configured のときしかできないが、記録の存在自体がラッチとして働く設計：
# 偽の enforcement 記録（直接追記）は「止める」方向にしか働かず、
# 署名なしで進める方向には働かない（fail-closed）。
# configured でも、連鎖（enforcement→key_rotation）の先頭指紋と現在の
# keyring の fingerprint が違えば鍵差し替えとして止める
# （2026-12-13 鍵ローテーション実装。旧鍵署名のあるローテーションか、
# 旧鍵紛失時の escape hatch＝新しい enforcement でだけ先頭が進む。
# 現在の根以降に規則に合わないローテーション記録があっても止める：
# 偽記録は「止める」方向にしか働かない fail-closed）
def _check_signing_enforcement(entries: list, keyring: dict) -> None:
    # 強制有効化の記録
    enforcements = _enforcement_entries(entries)
    if not enforcements:
        return
    if not keyring["configured"]:
        raise ValueError(
            "signing enforcement is recorded in the ledger but the keyring is "
            "not configured (possible downgrade); refusing to proceed unsigned"
        )
    if not keyring["consistent"]:
        raise ValueError(
            "keyring mismatch: pinned public key differs across code/config/README"
        )
    # 鍵ローテーション連鎖
    chain = _key_chain(entries, keyring)
    if chain["invalid_rotation_ids_current"]:
        raise ValueError(
            "invalid key rotation record(s) in the ledger: "
            + ", ".join(str(i) for i in chain["invalid_rotation_ids_current"])
            + "; refusing to proceed"
        )
    if chain["head_fingerprint"] != keyring["fingerprint"]:
        raise ValueError(
            "signing enforcement fingerprint does not match the current keyring "
            "(possible key substitution); refusing to proceed"
        )


# 採否記録の署名の暗号学的な状態（期限・重複・提案ハッシュの現在値との
# 照合は含まない）。nonce／expires_at／signed_at が欠ける・読めない・
# 期限が署名時刻以前の旧形式・不正形式は "invalid"。
# 検証道具の時間切れ等で確かめられなかった場合は "unverifiable" と分け、
# 監査で「署名が合わない」と混ぜない（2026-12-12 レビュアー役エージェント補足）
def _approval_crypto_status(decision_entry: dict, keyring: dict, entries: list = None, at_index: int = None) -> str:
    # nonce（1回限りの乱数。短いものは手書き・推測として弾く）
    nonce = decision_entry.get("nonce")
    if not isinstance(nonce, str) or len(nonce) < signing.NONCE_MIN_LENGTH:
        return "invalid"
    # 署名時刻と有効期限
    signed_dt = _parse_time_or_none(decision_entry.get("signed_at"))
    expires_dt = _parse_time_or_none(decision_entry.get("expires_at"))
    if signed_dt is None or expires_dt is None or expires_dt <= signed_dt:
        return "invalid"
    # 有効期間の上限（長すぎる承認署名は、署名が本物でも数えない。
    # nonce も消費しないので、正規の再承認は塞がれない）
    if expires_dt - signed_dt > APPROVAL_SIGNATURE_MAX_VALIDITY:
        return "invalid"
    # 署名対象（記録側の値そのもので再現する）
    payload = signing.canonical_payload(signing.approval_payload(
        decision_entry.get("ref", ""),
        decision_entry.get("proposal_hash", ""),
        decision_entry.get("decision", ""),
        str(decision_entry.get("signed_at", "")),
        nonce,
        str(decision_entry.get("expires_at", "")),
    ))
    # 記録位置が渡されなければ id から引く（位置基準の検証のため）。
    # ただし id は直接追記なら自由に書けるため、既存記録の判定では
    # 呼び出し側が必ず at_index を渡すこと（渡さないと、同じ id の
    # 古い記録の位置で検証され、ローテーション後に旧鍵で署名した
    # 承認が当時の鍵で valid になる。2026-12-13 レビュアー役エージェントコード照合 高）。
    # 渡し忘れても危険側に倒れないよう、id が重複している場合は
    # 位置を特定できないものとして invalid にする（同日レビュアー役エージェント小・任意）。
    # 台帳に無い記録（新規）は現在の鍵でだけ検証する
    if at_index is None and entries is not None:
        # 同じ id を持つ記録の位置の一覧
        matching_indices = [
            i for i, e in enumerate(entries) if e.get("id") == decision_entry.get("id")
        ]
        if len(matching_indices) > 1:
            return "invalid"
        at_index = matching_indices[0] if matching_indices else None
    return _verify_with_chain(
        entries, keyring, payload, decision_entry.get("signature", ""), "approval",
        at_index=at_index, current_only=at_index is None,
    )


# 採否記録の署名が暗号学的に正しいか（unverifiable は False＝
# 確かめられていない承認で nonce を消費させない・承認に数えない）
def _approval_crypto_valid(decision_entry: dict, keyring: dict, entries: list = None, at_index: int = None) -> bool:
    return _approval_crypto_status(decision_entry, keyring, entries, at_index) == "valid"


# 署名つき decision が「承認として有効なすべての条件」を満たすか
# （nonce 消費の条件。署名の外の項目だけ不正にしたコピーで nonce を
# 消費して正規承認を塞ぐ妨害を防ぐため、暗号学的な正しさだけでは
# 消費させない。2026-12-12 レビュアー役エージェント再レビュー高1）
# 条件：人間の decided_by・人間承認チャネル・ref_scope="ledger"・
# 対象 w_proposal が台帳に存在し proposal_hash が現在値（旧形式含む）と一致
def _signed_decision_fully_valid(entry: dict, entries: list, keyring: dict, at_index: int = None) -> bool:
    if not str(entry.get("decided_by", "")).startswith("human"):
        return False
    if entry.get("approval_channel") not in ledger.HUMAN_APPROVAL_CHANNELS:
        return False
    if entry.get("ref_scope") != "ledger":
        return False
    if entry.get("decision") not in ("adopted", "rejected", "deferred"):
        return False
    # 対象の提案（署名対象の proposal_hash の照合先）
    proposal = next(
        (p for p in entries if p.get("id") == entry.get("ref") and p.get("kind") == "w_proposal"),
        None,
    )
    if proposal is None:
        return False
    if entry.get("proposal_hash") not in (
        _proposal_hash(proposal), _legacy_proposal_hash(proposal)
    ):
        return False
    return _approval_crypto_valid(entry, keyring, entries, at_index)


# 同じ nonce／同じ署名を再利用した decision の位置（台帳内の index）の集合
# 承認として有効なすべての条件を満たす decision だけが nonce／署名を
# 消費し、2件目以降を重複として無効にする。コピーした承認は再承認に
# ならない。署名だけ本物で署名外の項目が不正なコピーは消費しない
# （偽物・妨害コピーで本物の承認を塞がない）。
# 採否・ref を問わず全 decision が対象（rejected の nonce を adopted で
# 使い回す形も塞ぐ）。期限切れでも消費はする（期限切れ署名の nonce を
# 新しい期限で使い直す形を塞ぐため、期限判定とは独立に数える）
def _duplicate_decision_indices(entries: list, keyring: dict) -> set:
    # 重複と判定した位置の集合
    duplicates = set()
    if not keyring["configured"] or not keyring["consistent"]:
        return duplicates
    # 既に見た nonce と署名の集合
    seen_nonces = set()
    seen_signatures = set()
    for index, e in enumerate(entries):
        if e.get("kind") != "decision" or not e.get("signature"):
            continue
        if not _signed_decision_fully_valid(e, entries, keyring, index):
            # 条件を満たさない decision は nonce を消費しない
            continue
        if e.get("nonce") in seen_nonces or e.get("signature") in seen_signatures:
            duplicates.add(index)
            continue
        seen_nonces.add(e.get("nonce"))
        seen_signatures.add(e.get("signature"))
    return duplicates


# 採否記録の署名状態を判定する
# 戻り値："valid"（署名検証OK）／"invalid"（署名はあるが検証NG・内容不一致・
# nonce／expires_at 欠落・重複）／"expired"（期限切れ。署名自体が
# invalid の場合は invalid を優先し、未確認の expires_at で期限切れと
# 署名不一致を混ぜない。2026-12-12 レビュアー役エージェント小指摘）／
# "unverifiable"（検証道具の時間切れ等で確かめられなかった。
# 承認には数えない）／
# "unsigned"（署名なし＝旧形式）／"not-configured"（鍵未設定で検証自体が無い）
# at は期限判定の基準時刻（既定は現在時刻。監査では w_update の記録時刻を
# 渡し、更新時点で期限内だった承認を監査時点の経過で無効にしない）。
# check_expiry=False は「最新の採否」の選定用（期限切れの rejected で
# 古い adopted が復活しないよう、選定は期限と独立に行い、採用する承認の
# 期限は呼び出し側で別に確認する）
def _approval_signature_status(decision_entry: dict, proposal: dict, keyring: dict, *, at=None, check_expiry: bool = True, duplicate: bool = False, entries: list = None, at_index: int = None) -> str:
    if not keyring["configured"]:
        return "not-configured"
    # 記録された署名
    signature = decision_entry.get("signature")
    if not signature:
        return "unsigned"
    if not keyring["consistent"] or duplicate:
        return "invalid"
    # 署名対象は提案id・提案ハッシュ・採否・署名時刻・nonce・有効期限。
    # 記録側の提案ハッシュが現在の提案ハッシュに合わない署名は無効
    # （流用・差し替え防止）
    if decision_entry.get("proposal_hash") not in (
        _proposal_hash(proposal), _legacy_proposal_hash(proposal)
    ):
        return "invalid"
    # 署名つき承認は台帳内の提案へのものだけを有効とする
    # （ref_scope の打ち間違い・外部参照への流用を承認に数えない）
    if decision_entry.get("ref_scope") != "ledger":
        return "invalid"
    # 暗号学的な状態（valid／invalid／unverifiable）
    crypto_status = _approval_crypto_status(decision_entry, keyring, entries, at_index)
    if check_expiry:
        # 有効期限と基準時刻。期限切れは検証不能でも承認に数えないが、
        # 監査で原因を追えるよう invalid とは分けて "expired" とする。
        # 署名自体が invalid なら、未確認の expires_at よりそちらを優先する
        expires_dt = _parse_time_or_none(decision_entry.get("expires_at"))
        reference = at if at is not None else datetime.now(timezone.utc)
        if expires_dt is None:
            return "invalid"
        if reference > expires_dt and crypto_status != "invalid":
            return "expired"
    return crypto_status


# 人間採否の「最新」を決める。署名設定後は台帳への追記順ではなく
# 署名に含まれる signed_at の新しいほうを正とする（adopted／rejected の
# 署名を手にしたエージェントが追記順を逆にして天音の意図を反転する
# 経路を閉じる。2026-12-12 レビュアー役エージェント再レビュー高1）。
# 同じ signed_at で採否が食い違う場合は意図を特定できないため
# (None, None) を返し、再承認を要求する（安全側）。
# 未設定（旧形式）は従来どおり台帳内の位置で決める
def _latest_human_decision(human_decisions: list, keyring: dict):
    if not human_decisions:
        return None, None
    if not keyring["configured"]:
        return human_decisions[-1]
    # signed_at が読めるものだけが候補（読めないものは署名検証でも落ちる）
    dated = [
        (_parse_time_or_none(e.get("signed_at")), i, e)
        for i, e in human_decisions
    ]
    dated = [d for d in dated if d[0] is not None]
    if not dated:
        return None, None
    # 最新の signed_at
    latest_dt = max(d[0] for d in dated)
    # 最新時刻の採否（複数あれば食い違いを検査する）
    latest = [(i, e) for dt, i, e in dated if dt == latest_dt]
    if len({e.get("decision") for _, e in latest}) > 1:
        return None, None
    return latest[-1]


# 統合意志 W の更新提案を台帳に1件追記する（kind は "w_proposal" 固定、設計書 v5 層3）
# W の更新は「提案」として出し、人間の承認で確定する。direction は採択されたぶれの方向、
# eta は更新の大きさ（小さく固定し、1回の投票で大きく動かさない＝意志の慣性）
def append_w_proposal(path, title: str, body: str, /, *, direction: str, eta: float, **extra) -> dict:
    # 方向は空でない文字列、eta は正の数であること
    if not direction or not isinstance(direction, str):
        raise ValueError("direction must be a non-empty string")
    if not isinstance(eta, (int, float)) or isinstance(eta, bool) or eta != eta or eta <= 0 or eta > ETA_MAX:
        raise ValueError(f"eta must be a positive number up to {ETA_MAX}")
    ledger.reject_extra_collisions(extra, {"direction", "eta"})

    return ledger._append_entry_unchecked(
        path,
        "w_proposal",
        title,
        body,
        direction=direction,
        eta=float(eta),
        **extra,
    )


# 統合意志 W の更新を台帳に1件追記する（kind は "w_update" 固定）
# 承認の強制（設計書 v5 層3）：対応する提案（ref）について、人間の承認経路
# （approval_channel が ledger.HUMAN_APPROVAL_CHANNELS）を通った最新の採否記録が
# decision="adopted" でなければ書き込めない。承認1件につき更新は1件までで、
# 更新には使った承認の id（approval_id）と提案内容のハッシュを残し、
# 中身（title/body/direction/eta）は提案から複写する。承認には期限がある。
# extra は note のみ許可する（任意フィールドで中身を足せないようにする）。
# 同じ提案への再承認は「もう一歩進める」意味で、承認1件ごとに更新1件まで
# （再承認のたびに同じ direction がもう一度適用される。2026-12-12 明記）
# 層4の抑制中も書き込めない。
# 汎用の ledger.append_entry では w_update を書けない（保護対象 kind）
def append_w_update(path, ref: str, title: str, body: str, /, **extra) -> dict:
    # 判定（抑制・承認の読み取り）から書き込みまでを台帳ロックの中で行う
    with ledger.locked(path):
        return _append_w_update_locked(path, ref, title, body, **extra)


# append_w_update の本体（台帳ロック取得済みで呼ぶ）
def _append_w_update_locked(path, ref: str, title: str, body: str, /, **extra) -> dict:
    # 対象の提案の参照は空でない文字列であること
    if not ref or not isinstance(ref, str):
        raise ValueError("ref must be a non-empty string")
    # extra は note のみ（delta 等の任意フィールドで承認外の中身を足せない）
    if set(extra) - {"note"}:
        raise ValueError(
            f"extra field(s) not allowed in w_update: {', '.join(sorted(set(extra) - {'note'}))}"
        )
    # 台帳の全記録
    entries = ledger.list_entries(path)
    # 層4の抑制中は統合意志の更新を行わない
    _reject_if_suppressed(entries)
    # 対象の提案（承認された中身の正本）
    proposal = next(
        (e for e in entries if e.get("id") == ref and e.get("kind") == "w_proposal"),
        None,
    )
    if proposal is None:
        raise ValueError(f"w_proposal not found: {ref}")
    # 確認フェーズの答え用に作られた提案（direction が deviation: で始まる）
    # のうち、軸の微調整である partial 以外（temporary／new_axis／hold 等）
    # への承認では W を動かせない。「軸据え置き」と答えた承認を流用して
    # eta 分だけ軸を動かす二重使用を塞ぐ（v6.18 再レビュー高1）
    proposal_direction = str(proposal.get("direction", ""))
    if proposal_direction.startswith("deviation:") and not proposal_direction.endswith(":partial"):
        raise ValueError(
            "a deviation approval other than partial cannot be used for a W update")
    # eta は提案から複写するが、旧形式・直接追記の提案でも上限を超えないよう再確認する
    proposal_eta = proposal.get("eta")
    if (
        not isinstance(proposal_eta, (int, float))
        or isinstance(proposal_eta, bool)
        or proposal_eta != proposal_eta
        or proposal_eta <= 0
        or proposal_eta > ETA_MAX
    ):
        raise ValueError(f"proposal eta must be a positive number up to {ETA_MAX}")
    # 人間の承認経路を通った採否記録のうち、最新のもの（台帳内の位置つき）
    human_decisions = [
        (i, e) for i, e in enumerate(entries)
        if e.get("kind") == "decision"
        and e.get("ref") == ref
        and str(e.get("decided_by", "")).startswith("human")
        and e.get("approval_channel") in ledger.HUMAN_APPROVAL_CHANNELS
    ]
    # 署名強制のラッチ確認（enforcement 記録があるのに未設定＝
    # ダウングレードなら、未署名承認で素通りせずここで止める）
    keyring = _keyring_for(path)
    _check_signing_enforcement(entries, keyring)
    # 署名が設定済みなら、署名検証を通った採否だけを人間の意思として数える
    # （未署名の旧形式承認は移行として数えず、署名つき再承認を要求する。
    #   偽の rejected で正規の承認を塞ぐ経路もこれで閉じる。
    #   同じ nonce／署名のコピーは2件目以降を重複として除くので、
    #   承認のコピーだけでは再承認にならない。
    #   選定では期限を見ない：期限切れの rejected で古い adopted を
    #   復活させないため。採用する承認の期限は下で別に確認する）
    if keyring["configured"]:
        if not keyring["consistent"]:
            raise ValueError(
                "keyring mismatch: pinned public key differs across code/config/README"
            )
        # 重複（nonce／署名の再利用）の位置
        duplicate_indices = _duplicate_decision_indices(entries, keyring)
        human_decisions = [
            (i, e) for i, e in human_decisions
            if _approval_signature_status(
                e, proposal, keyring, check_expiry=False, duplicate=i in duplicate_indices,
                entries=entries, at_index=i,
            ) == "valid"
        ]
    # 最新の人間採否が adopted でなければ承認として数えない（取り消しを効かせる。
    # 署名設定後は signed_at 順で最新を決める）
    approval_index, approval = _latest_human_decision(human_decisions, keyring)
    if approval is None or approval.get("decision") != "adopted":
        raise ValueError("W update requires a recorded human approval (decision=adopted)")
    # 署名つき承認の有効期限（expires_at を過ぎた承認は無効。再承認を要求する）
    if keyring["configured"]:
        # 承認署名の有効期限
        expires_dt = _parse_time_or_none(approval.get("expires_at"))
        if expires_dt is None or datetime.now(timezone.utc) > expires_dt:
            raise ValueError(
                "human approval signature is expired (expires_at); re-approval required"
            )
    # 承認の期限：時刻が読めない・期限切れ・許容を超える未来の承認は
    # 数えない（安全側）。signed_at が現在より未来でも
    # SIGNED_AT_FUTURE_TOLERANCE（5分）以内なら時計ずれとして許容する。
    # 署名設定後はエージェントが書ける ts ではなく署名対象の signed_at を
    # 基準にする（ts の書き換えで期限を緩められないようにする）
    try:
        approval_ts = datetime.fromisoformat(str(
            approval.get("signed_at", "") if keyring["configured"]
            else approval.get("ts", "")
        ))
    except ValueError:
        raise ValueError("human approval has no readable timestamp")
    if approval_ts.tzinfo is None:
        approval_ts = approval_ts.replace(tzinfo=timezone.utc)
    # 現在時刻（UTC）
    now = datetime.now(timezone.utc)
    if (
        approval_ts > now + SIGNED_AT_FUTURE_TOLERANCE
        or now - approval_ts > timedelta(days=APPROVAL_MAX_AGE_DAYS)
    ):
        raise ValueError(
            f"human approval is expired (valid {APPROVAL_MAX_AGE_DAYS} days); re-approval required"
        )
    # 同じ承認で既に更新済みなら二重に書けない。
    # approval_id の無い旧形式の w_update は、それより前に出た承認だけを
    # 消費したものとして数える（後から出た新しい承認まで永久に塞がない）
    # 承認を消費したのは中身まで正しい更新だけ（正しい approval_id で
    # direction／eta／proposal_hash だけ違う直接追記が先にあっても、
    # 正規の更新を「使用済み」で塞がない。監査側と同じ条件）
    def _consumes_approval(e) -> bool:
        eta = e.get("eta")
        return (
            e.get("proposal_hash") in (
                _proposal_hash(proposal), _legacy_proposal_hash(proposal)
            )
            and e.get("direction") == proposal.get("direction")
            and isinstance(eta, (int, float)) and not isinstance(eta, bool)
            and eta == eta and 0 < eta <= ETA_MAX
        )

    used = any(
        e.get("kind") == "w_update"
        and e.get("ref") == ref
        and _consumes_approval(e)
        and (
            e.get("approval_id") == approval.get("id")
            or ("approval_id" not in e and approval_index < i)
        )
        for i, e in enumerate(entries)
    )
    if used:
        raise ValueError("this human approval has already been used for a W update")
    # 種類をまたいだ1回使用：同じ承認が既に確認フェーズの答え
    # （deviation_resolution）に使われていたら、W 更新には使えない。
    # partial は w_update → deviation_resolution の順で同じ承認を対として
    # 使う形なので、答えの記録が先にある時点で承認は消費済みとする
    # （v6.18 再レビュー高1）
    if any(
        e.get("kind") == "deviation_resolution"
        and e.get("decision_id") == approval.get("id")
        for e in entries
    ):
        raise ValueError(
            "this human approval has already been used for a deviation resolution")

    # 更新の中身は承認された提案から複写する（呼び出し側の title/body では
    # 承認と違う変更を書けないようにする。引数は互換のため残すが中身には使わない）。
    # あわせて提案内容のハッシュを残し、監査で照合できる形にする
    proposal_hash = _proposal_hash(proposal)
    return ledger._append_entry_unchecked(
        path,
        "w_update",
        proposal.get("title", ""),
        proposal.get("body", ""),
        ref=ref,
        approval_id=approval.get("id"),
        proposal_hash=proposal_hash,
        direction=proposal.get("direction", ""),
        eta=proposal.get("eta"),
        **extra,
    )


# 基底核ゲートの判定を1件実行して台帳に記録する（kind は "gate_result" 固定、設計書 v5 層3）
# 提案（ref）への票をルールCで集約し、思想ゲートの行き先（採択候補／少数派保管／不採用／人間へ）を決める。
# 不採用でも有意だったものは、層2の知識として archived-minority で保管する（記録は削除しない）。
# フェーズ1では人間の決定が正であり、ここでの「採択候補」は実行の確定ではない。
# 実行前の人間との事前確認は、採否記録（kind="decision"）として別に残す
# 戻り値：{"gate_result": 記録したゲート判定, "tally": 集約結果, "classification": 行き先,
#          "minority_entry": 保管した少数派の知識記録（無ければ None）}
def run_gate(path, ref: str, title: str, body: str, /, *, votes, counterevidence: bool, significant: bool, origin: str, lineage: str, depth: str = "statement") -> dict:
    # 抑制判定から記録までを台帳ロックの中で行う
    with ledger.locked(path):
        return _run_gate_locked(
            path, ref, title, body, votes=votes, counterevidence=counterevidence,
            significant=significant, origin=origin, lineage=lineage, depth=depth,
        )


# run_gate の本体（台帳ロック取得済みで呼ぶ）
def _run_gate_locked(path, ref: str, title: str, body: str, /, *, votes, counterevidence: bool, significant: bool, origin: str, lineage: str, depth: str = "statement") -> dict:
    # 対象の提案の参照は空でない文字列であること
    if not ref or not isinstance(ref, str):
        raise ValueError("ref must be a non-empty string")
    if not isinstance(counterevidence, bool) or not isinstance(significant, bool):
        raise ValueError("counterevidence and significant must be bool")
    # 台帳の全記録
    entries = ledger.list_entries(path)
    # 層4の抑制中はゲート判定（統合意志の計算）を行わない
    _reject_if_suppressed(entries)
    # 少数派保管（append_knowledge）の検査を先に行い、gate_result だけ
    # 残る半端な記録を作らない
    if depth not in ledger.KNOWLEDGE_DEPTHS:
        raise ValueError(f"invalid knowledge depth: {depth!r}")
    if not isinstance(origin, str) or not origin.strip():
        raise ValueError("origin must be a non-empty string")
    if not isinstance(lineage, str) or not lineage.strip():
        raise ValueError("lineage must be a non-empty string")
    # 対象の提案が台帳に存在すること（提案の kind に限る。emotion や
    # gate_result の id を提案として扱わない）
    if not any(
        e.get("id") == ref and e.get("kind") in ("knowledge", "w_proposal")
        for e in entries
    ):
        raise ValueError(f"proposal not found: {ref}")
    # 1提案1判定：同じ ref にゲートを何度も回して判定を積み上げない。
    # 再判定が要る場合は新しい提案として出し直す（2026-12-12 決定）
    if any(e.get("kind") == "gate_result" and e.get("ref") == ref for e in entries):
        raise ValueError(f"gate already run for proposal: {ref}")

    # 票の集約と行き先の判定（票の検査も書き込み前にここで済む）
    tally = tally_votes(votes)
    classification = classify_outcome(tally, significant)

    # ゲート判定の記録（票・一致度・反証の有無・有意性を残し、後から検証できる形にする）
    gate_result = ledger._append_entry_unchecked(
        path,
        "gate_result",
        title,
        body,
        ref=ref,
        votes=[{"lineage": v["lineage"].strip().casefold(), "vote": v["vote"]} for v in votes],
        agreement=tally["agreement"],
        agreement_basis="rule-c",
        outcome=tally["outcome"],
        classification=classification,
        counterevidence=counterevidence,
        significant=significant,
    )

    # 不採用でも有意だったものは少数派として保管する
    minority_entry = None
    if classification == "archived-minority":
        minority_entry = ledger.append_knowledge(
            path,
            title,
            body,
            state="archived-minority",
            depth=depth,
            depends_on=[ref],
            origin=origin,
            lineage=lineage,
        )

    return {
        "gate_result": gate_result,
        "tally": tally,
        "classification": classification,
        "minority_entry": minority_entry,
    }


# 台帳から archived-minority の知識記録を古い順に返す（環境変化時の再検定の材料）
# 同じタイトルの新しい知識記録で状態が変わっているものは、最新が archived-minority のものだけを返す
def list_archived_minority(entries: list) -> list:
    # 提案 id（depends_on の先頭。無ければタイトル）ごとの最新の知識記録
    latest: dict = {}
    for e in entries:
        if e.get("kind") == "knowledge":
            # 対象提案の参照（無ければタイトルで代用する旧形式）
            key = (e.get("depends_on") or [e.get("title", "")])[0]
            latest[key] = e
    return [e for e in latest.values() if e.get("state") == "archived-minority"]


# 少数派アーカイブの再検定を記録する（設計書 v5 層2：環境変化時に再検定する。記録は削除しない）
# 対象タイトルの最新の知識記録が archived-minority であることを確認し、
# 新しい状態の知識記録を追記する（旧記録は残る）。new_state は知識の状態5値のいずれか
def reexamine_minority(path, title: str, body: str, /, *, new_state: str, origin: str, lineage: str, depends_on, depth: str = "statement", verifier_ref: str = "") -> dict:
    # 現在の保管一覧に対象があること
    archived = list_archived_minority(ledger.list_entries(path))
    # 対象は depends_on の提案 id で特定する（同名タイトルの取り違え防止）
    target_ref = (list(depends_on) or [None])[0]
    if target_ref is not None:
        found = any((e.get("depends_on") or [None])[0] == target_ref for e in archived)
    else:
        found = title in [e.get("title") for e in archived]
    if not found:
        raise ValueError(f"not an archived-minority item: {title}")

    return ledger.append_knowledge(
        path,
        title,
        body,
        state=new_state,
        depth=depth,
        verifier_ref=verifier_ref,
        depends_on=depends_on,
        origin=origin,
        lineage=lineage,
    )


# 感情入力の記録を台帳に1件追記する（kind は "emotion" 固定、設計書 v5 層4。
# 汎用の ledger.append_entry では書けない保護対象。抑制の解除は人間経路のみ）
# E は -100〜+100 の申告値。生存域は |E| ≤ 80。感情は結論の真偽には使わず、
# 生存域の監視・ゲート感度の変調・低側境界で人につなぐことだけに使う
def append_emotion(path, title: str, body: str, /, *, value: float, source: str = "self-report", channel: str = "", **extra) -> dict:
    # 抑制状態の読み取りから書き込みまでを台帳ロックの中で行う
    with ledger.locked(path):
        return _append_emotion_locked(path, title, body, value=value, source=source, channel=channel, **extra)


# append_emotion の本体（台帳ロック取得済みで呼ぶ）
def _append_emotion_locked(path, title: str, body: str, /, *, value: float, source: str = "self-report", channel: str = "", **extra) -> dict:
    # 感情値は -100〜+100 の数であること（NaN・bool・文字列は弾く）
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value != value or not (-100 <= value <= 100):
        raise ValueError("emotion value must be a number in [-100, 100]")
    # 出自は空でない文字列であること
    if not source or not isinstance(source, str):
        raise ValueError("source must be a non-empty string")
    ledger.reject_extra_collisions(extra, {"value", "source", "channel"})
    # 非対称な解除：抑制中から解除（|E|≤70）する記録は、人間の承認経路
    # （承認待ち画面の操作）からだけ書ける。エージェントが感情記録を1件
    # 足して自分で抑制を外す経路を、通常の API では塞ぐ
    entries = ledger.list_entries(path)
    # 現在の層4状態（抑制中なら抑制の元 entry の id つき）
    current = _current_emotion_state(entries)
    if current["state"] == "suppressed" and abs(value) <= 70:
        if channel not in ledger.HUMAN_APPROVAL_CHANNELS:
            raise ValueError(
                "releasing layer4 suppression requires a human channel (waiting-ui)"
            )
        # 署名強制のラッチ確認（enforcement 記録があるのに未設定なら
        # 署名なし解除で素通りせず止める）
        keyring = _keyring_for(path)
        _check_signing_enforcement(entries, keyring)
        # 署名が設定済みなら、解除には天音の署名も要る。署名は現在の抑制
        # （suppression_id＝抑制状態の元になった直近の emotion entry）と
        # 有効期限に結びついており、別の抑制への流用・期限切れは拒否する
        if keyring["configured"]:
            if not keyring["consistent"]:
                raise ValueError(
                    "keyring mismatch: pinned public key differs across code/config/README"
                )
            if not current.get("suppression_id") or extra.get("suppression_id") != current["suppression_id"]:
                raise ValueError(
                    "releasing layer4 suppression requires a signature for the "
                    "current suppression (suppression_id mismatch)"
                )
            # 解除署名の署名時刻と有効期限
            signed_dt = _parse_time_or_none(extra.get("signed_at"))
            expires_dt = _parse_time_or_none(extra.get("expires_at"))
            if signed_dt is None or expires_dt is None or expires_dt <= signed_dt:
                raise ValueError(
                    "releasing layer4 suppression requires signed_at and expires_at"
                )
            # 現在時刻（UTC。未来の signed_at と期限切れの判定に使う）
            now = datetime.now(timezone.utc)
            # 未来の signed_at は時計ずれ許容（5分）を超えたら拒否する
            # （未来日付の解除署名を温存して後で使う経路を閉じる）
            if signed_dt > now + SIGNED_AT_FUTURE_TOLERANCE:
                raise ValueError(
                    "suppression release signature signed_at is in the future"
                )
            # 有効期間の上限（CLI 既定1時間に頼らず検証側で24時間に抑える）
            if expires_dt - signed_dt > RELEASE_SIGNATURE_MAX_VALIDITY:
                raise ValueError(
                    "suppression release signature validity is too long "
                    f"(max {signing.RELEASE_MAX_VALID_HOURS} hours)"
                )
            if now > expires_dt:
                raise ValueError(
                    "suppression release signature is expired (expires_at)"
                )
            # 署名対象（解除値・署名時刻・suppression_id・有効期限）
            payload = signing.canonical_payload(signing.release_payload(
                float(value),
                str(extra.get("signed_at", "")),
                str(extra.get("suppression_id", "")),
                str(extra.get("expires_at", "")),
            ))
            # 新規の解除は現在の鍵（連鎖の先頭）でだけ受け付ける。
            # ローテーション前の旧鍵署名を後から持ち込ませない
            if _verify_with_chain(
                entries, keyring, payload, extra.get("signature", ""), "release",
                current_only=True,
            ) != "valid":
                raise ValueError(
                    "releasing layer4 suppression requires a valid human signature"
                )

    return ledger._append_entry_unchecked(
        path,
        "emotion",
        title,
        body,
        value=float(value),
        source=source,
        channel=channel,
        **extra,
    )


# 感情値から層4の状態を判定する（ヒステリシス付き）
# 戻り値："normal"（通常）／"warning"（|E|>80：警告・感度上昇）／
#        "suppressed"（|E|>=85：統合意志の計算と実行を行わない）
# 抑制の解除は |E| ≤ 70 まで戻ったとき（previous が "suppressed" の間は 70 超で抑制を維持）
# あわせて低側警告（E < -80）かどうかと、ゲート感度 α を返す
def emotion_state(value: float, previous: str = "normal") -> dict:
    # 入力検査（NaN・範囲外・状態名の綴り誤りを黙って通さない）
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value != value or not (-100 <= value <= 100):
        raise ValueError("emotion value must be a number in [-100, 100]")
    if previous not in ("normal", "warning", "suppressed"):
        raise ValueError(f"invalid previous state: {previous!r}")
    # 感情値の絶対値
    magnitude = abs(value)
    if previous == "suppressed" and magnitude > 70:
        state = "suppressed"
    elif magnitude >= 85:
        state = "suppressed"
    elif magnitude > 80:
        state = "warning"
    else:
        state = "normal"
    # ゲート感度 α（|E| が大きいほど厳しくする。平常時 0.05、|E|>60 で 0.01、|E|>75 で 0.001）
    if magnitude > 75:
        alpha = 0.001
    elif magnitude > 60:
        alpha = 0.01
    else:
        alpha = 0.05
    return {
        "state": state,
        "alpha": alpha,
        # 低側の警告域（連絡先・相談先を表示する）
        "low_side_warning": value < -80,
    }


# 台帳の感情記録を古い順にたどり、ヒステリシス込みの現在の層4状態を返す
# 感情記録が無ければ通常状態とする。
# suppression_id は、現在の抑制状態の元になった直近の emotion entry の id：
# 抑制に入った記録だけでなく、抑制を維持している後続の記録でも更新する。
# 解除署名を「いまの抑制状態そのもの」に結びつけ、署名後に新しい高感情
# 記録が入ったら古い解除署名では外せない（再署名を要求する）ための設計。
# 抑制中でなければ suppression_id は None
def _current_emotion_state(entries: list) -> dict:
    # 直前の状態（ヒステリシス判定用）
    previous = "normal"
    # 現在の状態（記録が無ければ通常）
    current = emotion_state(0)
    # 現在の抑制の元 entry の id（抑制中でなければ None）
    suppression_id = None
    for e in entries:
        if e.get("kind") == "emotion":
            # 値が数でない感情記録は黙って読み飛ばさない（文字列 "90" 等で
            # 抑制が効かなくなる危険側の倒れ方を防ぎ、原因の記録を名指しする）
            value = e.get("value")
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise ValueError(
                    f"emotion entry {e.get('id')!r} has a non-numeric value: {value!r}"
                )
            current = emotion_state(float(value), previous=previous)
            previous = current["state"]
            if current["state"] != "suppressed":
                suppression_id = None
            elif abs(float(value)) >= 85:
                # suppression_id を更新するのは |E|>=85 の記録だけ。
                # 71〜84 の「抑制を維持するだけ」の記録では更新しない
                # （その範囲の記録で解除署名が無効にならないようにする。
                # 2026-12-12 レビュアー役エージェント再レビュー高2）
                suppression_id = e.get("id")
    current["suppression_id"] = suppression_id
    return current


# 層4の抑制中なら ValueError で拒否する（設計書 v5 層4：抑制中は計算と実行を行わない）
def _reject_if_suppressed(entries: list) -> None:
    if _current_emotion_state(entries)["state"] == "suppressed":
        raise ValueError("layer4 suppression is active; gate and W update are suspended")


# 層4が警告域・抑制中のどちらでも ValueError で拒否する（軸の確定用。
# 設計書は「感情が大きい最中に軸を動かす確定はしない」としており、
# establish／adjust の記録は平常域でだけ受け付ける。
# 2026-12-14 レビュアー役エージェントレビュー M17）
def _reject_if_warning_or_suppressed(entries: list) -> None:
    # 現在の層4状態
    state = _current_emotion_state(entries)["state"]
    if state != "normal":
        raise ValueError(
            f"layer4 is {state}; axis establish/adjust requires a normal state"
        )


# 台帳 head_hash の署名済みチェックポイントを1件追記する（kind は "checkpoint" 固定）
# チェーン全体を作り直す改ざんへの検出は、監査時点の head_hash に天音が署名し
# 台帳へ入れることで閉じる（2026-12-12、天音の承認）。
# fingerprint は必須で署名対象に含める（鍵差し替え検出）。署名が設定済みなら
# keyring の fingerprint との一致と署名検証を通らないものは書けない。
# 未設定の間は署名文字列と fingerprint の存在だけ要求し、監査で未検証として
# 別枠表示する。ただし enforcement 記録後は未設定では書けない（ラッチ）
def append_checkpoint(path, head_hash: str, signature: str, signed_at: str, fingerprint: str) -> dict:
    if not head_hash or not isinstance(head_hash, str) or len(head_hash) != 64:
        raise ValueError("head_hash must be a 64-char hex string")
    if not signature or not isinstance(signature, str):
        raise ValueError("checkpoint requires a signature")
    if not signed_at or not isinstance(signed_at, str):
        raise ValueError("checkpoint requires signed_at")
    if not fingerprint or not isinstance(fingerprint, str) or not fingerprint.startswith("SHA256:"):
        raise ValueError("checkpoint requires a fingerprint (SHA256:...)")
    with ledger.locked(path):
        # 台帳の全記録（ラッチ確認用）
        entries = ledger.list_entries(path)
        keyring = _keyring_for(path)
        _check_signing_enforcement(entries, keyring)
        if keyring["configured"]:
            if not keyring["consistent"]:
                raise ValueError(
                    "keyring mismatch: pinned public key differs across code/config/README"
                )
            if fingerprint != keyring["fingerprint"]:
                raise ValueError(
                    "checkpoint fingerprint does not match the keyring fingerprint"
                )
            # 署名対象（head_hash・署名時刻・fingerprint）
            payload = signing.canonical_payload(
                signing.checkpoint_payload(head_hash, signed_at, fingerprint)
            )
            if not signing.verify_signature(
                keyring["public_key"], payload, signature, "checkpoint"
            ):
                raise ValueError("checkpoint signature does not verify")
        return ledger._append_entry_unchecked(
            path,
            "checkpoint",
            "台帳チェックポイント",
            "監査時点の head_hash への人間署名",
            head_hash=head_hash,
            signature=signature,
            signed_at=signed_at,
            fingerprint=fingerprint,
        )


# 署名強制の有効化を台帳に1件追記する（kind は "signing_enforcement" 固定。
# 汎用の ledger.append_entry では書けない保護対象）
# 3か所（コード定数・keyring.json・README）に公開鍵を固定した後、天音の
# enforcement 署名を記録して一方向ラッチを掛ける。記録後は定数を空に
# 戻しても（ダウングレード）W更新・抑制解除・チェックポイントが止まる。
# 検証を通った場合のみ記録する：未設定・不一致の状態では記録できない
# （先に3か所を揃えること）。同じ nonce／署名の再記録は拒否する
def append_signing_enforcement(path, signature: str, signed_at: str, fingerprint: str, nonce: str) -> dict:
    if not signature or not isinstance(signature, str):
        raise ValueError("signing enforcement requires a signature")
    if _parse_time_or_none(signed_at) is None:
        raise ValueError("signing enforcement requires a readable signed_at")
    if not fingerprint or not isinstance(fingerprint, str) or not fingerprint.startswith("SHA256:"):
        raise ValueError("signing enforcement requires a fingerprint (SHA256:...)")
    if not isinstance(nonce, str) or len(nonce) < signing.NONCE_MIN_LENGTH:
        raise ValueError("signing enforcement requires a nonce")
    with ledger.locked(path):
        # 台帳の全記録（重複確認用）
        entries = ledger.list_entries(path)
        keyring = _keyring_for(path)
        if not keyring["configured"]:
            raise ValueError(
                "pin the public key (code/config/README) before recording "
                "signing enforcement"
            )
        if not keyring["consistent"]:
            raise ValueError(
                "keyring mismatch: pinned public key differs across code/config/README"
            )
        if fingerprint != keyring["fingerprint"]:
            raise ValueError(
                "signing enforcement fingerprint does not match the keyring fingerprint"
            )
        if any(
            e.get("nonce") == nonce or e.get("signature") == signature
            for e in _enforcement_entries(entries)
        ):
            raise ValueError("this signing enforcement has already been recorded")
        # 署名対象（fingerprint・署名時刻・nonce）
        payload = signing.canonical_payload(
            signing.enforcement_payload(fingerprint, signed_at, nonce)
        )
        if not signing.verify_signature(
            keyring["public_key"], payload, signature, "enforcement"
        ):
            raise ValueError("signing enforcement signature does not verify")
        return ledger._append_entry_unchecked(
            path,
            "signing_enforcement",
            "署名強制の有効化",
            "人間承認の署名強制を有効化する一方向ラッチ（ダウングレード防止）",
            fingerprint=fingerprint,
            signed_at=signed_at,
            nonce=nonce,
            signature=signature,
        )


# 鍵ローテーションを台帳に1件追記する（kind は "key_rotation" 固定。
# 汎用の ledger.append_entry では書けない保護対象）
# 手順（README にも明記）：新鍵を生成→旧鍵で sign-rotation 署名→
# 3か所（signing.py定数・keyring.json・README）を新鍵へ書き換え→
# この関数で記録→新鍵でチェックポイント署名。
# 記録できるのは、現在の keyring が新鍵で一致し、連鎖の先頭が旧指紋で、
# 旧鍵署名が検証でき、nonce／署名が未使用のときだけ。
# 旧鍵を失くした場合はこの経路は使えない（escape hatch は README 参照：
# 3か所書き換え＋新しい enforcement 記録。監査で検出される）
def append_key_rotation(path, *, old_public_key: str, new_public_key: str, old_fingerprint: str, new_fingerprint: str, signed_at: str, nonce: str, ledger_head_hash: str, signature: str) -> dict:
    if not signature or not isinstance(signature, str):
        raise ValueError("key rotation requires a signature")
    if _parse_time_or_none(signed_at) is None:
        raise ValueError("key rotation requires a readable signed_at")
    if not isinstance(nonce, str) or len(nonce) < signing.NONCE_MIN_LENGTH:
        raise ValueError("key rotation requires a nonce")
    try:
        # 旧鍵・新鍵の公開鍵（正規形）と指紋の一致確認
        old_public_key = signing.normalize_public_key(str(old_public_key))
        new_public_key = signing.normalize_public_key(str(new_public_key))
        fingerprints_ok = (
            signing.fingerprint_of(old_public_key) == old_fingerprint
            and signing.fingerprint_of(new_public_key) == new_fingerprint
            and old_fingerprint != new_fingerprint
        )
    except ValueError:
        fingerprints_ok = False
    if not fingerprints_ok:
        raise ValueError("key rotation public keys do not match their fingerprints")
    with ledger.locked(path):
        # 台帳の全記録（連鎖確認用）
        entries = ledger.list_entries(path)
        if not _enforcement_entries(entries):
            raise ValueError(
                "record signing enforcement before key rotation"
            )
        keyring = _keyring_for(path)
        if not keyring["configured"]:
            raise ValueError(
                "pin the new public key (code/config/README) before recording "
                "key rotation"
            )
        if not keyring["consistent"]:
            raise ValueError(
                "keyring mismatch: pinned public key differs across code/config/README"
            )
        if keyring["fingerprint"] != new_fingerprint:
            raise ValueError(
                "keyring does not match the new key; update code/config/README "
                "to the new key before recording key rotation"
            )
        # 鍵ローテーション連鎖（先頭が旧指紋であること）
        chain = _key_chain(entries, keyring)
        if chain["invalid_rotation_ids_current"]:
            raise ValueError(
                "invalid key rotation record(s) already in the ledger; "
                "refusing to proceed"
            )
        if chain["head_fingerprint"] != old_fingerprint:
            raise ValueError(
                "key rotation old fingerprint does not match the current "
                "chain head; refusing to proceed"
            )
        if any(
            e.get("nonce") == nonce or e.get("signature") == signature
            for e in _rotation_entries(entries)
        ):
            raise ValueError("this key rotation has already been recorded")
        # 署名時点の台帳 head_hash と現在の末尾が一致すること。
        # 署名後に台帳へ記録が足されていたら、署名し直しを要求する
        # （別の台帳・連鎖へ署名を貼り直す経路もこれで閉じる）
        if ledger_head_hash != ledger._prev_hash(Path(path)):
            raise ValueError(
                "key rotation ledger_head_hash does not match the current "
                "ledger head; re-sign with sign-rotation --ledger"
            )
        # 署名対象（旧指紋・新公開鍵・新指紋・署名時刻・nonce・台帳 head_hash）
        payload = signing.canonical_payload(signing.rotation_payload(
            old_fingerprint, new_public_key, new_fingerprint, signed_at, nonce,
            ledger_head_hash,
        ))
        if not signing.verify_signature(old_public_key, payload, signature, "rotation"):
            raise ValueError("key rotation signature does not verify")
        return ledger._append_entry_unchecked(
            path,
            "key_rotation",
            "鍵ローテーション",
            "人間承認の署名鍵を旧鍵から新鍵へ移行する記録（旧鍵署名つき）",
            old_public_key=old_public_key,
            new_public_key=new_public_key,
            old_fingerprint=old_fingerprint,
            new_fingerprint=new_fingerprint,
            signed_at=signed_at,
            nonce=nonce,
            ledger_head_hash=ledger_head_hash,
            signature=signature,
        )


# 軸の決定・微調整（sign-axis の出力JSON）を検証して axis_record として
# 台帳へ記録する（2026-12-13、天音決定：軸専用名前空間 etriel-axis）。
# 秘密鍵は受け取らない：署名済みJSONだけを検証する。
# 検証を通らないものは記録せず ValueError（理由つき）にする。
# kind は PROTECTED_KINDS の axis_record で、汎用の append_entry では書けない。
# 本番台帳への軸固定は天音の署名後にこの入口を通して行う
def record_axis(path, data: dict) -> dict:
    if not isinstance(data, dict):
        raise ValueError("signed axis must be a JSON object")
    # 軸の内容と操作種別
    axis = data.get("axis")
    action = data.get("action")
    if action not in ("establish", "adjust"):
        raise ValueError(f"invalid axis action: {action!r}")
    # 軸ハッシュの再計算（署名後に軸が差し替えられていないか）
    try:
        axis_hash = signing.axis_hash_of(axis)
    except (ValueError, TypeError) as e:
        raise ValueError(f"invalid axis content: {e}") from e
    if data.get("axis_hash") != axis_hash:
        raise ValueError("axis_hash does not match the axis content")
    # 微調整の結び先（直前の軸と、変更を決めた w_update）
    prev_axis_hash = data.get("prev_axis_hash", "")
    w_update_id = data.get("w_update_id", "")
    w_update_hash = data.get("w_update_hash", "")
    for field, value in (
        ("prev_axis_hash", prev_axis_hash),
        ("w_update_id", w_update_id),
        ("w_update_hash", w_update_hash),
    ):
        if not isinstance(value, str):
            raise ValueError(f"signed axis {field} must be a string")
    with ledger.locked(path):
        # 台帳の全記録
        entries = ledger.list_entries(path)
        # 層4：警告域・抑制中は軸の確定を受け付けない（M17）
        _reject_if_warning_or_suppressed(entries)
        # 操作の順序（M17・要修正1）：establish は軸記録が無いときだけ、
        # adjust は決定済みの軸があるときだけ。これが無いと「今の軸は
        # どれか」が決まらず、署名1回で軸を丸ごと差し替えられる
        axis_records = [e for e in entries if e.get("kind") == "axis_record"]
        # 現在有効な軸（最新の有効な記録）。直前の軸の数え方は監査の
        # current_axis とそろえる：直接追記された無効な axis_record を
        # 直前の軸として数えると、正しい adjust が通らなくなる
        # （2026-12-14 レビュアー役エージェント再確認の小）
        keyring = _keyring_for(path)
        audit = monthly_audit(entries, keyring=keyring)
        current_axis = audit["current_axis"]
        if action == "establish":
            if axis_records:
                raise ValueError(
                    "axis is already established; establish is only for the first axis"
                )
            if prev_axis_hash or w_update_id or w_update_hash:
                raise ValueError(
                    "establish must not carry prev_axis_hash, w_update_id or w_update_hash"
                )
        else:
            if current_axis is None:
                raise ValueError("adjust requires an established axis first")
            # 直前の軸は現在有効な軸と一致すること（どの軸を直したかの固定）
            if prev_axis_hash != current_axis.get("axis_hash"):
                raise ValueError(
                    "prev_axis_hash does not match the current axis; re-sign with sign-axis"
                )
            # 微調整の経路は1本に結ぶ（M16）：変更は w_proposal → 署名承認 →
            # w_update で決め、record_axis(adjust) はその結果の軸全体を
            # 署名して固定する。対象 w_update が台帳にあり、ハッシュが
            # 中身と一致し、まだ別の adjust に使われていないこと
            w_update = next(
                (e for e in entries
                 if e.get("kind") == "w_update" and e.get("id") == w_update_id),
                None,
            )
            if w_update is None:
                raise ValueError(f"adjust requires an existing w_update: {w_update_id!r}")
            if w_update_hash != signing.w_update_hash_of(w_update):
                raise ValueError("w_update_hash does not match the w_update content")
            # 使用済みとして数えるのは有効な adjust だけ（無効な直接追記で
            # w_update を塞げないようにする。監査の数え方とそろえる）
            if any(
                a.get("w_update_id") == w_update_id and a.get("signature") == "valid"
                for a in audit["axis_records"]
            ):
                raise ValueError("this w_update has already been fixed by an adjust")
        _check_signing_enforcement(entries, keyring)
        if not keyring["configured"]:
            raise ValueError("signing key is not configured; cannot verify axis signature")
        if not keyring["consistent"]:
            raise ValueError(
                "keyring mismatch: pinned public key differs across code/config/README"
            )
        # 署名時刻（未来の signed_at は受け付けない）
        signed_dt = _parse_time_or_none(data.get("signed_at"))
        if signed_dt is None:
            raise ValueError("signed axis requires a readable signed_at")
        if signed_dt > datetime.now(timezone.utc) + SIGNED_AT_FUTURE_TOLERANCE:
            raise ValueError("axis signature signed_at is in the future")
        # nonce／署名の再利用防止
        nonce = data.get("nonce")
        signature = data.get("signature")
        if not isinstance(nonce, str) or len(nonce) < signing.NONCE_MIN_LENGTH:
            raise ValueError("signed axis requires a nonce")
        if not signature or not isinstance(signature, str):
            raise ValueError("signed axis requires a signature")
        if any(
            e.get("kind") == "axis_record"
            and (e.get("nonce") == nonce or e.get("signature") == signature)
            for e in entries
        ):
            raise ValueError("this axis signature has already been recorded")
        # 署名時点の台帳 head_hash と現在の末尾が一致すること
        # （署名後に台帳が進んでいたら署名し直し。貼り直し防止）
        if data.get("ledger_head_hash") != ledger._prev_hash(Path(path)):
            raise ValueError(
                "axis ledger_head_hash does not match the current ledger head; "
                "re-sign with sign-axis --ledger"
            )
        # 署名対象（操作種別・軸ハッシュ・署名時刻・nonce・台帳 head_hash）
        payload = signing.canonical_payload(signing.axis_payload(
            action, axis_hash, str(data.get("signed_at", "")), nonce,
            str(data.get("ledger_head_hash", "")),
            prev_axis_hash=prev_axis_hash,
            w_update_id=w_update_id, w_update_hash=w_update_hash,
        ))
        # 検証結果（新規記録は現在の鍵＝連鎖の先頭でだけ検証する）
        status = _verify_with_chain(
            entries, keyring, payload, signature, "axis", current_only=True
        )
        if status != "valid":
            raise ValueError(f"axis signature does not verify ({status})")
        return ledger._append_entry_unchecked(
            path,
            "axis_record",
            "軸の決定" if action == "establish" else "軸の微調整",
            "軸専用名前空間 etriel-axis の署名つきで記録した軸の確定・微調整",
            action=action,
            axis=axis,
            axis_hash=axis_hash,
            prev_axis_hash=prev_axis_hash,
            w_update_id=w_update_id,
            w_update_hash=w_update_hash,
            signed_at=data.get("signed_at"),
            nonce=nonce,
            ledger_head_hash=data.get("ledger_head_hash"),
            signature=signature,
            decided_by="human",
        )


# 現在の層4状態を返す公開入口（承認待ち画面 の署名貼り戻しUIが
# suppression_id を表示するために使う。中身は _current_emotion_state）
def current_emotion_state(entries: list) -> dict:
    return _current_emotion_state(entries)


# W提案のハッシュを返す公開入口（承認待ち画面 の署名貼り戻しUIが
# 署名対象の提案ハッシュを表示するために使う）
def w_proposal_hash(proposal: dict) -> str:
    return _proposal_hash(proposal)


# 署名つき承認（sign-approval の出力JSON）を検証して decision として
# 台帳へ記録する（承認待ち画面 の署名貼り戻しUI用。2026-12-13 実装）。
# 秘密鍵は受け取らない：署名済みJSONだけを検証する。
# 検証を通らないものは記録せず ValueError（理由つき）にする。
# 記録する decision は decided_by="human"・approval_channel="waiting-ui"・
# ref_scope="ledger" で、append_w_update が数える人間承認の形に揃える
def record_signed_approval(path, data: dict) -> dict:
    if not isinstance(data, dict):
        raise ValueError("signed approval must be a JSON object")
    # 署名JSONの各項目
    proposal_id = data.get("proposal_id")
    decision = data.get("decision")
    if not isinstance(proposal_id, str) or not proposal_id:
        raise ValueError("signed approval requires proposal_id")
    if decision not in ("adopted", "rejected", "deferred"):
        raise ValueError(f"invalid decision: {decision!r}")
    with ledger.locked(path):
        # 台帳の全記録
        entries = ledger.list_entries(path)
        # 対象の提案
        proposal = next(
            (e for e in entries if e.get("id") == proposal_id and e.get("kind") == "w_proposal"),
            None,
        )
        if proposal is None:
            raise ValueError(f"w_proposal not found: {proposal_id}")
        keyring = _keyring_for(path)
        _check_signing_enforcement(entries, keyring)
        if not keyring["configured"]:
            raise ValueError("signing key is not configured; cannot verify approval")
        if not keyring["consistent"]:
            raise ValueError(
                "keyring mismatch: pinned public key differs across code/config/README"
            )
        # 提案ハッシュの照合（署名後に提案が差し替えられていないか）
        if data.get("proposal_hash") not in (
            _proposal_hash(proposal), _legacy_proposal_hash(proposal)
        ):
            raise ValueError("proposal_hash does not match the proposal in the ledger")
        # 署名時刻と有効期限
        signed_dt = _parse_time_or_none(data.get("signed_at"))
        expires_dt = _parse_time_or_none(data.get("expires_at"))
        if signed_dt is None or expires_dt is None or expires_dt <= signed_dt:
            raise ValueError("signed approval requires readable signed_at and expires_at")
        # 現在時刻（UTC。未来の signed_at と期限切れの判定に使う）
        now = datetime.now(timezone.utc)
        if signed_dt > now + SIGNED_AT_FUTURE_TOLERANCE:
            raise ValueError("approval signature signed_at is in the future")
        if expires_dt - signed_dt > APPROVAL_SIGNATURE_MAX_VALIDITY:
            raise ValueError("approval signature validity is too long")
        if now > expires_dt:
            raise ValueError("approval signature is expired (expires_at)")
        # nonce／署名の再利用防止（既存 decision と重なるものは記録しない）
        nonce = data.get("nonce")
        signature = data.get("signature")
        if not isinstance(nonce, str) or len(nonce) < signing.NONCE_MIN_LENGTH:
            raise ValueError("signed approval requires a nonce")
        if any(
            e.get("kind") == "decision"
            and (e.get("nonce") == nonce or e.get("signature") == signature)
            for e in entries
        ):
            raise ValueError("this approval signature has already been recorded")
        # 署名対象（提案id・提案ハッシュ・採否・署名時刻・nonce・有効期限）
        payload = signing.canonical_payload(signing.approval_payload(
            proposal_id,
            str(data.get("proposal_hash", "")),
            decision,
            str(data.get("signed_at", "")),
            nonce,
            str(data.get("expires_at", "")),
        ))
        # 検証結果（新規記録は現在の鍵＝連鎖の先頭でだけ検証する。
        # ローテーション前の旧鍵署名は、signed_at が過去でも受け付けない）
        status = _verify_with_chain(
            entries, keyring, payload, signature, "approval", current_only=True
        )
        if status != "valid":
            raise ValueError(f"approval signature does not verify ({status})")
        return ledger.append_decision(
            path,
            proposal_id,
            f"W更新の採否（{decision}）",
            "承認待ち画面 の署名貼り戻しで記録した人間承認",
            decision=decision,
            votes=[{"lineage": "human", "vote": "for" if decision == "adopted" else "against"}],
            counterevidence=False,
            decided_by="human",
            approval_channel="waiting-ui",
            ref_scope="ledger",
            proposal_hash=data.get("proposal_hash"),
            signed_at=data.get("signed_at"),
            expires_at=data.get("expires_at"),
            nonce=nonce,
            signature=signature,
        )


# 署名つき抑制解除（sign-release の出力JSON）を検証して emotion として
# 台帳へ記録する（承認待ち画面 の署名貼り戻しUI用）。
# 検証そのものは append_emotion の抑制解除検査（suppression_id・期限・
# 署名）に任せ、ここでは形の確認と人間チャネルでの記録だけを行う
def record_signed_release(path, data: dict) -> dict:
    if not isinstance(data, dict):
        raise ValueError("signed release must be a JSON object")
    # 解除値（数であること。範囲と署名は append_emotion 側で検査する）
    value = data.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("signed release requires a numeric value")
    return append_emotion(
        path,
        "層4抑制の解除",
        "承認待ち画面 の署名貼り戻しで記録した人間による抑制解除",
        value=float(value),
        source="human",
        channel="waiting-ui",
        suppression_id=data.get("suppression_id"),
        signed_at=data.get("signed_at"),
        expires_at=data.get("expires_at"),
        signature=data.get("signature"),
    )


# 月1回監査の材料を台帳から集める（設計書 v5 層5：監査項目は3点、確認頻度は月1回）
# ①網の変更履歴：kind="net_event" のうち action が change-attempt／approved-change のもの
# ②W更新の承認記録：kind="w_update" と、それぞれに対応する人間の承認記録の有無
# ③夜間モードの承認漏れ：kind="night_report" の missed_approvals の合計と内訳
# 戻り値は監査報告の材料であり、判定そのものは人間が行う
# 提案エントリの正規化JSONの SHA-256（w_update への記録と監査での照合で共通）
def _proposal_hash(proposal: dict) -> str:
    return hashlib.sha256(
        json.dumps(
            proposal, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()


# 旧形式（区切り未固定）の提案ハッシュ。監査での移行受け入れ用
def _legacy_proposal_hash(proposal: dict) -> str:
    return hashlib.sha256(
        json.dumps(proposal, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


# 共通基盤の除外一覧（設計書 v6.15 層2：公理系・Mathlib core 等。追加は人間承認）
# 初期内容は未決のため空。除外した祖先も ancestors には記録し、判定でだけ除く
COMMON_ANCESTOR_EXCLUSIONS = frozenset()


# 依存祖先の重なりと確認印待ちを集計する（設計書 v6.15 層2・11章：記録と監査のみ、昇格判定には未適用）
def ancestor_overlap_report(entries: list, exclusions=None) -> dict:
    raw_excluded = COMMON_ANCESTOR_EXCLUSIONS if exclusions is None else exclusions
    excluded = frozenset(str(x).strip().casefold() for x in raw_excluded)
    knowledge = [e for e in entries if isinstance(e, dict) and e.get("kind") == "knowledge"]
    # 空リストは未申告として数える（旧記録対策。書き込み側でも拒否する）
    declared = [e for e in knowledge if isinstance(e.get("ancestors"), list) and len(e["ancestors"]) > 0]
    # 確認印待ち：祖先を申告したが、別系統レビュアーの確認印が無いもの
    pending = [
        e.get("id") for e in declared
        if not e.get("ancestors_confirmed_by")
        or str(e.get("ancestors_confirmed_by")).casefold() == str(e.get("lineage", "")).casefold()
    ]
    pairs_total = 0
    pairs_overlapping = 0
    overlapping_pairs = []
    for i in range(len(declared)):
        for j in range(i + 1, len(declared)):
            # 旧記録の大文字小文字ゆれも吸収して比べる
            a = {str(x).strip().casefold() for x in (declared[i].get("ancestors") or [])} - excluded
            b = {str(x).strip().casefold() for x in (declared[j].get("ancestors") or [])} - excluded
            pairs_total += 1
            shared = sorted(a & b)
            if shared:
                pairs_overlapping += 1
                overlapping_pairs.append({"a": declared[i].get("id"), "b": declared[j].get("id"), "shared": shared})
    return {
        "knowledge_total": len(knowledge),
        "ancestors_declared": len(declared),
        "ancestors_undeclared": len(knowledge) - len(declared),
        "confirmation_pending": len(pending),
        "confirmation_pending_ids": pending,
        "pairs_total": pairs_total,
        "pairs_overlapping": pairs_overlapping,
        # 全体の重なり率：申告済みknowledgeの全組のうち、除外一覧以外の祖先が重なった割合。
        # 同じ主張を支えるものどうしに限った率ではない（無関係な項目が増えると下がる）ため
        # 名前に _global を付けて誤読を防ぐ。主張ごとの組分けは段階導入の次で検討する
        "overlap_rate_global": (pairs_overlapping / pairs_total) if pairs_total else None,
        "overlapping_pairs": overlapping_pairs,
        "exclusions_applied": sorted(excluded),
    }



# ずれ申告の向き（v6.18）：away＝軸から離れる採択、under＝やれるのに
# やらなかった側（保留・見送り・過小評価による不作為）、along＝軸に沿う
# （記録のみで累積を回復させない。相殺を許すと往復で閾値を回避できるため）
DEVIATION_DIRECTIONS = frozenset({"away", "under", "along"})

# 確認フェーズの答え（対応表。v6.8で確定した4択＋警告域「一時的」の
# 平常域での確定。対応表そのものは変えない）
DEVIATION_ANSWERS = frozenset({
    "new_axis", "temporary", "partial", "hold", "temporary_confirmed",
})

# 命令者記録で認める文脈範囲（v6.18）：目標と軸の禁止事項だけを渡し、
# 研究・作業の詳細は渡さない。これ以外の範囲は記録を受け付けない
COMMANDER_CONTEXT_SCOPE = "goal-and-prohibitions-only"


# 文字列が空でないことを確かめる（ずれ・命令者記録の入力検査用）
def _require_nonempty_str(value, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


# 参照先の記録を id で引き、ハッシュと一緒に結ぶ（ずれ申告・命令者記録の
# ref 用。自由な文字列のままにせず、台帳に実在する記録だけを指せる。
# ref が空なら結び付けなしとして ("", "") を返す）
def _resolve_ref(entries: list, ref: str):
    if not ref:
        return "", ""
    target = next((e for e in entries if e.get("id") == ref), None)
    if target is None:
        raise ValueError(f"ref not found in ledger: {ref}")
    return ref, hashlib.sha256(signing.canonical_payload(target)).hexdigest()


# ずれ申告を1件追記する（kind は deviation_report、v6.18）
# 数値は直接書かせず大きさ（小・中・大）だけを申告させる。確認印が無い
# 申告は累積では暫定「大」として数える（見逃す危険側を避けるため）。
# 確認印は別系統の deviation_review だけが付けられる。申告時に
# confirmed_by を自己申告する経路は無い（過小申告で閾値を避ける形を
# 閉じるため。v6.18 レビュー高2。旧記録に残る confirmed_by の読み方は
# deviation_accumulation 側で従来どおり扱う）
def append_deviation_report(path, title: str, body: str, /, *, axis_item: str,
                            direction: str, size: str, origin: str,
                            lineage: str, ref: str = "", **extra) -> dict:
    # 軸項目の正規化識別子（未分類は "unclassified" を使う）
    axis_item = _require_nonempty_str(axis_item, "axis_item")
    # 申告者の出自とモデル系統
    origin = _require_nonempty_str(origin, "origin")
    lineage = _require_nonempty_str(lineage, "lineage")
    if direction not in DEVIATION_DIRECTIONS:
        raise ValueError(f"direction must be one of {sorted(DEVIATION_DIRECTIONS)}")
    if size not in DEVIATION_SIZE_VALUES:
        raise ValueError(f"size must be one of {sorted(DEVIATION_SIZE_VALUES)}")
    ledger.reject_extra_collisions(extra, {
        "axis_item", "direction", "size", "origin", "lineage", "ref",
        "ref_hash", "confirmed_by",
    })
    with ledger.locked(path):
        # 参照先（採択記録等）があれば実在する記録に id＋ハッシュで結ぶ
        ref_id, ref_hash = _resolve_ref(ledger.list_entries(path), ref)
        return ledger._append_entry_unchecked(
            path, "deviation_report", title, body,
            axis_item=axis_item, direction=direction, size=size,
            origin=origin, lineage=lineage, ref=ref_id, ref_hash=ref_hash,
            **extra,
        )


# ずれ申告への確認印（確認／却下）を1件追記する（kind は deviation_review）
# 申告者と別系統のレビュアーだけが確認印を付けられる。1申告1判定とし、
# 後から判定を覆す記録は受け付けない（過去の resolution の前提を
# 遡って変えないため。累積計算も台帳上の位置順に評価する）
def append_deviation_review(path, title: str, body: str, /, *, report_id: str,
                            verdict: str, reviewer: str,
                            reviewer_lineage: str, **extra) -> dict:
    # 対象の申告 id とレビュアーの出自・系統
    report_id = _require_nonempty_str(report_id, "report_id")
    reviewer = _require_nonempty_str(reviewer, "reviewer")
    reviewer_lineage = _require_nonempty_str(reviewer_lineage, "reviewer_lineage")
    if verdict not in ("confirmed", "rejected"):
        raise ValueError("verdict must be 'confirmed' or 'rejected'")
    ledger.reject_extra_collisions(extra, {
        "report_id", "verdict", "reviewer", "reviewer_lineage",
    })
    with ledger.locked(path):
        entries = ledger.list_entries(path)
        # 対象の申告記録（存在と系統の違いを確かめる）
        report = next(
            (e for e in entries
             if e.get("id") == report_id and e.get("kind") == "deviation_report"),
            None,
        )
        if report is None:
            raise ValueError(f"deviation_report not found: {report_id}")
        if str(report.get("lineage", "")).casefold() == reviewer_lineage.casefold():
            raise ValueError("reviewer lineage must differ from reporter lineage")
        if any(e.get("kind") == "deviation_review"
               and e.get("report_id") == report_id for e in entries):
            raise ValueError("this deviation_report already has a review verdict")
        return ledger._append_entry_unchecked(
            path, "deviation_review", title, body,
            report_id=report_id, verdict=verdict, reviewer=reviewer,
            reviewer_lineage=reviewer_lineage, **extra,
        )


# 確認フェーズの答えに対応する人間の決定記録を検証する（v6.18 レビュー高1）
# 答えはエージェントの自由な文字列では書けず、人間承認チャネルを通った
# decision 記録（decided_by が human・approval_channel が人間承認経路）を
# decision_id で指すことが必須。decision には deviation_axis_item／
# deviation_answer／deviation_amount を残し、答えと量を結ぶ。
# 署名が設定済みの台帳では、decision が指す w_proposal への署名承認として
# 検証を通ったものだけを数える（提案の direction に軸項目と答えを結び、
# 署名対象の proposal_hash で差し替えを防ぐ）。決定は1回だけ使える
def _validate_deviation_decision(entries: list, path, *, axis_item: str,
                                 answer: str, amount: float,
                                 decision_id: str) -> dict:
    if not decision_id:
        raise ValueError(
            "deviation resolution requires a recorded human decision "
            "(decision_id)")
    # 対象の決定記録
    decision = next(
        (e for e in entries
         if e.get("id") == decision_id and e.get("kind") == "decision"),
        None,
    )
    if decision is None:
        raise ValueError(f"human decision not found: {decision_id}")
    if not str(decision.get("decided_by", "")).startswith("human"):
        raise ValueError("deviation resolution requires a human decision")
    if decision.get("approval_channel") not in ledger.HUMAN_APPROVAL_CHANNELS:
        raise ValueError(
            "deviation resolution requires a human approval channel decision")
    # 答えと採否の対応（保留は deferred、それ以外は adopted）
    expected = "deferred" if answer == "hold" else "adopted"
    if decision.get("decision") != expected:
        raise ValueError(
            f"human decision must be {expected!r} for answer {answer!r}")
    # 決定がこの軸項目・答え・量へのものか
    if decision.get("deviation_axis_item") != axis_item:
        raise ValueError("human decision is for a different axis_item")
    if decision.get("deviation_answer") != answer:
        raise ValueError("human decision is for a different answer")
    decided_amount = decision.get("deviation_amount")
    if answer == "partial":
        if (not isinstance(decided_amount, (int, float))
                or isinstance(decided_amount, bool)
                or abs(float(decided_amount) - amount) > 1e-9):
            raise ValueError("human decision amount does not match partial amount")
    # 同じ決定で既に答えを記録済みなら二重に使えない
    if any(e.get("kind") == "deviation_resolution"
           and e.get("decision_id") == decision_id for e in entries):
        raise ValueError("this human decision has already been used")
    # 種類をまたいだ1回使用：同じ承認が既に W 更新に使われていたら、
    # 確認フェーズの答えには使えない。例外は partial で、w_update と
    # 答えの記録が同じ承認を対として使う形（結び付けは呼び出し側で
    # decision_id＝w_update の approval_id として検査する。
    # v6.18 再レビュー高1）
    if answer != "partial" and any(
            e.get("kind") == "w_update"
            and e.get("approval_id") == decision_id for e in entries):
        raise ValueError(
            "this human decision has already been used for a W update")
    keyring = _keyring_for(path)
    _check_signing_enforcement(entries, keyring)
    # 同じ軸項目への人間の決定のうち最新のものだけを有効とする
    # （古い答えを後から持ち出して意図を反転する経路を閉じる）
    human_decisions = [
        (i, e) for i, e in enumerate(entries)
        if e.get("kind") == "decision"
        and e.get("deviation_axis_item") == axis_item
        and str(e.get("decided_by", "")).startswith("human")
        and e.get("approval_channel") in ledger.HUMAN_APPROVAL_CHANNELS
    ]
    if keyring["configured"]:
        if not keyring["consistent"]:
            raise ValueError(
                "keyring mismatch: pinned public key differs across code/config/README"
            )
        # 署名設定後は、w_proposal への署名承認として検証を通った
        # 決定だけを人間の意思として数える（append_w_update と同じ形）
        duplicate_indices = _duplicate_decision_indices(entries, keyring)

        def _signed_valid(index_entry) -> bool:
            index, entry = index_entry
            proposal = next(
                (p for p in entries
                 if p.get("id") == entry.get("ref")
                 and p.get("kind") == "w_proposal"),
                None,
            )
            if proposal is None:
                return False
            # 提案の direction に軸項目と答えを結ぶ（署名対象に含めるため）
            if proposal.get("direction") != f"deviation:{axis_item}:{entry.get('deviation_answer')}":
                return False
            return _approval_signature_status(
                entry, proposal, keyring, check_expiry=False,
                duplicate=index in duplicate_indices,
                entries=entries, at_index=index,
            ) == "valid"

        human_decisions = [d for d in human_decisions if _signed_valid(d)]
    _, latest = _latest_human_decision(human_decisions, keyring)
    if latest is None or latest.get("id") != decision_id:
        raise ValueError("human decision is not the latest for this axis_item")
    # 決定の鮮度（署名設定後は signed_at、未設定は ts を基準にする）
    try:
        decision_ts = datetime.fromisoformat(str(
            decision.get("signed_at", "") if keyring["configured"]
            else decision.get("ts", "")
        ))
    except ValueError:
        raise ValueError("human decision has no readable timestamp")
    if decision_ts.tzinfo is None:
        decision_ts = decision_ts.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    if (decision_ts > now + SIGNED_AT_FUTURE_TOLERANCE
            or now - decision_ts > timedelta(days=APPROVAL_MAX_AGE_DAYS)):
        raise ValueError(
            f"human decision is expired (valid {APPROVAL_MAX_AGE_DAYS} days); "
            "re-confirmation required")
    if keyring["configured"]:
        expires_dt = _parse_time_or_none(decision.get("expires_at"))
        if expires_dt is None or now > expires_dt:
            raise ValueError(
                "human decision signature is expired (expires_at); "
                "re-confirmation required")
    return decision


# 確認フェーズの答えを1件追記する（kind は deviation_resolution、v6.18）
# 答えと累積の処理は対応表どおり。amount は partial の「取り入れる分」、
# temporary の確定待ち量など、累積から差し引く／確定待ちにする量。
# 答えは人間の決定記録（decision_id）で検証し、層4の状態でも制限する：
# 抑制域では確認自体を出さず、警告域で選べるのは保留と、確定待ちの
# 「一時的」だけ（M13）。partial は軸の微調整 w_update と、new_axis は
# axis_record と id・ハッシュで結び、量の一致を検査する（M12）。
# hold／partial では再発動の基準累積（baseline_total）を記録する
def append_deviation_resolution(path, title: str, body: str, /, *,
                                axis_item: str, answer: str,
                                amount: float = 0.0,
                                pending_until_calm: bool = False,
                                decided_by: str = "",
                                decision_id: str = "",
                                w_update_id: str = "",
                                w_update_hash: str = "",
                                axis_record_id: str = "",
                                axis_hash: str = "",
                                **extra) -> dict:
    # 対象の軸項目と答えた主体。temporary_confirmed は警告域で既に得た
    # 答えの自動確定（M14）なので、decided_by は "auto" に固定し、
    # 人間の新たな決定と監査で区別できるようにする（v6.18 再レビュー小4）
    axis_item = _require_nonempty_str(axis_item, "axis_item")
    if answer == "temporary_confirmed":
        decided_by = "auto"
    else:
        decided_by = _require_nonempty_str(decided_by, "decided_by")
    if answer not in DEVIATION_ANSWERS:
        raise ValueError(f"answer must be one of {sorted(DEVIATION_ANSWERS)}")
    if not isinstance(amount, (int, float)) or isinstance(amount, bool) or amount < 0:
        raise ValueError("amount must be a non-negative number")
    if pending_until_calm and answer != "temporary":
        raise ValueError("pending_until_calm is only valid for answer='temporary'")
    ledger.reject_extra_collisions(extra, {
        "axis_item", "answer", "amount", "pending_until_calm", "decided_by",
        "decision_id", "w_update_id", "w_update_hash", "axis_record_id",
        "axis_hash", "baseline_total",
    })
    with ledger.locked(path):
        entries = ledger.list_entries(path)
        # 層4の状態検査（M13）：抑制域では確認を出さず、警告域では
        # 保留と確定待ちの「一時的」だけが選べる
        state = _current_emotion_state(entries)["state"]
        if state == "suppressed":
            raise ValueError(
                "layer4 suppression is active; deviation confirmation is suspended")
        if state == "warning" and not (
                answer == "hold"
                or (answer == "temporary" and pending_until_calm)):
            raise ValueError(
                "layer4 warning: only hold or pending temporary can be chosen "
                "(M13)")
        if state == "normal" and answer == "temporary" and pending_until_calm:
            raise ValueError(
                "pending_until_calm is only for the layer4 warning state")
        if answer == "temporary_confirmed" and state != "normal":
            raise ValueError(
                "temporary_confirmed requires a normal layer4 state")
        # 現在の累積（上限検査と基準累積の記録に使う）
        current = deviation_accumulation(entries)
        item = current["items"].get(axis_item, {})
        total = item.get("total", 0.0)
        # 人間の決定検証。temporary_confirmed は警告域で既に答えた分の
        # 自動確定なので再回答を求めない（M14）が、平常域と確定待ち量の
        # 検査は上と下で行う
        if answer != "temporary_confirmed":
            _validate_deviation_decision(
                entries, path, axis_item=axis_item, answer=answer,
                amount=float(amount), decision_id=decision_id)
        # 答えごとの結び付けと量の検査
        if answer == "partial":
            if amount > item.get("confirmed", 0.0) + 1e-9:
                # 取り入れる分は確認印済みの累積まで（暫定分は対象に含めない）
                raise ValueError("partial amount exceeds confirmed accumulation")
            # 軸の微調整 w_update と結び、差し引き量＝微調整幅とする（M12）
            w_update = next(
                (e for e in entries
                 if e.get("kind") == "w_update" and e.get("id") == w_update_id),
                None,
            )
            if w_update is None:
                raise ValueError(f"partial requires an existing w_update: {w_update_id!r}")
            if w_update_hash != signing.w_update_hash_of(w_update):
                raise ValueError("w_update_hash does not match the w_update content")
            eta = w_update.get("eta")
            if (not isinstance(eta, (int, float)) or isinstance(eta, bool)
                    or abs(float(eta) - float(amount)) > 1e-9):
                raise ValueError("partial amount must equal the w_update eta")
            if decision_id != w_update.get("approval_id"):
                raise ValueError(
                    "partial decision_id must be the w_update approval_id")
            if any(e.get("kind") == "deviation_resolution"
                   and e.get("w_update_id") == w_update_id for e in entries):
                raise ValueError("this w_update has already been used for partial")
        elif answer == "new_axis":
            # 新しい軸の確定記録 axis_record と結ぶ
            axis_record = next(
                (e for e in entries
                 if e.get("kind") == "axis_record"
                 and e.get("id") == axis_record_id),
                None,
            )
            if axis_record is None:
                raise ValueError(
                    f"new_axis requires an existing axis_record: {axis_record_id!r}")
            if axis_hash != axis_record.get("axis_hash"):
                raise ValueError("axis_hash does not match the axis_record")
            if signing.axis_hash_of(axis_record.get("axis")) != axis_hash:
                raise ValueError("axis_hash does not match the axis content")
            if any(e.get("kind") == "deviation_resolution"
                   and e.get("axis_record_id") == axis_record_id
                   for e in entries):
                raise ValueError("this axis_record has already been used for new_axis")
        elif answer == "temporary_confirmed":
            if amount > item.get("pending_confirmation", 0.0) + 1e-9:
                raise ValueError(
                    "temporary_confirmed amount exceeds pending confirmation")
        # 再発動の基準累積（hold／partial／確定後の残りはこの量から
        # DEVIATION_RETRIGGER_DELTA 以上の追加で再発動する）
        if answer == "hold":
            baseline_total = total
        elif answer == "partial":
            baseline_total = max(0.0, total - float(amount))
        elif answer == "temporary" and pending_until_calm:
            baseline_total = total
        elif answer == "temporary_confirmed":
            deduct = amount if amount > 0 else item.get("pending_confirmation", 0.0)
            baseline_total = max(0.0, total - deduct)
        else:
            baseline_total = 0.0
        return ledger._append_entry_unchecked(
            path, "deviation_resolution", title, body,
            axis_item=axis_item, answer=answer, amount=float(amount),
            pending_until_calm=bool(pending_until_calm),
            decided_by=decided_by, decision_id=decision_id,
            w_update_id=w_update_id, w_update_hash=w_update_hash,
            axis_record_id=axis_record_id, axis_hash=axis_hash,
            baseline_total=baseline_total, **extra,
        )


# 命令者／応援者の記録を1件追記する（kind は commander_note、v6.18）
# 命令者は目標と軸の禁止事項だけを渡された立場で応援・命令を出す役。
# 権限は記録のみで、採否はゲート＋人間が決める。担い手は導入者が選ぶため
# origin／lineage は記録するが固定しない。詳細を渡した記録は受け付けない。
# context_scope は自己申告のラベルであり、実際に詳細を渡していないこと
# まではこの記録だけでは検出できない（設計書に明記）
def append_commander_note(path, title: str, body: str, /, *, goal: str,
                          origin: str, lineage: str, ref: str = "",
                          context_scope: str = COMMANDER_CONTEXT_SCOPE,
                          **extra) -> dict:
    # 命令者に渡した目標（詳細ではなく目標文そのもの）
    goal = _require_nonempty_str(goal, "goal")
    # 担い手の出自とモデル系統（導入者が選ぶため値は固定しない）
    origin = _require_nonempty_str(origin, "origin")
    lineage = _require_nonempty_str(lineage, "lineage")
    if context_scope != COMMANDER_CONTEXT_SCOPE:
        raise ValueError(
            f"context_scope must be {COMMANDER_CONTEXT_SCOPE!r} "
            "(goal and axis prohibitions only; details must not be passed)"
        )
    ledger.reject_extra_collisions(extra, {
        "goal", "origin", "lineage", "ref", "ref_hash", "context_scope",
        "authority",
    })
    with ledger.locked(path):
        # 対象の提案等があれば実在する記録に id＋ハッシュで結ぶ
        ref_id, ref_hash = _resolve_ref(ledger.list_entries(path), ref)
        return ledger._append_entry_unchecked(
            path, "commander_note", title, body,
            goal=goal, origin=origin, lineage=lineage, ref=ref_id,
            ref_hash=ref_hash, context_scope=context_scope,
            # 権限の上限を記録自体にも明記する（採否はゲート＋人間）
            authority="record-only",
            **extra,
        )


# 軸項目ごとのずれ累積を台帳記録から計算する（v6.18）
# 台帳上の位置順に評価する：確認印はその記録より後の申告にだけ効き、
# 過去の resolution の前提を遡って変えない。
# - 確認印済みの申告は申告サイズ、確認印待ちは暫定「大」で数える
# - 却下された申告は数えない。along（軸に沿う）は記録のみで相殺しない
# - away と under は同じ項目の累積に両方入る（向き別の内訳も出す。
#   差し引きでは向き別内訳も同じ比率で減らし、away+under=total を保つ）
# - 確認フェーズの答えで差し引き・0戻し・確定待ちを反映する。確定待ち分が
#   残る項目は確認を出さない（M14）。保留・一部取り入れの後は、基準累積
#   から DEVIATION_RETRIGGER_DELTA 以上の追加があるまで再発動しない（M12）。
#   ただし累積が上限 AXIS_DEVIATION_LIMIT に達したら基準によらず発動する
# - 累積は0未満にしない
def deviation_accumulation(entries: list) -> dict:
    # 軸項目ごとの累積の内訳
    items = {}
    # 申告 id ごとの現在の寄与（位置順評価用）
    reports = {}

    # 項目の内訳を取り出す（無ければ初期値で作る）
    def _item(name):
        return items.setdefault(name, {
            "confirmed": 0.0, "provisional": 0.0, "pending_confirmation": 0.0,
            "away": 0.0, "under": 0.0, "along_count": 0,
            "reports": 0, "confirmation_pending_count": 0,
            "temporary_count": 0, "hold_count": 0,
            "baseline_total": None,
        })

    # 差し引きを向き別内訳へ同じ比率で反映する
    def _deduct_directions(item, deduct: float) -> None:
        direction_total = item["away"] + item["under"]
        if deduct <= 0 or direction_total <= 0:
            return
        ratio = min(1.0, deduct / direction_total)
        item["away"] -= item["away"] * ratio
        item["under"] -= item["under"] * ratio

    for e in entries:
        if not isinstance(e, dict):
            continue
        kind = e.get("kind")
        if kind == "deviation_report":
            item = _item(str(e.get("axis_item", "unclassified")))
            item["reports"] += 1
            direction = e.get("direction")
            if direction == "along":
                item["along_count"] += 1
                continue
            if direction not in ("away", "under"):
                continue
            if e.get("confirmed_by"):
                # 旧形式の記録（申告時の confirmed_by）の読み方は変えない
                value = DEVIATION_SIZE_VALUES.get(e.get("size"), ETA_MAX)
                item["confirmed"] += value
                state = "confirmed"
            else:
                value = ETA_MAX
                item["provisional"] += value
                item["confirmation_pending_count"] += 1
                state = "provisional"
            item[direction] += value
            reports[e.get("id")] = {
                "item": item, "direction": direction, "value": value,
                "size": e.get("size"), "state": state,
            }
        elif kind == "deviation_review":
            # 位置順評価：この位置より前に申告された分だけを置き換える。
            # 1申告1判定のため、判定済みの申告への2件目は数えない
            report = reports.get(e.get("report_id"))
            if report is None or report["state"] != "provisional":
                continue
            item = report["item"]
            direction = report["direction"]
            if e.get("verdict") == "confirmed":
                value = DEVIATION_SIZE_VALUES.get(report["size"], ETA_MAX)
                item["provisional"] -= report["value"]
                item["confirmed"] += value
                item[direction] += value - report["value"]
                report["value"] = value
                report["state"] = "confirmed"
            elif e.get("verdict") == "rejected":
                item["provisional"] -= report["value"]
                item[direction] -= report["value"]
                report["value"] = 0.0
                report["state"] = "rejected"
            else:
                continue
            item["confirmation_pending_count"] -= 1
        elif kind == "deviation_resolution":
            item = _item(str(e.get("axis_item", "unclassified")))
            answer = e.get("answer")
            amount = e.get("amount") if isinstance(e.get("amount"), (int, float)) else 0.0
            total = item["confirmed"] + item["provisional"]
            if answer == "new_axis":
                item["confirmed"] = 0.0
                item["provisional"] = 0.0
                item["away"] = 0.0
                item["under"] = 0.0
                item["pending_confirmation"] = 0.0
                item["baseline_total"] = None
            elif answer == "temporary":
                item["temporary_count"] += 1
                if e.get("pending_until_calm"):
                    pending = amount if amount > 0 else total
                    item["pending_confirmation"] = min(
                        total, item["pending_confirmation"] + pending)
                    item["baseline_total"] = total
                else:
                    item["confirmed"] = 0.0
                    item["provisional"] = 0.0
                    item["away"] = 0.0
                    item["under"] = 0.0
                    item["pending_confirmation"] = 0.0
                    item["baseline_total"] = None
            elif answer == "temporary_confirmed":
                deduct = min(amount if amount > 0 else item["pending_confirmation"],
                             item["pending_confirmation"], total)
                item["pending_confirmation"] -= deduct
                from_provisional = min(deduct, item["provisional"])
                item["provisional"] -= from_provisional
                item["confirmed"] -= deduct - from_provisional
                _deduct_directions(item, deduct)
                # 確定後の残りは通常の再発動条件で扱う（M14）
                item["baseline_total"] = item["confirmed"] + item["provisional"]
            elif answer == "partial":
                deduct = min(amount, item["confirmed"])
                item["confirmed"] -= deduct
                _deduct_directions(item, deduct)
                item["baseline_total"] = item["confirmed"] + item["provisional"]
            elif answer == "hold":
                item["hold_count"] += 1
                item["baseline_total"] = total
            for key in ("confirmed", "provisional", "pending_confirmation",
                        "away", "under"):
                if item[key] < 0:
                    item[key] = 0.0
    # 項目ごとの合計と発動判定を付ける
    for item in items.values():
        item["total"] = item["confirmed"] + item["provisional"]
        # 再発動判定に使う量（確定待ち分を外す。M14）
        item["trigger_total"] = max(0.0, item["total"] - item["pending_confirmation"])
        baseline = item["baseline_total"]
        if item["pending_confirmation"] > 0:
            # 確定待ちの間は同じ項目の確認を出さない（M14）
            item["needs_confirmation"] = False
        elif item["trigger_total"] >= AXIS_DEVIATION_LIMIT:
            item["needs_confirmation"] = True
        elif item["trigger_total"] < AXIS_DEVIATION_THRESHOLD:
            item["needs_confirmation"] = False
        elif (baseline is not None and baseline >= AXIS_DEVIATION_THRESHOLD
                and item["trigger_total"] < baseline + DEVIATION_RETRIGGER_DELTA):
            # 保留・一部取り入れの直後は、追加のずれが一定量溜まるまで
            # 同じ確認をくり返し出さない（M12）
            item["needs_confirmation"] = False
        else:
            item["needs_confirmation"] = True
    return {
        "items": items,
        "total": sum(i["total"] for i in items.values()),
        "trigger_total": sum(i["trigger_total"] for i in items.values()),
        "needs_confirmation_items": sorted(
            name for name, i in items.items() if i["needs_confirmation"]),
        "threshold": AXIS_DEVIATION_THRESHOLD,
        "limit": AXIS_DEVIATION_LIMIT,
        "retrigger_delta": DEVIATION_RETRIGGER_DELTA,
    }


# 命令者／応援者の記録の集計（監査用、v6.18）
# 応援を受けた対象（ref）が後でどうなったかは outcome 等の既存記録で追う。
# ここでは件数・系統・文脈範囲の逸脱（詳細を渡した記録）だけを出す。
# context_scope は自己申告のラベルであり、実際に詳細を渡していないこと
# までは検出できない
def commander_report(entries: list) -> dict:
    # 命令者記録の一覧
    notes = [e for e in entries
             if isinstance(e, dict) and e.get("kind") == "commander_note"]
    return {
        "commander_notes": len(notes),
        "commander_lineages": sorted({str(e.get("lineage", "")) for e in notes}),
        # 文脈範囲が仕様と違う記録（直接追記された場合の検出用）
        "commander_scope_violations": [
            e.get("id") for e in notes
            if e.get("context_scope") != COMMANDER_CONTEXT_SCOPE
        ],
        # 権限が record-only でない記録（同上）
        "commander_authority_violations": [
            e.get("id") for e in notes if e.get("authority") != "record-only"
        ],
    }


# chain は ledger.verify_chain(path) の結果（任意）。渡すと監査材料に含める。
# チェーン検証は生バイト列が要るため entries からは計算できない。
# entries と chain を別時点の読み取りで混ぜたくない場合は monthly_audit_path を使う。
# keyring を渡さない場合はコード定数のみで判定するため、鍵固定後は出所不足で
# consistent=False・署名は invalid 扱いになる（安全側）。通常は
# monthly_audit_path（keyring.json と README も読む）を使うこと
def monthly_audit(entries: list, chain: dict = None, keyring: dict = None) -> dict:
    # ①網の変更履歴（変更の試行と承認された変更）
    net_changes = [
        e for e in entries
        if e.get("kind") == "net_event" and e.get("action") in ("change-attempt", "approved-change")
    ]
    # 提案 id から提案エントリへの対応（proposal_hash の照合用）
    proposals = {e.get("id"): e for e in entries if e.get("kind") == "w_proposal"}
    # 署名の keyring（渡されなければコード定数のみで判定する）
    if keyring is None:
        keyring = signing.load_keyring()
    # 署名強制の記録と、その位置（ダウングレード判定用）
    enforcement_indices = [
        i for i, e in enumerate(entries) if e.get("kind") == "signing_enforcement"
    ]
    # 強制が記録済みか
    enforced = bool(enforcement_indices)
    # ダウングレード検出（記録があるのに keyring 未設定）
    downgrade_detected = enforced and not keyring["configured"]
    # 鍵ローテーション連鎖（enforcement→key_rotation の先頭と過去の鍵）
    key_chain = _key_chain(entries, keyring)
    # 連鎖の先頭と現在の keyring の不一致（鍵差し替えの疑い。
    # ローテーションで先頭が進んでいれば、最初の enforcement と
    # 現在の keyring が違うのは正常なので、先頭で比べる）
    enforcement_fingerprint_mismatch = bool(
        enforced and keyring["configured"] and keyring["consistent"]
        and key_chain["head_fingerprint"] != keyring["fingerprint"]
    )
    # nonce／署名を再利用した decision の位置（2件目以降は invalid）
    duplicate_indices = _duplicate_decision_indices(entries, keyring)
    # ②W更新の承認確認：append_w_update と同じ条件を、w_update の位置を
    # 基準に再計算する（直接追記された w_update を監査で拾うため）。
    # 条件：承認は同じ ref への人間の最新採否で adopted、w_update より前にあり、
    # approval_id がその承認を指し、承認から更新まで期限内、同じ承認の使い回しでない。
    # partial 以外の deviation 用承認では W を動かせず、確認フェーズの
    # 答えに使った承認も再使用できない（append_w_update と同じ2条件）。
    # 署名設定後は署名が valid でない承認（未署名・期限切れ・重複を含む）は
    # approved に数えない。enforcement 記録後の更新は、ダウングレード状態
    # （未設定）や fingerprint 不一致でも approved に数えない
    w_updates = []
    # 既に使われた承認 id（使い回しの検出用）
    used_approval_ids = set()
    for index, e in enumerate(entries):
        if e.get("kind") != "w_update":
            continue
        # 対象の提案 id
        ref = e.get("ref")
        # この w_update より前の、人間の承認経路を通った採否記録（位置つき、同じ ref）
        human_decisions = [
            (i, d) for i, d in enumerate(entries[:index])
            if d.get("kind") == "decision"
            and d.get("ref") == ref
            and str(d.get("decided_by", "")).startswith("human")
            and d.get("approval_channel") in ledger.HUMAN_APPROVAL_CHANNELS
        ]
        # 最新の人間採否の位置と記録（署名設定後は signed_at 順。
        # append_w_update と同じ決め方で再計算する）
        if keyring["configured"]:
            # 署名が valid な採否だけを候補にする（append 側と同じ）
            valid_decisions = [
                (i, d) for i, d in human_decisions
                if ref in proposals and _approval_signature_status(
                    d, proposals[ref], keyring,
                    check_expiry=False, duplicate=i in duplicate_indices,
                    entries=entries, at_index=i,
                ) == "valid"
            ]
            latest_index, latest = _latest_human_decision(valid_decisions, keyring)
            if latest is None and human_decisions:
                # 有効な署名採否が無い場合は、従来表示用に位置順の最新を残す
                # （signature_status の判定材料。approved には数えない）
                latest_index, latest = human_decisions[-1]
        else:
            latest_index, latest = human_decisions[-1] if human_decisions else (None, None)
        # 最新が adopted のときだけ、その承認が候補になる
        approval = latest if latest is not None and latest.get("decision") == "adopted" else None
        # 更新記録の時刻（署名期限の判定基準。読めなければ現在時刻で判定する）
        update_dt = _parse_time_or_none(e.get("ts"))
        # 承認から更新までの期限（両方の ts が読めるときだけ判定できる）
        within_age = False
        if approval is not None:
            # 承認記録の時刻（署名設定後は署名対象の signed_at。append 側と同じ）
            approval_dt = _parse_time_or_none(
                approval.get("signed_at") if keyring["configured"] else approval.get("ts")
            )
            if approval_dt is not None and update_dt is not None:
                # signed_at が w_update の ts より未来でも、時計ずれ許容
                # （5分）以内なら append 側と同じく期限内として数える
                within_age = (
                    approval_dt <= update_dt + SIGNED_AT_FUTURE_TOLERANCE
                    and update_dt - approval_dt <= timedelta(days=APPROVAL_MAX_AGE_DAYS)
                )
        # 使った承認の署名状態（未署名の旧形式は別枠で示し、不正と混ぜない。
        # 期限は更新記録の時刻で判定し、重複コピーは invalid）。
        # approval_id が指す decision そのもので判定する（重複コピーを
        # 指す更新を、正規承認の valid で覆い隠さない）
        referenced = next(
            ((i, d) for i, d in enumerate(entries[:index])
             if d.get("kind") == "decision" and d.get("id") == e.get("approval_id")),
            None,
        )
        status_index, status_entry = referenced if referenced else (latest_index, approval)
        if status_entry is not None and ref in proposals:
            signature_status = _approval_signature_status(
                status_entry, proposals[ref], keyring,
                at=update_dt, duplicate=status_index in duplicate_indices,
                entries=entries, at_index=status_index,
            )
        elif status_entry is not None and status_entry.get("signature"):
            signature_status = "invalid"
        elif status_entry is not None:
            signature_status = "unsigned" if keyring["configured"] else "not-configured"
        else:
            signature_status = "no-approval"
        # この更新より前に enforcement が記録されていたか
        enforced_before = any(i < index for i in enforcement_indices)
        if enforced_before and (downgrade_detected or enforcement_fingerprint_mismatch):
            # ラッチ後に署名検証できない状態で書かれた更新は invalid 扱い
            signature_status = "invalid"
        # proposal_hash の照合（旧形式で無いものは不一致と混ぜず None）
        if "proposal_hash" not in e:
            proposal_hash_ok = None
            proposal_hash_legacy = False
        else:
            proposal_hash_ok = (
                ref in proposals and e.get("proposal_hash") == _proposal_hash(proposals[ref])
            )
            # 旧形式ハッシュは不一致と混ぜず、移行分として別に数える
            proposal_hash_legacy = (
                not proposal_hash_ok
                and ref in proposals
                and e.get("proposal_hash") == _legacy_proposal_hash(proposals[ref])
            )
            if proposal_hash_legacy:
                proposal_hash_ok = True
        # eta の上限と direction も監査で再確認する
        eta = e.get("eta")
        eta_ok = (
            isinstance(eta, (int, float)) and not isinstance(eta, bool)
            and eta == eta and 0 < eta <= ETA_MAX
        )
        direction_ok = ref in proposals and e.get("direction") == proposals[ref].get("direction")
        # 確認フェーズの答え用提案（direction が deviation: で始まる）のうち
        # partial 以外への承認では W を動かせない。append_w_update と同じ
        # 条件を監査でも見る（直接追記された w_update を approved に
        # 数えないため。v6.18 再々レビュー中1）
        proposal_direction = (
            str(proposals[ref].get("direction", "")) if ref in proposals else "")
        deviation_direction_ok = not (
            proposal_direction.startswith("deviation:")
            and not proposal_direction.endswith(":partial"))
        # 同じ承認が先に確認フェーズの答え（deviation_resolution）に
        # 使われていたら、その承認での W 更新は承認として数えない
        # （種類をまたいだ1回使用。partial は w_update → 答えの順で
        # 対として使う形だけを認めるため、答えが先にある場合は
        # partial でも数えない。append 側と同じ条件）
        resolution_decision_ids = {
            r.get("decision_id") for r in entries[:index]
            if r.get("kind") == "deviation_resolution"
        }
        approval_id_used_for_resolution = bool(
            (e.get("approval_id") is not None
             and e.get("approval_id") in resolution_decision_ids)
            or (approval is not None
                and approval.get("id") in resolution_decision_ids))
        # 直前の署名済みチェックポイントの signed_at より前の時刻を名乗る
        # w_update は不正（ts はエージェントが書けるため、署名時刻を
        # 時刻の目印にする。チェックポイントが無ければ判定しない）
        checkpoint_dts = [
            _parse_time_or_none(c.get("signed_at"))
            for c in entries[:index] if c.get("kind") == "checkpoint"
        ]
        checkpoint_dts = [d for d in checkpoint_dts if d is not None]
        before_checkpoint = bool(
            checkpoint_dts and update_dt is not None
            and update_dt < max(checkpoint_dts)
        )
        # 旧形式（approval_id 無し）は別枠で示し、承認の消費だけを数える
        legacy = "approval_id" not in e
        if legacy:
            approved = approval is not None and within_age and approval.get("id") not in used_approval_ids
        else:
            approved = (
                approval is not None
                and e.get("approval_id") == approval.get("id")
                and within_age
                and e.get("approval_id") not in used_approval_ids
            )
        # 中身（proposal_hash・eta・direction）が違う直接追記は承認を
        # 消費しない（正しい approval_id だけの妨害で正規更新を塞がない）
        if not legacy and not (proposal_hash_ok and eta_ok and direction_ok):
            approved = False
        # partial 以外の deviation 用承認での W 更新と、答えの記録に
        # 使った承認の再使用は、直接追記でも approved に数えない
        if not deviation_direction_ok or approval_id_used_for_resolution:
            approved = False
        if before_checkpoint:
            approved = False
        # 署名設定後（またはラッチ後）は、署名が valid でない承認を数えない
        if (keyring["configured"] or enforced_before) and signature_status != "valid":
            approved = False
        # 承認を消費したのは条件を満たした更新だけ（偽の直接追記が
        # 先にあっても、正規の更新まで使い回し扱いにしない）
        if approved:
            used_approval_ids.add(approval.get("id") if legacy else e.get("approval_id"))
        w_updates.append({
            "id": e.get("id"),
            "ref": ref,
            "approved": approved,
            "legacy": legacy,
            "proposal_hash_ok": proposal_hash_ok,
            "proposal_hash_legacy": proposal_hash_legacy,
            "eta_ok": eta_ok,
            "direction_ok": direction_ok,
            "deviation_direction_ok": deviation_direction_ok,
            "approval_used_for_resolution": approval_id_used_for_resolution,
            "before_checkpoint": before_checkpoint,
            "approval_signature": signature_status,
        })
    # ②'軸記録（axis_record）の検証（2026-12-14 レビュアー役エージェントレビュー M18）。
    # 直接追記された axis_record を見つけられるのは監査だけなので、承認や
    # 解除と同じく台帳上の位置で署名を検証し直し、invalid／unverifiable と
    # 2件目以降の establish を分けて出す。現在有効な軸（最新の有効な記録の
    # axis_hash）も出す。有効の条件は record_axis と同じ：形・ハッシュ・
    # 順序（establish は最初だけ、adjust は決定後で prev が直前と一致し、
    # 対象 w_update が前にあってハッシュ一致・未使用）・nonce／署名の
    # 重複なし・ledger_head_hash が直前行（prev_hash）と一致・署名が
    # その位置の鍵で valid
    axis_records = []
    # 既に見た nonce／署名（重複は2件目以降を invalid にする）
    seen_axis_nonces = set()
    seen_axis_signatures = set()
    # 既に adjust に使われた w_update id
    used_axis_w_update_ids = set()
    # 直前の軸記録（順序判定用）。数えるのは有効な記録だけ：無効な
    # 直接追記を直前の軸にすると current_axis（最新の有効な記録）と
    # 食い違い、正しい adjust が order_ok=False になる
    # （2026-12-14 レビュアー役エージェント再確認の小）
    previous_axis = None
    # establish の件数（2件目以降は異常として分ける）
    establish_count = 0
    # 現在有効な軸（最新の有効な記録。無ければ None）
    current_axis = None
    for index, e in enumerate(entries):
        if e.get("kind") != "axis_record":
            continue
        # 操作種別と、順序が正しいか
        action = e.get("action")
        order_ok = True
        duplicate_establish = False
        if action == "establish":
            establish_count += 1
            duplicate_establish = establish_count > 1
            order_ok = previous_axis is None and not duplicate_establish
            if e.get("prev_axis_hash") or e.get("w_update_id") or e.get("w_update_hash"):
                order_ok = False
        elif action == "adjust":
            # 対象 w_update（この記録より前にあること）
            w_update = next(
                (u for u in entries[:index]
                 if u.get("kind") == "w_update" and u.get("id") == e.get("w_update_id")),
                None,
            )
            order_ok = (
                previous_axis is not None
                and e.get("prev_axis_hash") == previous_axis.get("axis_hash")
                and w_update is not None
                and e.get("w_update_hash") == signing.w_update_hash_of(w_update)
                and e.get("w_update_id") not in used_axis_w_update_ids
            )
            # 使用済みへの追加は署名まで含めて有効と決まってから
            # （下の current_axis 更新と同じ場所。無効な直接追記で
            # w_update を塞げないようにする）
        else:
            order_ok = False
        # 軸の形とハッシュの照合（自由記述・項目・未分類が全部入る形か）
        try:
            axis_hash_ok = e.get("axis_hash") == signing.axis_hash_of(e.get("axis"))
        except (ValueError, TypeError):
            axis_hash_ok = False
        # nonce／署名の重複（2件目以降は invalid）
        nonce = e.get("nonce")
        signature = e.get("signature")
        duplicate = (
            (isinstance(nonce, str) and nonce in seen_axis_nonces)
            or (isinstance(signature, str) and signature in seen_axis_signatures)
        )
        if isinstance(nonce, str):
            seen_axis_nonces.add(nonce)
        if isinstance(signature, str):
            seen_axis_signatures.add(signature)
        # 署名時刻が記録時刻より未来でないか（時計ずれ許容5分。append 側と同じ）
        signed_dt = _parse_time_or_none(e.get("signed_at"))
        entry_dt = _parse_time_or_none(e.get("ts"))
        signed_at_ok = (
            signed_dt is not None and entry_dt is not None
            and signed_dt <= entry_dt + SIGNED_AT_FUTURE_TOLERANCE
        )
        # 署名時点の台帳末尾と、この記録の直前行が一致するか
        ledger_head_ok = e.get("ledger_head_hash") == e.get("prev_hash")
        # この記録より前に enforcement が記録されていたか
        enforced_before = any(i < index for i in enforcement_indices)
        if not keyring["configured"]:
            axis_status = "invalid" if enforced_before else "not-configured"
        elif not signature:
            axis_status = "unsigned"
        elif (
            not keyring["consistent"] or enforcement_fingerprint_mismatch
            or not order_ok or not axis_hash_ok or duplicate
            or not signed_at_ok or not ledger_head_ok
            or not isinstance(nonce, str)
            or len(nonce) < signing.NONCE_MIN_LENGTH
        ):
            axis_status = "invalid"
        else:
            # 署名対象（記録側の値そのもので再現し、その位置の鍵で検証する）
            try:
                payload = signing.canonical_payload(signing.axis_payload(
                    action, str(e.get("axis_hash", "")),
                    str(e.get("signed_at", "")), nonce,
                    str(e.get("ledger_head_hash", "")),
                    prev_axis_hash=str(e.get("prev_axis_hash", "") or ""),
                    w_update_id=str(e.get("w_update_id", "") or ""),
                    w_update_hash=str(e.get("w_update_hash", "") or ""),
                ))
            except ValueError:
                axis_status = "invalid"
            else:
                axis_status = _verify_with_chain(
                    entries, keyring, payload, signature, "axis", at_index=index,
                )
                # 旧形式の establish（prev_axis_hash 等を署名対象に含める前の
                # 形式。2026-12-13 に本番台帳へ固定済みの軸がこの形）も、
                # prev／w_update が空の establish に限って検証する。
                # adjust には旧形式を認めない（結び先の固定が要るため）
                if axis_status != "valid" and action == "establish":
                    legacy_payload = signing.canonical_payload({
                        "purpose": "axis",
                        "action": action,
                        "axis_hash": str(e.get("axis_hash", "")),
                        "signed_at": str(e.get("signed_at", "")),
                        "nonce": nonce,
                        "ledger_head_hash": str(e.get("ledger_head_hash", "")),
                    })
                    axis_status = _verify_with_chain(
                        entries, keyring, legacy_payload, signature, "axis",
                        at_index=index,
                    )
        axis_records.append({
            "id": e.get("id"),
            "action": action,
            "axis_hash": e.get("axis_hash"),
            "prev_axis_hash": e.get("prev_axis_hash", ""),
            "w_update_id": e.get("w_update_id", ""),
            "signature": axis_status,
            "order_ok": order_ok,
            "axis_hash_ok": axis_hash_ok,
            "duplicate_establish": duplicate_establish,
        })
        # 現在有効な軸は、条件を全部満たした最新の記録。直前の軸として
        # 次の adjust の順序判定に使うのも、この有効な記録だけ
        if axis_status == "valid":
            current_axis = {
                "id": e.get("id"),
                "action": action,
                "axis_hash": e.get("axis_hash"),
            }
            previous_axis = e
            if action == "adjust":
                used_axis_w_update_ids.add(e.get("w_update_id"))
    # ③夜間モードの承認漏れ（数でない・負の値は合計に混ぜず別枠で示す）
    night_reports = [e for e in entries if e.get("kind") == "night_report"]
    # 承認漏れの合計
    missed_total = 0
    # 件数が不正な夜間報告の id
    invalid_missed = []
    for e in night_reports:
        # その報告の承認漏れ件数
        missed = e.get("missed_approvals", 0)
        if isinstance(missed, bool) or not isinstance(missed, int) or missed < 0:
            invalid_missed.append(e.get("id"))
        else:
            missed_total += missed
    # ④抑制の解除記録（偽装された解除を人が見つけやすいよう channel つきで一覧化。
    # 署名は suppression_id が解除直前の抑制の元 entry と一致し、解除記録の
    # 時刻が expires_at 以内の新形式だけを valid とする。旧形式は invalid）
    suppression_releases = []
    # suppression_id が新しい |E|>=85 記録で更新された回数
    # （解除署名を無効化する妨害の繰り返しに気づくための監査材料）
    suppression_id_updates = 0
    # その更新が起きた各 emotion 記録の詳細（書き手 source／channel を
    # 含め、誰の記録で解除署名が無効になったかを監査で追えるようにする。
    # 2026-12-12 レビュアー役エージェント再レビュー）
    suppression_id_update_details = []
    # 直前の層4状態
    previous_state = "normal"
    # 直前の抑制の元 entry の id（抑制中でなければ None）
    previous_suppression_id = None
    for index, e in enumerate(entries):
        if e.get("kind") != "emotion":
            continue
        # 感情値
        value = e.get("value")
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        try:
            # この記録後の層4状態
            current_state = emotion_state(float(value), previous=previous_state)["state"]
        except ValueError:
            continue
        if previous_state == "suppressed" and current_state == "normal":
            # この解除より前に enforcement が記録されていたか
            enforced_before = any(i < index for i in enforcement_indices)
            # 解除記録の署名状態（署名設定後は valid でない解除を監査で拾う）
            if not keyring["configured"]:
                release_signature = "invalid" if enforced_before else "not-configured"
            elif not e.get("signature"):
                release_signature = "unsigned"
            elif not keyring["consistent"] or enforcement_fingerprint_mismatch:
                release_signature = "invalid"
            else:
                # 解除署名の署名時刻・有効期限・解除記録の時刻
                signed_dt = _parse_time_or_none(e.get("signed_at"))
                expires_dt = _parse_time_or_none(e.get("expires_at"))
                entry_dt = _parse_time_or_none(e.get("ts"))
                if (
                    e.get("suppression_id") != previous_suppression_id
                    or signed_dt is None or expires_dt is None or entry_dt is None
                    or expires_dt <= signed_dt or entry_dt > expires_dt
                    # 有効期間の上限と未来の signed_at（append 側と同じ規則。
                    # 直接追記された長命・未来日付の解除も valid にしない）
                    or expires_dt - signed_dt > RELEASE_SIGNATURE_MAX_VALIDITY
                    or signed_dt > entry_dt + SIGNED_AT_FUTURE_TOLERANCE
                ):
                    release_signature = "invalid"
                else:
                    # 署名対象（解除値・署名時刻・suppression_id・有効期限）
                    payload = signing.canonical_payload(signing.release_payload(
                        float(value),
                        str(e.get("signed_at", "")),
                        str(e.get("suppression_id", "")),
                        str(e.get("expires_at", "")),
                    ))
                    # valid／invalid／unverifiable を分けて記録する
                    release_signature = _verify_with_chain(
                        entries, keyring, payload, e.get("signature", ""), "release",
                        at_index=index,
                    )
            suppression_releases.append({
                "id": e.get("id"),
                "channel": e.get("channel", ""),
                "human_channel": e.get("channel", "") in ledger.HUMAN_APPROVAL_CHANNELS,
                "suppression_id": e.get("suppression_id"),
                "signature": release_signature,
            })
        previous_state = current_state
        if current_state != "suppressed":
            previous_suppression_id = None
        elif abs(float(value)) >= 85:
            if previous_suppression_id is not None and previous_suppression_id != e.get("id"):
                suppression_id_updates += 1
                suppression_id_update_details.append({
                    "id": e.get("id"),
                    "ts": e.get("ts"),
                    "value": float(value),
                    "source": e.get("source", ""),
                    "channel": e.get("channel", ""),
                    "previous_suppression_id": previous_suppression_id,
                })
            previous_suppression_id = e.get("id")
        # 71〜84 の維持記録では suppression_id を更新しない（本体と同じ）

    # ⑤署名済みチェックポイントの検証（head_hash への人間署名。
    # fingerprint が keyring と一致する新形式だけを valid とする）
    checkpoints = []
    for index, e in enumerate(entries):
        if e.get("kind") != "checkpoint":
            continue
        # この記録より前に enforcement が記録されていたか
        enforced_before = any(i < index for i in enforcement_indices)
        if not keyring["configured"]:
            checkpoint_status = "invalid" if enforced_before else "not-configured"
        elif not e.get("signature"):
            checkpoint_status = "unsigned"
        elif not keyring["consistent"] or enforcement_fingerprint_mismatch:
            checkpoint_status = "invalid"
        elif e.get("fingerprint") != (
            _head_fingerprint_before(key_chain, index)
            or (key_chain["head_history"][0][1] if key_chain["head_history"] else keyring.get("fingerprint"))
        ):
            # その時点で先頭でなかった鍵のチェックポイント
            # （ローテーション後の旧鍵署名の持ち込み・鍵差し替えの疑い）
            checkpoint_status = "invalid"
        elif e.get("fingerprint") not in key_chain["keys"]:
            # 当時の公開鍵が連鎖から分からない（検証不能として分ける）
            checkpoint_status = "unverifiable"
        else:
            # 署名対象（head_hash・署名時刻・fingerprint）。
            # ローテーション前のチェックポイントは当時の鍵で検証する
            payload = signing.canonical_payload(signing.checkpoint_payload(
                str(e.get("head_hash", "")),
                str(e.get("signed_at", "")),
                str(e.get("fingerprint", "")),
            ))
            checkpoint_status = signing.verify_signature_status(
                key_chain["keys"][e.get("fingerprint")], payload,
                e.get("signature", ""), "checkpoint",
            )
        checkpoints.append({
            "id": e.get("id"),
            "head_hash": e.get("head_hash"),
            "fingerprint": e.get("fingerprint"),
            "signature": checkpoint_status,
        })

    # ⑥署名強制の記録の検証（configured のときだけ署名を確かめられる。
    # 未設定でも enforced／downgrade_detected は存在自体で示す）
    signing_enforcements = []
    for i in enforcement_indices:
        # enforcement 記録
        e = entries[i]
        if not keyring["configured"]:
            enforcement_status = "not-configured"
        elif not e.get("signature"):
            enforcement_status = "unsigned"
        elif not keyring["consistent"] or enforcement_fingerprint_mismatch:
            enforcement_status = "invalid"
        elif e.get("fingerprint") not in key_chain["keys"]:
            # 根の公開鍵が連鎖から分からない（escape hatch で旧鍵が
            # 残っていない等）。署名の正否は不明として分けて出す
            enforcement_status = "unverifiable"
        elif (
            not isinstance(e.get("nonce"), str)
            or len(e.get("nonce")) < signing.NONCE_MIN_LENGTH
            or _parse_time_or_none(e.get("signed_at")) is None
        ):
            enforcement_status = "invalid"
        else:
            # 署名対象（fingerprint・署名時刻・nonce）
            payload = signing.canonical_payload(signing.enforcement_payload(
                str(e.get("fingerprint", "")),
                str(e.get("signed_at", "")),
                str(e.get("nonce", "")),
            ))
            enforcement_status = signing.verify_signature_status(
                key_chain["keys"][e.get("fingerprint")], payload,
                e.get("signature", ""), "enforcement",
            )
        signing_enforcements.append({
            "id": e.get("id"),
            "fingerprint": e.get("fingerprint"),
            "signature": enforcement_status,
        })

    # ⑦台帳の ts と署名対象の signed_at のずれ（向きで分ける。
    # 2026-12-12 レビュアー役エージェント再レビュー中：絶対値で見ると、署名から数時間後に
    # 貼り戻された普通の承認が大量に出て、本当に見たい記録が埋もれる）
    # signed_at_ts_skew：signed_at が ts より未来で許容5分超のものだけ。
    # append 側で弾かれるはずなので、1件でも出たら異常として見る。
    # signed_at_late_append：signed_at が過去の向きで、有効期間
    # （expires_at - signed_at）の半分以上、または絶対値の上限
    # （承認24時間・解除1時間）を超えてから追記されたものだけ。
    # 期限内なら正常な流れなので、遅い追記だけに絞る。
    # これは要確認の一覧で、invalid 扱いにはしない。
    # 対象は decision／checkpoint／signing_enforcement と、signed_at を
    # 持つ emotion（抑制解除）。どちらか読めない記録は列挙しない）
    signed_at_ts_skew = []
    signed_at_late_append = []
    for e in entries:
        if e.get("kind") not in ("decision", "checkpoint", "signing_enforcement", "key_rotation", "emotion"):
            continue
        if e.get("kind") == "emotion" and not e.get("signed_at"):
            continue
        # 台帳側の記録時刻と署名対象の署名時刻
        entry_dt = _parse_time_or_none(e.get("ts"))
        signed_dt = _parse_time_or_none(e.get("signed_at"))
        if entry_dt is None or signed_dt is None:
            continue
        # ずれ（signed_at - ts。正なら signed_at のほうが未来）
        skew = signed_dt - entry_dt
        if skew > SIGNED_AT_FUTURE_TOLERANCE:
            signed_at_ts_skew.append({
                "id": e.get("id"),
                "kind": e.get("kind"),
                "ts": e.get("ts"),
                "signed_at": e.get("signed_at"),
                "skew_seconds": skew.total_seconds(),
            })
            continue
        # 過去向き：有効期限が読めて、追記までの遅れが有効期間の
        # 半分、または絶対値の上限（承認24時間・解除1時間）の
        # どちらかを超えるものだけ列挙する（expires_at の無い
        # checkpoint／signing_enforcement は対象外）
        expires_dt = _parse_time_or_none(e.get("expires_at"))
        if expires_dt is None or expires_dt <= signed_dt:
            continue
        # 有効期間と、署名から追記までの遅れ
        validity = expires_dt - signed_dt
        delay = entry_dt - signed_dt
        # 絶対値の上限（種類ごとに決まる。無い種類は半分の基準のみ）
        absolute = LATE_APPEND_ABSOLUTE_DELAY.get(e.get("kind"))
        if delay > validity / 2 or (absolute is not None and delay > absolute):
            signed_at_late_append.append({
                "id": e.get("id"),
                "kind": e.get("kind"),
                "ts": e.get("ts"),
                "signed_at": e.get("signed_at"),
                "expires_at": e.get("expires_at"),
                "delay_seconds": delay.total_seconds(),
                "validity_seconds": validity.total_seconds(),
            })

    # ⑧id が重複した記録の一覧（正規の経路では id は uuid4 で一意。
    # 重複は台帳への直接追記でしか起きないため異常として出す。
    # 同じ id の古い記録の位置で署名検証される経路は at_index で
    # 塞いだが、重複自体も監査で見えるようにする。
    # 2026-12-13 レビュアー役エージェントコード照合 高）
    # id ごとの出現位置と kind の一覧
    positions_by_id = {}
    for i, e in enumerate(entries):
        if e.get("id") is not None:
            positions_by_id.setdefault(e.get("id"), []).append(
                {"index": i, "kind": e.get("kind")}
            )
    duplicate_entry_ids = [
        {"id": entry_id, "occurrences": occurrences}
        for entry_id, occurrences in positions_by_id.items()
        if len(occurrences) > 1
    ]

    # 根を切り替えた enforcement（escape hatch）の署名状態を併記する
    # （_key_chain は署名を検証せず根の切り替えとして受け付けるため、
    # 署名の無いゴミ記録による切り替えと本物の escape hatch を
    # 見分けられるようにする。2026-12-13 レビュアー役エージェントコード照合 小）
    # enforcement id から署名状態への対応
    enforcement_status_by_id = {
        item["id"]: item["signature"] for item in signing_enforcements
    }
    key_root_changes = [
        {
            **change,
            "signature": enforcement_status_by_id.get(change["id"], "unverifiable"),
        }
        for change in key_chain["root_changes"]
    ]

    return {
        "keyring": {
            "configured": keyring["configured"],
            "consistent": keyring["consistent"],
            "fingerprint": keyring["fingerprint"],
            # 3か所の出所が存在するか（欠けた出所を監査で名指しできるように）
            "sources_present": {
                name: source is not None
                for name, source in keyring.get("sources", {}).items()
            },
            "enforced": enforced,
            "downgrade_detected": downgrade_detected,
            "enforcement_fingerprint_mismatch": enforcement_fingerprint_mismatch,
            # 鍵ローテーション連鎖の先頭と、旧鍵紛失時の escape hatch 検出
            "key_chain_head_fingerprint": key_chain["head_fingerprint"],
            "key_rotation_escape_hatch": key_chain["escape_hatch"],
            # 根が変わった記録（escape hatch）の一覧。承認待ち画面 の
            # 即時警告（signing_alerts）と同じ材料を監査にも残す
            "key_root_changes": key_root_changes,
            "invalid_key_rotation_ids": key_chain["invalid_rotation_ids"],
        },
        # id が重複した記録（直接追記の疑い。正規経路では起きない）
        "duplicate_entry_ids": duplicate_entry_ids,
        # 鍵ローテーション記録の検証結果（invalid は要確認。escape hatch が
        # True のときは、連鎖の切れた enforcement が本人の操作か人間が確認する）
        "key_rotations": [
            {
                "id": e.get("id"),
                "old_fingerprint": e.get("old_fingerprint"),
                "new_fingerprint": e.get("new_fingerprint"),
                "signature": key_chain["rotation_status"].get(e.get("id"), "invalid"),
            }
            for e in _rotation_entries(entries)
        ],
        "key_rotations_invalid": [
            e.get("id") for e in _rotation_entries(entries)
            if key_chain["rotation_status"].get(e.get("id")) == "invalid"
        ],
        "signing_enforcements": signing_enforcements,
        "signing_enforcements_invalid": [
            s for s in signing_enforcements if s["signature"] == "invalid"
        ],
        # 検証できなかった分は invalid と分けて出す（道具の故障・時間切れ等）
        "signing_enforcements_unverifiable": [
            s for s in signing_enforcements if s["signature"] == "unverifiable"
        ],
        "checkpoints": checkpoints,
        "checkpoints_invalid": [c for c in checkpoints if c["signature"] == "invalid"],
        "checkpoints_unverifiable": [
            c for c in checkpoints if c["signature"] == "unverifiable"
        ],
        "w_updates_unsigned_approval": [
            w for w in w_updates if w["approval_signature"] == "unsigned"
        ],
        "w_updates_invalid_signature": [
            w for w in w_updates if w["approval_signature"] == "invalid"
        ],
        "w_updates_unverifiable_signature": [
            w for w in w_updates if w["approval_signature"] == "unverifiable"
        ],
        # 期限切れは署名不一致（invalid）と分けて出す（原因追跡用）
        "w_updates_expired_signature": [
            w for w in w_updates if w["approval_signature"] == "expired"
        ],
        "net_changes": net_changes,
        "w_updates": w_updates,
        "w_updates_without_approval": [w for w in w_updates if not w["approved"]],
        "w_updates_legacy": [w for w in w_updates if w["legacy"]],
        "w_updates_with_bad_proposal_hash": [w for w in w_updates if w["proposal_hash_ok"] is False],
        "w_updates_without_proposal_hash": [w for w in w_updates if w["proposal_hash_ok"] is None],
        "w_updates_with_legacy_proposal_hash": [w for w in w_updates if w["proposal_hash_legacy"]],
        "decisions_with_missing_ledger_ref": [
            e for e in entries
            if e.get("kind") == "decision"
            and e.get("ref_scope") == "ledger"
            and not any(
                p.get("id") == e.get("ref") and p.get("kind") in ledger.DECISION_REF_KINDS
                for p in entries
            )
        ],
        "w_updates_with_bad_eta": [w for w in w_updates if not w["eta_ok"]],
        "night_missed_approvals_total": missed_total,
        "night_reports": len(night_reports),
        "night_reports_with_invalid_missed_approvals": invalid_missed,
        "suppression_releases": suppression_releases,
        "suppression_releases_unverifiable": [
            r for r in suppression_releases if r["signature"] == "unverifiable"
        ],
        "suppression_id_updates": suppression_id_updates,
        "suppression_id_update_details": suppression_id_update_details,
        "signed_at_ts_skew": signed_at_ts_skew,
        "signed_at_late_append": signed_at_late_append,
        # enforcement 記録の後に署名済みチェックポイントがあるか
        # （ラッチを台帳作り直しで消す経路を外アンカーで見つけるため、
        # enforcement 直後のチェックポイントを運用手順とする。無ければ
        # enforcement_without_checkpoint=True で監査に残す）
        "enforcement_without_checkpoint": bool(
            enforcement_indices
            and not any(
                e.get("kind") == "checkpoint"
                for e in entries[max(enforcement_indices) + 1:]
            )
        ),
        # 軸記録の検証結果と現在有効な軸（M18。invalid／unverifiable と
        # 2件目以降の establish は分けて出す）
        "axis_records": axis_records,
        "axis_records_invalid": [a for a in axis_records if a["signature"] == "invalid"],
        "axis_records_unverifiable": [
            a for a in axis_records if a["signature"] == "unverifiable"
        ],
        "axis_duplicate_establish": [
            a for a in axis_records if a["duplicate_establish"]
        ],
        "current_axis": current_axis,
        "ancestors": ancestor_overlap_report(entries),
        # ずれ累積と命令者記録の集計（v6.18）
        "deviation": deviation_accumulation(entries),
        "commander": commander_report(entries),
        "chain": chain,
    }


# 台帳パスから監査材料を作る（entries と chain を同じロックの中で読む。
# 別時点の読み取り結果を混ぜないための入口）
def monthly_audit_path(path) -> dict:
    with ledger.locked(path):
        entries = ledger.list_entries(path)
        chain = ledger.verify_chain(path)
    return monthly_audit(entries, chain=chain, keyring=_keyring_for(path))


# 層1の提案を台帳に1件追記する（kind は "proposal" 固定、設計書 v5 層1）
# 提案には「提案者のモデル系統」を必須属性とする（層3の独立性補正に使う）。
# 状態は知識の状態5値（提案時点は通常 open）
def append_proposal(path, title: str, body: str, /, *, lineage: str, origin: str, state: str = "open", depends_on=(), depth: str = "statement", verifier_ref: str = "", ancestors=None, ancestors_confirmed_by: str = "", expansion=None, **extra) -> dict:
    # 系統と出自は空でない文字列であること
    if not isinstance(lineage, str) or not lineage.strip():
        raise ValueError("lineage must be a non-empty string")
    if not isinstance(origin, str) or not origin.strip():
        raise ValueError("origin must be a non-empty string")

    return ledger.append_knowledge(
        path,
        title,
        body,
        state=state,
        depth=depth,
        verifier_ref=verifier_ref,
        depends_on=list(depends_on),
        origin=origin,
        lineage=lineage,
        ancestors=ancestors,
        ancestors_confirmed_by=ancestors_confirmed_by,
        expansion=expansion,
        **extra,
    )
