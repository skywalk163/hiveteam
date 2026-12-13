# dashboard-release-check

**能力**：`release` —— 发版前跑一遍七项自检，把「看板还能不能看」说清楚。

## 什么时候用它

- 合并到 `main` 之前，或打 tag 之前；
- 改过 `web/dashboard.html`、`bridge/`、`contracts/`、`skills/` 之后想确认没踩到别人的东西；
- 有人问「现在这版能发吗」，用它给结论，而不是凭印象。

## 它做什么

七项，全部本地、离线：

1. 契约：`scripts/validate_contract.py`
2. 技能注册表：`scripts/validate_skills.py`
3. 看板：单文件完好（转义函数、fetch、闭合标签）
4. 文档：技能注册表文档、收录规则、事件映射契约在位
5. 编译：`scripts/validate_skills.py`、`scripts/release_verify.py`、`scripts/validate_contract.py`
6. 技能注册表用例：`tests/test_skills_manifest.py`
7. 目录卫生：`skills/`、`scripts/` 的已提交文件里没有缓存/临时/备份垃圾，每个技能包都有两份文件

## 怎么跑

```
bash scripts/release_verify.sh --selftest   # 只校验七项声明与目标文件在不在
bash scripts/release_verify.sh --run        # 真跑七项，逐项 PASS/FAIL
```

Windows 上没有 bash 时用同一套判据的 Python 入口：`python3 scripts/repo_selfcheck.py --run`。

## 输入 / 输出

- 输入：无（可带一个目标 tag 名做标注）。
- 输出：`{ok, checks[7]{name, ok, detail}, passed, total}`；退出码 0 = 七项全过。

## 安全

无网络、不改仓、不部署、不打 tag；只读文件 + 跑仓内脚本与用例。

## 证据

- 校验口径：`docs/p4-技能注册表.md`
- 技能收录规则：`skills/README.md`
- 自测：`tests/test_skills_manifest.py`
