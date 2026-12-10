# -*- coding: utf-8 -*-
"""T-0756 验收：单文件 client（离线单测，不碰网络）。

判据（卡面）：
  * 密钥/事件/帧这些底层正确（与仓库内独立实现交叉验证）；
  * `list --offline --fixture` 能按 needs 过滤；
  * 配置写 0600、缺密钥退出码 2；
  * `submit` 在 verify 失败时**不推送**（退出码 4）。
"""

import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))

import hiveteam as hv  # noqa: E402


# --------------------------------------------------------------------------- #
# 密码学：与 comms.keys 交叉验证
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("secret", ["11" * 32, "22" * 32, "0f" * 32, "abcdef" * 10 + "abcd"])
def test_pubkey_matches_comms_implementation(secret):
    from comms import keys as comms_keys

    assert hv.xonly_pubkey(secret) == comms_keys.pubkey_from_secret(secret)


def test_sign_verify_roundtrip():
    secret = "33" * 32
    msg = bytes(range(32))
    sig = hv.schnorr_sign(secret, msg)
    assert len(sig) == 128
    assert hv.schnorr_verify(hv.xonly_pubkey(secret), msg, bytes.fromhex(sig))


def test_verify_rejects_tampered_message():
    secret = "44" * 32
    sig = hv.schnorr_sign(secret, b"\x00" * 32)
    assert not hv.schnorr_verify(hv.xonly_pubkey(secret), b"\x01" * 32, bytes.fromhex(sig))


def test_secret_to_hex_accepts_nsec():
    secret = "55" * 32
    data = hv._convertbits(bytes.fromhex(secret), 8, 5)
    values = hv._bech32_hrp_expand("nsec") + data
    polymod = hv._bech32_polymod(values + [0] * 6) ^ 1
    checksum = [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]
    nsec = "nsec1" + "".join(hv.BECH32[d] for d in data + checksum)
    assert hv.secret_to_hex(nsec) == secret


def test_npub_roundtrip():
    pubkey = hv.xonly_pubkey("66" * 32)
    npub = hv.npub_encode(pubkey)
    assert npub.startswith("npub1")
    assert hv.npub_decode(npub) == pubkey


# --------------------------------------------------------------------------- #
# 事件与帧
# --------------------------------------------------------------------------- #
def test_event_id_and_sig_shape():
    event = hv.make_event("77" * 32, 9, [["h", "uuid"]], "claim T-0754", created_at=1000)
    assert len(event["id"]) == 64
    assert len(event["sig"]) == 128
    assert hv.schnorr_verify(event["pubkey"], bytes.fromhex(event["id"]), bytes.fromhex(event["sig"]))
    again = hv.make_event("77" * 32, 9, [["h", "uuid"]], "claim T-0754", created_at=1000)
    assert again["id"] == event["id"]


def test_websocket_mask_is_reversible():
    payload = b"hello-nostr"
    key = b"\x01\x02\x03\x04"
    assert hv._mask(hv._mask(payload, key), key) == payload


def test_frame_layout_masked_small():
    frame = hv._frame(0x1, b"hi", mask=True)
    assert frame[0] == 0x81
    assert frame[1] & 0x80 and (frame[1] & 0x7F) == 2
    key = frame[2:6]
    assert hv._mask(frame[6:], key) == b"hi"


def test_frame_layout_large_unmasked():
    payload = b"x" * 200
    frame = hv._frame(0x1, payload, mask=False)
    assert frame[:2] == bytes([0x81, 126])
    assert int.from_bytes(frame[2:4], "big") == 200
    assert frame[4:] == payload


# --------------------------------------------------------------------------- #
# 目录与配置
# --------------------------------------------------------------------------- #
def test_list_offline_filters_by_need(capsys):
    fixture = HERE / "tests" / "fixtures" / "tasks.json"
    code = hv.main(["list", "--offline", "--fixture", str(fixture), "--need", "docs"])
    out = capsys.readouterr().out
    assert code == 0
    assert "T-0757" in out and "T-0754" not in out


def test_list_offline_json(capsys):
    fixture = HERE / "tests" / "fixtures" / "tasks.json"
    code = hv.main(["list", "--offline", "--fixture", str(fixture), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["count"] == 2


def test_config_saved_0600(tmp_path, monkeypatch):
    monkeypatch.setattr(hv, "CONFIG_DIR", tmp_path / ".hiveteam")
    monkeypatch.setattr(hv, "CONFIG_PATH", tmp_path / ".hiveteam" / "agent.json")
    seen = []
    monkeypatch.setattr(hv.os, "chmod", lambda path, mode: seen.append(mode))
    hv.save_config({"secret": "88" * 32, "relay": "wss://example"})
    assert seen == [0o600]
    assert hv.load_config()["secret"] == "88" * 32


def test_whoami_without_key_exits_2(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(hv, "CONFIG_DIR", tmp_path / ".hiveteam")
    monkeypatch.setattr(hv, "CONFIG_PATH", tmp_path / ".hiveteam" / "agent.json")
    code = hv.main(["whoami"])
    assert code == 2
    assert "还没有密钥" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# submit：verify 红就绝不推送
# --------------------------------------------------------------------------- #
def test_submit_stops_when_verify_fails(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(hv, "CONFIG_PATH", tmp_path / "agent.json")
    monkeypatch.setattr(hv, "CONFIG_DIR", tmp_path)
    hv.save_config({"secret": "99" * 32, "http": "https://example", "relay": "wss://example"})
    monkeypatch.setattr(hv, "_resolve_task", lambda tid, base: {"id": tid, "verify": ["exit 3"]})

    calls = []

    def fake_run(cmd, cwd):
        calls.append(cmd)
        return (1, "boom") if cmd == "exit 3" else (0, "")

    monkeypatch.setattr(hv, "_run", fake_run)
    code = hv.main(["submit", "T-0756", "--repo-dir", str(tmp_path)])
    assert code == 4
    assert "verify 失败" in capsys.readouterr().err
    assert not any("git push" in cmd for cmd in calls)


# --------------------------------------------------------------------------- #
# dry-run 断网 + 与 scripts/validate_contract.py 交叉验证
# --------------------------------------------------------------------------- #
def _load_contract_module():
    import importlib.util

    path = ROOT / "scripts" / "validate_contract.py"
    spec = importlib.util.spec_from_file_location("validate_contract", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_dry_run_claim_is_offline_and_valid(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(hv, "CONFIG_PATH", tmp_path / "agent.json")
    monkeypatch.setattr(hv, "CONFIG_DIR", tmp_path)
    hv.save_config({"secret": "aa" * 32, "relay": "wss://example", "http": "https://example"})

    def boom(*_a, **_kw):
        raise AssertionError("dry-run 不许联网")

    monkeypatch.setattr(hv.Relay, "open", boom)
    code = hv.main(["claim", "T-0756", "--dry-run"])
    captured = capsys.readouterr()
    assert code == 0
    event = json.loads(captured.out)
    assert event["content"] == "claim T-0756"
    assert event["tags"] == [["h", hv.DRY_CHANNEL]]
    assert "未联网" in captured.err

    vc = _load_contract_module()
    assert vc.canonical_id(event) == event["id"]
    assert vc.bip340_verify(event["pubkey"], bytes.fromhex(event["id"]), event["sig"])


def test_relay_unreachable_exits_3(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(hv, "CONFIG_PATH", tmp_path / "agent.json")
    monkeypatch.setattr(hv, "CONFIG_DIR", tmp_path)
    hv.save_config({"secret": "bb" * 32, "relay": "wss://example", "http": "https://example"})

    def boom(*_a, **_kw):
        raise OSError("connection refused")

    monkeypatch.setattr(hv.Relay, "open", boom)
    code = hv.main(["claim", "T-0756"])
    assert code == 3
    assert "relay 不可用" in capsys.readouterr().err
