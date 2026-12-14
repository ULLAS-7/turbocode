# turbocode - common tasks (Linux/macOS). Windows: use make.ps1. Needs Python >= 3.10 and FFmpeg.
VENV ?= .venv
PY   := $(VENV)/bin/python

.PHONY: install test selftest experiments report clean

$(VENV):
	python3 -m venv $(VENV)

install: $(VENV)      ## create .venv and install turbocode (editable) + pytest
	$(PY) -m pip install -q --upgrade pip
	$(PY) -m pip install -q -e ".[test]"
	@echo "activate with: source $(VENV)/bin/activate"

test: install         ## unit + end-to-end tests on generated clips (~30 s)
	$(PY) -m pytest -q tests

selftest: install     ## 2-minute generated movie -> chunks -> verify -> PASS
	PYTHON=$(PY) scripts/selftest.sh

experiments: install  ## every milestone run and experiment (needs ../media), resumable
	$(PY) scripts/experiments.py

report: install       ## charts + HTML/PDF report from ../results
	$(PY) scripts/make_report.py

clean:
	rm -rf $(VENV) *.egg-info .pytest_cache bench-out
