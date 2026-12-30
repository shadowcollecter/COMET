#!/bin/bash

set -e

case "$1" in
    alibaba) mem=5632; buf=585 ;;
    amazon_m2) mem=5632; buf=375 ;;
    avazu) mem=9216; buf=2538 ;;
    criteo) mem=16384; buf=9068 ;;
    criteotb) mem=10240; buf=2645 ;;
    *) echo "Usage: $0 <alibaba|amazon_m2|avazu|criteo|criteotb>"; exit 1 ;;
esac

cd "$(dirname "$0")/../.."
cylon=Cylon/CylonFEMU

numactl --cpunodebind=0 --membind=0 \
${cylon}/build-femu/qemu-system-x86_64 -name comet,debug-threads=on -L ${cylon}/pc-bios \
    -machine type=q35,accel=kvm,nvdimm=on,cxl=on -cpu host -smp 24 -m ${mem}M,maxmem=256G,slots=8 \
    -object memory-backend-ram,size=${mem}M,policy=bind,host-nodes=0,id=ram-node0,prealloc=on,prealloc-threads=24 \
    -numa node,nodeid=0,cpus=0-23,memdev=ram-node0 --overcommit cpu-pm=on \
    -device virtio-scsi-pci,id=scsi0 -device scsi-hd,drive=hd0 \
    -drive file=guest.qcow2,if=none,aio=threads,cache=writeback,format=qcow2,id=hd0 \
    -device femu,id=femu-cxlssd,backend_dev=/dev/mem,bdev_offset=0x4e00000000,hpa_base=0x4e00000000,devsz_mb=10240,namespaces=1,femu_mode=6,secsz=512,secs_per_pg=8,pgs_per_blk=256,blks_per_pl=160,pls_per_lun=1,luns_per_ch=8,nchs=8,pg_rd_lat=85000,pg_wr_lat=18000,blk_er_lat=2000000,ch_xfer_lat=3500,gc_thres_pcent=75,gc_thres_pcent_high=95,bufsz_mb=${buf},replacement=3,buffer_way=3,prefetch_degree=0,cxl_skip_ftl=0,multipoller_enabled=1,queues=8,lba_index=0 \
    -device pxb-cxl,bus_nr=12,bus=pcie.0,id=cxl.1 -device cxl-rp,port=0,bus=cxl.1,id=root_port13,chassis=0,slot=2 \
    -device cxl-type3,bus=root_port13,femu=femu-cxlssd,id=cxl-ssd0 -M cxl-fmw.0.targets.0=cxl.1,cxl-fmw.0.size=10240M \
    -net user,hostfwd=tcp:127.0.0.1:18183-:22 -net nic,model=e1000 \
    -display none -serial file:serial.log -monitor none -no-reboot &
qemu=$!

until grep -qs '^CPU 23/KVM' /proc/${qemu}/task/*/comm; do kill -0 ${qemu}; sleep 1; done
for t in /proc/${qemu}/task/*; do
    case "$(cat $t/comm)" in
        "CPU 0/KVM") taskset -pc 2 ${t##*/} ;;
        "CPU 1/KVM") taskset -pc 4 ${t##*/} ;;
        *) taskset -pc 0,6-40:2,46-78:2 ${t##*/} ;;
    esac || true
done > /dev/null
wait ${qemu}
