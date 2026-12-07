#ifndef PLANT_TELEMETRY_H
#define PLANT_TELEMETRY_H

#include "telemetry.h"

/*
 * Plant side of the real-time telemetry (see telemetry.h).
 *
 * telemetry_open() creates TELEMETRY_DIR/<client_id>, maps it and fills the
 * header. Returns NULL (with a warning) if TELEMETRY=0 or on any error: the
 * plant then runs exactly as before. telemetry_close() unmaps and removes it.
 */
plant_telemetry_t *telemetry_open(const char *client_id, const char *plant);
void telemetry_close(plant_telemetry_t *tel);

#endif
