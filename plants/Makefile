CC = gcc
CFLAGS = -Wall -Wextra -Icommon/include -O2
LDFLAGS = -lcurl -lm -pthread

COMMON_SRC = common/src/network.c common/src/solver.c common/src/plant_runtime.c common/src/plant_telemetry.c
COMMON_OBJ = $(COMMON_SRC:.c=.o)
COMMON_HDR = $(wildcard common/include/*.h)

PLANTS = car dc_motor tank

TARGETS = $(addprefix bin/, $(PLANTS)) bin/plant_collector

all: $(TARGETS)

bin/%: %/main.c $(COMMON_OBJ) $(COMMON_HDR)
	@mkdir -p bin
	$(CC) $(CFLAGS) $< $(COMMON_OBJ) -o $@ $(LDFLAGS)

bin/plant_collector: collector/plant_collector.c collector/msgpack_enc.h common/include/telemetry.h
	@mkdir -p bin
	$(CC) $(CFLAGS) $< -o $@

common/src/%.o: common/src/%.c $(COMMON_HDR)
	$(CC) $(CFLAGS) -c $< -o $@

clean:
	rm -f $(COMMON_OBJ)
	rm -rf bin
