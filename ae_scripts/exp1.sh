if [ -n "${workload}" ]; then
    mkdir -p exp1

    have "exp1/${workload}-comet.csv" || serve comet-runtime "exp1/${workload}-comet.csv"
fi
