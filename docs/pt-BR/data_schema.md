# Esquema dos dados

[English](../data_schema.md)

Arquivos CSV com uma linha de cabeçalho. `TimestampFormat_us` (`AAAA-MM-DD HH:MM:SS.ffffff`) e `Timestamp_us` (µs desde a época Unix) são o mesmo instante, em UTC.

## Log da planta

Uma linha por requisição (ou a cada `LOG_EVERY`).

| Coluna | Unidade | Descrição |
|--------|---------|-----------|
| `TimestampFormat_us`, `Timestamp_us` | – | Instante de envio da requisição. |
| `t` | s | Tempo de simulação do estado usado. |
| `seq` | – | Índice da requisição a partir de 0, enviado ao controlador. |
| `setpoint`, `y`, `error` | planta¹ | Referência, saída, setpoint − y. |
| `e`, `ed` | – | Entradas normalizadas enviadas: `ki·error`, `kp·Δerror`. |
| `s` | – | Saída do controlador (0 em caso de falha). |
| `v` | entrada¹ | Entrada de controle aplicada. |
| `requestDelay` | ms | Tempo de ida e volta da transação HTTP. |
| `connectTime` | ms | Até a conexão TCP ser estabelecida (0 se reutilizada). |
| `firstByteTime` | ms | Até o primeiro byte da resposta (inclui `connectTime`). |
| `measuredLoopTime` | ms | Tempo desde o início da iteração anterior. |
| `requestTime` | ms | `REQUEST_PERIOD_MS` configurado (0 = modo livre). |
| `httpStatus`, `curlCode` | – | Status HTTP (0 = sem resposta) e código da libcurl (0 = OK). |
| `ok` | 0/1 | A requisição deu certo e `u` foi lido. |
| `pod` | – | Réplica que respondeu. |

¹ carro: m/s, N · motor CC: rad/s, V · tanque: m, 0–1.

## Log do controlador

| Coluna | Unidade | Descrição |
|--------|---------|-----------|
| `TimestampFormat_us`, `Timestamp_us` | – | Instante em que a requisição chegou ao handler. |
| `ElapsedTime_us` | µs | Desde o início do processo. |
| `Pod` | – | Nome da réplica. |
| `IIoT_name`, `seq` | – | `client_id` e `seq` enviados pela planta (`-`, −1 se ausentes). |
| `e`, `ed`, `s` | – | Entradas como recebidas (antes da limitação) e saída. |
| `Request_rate` | req/s | Requisições neste pod nos últimos `RATE_WINDOW_MS`. |
| `LockWait_us` | µs | Espera pelo mutex da inferência. |
| `Inference_us` | µs | Cálculo do FIS. |
| `Handler_us` | µs | Da entrada no handler até a resposta pronta. |

## Logs do coletor (CPU e rede)

`Pod_CPU_<início, UTC>[_Exp_<EXP_NAME>]_node_<nó>.csv` e `Pod_Net_…`, um par por nó. Uma linha por pod por amostra em cada arquivo: CPU a cada `CPU_SAMPLE_MS` e rede a cada `NET_SAMPLE_MS` (ambos com padrão `SAMPLE_MS`, 100 ms; o `collector.yaml` usa 10 ms e 100 ms). As amostras de rede são feitas na mesma leitura de uma linha de CPU, então cada linha de rede se cruza exatamente com uma linha de CPU por (`Timestamp_us`, `Pod`). Os valores são deltas dos contadores do kernel no intervalo, exceto `Tcp_CurrEstab`; as taxas ficam para a análise. Os contadores de rede cobrem todo o namespace de rede do pod, incluindo as probes. A primeira leitura de um pod, e a leitura após um reset dos contadores, só definem a base.

Colunas nos dois arquivos:

| Coluna | Unidade | Descrição |
|--------|---------|-----------|
| `TimestampFormat_us`, `Timestamp_us` | – | Fim do intervalo (leitura dos contadores). |
| `Node`, `Pod` | – | Nó e pod (igual ao `Pod` do log do controlador). |
| `SampleTime_us` | µs | Intervalo medido desde a linha anterior deste pod. |
| `ConfigSampleTime_us` | µs | Período configurado. |
| `PodsOnNode` | – | Pods da aplicação em execução no nó. |

Arquivo de CPU:

| Coluna | Unidade | Descrição |
|--------|---------|-----------|
| `CPU_usage_us` | µs | Tempo de CPU do pod. Milicores = `CPU_usage_us / SampleTime_us × 1000`. |
| `CPU_throttled_us`, `CPU_nr_throttled` | µs, – | Tempo limitado pelo limite de CPU; períodos CFS limitados. |

Arquivo de rede:

| Coluna | Unidade | Descrição |
|--------|---------|-----------|
| `Rx_bytes`, `Rx_packets`, `Rx_drops`, `Tx_bytes`, `Tx_packets` | B, – | Interface do pod (`eth0`). |
| `Tcp_ActiveOpens`, `Tcp_PassiveOpens` | – | Conexões abertas pelo pod / aceitas nele. Com uma conexão por requisição, `Tcp_PassiveOpens` = requisições recebidas. |
| `Tcp_RetransSegs` | – | Segmentos retransmitidos. |
| `Tcp_ListenOverflows`, `Tcp_ListenDrops` | – | Conexões descartadas porque a fila de accept (backlog do `listen`) estava cheia. |
| `Tcp_CurrEstab` | – | Conexões estabelecidas no momento da leitura (instantâneo). |

## Eventos dos pods

`Pod_Events_<início, UTC>[_Exp_<EXP_NAME>]_node_<nó>.csv`. Cada nó registra os próprios pods; juntos, os arquivos cobrem todo o Deployment. Horário = quando o coletor viu a mudança pelo watch da API.

| Coluna | Descrição |
|--------|-----------|
| `TimestampFormat_us`, `Timestamp_us`, `Node`, `Pod` | Como acima. |
| `Event` | `added` (escalonado no nó), `existing` (já existia quando o coletor iniciou), `phase`, `ready`, `not_ready`, `terminating`, `deleted`. |
| `Phase`, `Ready` | Fase e prontidão (0/1) do pod após o evento. |

## Cruzamento

```python
joined = plant.assign(IIoT_name=client_id).merge(ctrl, on=["IIoT_name", "seq"])
joined["network_ms"] = joined.requestDelay - joined.Handler_us / 1000
```

O `seq` recomeça em cada processo de planta, então o `client_id` precisa ser único por execução.
