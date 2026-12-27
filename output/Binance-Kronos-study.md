# Kronos BTC 10 分钟方向 · 零样本验证

协议：[Binance-Kronos-protocol.md](Binance-Kronos-protocol.md)。**仅离线研究；不修改 live。**

| 期间 | n | Kronos acc | 基线 acc | Kronos Brier | 基线 Brier | Δacc [95%] | ΔBrier [95%] |
|---|---:|---:|---:|---:|---:|---|---|
| dev | 377 | 50.93% | 49.87% | 0.3506 | 0.2490 | +1.06pp [-3.43,+5.84] | +0.1016 [+0.0703,+0.1335] |
| final | 961 | 49.74% | 49.32% | 0.3602 | 0.2506 | +0.42pp [-3.95,+4.90] | +0.1096 [+0.0879,+0.1309] |

## 通过判定

- 结果：未通过。
- 判定：零样本 Kronos 未在开发与最终未见两段同时显著优于冻结基线；不进入 live，仅保留研究与影子记录。

## 细节

```json
{
  "version": "kronos-small-zeroshot-1",
  "model": "NeoQuasar/Kronos-small",
  "tokenizer": "NeoQuasar/Kronos-Tokenizer-base",
  "upstream_commit": "67b630e67f6a18c9e9be918d9b4337c960db1e9a",
  "lookback": 512,
  "pred_len": 11,
  "samples": 5,
  "sample_step": 6,
  "passed": false,
  "verdict": "零样本 Kronos 未在开发与最终未见两段同时显著优于冻结基线；不进入 live，仅保留研究与影子记录。"
}
```

## 样本与限制

- 历史仅验证 900 秒整分钟子集（每 6 个取 1），排除美股开盘；线上 450 秒与半分钟未验证。
- Kronos 零样本、未微调；5 条采样路径的概率分辨率有限；权重为 2026-12-27 本地下载。
- 2026-10-01..11-30 为协议锁定后才读取的最终段；开发段 2026-12-01..24 之前已有小样本 pilot。
- 无盘口、深度、新闻、资金费或真实交易；历史模拟不构成收益承诺。
