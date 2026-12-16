# Predictive-routing calibration

Outcomes: 61 terminal task outcomes, 12 distinct task groups.
Per model: Qwen2.5-Coder-3B-Instruct-Q4_K_M.gguf 47 (30 ok), gemma-3-4b-it 2 (0 ok), unknown 12 (7 ok)

## LOO
- coverage: 53/61 (0.869), confident: 61, mean neighbors: 12.00
- hit rate: 0.83, Brier: 0.11
- buckets (predicted range -> actual success): [1] n=12 actual=0.000, [2] n=15 actual=0.400, [3] n=26 actual=1.000
- route-away (confident, p<0.4): n=8, actual fail rate 1.0
- keep (confident, p>=0.4): n=45, actual success rate 0.711

## LOTO
- coverage: 51/61 (0.836), confident: 61, mean neighbors: 12.00
- hit rate: 0.843, Brier: 0.0891
- buckets (predicted range -> actual success): [0] n=6 actual=0.000, [1] n=7 actual=0.000, [2] n=5 actual=0.000, [3] n=33 actual=0.909
- route-away (confident, p<0.4): n=10, actual fail rate 1.0
- keep (confident, p>=0.4): n=41, actual success rate 0.732

LOO lets near-duplicate outcomes (same suite task, other runs) predict each other; LOTO excludes the whole task group and is the honest generalization estimate. Calibration is meaningful only with volume across task shapes and models; see the counts above.
