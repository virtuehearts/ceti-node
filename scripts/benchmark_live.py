#!/usr/bin/env python3
"""Repeatable live coding benchmark across providers.

Runs the SAME deliberately-broken Python application task
(benchmarks/live-coding/) with the SAME budget preset and the
SAME independent verifier (hash-pinned visible tests + held-out
tests the agent cannot modify) against:

  local       a local llama.cpp / Ollama OpenAI-compatible server
  openrouter  an OpenRouter model            (OPENROUTER_API_KEY)
  amd         an AMD TokenLab model          (AMD_API_KEY or
                                              TOKENLAB_API_KEY)
  nvidia      an NVIDIA inference model      (NVIDIA_API_KEY)

Keys come from the environment at runtime only. A missing key
skips that provider with a clear message; it never crashes the
run and is never defaulted in code. Cloud providers require
--allow-cloud-data: the benchmark workspace is synthetic code
written for this benchmark, and the flag records the operator's
explicit decision to send it to the selected provider.

Output: JSON + Markdown results table under
benchmarks/live-coding/results/ (provider, model, quantization,
context, tokens in/out, calls, tool calls, elapsed, cost,
per-defect pass/fail, held-out results, receipts verified,
verified completion).

No superiority claim over any other harness is made or
implied: comparable cross-harness benchmarks have not run.
"""
import argparse
import json
import os
import sys
import time
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "benchmarks", "live-coding"))

from hub.engineering.router import ProviderProfile  # noqa: E402
from hub.engineering.runtime import BUDGET_PRESETS  # noqa: E402
import run_benchmark  # noqa: E402

OPENROUTER_BASE = "https://openrouter.ai/api/v1"
AMD_BASE = "https://api.tokenlab.amd.com/v1"
NVIDIA_BASE = "https://integrate.api.nvidia.com/v1"

DEFAULT_MODELS = {
    # qwen/qwen-2.5-coder-32b-instruct has no tool-capable
    # OpenRouter endpoint (HTTP 404 at validation time);
    # qwen3-coder-next advertises tool support.
    "openrouter": "qwen/qwen3-coder-next",
    "amd": "DeepSeek-V4.1-Flash",
    # Verified against GET /v1/models on integrate.api.nvidia.com
    # (2026-12-13): no Qwen coder model is listed; the Nemotron
    # 3.5 Lightning 30B is the strongest tool-capable chat model.
    "nvidia": "nvidia/nemotron-3.5-lightning-30b-a3b",
}
AMD_CONTEXT = {
    "DeepSeek-V4.1-Flash": 1048576, "DeepSeek-V4-Flash": 1048576,
    "Gemma-4-31B-IT": 262144, "Qwen3.8-27B": 262144,
    "MiniCPM5-2B": 131072, "MiniCPM-V-4.7-35B-A3B": 262144,
}


def _get_json(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def openrouter_prices(model):
    """(prompt_per_1k, completion_per_1k) USD from the public
    OpenRouter model list, or (None, None)."""
    try:
        data = _get_json(OPENROUTER_BASE + "/models")
        for entry in data.get("data") or []:
            if entry.get("id") == model:
                pricing = entry.get("pricing") or {}
                return (float(pricing.get("prompt") or 0) * 1000,
                        float(pricing.get("completion") or 0) * 1000)
    except Exception:
        pass
    return (None, None)


def local_profile(args):
    base = os.environ.get("CETI_LOCAL_BASE",
                          "http://127.0.0.1:11450/v1")
    model = args.local_model
    context = args.local_context
    if not model:
        try:
            props = _get_json(base.rsplit("/v1", 1)[0] + "/props")
            model = os.path.basename(
                props.get("model_path") or "local-model")
            context = context or (props.get("default_generation_settings")
                                  or {}).get("n_ctx") or 8192
        except Exception:
            model = "local-model"
    profile = ProviderProfile(
        name="local", base=base, model=model, external=False,
        role="worker", context_limit=int(context or 8192),
        price_prompt_per_1k=0.0, price_completion_per_1k=0.0)
    quant = "Q4_K_M" if "Q4_K_M" in model else "unknown"
    return profile, {"quantization": quant,
                      "context_capacity": int(context or 8192)}


def cloud_profile(kind, args):
    if kind == "openrouter":
        key_env, base = "OPENROUTER_API_KEY", OPENROUTER_BASE
        model = args.openrouter_model
        price_p, price_c = openrouter_prices(model)
        context = 131072
    elif kind == "amd":
        key_env = "AMD_API_KEY" if os.environ.get("AMD_API_KEY") \
            else "TOKENLAB_API_KEY"
        base, model = AMD_BASE, args.amd_model
        price_p = price_c = None
        context = AMD_CONTEXT.get(model, 131072)
    else:
        key_env, base = "NVIDIA_API_KEY", NVIDIA_BASE
        model = args.nvidia_model
        price_p = price_c = None
        context = 262144
    if not os.environ.get(key_env):
        return None, "skipped: %s is not set" % key_env
    if not args.allow_cloud_data:
        return None, ("skipped: cloud providers require "
                      "--allow-cloud-data (operator decision to "
                      "send the synthetic benchmark workspace)")
    profile = ProviderProfile(
        name=kind, base=base, model=model, key_env=key_env,
        external=True, allow_private_data=True, role="worker",
        context_limit=context,
        price_prompt_per_1k=price_p,
        price_completion_per_1k=price_c)
    return profile, {"quantization": "provider-hosted",
                      "context_capacity": context}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--providers", default="local,openrouter,amd")
    ap.add_argument("--preset", default="standard",
                    choices=sorted(BUDGET_PRESETS))
    ap.add_argument("--allow-cloud-data", action="store_true")
    ap.add_argument("--local-model", default="")
    ap.add_argument("--local-context", type=int, default=0)
    ap.add_argument("--openrouter-model",
                    default=DEFAULT_MODELS["openrouter"])
    ap.add_argument("--amd-model", default=DEFAULT_MODELS["amd"])
    ap.add_argument("--nvidia-model", default=DEFAULT_MODELS["nvidia"])
    ap.add_argument("--out-dir", default=os.path.join(
        REPO, "benchmarks", "live-coding", "results"))
    args = ap.parse_args()

    budgets = dict(BUDGET_PRESETS[args.preset])
    budgets["max_cost"] = None
    wanted = [p.strip() for p in args.providers.split(",") if p.strip()]
    results = []
    ts = int(time.time())
    for kind in wanted:
        if kind == "local":
            profile, meta = local_profile(args)
            disclosure = "local_only"
        elif kind in ("openrouter", "amd", "nvidia"):
            profile, meta = cloud_profile(kind, args)
            if profile is None:
                print("%s: %s" % (kind, meta))
                results.append({"provider": kind, "skipped": meta})
                continue
            # The router's privacy gate permits external calls
            # carrying workspace data only under these disclosure
            # policies; --allow-cloud-data is the operator's
            # explicit decision for this synthetic workspace.
            disclosure = "allow_private_external"
        else:
            print("%s: unknown provider, skipped" % kind)
            continue
        run_root = os.path.join(
            args.out_dir, "runs", "live-%s-%d" % (kind, ts))
        os.makedirs(run_root, exist_ok=True)
        print("running %s (%s) preset=%s ..." % (kind, profile.model,
                                                 args.preset))
        result = run_benchmark.run_one(
            kind, [profile], allow_escalation=False,
            run_root=run_root, budgets=budgets,
            disclosure_policy=disclosure,
            model_meta={"model": profile.model,
                        "quantization": meta["quantization"],
                        "context_capacity": meta["context_capacity"],
                        "provider": kind},
            context_capacity=meta["context_capacity"])
        result["provider"] = kind
        result["preset"] = args.preset
        results.append(result)
        print("  verified=%s defects=%s calls=%s elapsed=%ss cost=%s"
              % (result.get("verified"), result.get("defects_fixed"),
                 result.get("inference_calls"),
                 result.get("wall_seconds"),
                 result.get("cost_usd")))

    os.makedirs(args.out_dir, exist_ok=True)
    json_path = os.path.join(args.out_dir, "live-benchmark-%d.json" % ts)
    md_path = os.path.join(args.out_dir, "live-benchmark-%d.md" % ts)
    with open(json_path, "w") as f:
        json.dump({"generated_at": ts, "preset": args.preset,
                   "results": results}, f, indent=2, default=str)
    lines = [
        "# Live coding benchmark — %s preset" % args.preset,
        "",
        "Same broken-Python-app task, same budget, same "
        "independent verifier (hash-pinned visible tests + "
        "held-out tests) for every provider. Success means the "
        "independent tests pass and the mission verifies — not "
        "that a report file exists.",
        "",
        "| Provider | Model | Quant | Context | Tokens in | "
        "Tokens out | Calls | Tool calls | Elapsed s | Cost USD | "
        "Defects fixed | Held-out | Receipts | Verified |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|---|",
    ]
    for r in results:
        if r.get("skipped"):
            lines.append("| %s | — | — | — | — | — | — | — | — | "
                         "— | — | — | — | skipped: %s |"
                         % (r["provider"], r["skipped"]))
            continue
        usage = r.get("usage") or {}
        receipts = r.get("receipts") or {}
        models = r.get("models") or {}
        cost = r.get("cost_usd")
        lines.append(
            "| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | "
            "%s/6 | %s/%s | %s/%s | %s |" % (
                r["provider"], models.get("model"),
                models.get("quantization"),
                r.get("context_capacity"),
                usage.get("prompt_tokens"),
                usage.get("completion_tokens"),
                r.get("inference_calls"),
                r.get("tool_calls"), r.get("wall_seconds"),
                ("%.4f" % cost) if isinstance(cost, (int, float))
                else "unpriced",
                r.get("defects_fixed"),
                r.get("heldout_passed"), r.get("heldout_total"),
                receipts.get("verified_count", receipts.get("verified")),
                receipts.get("total"), r.get("verified")))
    lines += ["", "Per-defect detail and full evidence are in "
              "the JSON report. No cross-harness superiority "
              "claim is made: comparable benchmarks against "
              "other harnesses have not run.", ""]
    with open(md_path, "w") as f:
        f.write("\n".join(lines))
    print("wrote", json_path)
    print("wrote", md_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
