#!/bin/bash

set -e
export PYTHONDONTWRITEBYTECODE=1

project_path=$(cd "$(dirname "$0")/.." && pwd)
if [ $# -lt 1 ] || [ $# -gt 3 ]; then
    echo "Usage: $0 <path_to_log> [option] [workload]"
    echo ""
    echo "Options:"
    echo "1 - Run exp1.sh and draw Figure 4 (end-to-end latency and throughput)"
    echo "2 - Run exp2.sh and draw Figure 6 (contribution of components)"
    echo "If the second option is not provided, all scripts will be run."
    echo ""
    echo "Without a workload nothing is measured: the records in <path_to_log>/expN are drawn."
    echo "With a workload (alibaba, amazon_m2, avazu, criteo or criteotb) the systems of that workload"
    echo "are measured on the CXL-SSD, which must hold the table of that workload, and their records are"
    echo "added to <path_to_log>/expN; a record that exists is not measured again."
    echo "All figures will be generated in <path_to_log>/figures."
    echo ""
    echo "We provide the records of our measurements; this command draws the figures from them:"
    echo "bash run_all.sh log"
    echo "Measure exp 1 for Avazu:"
    echo "bash run_all.sh my_log 1 avazu"
    exit 1
fi

mkdir -p "$1"
log_path=$(cd "$1" && pwd)
option=$2
workload=$3
mkdir -p "${log_path}/figures"
cd "${log_path}"

serve() {
    local program=$1 record=$2
    shift 2
    sudo env LD_LIBRARY_PATH="${project_path}/../spdk/build/lib:${project_path}/../spdk/dpdk/build/lib:${project_path}/../spdk/isa-l/.libs:${project_path}/../spdk/isa-l-crypto/.libs" \
        GLIBC_TUNABLES=glibc.cpu.hwcaps=-AVX512F,-AVX512VL,-AVX,-AVX2,-AVX_Fast_Unaligned_Load \
        taskset -c 2 "${project_path}/build/${program}" "${project_path}/inputs/${workload}" "${record}" "$@" > "${record%.csv}.log" 2>&1
}
have() { [ -e "$1" ] || [ -e "$1.gz" ]; }
plot() {
    if [ ${can_plot} = 1 ]; then python3 "${project_path}/ae_scripts/python/$1" "${log_path}"; else echo "skipped: no matplotlib"; fi
}

can_plot=1
if ! python3 -c 'import matplotlib' 2>/dev/null; then
    can_plot=0
    echo "Note: python3 has no matplotlib here, so no figure will be drawn. Measurements still run."
    echo "To draw the figures, copy ${log_path} to a machine with matplotlib and run there:"
    echo "bash run_all.sh <copied_log_dir>"
fi

if [ -z "$option" ]; then
    echo "Running exp1"
    source "${project_path}/ae_scripts/exp1.sh"
    echo "Running exp2"
    source "${project_path}/ae_scripts/exp2.sh"
    echo "Plotting Figure 4"
    plot figure_4.py
    echo "Plotting Figure 6"
    plot figure_6.py
else
    case $option in
        1)
            echo "Running exp1"
            source "${project_path}/ae_scripts/exp1.sh"
            echo "Plotting Figure 4"
            plot figure_4.py
            ;;
        2)
            echo "Running exp2"
            source "${project_path}/ae_scripts/exp2.sh"
            echo "Plotting Figure 6"
            plot figure_6.py
            ;;
        *)
            echo "Unknown option: $option"
            exit 1
            ;;
    esac
fi
if [ ${can_plot} = 1 ]; then echo "done! All figures are generated in ${log_path}/figures."; else echo "done! The records are in ${log_path}; no figure was drawn."; fi
