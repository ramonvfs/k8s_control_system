/*
 * plant-collector: reads the telemetry structs of every plant on this load
 * generator (TELEMETRY_DIR, see common/include/telemetry.h) and sends one
 * MessagePack UDP datagram per window of T ms to the RL agent.
 *
 *   plant_collector --dest HOST:PORT [--period-ms T] [--source NAME]
 *                   [--tail N] [--per-plant] [--stale-ms MS] [--dir DIR]
 *                   [--count K] [--verbose]
 *
 * Windows are aligned to UTC: window k = [k*T, (k+1)*T). The snapshot for
 * window k is taken at (k+1)*T and every counter in the message is
 * cumulative, so the receiver computes deltas and a lost datagram only costs
 * the resolution of one window. Message layout: docs/telemetry.md.
 *
 * The collector must run in the same PID namespace as the plants (it checks
 * plant PIDs to drop dead plants).
 */
#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <getopt.h>
#include <netdb.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#include "msgpack_enc.h"
#include "telemetry.h"

#define MAX_DATAGRAM 65507
#define MSG_VERSION 1

/* ------------------------------------------------------------------------ */

typedef struct {
    uint32_t pid;
    uint64_t start_ns, heartbeat_ns, last_ok_ns, sim_steps;
    uint64_t req_ok, req_fail, rtt_hist[TELEMETRY_RTT_BUCKETS];
    double rtt_sum_ms, iae, ise, saturated_s, held_s;
    double setpoint, y, v;
} snap_t;

typedef struct {
    char name[256];             /* file name in the directory */
    ino_t ino;
    const plant_telemetry_t *map;
    char id[200];               /* "<source>/<client_id>" */
    char plant[16];
    snap_t cur, prev;           /* this and the previous collector sample */
    uint64_t sample_ns, prev_sample_ns;
    unsigned long samples;
    int have_prev;
    int seen, stale;
    double win_iae, since_ok_ms, hb_age_ms;
} entry_t;

typedef struct {
    uint64_t req_ok, req_fail, rtt_hist[TELEMETRY_RTT_BUCKETS], sim_steps;
    double rtt_sum_ms, iae, ise, saturated_s, held_s;
} totals_t;

static struct {
    const char *dest, *dir;
    char source[64];
    long period_ms, stale_ms, count;
    int tail, per_plant, verbose;
} g_opt = { .dir = TELEMETRY_DIR, .period_ms = 100, .stale_ms = 1000, .tail = 5 };

static entry_t *g_ent;
static size_t g_n, g_cap;
static totals_t g_retired;      /* last values of plants that are gone */
static uint64_t g_retired_count;
static volatile sig_atomic_t g_running = 1;

static void on_signal(int sig) { (void)sig; g_running = 0; }

static uint64_t clock_ns(clockid_t c) {
    struct timespec ts;
    clock_gettime(c, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}

/* ------------------------------------------------------------------------ */
/* Plant table                                                              */
/* ------------------------------------------------------------------------ */

static void read_snap(const plant_telemetry_t *t, snap_t *s) {
    s->pid = t->pid;
    s->start_ns = t->start_ns;
    s->heartbeat_ns = tel_load(&t->heartbeat_ns);
    s->last_ok_ns = tel_load(&t->last_ok_ns);
    s->sim_steps = tel_load(&t->sim_steps);
    s->req_ok = tel_load(&t->req_ok);
    s->req_fail = tel_load(&t->req_fail);
    for (int i = 0; i < TELEMETRY_RTT_BUCKETS; i++) s->rtt_hist[i] = tel_load(&t->rtt_hist[i]);
    s->rtt_sum_ms = tel_u2d(tel_load(&t->rtt_sum_ms));
    s->iae = tel_u2d(tel_load(&t->iae));
    s->ise = tel_u2d(tel_load(&t->ise));
    s->saturated_s = tel_u2d(tel_load(&t->saturated_s));
    s->held_s = tel_u2d(tel_load(&t->held_s));
    s->setpoint = tel_u2d(tel_load(&t->setpoint));
    s->y = tel_u2d(tel_load(&t->y));
    s->v = tel_u2d(tel_load(&t->v));
}

static void add_totals(totals_t *t, const snap_t *s) {
    t->req_ok += s->req_ok;
    t->req_fail += s->req_fail;
    for (int i = 0; i < TELEMETRY_RTT_BUCKETS; i++) t->rtt_hist[i] += s->rtt_hist[i];
    t->sim_steps += s->sim_steps;
    t->rtt_sum_ms += s->rtt_sum_ms;
    t->iae += s->iae;
    t->ise += s->ise;
    t->saturated_s += s->saturated_s;
    t->held_s += s->held_s;
}

/* Keeps the plant's final counters in the aggregate, so the aggregate stays
 * monotonic when plants stop. */
static void retire(size_t i, int unlink_file) {
    entry_t *e = &g_ent[i];
    read_snap(e->map, &e->cur);
    add_totals(&g_retired, &e->cur);
    g_retired_count++;
    if (g_opt.verbose) fprintf(stderr, "plant gone: %s (pid %u)\n", e->id, e->cur.pid);
    munmap((void *)e->map, sizeof(plant_telemetry_t));
    if (unlink_file) {
        char path[512];
        struct stat st;
        snprintf(path, sizeof path, "%s/%s", g_opt.dir, e->name);
        if (stat(path, &st) == 0 && st.st_ino == e->ino) unlink(path);
    }
    g_ent[i] = g_ent[--g_n];
}

static const plant_telemetry_t *map_file(const char *path, ino_t *ino) {
    int fd = open(path, O_RDONLY);
    if (fd < 0) return NULL;
    struct stat st;
    if (fstat(fd, &st) != 0 || st.st_size < (off_t)sizeof(plant_telemetry_t)) {
        close(fd);
        return NULL;
    }
    void *p = mmap(NULL, sizeof(plant_telemetry_t), PROT_READ, MAP_SHARED, fd, 0);
    close(fd);
    if (p == MAP_FAILED) return NULL;
    const plant_telemetry_t *t = p;
    if (t->magic != TELEMETRY_MAGIC || t->version != TELEMETRY_VERSION) {
        munmap(p, sizeof(plant_telemetry_t));
        return NULL;
    }
    *ino = st.st_ino;
    return t;
}

static void scan(void) {
    for (size_t i = 0; i < g_n; i++) g_ent[i].seen = 0;

    DIR *d = opendir(g_opt.dir);
    if (d) {
        struct dirent *de;
        while ((de = readdir(d))) {
            const char *n = de->d_name;
            size_t len = strlen(n);
            if (n[0] == '.' || (len > 4 && strcmp(n + len - 4, ".tmp") == 0)) continue;
            if (len >= sizeof g_ent[0].name) continue;

            char path[512];
            struct stat st;
            snprintf(path, sizeof path, "%s/%s", g_opt.dir, n);
            if (stat(path, &st) != 0 || !S_ISREG(st.st_mode)) continue;

            size_t i;
            for (i = 0; i < g_n; i++)
                if (strcmp(g_ent[i].name, n) == 0) break;
            if (i < g_n) {
                if (g_ent[i].ino == st.st_ino) { g_ent[i].seen = 1; continue; }
                retire(i, 0);   /* replaced by a new plant with the same id */
            }

            ino_t ino;
            const plant_telemetry_t *t = map_file(path, &ino);
            if (!t) continue;
            if (g_n == g_cap) {
                g_cap = g_cap ? 2 * g_cap : 64;
                g_ent = realloc(g_ent, g_cap * sizeof *g_ent);
                if (!g_ent) { perror("realloc"); exit(1); }
            }
            entry_t *e = &g_ent[g_n++];
            memset(e, 0, sizeof *e);
            snprintf(e->name, sizeof e->name, "%s", n);
            e->ino = ino;
            e->map = t;
            snprintf(e->id, sizeof e->id, "%s/%.127s", g_opt.source, t->client_id);
            snprintf(e->plant, sizeof e->plant, "%.15s", t->plant);
            e->seen = 1;
            if (g_opt.verbose) fprintf(stderr, "plant found: %s (pid %u)\n", e->id, t->pid);
        }
        closedir(d);
    }

    /* Files that disappeared: the plant exited and removed it. */
    for (size_t i = g_n; i-- > 0;)
        if (!g_ent[i].seen) retire(i, 0);
}

static void sample(void) {
    uint64_t now = clock_ns(CLOCK_MONOTONIC);
    for (size_t i = g_n; i-- > 0;) {
        entry_t *e = &g_ent[i];
        e->prev = e->cur;
        e->prev_sample_ns = e->sample_ns;
        read_snap(e->map, &e->cur);
        e->sample_ns = now;
        e->samples++;

        if (kill((pid_t)e->cur.pid, 0) != 0 && errno == ESRCH) {
            retire(i, 1);       /* crashed without removing its file */
            continue;
        }
        e->have_prev = e->samples > 1;
        e->win_iae = e->have_prev ? e->cur.iae - e->prev.iae : 0.0;
        e->hb_age_ms = (double)(now - e->cur.heartbeat_ns) / 1e6;
        uint64_t ref = e->cur.last_ok_ns ? e->cur.last_ok_ns : e->cur.start_ns;
        e->since_ok_ms = (double)(now - ref) / 1e6;
        e->stale = e->hb_age_ms > (double)g_opt.stale_ms;
    }
}

/* ------------------------------------------------------------------------ */
/* Message                                                                  */
/* ------------------------------------------------------------------------ */

static void put_hist(mp_buf_t *mp, const uint64_t *h) {
    mp_array(mp, TELEMETRY_RTT_BUCKETS);
    for (int i = 0; i < TELEMETRY_RTT_BUCKETS; i++) mp_uint(mp, h[i]);
}

/* Per-plant deltas since the previous collector sample (one window). They come
 * from the collector's own samples, so a lost datagram does not affect them;
 * nil on the first sample of a plant. */
static void put_window(mp_buf_t *mp, const entry_t *e) {
    if (!e->have_prev) { mp_nil(mp); return; }
    const snap_t *a = &e->prev, *b = &e->cur;
    uint64_t ok = b->req_ok - a->req_ok, fail = b->req_fail - a->req_fail;
    uint64_t hist[TELEMETRY_RTT_BUCKETS];
    for (int i = 0; i < TELEMETRY_RTT_BUCKETS; i++) hist[i] = b->rtt_hist[i] - a->rtt_hist[i];
    double span_s = (double)(e->sample_ns - e->prev_sample_ns) / 1e9;
    mp_map(mp, 9);
    mp_str(mp, "span_s");       mp_double(mp, span_s);
    mp_str(mp, "req_ok");       mp_uint(mp, ok);
    mp_str(mp, "req_fail");     mp_uint(mp, fail);
    mp_str(mp, "rtt_sum_ms");   mp_double(mp, b->rtt_sum_ms - a->rtt_sum_ms);
    mp_str(mp, "rtt_hist");     put_hist(mp, hist);
    mp_str(mp, "iae");          mp_double(mp, b->iae - a->iae);
    mp_str(mp, "ise");          mp_double(mp, b->ise - a->ise);
    mp_str(mp, "saturated_s");  mp_double(mp, b->saturated_s - a->saturated_s);
    mp_str(mp, "held_s");       mp_double(mp, b->held_s - a->held_s);
}

static void put_plant(mp_buf_t *mp, const entry_t *e) {
    const snap_t *s = &e->cur;
    mp_map(mp, 19);
    mp_str(mp, "id");           mp_str(mp, e->id);
    mp_str(mp, "plant");        mp_str(mp, e->plant);
    mp_str(mp, "pid");          mp_uint(mp, s->pid);
    mp_str(mp, "stale");        mp_bool(mp, e->stale);
    mp_str(mp, "req_ok");       mp_uint(mp, s->req_ok);
    mp_str(mp, "req_fail");     mp_uint(mp, s->req_fail);
    mp_str(mp, "rtt_sum_ms");   mp_double(mp, s->rtt_sum_ms);
    mp_str(mp, "rtt_hist");     put_hist(mp, s->rtt_hist);
    mp_str(mp, "iae");          mp_double(mp, s->iae);
    mp_str(mp, "ise");          mp_double(mp, s->ise);
    mp_str(mp, "saturated_s");  mp_double(mp, s->saturated_s);
    mp_str(mp, "held_s");       mp_double(mp, s->held_s);
    mp_str(mp, "sim_steps");    mp_uint(mp, s->sim_steps);
    mp_str(mp, "setpoint");     mp_double(mp, s->setpoint);
    mp_str(mp, "y");            mp_double(mp, s->y);
    mp_str(mp, "v");            mp_double(mp, s->v);
    mp_str(mp, "since_ok_ms");  mp_double(mp, e->since_ok_ms);
    mp_str(mp, "hb_age_ms");    mp_double(mp, e->hb_age_ms);
    mp_str(mp, "window");       put_window(mp, e);
}

static int by_win_iae(const void *a, const void *b) {
    double x = (*(entry_t *const *)a)->win_iae, y = (*(entry_t *const *)b)->win_iae;
    return (x < y) - (x > y);
}
static int by_since_ok(const void *a, const void *b) {
    double x = (*(entry_t *const *)a)->since_ok_ms, y = (*(entry_t *const *)b)->since_ok_ms;
    return (x < y) - (x > y);
}

static void put_tail(mp_buf_t *mp, entry_t **order, int (*cmp)(const void *, const void *)) {
    qsort(order, g_n, sizeof *order, cmp);
    size_t n = g_n < (size_t)g_opt.tail ? g_n : (size_t)g_opt.tail;
    mp_array(mp, (uint32_t)n);
    for (size_t i = 0; i < n; i++) put_plant(mp, order[i]);
}

/* Worst plant of the window for each signal, over every plant with a valid
 * window (not only the tail). Sent as {"v": value, "id": plant} or nil. */
enum { W_IAE, W_HELD, W_SAT, W_FAIL, W_RTT, W_SINCE_OK, W_N };
static const char *const WORST_KEYS[W_N] = {
    "iae_rate", "held_frac", "saturated_frac", "fail_rate", "rtt_mean_ms", "since_ok_ms",
};

static void put_worst(mp_buf_t *mp) {
    double val[W_N];
    const entry_t *who[W_N] = {0};
    for (size_t i = 0; i < g_n; i++) {
        const entry_t *e = &g_ent[i];
        double x[W_N];
        int ok[W_N] = {0};
        x[W_SINCE_OK] = e->since_ok_ms; ok[W_SINCE_OK] = 1;
        if (e->have_prev) {
            const snap_t *a = &e->prev, *b = &e->cur;
            double span = (double)(e->sample_ns - e->prev_sample_ns) / 1e9;
            uint64_t nok = b->req_ok - a->req_ok, nfail = b->req_fail - a->req_fail;
            if (span > 0) {
                x[W_IAE] = (b->iae - a->iae) / span;                  ok[W_IAE] = 1;
                x[W_HELD] = (b->held_s - a->held_s) / span;           ok[W_HELD] = 1;
                x[W_SAT] = (b->saturated_s - a->saturated_s) / span;  ok[W_SAT] = 1;
            }
            if (nok + nfail) { x[W_FAIL] = (double)nfail / (double)(nok + nfail); ok[W_FAIL] = 1; }
            if (nok) { x[W_RTT] = (b->rtt_sum_ms - a->rtt_sum_ms) / (double)nok; ok[W_RTT] = 1; }
        }
        for (int k = 0; k < W_N; k++)
            if (ok[k] && (!who[k] || x[k] > val[k])) { val[k] = x[k]; who[k] = e; }
    }
    mp_map(mp, W_N);
    for (int k = 0; k < W_N; k++) {
        mp_str(mp, WORST_KEYS[k]);
        if (!who[k]) { mp_nil(mp); continue; }
        mp_map(mp, 2);
        mp_str(mp, "v");  mp_double(mp, val[k]);
        mp_str(mp, "id"); mp_str(mp, who[k]->id);
    }
}

static void encode(mp_buf_t *mp, uint64_t seq, uint64_t boot_us, uint64_t win_end_us,
                   int with_plants, int truncated) {
    totals_t agg = g_retired;
    uint32_t n_stale = 0;
    for (size_t i = 0; i < g_n; i++) {
        add_totals(&agg, &g_ent[i].cur);
        n_stale += (uint32_t)g_ent[i].stale;
    }

    mp_map(mp, 8);
    mp_str(mp, "v");               mp_uint(mp, MSG_VERSION);
    mp_str(mp, "source");          mp_str(mp, g_opt.source);
    mp_str(mp, "kind");            mp_str(mp, "plants");
    mp_str(mp, "seq");             mp_uint(mp, seq);
    mp_str(mp, "boot_us");         mp_uint(mp, boot_us);
    mp_str(mp, "window_start_us"); mp_uint(mp, win_end_us - (uint64_t)g_opt.period_ms * 1000);
    mp_str(mp, "window_end_us");   mp_uint(mp, win_end_us);

    mp_str(mp, "payload");
    mp_map(mp, with_plants ? 9 : 8);
    mp_str(mp, "n_plants");        mp_uint(mp, g_n - n_stale);
    mp_str(mp, "n_stale");         mp_uint(mp, n_stale);
    mp_str(mp, "rtt_bounds_ms");
    mp_array(mp, TELEMETRY_RTT_BUCKETS - 1);
    for (int i = 0; i < TELEMETRY_RTT_BUCKETS - 1; i++) mp_double(mp, TELEMETRY_RTT_BOUNDS_MS[i]);

    mp_str(mp, "agg");
    mp_map(mp, 10);
    mp_str(mp, "req_ok");          mp_uint(mp, agg.req_ok);
    mp_str(mp, "req_fail");        mp_uint(mp, agg.req_fail);
    mp_str(mp, "rtt_sum_ms");      mp_double(mp, agg.rtt_sum_ms);
    mp_str(mp, "rtt_hist");        put_hist(mp, agg.rtt_hist);
    mp_str(mp, "iae");             mp_double(mp, agg.iae);
    mp_str(mp, "ise");             mp_double(mp, agg.ise);
    mp_str(mp, "saturated_s");     mp_double(mp, agg.saturated_s);
    mp_str(mp, "held_s");          mp_double(mp, agg.held_s);
    mp_str(mp, "sim_steps");       mp_uint(mp, agg.sim_steps);
    mp_str(mp, "retired");         mp_uint(mp, g_retired_count);

    entry_t **order = malloc((g_n ? g_n : 1) * sizeof *order);
    for (size_t i = 0; i < g_n; i++) order[i] = &g_ent[i];
    mp_str(mp, "tail_error");      put_tail(mp, order, by_win_iae);
    mp_str(mp, "tail_stale");      put_tail(mp, order, by_since_ok);
    free(order);

    mp_str(mp, "worst");           put_worst(mp);
    mp_str(mp, "plants_truncated"); mp_bool(mp, truncated);
    if (with_plants) {
        mp_str(mp, "plants");
        mp_array(mp, (uint32_t)g_n);
        for (size_t i = 0; i < g_n; i++) put_plant(mp, &g_ent[i]);
    }
}

/* ------------------------------------------------------------------------ */

static int open_socket(struct sockaddr_storage *addr, socklen_t *alen) {
    char host[256];
    snprintf(host, sizeof host, "%s", g_opt.dest);
    char *colon = strrchr(host, ':');
    if (!colon) { fprintf(stderr, "--dest must be HOST:PORT\n"); return -1; }
    *colon = '\0';
    const char *port = colon + 1;
    char *h = host;
    if (h[0] == '[') { h++; char *rb = strchr(h, ']'); if (rb) *rb = '\0'; }

    struct addrinfo hints = { .ai_socktype = SOCK_DGRAM }, *res;
    int rc = getaddrinfo(h, port, &hints, &res);
    if (rc != 0) { fprintf(stderr, "%s: %s\n", g_opt.dest, gai_strerror(rc)); return -1; }
    int fd = socket(res->ai_family, SOCK_DGRAM, 0);
    if (fd >= 0) {
        memcpy(addr, res->ai_addr, res->ai_addrlen);
        *alen = res->ai_addrlen;
    }
    freeaddrinfo(res);
    return fd;
}

static void usage(const char *prog) {
    fprintf(stderr,
            "usage: %s --dest HOST:PORT [--period-ms T] [--source NAME] [--tail N]\n"
            "          [--per-plant] [--stale-ms MS] [--dir DIR] [--count K] [--verbose]\n", prog);
    exit(2);
}

int main(int argc, char *argv[]) {
    static const struct option opts[] = {
        {"dest", required_argument, 0, 'd'},   {"period-ms", required_argument, 0, 'T'},
        {"source", required_argument, 0, 's'}, {"tail", required_argument, 0, 'n'},
        {"per-plant", no_argument, 0, 'p'},    {"stale-ms", required_argument, 0, 'S'},
        {"dir", required_argument, 0, 'D'},    {"count", required_argument, 0, 'c'},
        {"verbose", no_argument, 0, 'v'},      {"help", no_argument, 0, 'h'},
        {0, 0, 0, 0},
    };
    gethostname(g_opt.source, sizeof g_opt.source - 1);
    char *dot = strchr(g_opt.source, '.');
    if (dot) *dot = '\0';

    int c;
    while ((c = getopt_long(argc, argv, "d:T:s:n:pS:D:c:vh", opts, NULL)) != -1) {
        switch (c) {
        case 'd': g_opt.dest = optarg; break;
        case 'T': g_opt.period_ms = atol(optarg); break;
        case 's': snprintf(g_opt.source, sizeof g_opt.source, "%s", optarg); break;
        case 'n': g_opt.tail = atoi(optarg); break;
        case 'p': g_opt.per_plant = 1; break;
        case 'S': g_opt.stale_ms = atol(optarg); break;
        case 'D': g_opt.dir = optarg; break;
        case 'c': g_opt.count = atol(optarg); break;
        case 'v': g_opt.verbose = 1; break;
        default: usage(argv[0]);
        }
    }
    if (!g_opt.dest || g_opt.period_ms <= 0 || g_opt.tail < 0) usage(argv[0]);

    struct sockaddr_storage addr;
    socklen_t alen;
    int sock = open_socket(&addr, &alen);
    if (sock < 0) return 1;

    struct sigaction sa = { .sa_handler = on_signal };
    sigemptyset(&sa.sa_mask);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);

    static uint8_t buf[MAX_DATAGRAM];
    const uint64_t period_ns = (uint64_t)g_opt.period_ms * 1000000ull;
    const uint64_t boot_us = clock_ns(CLOCK_REALTIME) / 1000;
    uint64_t seq = 0;

    fprintf(stderr, "plant-collector: %s -> %s every %ld ms (source %s)\n",
            g_opt.dir, g_opt.dest, g_opt.period_ms, g_opt.source);

    while (g_running && (g_opt.count == 0 || (long)seq < g_opt.count)) {
        /* Sleep until the next UTC-aligned window boundary. */
        uint64_t now = clock_ns(CLOCK_REALTIME);
        uint64_t boundary = (now / period_ns + 1) * period_ns;
        struct timespec ts = { (time_t)(boundary / 1000000000ull), (long)(boundary % 1000000000ull) };
        while (clock_nanosleep(CLOCK_REALTIME, TIMER_ABSTIME, &ts, NULL) == EINTR && g_running) {}
        if (!g_running) break;

        scan();
        sample();

        mp_buf_t mp;
        mp_init(&mp, buf, sizeof buf);
        encode(&mp, seq, boot_us, boundary / 1000, g_opt.per_plant, 0);
        if (mp.overflow && g_opt.per_plant) {
            mp_init(&mp, buf, sizeof buf);
            encode(&mp, seq, boot_us, boundary / 1000, 0, 1);
        }
        if (mp.overflow) {
            fprintf(stderr, "window %lu: message larger than a datagram, reduce --tail\n",
                    (unsigned long)seq);
            continue;
        }
        if (sendto(sock, buf, mp.len, 0, (struct sockaddr *)&addr, alen) < 0 && g_opt.verbose)
            perror("sendto");   /* e.g. ECONNREFUSED from a previous datagram: keep going */
        if (g_opt.verbose)
            fprintf(stderr, "seq %lu: %zu plants, %zu bytes\n", (unsigned long)seq, g_n, mp.len);
        seq++;
    }

    for (size_t i = g_n; i-- > 0;) munmap((void *)g_ent[i].map, sizeof(plant_telemetry_t));
    free(g_ent);
    close(sock);
    return 0;
}
