# Real-time telemetry

Feeds the future RL scaler with one summary per window of T ms. Separate from the dataset: the per-request CSVs are unchanged.

```
plant ──/dev/shm──▶ plant-collector ──UDP (MessagePack)──▶ RL agent
(one per plant)     (one per load generator)              (window assembly, features)
```

## Plant

At start the plant creates `/dev/shm/plants/<client_id>` and maps a fixed-size struct (`plants/common/include/telemetry.h`). The two threads update it with 64-bit atomic stores, one writer per field; the plant does no extra I/O and does not know whether a collector exists. The file is removed at exit. `TELEMETRY=0` turns it off.

| Field | Writer | Kind | Meaning |
|-------|--------|------|---------|
| `req_ok`, `req_fail` | control | cumulative | Requests. |
| `rtt_hist[16]`, `rtt_sum_ms` | control | cumulative | RTT of ok requests; bucket upper bounds 0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 30000 ms, then open. |
| `last_ok_ns` | control | instant | `CLOCK_MONOTONIC` of the last ok reply. |
| `v` | control | instant | Control input applied. |
| `iae`, `ise` | simulation | cumulative | ∫\|e_n\| dt and ∫e_n² dt, with e_n = (setpoint − y) / \|setpoint\|. |
| `saturated_s` | simulation | cumulative | Time with v at `u_min` or `u_max`. |
| `held_s` | simulation | cumulative | Time while the last request had failed (input held). |
| `setpoint`, `y`, `heartbeat_ns`, `sim_steps` | simulation | instant / cumulative | |

Fields can be one update apart from each other; each value is never torn.

## plant-collector

```bash
plants/bin/plant_collector --dest AGENT:9500 --period-ms 100 [--per-plant] [--tail 5] [--source gen1]
```

Every T ms, aligned to UTC (window k = [k·T, (k+1)·T)), it maps new files, reads every struct at (k+1)·T and sends one datagram. Plants whose PID no longer exists are dropped (and their file removed); a heartbeat older than `--stale-ms` (1000) marks a plant stale. When a plant goes away its last values stay in the aggregate (`retired`), so the aggregate never decreases. Must run in the same PID namespace as the plants.

## Message

MessagePack map; every counter is cumulative, the receiver computes deltas.

| Key | Content |
|-----|---------|
| `v` | 1 |
| `source`, `kind` | Hostname (or `--source`), `plants`. |
| `seq` | Message number of this source. |
| `boot_us` | Collector start time; changes on restart (counters restart too). |
| `window_start_us`, `window_end_us` | k·T and (k+1)·T, UTC µs. |
| `payload.n_plants`, `n_stale` | Live and stale plants. |
| `payload.rtt_bounds_ms` | Histogram bucket bounds. |
| `payload.agg` | Sum over plants (including retired): the cumulative fields above + `retired` (count). |
| `payload.tail_error` | Top N plants by IAE in the window. |
| `payload.tail_stale` | Top N plants by time since the last ok reply (`since_ok_ms`). |
| `payload.worst` | Worst plant of the window per signal, over all plants: `iae_rate` (IAE per second), `held_frac`, `saturated_frac`, `fail_rate`, `rtt_mean_ms`, `since_ok_ms`. Each is `{v, id}`, or `nil` when no plant has a value (e.g. `rtt_mean_ms` with no ok request). On ties the first plant found wins. |
| `payload.plants` | All plants, with `--per-plant`; dropped (`plants_truncated`) if the datagram would exceed 64 KB. |

Plant rows: `id` (`<source>/<client_id>`), `plant`, `pid`, `stale`, the cumulative fields, `setpoint`, `y`, `v`, `since_ok_ms`, `hb_age_ms` and `window`: the deltas since the previous collector sample (`span_s`, `req_ok`, `req_fail`, `rtt_sum_ms`, `rtt_hist`, `iae`, `ise`, `saturated_s`, `held_s`), `nil` on a plant's first sample. They are computed from the collector's own samples, so they stay correct when datagrams are lost and let the agent read the tail plants without having seen them before.

## Receiver

The receiver belongs to the RL agent, which lives in a separate repository. What it must do with these messages:

- Group messages by (`kind`, `source`) and `window_end_us`; close window k when every active source has reported or at (k+1)·T + a slack.
- Compute deltas against the previous message of the same source, whatever its window: if datagrams were lost the delta covers several windows (`seq` difference > 1) and is still correct.
- Treat a change of `boot_us`, a smaller `seq` or a counter going back as a reset (no delta for that window).
- To combine generators, sum per-second rates and add the RTT histograms as counts; take the maximum of each `worst` signal.

Clocks must be synchronised (chrony, see [architecture](architecture.md#clocks)) for windows from different machines to line up. T is not fixed yet; 100 ms is only the default.
