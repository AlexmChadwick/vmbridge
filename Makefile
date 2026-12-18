.PHONY: test test-quick

test:
	@bash scripts/run-tests.sh

test-quick:
	@COVERAGE=0 bash scripts/run-tests.sh
