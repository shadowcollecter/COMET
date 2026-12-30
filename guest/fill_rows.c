#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
static uint64_t row_word(uint64_t id, uint64_t i) { uint64_t x = (id * 64 + i + 1) * 0x9E3779B97F4A7C15ull;
    x = (x ^ (x >> 30)) * 0xBF58476D1CE4E5B9ull; x = (x ^ (x >> 27)) * 0x94D049BB133111EBull; return x ^ (x >> 31); }
int main(int c, char **v) {
    if (c != 3 || (strcmp(v[2], "fill") && strcmp(v[2], "check"))) return 2;
    FILE *f = fopen(v[1], "rb");
    if (!f || fseek(f, 0, SEEK_END)) { perror("table"); return 1; }
    long pages = ftell(f) / 64;
    rewind(f);
    long bad = 0, rows = 0; int check = !strcmp(v[2], "check"); uint32_t *t = malloc(pages * 64);
    if (!t || fread(t, 64, pages, f) != (size_t)pages) { perror("table"); return 1; }
    int fd = open("/dev/dax0.0", O_RDWR); volatile uint64_t *m = mmap(NULL, 10ul << 30, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (m == MAP_FAILED) { perror("mmap"); return 1; }
    for (long r = 0; r < pages * 16; r++) { rows += t[r] != UINT32_MAX;
        for (int i = 0; i < 32; i++) { uint64_t w = t[r] == UINT32_MAX ? 0 : row_word(t[r], i);
            if (check) bad += m[r * 32 + i] != w; else m[r * 32 + i] = w; } }
    printf("%s pages=%ld rows=%ld bad_words=%ld\n", v[2], pages, rows, bad); return bad != 0; }
