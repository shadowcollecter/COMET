if [ -n "${workload}" ]; then
    mkdir -p exp2

    have "exp2/${workload}-comet.csv" || serve comet-runtime "exp2/${workload}-comet.csv"
    have "exp2/${workload}-all-cxl-io.csv" || serve comet-runtime "exp2/${workload}-all-cxl-io.csv" --all-cxl-io
    have "exp2/${workload}-no-path-switching.csv" || serve no-path-switching "exp2/${workload}-no-path-switching.csv"
fi
