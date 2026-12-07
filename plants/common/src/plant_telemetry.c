#include "plant_telemetry.h"

#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

static char g_path[512];

static uint64_t mono_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}

plant_telemetry_t *telemetry_open(const char *client_id, const char *plant) {
    const char *env = getenv("TELEMETRY");
    if (env && *env && atoi(env) == 0) return NULL;

    if (mkdir(TELEMETRY_DIR, 0777) != 0 && errno != EEXIST) {
        fprintf(stderr, "telemetry: mkdir %s: %s (disabled)\n", TELEMETRY_DIR, strerror(errno));
        return NULL;
    }

    /* The file name is the client id; '/' would create a subdirectory. */
    char name[sizeof(((plant_telemetry_t *)0)->client_id)];
    snprintf(name, sizeof name, "%s", client_id);
    for (char *p = name; *p; p++)
        if (*p == '/') *p = '_';
    snprintf(g_path, sizeof g_path, "%s/%s", TELEMETRY_DIR, name);

    /* Write to a temporary name and rename, so the collector never maps a
     * file whose header is not filled yet. */
    char tmp[sizeof g_path + 16];
    snprintf(tmp, sizeof tmp, "%s.%d.tmp", g_path, (int)getpid());
    int fd = open(tmp, O_RDWR | O_CREAT | O_TRUNC, 0644);
    if (fd < 0) {
        fprintf(stderr, "telemetry: open %s: %s (disabled)\n", tmp, strerror(errno));
        return NULL;
    }
    if (ftruncate(fd, sizeof(plant_telemetry_t)) != 0) {
        fprintf(stderr, "telemetry: ftruncate: %s (disabled)\n", strerror(errno));
        close(fd);
        unlink(tmp);
        return NULL;
    }
    plant_telemetry_t *tel = mmap(NULL, sizeof *tel, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    if (tel == MAP_FAILED) {
        fprintf(stderr, "telemetry: mmap: %s (disabled)\n", strerror(errno));
        unlink(tmp);
        return NULL;
    }

    memset(tel, 0, sizeof *tel);
    tel->magic = TELEMETRY_MAGIC;
    tel->version = TELEMETRY_VERSION;
    tel->pid = (uint32_t)getpid();
    snprintf(tel->client_id, sizeof tel->client_id, "%s", client_id);
    snprintf(tel->plant, sizeof tel->plant, "%s", plant);
    tel->start_ns = mono_ns();
    tel_store(&tel->heartbeat_ns, tel->start_ns);

    if (rename(tmp, g_path) != 0) {
        fprintf(stderr, "telemetry: rename to %s: %s (disabled)\n", g_path, strerror(errno));
        munmap(tel, sizeof *tel);
        unlink(tmp);
        return NULL;
    }
    return tel;
}

void telemetry_close(plant_telemetry_t *tel) {
    if (!tel) return;
    /* Remove only if the file is still ours (another plant with the same
     * client id may have replaced it). */
    pid_t mine = (pid_t)tel->pid;
    int fd = open(g_path, O_RDONLY);
    if (fd >= 0) {
        plant_telemetry_t hdr;
        if (read(fd, &hdr, sizeof hdr) == (ssize_t)sizeof hdr && (pid_t)hdr.pid == mine)
            unlink(g_path);
        close(fd);
    }
    munmap(tel, sizeof *tel);
}
