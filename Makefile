.PHONY: setup test lint format check poll status compact backup ingest ingest-plan clean features backtest deep-export deep-export-warmup deep-score score forecast-lgbm forecast-export forecast-combine flipper busy works

setup:
	uv sync

test:
	uv run pytest

lint:
	uv run ruff check .
	uv run ruff format --check .

format:
	uv run ruff format .
	uv run ruff check --fix .

check: lint test

# Disruption logger (one poll; schedule it, see deploy/)
poll:
	uv run idf-disruptions poll

status:
	uv run idf-disruptions status

compact:
	uv run idf-disruptions compact

backup:
	./scripts/backup_live.sh

# Phase 1: download IDFM validations, stop reference and docs to data/raw (+ manifest)
ingest-plan:
	uv run idf-ingest plan

ingest:
	uv run idf-ingest run

# Phase 2: harmonized tables + data-quality report from data/raw
clean:
	uv run idf-clean all

# Phase 4: model features (calendar, weather, ticket ramp, station type)
features:
	uv run idf-features build

# Phase 5: rolling-origin backtest (baselines + LightGBM) -> data/processed/backtest/
backtest:
	uv run idf-backtest run

# v0: typical-week Crowding score -> data/processed/typical_week.parquet + app/public/data/*.json
score:
	uv run idf-score build

# Announced planned works per Place x day from the latest logged disruption snapshot
# (data/live/disruptions, synced from the logger host), see docs/data-quality.md "Planned works"
works:
	uv run idf-works build $(if $(DAY),--day $(DAY),)

# Flipper Zero: one file with every Place's date forecasts (after `make score`), see flipper/README.md
flipper:
	uv run idf-score flipper $(if $(DAYS),--days $(DAYS),)

# Option C: inputs for deep models trained on a GPU elsewhere (notebooks/03_deep_colab.ipynb),
# then scoring of their forecasts against lgbm
deep-export:
	uv run idf-deep export

# Also the warm-up origins (forecast log for the ensemble's calibrated intervals)
deep-export-warmup:
	uv run idf-deep export --warmup

deep-score:
	uv run idf-deep score

# P(busy day) thresholds x recalibrations on the production-like log (lag 120, production
# weather; needs that variant's backtest and TFT outputs) -> backtest/variants/lag120_prod/busy/
busy:
	uv run idf-busy run

# Step 4c: production forecast, once per IDFM release (docs/adr/0002). After `make ingest clean features`:
forecast-lgbm:
	uv run idf-forecast lgbm

# TFT inputs for the GPU notebook (3 seeds), then: make forecast-combine DEEP=<outputs folder>
forecast-export:
	uv run idf-deep export --production

forecast-combine:
	uv run idf-forecast combine $(if $(DEEP),--deep $(DEEP),)
