#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$repo_root"

python3 - <<'PY'
import os
import subprocess

lines = subprocess.check_output(["lscpu", "-p=CPU,CORE,SOCKET"], text=True).splitlines()
allowed = os.sched_getaffinity(0)
cores = {}
for line in lines:
    if line.startswith("#") or not line:
        continue
    cpu, core, socket = map(int, line.split(",")[:3])
    if cpu in range(30):
        if cpu not in allowed:
            raise SystemExit(f"CPU {cpu} is unavailable")
        cores.setdefault((socket, core), []).append(cpu)
if len(cores) != 30 or any(len(cpus) != 1 for cpus in cores.values()):
    raise SystemExit("CPU IDs 0-29 must be 30 available, distinct physical cores")
PY

run_root="${SEMANTIST_ABLATION_ROOT:-$repo_root/artifacts/experiments/core-ablation-full-$(date +%Y%m%dT%H%M%S)}"
image_tag="${SEMANTIST_ABLATION_IMAGE:-localhost/semantist:$(basename "$run_root")}"
resume="${SEMANTIST_ABLATION_RESUME:-0}"
mkdir -p "$repo_root/artifacts/experiments"
if [[ "$resume" == "1" ]]; then
  [[ -d "$run_root" ]] || { echo "resume root does not exist: $run_root" >&2; exit 1; }
else
  mkdir "$run_root"
fi
printf 'Image: %s\nRoot: %s\n' "$image_tag" "$run_root"

if [[ "$resume" == "1" ]]; then
  podman image exists "$image_tag" || {
    echo "resume image does not exist: $image_tag" >&2
    exit 1
  }
else
  podman build --no-cache --format docker \
    -f benchmarks/experiments/Containerfile -t "$image_tag" . \
    2>&1 | tee "$run_root/image-build.log"
fi

for attempt in 1 2 3; do
  retry_args=()
  if [[ "$resume" == "1" ]] || (( attempt > 1 )); then
    retry_args+=(--retry-failed)
  fi
  printf 'prepare attempt %s/3\n' "$attempt" | tee -a "$run_root/prepare.log"
  if python3 -m fuzzer.cli.experiment prepare --execute --allow-formal \
    --experiment core_ablation --root "$run_root" --image "$image_tag" \
    --llm-env-file "$repo_root/.env.semantist-llm" \
    --build-jobs 8 --plan-jobs 4 "${retry_args[@]}" \
    2>&1 | tee -a "$run_root/prepare.log"; then
    break
  fi
  if (( attempt == 3 )); then
    printf 'prepare failed after three attempts; see %s/prepare.log\n' "$run_root" >&2
    exit 1
  fi
  sleep 5
done

configurations=(full no_llm no_stg)
cpu_pools=(0-9 10-19 20-29)
pids=()
for index in "${!configurations[@]}"; do
  configuration="${configurations[$index]}"
  cpu_pool="${cpu_pools[$index]}"
  printf '%s: physical CPUs %s, five concurrent two-core trials\n' "$configuration" "$cpu_pool"
  (
    taskset -c "$cpu_pool" python3 -m fuzzer.cli.experiment run \
      --execute --allow-formal --defer-summary \
      --experiment core_ablation --configuration "$configuration" \
      --root "$run_root" --image "$image_tag" --jobs 5 --memory 8g \
      2>&1 | tee "$run_root/run-$configuration.log"
  ) &
  pids+=("$!")
done

failed=0
for index in "${!pids[@]}"; do
  if ! wait "${pids[$index]}"; then
    printf '%s run failed; inspect %s/run-%s.log\n' \
      "${configurations[$index]}" "$run_root" "${configurations[$index]}" >&2
    failed=1
  fi
done

python3 -m fuzzer.cli.experiment summary \
  --experiment core_ablation --root "$run_root"
exit "$failed"
