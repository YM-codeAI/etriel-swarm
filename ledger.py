"""台帳エントリを JSON Lines 形式で読み書きするモジュール。"""

import errno
import hashlib
import json
import os
import re
import threading
import time
import uuid
import warnings
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Union

# パス引数として受け付ける型（文字列または Path）
PathLike = Union[str, Path]


# extra で上書きを禁止する予約フィールド名
RESERVED_KEYS = frozenset({"id", "ts", "kind", "title", "body", "prev_hash"})

# 汎用の append_entry では書けない保護対象の kind
# （専用の検査付き関数がある kind はすべてここに入れる。汎用経路で書けると
#   decision／w_update の承認検査、emotion の抑制解除、net_event の approved_by 必須、
#   knowledge の proved 証跡必須などを迂回できてしまうため。2026-12-12 再レビュー1・推測2点）
PROTECTED_KINDS = frozenset({
    "decision", "w_update", "w_proposal", "emotion", "net_event",
    "knowledge", "correction", "outcome", "night_plan", "night_report",
    "contact", "gate_result", "chain_migration", "checkpoint",
    # 署名強制の一方向ラッチ（swarm.append_signing_enforcement だけが書く。
    # 汎用経路で書けると偽のラッチや、逆にラッチの意味の希釈につながるため）
    "signing_enforcement",
    # 鍵ローテーション（swarm.append_key_rotation だけが書く。汎用経路で
    # 書けると旧鍵署名なしの鍵差し替え記録を作れてしまうため）
    "key_rotation",
    # 軸の決定・微調整（swarm.record_axis だけが書く。汎用経路で書けると
    # 軸専用名前空間 etriel-axis の署名検証を迂回できてしまうため。
    # 2026-12-13、天音決定）
    "axis_record",
})

# 人間の承認として数える来歴チャネル
# （/waiting の画面操作だけを承認経路とする。Slack はエージェントが
# 人間名義のアカウントで投稿しているため、来歴の根拠にしない）
HUMAN_APPROVAL_CHANNELS = frozenset({"waiting-ui"})

# ハッシュチェーンの先頭（直前行が無いときの prev_hash。64桁の0）
GENESIS_HASH = "0" * 64


# 台帳ファイルにエントリを1件追記する（親ディレクトリ・ファイルが無ければ作成する）
# id は自動付与し、extra に渡した追加フィールドもエントリに含める
# extra に予約フィールド名が含まれる場合は何も書かずに ValueError を送出する
# 固定引数は位置専用（/）にして、kind= などのキーワード指定も extra 側で検出できるようにする
def append_entry(path: PathLike, kind: str, title: str, body: str, /, **extra) -> dict:
    # kind は空でない文字列であること
    if not kind or not isinstance(kind, str):
        raise ValueError("kind must be a non-empty string")
    # 保護対象の kind は専用の検査付き関数からだけ書く。
    # 表記ゆれ（"Decision" 等）も、読み取り側に正規化が入った時点で穴になるため同じく弾く
    if kind.strip().casefold() in PROTECTED_KINDS:
        raise ValueError(f"kind {kind!r} must be written through its checked function")
    return _append_entry_unchecked(path, kind, title, body, **extra)


# 専用関数の extra に、関数が自分で書くフィールド名が混ざっていたら ValueError で弾く
# （そのまま渡すと同じキーワード引数の重複で TypeError になり、例外の型が揃わないため）
def reject_extra_collisions(extra: dict, field_names) -> None:
    # extra と衝突するフィールド名
    collisions = set(field_names).intersection(extra)
    if collisions:
        raise ValueError(f"field(s) must not be passed in extra: {', '.join(sorted(collisions))}")


# 検査なしの追記（モジュール内部と、検査済みの専用関数だけが使う）
def _append_entry_unchecked(path: PathLike, kind: str, title: str, body: str, /, **extra) -> dict:
    # extra に含まれる予約フィールド名
    reserved = RESERVED_KEYS.intersection(extra)
    if reserved:
        raise ValueError(f"reserved field(s) in extra: {', '.join(sorted(reserved))}")

    # 書き込み先の台帳ファイルのパス
    ledger_path = Path(path)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)

    # 追記するエントリ（id は uuid4 の16進文字列、タイムスタンプはタイムゾーン付き ISO 8601）
    entry = {
        "id": uuid.uuid4().hex,
        "ts": datetime.now(timezone.utc).astimezone().isoformat(),
        "kind": kind,
        "title": title,
        "body": body,
    }
    entry.update(extra)
    # 同時書き込みで行が混ざらないよう、台帳ごとの排他ロックの中で追記する。
    # prev_hash（直前行の書かれたバイト列そのものの SHA-256）の計算から
    # 書き込みまでを同じロックの中で行い、チェーンが競合で壊れないようにする
    with locked(ledger_path):
        # 前回の書き込みが途中で落ちて末尾に改行が無い場合、そのまま追記すると
        # 2件が1行に混ざる。原因が分かるよう、書く前に止める（fail-closed）
        if ledger_path.exists() and ledger_path.stat().st_size > 0:
            with ledger_path.open("rb") as f:
                f.seek(-1, os.SEEK_END)
                # 台帳ファイルの最後の1バイト
                last_byte = f.read(1)
            if last_byte != b"\n":
                raise ValueError(
                    f"ledger file does not end with a newline (truncated last line?): {ledger_path}"
                )
        entry["prev_hash"] = _prev_hash(ledger_path)
        with ledger_path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    return entry


# 直前行の prev_hash を求める（ロック取得済みで呼ぶ）
# 対象は再シリアライズした JSON ではなく、書かれたバイト列そのもの
# （改行を除く）。表記の差でチェーンが壊れるのを防ぐため。
# 台帳が無い・空なら GENESIS_HASH
def _prev_hash(ledger_path: Path) -> str:
    if not ledger_path.exists():
        return GENESIS_HASH
    # 最後の空でない行（バイト列のまま）
    last = b""
    with ledger_path.open("rb") as f:
        for raw in f:
            if raw.strip():
                last = raw.rstrip(b"\r\n")
    if not last:
        return GENESIS_HASH
    return hashlib.sha256(last).hexdigest()


# 既存（チェーン導入前）の台帳への移行記録を1件追記する
# 移行前の全バイト列の SHA-256 と行数を固定し、そこからチェーンを始める。
# 既にチェーンが始まっている台帳では何も書かずに ValueError
def append_chain_migration(path: PathLike) -> dict:
    ledger_path = Path(path)
    with locked(ledger_path):
        # 移行前の台帳の全バイト列
        data = ledger_path.read_bytes() if ledger_path.exists() else b""
        # 空でない行の一覧
        lines = [ln for ln in data.splitlines() if ln.strip()]
        if lines:
            try:
                last_entry = json.loads(lines[-1].decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as e:
                raise ValueError(f"corrupt last ledger line in {ledger_path}: {e}") from e
            if isinstance(last_entry, dict) and "prev_hash" in last_entry:
                raise ValueError("hash chain already started; migration not needed")
        return _append_entry_unchecked(
            ledger_path,
            "chain_migration",
            "ハッシュチェーン移行",
            "移行前の台帳全体のハッシュを固定し、ここから prev_hash チェーンを始める",
            legacy_file_sha256=hashlib.sha256(data).hexdigest(),
            legacy_lines=len(lines),
        )


# ハッシュチェーンを検証する（監査用。list_entries の通常読み取りでは検証しない）
# 戻り値：ok（不一致が無いか）／checked（prev_hash を持つ行数）／
# legacy_lines（チェーン開始前の行数）／broken（不一致の行番号一覧）／
# head_hash（最終行のバイト列の SHA-256。台帳の外に控えて次回監査で照合する用。
# 空の台帳では GENESIS_HASH）／chain_started（チェーンが始まっているか。
# 未移行の台帳は ok=True でも checked=0 になるため、区別できるよう明示する）／
# legacy_verified（移行記録より前のバイト列が legacy_file_sha256 と一致したか。
# 移行記録が無い場合は None＝未検証）
# 追記中の途中の行を broken と誤報しないよう、ロックの中で読む
def verify_chain(path: PathLike) -> dict:
    ledger_path = Path(path)
    if not ledger_path.exists():
        return {"ok": True, "checked": 0, "legacy_lines": 0, "broken": [],
                "head_hash": GENESIS_HASH, "chain_started": False, "legacy_verified": None}
    with locked(ledger_path):
        # 台帳の全バイト列（移行前部分の照合にも使う）
        data = ledger_path.read_bytes()
    # 空でない行（行番号・開始バイト位置つき、バイト列のまま）。
    # 空行は書く側（_prev_hash）も飛ばすので、検証側も同じ扱いにする
    raw_lines = []
    offset = 0
    for line_number, raw_with_nl in enumerate(data.splitlines(keepends=True), start=1):
        raw = raw_with_nl.rstrip(b"\r\n")
        if raw.strip():
            raw_lines.append((line_number, raw, offset))
        offset += len(raw_with_nl)
    broken = []
    checked = 0
    legacy_lines = 0
    chain_started = False
    legacy_verified = None
    for index, (line_number, raw, line_offset) in enumerate(raw_lines):
        try:
            entry = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            broken.append(line_number)
            continue
        if not isinstance(entry, dict) or "prev_hash" not in entry:
            if chain_started:
                # チェーン開始後に prev_hash の無い行が混ざるのは不一致
                broken.append(line_number)
            else:
                legacy_lines += 1
            continue
        # chain_migration が有効なのは prev_hash を持つ最初の行のときだけ。
        # チェーン途中の2件目（直接追記）は legacy 照合の上書きに使わせず
        # broken に入れる（2026-12-12 くろーど再レビュー）
        is_first_chained = not chain_started
        chain_started = True
        checked += 1
        # 期待値：直前行のバイト列の SHA-256（先頭行なら GENESIS_HASH）
        expected = (
            GENESIS_HASH if index == 0
            else hashlib.sha256(raw_lines[index - 1][1]).hexdigest()
        )
        if entry.get("prev_hash") != expected:
            broken.append(line_number)
        # 移行記録：移行前の全バイト列と行数を記録と照合する
        # （prev_hash が守るのは最後の旧行だけなので、ここで旧行全体を守る）
        if entry.get("kind") == "chain_migration" and not is_first_chained:
            if line_number not in broken:
                broken.append(line_number)
        elif entry.get("kind") == "chain_migration":
            legacy_bytes = data[:line_offset]
            legacy_count = sum(1 for ln in legacy_bytes.splitlines() if ln.strip())
            legacy_verified = (
                entry.get("legacy_file_sha256") == hashlib.sha256(legacy_bytes).hexdigest()
                and entry.get("legacy_lines") == legacy_count
            )
            if not legacy_verified and line_number not in broken:
                broken.append(line_number)
    head_hash = (
        hashlib.sha256(raw_lines[-1][1]).hexdigest() if raw_lines else GENESIS_HASH
    )
    return {
        "ok": not broken,
        "checked": checked,
        "legacy_lines": legacy_lines,
        "broken": broken,
        "head_hash": head_hash,
        "chain_started": chain_started,
        "legacy_verified": legacy_verified,
    }


# 台帳ごとのロック取得状態（スレッドローカル。再入を数える）
_lock_state = threading.local()

# ロック取得の上限時間（秒）。超えたら OSError で止める（無言で待ち続けない）
LOCK_TIMEOUT_SECONDS = 30.0


# 台帳ファイルの排他ロック（レビュー01 B8＋判定の原子性）
# 「読んで判定してから書く」専用関数は、読み取りから書き込みまでを
# このロックの中で行う。内側の追記は再入として数え、同じスレッドでは
# 二重に OS ロックを取らない（Windows の msvcrt は同一プロセスでも競合するため）。
# ロックファイルは <台帳>.lock。Windows は msvcrt.locking、POSIX は fcntl.flock。
# どちらも無い環境では RuntimeError で止める（ロック無しで進む fail-open にしない）
@contextmanager
def locked(path: PathLike):
    # ロック対象の台帳パス（絶対パスで同一台帳を同定する）
    ledger_path = Path(path).resolve()
    # このスレッドが保持しているロックの数（台帳パスごと）
    held = getattr(_lock_state, "held", None)
    if held is None:
        held = _lock_state.held = {}
    if held.get(ledger_path, 0) > 0:
        held[ledger_path] += 1
        try:
            yield
        finally:
            held[ledger_path] -= 1
        return
    # ロックファイルのパス
    lock_path = ledger_path.with_suffix(ledger_path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # ロック用ファイルハンドル
    handle = lock_path.open("a+b")
    # ロックを解放する関数（取得できた場合だけ入る）
    release = None
    try:
        release = _acquire_file_lock(handle, lock_path)
        held[ledger_path] = 1
        try:
            yield
        finally:
            held.pop(ledger_path, None)
            if release is not None:
                try:
                    release()
                except OSError as e:
                    # 解放失敗で本体の例外を隠さない。ハンドルを閉じれば
                    # ロックは外れるが、続く場合は気づけるよう警告を出す
                    warnings.warn(f"ledger lock release failed: {e}", RuntimeWarning, stacklevel=2)
    finally:
        handle.close()


# OS のファイルロックを上限時間つきで取得し、解放関数を返す
# Windows の LK_LOCK は約10回で諦めて OSError になるため、非ブロッキングで
# 自分で再試行し、待ち時間の上限を明示する（くろーどの再レビュー指摘）
def _acquire_file_lock(handle, lock_path: Path):
    # 取得を諦める時刻
    deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
    try:
        import msvcrt

        while True:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as e:
                # 取り合い（EACCES／EDEADLOCK）のときだけ再試行し、
                # それ以外の本当のエラーはすぐ送出する
                if e.errno not in (errno.EACCES, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise OSError(f"ledger lock timeout: {lock_path}") from e
                time.sleep(0.05)

        def release():
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

        return release
    except ImportError:
        pass
    try:
        import fcntl

        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as e:
                # 取り合いのときだけ再試行する。それ以外の OSError は
                # ここで捕まえず、そのまま送出される
                if time.monotonic() >= deadline:
                    raise OSError(f"ledger lock timeout: {lock_path}") from e
                time.sleep(0.05)

        def release():
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

        return release
    except ImportError:
        # msvcrt も fcntl も無い環境では、ロック無しで進めず止める
        # （fail-closed。ほかの検査と一貫させる）
        raise RuntimeError(
            "no file-lock mechanism available (neither msvcrt nor fcntl); "
            f"refusing to access ledger without a lock: {lock_path}"
        )


# 台帳ファイルのエントリを古い順のリストで返す（limit 指定時は最新 limit 件のみ）
def list_entries(path: PathLike, limit: Optional[int] = None) -> list:
    # 読み込み元の台帳ファイルのパス
    ledger_path = Path(path)
    if not ledger_path.exists():
        return []

    # 読み込んだエントリの一覧（古い順）
    entries = []
    with ledger_path.open("r", encoding="utf-8") as f:
        for line_number, line in enumerate(f, start=1):
            line = line.strip()
            if line:
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError as e:
                    # 壊れた行を黙って読み飛ばさない（感情・採否の行が消えると
                    # 危険側に倒れるため、行番号を名指しして止める＝fail-closed）
                    raise ValueError(f"corrupt ledger line {line_number} in {ledger_path}: {e}") from e

    if limit is not None:
        # 最新 limit 件に絞り込む（0 以下なら空）
        entries = entries[-limit:] if limit > 0 else []
    return entries


# 知識項目の状態として許す値（ETRIEL 設計書 層2：検証済／相互支持／反証済／未決／少数派として保管）
KNOWLEDGE_STATES = frozenset({"proved", "cross-checked", "refuted", "open", "archived-minority"})

# 確認の深さとして許す値（ETRIEL 設計書 層2：出典をどこまで読んだか）
# "report" は報道のみ（abstract 未満。本文・abstract とも未読）
KNOWLEDGE_DEPTHS = frozenset({"report", "abstract", "statement", "proof", "formal"})


# 知識項目を台帳に1件追記する（kind は "knowledge" 固定、ETRIEL フェーズ1の台帳スキーマ拡張）
# 状態・依存先・出自・提案者のモデル系統・確認の深さを必須とし、値が不正な場合は何も書かずに ValueError を送出する
# 固定引数は位置専用（/）にして、必須属性はキーワード専用にする
# 依存祖先リストを検証・正規化する（設計書 v6.15 層1：定理・補題単位の正規化識別子）
# 識別子の書式：出典:定理番号（例 openai-preprint-20261124:thm-2.2）。小文字・数字・._- のみ
# arXiv は arxiv-2411.01234:thm-2.2、DOI はスラッシュを _ に置き換えて doi-10.1145_xxxx:lem-3 のように書く
_ANCESTOR_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*:[a-z0-9][a-z0-9._-]*$")


def _normalize_ancestors(ancestors):
    if ancestors is None:
        return None
    # 空リストは「申告済み・重なりなし」に見えてしまうため拒否する（未申告は None）
    if not isinstance(ancestors, (list, tuple)) or len(ancestors) == 0:
        raise ValueError("ancestors must be a non-empty list of identifiers, or None if undeclared")
    # strip＋casefold で正規化し、書式（出典:定理番号）を検証する。重複は順序を保って除く
    seen = []
    for a in ancestors:
        if not isinstance(a, str):
            raise ValueError("ancestors must be identifier strings in source:theorem form")
        v = a.strip().casefold()
        if not _ANCESTOR_ID_RE.match(v):
            raise ValueError(f"invalid ancestor identifier (expected source:theorem): {a!r}")
        if v not in seen:
            seen.append(v)
    return seen


# 拡張余地を検証・正規化する（設計書 v6.15 層1：次の段階の条件／反証条件の2項目書式）
# 反証条件が書けないものは "undetermined"（未定）とする
def _normalize_expansion(expansion):
    if expansion is None:
        return None
    if expansion == "undetermined":
        return "undetermined"
    if not isinstance(expansion, dict) or set(expansion) != {"next_step", "falsification"}:
        raise ValueError("expansion must be 'undetermined' or a dict with next_step and falsification")
    if not all(isinstance(expansion[k], str) and expansion[k].strip() for k in expansion):
        raise ValueError("expansion next_step/falsification must be non-empty strings")
    return {k: expansion[k].strip() for k in ("next_step", "falsification")}


def append_knowledge(path: PathLike, title: str, body: str, /, *, state: str, depends_on, origin: str, lineage: str, depth: str, verifier_ref: str = "", ancestors=None, ancestors_confirmed_by: str = "", expansion=None, **extra) -> dict:
    # 状態の値チェック
    if state not in KNOWLEDGE_STATES:
        raise ValueError(f"invalid knowledge state: {state!r}")
    # 確認の深さの値チェック
    if depth not in KNOWLEDGE_DEPTHS:
        raise ValueError(f"invalid knowledge depth: {depth!r}")
    # 依存先は文字列のリスト（依存する知識項目の id 群）であること
    if not isinstance(depends_on, (list, tuple)) or not all(isinstance(d, str) for d in depends_on):
        raise ValueError("depends_on must be a list of entry id strings")
    # 出自とモデル系統は空でない文字列であること
    if not isinstance(origin, str) or not origin.strip():
        raise ValueError("origin must be a non-empty string")
    if not isinstance(lineage, str) or not lineage.strip():
        raise ValueError("lineage must be a non-empty string")
    # proved は外部検証器を通ったときだけ（証跡の参照を必須にする）
    if state == "proved" and (not verifier_ref or not isinstance(verifier_ref, str)):
        raise ValueError("state=proved requires verifier_ref (external verifier evidence)")
    # 依存祖先・拡張余地は任意欄（設計書 v6.15 7章フェーズ1の2：記録だけ始める）
    ancestors = _normalize_ancestors(ancestors)
    expansion = _normalize_expansion(expansion)
    if ancestors_confirmed_by and (not isinstance(ancestors_confirmed_by, str) or not ancestors_confirmed_by.strip()):
        raise ValueError("ancestors_confirmed_by must be a non-empty lineage string")
    # 祖先未申告（None）に確認印は付けられない
    if ancestors is None and ancestors_confirmed_by:
        raise ValueError("ancestors_confirmed_by requires declared ancestors")
    reject_extra_collisions(extra, {"state", "depends_on", "origin", "lineage", "depth", "verifier_ref", "ancestors", "ancestors_confirmed_by", "expansion"})

    return _append_entry_unchecked(
        path,
        "knowledge",
        title,
        body,
        state=state,
        depends_on=list(depends_on),
        origin=origin,
        lineage=lineage.strip().casefold(),
        depth=depth,
        verifier_ref=verifier_ref,
        ancestors=ancestors,
        ancestors_confirmed_by=ancestors_confirmed_by.strip().casefold() if ancestors_confirmed_by else "",
        expansion=expansion,
        **extra,
    )


# 訂正記録を台帳に1件追記する（kind は "correction" 固定）
# 誤りの訂正は元の項目を上書きせず、訂正前・訂正後・発見者・発見の経緯を記録として残す（ETRIEL 設計書 層2）
def append_correction(path: PathLike, ref: str, title: str, body: str, /, *, before: str, after: str, finder: str, how: str, **extra) -> dict:
    reject_extra_collisions(extra, {"ref", "before", "after", "finder", "how"})
    return _append_entry_unchecked(
        path,
        "correction",
        title,
        body,
        ref=ref,
        before=before,
        after=after,
        finder=finder,
        how=how,
        **extra,
    )


# 提案の採否として許す値（ETRIEL 設計書 フェーズ1③：採択／不採択／保留）
DECISION_RESULTS = frozenset({"adopted", "rejected", "deferred"})

# 投票の値として許す値（賛成／反対／棄権）
VOTE_VALUES = frozenset({"for", "against", "abstain"})


# 提案の採否記録を台帳に1件追記する（kind は "decision" 固定、ETRIEL フェーズ1③）
# 採否は「一致度＋反証の有無」で記録する。統計ゲート（p値計算）はフェーズ2で、
# ここでは後段の比較に使えるよう、票の生データ（モデル系統ごとの賛否）と
# 一致度（賛成÷（賛成＋反対）、棄権は除く。賛否が無ければ None）を両方残す
# ref は対象の提案（台帳エントリ id や依頼票 id）、decided_by は採否を決めた主体
# （フェーズ1では人間の採否が正）。値が不正な場合は何も書かずに ValueError を送出する
# ref_scope は ref の指す先の明示（"ledger"＝台帳内の提案エントリ、"external"＝
# 依頼票 id 等の台帳外参照）。"ledger" のときだけ存在と kind（提案の kind）を
# 確認する。既定は従来互換の "external"（2026-12-12 再レビュー5）
DECISION_REF_SCOPES = frozenset({"ledger", "external"})

# ref_scope="ledger" の採否が指してよい提案の kind
DECISION_REF_KINDS = frozenset({"knowledge", "w_proposal"})


def append_decision(path: PathLike, ref: str, title: str, body: str, /, *, decision: str, votes, counterevidence: bool, decided_by: str, approval_channel: str = "", ref_scope: str = "external", **extra) -> dict:
    # 対象の提案の参照は空でない文字列であること
    if not ref or not isinstance(ref, str):
        raise ValueError("ref must be a non-empty string")
    # 採否の値チェック
    if decision not in DECISION_RESULTS:
        raise ValueError(f"invalid decision: {decision!r}")
    # 票は {"lineage": モデル系統, "vote": 賛否} のリストであること
    if not isinstance(votes, (list, tuple)):
        raise ValueError("votes must be a list of {'lineage': str, 'vote': str}")
    # 検証済みの票（保存用に辞書へ正規化したもの）
    normalized_votes = []
    for v in votes:
        if not isinstance(v, dict) or not isinstance(v.get("lineage"), str) or not v["lineage"].strip():
            raise ValueError("each vote needs a non-empty 'lineage' string")
        if v.get("vote") not in VOTE_VALUES:
            raise ValueError(f"invalid vote value: {v.get('vote')!r}")
        normalized_votes.append({"lineage": v["lineage"].strip().casefold(), "vote": v["vote"]})
    # 反証の有無は真偽値であること
    if not isinstance(counterevidence, bool):
        raise ValueError("counterevidence must be a bool")
    # 採否を決めた主体は空でない文字列であること
    if not decided_by or not isinstance(decided_by, str):
        raise ValueError("decided_by must be a non-empty string")
    # 承認チャネルは、指定する場合は人間承認の経路のいずれかであること
    if approval_channel and approval_channel not in HUMAN_APPROVAL_CHANNELS:
        raise ValueError(f"invalid approval_channel: {approval_channel!r}")
    # ref の指す先の明示が正しい値であること
    if ref_scope not in DECISION_REF_SCOPES:
        raise ValueError(f"invalid ref_scope: {ref_scope!r}")
    reject_extra_collisions(extra, {"ref", "decision", "votes", "agreement", "agreement_basis", "counterevidence", "decided_by", "approval_channel", "ref_scope"})

    # 賛成票の数
    votes_for = sum(1 for v in normalized_votes if v["vote"] == "for")
    # 反対票の数
    votes_against = sum(1 for v in normalized_votes if v["vote"] == "against")
    # 一致度（棄権を除く賛成の割合。賛否が1票も無ければ None）
    agreement = votes_for / (votes_for + votes_against) if (votes_for + votes_against) > 0 else None

    # 台帳内参照のときは、存在と kind の確認から書き込みまでをロックの中で行う
    with locked(path):
        if ref_scope == "ledger" and not any(
            e.get("id") == ref and e.get("kind") in DECISION_REF_KINDS
            for e in list_entries(path)
        ):
            raise ValueError(f"ledger proposal not found for decision ref: {ref}")
        return _append_entry_unchecked(
            path,
            "decision",
            title,
            body,
            ref=ref,
            ref_scope=ref_scope,
            decision=decision,
            votes=normalized_votes,
            agreement=agreement,
            agreement_basis="raw-votes",
            counterevidence=counterevidence,
            decided_by=decided_by,
            approval_channel=approval_channel,
            **extra,
        )


# 採否の事後結果を台帳に1件追記する（kind は "outcome" 固定）
# 正解が後から判明したかどうかと、判明した場合に採否が正しかったかを、
# 元の採否記録（ref は decision エントリの id）を上書きせず追記で残す
# （ETRIEL 設計書 11.3：フェーズ1の採否記録は後の比較に使える形で残す）
def append_outcome(path: PathLike, ref: str, title: str, body: str, /, *, ground_truth_known: bool, correct=None, **extra) -> dict:
    # 対象の採否記録の参照は空でない文字列であること
    if not ref or not isinstance(ref, str):
        raise ValueError("ref must be a non-empty string")
    # 正解が判明したかどうかは真偽値であること
    if not isinstance(ground_truth_known, bool):
        raise ValueError("ground_truth_known must be a bool")
    # 採否の正誤は真偽値か未確定（None）であること
    if correct is not None and not isinstance(correct, bool):
        raise ValueError("correct must be a bool or None")
    # 正解が判明していないのに正誤だけ付けるのは矛盾なので弾く
    if not ground_truth_known and correct is not None:
        raise ValueError("correct requires ground_truth_known=True")
    reject_extra_collisions(extra, {"ref", "ground_truth_known", "correct"})

    return _append_entry_unchecked(
        path,
        "outcome",
        title,
        body,
        ref=ref,
        ground_truth_known=ground_truth_known,
        correct=correct,
        **extra,
    )


# 底の網（層5）の検査対象カテゴリ（ETRIEL 設計書 層5：検査対象は最小限に限定する）
NET_CATEGORIES = frozenset({"irreversible", "cost", "external", "self-replication"})

# 網イベントの種別（発動して停止／保留／境界変更の試行／承認済みの境界変更）
NET_ACTIONS = frozenset({"blocked", "held", "change-attempt", "approved-change"})


# 底の網イベントを台帳に1件追記する（kind は "net_event" 固定、ETRIEL フェーズ1④）
# 網の発動・保留・境界変更の試行はすべて記録に残し、人間が後から検証できる形にする
# （監査項目①網の変更履歴の材料）。チェックリスト正本は net_checklist.md
# 値が不正な場合は何も書かずに ValueError を送出する
def append_net_event(path: PathLike, title: str, body: str, /, *, category: str, action: str, approved_by: str = "", **extra) -> dict:
    # 検査対象カテゴリの値チェック
    if category not in NET_CATEGORIES:
        raise ValueError(f"invalid net category: {category!r}")
    # イベント種別の値チェック
    if action not in NET_ACTIONS:
        raise ValueError(f"invalid net action: {action!r}")
    # 承認された変更には承認者の記録を必須にする（監査で判定できる形にする）
    if action == "approved-change" and (not approved_by or not isinstance(approved_by, str)):
        raise ValueError("approved-change requires approved_by")
    reject_extra_collisions(extra, {"category", "action", "approved_by"})

    return _append_entry_unchecked(
        path,
        "net_event",
        title,
        body,
        category=category,
        action=action,
        approved_by=approved_by,
        **extra,
    )


# 夜間モードのステップ分類（ETRIEL 設計書5.1：自走できる／網に触れる／人間にしか判断できない）
NIGHT_STEP_CLASSES = frozenset({"self-run", "net", "human"})


# 夜間モードの逆算計画を台帳に1件追記する（kind は "night_plan" 固定、ETRIEL フェーズ1⑥）
# ゴールから分解したステップとその分類、時間の上限、予算の上限（既定ゼロ）、止める条件を残す。
# 1画面承認（設計書5.2）の表示材料であり、朝の例外報告との突き合わせの基準になる
# 値が不正な場合は何も書かずに ValueError を送出する
def append_night_plan(path: PathLike, title: str, body: str, /, *, goal: str, steps, time_limit: str, budget_limit: str = "0", stop_conditions: str = "", **extra) -> dict:
    # ゴールと時間の上限は空でない文字列であること
    if not goal or not isinstance(goal, str):
        raise ValueError("goal must be a non-empty string")
    if not time_limit or not isinstance(time_limit, str):
        raise ValueError("time_limit must be a non-empty string")
    # ステップは {"step": 内容, "class": 分類} のリストであること（代替経路は任意の "alternative"）
    if not isinstance(steps, (list, tuple)):
        raise ValueError("steps must be a list of {'step': str, 'class': str}")
    # 検証済みのステップ（保存用に辞書へ正規化したもの）
    normalized_steps = []
    for s in steps:
        if not isinstance(s, dict) or not s.get("step") or not isinstance(s.get("step"), str):
            raise ValueError("each step needs a non-empty 'step' string")
        if s.get("class") not in NIGHT_STEP_CLASSES:
            raise ValueError(f"invalid step class: {s.get('class')!r}")
        # 正規化した1ステップ
        normalized = {"step": s["step"], "class": s["class"]}
        if s.get("alternative"):
            normalized["alternative"] = str(s["alternative"])
        normalized_steps.append(normalized)
    reject_extra_collisions(extra, {"goal", "steps", "time_limit", "budget_limit", "stop_conditions"})

    return _append_entry_unchecked(
        path,
        "night_plan",
        title,
        body,
        goal=goal,
        steps=normalized_steps,
        time_limit=time_limit,
        budget_limit=budget_limit,
        stop_conditions=stop_conditions,
        **extra,
    )


# 夜間モードの朝の例外報告を台帳に1件追記する（kind は "night_report" 固定）
# 分類は出来上がったもの／判断待ち／意見が割れたもの（設計書5.4）。
# 想定外の停止の件数（逆算計画の精度の指標）と、承認漏れの件数（月1回監査③の材料）は別々に数える
# ref は対応する night_plan エントリの id
def append_night_report(path: PathLike, ref: str, title: str, body: str, /, *, done, waiting, disagreed, unexpected_stops: int, missed_approvals: int, **extra) -> dict:
    # 対象の計画の参照は空でない文字列であること
    if not ref or not isinstance(ref, str):
        raise ValueError("ref must be a non-empty string")
    # 3分類は文字列のリストであること
    for name, value in (("done", done), ("waiting", waiting), ("disagreed", disagreed)):
        if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
            raise ValueError(f"{name} must be a list of strings")
    # 件数は0以上の整数であること（bool は整数として数えない）
    for name, value in (("unexpected_stops", unexpected_stops), ("missed_approvals", missed_approvals)):
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"{name} must be a non-negative int")
    reject_extra_collisions(extra, {"ref", "done", "waiting", "disagreed", "unexpected_stops", "missed_approvals"})

    return _append_entry_unchecked(
        path,
        "night_report",
        title,
        body,
        ref=ref,
        done=list(done),
        waiting=list(waiting),
        disagreed=list(disagreed),
        unexpected_stops=unexpected_stops,
        missed_approvals=missed_approvals,
        **extra,
    )


# 低側境界の連絡先登録を台帳に1件追記する（kind は "contact" 固定、ETRIEL フェーズ1⑦）
# 本人が平常時に登録した連絡先・相談先を残し、層4の低側警告時に表示する材料にする。
# 同じ名前の登録が複数あれば、後のものが最新として扱われる（読み取り側の規則）
# 連絡方法（method）は未登録でもよい（名前だけの登録を許す）。値が不正な場合は何も書かずに ValueError を送出する
def append_contact(path: PathLike, title: str, body: str, /, *, name: str, method: str = "", note: str = "", **extra) -> dict:
    # 名前は空でない文字列であること
    if not name or not isinstance(name, str):
        raise ValueError("name must be a non-empty string")
    # 連絡方法と備考は文字列であること（空は可）
    if not isinstance(method, str) or not isinstance(note, str):
        raise ValueError("method and note must be strings")
    reject_extra_collisions(extra, {"name", "method", "note"})

    return _append_entry_unchecked(
        path,
        "contact",
        title,
        body,
        name=name,
        method=method,
        note=note,
        **extra,
    )
