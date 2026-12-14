# Data schema

[Português](pt-BR/data_schema.md)

CSV files with one header line. `TimestampFormat_us` (`YYYY-MM-DD HH:MM:SS.ffffff`) and `Timestamp_us` (µs since epoch) are the same instant, in UTC.

## Plant log

One row per request (or every `LOG_EVERY`).

| Column | Unit | Description |
|--------|------|-------------|
| `TimestampFormat_us`, `Timestamp_us` | – | Time the request was sent. |
| `t` | s | Simulation time of the state used. |
| `seq` | – | Request index from 0, sent to the controller. |
| `setpoint`, `y`, `error` | plant¹ | Reference, output, setpoint − y. |
| `e`, `ed` | – | Normalized inputs sent: `ki·error`, `kp·Δerror`. |
| `s` | – | Controller output (0 on failure). |
| `v` | input¹ | Control input applied. |
| `requestDelay` | ms | Round-trip time of the HTTP transaction. |
| `connectTime` | ms | Until TCP connection established (0 if reused). |
| `firstByteTime` | ms | Until first response byte (includes `connectTime`). |
| `measuredLoopTime` | ms | Time since the previous iteration started. |
| `requestTime` | ms | Configured `REQUEST_PERIOD_MS` (0 = free-running). |
| `httpStatus`, `curlCode` | – | HTTP status (0 = no reply) and libcurl code (0 = OK). |
| `ok` | 0/1 | Request succeeded and `u` was parsed. |
| `pod` | – | Replica that answered. |

¹ car: m/s, N · dc_motor: rad/s, V · tank: m, 0–1.

## Controller log

| Column | Unit | Description |
|--------|------|-------------|
| `TimestampFormat_us`, `Timestamp_us` | – | Time the request reached the handler. |
| `ElapsedTime_us` | µs | Since process start. |
| `Pod` | – | Replica name. |
| `IIoT_name`, `seq` | – | `client_id` and `seq` sent by the plant (`-`, −1 if absent). |
| `e`, `ed`, `s` | – | Inputs as received (before clamping) and output. |
| `Request_rate` | req/s | Requests on this pod in the last `RATE_WINDOW_MS`. |
| `LockWait_us` | µs | Wait for the inference mutex. |
| `Inference_us` | µs | FIS computation. |
| `Handler_us` | µs | Handler entry to response ready. |

## Collector logs (CPU and network)

`Pod_CPU_<start, UTC>[_Exp_<EXP_NAME>]_node_<node>.csv` and `Pod_Net_…`, one pair per node. One row per pod per sample in each file: CPU every `CPU_SAMPLE_MS` and network every `NET_SAMPLE_MS` (both default to `SAMPLE_MS`, 100 ms; `collector.yaml` uses 10 ms and 100 ms). Network samples are taken in the same reading as a CPU row, so each network row joins exactly one CPU row on (`Timestamp_us`, `Pod`). Values are deltas of kernel counters over the interval, except `Tcp_CurrEstab`; rates are left to the analysis. Network counters cover the pod's whole network namespace, probes included. A pod's first reading, and the reading after a counter reset, only set a baseline.

Columns in both files:

| Column | Unit | Description |
|--------|------|-------------|
| `TimestampFormat_us`, `Timestamp_us` | – | End of the interval (counters read). |
| `Node`, `Pod` | – | Node and pod (same as the controller log's `Pod`). |
| `SampleTime_us` | µs | Measured interval since this pod's previous row. |
| `ConfigSampleTime_us` | µs | Configured period. |
| `PodsOnNode` | – | Application pods running on the node. |

CPU file:

| Column | Unit | Description |
|--------|------|-------------|
| `CPU_usage_us` | µs | CPU time of the pod. Millicores = `CPU_usage_us / SampleTime_us × 1000`. |
| `CPU_throttled_us`, `CPU_nr_throttled` | µs, – | Time throttled by the CPU limit; throttled CFS periods. |

Network file:

| Column | Unit | Description |
|--------|------|-------------|
| `Rx_bytes`, `Rx_packets`, `Rx_drops`, `Tx_bytes`, `Tx_packets` | B, – | Pod interface (`eth0`). |
| `Tcp_ActiveOpens`, `Tcp_PassiveOpens` | – | Connections opened by / accepted in the pod. With one connection per request, `Tcp_PassiveOpens` = requests received. |
| `Tcp_RetransSegs` | – | Retransmitted segments. |
| `Tcp_ListenOverflows`, `Tcp_ListenDrops` | – | Connections dropped because the accept queue (listen backlog) was full. |
| `Tcp_CurrEstab` | – | Established connections at the read (instantaneous). |

## Pod events log

`Pod_Events_<start, UTC>[_Exp_<EXP_NAME>]_node_<node>.csv`. Each node logs its own pods; together the files cover the whole Deployment. Time = when the collector saw the change through the API watch.

| Column | Description |
|--------|-------------|
| `TimestampFormat_us`, `Timestamp_us`, `Node`, `Pod` | As above. |
| `Event` | `added` (scheduled on the node), `existing` (already there when the collector started), `phase`, `ready`, `not_ready`, `terminating`, `deleted`. |
| `Phase`, `Ready` | Pod phase and readiness (0/1) after the event. |

## Joining

```python
joined = plant.assign(IIoT_name=client_id).merge(ctrl, on=["IIoT_name", "seq"])
joined["network_ms"] = joined.requestDelay - joined.Handler_us / 1000
```

`seq` restarts in each plant process, so `client_id` must be unique per run.
