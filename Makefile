override PKG_CONFIG_PATH := $(abspath ../spdk/build/lib/pkgconfig):$(abspath ../spdk/dpdk/build/lib/pkgconfig)

all: build/comet-runtime build/no-path-switching build/fill_rows

build/%: runtime/src/%.c
	@mkdir -p build
	gcc -O3 -Wall -Wextra -Werror -mavx2 -msse4.2 -mfma -o $@ $< -lpthread $(shell PKG_CONFIG_PATH="$(PKG_CONFIG_PATH)" pkg-config --cflags --libs spdk_nvme spdk_env_dpdk spdk_syslibs)

build/fill_rows: guest/fill_rows.c
	@mkdir -p build
	gcc -O2 -Wall -Wextra -Werror -o $@ $<

.PHONY: all
