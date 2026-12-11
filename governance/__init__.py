# -*- coding: utf-8 -*-
"""governance —— 链下治理：T-of-N 决策凭证（receipt）与门禁。

边界（与设计稿 §4 一致）：
  * **公开契约**：`contracts/governance.schema.json`（凭证形状）+ 本包导出的纯函数；
  * **接缝实现**：`policy.json` / `receipts/` / `freeze.json` / `attendance.jsonl` /
    `guarantees.jsonl`，全部是本地文件，**不联网、不持钥、不依赖 relay**。

为什么放仓库根目录而不是 `comms/`：治理要读 hive 审计与仓库策略，塞进 `comms/`
会把「可整体搬走」的抽离缝弄脏；也不放 `bridge/`，因为 bridge 只做单向投影。
"""

from __future__ import annotations

from .policy import (  # noqa: F401
    DEFAULT_POLICY,
    OPS,
    Policy,
    default_dir,
    load_policy,
    threshold_for,
    validate,
)
from .receipt import (  # noqa: F401
    RECEIPT_SCHEMA,
    add_approval,
    build_receipt,
    canonical,
    receipt_id,
    verify_receipt,
)
from .gate import Gate, GENESIS, open_gate  # noqa: F401
from .guarantees import GuaranteeLedger, apply_to_book, load_ledger  # noqa: F401
from .frost import FrostGroup, verify_group_sig  # noqa: F401

__all__ = [
    "DEFAULT_POLICY", "OPS", "Policy", "RECEIPT_SCHEMA",
    "add_approval", "build_receipt", "canonical", "default_dir",
    "load_policy", "receipt_id", "threshold_for", "validate", "verify_receipt",
    "Gate", "GENESIS", "open_gate",
    "GuaranteeLedger", "apply_to_book", "load_ledger",
    "FrostGroup", "verify_group_sig",
]
