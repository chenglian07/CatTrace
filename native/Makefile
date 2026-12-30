CC ?= gcc
CFLAGS ?= -O2 -Wall -Wextra -std=c11 -pthread
TARGET = catstream

all: $(TARGET)

$(TARGET): catstream.c
	$(CC) $(CFLAGS) -o $@ $<

clean:
	rm -f $(TARGET)

.PHONY: all clean
