PG ?= 16
SUPPORTED_PG := $(patsubst pg%/sources.toml,%,$(wildcard pg*/sources.toml))
ifeq ($(filter $(PG),$(SUPPORTED_PG)),)
$(error Unsupported PostgreSQL version "$(PG)"; available: $(SUPPORTED_PG))
endif

.NOTPARALLEL:
.DEFAULT_GOAL := check
.PHONY: check clean

check:
	$(MAKE) -C pg$(PG) check

clean:
	@python3 shared/runtime.py clean-all $(if $(filter 1,$(V)),--verbose)

.DEFAULT:
	$(MAKE) -C pg$(PG) $@
