# RTX 3060 workstation runbook — CETI code console (Phase A.1)

Exact commands to run the `feat/ceti-code-console` branch on
the Windows workstation (i7, 16 GB RAM, RTX 3060 Laptop
6 GB VRAM). Every command is PowerShell copy-pasteable.

## 0. Get the branch onto the workstation

The branch release is published as a prerelease on
`virtuehearts/ceti-node` (tag `v0.0.1-ceti-code-a1`). Either
path works:

**Option A — clone the branch (recommended):**

```powershell
git clone --branch feat/ceti-code-console https://github.com/virtuehearts/ceti-node.git ceti-node
cd ceti-node
```

**Option B — download the release zip** from the prerelease
page, extract it, and `cd` into the extracted folder. (The
zip contains the branch tree without `data/`, `models/`, or
caches; models download in step 3.)

If you already have a `ceti-node` clone:

```powershell
cd ceti-node
git fetch origin feat/ceti-code-console
git checkout feat/ceti-code-console
```

## 1. Python environment

Python 3.11+ required (3.12 recommended). CETI's runtime is
stdlib-only; the venv keeps it isolated anyway.

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
```

Verify the test suite runs on your machine:

```powershell
python -m unittest discover -s tests -p "test_*.py"
```

(Expect a few minutes. The Windows-only isolation tests
verify fail-closed behavior and, with QEMU installed in
step 5, genuine QEMU isolation.)

## 2. llama.cpp for the RTX 3060

Download the official Windows CUDA build from
`https://github.com/ggml-org/llama.cpp/releases`:
`llama-<build>-bin-win-cuda-12.4-x64.zip` plus the matching
`cudart-llama-bin-win-cuda-12.4-x64.zip`. Extract both into
`C:\llama.cpp\` (so `C:\llama.cpp\llama-server.exe` exists).
The Vulkan build (`-bin-win-vulkan-x64`) also works and
needs no CUDA runtime; CUDA is faster on the 3060.

Verify GPU detection:

```powershell
C:\llama.cpp\llama-server.exe --list-devices
nvidia-smi
```

`--list-devices` should list the RTX 3060 as a CUDA device.

## 3. Models (exact files)

Create `models\` in the repo root and download:

**Reasoner (stronger local model)** —
`Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf`
(4,683,074,336 bytes, sha256
`1664fccab734674a50763490a8c6931b70e3f2f8ec10031b54806d30e5f956b6`)
from Hugging Face repo `Qwen/Qwen2.5-Coder-7B-Instruct-GGUF`
(file `qwen2.5-coder-7b-instruct-q4_k_m.gguf`; rename to the
name above or adjust the commands):

```powershell
mkdir models
Invoke-WebRequest "https://huggingface.co/Qwen/Qwen2.5-Coder-7B-Instruct-GGUF/resolve/main/qwen2.5-coder-7b-instruct-q4_k_m.gguf" -OutFile models\Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf
Get-FileHash models\Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf -Algorithm SHA256
```

**Worker (small local model)** — `Qwen3.5-0.8B-Q4_K_M.gguf`
(579,615,840 bytes, sha256
`fb044e93939a70469c905781334f5de1e6c8b608ced6cbc8c9249bd4127d9526`)
from Hugging Face repo `unsloth/Qwen3.5-0.8B-GGUF`
(file `Qwen3.5-0.8B-Q4_K_M.gguf`).

**Embedding (CPU)** — `embeddinggemma-2-UD-Q4_K_XL.gguf`
(175,673,856 bytes, sha256
`ea905fd08e8061db77a0031cbb5096d459d7cfd2bdd0ad2ba66e483f16719493`)
from the Mya04 model set (same file the Hub ships in
`models/` in release zips; if you used Option A, download
it from the Mya04 Hugging Face assets or copy it from an
existing CETI install).

VRAM budget on 6 GB: the 7B Q4_K_M weights are ~4.7 GB;
with `-c 8192` the KV cache adds ~0.5 GB, leaving headroom
for the CUDA context. That is why the embedding model runs
on CPU (`-ngl 0`) — it is small and latency-tolerant. Do
not raise the 7B context past 8192 on 6 GB unless you drop
to a smaller quant; context overflow fails closed in CETI
(compaction + escalation), but VRAM OOM kills the server.

## 4. Start the model servers

Chat/reasoner server (GPU, port 8080 — the Hub default):

```powershell
C:\llama.cpp\llama-server.exe -m models\Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf --host 127.0.0.1 --port 8080 -ngl 99 -c 8192 --jinja
```

Worker server (GPU, port 11450 — small enough to share the
3060 with the 7B? No: run ONE GPU model at a time on 6 GB.
For worker/reasoner switching, run the 0.8B on CPU instead;
it is fast enough for routine tool work):

```powershell
C:\llama.cpp\llama-server.exe -m models\Qwen3.5-0.8B-Q4_K_M.gguf --host 127.0.0.1 --port 11450 -ngl 0 -c 8192 --jinja --reasoning-budget 0
```

Embedding server (CPU, port 11435 — the Hub default):

```powershell
C:\llama.cpp\llama-server.exe -m models\embeddinggemma-2-UD-Q4_K_XL.gguf --host 127.0.0.1 --port 11435 -ngl 0 -c 8192 --embedding
```

Health checks (each should print `{"status":"ok"}`):

```powershell
Invoke-RestMethod http://127.0.0.1:8080/health
Invoke-RestMethod http://127.0.0.1:11450/health
Invoke-RestMethod http://127.0.0.1:11435/health
```

Alternative: let the Hub start servers itself. Set
`CETI_AUTOSTART_LOCAL=1` before step 6 and the Hub starts
the configured chat + embed servers (GPU offload attempted,
CPU fallback) and reports real health in the console.

## 5. QEMU sandbox (Windows isolation)

Windows has no Landlock/seccomp/namespaces. CETI's Windows
isolation strategy is the QEMU guest backend: untrusted
execution runs in a VM; only the job workspace and a control
directory are shared into the guest; network is off by
default. **Without QEMU, isolation-required tools fail
closed on Windows** — they do not run unrestricted. (The
only override is the operator escape hatch
`allow_unsandboxed_execution` plus a fresh per-action
approval; Windows Job Objects add resource containment but
are never isolation.)

Install QEMU for Windows from `https://qemu.weilnetz.de/w64/`
(64-bit installer). It installs to
`C:\Program Files\qemu\qemu-system-x86_64.exe`, which CETI
finds automatically (or set `CETI_QEMU_BIN`).

Enable WHPX acceleration (hardware virtualization): in an
admin PowerShell,

```powershell
Enable-WindowsOptionalFeature -Online -FeatureName HypervisorPlatform -All
```

Reboot if prompted, then verify:

```powershell
& "C:\Program Files\qemu\qemu-system-x86_64.exe" -accel help
```

`whpx` in the list means hardware acceleration is available.
Without WHPX, QEMU falls back to TCG emulation — correct
but slow (guest boot measured at 78.7 s under TCG on a
contended sandbox; WHPX boots in seconds and command
round-trips drop from ~0.6 s to tens of milliseconds).

Build the guest image (one-time; ~66 MB ISO download +
package downloads). The build script needs `pycdlib` and
`unsquashfs`; on Windows run it under WSL2:

```powershell
wsl -e bash -lc "cd /mnt/c/path/to/ceti-node && python3 -m pip install pycdlib && sudo apt-get install -y squashfs-tools && python3 scripts/build_qemu_guest.py"
```

This writes `data\qemu-guest\` (`vmlinuz-virt`,
`initramfs-ceti.gz`, `manifest.json`). CETI verifies the
guest hashes against the manifest before every boot; a
tampered guest never runs.

The guest is a full working userland, not a bare runtime:
Alpine 3.21.3 virt kernel + a pinned package closure (every
package version + SHA-256 in `manifest.json`) with the C
toolchain (gcc, g++, make, cmake, ninja, binutils, musl-dev,
linux-headers, pkgconf), python3 + python3-dev, git, bash,
lynx/wget/curl with the CA bundle, and the regular Linux
tools (coreutils, util-linux, grep, sed, gawk, tar, gzip,
xz, file, which, procps-ng, diffutils, findutils, iproute2,
iputils, openssh-client). The initramfs is ~197 MB
compressed (~509 MB uncompressed; it lives in guest RAM).
The guest gets **2 GiB RAM** by default (`CETI_QEMU_MEM_MB`
overrides) so gcc/cmake have working headroom. Boot under
TCG measured 59–242 s on a contended sandbox (host load
dominates); WHPX boots in seconds (expected; unmeasured
here). The guest has no login: `/etc/shadow` is stripped at
build time and setuid bits are masked off package files.

Network stays off by default (no NIC; lynx/wget/curl fail
cleanly). A policy-permitted job gets slirp user networking:
the guest init configures the interface from DHCP (static
slirp fallback), and fetches work through NAT. Slirp runs
with `restrict=on`: plain slirp lets the guest reach host
loopback services via the 10.0.2.2 host alias (verified
against a host listener), so restrict isolates the guest
from the host while keeping NAT internet access — a
network-permitted job gets the internet, not the host's
loopback services. Verify on a normal host with
`python3 scripts/qemu_guest_capability_tests.py` (gcc/cmake
capability, network-off denials, network-on fetches, and
the host-loopback check).

On systems with a small `/tmp` tmpfs, point `TMPDIR` at a
disk-backed directory for the build (the build workdir
holds the ISO + packages, ~400 MB).

Select the backend (optional; `auto` already prefers QEMU
on Windows when present):

```powershell
$env:CETI_SANDBOX = "qemu"
```

## 6. Start the Hub and open the console

```powershell
.venv\Scripts\Activate.ps1
python -m hub web
```

Open `http://127.0.0.1:8900/` — the Hub opens on Chat;
select the **Code** tab (right of Chat). The header strip
should show real telemetry: inference
CHAT UP / EMBED UP, GPU name + VRAM from nvidia-smi, and
isolation `qemu+whpx` (or `qemu+tcg`). If a service is down
the console says so and shows the fix — it never fabricates
readiness.

Configure providers in the console's Providers panel:

- `local` (CETI llama.cpp): base `http://127.0.0.1:8080/v1`,
  model `Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf`, role
  `reasoner`. Click **Test** — tool calling should verify.
- `worker-local`: base `http://127.0.0.1:11450/v1`, model
  `Qwen3.5-0.8B-Q4_K_M.gguf`, role `worker`. Test it too.
- Cloud providers (OpenRouter / NVIDIA / AMD) are optional:
  add the provider with the key's *environment variable
  name* (e.g. `OPENROUTER_API_KEY`); set the key itself in
  your shell environment before starting the Hub. Key values
  never enter the UI, model context, or Git.

## 7. First mission

1. In the Code tab, type an objective, e.g.
   "Inspect the application, diagnose the failures,
   implement corrections, run the tests and produce a
   verified report."
2. Click **Propose criteria** and review the proposed
   acceptance criteria; adjust and apply.
3. Pick the **Standard** budget preset and start the
   mission. Watch the streaming conversation, tool events,
   channel strips (WORKER/REASONER escalation), and budget
   bars. Completion requires the deterministic verifier —
   the model's summary alone never completes a mission.

## 8. Run the benchmark on the 3060

```powershell
$env:CETI_LOCAL_BASE = "http://127.0.0.1:8080/v1"
python scripts/benchmark_live.py --providers local --preset standard
```

Add cloud comparison (keys from your environment):

```powershell
$env:OPENROUTER_API_KEY = "<your key>"
$env:AMD_API_KEY = "<your key>"
python scripts/benchmark_live.py --providers local,openrouter,amd --preset quick --allow-cloud-data
```

See `docs/engineering/BENCHMARK-RUNBOOK.md` for output
format and honesty notes. VRAM during a run: `nvidia-smi`
in a second terminal (CETI reports VRAM from nvidia-smi in
the console header when present).

## Troubleshooting

- **Console says CHAT DOWN**: the chat server is not
  answering on its port. Check the llama-server window for
  VRAM OOM (reduce `-c` or close other GPU users), and
  confirm `Invoke-RestMethod http://127.0.0.1:8080/health`.
- **Isolation shows `restricted_subprocess`**: QEMU or the
  guest image is missing. Install QEMU (step 5), build the
  guest, restart the Hub. Isolation-required tools fail
  closed until then — that is intentional.
- **Provider Test fails**: the error distinguishes auth
  failure, unreachable host, missing model, and timeout.
  For local providers, "model missing" usually means the
  model name does not match the loaded GGUF.
- **Mission pauses on budget**: authorize more budget in
  the console; counters never reset silently.
