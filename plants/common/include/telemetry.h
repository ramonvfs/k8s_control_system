#ifndef TELEMETRY_H
#define TELEMETRY_H

/*
 * Real-time telemetry shared between a plant and the plant-collector.
 *
 * Each plant maps one fixed-size struct at TELEMETRY_DIR/<client_id> and
 * updates it in memory (no I/O, no socket). The plant-collector, a separate
 * process on the same load generator, copies the structs every T ms and sends
 * one UDP datagram per window to the RL agent. See docs/telemetry.md.
 *
 * Rules:
 *  - Every field has exactly one writer thread (control or simulation) and is
 *    written with a relaxed 64-bit atomic store, so a reader never sees a torn
 *    value. Fields may be one update apart from each other (acceptable).
 *  - Cumulative fields only grow; readers compute deltas, so a late read or a
 *    lost datagram loses resolution, not data.
 *  - Doubles are stored as their IEEE-754 bit pattern in a uint64_t.
 */

#include <stdint.h>
#include <string.h>

#define TELEMETRY_DIR      "/dev/shm/plants"
#define TELEMETRY_MAGIC    0x504C5454u   /* "PLTT" */
#define TELEMETRY_VERSION  1u
#define TELEMETRY_RTT_BUCKETS 16

/* Upper bounds (ms, inclusive) of the RTT histogram buckets; the last bucket
 * is open-ended. Only successful requests are counted. */
static const double TELEMETRY_RTT_BOUNDS_MS[TELEMETRY_RTT_BUCKETS - 1] = {
    0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 30000,
};

typedef struct {
    /* --- header, written once at start --- */
    uint32_t magic;
    uint32_t version;
    uint32_t pid;
    uint32_t _pad0;
    char     client_id[128];
    char     plant[16];
    uint64_t start_ns;          /* CLOCK_MONOTONIC at start */

    /* --- simulation thread --- */
    uint64_t heartbeat_ns;      /* CLOCK_MONOTONIC of the last simulation step */
    uint64_t sim_steps;         /* cumulative */
    uint64_t iae;               /* double: integral of |e_norm| dt (s) */
    uint64_t ise;               /* double: integral of e_norm^2 dt (s) */
    uint64_t saturated_s;       /* double: time with v at u_min or u_max (s) */
    uint64_t held_s;            /* double: time while the last request had failed (s) */
    uint64_t setpoint;          /* double, instantaneous */
    uint64_t y;                 /* double, instantaneous */

    /* --- control thread --- */
    uint64_t req_ok;            /* cumulative */
    uint64_t req_fail;          /* cumulative */
    uint64_t rtt_hist[TELEMETRY_RTT_BUCKETS];  /* cumulative, ok requests only */
    uint64_t rtt_sum_ms;        /* double, cumulative, ok requests only */
    uint64_t last_ok_ns;        /* CLOCK_MONOTONIC of the last ok reply (0 = none) */
    uint64_t v;                 /* double, instantaneous control input */
    uint64_t last_failed;       /* 1 if the most recent request failed */
} plant_telemetry_t;

static inline uint64_t tel_d2u(double d) { uint64_t u; memcpy(&u, &d, sizeof u); return u; }
static inline double   tel_u2d(uint64_t u) { double d; memcpy(&d, &u, sizeof d); return d; }

static inline void tel_store(uint64_t *field, uint64_t value) {
    __atomic_store_n(field, value, __ATOMIC_RELAXED);
}
static inline uint64_t tel_load(const uint64_t *field) {
    return __atomic_load_n(field, __ATOMIC_RELAXED);
}

static inline int tel_rtt_bucket(double ms) {
    for (int i = 0; i < TELEMETRY_RTT_BUCKETS - 1; i++)
        if (ms <= TELEMETRY_RTT_BOUNDS_MS[i]) return i;
    return TELEMETRY_RTT_BUCKETS - 1;
}

#endif
