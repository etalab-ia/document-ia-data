UV := uv
UV_RUN := $(UV) run --frozen
DBT := $(UV_RUN) dbt

.PHONY: help install deps debug build run test lint lint-py test-py docs clean

help:
	@grep -E '^[a-z-]+:.*?##' $(MAKEFILE_LIST) | sed 's/:.*##/\t/'

install: ## Synchronise l'environnement uv et installe les packages dbt
	$(UV) sync --frozen
	$(UV) run --no-sync dbt deps

deps: ## Installe les packages dbt déclarés dans packages.yml
	$(DBT) deps

debug: ## Vérifie la configuration et la connexion
	$(DBT) debug

build: ## Exécute seeds, modèles, snapshots et tests
	$(DBT) build

run: ## Exécute les modèles
	$(DBT) run

test: ## Exécute les tests dbt
	$(DBT) test

lint: ## Lint les modèles SQL avec sqlfluff
	$(UV_RUN) sqlfluff lint models/

lint-py: ## Lint les scripts et tests Python avec ruff
	$(UV_RUN) ruff check scripts/ tests_py/

test-py: ## Exécute les tests unitaires Python avec pytest
	$(UV_RUN) pytest tests_py/

docs: ## Génère et sert la documentation
	$(DBT) docs generate
	$(DBT) docs serve

clean: ## Supprime les artefacts dbt
	$(DBT) clean
