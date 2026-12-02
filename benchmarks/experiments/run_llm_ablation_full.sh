#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$repo_root"

run_root="${SEMANTIST_LLM_ABLATION_ROOT:-$repo_root/artifacts/experiments/llm-ablation-$(date +%Y%m%dT%H%M%S)}"
image_tag="${SEMANTIST_LLM_ABLATION_IMAGE:-localhost/semantist:$(basename "$run_root")}"
resume="${SEMANTIST_LLM_ABLATION_RESUME:-0}"
jobs="${SEMANTIST_LLM_ABLATION_JOBS:-5}"
memory="${SEMANTIST_LLM_ABLATION_MEMORY:-8g}"
cpu_pools=(0-9 10-19 20-29 30-39 40-49)
if [[ -n "${SEMANTIST_LLM_ABLATION_CPU_POOLS:-}" ]]; then
  read -r -a cpu_pools <<< "$SEMANTIST_LLM_ABLATION_CPU_POOLS"
fi
if [[ "${#cpu_pools[@]}" -ne 5 ]]; then
  echo "SEMANTIST_LLM_ABLATION_CPU_POOLS must contain five CPU ranges" >&2
  exit 1
fi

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
  --experiment llm_ablation --root "$run_root" --image "$image_tag" \
  --llm-env-file "$repo_root/.env.semantist-llm" \
  --build-jobs "${SEMANTIST_LLM_ABLATION_BUILD_JOBS:-8}" \
  --plan-jobs "${SEMANTIST_LLM_ABLATION_PLAN_JOBS:-1}" "${prepare_args[@]}" \
  2>&1 | tee "$run_root/prepare.log"

# Rebuild and rerun the complete five-configuration LLM/STG ablation on a new
# root.  This deliberately does not reuse plans from an older overall root.
configurations=(full no_llm no_plan no_oracle no_stg)
pids=()
for index in "${!configurations[@]}"; do
  configuration="${configurations[$index]}"
  cpu_pool="${cpu_pools[$index]}"
  retry_args=()
  if [[ "$resume" == "1" ]]; then
    retry_args+=(--retry-failed)
  fi
  printf '%s: CPU pool %s, %s concurrent trials\n' "$configuration" "$cpu_pool" "$jobs"
  (
    taskset -c "$cpu_pool" python3 -m fuzzer.cli.experiment run \
      --execute --allow-formal --defer-summary \
      --experiment llm_ablation --configuration "$configuration" \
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
  --experiment llm_ablation --root "$run_root"
exit "$failed"
