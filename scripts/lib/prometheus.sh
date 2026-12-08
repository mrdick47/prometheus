# Shared helpers for Prometheus start/stop scripts.
# Sourced by the .sh launchers; not meant to be executed directly.
# shellcheck shell=bash

# POSIX host.conf helpers (same directory as this file).
# shellcheck source=hostconf.sh
. "$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/hostconf.sh"

prometheus_script_dir() {
  local src="${BASH_SOURCE[1]:-${BASH_SOURCE[0]}}"
  if [[ "${src}" != /* ]]; then
    src="${PWD}/${src}"
  fi
  (cd -- "$(dirname -- "${src}")" && pwd)
}

# Drive root: directory that contains config/ and scripts/.
# PROMETHEUS_ROOT (if set) wins, so tests can use a temp tree.
prometheus_detect_root() {
  if [[ -n "${PROMETHEUS_ROOT:-}" ]]; then
    (cd -- "${PROMETHEUS_ROOT}" && pwd)
    return
  fi
  local here root
  here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
  root="$(cd -- "${here}/../.." && pwd)"
  printf '%s\n' "${root}"
}

prometheus_log() {
  local level=$1
  shift
  local ts
  ts="$(date '+%Y-%m-%d %H:%M:%S')"
  local line="[${ts}] [${level}] $*"
  printf '%s\n' "${line}" >&2
  if [[ -n "${PROMETHEUS_LOG_FILE:-}" ]]; then
    mkdir -p "$(dirname -- "${PROMETHEUS_LOG_FILE}")"
    printf '%s\n' "${line}" >>"${PROMETHEUS_LOG_FILE}"
  fi
}

prometheus_die() {
  prometheus_log ERROR "$*"
  exit 1
}

# Richard, 2026-12-08: "If there are ever any missing files, they should be generated new."
# A config file the launchers and tools read that is missing is created from the repo default
# in scripts/defaults/ (scripts/ is deployed, config/ is not) and logged; an existing file is
# never overwritten.
PROMETHEUS_CONFIG_FILES=(prometheus.conf clone.conf host.conf index.conf sources.conf)

# Creates the missing config files with deployguard ensure-config, which places each file only
# if it is still absent (hard link, or renameat2 RENAME_NOREPLACE where hard links are not
# supported). Without Python, `ln` (a hard link, which also fails if the target exists) from a
# mktemp temp file does the same; when hard links are not supported either, the file is skipped
# and logged, never overwritten.
PROMETHEUS_PENDING_LOG=()

prometheus_find_python() {
  local c
  if [[ -n "${PROMETHEUS_PYTHON:-}" ]]; then
    if [[ -x "${PROMETHEUS_PYTHON}" ]] || command -v "${PROMETHEUS_PYTHON}" >/dev/null 2>&1; then
      printf '%s\n' "${PROMETHEUS_PYTHON}"
    fi
    return
  fi
  for c in "${PROMETHEUS_ROOT}/run/venv-index/bin/python" python3 python; do
    if command -v "$c" >/dev/null 2>&1 || [[ -x "$c" ]]; then
      printf '%s\n' "$c"
      return
    fi
  done
}

prometheus_restore_missing_configs() {
  local lib_dir scripts_dir defaults name target tmp py out rc
  lib_dir="$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
  scripts_dir="$(CDPATH='' cd -- "${lib_dir}/.." && pwd)"
  defaults="${scripts_dir}/defaults"
  PROMETHEUS_PENDING_LOG=()
  py="$(prometheus_find_python)"
  if [[ -n "${py}" ]]; then
    rc=0
    out="$(PYTHONPATH="${scripts_dir}${PYTHONPATH:+:${PYTHONPATH}}" \
      "${py}" -m prometheus_index.deployguard ensure-config "${PROMETHEUS_ROOT}" 2>&1)" || rc=$?
    while IFS= read -r line; do
      [[ -n "${line}" ]] && PROMETHEUS_PENDING_LOG+=("${line}")
    done <<<"${out}"
    # exit 0, or 3 when a file was skipped or has no default: both are reported, never retried
    # with another method. Exit 1 (python could not load the module) and other codes mean
    # ensure-config did not run: use hard links.
    if [[ "${rc}" -eq 0 || "${rc}" -eq 3 ]]; then
      return
    fi
    PROMETHEUS_PENDING_LOG+=("WARN ensure-config exited ${rc}; trying hard links instead")
  fi
  for name in "${PROMETHEUS_CONFIG_FILES[@]}"; do
    target="${PROMETHEUS_ROOT}/config/${name}"
    [[ -e "${target}" ]] && continue
    if [[ ! -f "${defaults}/${name}" ]]; then
      PROMETHEUS_PENDING_LOG+=("WARN config/${name} is missing and there is no default in ${defaults}")
      continue
    fi
    mkdir -p "${PROMETHEUS_ROOT}/config"
    tmp="$(mktemp "${PROMETHEUS_ROOT}/config/.${name}.XXXXXX")" || continue
    if ! cp -- "${defaults}/${name}" "${tmp}"; then
      rm -f -- "${tmp}"
      continue
    fi
    chmod --reference="${defaults}/${name}" "${tmp}" 2>/dev/null ||
      chmod 644 "${tmp}" 2>/dev/null || true   # mktemp makes 600; GNU --reference, BSD fallback
    if ln -- "${tmp}" "${target}" 2>/dev/null; then
      PROMETHEUS_PENDING_LOG+=("config/${name} was missing: created it from the repo default (scripts/defaults/${name})")
    elif [[ -e "${target}" ]]; then
      PROMETHEUS_PENDING_LOG+=("config/${name} appeared meanwhile: kept the existing file")
    else
      PROMETHEUS_PENDING_LOG+=("WARN config/${name} is missing and was not created: hard links are not supported here; nothing was overwritten")
    fi
    rm -f -- "${tmp}"
  done
}

prometheus_flush_pending_log() {
  local line
  local level
  for line in "${PROMETHEUS_PENDING_LOG[@]:-}"; do
    [[ -n "${line}" ]] || continue
    level=INFO
    if [[ "${line}" = "WARN "* ]]; then
      level=WARN
      line="${line#WARN }"
    fi
    prometheus_log "${level}" "${line}"
  done
  PROMETHEUS_PENDING_LOG=()
}

# Load KEY=VALUE from config, then let the environment override.
prometheus_load_config() {
  local conf="${PROMETHEUS_ROOT}/config/prometheus.conf"
  if [[ ! -f "${conf}" ]]; then
    prometheus_die "config not found: ${conf}"
  fi
  local line key value
  while IFS= read -r line || [[ -n "${line}" ]]; do
    line="${line%$'\r'}"
    case "${line}" in
      ""|\#*) continue ;;
    esac
    key="${line%%=*}"
    value="${line#*=}"
    key="${key%"${key##*[![:space:]]}"}"
    key="${key#"${key%%[![:space:]]*}"}"
    if [[ -z "${key}" || "${key}" == "${line}" ]]; then
      continue
    fi
    # Only set when the environment has not already provided a value.
    if ! declare -p "${key}" >/dev/null 2>&1; then
      printf -v "${key}" '%s' "${value}"
    fi
  done <"${conf}"
}

prometheus_apply_defaults() {
  PROMETHEUS_BIND="${PROMETHEUS_BIND:-0.0.0.0}"
  KIWIX_PORT="${KIWIX_PORT:-8080}"
  KIWIX_HEALTH_PATH="${KIWIX_HEALTH_PATH:-/}"
  LLAMAFILE_PORT="${LLAMAFILE_PORT:-8081}"
  LLAMAFILE_HEALTH_PATH="${LLAMAFILE_HEALTH_PATH:-/v1/models}"
  LLAMAFILE_ARGS="${LLAMAFILE_ARGS:---server}"
  RAG_PORT="${RAG_PORT:-8082}"
  RAG_HEALTH_PATH="${RAG_HEALTH_PATH:-/}"
  RAG_SERVER="${RAG_SERVER:-}"
  HEALTH_TIMEOUT_SEC="${HEALTH_TIMEOUT_SEC:-45}"
  HEALTH_POLL_SEC="${HEALTH_POLL_SEC:-0.5}"
  LIBRARY_DIR="${LIBRARY_DIR:-library}"
  APPS_DIR="${APPS_DIR:-apps}"
  MODELS_DIR="${MODELS_DIR:-models}"
  INDEX_DIR="${INDEX_DIR:-index}"
  RUN_DIR="${RUN_DIR:-run}"
  LOG_DIR="${LOG_DIR:-run/logs}"
  KIWIX_SERVE="${KIWIX_SERVE:-}"
  LLAMAFILE="${LLAMAFILE:-}"
  HIGH_MIN_RAM_GB="${HIGH_MIN_RAM_GB:-32}"
  HIGH_REQUIRES_DISCRETE_GPU="${HIGH_REQUIRES_DISCRETE_GPU:-1}"
  MID_MIN_RAM_GB="${MID_MIN_RAM_GB:-16}"
  MID_GPU_MIN_RAM_GB="${MID_GPU_MIN_RAM_GB:-8}"
  LOW_MIN_RAM_GB="${LOW_MIN_RAM_GB:-8}"
}

prometheus_abs() {
  local p=$1
  if [[ -z "${p}" ]]; then
    printf '%s\n' ""
    return
  fi
  if [[ "${p}" = /* ]]; then
    printf '%s\n' "${p}"
  else
    printf '%s\n' "${PROMETHEUS_ROOT}/${p}"
  fi
}

prometheus_prepare_runtime() {
  LIBRARY_DIR="$(prometheus_abs "${LIBRARY_DIR}")"
  APPS_DIR="$(prometheus_abs "${APPS_DIR}")"
  MODELS_DIR="$(prometheus_abs "${MODELS_DIR}")"
  INDEX_DIR="$(prometheus_abs "${INDEX_DIR}")"
  RUN_DIR="$(prometheus_abs "${RUN_DIR}")"
  LOG_DIR="$(prometheus_abs "${LOG_DIR}")"
  mkdir -p "${RUN_DIR}" "${LOG_DIR}"
  KIWIX_PID_FILE="${RUN_DIR}/kiwix-serve.pid"
  LLAMAFILE_PID_FILE="${RUN_DIR}/llamafile.pid"
  RAG_PID_FILE="${RUN_DIR}/rag.pid"
  PROMETHEUS_LOG_FILE="${LOG_DIR}/prometheus.log"
}

prometheus_os_arch() {
  local uname_s uname_m os arch
  uname_s="$(uname -s)"
  uname_m="$(uname -m)"
  case "${uname_s}" in
    Linux) os=linux ;;
    Darwin) os=darwin ;;
    MINGW*|MSYS*|CYGWIN*) os=windows ;;
    *) os=linux ;;
  esac
  case "${uname_m}" in
    x86_64|amd64) arch=x86_64 ;;
    aarch64|arm64) arch=arm64 ;;
    *) arch="${uname_m}" ;;
  esac
  printf '%s-%s\n' "${os}" "${arch}"
}

prometheus_find_exe() {
  # Usage: prometheus_find_exe VARNAME name name.exe ...
  local dest=$1
  shift
  local name cand
  for name in "$@"; do
    for cand in \
      "${APPS_DIR}/${name}" \
      "${APPS_DIR}/$(prometheus_os_arch)/${name}" \
      "${APPS_DIR}/macos/${name}" \
      "${APPS_DIR}/linux/${name}" \
      "${APPS_DIR}/windows/${name}"
    do
      if [[ -e "${cand}" ]]; then
        printf -v "${dest}" '%s' "${cand}"
        return 0
      fi
    done
  done
  return 1
}

prometheus_resolve_kiwix() {
  if [[ -n "${KIWIX_SERVE}" ]]; then
    KIWIX_SERVE="$(prometheus_abs "${KIWIX_SERVE}")"
    if [[ ! -e "${KIWIX_SERVE}" ]]; then
      prometheus_die "KIWIX_SERVE not found: ${KIWIX_SERVE}"
    fi
    return
  fi
  if prometheus_find_exe KIWIX_SERVE kiwix-serve kiwix-serve.exe; then
    return
  fi
  prometheus_die "kiwix-serve not found under ${APPS_DIR} (set KIWIX_SERVE in config or the environment)"
}

prometheus_resolve_llamafile_runtime() {
  if [[ -n "${LLAMAFILE}" ]]; then
    LLAMAFILE="$(prometheus_abs "${LLAMAFILE}")"
    if [[ ! -e "${LLAMAFILE}" ]]; then
      return 1
    fi
    return 0
  fi
  prometheus_find_exe LLAMAFILE llamafile llamafile.exe
}

# List ZIM files into the KIWIX_ZIMS array.
prometheus_list_zims() {
  KIWIX_ZIMS=()
  local f
  if [[ -d "${LIBRARY_DIR}" ]]; then
    while IFS= read -r -d '' f; do
      KIWIX_ZIMS+=("${f}")
    done < <(find "${LIBRARY_DIR}" -maxdepth 1 -type f \( -name '*.zim' -o -name '*.ZIM' \) -print0)
  fi
}

prometheus_url() {
  local port=$1
  local path=$2
  if [[ "${path}" != /* ]]; then
    path="/${path}"
  fi
  printf 'http://127.0.0.1:%s%s\n' "${port}" "${path}"
}

# HTTP GET; success means status 2xx or 3xx.
prometheus_http_ok() {
  local url=$1
  local timeout=${2:-5}
  if command -v curl >/dev/null 2>&1; then
    curl -fsS -m "${timeout}" -o /dev/null "${url}" 2>/dev/null
    return
  fi
  if command -v wget >/dev/null 2>&1; then
    wget -q -T "${timeout}" -O /dev/null "${url}" 2>/dev/null
    return
  fi
  python3 - "${url}" "${timeout}" <<'PY'
import sys, urllib.request
url, timeout = sys.argv[1], float(sys.argv[2])
try:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        sys.exit(0 if getattr(r, "status", 200) < 400 else 1)
except Exception:
    sys.exit(1)
PY
}

# prometheus_wait_healthy NAME PORT PATH TIMEOUT_SEC [PID_FILE]
prometheus_wait_healthy() {
  local name=$1
  local port=$2
  local path=$3
  local timeout=$4
  local url
  url="$(prometheus_url "${port}" "${path}")"
  local pid_file=${5:-} pid start now
  start="$(date +%s)"
  while true; do
    if prometheus_http_ok "${url}" 3; then
      prometheus_log INFO "${name} is healthy at ${url}"
      return 0
    fi
    # with a PID file, give up as soon as that process has exited
    if [[ -n "${pid_file}" ]] && pid="$(prometheus_read_pid "${pid_file}")" \
        && ! prometheus_pid_running "${pid}"; then
      prometheus_log ERROR "${name} (PID ${pid}) exited before it became healthy at ${url}"
      return 1
    fi
    now="$(date +%s)"
    if (( now - start >= timeout )); then
      prometheus_log ERROR "${name} did not become healthy at ${url} within ${timeout}s"
      return 1
    fi
    # HEALTH_POLL_SEC may be fractional; sleep accepts that on bash/coreutils and macOS.
    sleep "${HEALTH_POLL_SEC}"
  done
}

prometheus_pid_running() {
  local pid=$1
  [[ -n "${pid}" ]] && kill -0 "${pid}" 2>/dev/null
}

prometheus_read_pid() {
  local file=$1
  if [[ ! -f "${file}" ]]; then
    return 1
  fi
  local pid
  pid="$(tr -d '[:space:]' <"${file}")"
  if [[ -z "${pid}" ]]; then
    return 1
  fi
  printf '%s\n' "${pid}"
}

prometheus_is_alive() {
  local pid_file=$1
  local port=$2
  local path=$3
  local pid
  if pid="$(prometheus_read_pid "${pid_file}")"; then
    if prometheus_pid_running "${pid}"; then
      return 0
    fi
  fi
  prometheus_http_ok "$(prometheus_url "${port}" "${path}")" 2
}

# Start a command in the background, record its PID, and do not use a
# shell pipeline so the PID is the real process.
prometheus_priority_prefix() {
  PROMETHEUS_PRIORITY_PREFIX=()
  if command -v nice >/dev/null 2>&1 && [[ -n "${HOST_NICE:-}" ]]; then
    PROMETHEUS_PRIORITY_PREFIX+=(nice -n "${HOST_NICE}")
  fi
  if command -v ionice >/dev/null 2>&1 && [[ -n "${HOST_IONICE_CLASS:-}" ]]; then
    if [[ "${HOST_IONICE_CLASS}" != "3" && -n "${HOST_IONICE_CLASSDATA:-}" ]]; then
      PROMETHEUS_PRIORITY_PREFIX+=(ionice -c "${HOST_IONICE_CLASS}" -n "${HOST_IONICE_CLASSDATA}")
    else
      PROMETHEUS_PRIORITY_PREFIX+=(ionice -c "${HOST_IONICE_CLASS}")
    fi
  fi
}

prometheus_spawn() {
  local pid_file=$1
  local log_file=$2
  shift 2
  # Make the binary executable if we own it (llamafile downloads often
  # need this once; ignore failure on noexec or foreign bits).
  if [[ -f "$1" && ! -x "$1" ]]; then
    chmod +x "$1" 2>/dev/null || true
  fi
  if [[ "${PROMETHEUS_SPAWN_NICE:-0}" = "1" ]]; then
    prometheus_priority_prefix
    nohup "${PROMETHEUS_PRIORITY_PREFIX[@]}" "$@" >>"${log_file}" 2>&1 &
  else
    nohup "$@" >>"${log_file}" 2>&1 &
  fi
  local pid=$!
  printf '%s\n' "${pid}" >"${pid_file}"
  printf '%s\n' "${pid}"
}

prometheus_start_library() {
  if prometheus_is_alive "${KIWIX_PID_FILE}" "${KIWIX_PORT}" "${KIWIX_HEALTH_PATH}"; then
    prometheus_log INFO "kiwix-serve is already running"
    return 0
  fi
  prometheus_resolve_kiwix
  prometheus_list_zims
  if [[ ${#KIWIX_ZIMS[@]} -eq 0 ]]; then
    prometheus_die "no .zim files in ${LIBRARY_DIR}; cannot start the library"
  fi
  local log="${LOG_DIR}/kiwix-serve.log"
  prometheus_log INFO "starting kiwix-serve on port ${KIWIX_PORT} with ${#KIWIX_ZIMS[@]} ZIM file(s)"
  prometheus_spawn "${KIWIX_PID_FILE}" "${log}" \
    "${KIWIX_SERVE}" --port "${KIWIX_PORT}" --address "${PROMETHEUS_BIND}" \
    "${KIWIX_ZIMS[@]}" >/dev/null
  if ! prometheus_wait_healthy "kiwix-serve" "${KIWIX_PORT}" "${KIWIX_HEALTH_PATH}" "${HEALTH_TIMEOUT_SEC}" "${KIWIX_PID_FILE}"; then
    prometheus_log ERROR "kiwix-serve failed to start; see ${log}"
    return 1
  fi
}

# RAM in whole GiB (1024^3). Returns 0 on failure after printing 0.
prometheus_ram_gb() {
  if [[ -n "${PROMETHEUS_RAM_GB:-}" ]]; then
    printf '%s\n' "${PROMETHEUS_RAM_GB}"
    return
  fi
  local bytes=0
  case "$(uname -s)" in
    Linux)
      local kb
      kb="$(awk '/^MemTotal:/ {print $2; exit}' /proc/meminfo 2>/dev/null || true)"
      if [[ -n "${kb}" ]]; then
        bytes=$((kb * 1024))
      fi
      ;;
    Darwin)
      bytes="$(sysctl -n hw.memsize 2>/dev/null || echo 0)"
      ;;
  esac
  if [[ -z "${bytes}" || "${bytes}" -le 0 ]]; then
    printf '0\n'
    return
  fi
  printf '%s\n' $((bytes / 1024 / 1024 / 1024))
}

# Sets PROMETHEUS_HAS_DISCRETE_GPU to 1 or 0, and PROMETHEUS_GPU_NOTE.
prometheus_detect_gpu() {
  if [[ -n "${PROMETHEUS_FORCE_GPU:-}" ]]; then
    PROMETHEUS_HAS_DISCRETE_GPU="${PROMETHEUS_FORCE_GPU}"
    PROMETHEUS_GPU_NOTE="forced (${PROMETHEUS_FORCE_GPU})"
    return
  fi
  PROMETHEUS_HAS_DISCRETE_GPU=0
  PROMETHEUS_GPU_NOTE="none detected"
  case "$(uname -s)" in
    Linux)
      if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi >/dev/null 2>&1; then
        PROMETHEUS_HAS_DISCRETE_GPU=1
        PROMETHEUS_GPU_NOTE="NVIDIA (nvidia-smi)"
        return
      fi
      if command -v lspci >/dev/null 2>&1; then
        local pci
        pci="$(lspci 2>/dev/null | grep -Ei 'VGA|3D|Display' || true)"
        if printf '%s\n' "${pci}" | grep -Ei 'NVIDIA|AMD|ATI|Radeon' >/dev/null; then
          PROMETHEUS_HAS_DISCRETE_GPU=1
          PROMETHEUS_GPU_NOTE="$(printf '%s\n' "${pci}" | grep -Ei 'NVIDIA|AMD|ATI|Radeon' | head -n 1)"
          return
        fi
        if [[ -n "${pci}" ]]; then
          PROMETHEUS_GPU_NOTE="$(printf '%s\n' "${pci}" | head -n 1)"
        fi
      fi
      ;;
    Darwin)
      local sp
      sp="$(system_profiler SPDisplaysDataType 2>/dev/null || true)"
      if printf '%s\n' "${sp}" | grep -Ei 'Chipset Model:.*(Radeon|NVIDIA|GeForce|AMD)' >/dev/null; then
        PROMETHEUS_HAS_DISCRETE_GPU=1
        PROMETHEUS_GPU_NOTE="$(printf '%s\n' "${sp}" | grep -Ei 'Chipset Model:' | head -n 1 | sed 's/^ *//')"
        return
      fi
      # Apple Silicon has a capable integrated/unified GPU. Treat a
      # 32 GB+ Mac as high-eligible (unified memory) and smaller
      # Apple-Silicon Macs as mid-eligible when RAM also qualifies.
      if printf '%s\n' "${sp}" | grep -Ei 'Chipset Model:.*(Apple|M[0-9])' >/dev/null; then
        PROMETHEUS_HAS_DISCRETE_GPU=1
        PROMETHEUS_GPU_NOTE="Apple Silicon unified GPU"
        return
      fi
      if [[ -n "${sp}" ]]; then
        PROMETHEUS_GPU_NOTE="$(printf '%s\n' "${sp}" | grep -Ei 'Chipset Model:' | head -n 1 | sed 's/^ *//')"
      fi
      ;;
  esac
}

# nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits prints MiB per GPU.
# Prints the largest GPU in GiB (one decimal), or 0.
prometheus_parse_nvidia_smi_memory() {
  awk '
    { gsub(/\r/, ""); gsub(/^[ \t]+|[ \t]+$/, "")
      if ($0 ~ /^[0-9]+(\.[0-9]+)?([ \t]*(MiB|MB))?$/) {
        mib = $0 + 0
        if (mib > best) best = mib
      } }
    END { printf "%.1f\n", best / 1024 }'
}

prometheus_nvidia_vram_gb() {
  if [[ -n "${PROMETHEUS_VRAM_GB:-}" ]]; then
    if [[ ! "${PROMETHEUS_VRAM_GB}" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
      echo "PROMETHEUS_VRAM_GB must be a number of GiB (0 or more), got '${PROMETHEUS_VRAM_GB}'" >&2
      return 2
    fi
    printf '%s\n' "${PROMETHEUS_VRAM_GB}"
    return
  fi
  if command -v nvidia-smi >/dev/null 2>&1; then
    nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2>/dev/null \
      | prometheus_parse_nvidia_smi_memory
    return
  fi
  printf '0\n'
}

prometheus_cpu_threads() {
  if [[ -n "${PROMETHEUS_CPU_THREADS:-}" ]]; then
    printf '%s\n' "${PROMETHEUS_CPU_THREADS}"
    return
  fi
  if command -v nproc >/dev/null 2>&1; then
    nproc
    return
  fi
  getconf _NPROCESSORS_ONLN 2>/dev/null || printf '1\n'
}

prometheus_ge() {
  awk -v a="$1" -v b="$2" 'BEGIN { exit !(a + 0 >= b + 0) }'
}

# Three chat tiers (Rick 2026-12-07): high = NVIDIA GPU >= HIGH_MIN_VRAM_GB (12) VRAM;
# mid = NVIDIA GPU >= MID_MIN_VRAM_GB (6) VRAM, or a strong CPU (>= MID_CPU_MIN_THREADS 12
# logical processors) with >= MID_CPU_MIN_RAM_GB (32) RAM; low = everything else (CPU-only).
# Picks the highest tier that fits. Sets CHAT_TIER and CHAT_TIER_REASON.
prometheus_select_chat_tier() {
  local ram_gb vram_gb threads high_vram mid_vram mid_cpu_ram mid_cpu_threads hw
  ram_gb="$(prometheus_ram_gb)"
  vram_gb="$(prometheus_nvidia_vram_gb)" || return 2
  threads="$(prometheus_cpu_threads)"
  high_vram="${HIGH_MIN_VRAM_GB:-12}"
  mid_vram="${MID_MIN_VRAM_GB:-6}"
  mid_cpu_ram="${MID_CPU_MIN_RAM_GB:-32}"
  mid_cpu_threads="${MID_CPU_MIN_THREADS:-12}"
  hw="NVIDIA VRAM ${vram_gb} GiB, RAM ${ram_gb} GiB, CPU threads ${threads}"
  if prometheus_ge "${vram_gb}" "${high_vram}"; then
    CHAT_TIER="high"
    CHAT_TIER_REASON="auto: ${hw}; VRAM >= ${high_vram} GiB"
  elif prometheus_ge "${vram_gb}" "${mid_vram}"; then
    CHAT_TIER="mid"
    CHAT_TIER_REASON="auto: ${hw}; VRAM >= ${mid_vram} GiB and < ${high_vram} GiB"
  elif prometheus_ge "${ram_gb}" "${mid_cpu_ram}" && prometheus_ge "${threads}" "${mid_cpu_threads}"; then
    CHAT_TIER="mid"
    CHAT_TIER_REASON="auto: ${hw}; strong CPU with lots of RAM (>= ${mid_cpu_threads} threads, >= ${mid_cpu_ram} GiB RAM)"
  else
    CHAT_TIER="low"
    CHAT_TIER_REASON="auto: ${hw}; CPU-only or small GPU, below the mid tier"
  fi
}

prometheus_write_tier_state() {
  local tier=$1 reason=$2
  reason="${reason//\\/\\\\}"
  reason="${reason//\"/\\\"}"
  printf '{"tier":"%s","tier_reason":"%s"}\n' "${tier}" "${reason}" >"${RUN_DIR}/ai-tier.json" 2>/dev/null || true
}

prometheus_select_tier() {
  local ram_gb gpu
  ram_gb="$(prometheus_ram_gb)"
  prometheus_detect_gpu
  gpu="${PROMETHEUS_HAS_DISCRETE_GPU}"
  prometheus_log INFO "hardware: RAM=${ram_gb} GiB, gpu=${PROMETHEUS_GPU_NOTE}"

  if [[ "${ram_gb}" -ge "${HIGH_MIN_RAM_GB}" ]]; then
    if [[ "${HIGH_REQUIRES_DISCRETE_GPU}" != "1" || "${gpu}" = "1" ]]; then
      printf 'high\n'
      return
    fi
  fi
  if [[ "${ram_gb}" -ge "${MID_MIN_RAM_GB}" ]]; then
    printf 'mid\n'
    return
  fi
  if [[ "${gpu}" = "1" && "${ram_gb}" -ge "${MID_GPU_MIN_RAM_GB}" ]]; then
    printf 'mid\n'
    return
  fi
  if [[ "${ram_gb}" -ge "${LOW_MIN_RAM_GB}" ]]; then
    printf 'low\n'
    return
  fi
  printf 'none\n'
}

# Find a model for a tier. Sets MODEL_BIN and MODEL_KIND (llamafile|gguf).
# First model file in models/<tier>, by name: *.llamafile first, then *.gguf. A multimodal
# projector (*mmproj*, any case) is a companion file, never the model.
prometheus_find_model() {
  local tier=$1
  local dir="${MODELS_DIR}/${tier}"
  MODEL_BIN=""
  MODEL_KIND=""
  if [[ ! -d "${dir}" ]]; then
    return 1
  fi
  local f
  while IFS= read -r -d '' f; do
    MODEL_BIN="${f}"
    MODEL_KIND=llamafile
    return 0
  done < <(find "${dir}" -maxdepth 1 -type f ! -iname '*mmproj*' \
    \( -name '*.llamafile' -o -name '*.llamafile.exe' \) -print0 | sort -z)
  while IFS= read -r -d '' f; do
    MODEL_BIN="${f}"
    MODEL_KIND=gguf
    return 0
  done < <(find "${dir}" -maxdepth 1 -type f ! -iname '*mmproj*' -name '*.gguf' -print0 | sort -z)
  return 1
}

# First model in models/<tier> for the tier itself (used by callers that step down one tier
# at a time). Sets SELECTED_TIER.
prometheus_resolve_tier_model() {
  local tier=$1
  if prometheus_find_model "${tier}"; then
    SELECTED_TIER="${tier}"
    return 0
  fi
  SELECTED_TIER=""
  MODEL_BIN=""
  MODEL_KIND=""
  return 1
}

# Flags that older llamafile versions accepted and the pinned llamafile 0.10.7 rejects with
# "error: invalid argument: <flag>". Checked against the 0.10.7 source (llamafile/args.cpp):
# --server, --chat and --cli are its mode flags; --nobrowser is not known there or in llama.cpp.
LLAMAFILE_UNSUPPORTED_FLAGS=(--nobrowser)

# Pure: splits LLAMAFILE_ARGS tokens into PROMETHEUS_LLAMAFILE_KEPT and
# PROMETHEUS_LLAMAFILE_DROPPED (unsupported flags, also in the --flag=value form). Existing
# drive configs that still say --nobrowser keep working.
prometheus_split_llamafile_args() {
  local t k u drop
  PROMETHEUS_LLAMAFILE_KEPT=()
  PROMETHEUS_LLAMAFILE_DROPPED=()
  for t in "$@"; do
    k="${t%%=*}"
    k="$(printf '%s' "${k}" | tr '[:upper:]' '[:lower:]')"
    drop=0
    for u in "${LLAMAFILE_UNSUPPORTED_FLAGS[@]}"; do
      [[ "${k}" = "${u}" ]] && drop=1
    done
    if [[ "${drop}" = 1 ]]; then
      PROMETHEUS_LLAMAFILE_DROPPED+=("${t}")
    else
      PROMETHEUS_LLAMAFILE_KEPT+=("${t}")
    fi
  done
}

# First non-empty line of llamafile's stderr file (<log>.err), else of the log itself (the
# shell launchers merge stderr into llamafile.log). Nothing when neither has one.
prometheus_llamafile_error_line() {
  local log=$1 f line
  for f in "${log}.err" "${log}"; do
    [[ -f "${f}" ]] || continue
    while IFS= read -r line || [[ -n "${line}" ]]; do
      line="${line%$'\r'}"
      if [[ -n "${line//[[:space:]]/}" ]]; then
        printf '%s\n' "${line}"
        return
      fi
    done <"${f}"
  done
}

# " (llamafile: <first stderr line>)" for the tier-fallback messages, or nothing.
prometheus_llamafile_error_suffix() {
  local line
  line="$(prometheus_llamafile_error_line "${LOG_DIR}/llamafile.log")"
  [[ -n "${line}" ]] && printf ' (llamafile: %s)' "${line}"
}

# Full GPU offload for llamafile 0.10.7 (docs/support.md: NVIDIA and AMD need "-ngl 999" for
# maximum offloading; Apple Metal offloads by default; llamafile silently falls back to the
# CPU when no GPU backend can be set up). LLAMAFILE_GPU_OFFLOAD (config/prometheus.conf):
# auto (default) | always | never.
LLAMAFILE_GPU_OFFLOAD_ARGS=(-ngl 999)

# Pure: true when one of the tokens already chooses GPU layers or the backend, in any form:
# "-ngl 0", "-ngl=999", "--gpu-layers=0", "--n-gpu-layers", "--gpu disabled", "--gpu=auto",
# "--cpu".
prometheus_llamafile_args_set_gpu() {
  local t k
  for t in "$@"; do
    k="${t%%=*}"
    k="$(printf '%s' "${k}" | tr '[:upper:]_' '[:lower:]-')"
    case "${k}" in
      -ngl|--gpu-layers|--n-gpu-layers|--gpu|--cpu) return 0 ;;
    esac
  done
  return 1
}

# Pure decision. Arguments: MODE (LLAMAFILE_GPU_OFFLOAD), GPU_TIER (1 = the selected tier runs
# on a GPU: NVIDIA VRAM > 0 or a detected GPU; 0 = CPU tier), then the LLAMAFILE_ARGS tokens.
# Prints "-ngl" and "999" (one per line) only when MODE is always, or MODE is auto and
# GPU_TIER is 1; never when the tokens already set a GPU option, and never for MODE never.
prometheus_gpu_offload_decision() {
  local mode=$1 gpu_tier=$2
  shift 2
  mode="$(printf '%s' "${mode}" | tr '[:upper:]' '[:lower:]')"
  case "${mode}" in
    always) ;;
    auto) [[ "${gpu_tier}" = "1" ]] || return 0 ;;
    *) return 0 ;;
  esac
  if prometheus_llamafile_args_set_gpu "$@"; then
    return 0
  fi
  printf '%s\n' "${LLAMAFILE_GPU_OFFLOAD_ARGS[@]}"
}

# 1 when NVIDIA VRAM > 0 or a discrete / Apple GPU is detected, else 0.
prometheus_gpu_tier_detected() {
  local vram
  vram="$(prometheus_nvidia_vram_gb 2>/dev/null || printf '0')"
  if [[ "${vram}" =~ ^[0-9]+(\.[0-9]+)?$ ]] && prometheus_ge "${vram}" 0.1; then
    printf '1\n'
    return
  fi
  prometheus_detect_gpu
  if [[ "${PROMETHEUS_HAS_DISCRETE_GPU}" = "1" ]]; then
    printf '1\n'
  else
    printf '0\n'
  fi
}

# Prints the GPU offload arguments to append for this computer (nothing when none).
prometheus_gpu_offload_args() {
  local mode="${LLAMAFILE_GPU_OFFLOAD:-auto}" gpu_tier
  case "$(printf '%s' "${mode}" | tr '[:upper:]' '[:lower:]')" in
    auto|always|never) ;;
    *)
      prometheus_log WARN "LLAMAFILE_GPU_OFFLOAD=${mode} is not auto, always or never; using auto"
      mode=auto
      ;;
  esac
  gpu_tier="$(prometheus_gpu_tier_detected)"
  prometheus_gpu_offload_decision "${mode}" "${gpu_tier}" "$@"
}

prometheus_next_tier() {
  case "$1" in
    high) printf 'mid\n' ;;
    mid) printf 'low\n' ;;
    *) printf '' ;;
  esac
}

prometheus_library_healthy() {
  prometheus_http_ok "$(prometheus_url "${KIWIX_PORT}" "${KIWIX_HEALTH_PATH}")" 3
}

prometheus_config_setting() {
  local name=$1
  if declare -p "${name}" >/dev/null 2>&1; then
    printf '%s\n' "${!name}"
  fi
}

# Seconds to wait for llamafile to become healthy, by tier. The high tier (9B) can take well
# over the general HEALTH_TIMEOUT_SEC (45) on a GPU such as an RTX 4070 Ti SUPER, so it gets
# 180 by default. LLAMAFILE_HEALTH_TIMEOUT (config/prometheus.conf) overrides every tier;
# LLAMAFILE_HEALTH_TIMEOUT_HIGH / _MID / _LOW override one tier. A bad value is ignored (WARN).
prometheus_llamafile_health_timeout() {
  local tier=$1 name value
  local upper
  upper="$(printf '%s' "${tier}" | tr '[:lower:]' '[:upper:]')"
  for name in "LLAMAFILE_HEALTH_TIMEOUT_${upper}" LLAMAFILE_HEALTH_TIMEOUT; do
    value="$(prometheus_config_setting "${name}")"
    value="${value//[[:space:]]/}"
    [[ -z "${value}" ]] && continue
    if [[ "${value}" =~ ^[0-9]+$ ]] && (( value > 0 )); then
      printf '%s\n' "${value}"
      return
    fi
    prometheus_log WARN "${name}=${value} is not a positive number of seconds; ignored"
  done
  case "${tier}" in
    high) printf '180\n' ;;
    mid|low) printf '45\n' ;;
    *) printf '%s\n' "${HEALTH_TIMEOUT_SEC}" ;;
  esac
}

# Start the model found by prometheus_resolve_tier_model.
# Prints up | loading (process alive, not healthy yet) | failed.
prometheus_start_llamafile_once() {
  local cmd=()
  if [[ "${MODEL_KIND}" = "llamafile" ]]; then
    cmd=("${MODEL_BIN}")
  else
    if ! prometheus_resolve_llamafile_runtime; then
      prometheus_log ERROR "found ${MODEL_BIN} but no llamafile runtime in ${APPS_DIR}"
      LLAMAFILE_START_RESULT="failed"
      return
    fi
    cmd=("${LLAMAFILE}" -m "${MODEL_BIN}")
  fi
  # shellcheck disable=SC2206
  local raw_extra=( ${LLAMAFILE_ARGS} )
  local extra=() dropped=() t
  prometheus_split_llamafile_args "${raw_extra[@]}"
  for t in "${PROMETHEUS_LLAMAFILE_DROPPED[@]:-}"; do
    [[ -n "${t}" ]] && prometheus_log WARN "LLAMAFILE_ARGS: dropping ${t}, which llamafile 0.10.7 rejects (invalid argument)"
  done
  extra=( "${PROMETHEUS_LLAMAFILE_KEPT[@]:-}" )
  if [[ "${#extra[@]}" -eq 1 && -z "${extra[0]}" ]]; then
    extra=()
  fi
  local gpu=() g
  while IFS= read -r g; do
    [[ -n "${g}" ]] && gpu+=("${g}")
  done < <(prometheus_gpu_offload_args "${extra[@]}")
  local gpu_note="no -ngl (CPU, or set in LLAMAFILE_ARGS)"
  [[ "${#gpu[@]}" -gt 0 ]] && gpu_note="GPU offload ${gpu[*]}"
  local log="${LOG_DIR}/llamafile.log"
  prometheus_log INFO "starting llamafile tier=${SELECTED_TIER} kind=${MODEL_KIND} port=${LLAMAFILE_PORT} model=${MODEL_BIN}; ${gpu_note}"
  PROMETHEUS_SPAWN_NICE=1 prometheus_spawn "${LLAMAFILE_PID_FILE}" "${log}" \
    "${cmd[@]}" "${extra[@]}" "${gpu[@]}" --host "${PROMETHEUS_BIND}" --port "${LLAMAFILE_PORT}" >/dev/null
  local timeout
  timeout="$(prometheus_llamafile_health_timeout "${SELECTED_TIER}")"
  if prometheus_wait_healthy "llamafile" "${LLAMAFILE_PORT}" "${LLAMAFILE_HEALTH_PATH}" "${timeout}" "${LLAMAFILE_PID_FILE}"; then
    LLAMAFILE_START_RESULT="up"
    return
  fi
  local pid
  if pid="$(prometheus_read_pid "${LLAMAFILE_PID_FILE}")" && prometheus_pid_running "${pid}"; then
    LLAMAFILE_START_RESULT="loading"
    return
  fi
  prometheus_log ERROR "llamafile failed to start; see ${log}. The library is unaffected."
  LLAMAFILE_START_RESULT="failed"
}

# -Tier low|mid|high|auto. auto picks the highest tier that fits. When the chosen tier has no
# model, or its model fails to load or become healthy, fall back one tier at a time
# (high -> mid -> low). A model that is still loading is left alone.
# Writes run/ai-tier.json (tier, tier_reason) for the chat server's /health.
prometheus_start_llamafile() {
  local requested=$1 tier reason next
  case "${requested}" in
    high|mid|low) tier="${requested}"; reason="requested -Tier ${requested}" ;;
    *)
      prometheus_select_chat_tier || return 2   # bad PROMETHEUS_VRAM_GB: message already printed
      tier="${CHAT_TIER}"
      reason="${CHAT_TIER_REASON}"
      ;;
  esac
  if prometheus_is_alive "${LLAMAFILE_PID_FILE}" "${LLAMAFILE_PORT}" "${LLAMAFILE_HEALTH_PATH}"; then
    prometheus_log INFO "llamafile is already running"
    return 0
  fi
  while [[ -n "${tier}" ]]; do
    if ! prometheus_resolve_tier_model "${tier}"; then
      next="$(prometheus_next_tier "${tier}")"
      if [[ -n "${next}" ]]; then
        reason="${reason}; no model in models/${tier}, trying ${next}"
        tier="${next}"
        continue
      fi
      prometheus_log ERROR "no llamafile or GGUF found in ${MODELS_DIR}/low"
      prometheus_write_tier_state "none" "${reason}; no model in models/low"
      return 1
    fi
    prometheus_start_llamafile_once
    case "${LLAMAFILE_START_RESULT}" in
      up)
        prometheus_write_tier_state "${tier}" "${reason}"
        return 0
        ;;
      loading)
        prometheus_write_tier_state "${tier}" "${reason}; model still loading"
        return 1
        ;;
    esac
    prometheus_stop_pid "llamafile" "${LLAMAFILE_PID_FILE}" || true
    next="$(prometheus_next_tier "${tier}")"
    if [[ -n "${next}" ]]; then
      reason="${reason}; ${tier} tier failed to load$(prometheus_llamafile_error_suffix), fell back to ${next}"
      tier="${next}"
      continue
    fi
    prometheus_write_tier_state "none" "${reason}; low tier failed to load$(prometheus_llamafile_error_suffix)"
    return 1
  done
  return 1
}

prometheus_start_rag() {
  if [[ -z "${RAG_SERVER}" ]]; then
    prometheus_log INFO "RAG server not configured; skipping (library and llamafile stay up)"
    return 0
  fi
  if prometheus_is_alive "${RAG_PID_FILE}" "${RAG_PORT}" "${RAG_HEALTH_PATH}"; then
    prometheus_log INFO "RAG server is already running"
    return 0
  fi
  local rag
  rag="$(prometheus_abs "${RAG_SERVER}")"
  if [[ ! -e "${rag}" ]]; then
    prometheus_log ERROR "RAG_SERVER not found: ${rag}; leaving library and llamafile up"
    return 1
  fi
  local log="${LOG_DIR}/rag.log"
  prometheus_log INFO "starting RAG server on port ${RAG_PORT}"
  prometheus_spawn "${RAG_PID_FILE}" "${log}" \
    "${rag}" --port "${RAG_PORT}" --host "${PROMETHEUS_BIND}" >/dev/null
  if ! prometheus_wait_healthy "RAG" "${RAG_PORT}" "${RAG_HEALTH_PATH}" "${HEALTH_TIMEOUT_SEC}" "${RAG_PID_FILE}"; then
    prometheus_log ERROR "RAG server failed to start; see ${log}. The library and llamafile are unaffected."
    return 1
  fi
}

# Start AI only after the library is healthy. Never stops kiwix on failure.
# Returns 0 if AI is up (RAG may have been skipped or failed).
# Returns 2 if the library is not healthy (AI not attempted).
# Returns 1 if llamafile failed.
prometheus_start_ai() {
  local tier=$1
  if ! prometheus_library_healthy; then
    prometheus_log ERROR "library is not healthy at $(prometheus_url "${KIWIX_PORT}" "${KIWIX_HEALTH_PATH}"); start it first with start-library. AI was not started."
    return 2
  fi
  if ! prometheus_start_llamafile "${tier}"; then
    return 1
  fi
  # RAG is a further add-on. Its failure must not take llamafile or kiwix down.
  prometheus_start_rag || true
  return 0
}

prometheus_stop_pid() {
  local name=$1
  local pid_file=$2
  local pid
  if ! pid="$(prometheus_read_pid "${pid_file}")"; then
    prometheus_log INFO "${name}: no PID file; already stopped"
    rm -f "${pid_file}"
    return 0
  fi
  if ! prometheus_pid_running "${pid}"; then
    prometheus_log INFO "${name}: stale PID ${pid}; removing"
    rm -f "${pid_file}"
    return 0
  fi
  prometheus_log INFO "${name}: stopping PID ${pid}"
  kill "${pid}" 2>/dev/null || true
  local attempt
  for attempt in 1 2 3 4 5 6 7 8 9 10; do
    : "${attempt}"
    if ! prometheus_pid_running "${pid}"; then
      rm -f "${pid_file}"
      prometheus_log INFO "${name}: stopped"
      return 0
    fi
    sleep 0.2
  done
  prometheus_log INFO "${name}: still running, sending KILL"
  kill -9 "${pid}" 2>/dev/null || true
  sleep 0.2
  rm -f "${pid_file}"
  if prometheus_pid_running "${pid}"; then
    prometheus_log ERROR "${name}: PID ${pid} survived KILL"
    return 1
  fi
  prometheus_log INFO "${name}: stopped"
  return 0
}

# Idempotent: succeeds when nothing is running.
prometheus_stop_all() {
  local status=0
  prometheus_stop_pid "RAG" "${RAG_PID_FILE}" || status=1
  prometheus_stop_pid "llamafile" "${LLAMAFILE_PID_FILE}" || status=1
  rm -f "${RUN_DIR}/ai-tier.json"   # describes a running model; stale once it is stopped
  prometheus_stop_pid "kiwix-serve" "${KIWIX_PID_FILE}" || status=1
  if prometheus_library_healthy; then
    prometheus_log ERROR "kiwix-serve still answers HTTP after stop (not started by these scripts, or PID file missing?)"
    status=1
  fi
  if [[ "${status}" -eq 0 ]]; then
    prometheus_log INFO "all Prometheus services are stopped"
  fi
  return "${status}"
}

prometheus_init() {
  PROMETHEUS_ROOT="$(prometheus_detect_root)"
  prometheus_restore_missing_configs
  if [[ ! -f "${PROMETHEUS_ROOT}/config/prometheus.conf" ]]; then
    prometheus_flush_pending_log   # say what was created or skipped before dying
  fi
  prometheus_load_config
  prometheus_apply_defaults
  prometheus_prepare_runtime
  prometheus_flush_pending_log   # config lines from before the log file was set
  hostconf_load
  prometheus_log INFO "drive root: ${PROMETHEUS_ROOT}"
  prometheus_log INFO "host: $(hostconf_hostname) (host.conf section ${HOSTCONF_SECTION})"
}
