# 投机解码配对评估（合成示例，不代表实测）

仅统计数据集回放。吞吐按含排空的实际压测窗口计算。区间按独立回放组配对重采样。
结果仅对所测负载有效。上线前需独立核验输出正确性、资源预算、稳态队列与泛化能力。

## demo / chat / 4 QPS

结论 **reject**　配对组数 8　主指标 goodput_per_card

改善 2.57%，95% 区间 [1.64%, 3.53%]。
- gain_not_demonstrated

|组别|引擎|请求|达标率|达标 req/s/卡|输出 tok/s|TTFT p95|TPOT p95|E2E p95|停顿 p99|成本/百万达标 token|
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
|base|synthetic|960|100.00%|1.855|602.144|338.379|11.773|3093.973|89.689|9.226|
|spec|synthetic|960|100.00%|1.903|617.598|336.044|8.815|2286.357|92.747|8.995|

时延单位为毫秒。配对输出不一致数 0

## demo / chat / 10 QPS

结论 **pass**　配对组数 8　主指标 goodput_per_card

改善 25.53%，95% 区间 [23.27%, 28.17%]。

|组别|引擎|请求|达标率|达标 req/s/卡|输出 tok/s|TTFT p95|TPOT p95|E2E p95|停顿 p99|成本/百万达标 token|
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
|base|synthetic|960|87.60%|3.498|1251.486|516.362|13.801|3755.442|105.537|5.103|
|spec|synthetic|960|100.00%|4.390|1376.250|333.412|8.783|2289.331|92.596|4.037|

时延单位为毫秒。配对输出不一致数 0

## demo / chat / 16 QPS

结论 **insufficient**　配对组数 8　主指标 goodput_per_card

- undefined_score
- slo_failed

|组别|引擎|请求|达标率|达标 req/s/卡|输出 tok/s|TTFT p95|TPOT p95|E2E p95|停顿 p99|成本/百万达标 token|
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
|base|synthetic|960|0.00%|0.000|1499.579|1057.339|19.783|5829.941|153.794|—|
|spec|synthetic|960|15.52%|0.857|1789.801|695.839|12.821|3700.052|124.622|19.007|

时延单位为毫秒。配对输出不一致数 0

## 原生离线 · demo / chat / synthetic

独立批处理配对 8 组，输出摘要一致 True。不估计流式 SLO。

|组别|输出 tok/s|每卡 tok/s|成本/百万 token|
|---|---:|---:|---:|
|base|1457.490|728.745|3.812|
|spec|1769.042|884.521|3.140|

每卡吞吐变化 21.38%，95% 区间 [20.74%, 21.95%]。

## 评测口径

```json
{
  "demo": {
    "manifest": {
      "base_revision": "unspecified",
      "cache_policy": "unspecified",
      "dataset": "unspecified",
      "hardware": "unspecified",
      "precision": "unspecified",
      "runtime": "unspecified",
      "spec_revision": "unspecified",
      "target": "unspecified",
      "tokenizer": "unspecified"
    },
    "policy": {
      "max_cost_regression": 0.05,
      "max_error_ratio": 0.01,
      "max_gap_p99_regression": 0.1,
      "max_lag_p99_ms": 100,
      "min_gain": 0.05,
      "min_pairs": 5,
      "min_requests_per_run": 100,
      "primary": "goodput_per_card",
      "quality": "exact",
      "target_slo_ratio": 0.95
    },
    "resources": {
      "base": {
        "cards": 2,
        "hourly_cost": 20
      },
      "spec": {
        "cards": 2,
        "hourly_cost": 20
      }
    },
    "slo": {
      "e2e_ms": 6000,
      "max_gap_ms": 150,
      "tpot_ms": 30,
      "ttft_ms": 500
    }
  }
}
```
