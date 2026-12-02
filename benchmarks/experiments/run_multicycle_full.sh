#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$repo_root"

run_root="${SEMANTIST_MULTICYCLE_ROOT:-$repo_root/artifacts/experiments/multicycle-all-$(date +%Y%m%dT%H%M%S)}"
image_tag="${SEMANTIST_MULTICYCLE_IMAGE:-localhost/semantist:$(basename "$run_root")}"
resume="${SEMANTIST_MULTICYCLE_RESUME:-0}"
jobs="${SEMANTIST_MULTICYCLE_JOBS:-5}"
memory="${SEMANTIST_MULTICYCLE_MEMORY:-8g}"
configurations=(single_frame ordinary_multiframe guided_multiframe)
cpu_pools=(0-9 10-19 20-29)
if [[ -n "${SEMANTIST_MULTICYCLE_CPU_POOL:-}" ]]; then
  echo "Use SEMANTIST_MULTICYCLE_CPU_POOLS with three distinct CPU pools instead of SEMANTIST_MULTICYCLE_CPU_POOL" >&2
  exit 1
fi
if [[ -n "${SEMANTIST_MULTICYCLE_CPU_POOLS:-}" ]]; then
  read -r -a cpu_pools <<< "$SEMANTIST_MULTICYCLE_CPU_POOLS"
fi
if [[ "${#cpu_pools[@]}" -ne 3 ]]; then
  echo "SEMANTIST_MULTICYCLE_CPU_POOLS must contain three CPU pools" >&2
  exit 1
fi

# Reject overlapping physical cores, including distinct SMT siblings, before
# building the image or preparing any target.
python3 - "$jobs" "${cpu_pools[@]}" <<'PY'
import os
import subprocess
import sys

jobs = int(sys.argv[1])
if not 1 <= jobs <= 5:
    raise SystemExit("SEMANTIST_MULTICYCLE_JOBS must be between 1 and 5")
output = subprocess.check_output(["lscpu", "-p=CPU,CORE,SOCKET"], text=True)
topology = {}
for line in output.splitlines():
    if line and not line.startswith("#"):
        cpu, core, socket = map(int, line.split(",")[:3])
        topology[cpu] = (socket, core)
allowed = os.sched_getaffinity(0)
claimed = set()
for pool in sys.argv[2:]:
    cpus = []
    for part in pool.split(","):
        bounds = part.split("-")
        if len(bounds) == 1:
            cpus.append(int(bounds[0]))
        elif len(bounds) == 2 and int(bounds[0]) <= int(bounds[1]):
            cpus.extend(range(int(bounds[0]), int(bounds[1]) + 1))
        else:
            raise SystemExit(f"invalid CPU pool: {pool}")
    if len(cpus) != 10 or len(set(cpus)) != 10:
        raise SystemExit(f"each configuration needs ten distinct CPU IDs: {pool}")
    for cpu in cpus:
        if cpu not in allowed or cpu not in topology:
            raise SystemExit(f"CPU {cpu} is unavailable")
        physical_core = topology[cpu]
        if physical_core in claimed:
            raise SystemExit(f"CPU {cpu} shares a physical core with another CPU in the selected pools")
        claimed.add(physical_core)
print("Validated three disjoint pools of ten physical cores")
PY

mkdir -p "$repo_root/artifacts/experiments"
if [[ "$resume" == "1" ]]; then
  [[ -d "$run_root" ]] || { echo "resume root does not exist: $run_root" >&2; exit 1; }
  podman image exists "$image_tag" || {
    echo "resume image does not exist: $image_tag" >&2; exit 1;
  }
else
  mkdir "$run_root"
  podman build --no-cache --format docker \
    -f benchmarks/experiments/Containerfile -t "$image_tag" . \
    2>&1 | tee "$run_root/image-build.log"
fi
printf 'Image: %s\nRoot: %s\n' "$image_tag" "$run_root"

prepare_args=()
if [[ "$resume" == "1" ]]; then
  prepare_args+=(--retry-failed)
fi
python3 -m fuzzer.cli.experiment prepare --execute --allow-formal \
  --experiment multicycle_all --root "$run_root" --image "$image_tag" \
  --build-jobs "${SEMANTIST_MULTICYCLE_BUILD_JOBS:-8}" "${prepare_args[@]}" \
  2>&1 | tee "$run_root/prepare.log"

pids=()
for index in "${!configurations[@]}"; do
  configuration="${configurations[$index]}"
  cpu_pool="${cpu_pools[$index]}"
  retry_args=()
  if [[ "$resume" == "1" ]]; then
    retry_args+=(--retry-failed)
  fi
  printf '%s: CPU pool %s, %s concurrent two-core trials\n' "$configuration" "$cpu_pool" "$jobs"
  (
    taskset -c "$cpu_pool" python3 -m fuzzer.cli.experiment run \
      --execute --allow-formal --defer-summary \
      --experiment multicycle_all --configuration "$configuration" \
      --root "$run_root" --image "$image_tag" --jobs "$jobs" --memory "$memory" \
      "${retry_args[@]}" \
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
  --experiment multicycle_all --root "$run_root"
exit "$failed"
