# COMET

COMET is an embedding-serving system for DLRM inference on CXL-SSDs. It packs co-accessed embedding
rows into pages with Social Hash Partitioning (SHP), places the pages in host DRAM, CXL.mem or
CXL.io, and compiles each row's page number and slot into its row ID, so the runtime serves lookups
without a mapping table. This documentation explains how to build and use the system.

## For AE reviewers

You can use the `run_all.sh` script in the `ae_scripts` folder to execute the evaluation
procedure. It runs the online procedure of COMET and draws two figures of the paper: Figure 4 with
COMET and MaxEmbed, and Figure 6 with COMET and its two variants (all misses through CXL.io, no
path switching).

`run_all.sh` accepts three parameters: the first one specifies the log folder, which holds the
per-request records, the second one specifies which experiment to run, and the third one names
the workload to measure.

- Without the third parameter nothing is measured: the script draws the figures from the records in `<log_dir>/expN`.
- With a workload (`alibaba`, `amazon_m2`, `avazu`, `criteo` or `criteotb`) the script first measures that workload on the CXL-SSD, adds the records to `<log_dir>/expN`, and then draws the figures from all records in the folder. A record that exists is not measured again.

Figures and the plotted values are saved in `<log_dir>/figures`.

The second parameter can be one of the following:
- 1 - Run exp1.sh and draw Figure 4 (end-to-end latency and throughput): COMET and MaxEmbed
- 2 - Run exp2.sh and draw Figure 6 (contribution of components): COMET, COMET with all misses through CXL.io, COMET without path switching

If you do not specify the second parameter, the script handles both experiments.

We provide the records of our measurements in `ae_scripts/log`, which you can use to draw the
figures (about one minute; needs `python3` with matplotlib, no CXL-SSD):

```bash
cd ae_scripts
bash ./run_all.sh log
# figures are saved in log/figures
```

`ae_scripts/log/expN/VERSIONS.tsv` lists the records. A configuration without a record is left out
of its figure and named on the terminal; Figure 5 and Table 4 have no records and are not redrawn.

Running an experiment needs a CXL-SSD that is already set up: the scripts start no VM and do not
change any device binding. "How to Use" below describes the inputs and how we set up the emulated
CXL-SSD. The device holds the table of one workload at a time, so one call measures one workload.
For example, with the Avazu table on the device:

```bash
cd ae_scripts
bash ./run_all.sh my_log 1 avazu
# measures exp 1 for Avazu and draws Figure 4 in my_log/figures
```

Repeat with a newly started VM and the next workload's table; the records collect in the same
`my_log`.

The provided records were measured on Cylon with our changes to its channel timing and buffer
policy; upstream Cylon has a shorter CXL.io read latency. The runtime computes the time of CXL.mem
hits and refills.

## How to Build

Prerequisites:

- gcc and g++ (tested with 11.4 and 13.3), python3 (3.10 or later), make
- [SPDK](https://github.com/spdk/spdk), built with shared libraries (`./configure --with-shared`); we used version 26.05.0-pre
- [MaxEmbed](https://github.com/Ksitta/MaxEmbed), built as its readme describes: the offline stage uses its `partition_step` as the SHP implementation
- matplotlib, for the figures. Where it is missing, `run_all.sh` records as usual and skips the drawing; copy the log directory to a machine with matplotlib and run `bash run_all.sh <copied_log_dir>` there

Place the directories side by side:

```
<parent>/COMET
<parent>/spdk
<parent>/MaxEmbed
<parent>/Cylon
```

Run the following command:

```bash
make
```

It builds the two runtimes (`comet-runtime`, `no-path-switching`) and `fill_rows` into `build/`.

## How to Use

### Step 1: Workload

A workload is a lookup trace:

```
batch_id,table_id,phase,num_indices,indices
0,0,forward,3,61488;848801;50706
0,1,forward,1,17
1,0,forward,2,9;61488
```

A line holds the lookups of one request in one embedding table: `indices` are row IDs of the
table `table_id`, separated by `;`, and consecutive lines with the same `batch_id` form one
request. A `metadata.json` file gives the number of rows of each table, the embedding dimension
(64, i.e. 256-byte rows) and the rows per 4 KiB page (16). The requests keep the order of the
source data, and a request is a batch of 128 samples; for the two session datasets a sample is
one session.

`datasets/converters/` holds the scripts that turn the downloaded datasets into lookup traces. Then
split the trace:

```bash
python3 datasets/split_trace.py <trace.csv> <metadata.json> <input_dir>
```

The first 80% of the requests build the layout and the remaining 20% are served by the runtime. The
DRAM budget is 10% of the table.

### Step 2: Offline Procedure

```bash
bash offline/run_offline.sh <input_dir> inputs/<workload>
```

- `<input_dir>`: the directory written by `split_trace.py`
- `inputs/<workload>`: receives the files below, with `alibaba`, `amazon_m2`, `avazu`, `criteo` or `criteotb` as the workload; the runtimes and `run_all.sh` read them there

Output files:

- `hypergraph.bin`, `mapping.bin`: the co-access hypergraph and SHP's page of every row
- `layout/compiled.csv`: the evaluation segment with compiled row IDs (page number x 16 + slot)
- `layout/remap.json`: the compiled ID of every row
- `table.bin`: the row of every slot of the table, used to write the rows to the device
- `metadata.json`, `budget.json`, `eval_manifest.json`: copies of the input files

### Step 3: Online Procedure

The CXL-SSD is emulated by [Cylon](https://github.com/MoatLab/Cylon) inside a VM. Build it
on the host:

```bash
git clone https://github.com/MoatLab/Cylon && cd Cylon
mkdir -p CylonFEMU/build-femu && cd CylonFEMU/build-femu
../configure --enable-kvm --target-list=x86_64-softmmu --enable-slirp --disable-docs --extra-cflags=-Wno-vla
make -j8 qemu-system-x86_64
```

Boot the host with the CylonLinux kernel of the same repository and `memmap=10G!0x4e00000000`,
which reserves the memory of the emulated device. The guest image is `<parent>/guest.qcow2`:
Ubuntu 22.04 with a Linux 6.4.6 kernel that has the CXL and device-DAX drivers, `ndctl`, and
`COMET` and `spdk` built side by side.

Start the VM on the host:

```bash
sudo bash guest/start_vm.sh <workload>
```

In the guest, set up the device and write the table of the workload to it:

```bash
sudo bash guest/setup_device.sh <workload>
```

Then measure the workload:

```bash
cd ae_scripts
bash ./run_all.sh <log_dir> <1|2> <workload>
```

Start every run in a new VM. The record has one line per request: `total_ms` is the request latency, and
`traffic_l0_pages`, `traffic_cxl_mem_hit_pages`, `traffic_cxl_mem_refill_miss_pages` and
`traffic_cxl_io_pages` count its pages served from host DRAM, by CXL.mem hits, by CXL.mem refills
and through CXL.io.

## Contents

| Path | Content |
|---|---|
| `offline/` | Hypergraph construction, the planner (page classes, DRAM budget) and the ID compiler; `run_offline.sh` runs them. |
| `runtime/src/` | `comet-runtime.c` (COMET and its all-CXL.io variant), `no-path-switching.c`. |
| `datasets/` | `converters/` (conversion of the five datasets) and `split_trace.py`. |
| `guest/` | `start_vm.sh` (starts the VM), `setup_device.sh` (sets up the device and writes the rows) and the programs they use. |
| `ae_scripts/` | `run_all.sh`, the experiment scripts and the figure scripts; `log/` holds the records of our measurements. |
| `LICENSE` | MIT licence of our code. |

Cylon, SPDK, MaxEmbed and the datasets are obtained from their own sources and keep their own
licences.
