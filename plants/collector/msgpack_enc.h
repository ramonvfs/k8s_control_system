#ifndef MSGPACK_ENC_H
#define MSGPACK_ENC_H

/* Minimal MessagePack encoder (only the types the collector sends).
 * Writes into a fixed buffer; on overflow sets mp->overflow and stops. */

#include <stddef.h>
#include <stdint.h>
#include <string.h>

typedef struct {
    uint8_t *buf;
    size_t cap, len;
    int overflow;
} mp_buf_t;

static inline void mp_init(mp_buf_t *mp, uint8_t *buf, size_t cap) {
    mp->buf = buf; mp->cap = cap; mp->len = 0; mp->overflow = 0;
}

static inline void mp_raw(mp_buf_t *mp, const void *p, size_t n) {
    if (mp->overflow || mp->len + n > mp->cap) { mp->overflow = 1; return; }
    memcpy(mp->buf + mp->len, p, n);
    mp->len += n;
}

static inline void mp_be(mp_buf_t *mp, uint8_t tag, uint64_t v, int bytes) {
    uint8_t b[9];
    b[0] = tag;
    for (int i = 0; i < bytes; i++) b[1 + i] = (uint8_t)(v >> (8 * (bytes - 1 - i)));
    mp_raw(mp, b, 1 + (size_t)bytes);
}

static inline void mp_nil(mp_buf_t *mp) { uint8_t b = 0xc0; mp_raw(mp, &b, 1); }
static inline void mp_bool(mp_buf_t *mp, int v) { uint8_t b = v ? 0xc3 : 0xc2; mp_raw(mp, &b, 1); }

static inline void mp_uint(mp_buf_t *mp, uint64_t v) {
    if (v < 128) { uint8_t b = (uint8_t)v; mp_raw(mp, &b, 1); }
    else if (v <= 0xff) mp_be(mp, 0xcc, v, 1);
    else if (v <= 0xffff) mp_be(mp, 0xcd, v, 2);
    else if (v <= 0xffffffffull) mp_be(mp, 0xce, v, 4);
    else mp_be(mp, 0xcf, v, 8);
}

static inline void mp_int(mp_buf_t *mp, int64_t v) {
    if (v >= 0) { mp_uint(mp, (uint64_t)v); return; }
    if (v >= -32) { uint8_t b = (uint8_t)(int8_t)v; mp_raw(mp, &b, 1); }
    else mp_be(mp, 0xd3, (uint64_t)v, 8);
}

static inline void mp_double(mp_buf_t *mp, double d) {
    uint64_t u;
    memcpy(&u, &d, sizeof u);
    mp_be(mp, 0xcb, u, 8);
}

static inline void mp_str(mp_buf_t *mp, const char *s) {
    size_t n = strlen(s);
    if (n < 32) { uint8_t b = (uint8_t)(0xa0 | n); mp_raw(mp, &b, 1); }
    else if (n <= 0xff) mp_be(mp, 0xd9, n, 1);
    else mp_be(mp, 0xda, n, 2);
    mp_raw(mp, s, n);
}

static inline void mp_array(mp_buf_t *mp, uint32_t n) {
    if (n < 16) { uint8_t b = (uint8_t)(0x90 | n); mp_raw(mp, &b, 1); }
    else if (n <= 0xffff) mp_be(mp, 0xdc, n, 2);
    else mp_be(mp, 0xdd, n, 4);
}

static inline void mp_map(mp_buf_t *mp, uint32_t n) {
    if (n < 16) { uint8_t b = (uint8_t)(0x80 | n); mp_raw(mp, &b, 1); }
    else if (n <= 0xffff) mp_be(mp, 0xde, n, 2);
    else mp_be(mp, 0xdf, n, 4);
}

#endif
