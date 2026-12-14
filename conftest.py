# テスト共通設定
# 本番の公開鍵を signing.py に固定した後も、テストは一時台帳で
# 「未設定（移行前）」の挙動を前提に書かれているため、既定では固定を外す。
# 設定済みの挙動を見るテストは、自分の鍵で定数を上書きして使う。
import pytest

import signing


@pytest.fixture(autouse=True)
def _unpin_human_key(monkeypatch):
    # 固定した公開鍵・指紋をテスト中だけ空に戻す
    monkeypatch.setattr(signing, "PINNED_PUBLIC_KEY", "")
    monkeypatch.setattr(signing, "PINNED_FINGERPRINT", "")
