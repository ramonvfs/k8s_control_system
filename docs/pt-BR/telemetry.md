# Telemetria em tempo real

Alimenta o futuro escalonador RL com um resumo por janela de T ms. É separada do dataset: os CSVs por requisição não mudam.

```
planta ──/dev/shm──▶ plant-collector ──UDP (MessagePack)──▶ agente RL
(uma por planta)     (um por gerador de carga)             (montagem das janelas, features)
```

## Planta

Ao iniciar, a planta cria `/dev/shm/plants/<client_id>` e mapeia um struct de tamanho fixo (`plants/common/include/telemetry.h`). As duas threads o atualizam com escritas atômicas de 64 bits, um escritor por campo; a planta não faz I/O novo nem sabe se existe um coletor. O arquivo é removido ao terminar. `TELEMETRY=0` desliga.

| Campo | Escritor | Tipo | Significado |
|-------|----------|------|-------------|
| `req_ok`, `req_fail` | controle | acumulado | Requisições. |
| `rtt_hist[16]`, `rtt_sum_ms` | controle | acumulado | RTT das requisições ok; limites dos buckets 0,5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 30000 ms e um aberto. |
| `last_ok_ns` | controle | instantâneo | `CLOCK_MONOTONIC` da última resposta ok. |
| `v` | controle | instantâneo | Entrada de controle aplicada. |
| `iae`, `ise` | simulação | acumulado | ∫\|e_n\| dt e ∫e_n² dt, com e_n = (setpoint − y) / \|setpoint\|. |
| `saturated_s` | simulação | acumulado | Tempo com v em `u_min` ou `u_max`. |
| `held_s` | simulação | acumulado | Tempo em que a última requisição tinha falhado (entrada mantida). |
| `setpoint`, `y`, `heartbeat_ns`, `sim_steps` | simulação | instantâneo / acumulado | |

Os campos podem estar uma atualização defasados entre si; um valor nunca é lido pela metade.

## plant-collector

```bash
plants/bin/plant_collector --dest AGENTE:9500 --period-ms 100 [--per-plant] [--tail 5] [--source gen1]
```

A cada T ms, alinhado ao UTC (janela k = [k·T, (k+1)·T)), mapeia arquivos novos, lê todos os structs em (k+1)·T e envia um datagrama. Plantas cujo PID não existe mais são descartadas (e o arquivo removido); heartbeat mais velho que `--stale-ms` (1000) marca a planta como parada. Quando uma planta sai, seus últimos valores ficam no agregado (`retired`), então o agregado nunca diminui. Precisa rodar no mesmo namespace de PID das plantas.

## Mensagem

Mapa MessagePack; todo contador é acumulado e o receptor calcula os deltas.

| Chave | Conteúdo |
|-------|----------|
| `v` | 1 |
| `source`, `kind` | Hostname (ou `--source`), `plants`. |
| `seq` | Número da mensagem desta fonte. |
| `boot_us` | Início do coletor; muda quando ele reinicia (e os contadores recomeçam). |
| `window_start_us`, `window_end_us` | k·T e (k+1)·T, UTC em µs. |
| `payload.n_plants`, `n_stale` | Plantas vivas e paradas. |
| `payload.rtt_bounds_ms` | Limites dos buckets do histograma. |
| `payload.agg` | Soma das plantas (inclusive as que saíram): os campos acumulados acima + `retired` (quantidade). |
| `payload.tail_error` | As N plantas com maior IAE na janela. |
| `payload.tail_stale` | As N plantas há mais tempo sem resposta ok (`since_ok_ms`). |
| `payload.worst` | Pior planta da janela em cada sinal, entre todas as plantas: `iae_rate` (IAE por segundo), `held_frac`, `saturated_frac`, `fail_rate`, `rtt_mean_ms`, `since_ok_ms`. Cada um é `{v, id}`, ou `nil` quando nenhuma planta tem valor (por exemplo `rtt_mean_ms` sem requisição ok). Em empate vale a primeira planta encontrada. |
| `payload.plants` | Todas as plantas, com `--per-plant`; omitido (`plants_truncated`) se o datagrama passar de 64 KB. |

Linhas por planta: `id` (`<source>/<client_id>`), `plant`, `pid`, `stale`, os campos acumulados, `setpoint`, `y`, `v`, `since_ok_ms`, `hb_age_ms` e `window`: os deltas desde a amostra anterior do coletor (`span_s`, `req_ok`, `req_fail`, `rtt_sum_ms`, `rtt_hist`, `iae`, `ise`, `saturated_s`, `held_s`), `nil` na primeira amostra de uma planta. São calculados com as amostras do próprio coletor, então continuam corretos quando datagramas se perdem e deixam o agente ler as plantas da cauda sem tê-las visto antes.

## Receptor

O receptor faz parte do agente RL, que fica em outro repositório. O que ele precisa fazer com estas mensagens:

- Agrupar as mensagens por (`kind`, `source`) e `window_end_us`; fechar a janela k quando todas as fontes ativas chegaram ou em (k+1)·T + uma folga.
- Calcular deltas contra a mensagem anterior da mesma fonte, qualquer que seja a janela: se datagramas se perderam, o delta cobre várias janelas (diferença de `seq` > 1) e continua correto.
- Tratar mudança de `boot_us`, `seq` menor ou contador que volta como reinício (sem delta nessa janela).
- Para juntar geradores, somar as taxas por segundo e os histogramas de RTT como contagens; tomar o máximo de cada sinal de `worst`.

Os relógios precisam estar sincronizados (chrony, ver [arquitetura](architecture.md#relógios)) para as janelas de máquinas diferentes coincidirem. T ainda não está definido; 100 ms é só o padrão.
