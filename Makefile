PY ?= python
.PHONY: all data recon charts test clean

all: data recon charts test

data:            ## synthetic loan book that both extracts are derived from
	$(PY) -m p1_rwa_engine.generate_data
	$(PY) -c "from p1_rwa_engine.run import connect, load_reference, load_data; c = connect(); load_reference(c); load_data(c)"

recon:
	$(PY) -m p2_reconciliation.build_extracts
	$(PY) -m p2_reconciliation.run
	$(PY) -m p2_reconciliation.evaluate

charts:
	$(PY) -m common.charts

test:
	$(PY) -m pytest -q

clean:
	rm -rf data/loans out/*.duckdb
