#define _GNU_SOURCE
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#include "spdk/env.h"
#include "spdk/nvme.h"

#ifndef PAGE_SIZE
#define PAGE_SIZE 4096
#endif
#define CACHELINE_SIZE 64
#define MAX_TABLES 26
#define MAX_PAGES_PER_BATCH 8192
#define MAX_RAW_ENTRIES_PER_BATCH 65536
#define MAX_LINE_BYTES 262144
#define L0_WAYS 4
#define L0_ADMIT_MIN_LOOKUPS 2
#define SPDK_NSID 1
#define SPDK_QUEUE_DEPTH 32
#define SPDK_READ_WAIT_TIMEOUT_NS 60000000000L
#define SPDK_SUBMIT_WAIT_TIMEOUT_NS 5000000000L
#define SPDK_DETACH_WAIT_TIMEOUT_NS 5000000000L
#define CXL_MEM_HIT_LAT_NS 200L
#define CXL_MEM_REFILL_LAT_NS 88500L

typedef uint64_t lpn_t;

static inline long tdns(const struct timespec *a, const struct timespec *b)
{
    return (b->tv_sec - a->tv_sec) * 1000000000L + (b->tv_nsec - a->tv_nsec);
}

static long elapsed_ns(const struct timespec *since)
{
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return tdns(since, &now);
}

static void busy_wait_ns(long target_ns)
{
    if (target_ns <= 0) return;
    struct timespec start;
    clock_gettime(CLOCK_MONOTONIC, &start);
    while (elapsed_ns(&start) < target_ns) {
    }
}

typedef struct {
    int n_tables;
    int total_pages;
    int host_pages, device_pages;
    int layout_kpp;
    int compiled_id_upper_bound;
    int tier_host_end;
    int tier_mem_end;
    int row_stride;
    int table_sizes[MAX_TABLES];
} remap_t;

static char *read_text_file(const char *path)
{
    FILE *f = fopen(path, "r");
    if (!f) {
        perror(path);
        return NULL;
    }
    char *text = NULL;
    long size = -1;
    if (fseek(f, 0, SEEK_END) == 0) size = ftell(f);
    if (size > 0 && fseek(f, 0, SEEK_SET) == 0) text = malloc((size_t)size + 1);
    if (text && fread(text, 1, (size_t)size, f) != (size_t)size) {
        free(text);
        text = NULL;
    }
    if (text) text[size] = 0;
    else fprintf(stderr, "cannot read %s\n", path);
    fclose(f);
    return text;
}

static const char *json_value_after_key(const char *json, const char *key)
{
    char needle[128];
    if (snprintf(needle, sizeof(needle), "\"%s\"", key) >= (int)sizeof(needle)) return NULL;
    const char *p = strstr(json, needle);
    if (!p) return NULL;
    p = strchr(p + strlen(needle), ':');
    if (!p) return NULL;
    p++;
    while (isspace((unsigned char)*p)) p++;
    return p;
}

static int json_contract_int(const char *json, const char *key, int *out)
{
    const char *p = json_value_after_key(json, key);
    if (!p || !isdigit((unsigned char)*p)) return -1;
    char *end = NULL;
    errno = 0;
    long value = strtol(p, &end, 10);
    if (errno == ERANGE || value > INT_MAX) return -1;
    while (isspace((unsigned char)*end)) end++;
    if (*end && *end != ',' && *end != '}' && *end != ']') return -1;
    *out = (int)value;
    return 0;
}

static int json_contract_is(const char *json, const char *key, const char *expected)
{
    const char *p = json_value_after_key(json, key);
    return p && strncmp(p, expected, strlen(expected)) == 0;
}

static int remap_load_metadata(remap_t *r, const char *path)
{
    char *text = read_text_file(path);
    if (!text) return -1;
    int rc = 0;
    const char *p = text;
    while (rc == 0 && (p = strstr(p, "\"num_rows\""))) {
        if (r->n_tables >= MAX_TABLES ||
            json_contract_int(p, "num_rows", &r->table_sizes[r->n_tables]) < 0 ||
            r->table_sizes[r->n_tables] <= 0) rc = -1;
        else r->n_tables++;
        p++;
    }
    free(text);
    if (rc < 0 || r->n_tables == 0) {
        fprintf(stderr, "invalid table metadata: %s\n", path);
        return -1;
    }
    return 0;
}

static int remap_load_tables(remap_t *r, const char *json)
{
    const char *cursor = strstr(json, "\"tables\"");
    int page_count_sum = 0;
    if (!cursor) return -1;
    for (int t = 0; t < r->n_tables; t++) {
        int id, rows, stride, page_count;
        cursor = strchr(cursor, '{');
        if (!cursor || json_contract_int(cursor, "id", &id) < 0 ||
            json_contract_int(cursor, "rows", &rows) < 0 ||
            json_contract_int(cursor, "row_stride_bytes", &stride) < 0 ||
            json_contract_int(cursor, "page_count", &page_count) < 0) return -1;
        if (id != t || rows != r->table_sizes[t] || stride <= 0 ||
            stride > (int)PAGE_SIZE / r->layout_kpp || (t > 0 && stride != r->row_stride) ||
            page_count != (rows - 1) / r->layout_kpp + 1 ||
            page_count > INT_MAX - page_count_sum) return -1;
        r->row_stride = stride;
        page_count_sum += page_count;
        cursor = strchr(cursor, '}');
        if (!cursor) return -1;
    }
    return page_count_sum == r->total_pages ? 0 : -1;
}

static int remap_load(remap_t *r, const char *meta_path, const char *layout_path)
{
    memset(r, 0, sizeof(*r));
    if (remap_load_metadata(r, meta_path) < 0) return -1;
    char *json = read_text_file(layout_path);
    if (!json) return -1;
    int page_size = 0;
    const char *tiers = strstr(json, "\"tier_boundaries\"");
    int valid = tiers &&
        json_contract_is(json, "new_id_formula", "\"global_page_id * id_slots_per_page + slot\"") &&
        json_contract_is(json, "no_replica", "true") &&
        json_contract_int(json, "page_size_bytes", &page_size) == 0 && page_size == PAGE_SIZE &&
        json_contract_int(json, "id_slots_per_page", &r->layout_kpp) == 0 &&
        r->layout_kpp == 16 &&
        json_contract_int(json, "host_pages", &r->host_pages) == 0 &&
        json_contract_int(json, "device_pages", &r->device_pages) == 0 &&
        json_contract_int(json, "total_pages", &r->total_pages) == 0 && r->total_pages > 0 &&
        json_contract_int(json, "compiled_id_upper_bound_exclusive", &r->compiled_id_upper_bound) == 0 &&
        r->compiled_id_upper_bound == (long)r->total_pages * r->layout_kpp &&
        json_contract_int(tiers, "host_end", &r->tier_host_end) == 0 &&
        json_contract_int(tiers, "mem_end", &r->tier_mem_end) == 0 &&
        r->tier_host_end <= r->tier_mem_end && r->tier_mem_end <= r->total_pages &&
        remap_load_tables(r, json) == 0;
    free(json);
    if (!valid) {
        fprintf(stderr, "invalid page layout: %s\n", layout_path);
        return -1;
    }
    return 0;
}

typedef struct {
    struct spdk_nvme_ctrlr *ctrlr;
    struct spdk_nvme_ns *ns;
    struct spdk_nvme_qpair *qpair;
    char *buf;
    uint32_t sectors_per_page;
    const char *traddr;
    int env_initialized;
} spdk_io_t;
static spdk_io_t spdk_io;

static bool spdk_probe_cb(void *cb_ctx, const struct spdk_nvme_transport_id *trid,
                          struct spdk_nvme_ctrlr_opts *opts)
{
    const spdk_io_t *s = cb_ctx;
    if (strcmp(trid->traddr, s->traddr) != 0) return false;
    opts->keep_alive_timeout_ms = 300000;
    return true;
}

static void spdk_attach_cb(void *cb_ctx, const struct spdk_nvme_transport_id *trid,
                           struct spdk_nvme_ctrlr *ctrlr, const struct spdk_nvme_ctrlr_opts *opts)
{
    spdk_io_t *s = cb_ctx;
    (void)trid;
    (void)opts;
    if (s->ctrlr) return;
    s->ctrlr = ctrlr;
    struct spdk_nvme_ns *ns = spdk_nvme_ctrlr_get_ns(ctrlr, SPDK_NSID);
    if (ns && spdk_nvme_ns_is_active(ns)) s->ns = ns;
}

static void spdk_io_cleanup(void)
{
    spdk_io_t *s = &spdk_io;
    if (s->buf) spdk_free(s->buf);
    if (s->qpair) spdk_nvme_ctrlr_free_io_qpair(s->qpair);
    if (s->ctrlr) {
        struct spdk_nvme_detach_ctx *detach_ctx = NULL;
        int rc = spdk_nvme_detach_async(s->ctrlr, &detach_ctx);
        if (rc == 0 && detach_ctx) {
            struct timespec start;
            clock_gettime(CLOCK_MONOTONIC, &start);
            while ((rc = spdk_nvme_detach_poll_async(detach_ctx)) == -EAGAIN &&
                   elapsed_ns(&start) <= SPDK_DETACH_WAIT_TIMEOUT_NS) {
            }
        }
        if (rc != 0) fprintf(stderr, "SPDK detach failed rc=%d\n", rc);
    }
    if (s->env_initialized) spdk_env_fini();
    memset(s, 0, sizeof(*s));
}

static int spdk_io_init(const char *traddr)
{
    spdk_io_t *s = &spdk_io;
    struct spdk_env_opts opts;
    struct spdk_nvme_transport_id trid;
    struct spdk_nvme_io_qpair_opts qopts;
    s->traddr = traddr;
    memset(&opts, 0, sizeof(opts));
    opts.opts_size = sizeof(opts);
    spdk_env_opts_init(&opts);
    opts.name = "comet";
    opts.shm_id = -1;
    if (spdk_env_init(&opts) < 0) {
        fprintf(stderr, "SPDK environment initialization failed\n");
        return -1;
    }
    s->env_initialized = 1;
    if (atexit(spdk_io_cleanup) != 0) {
        spdk_io_cleanup();
        return -1;
    }
    memset(&trid, 0, sizeof(trid));
    spdk_nvme_trid_populate_transport(&trid, SPDK_NVME_TRANSPORT_PCIE);
    if (spdk_nvme_probe(&trid, s, spdk_probe_cb, spdk_attach_cb, NULL) != 0 || !s->ns) {
        fprintf(stderr, "no usable NVMe namespace at %s\n", traddr);
        return -1;
    }
    spdk_nvme_ctrlr_get_default_io_qpair_opts(s->ctrlr, &qopts, sizeof(qopts));
    qopts.io_queue_requests = SPDK_QUEUE_DEPTH;
    s->qpair = spdk_nvme_ctrlr_alloc_io_qpair(s->ctrlr, &qopts, sizeof(qopts));
    if (!s->qpair) {
        fprintf(stderr, "SPDK queue pair allocation failed\n");
        return -1;
    }
    uint32_t sector_size = spdk_nvme_ns_get_sector_size(s->ns);
    if (sector_size == 0 || PAGE_SIZE % sector_size != 0) {
        fprintf(stderr, "unsupported sector size %u\n", sector_size);
        return -1;
    }
    s->sectors_per_page = PAGE_SIZE / sector_size;
    s->buf = spdk_zmalloc((size_t)MAX_PAGES_PER_BATCH * PAGE_SIZE, PAGE_SIZE, NULL,
                          SPDK_ENV_SOCKET_ID_ANY, SPDK_MALLOC_DMA);
    if (!s->buf) {
        fprintf(stderr, "SPDK buffer allocation failed\n");
        return -1;
    }
    return 0;
}

typedef enum { L0_POL_LFU, L0_POL_LRU } l0_policy_t;

typedef struct {
    lpn_t *tags;
    uint64_t *meta;
    int sets, cap;
    l0_policy_t policy;
    uint64_t clock;
} l0_t;
#define L0_EMPTY_TAG ((lpn_t)~0ULL)

static int l0_init(l0_t *l, int cap, l0_policy_t policy)
{
    memset(l, 0, sizeof(*l));
    l->cap = cap;
    l->sets = (cap + L0_WAYS - 1) / L0_WAYS;
    l->policy = policy;
    if (cap == 0) return 0;
    size_t nslots = (size_t)l->sets * L0_WAYS;
    l->tags = calloc(nslots, sizeof(lpn_t));
    l->meta = calloc(nslots, sizeof(uint64_t));
    if (!l->tags || !l->meta) {
        perror("cache allocation");
        return -1;
    }
    for (size_t i = 0; i < nslots; i++) l->tags[i] = L0_EMPTY_TAG;
    return 0;
}

static inline int l0_set(const l0_t *l, lpn_t pg)
{
    return (int)(((pg ^ (pg >> 12)) * 2654435761u) % (uint32_t)l->sets);
}

static void l0_touch_slot(l0_t *l, int slot)
{
    if (l->policy == L0_POL_LFU) l->meta[slot]++;
    else l->meta[slot] = ++l->clock;
}

static int l0_find_slot(const l0_t *l, lpn_t pg)
{
    if (l->cap == 0) return -1;
    int base = l0_set(l, pg) * L0_WAYS;
    for (int w = 0; w < L0_WAYS; w++)
        if (l->tags[base + w] == pg) return base + w;
    return -1;
}

static uint64_t g_ins_count = 0;
static uint32_t rot_state = 0x12345678;

static int l0_insert_slot(l0_t *l, lpn_t pg)
{
    if (l->cap == 0) return -1;
    if (l->policy == L0_POL_LFU && ++g_ins_count % (uint64_t)l->cap == 0) {
        size_t nslots = (size_t)l->sets * L0_WAYS;
        for (size_t i = 0; i < nslots; i++) l->meta[i] >>= 1;
    }
    int slot = l0_find_slot(l, pg);
    if (slot >= 0) {
        l0_touch_slot(l, slot);
        return slot;
    }
    int base = l0_set(l, pg) * L0_WAYS;
    int victim = -1;
    for (int w = 0; w < L0_WAYS && victim < 0; w++)
        if (l->tags[base + w] == L0_EMPTY_TAG) victim = w;
    if (victim < 0) {
        uint64_t min_meta = UINT64_MAX;
        for (int w = 0; w < L0_WAYS; w++) {
            uint64_t meta = l->meta[base + w];
            int tie = 0;
            if (l->policy == L0_POL_LFU) {
                rot_state ^= rot_state << 13;
                rot_state ^= rot_state >> 17;
                rot_state ^= rot_state << 5;
                tie = meta == min_meta && (int)(rot_state & 3) == w;
            }
            if (meta < min_meta || tie) {
                min_meta = meta;
                victim = w;
            }
        }
    }
    slot = base + victim;
    l->tags[slot] = pg;
    l->meta[slot] = l->policy == L0_POL_LFU ? 1 : ++l->clock;
    return slot;
}

typedef struct {
    int n;
    int raw_accesses;
    lpn_t pages[MAX_PAGES_PER_BATCH];
    int counts[MAX_PAGES_PER_BATCH];
    int slot_starts[MAX_PAGES_PER_BATCH];
    int slots[MAX_RAW_ENTRIES_PER_BATCH];
} batch_t;

static void materialize_page_distinct_rows(const unsigned char *page_base, const batch_t *batch,
                                           int page_index, size_t row_stride,
                                           unsigned char *output, int *output_count)
{
    const int *slots = &batch->slots[batch->slot_starts[page_index]];
    int count = batch->counts[page_index];
    uint64_t seen_slots = 0;
    for (int i = 0; i < count; i++) {
        uint64_t bit = UINT64_C(1) << slots[i];
        if (seen_slots & bit) continue;
        seen_slots |= bit;
        memcpy(output + (size_t)(*output_count) * row_stride,
               page_base + (size_t)slots[i] * row_stride, row_stride);
        (*output_count)++;
    }
}

typedef struct {
    const l0_t *host;
    int tier_host_end;
    int tier_mem_end;
    int all_cxl_io;
    int n, submitted, completed;
    int blocked;
    int read_errors;
    int failed;
    struct timespec first_submit;
    lpn_t page[MAX_PAGES_PER_BATCH];
    int group_slot[MAX_PAGES_PER_BATCH];
    int group_read[MAX_PAGES_PER_BATCH];
    int slot[MAX_PAGES_PER_BATCH];
    int read[MAX_PAGES_PER_BATCH];
} early_reads_t;
static early_reads_t early;

static void early_begin(void)
{
    early.n = early.submitted = early.completed = 0;
    early.blocked = 0;
}

static void early_read_cb(void *ctx, const struct spdk_nvme_cpl *cpl)
{
    if (spdk_nvme_cpl_is_error(cpl)) {
        fprintf(stderr, "read of page %lu failed\n", (unsigned long)*(const lpn_t *)ctx);
        early.read_errors++;
    }
    early.blocked = 0;
    early.completed++;
}

static void early_fail(void)
{
    struct timespec start;
    early.failed = 1;
    clock_gettime(CLOCK_MONOTONIC, &start);
    while (early.completed < early.submitted) {
        int rc = spdk_nvme_qpair_process_completions(spdk_io.qpair, 0);
        if (rc < 0 || elapsed_ns(&start) > SPDK_SUBMIT_WAIT_TIMEOUT_NS) {
            fprintf(stderr, "reads not collected: submitted=%d completed=%d rc=%d\n",
                    early.submitted, early.completed, rc);
            return;
        }
    }
}

static void early_abandon(void)
{
    if (!early.failed) early_fail();
}

static void early_submit(void)
{
    while (early.submitted < early.n && !early.failed) {
        int k = early.submitted;
        int rc = spdk_nvme_ns_cmd_read(spdk_io.ns, spdk_io.qpair,
                                       spdk_io.buf + (size_t)k * PAGE_SIZE,
                                       early.page[k] * (uint64_t)spdk_io.sectors_per_page,
                                       spdk_io.sectors_per_page, early_read_cb, &early.page[k], 0);
        if (rc == -ENOMEM) {
            early.blocked = 1;
            return;
        }
        if (rc != 0) {
            fprintf(stderr, "read submission failed page=%lu rc=%d\n",
                    (unsigned long)early.page[k], rc);
            early_fail();
            return;
        }
        early.submitted++;
    }
}

static inline void early_pump(void)
{
    if (early.submitted == early.n || early.failed) return;
    int rc = spdk_nvme_qpair_process_completions(spdk_io.qpair, 0);
    if (rc < 0) {
        fprintf(stderr, "completion processing failed rc=%d\n", rc);
        early_fail();
        return;
    }
    if (early.blocked) {
        if (elapsed_ns(&early.first_submit) > SPDK_SUBMIT_WAIT_TIMEOUT_NS) {
            fprintf(stderr, "read submission timeout submitted=%d total=%d\n",
                    early.submitted, early.n);
            early_fail();
        }
        return;
    }
    early_submit();
}

static int early_read(lpn_t page)
{
    int k = early.n++;
    early.page[k] = page;
    if (k == 0) clock_gettime(CLOCK_MONOTONIC, &early.first_submit);
    if (early.submitted == k) early_submit();
    return k;
}

static int early_finish_submission(void)
{
    while (early.submitted < early.n && !early.failed) early_pump();
    return early.failed ? -1 : 0;
}

static int early_wait_reads(void)
{
    struct timespec start;
    clock_gettime(CLOCK_MONOTONIC, &start);
    while (early.completed < early.submitted && early.read_errors == 0) {
        int rc = spdk_nvme_qpair_process_completions(spdk_io.qpair, 0);
        if (rc < 0 || elapsed_ns(&start) > SPDK_READ_WAIT_TIMEOUT_NS) {
            fprintf(stderr, "reads not completed: submitted=%d completed=%d rc=%d\n",
                    early.submitted, early.completed, rc);
            return -1;
        }
    }
    return early.read_errors ? -1 : 0;
}

static inline int page_in_mem_tier(lpn_t pg)
{
    return pg >= (lpn_t)early.tier_host_end && pg < (lpn_t)early.tier_mem_end;
}

static inline void early_first_lookup(int group, lpn_t pg)
{
    early.group_read[group] = -1;
    early.group_slot[group] = l0_find_slot(early.host, pg);
    if (early.group_slot[group] < 0 && (early.all_cxl_io || !page_in_mem_tier(pg)))
        early.group_read[group] = early_read(pg);
}

static inline void early_grouped(int position, int group)
{
    early.slot[position] = early.group_slot[group];
    early.read[position] = early.group_read[group];
}

#define COMPILED_GROUP_HASH_CAP (MAX_PAGES_PER_BATCH * 2)

typedef struct {
    lpn_t pg;
    int count;
} compiled_page_group_t;

static compiled_page_group_t compiled_page_groups[MAX_PAGES_PER_BATCH];
static lpn_t compiled_group_hash_keys[COMPILED_GROUP_HASH_CAP];
static int compiled_group_hash_values[COMPILED_GROUP_HASH_CAP];
static uint32_t compiled_group_hash_epochs[COMPILED_GROUP_HASH_CAP];
static uint32_t compiled_group_epoch;
static int compiled_raw_group_ids[MAX_RAW_ENTRIES_PER_BATCH];
static int compiled_group_slot_cursors[MAX_PAGES_PER_BATCH];
static int raw_ids[MAX_RAW_ENTRIES_PER_BATCH];

static size_t compiled_group_hash(lpn_t page)
{
    uint64_t value = page;
    value ^= value >> 33;
    value *= UINT64_C(0xff51afd7ed558ccd);
    value ^= value >> 33;
    value *= UINT64_C(0xc4ceb9fe1a85ec53);
    value ^= value >> 33;
    return (size_t)value & (COMPILED_GROUP_HASH_CAP - 1);
}

#define GROUP_BITS 13
#define GROUP_MASK ((UINT64_C(1) << GROUP_BITS) - 1)
_Static_assert(MAX_PAGES_PER_BATCH <= 1 << GROUP_BITS, "group number must fit in the sort key");

static const uint64_t *sort_groups_by_page(int n)
{
    static uint64_t buffer[2][MAX_PAGES_PER_BATCH];
    uint64_t *from = buffer[0], *to = buffer[1];
    lpn_t largest = 0;
    for (int g = 0; g < n; g++) {
        lpn_t pg = compiled_page_groups[g].pg;
        from[g] = pg << GROUP_BITS | (uint64_t)g;
        if (pg > largest) largest = pg;
    }
    if (n < 24) {
        for (int i = 1; i < n; i++) {
            uint64_t key = from[i];
            int j = i;
            for (; j > 0 && from[j - 1] > key; j--) from[j] = from[j - 1];
            from[j] = key;
        }
        return from;
    }
    for (int digit = 0; largest >> digit; digit += 8) {
        int start[257] = {0};
        int shift = GROUP_BITS + digit;
        for (int i = 0; i < n; i++) start[(from[i] >> shift & 255) + 1]++;
        for (int i = 0; i < 256; i++) start[i + 1] += start[i];
        for (int i = 0; i < n; i++) to[start[from[i] >> shift & 255]++] = from[i];
        uint64_t *swap = from;
        from = to;
        to = swap;
    }
    return from;
}

static int decode_and_group(const int *ids, int nraw, batch_t *b, const remap_t *r)
{
    if (++compiled_group_epoch == 0) {
        memset(compiled_group_hash_epochs, 0, sizeof(compiled_group_hash_epochs));
        compiled_group_epoch = 1;
    }
    const unsigned id_limit = (unsigned)r->compiled_id_upper_bound;
    const int page_shift = __builtin_ctz((unsigned)r->layout_kpp), slot_mask = r->layout_kpp - 1;
    int n = 0;
    for (int i = 0; i < nraw; i++) {
        unsigned id = (unsigned)ids[i];
        if (id >= id_limit) {
            fprintf(stderr, "invalid embedding ID %d\n", ids[i]);
            return -1;
        }
        lpn_t pg = id >> page_shift;
        size_t h = compiled_group_hash(pg);
        while (compiled_group_hash_epochs[h] == compiled_group_epoch &&
               compiled_group_hash_keys[h] != pg)
            h = (h + 1) & (COMPILED_GROUP_HASH_CAP - 1);
        if (compiled_group_hash_epochs[h] != compiled_group_epoch) {
            if (n >= MAX_PAGES_PER_BATCH) {
                fprintf(stderr, "a batch uses more than %d pages\n", MAX_PAGES_PER_BATCH);
                return -1;
            }
            compiled_group_hash_epochs[h] = compiled_group_epoch;
            compiled_group_hash_keys[h] = pg;
            compiled_group_hash_values[h] = n;
            compiled_page_groups[n] = (compiled_page_group_t){.pg = pg};
            early_first_lookup(n, pg);
            n++;
        }
        int g = compiled_group_hash_values[h];
        compiled_raw_group_ids[i] = g;
        compiled_page_groups[g].count++;
        if (!(i & 15)) early_pump();
    }

    const uint64_t *order = sort_groups_by_page(n);
    early_pump();

    int slot_count = 0;
    for (int i = 0; i < n; i++) {
        int g = (int)(order[i] & GROUP_MASK);
        b->pages[i] = compiled_page_groups[g].pg;
        b->counts[i] = compiled_page_groups[g].count;
        b->slot_starts[i] = slot_count;
        compiled_group_slot_cursors[g] = slot_count;
        slot_count += compiled_page_groups[g].count;
        early_grouped(i, g);
    }
    early_pump();

    for (int i = 0; i < nraw; i++) {
        if (!(i & 63)) early_pump();
        b->slots[compiled_group_slot_cursors[compiled_raw_group_ids[i]]++] = ids[i] & slot_mask;
    }
    b->raw_accesses = nraw;
    b->n = n;
    return 0;
}

static int read_batch(FILE *fp, const remap_t *r, int target_bid, char *lookahead, int *has_la)
{
    static char line[MAX_LINE_BYTES], copy[MAX_LINE_BYTES];
    int nraw = 0;
    int batch_seen = 0;
    for (;;) {
        if (*has_la) {
            strncpy(line, lookahead, sizeof(line));
            line[sizeof(line) - 1] = 0;
            *has_la = 0;
        } else if (!fgets(line, sizeof(line), fp)) break;
        strncpy(copy, line, sizeof(copy));
        copy[sizeof(copy) - 1] = 0;
        char *tok = strtok(copy, ",");
        if (!tok) continue;
        int bid = atoi(tok);
        if (bid > target_bid) {
            memcpy(lookahead, line, strlen(line) + 1);
            *has_la = 1;
            break;
        }
        batch_seen = 1;
        tok = strtok(NULL, ",");
        int tid = tok ? atoi(tok) : -1;
        if (tid < 0 || tid >= r->n_tables) {
            fprintf(stderr, "invalid table in batch %d\n", target_bid);
            return -1;
        }
        strtok(NULL, ",");
        strtok(NULL, ",");
        char *it = strtok(NULL, "\n");
        char *sv = NULL;
        for (it = it ? strtok_r(it, ";", &sv) : NULL; it; it = strtok_r(NULL, ";", &sv)) {
            if (nraw >= MAX_RAW_ENTRIES_PER_BATCH) {
                fprintf(stderr, "batch %d has more than %d lookups\n",
                        target_bid, MAX_RAW_ENTRIES_PER_BATCH);
                return -1;
            }
            raw_ids[nraw++] = atoi(it);
        }
    }
    if (nraw == 0 && (batch_seen || *has_la)) {
        fprintf(stderr, "batch %d has no lookups\n", target_bid);
        return -1;
    }
    return nraw;
}

typedef struct {
    int batch;
    long total_ns;
    int raw_accesses;
    int materialized_rows;
    int n_pages;
    int n_l0;
    int cxl_mem_hit_pages;
    int cxl_mem_refill_pages;
    int n_io;
} batch_stat_t;

typedef struct {
    batch_stat_t *rows;
    size_t n, cap;
} batch_deferred_t;

static int batch_deferred_push(batch_deferred_t *d, const batch_stat_t *stat)
{
    if (d->n == d->cap) {
        size_t cap = d->cap ? d->cap * 2 : 1024;
        batch_stat_t *rows = realloc(d->rows, cap * sizeof(*rows));
        if (!rows) {
            perror("batch records");
            return -1;
        }
        d->rows = rows;
        d->cap = cap;
    }
    d->rows[d->n++] = *stat;
    return 0;
}

static int batch_deferred_write(const batch_deferred_t *d, const char *path)
{
    FILE *csv = fopen(path, "w");
    if (!csv) {
        perror(path);
        return -1;
    }
    fprintf(csv, "batch,total_ms,raw_accesses,materialized_rows,n_pages,traffic_l0_pages,"
                 "traffic_cxl_mem_hit_pages,traffic_cxl_mem_refill_miss_pages,traffic_cxl_io_pages\n");
    for (size_t i = 0; i < d->n; i++) {
        const batch_stat_t *s = &d->rows[i];
        fprintf(csv, "%d,%.6f,%d,%d,%d,%d,%d,%d,%d\n", s->batch, s->total_ns / 1e6,
                s->raw_accesses, s->materialized_rows, s->n_pages, s->n_l0,
                s->cxl_mem_hit_pages, s->cxl_mem_refill_pages, s->n_io);
    }
    int failed = ferror(csv);
    if (fclose(csv) != 0 || failed) {
        fprintf(stderr, "cannot write %s\n", path);
        return -1;
    }
    return 0;
}

int main(int argc, char **argv)
{
    if (argc != 3 && (argc != 4 || strcmp(argv[3], "--all-cxl-io"))) {
        fprintf(stderr, "Usage: %s INPUT_DIR OUTPUT.csv [--all-cxl-io]\n", argv[0]);
        return 1;
    }
    char queries[PATH_MAX], metadata[PATH_MAX], layout[PATH_MAX];
    if (snprintf(queries, sizeof(queries), "%s/layout/compiled.csv", argv[1]) >= PATH_MAX ||
        snprintf(metadata, sizeof(metadata), "%s/metadata.json", argv[1]) >= PATH_MAX ||
        snprintf(layout, sizeof(layout), "%s/layout/runtime_layout.json", argv[1]) >= PATH_MAX) {
        fprintf(stderr, "input path too long\n");
        return 1;
    }
    remap_t remap;
    if (remap_load(&remap, metadata, layout) < 0) return 1;
    const size_t output_row_stride = (size_t)remap.row_stride;

    size_t dax_size = (size_t)10240 * 1024 * 1024;
    if (dax_size / PAGE_SIZE < (size_t)remap.total_pages) {
        fprintf(stderr, "the DAX mapping is smaller than the embedding table\n");
        return 1;
    }
    int dax_fd = open("/dev/dax0.0", O_RDWR);
    if (dax_fd < 0) {
        perror("/dev/dax0.0");
        return 1;
    }
    unsigned char *dax = mmap(NULL, dax_size, PROT_READ | PROT_WRITE, MAP_SHARED, dax_fd, 0);
    if (dax == MAP_FAILED) {
        perror("mmap");
        return 1;
    }
    FILE *trace_fp = fopen(queries, "r");
    static char lookahead[MAX_LINE_BYTES];
    if (!trace_fp || !fgets(lookahead, sizeof(lookahead), trace_fp)) {
        fprintf(stderr, "cannot read %s\n", queries);
        return 1;
    }
    if (spdk_io_init("0000:00:04.0") < 0) return 1;

    l0_t l0, dc_shadow;
    if (l0_init(&l0, remap.host_pages, L0_POL_LFU) < 0 ||
        l0_init(&dc_shadow, remap.device_pages, L0_POL_LRU) < 0) return 1;
    size_t host_cache_payload_bytes = (size_t)l0.sets * L0_WAYS * PAGE_SIZE;
    unsigned char *host_cache_payload = NULL, *row_output = NULL;
    if ((host_cache_payload_bytes > 0 &&
         posix_memalign((void **)&host_cache_payload, PAGE_SIZE, host_cache_payload_bytes) != 0) ||
        posix_memalign((void **)&row_output, CACHELINE_SIZE,
                       MAX_RAW_ENTRIES_PER_BATCH * output_row_stride) != 0) {
        fprintf(stderr, "cache or output allocation failed\n");
        return 1;
    }
    if (host_cache_payload) memset(host_cache_payload, 0, host_cache_payload_bytes);

    early.host = &l0;
    early.tier_host_end = remap.tier_host_end;
    early.tier_mem_end = remap.tier_mem_end;
    early.all_cxl_io = argc == 4;

    static batch_t batch;
    batch_deferred_t deferred = {0};
    volatile uint64_t row_output_checksum = 0;
    int has_la = 0;
    int bid = 0;
    long total_ns = 0;
    long total_l0 = 0, total_mem_hit = 0, total_mem_refill = 0, total_io = 0;

    for (;;) {
        int nraw = read_batch(trace_fp, &remap, bid, lookahead, &has_la);
        if (nraw < 0) return 1;
        if (nraw == 0) break;

        static lpn_t mem_p[MAX_PAGES_PER_BATCH], io_p[MAX_PAGES_PER_BATCH];
        static int mem_batch_idx[MAX_PAGES_PER_BATCH], io_batch_idx[MAX_PAGES_PER_BATCH];
        static int io_admit_l0[MAX_PAGES_PER_BATCH], io_read[MAX_PAGES_PER_BATCH];
        static int l0_batch_idx[MAX_PAGES_PER_BATCH];
        static long refill_issue_ns[MAX_PAGES_PER_BATCH];
        int nm = 0, nio = 0, nl0 = 0;
        int cxl_mem_device_buffer_hit_pages = 0;
        int cxl_mem_device_buffer_refill_miss_pages = 0;
        int materialized_rows = 0;
        long last_refill_complete_ns = -1;
        long batch_ns;
        struct timespec request_start, request_end;

        clock_gettime(CLOCK_MONOTONIC, &request_start);
        early_begin();
        if (decode_and_group(raw_ids, nraw, &batch, &remap) < 0) {
            early_abandon();
            return 1;
        }
        const int refill_limit = (early.n + SPDK_QUEUE_DEPTH - 1) / SPDK_QUEUE_DEPTH;

        for (int i = 0; i < batch.n; i++) {
            lpn_t pg = batch.pages[i];
            int planned_mem = page_in_mem_tier(pg);
            if (early.slot[i] >= 0) {
                l0_touch_slot(&l0, early.slot[i]);
                l0_batch_idx[nl0++] = i;
                continue;
            }
            int route_mem = 0;
            if (planned_mem && !early.all_cxl_io && batch.counts[i] == 1) {
                if (l0_find_slot(&dc_shadow, pg) >= 0) {
                    refill_issue_ns[nm] = -1;
                    cxl_mem_device_buffer_hit_pages++;
                    route_mem = 1;
                } else if (cxl_mem_device_buffer_refill_miss_pages < refill_limit) {
                    l0_insert_slot(&dc_shadow, pg);
                    refill_issue_ns[nm] = elapsed_ns(&request_start);
                    cxl_mem_device_buffer_refill_miss_pages++;
                    route_mem = 1;
                }
            }
            if (route_mem) {
                mem_p[nm] = pg;
                mem_batch_idx[nm++] = i;
            } else {
                io_p[nio] = pg;
                io_batch_idx[nio] = i;
                io_admit_l0[nio] = pg < (lpn_t)remap.tier_host_end ||
                    (!planned_mem && batch.counts[i] >= L0_ADMIT_MIN_LOOKUPS);
                io_read[nio++] = early.read[i] >= 0 ? early.read[i] : early_read(pg);
            }
            if (!(i & 7)) early_pump();
        }

        for (int i = 0; i < nl0; i++) {
            int bi = l0_batch_idx[i];
            materialize_page_distinct_rows(host_cache_payload + (size_t)early.slot[bi] * PAGE_SIZE,
                                           &batch, bi, output_row_stride, row_output,
                                           &materialized_rows);
            early_pump();
        }
        if (early_finish_submission() < 0) return 1;

        for (int i = 0; i < nm; i++) {
            if (refill_issue_ns[i] < 0) continue;
            long issue_ns = refill_issue_ns[i];
            if (issue_ns < last_refill_complete_ns) issue_ns = last_refill_complete_ns;
            last_refill_complete_ns = issue_ns + CXL_MEM_REFILL_LAT_NS;
        }
        busy_wait_ns(cxl_mem_device_buffer_hit_pages * CXL_MEM_HIT_LAT_NS);
        while (elapsed_ns(&request_start) < last_refill_complete_ns) {
            int rc = spdk_nvme_qpair_process_completions(spdk_io.qpair, 0);
            if (rc < 0) {
                fprintf(stderr, "completion processing failed rc=%d\n", rc);
                early_abandon();
                return 1;
            }
        }
        for (int i = 0; i < nm; i++) {
            const unsigned char *mem_page = dax + mem_p[i] * PAGE_SIZE;
            materialize_page_distinct_rows(mem_page, &batch, mem_batch_idx[i], output_row_stride,
                                           row_output, &materialized_rows);
        }

        if (early_wait_reads() < 0) {
            early_abandon();
            return 1;
        }
        for (int i = 0; i < nio; i++) {
            const unsigned char *io_page =
                (const unsigned char *)spdk_io.buf + (size_t)io_read[i] * PAGE_SIZE;
            materialize_page_distinct_rows(io_page, &batch, io_batch_idx[i], output_row_stride,
                                           row_output, &materialized_rows);
            if (io_admit_l0[i]) {
                int cache_slot = l0_insert_slot(&l0, io_p[i]);
                if (cache_slot >= 0)
                    memcpy(host_cache_payload + (size_t)cache_slot * PAGE_SIZE, io_page, PAGE_SIZE);
            }
        }
        clock_gettime(CLOCK_MONOTONIC, &request_end);
        batch_ns = tdns(&request_start, &request_end);

        for (int i = 0; i < materialized_rows; i++)
            row_output_checksum += row_output[(size_t)i * output_row_stride];
        batch_stat_t stat = {
            .batch = bid,
            .total_ns = batch_ns,
            .raw_accesses = batch.raw_accesses,
            .materialized_rows = materialized_rows,
            .n_pages = batch.n,
            .n_l0 = nl0,
            .cxl_mem_hit_pages = cxl_mem_device_buffer_hit_pages,
            .cxl_mem_refill_pages = cxl_mem_device_buffer_refill_miss_pages,
            .n_io = nio,
        };
        if (batch_deferred_push(&deferred, &stat) < 0) return 1;
        total_ns += batch_ns;
        total_l0 += nl0;
        total_mem_hit += cxl_mem_device_buffer_hit_pages;
        total_mem_refill += cxl_mem_device_buffer_refill_miss_pages;
        total_io += nio;
        bid++;
    }

    if (bid == 0) {
        fprintf(stderr, "no batches from batch 0\n");
        return 1;
    }
    if (batch_deferred_write(&deferred, argv[2]) < 0) return 1;
    printf("Variant: %s\n", early.all_cxl_io ? "all-cxl-io" : "comet");
    printf("Batches: %d | Avg: %.4f ms/batch\n", bid, total_ns / 1e6 / bid);
    printf("Pages: host cache=%ld CXL.mem hits=%ld CXL.mem refills=%ld CXL.io=%ld\n",
           total_l0, total_mem_hit, total_mem_refill, total_io);
    printf("Row output checksum: %lu\n", (unsigned long)row_output_checksum);

    free(deferred.rows);
    free(row_output);
    free(host_cache_payload);
    free(l0.tags);
    free(l0.meta);
    free(dc_shadow.tags);
    free(dc_shadow.meta);
    fclose(trace_fp);
    munmap(dax, dax_size);
    close(dax_fd);
    return 0;
}
