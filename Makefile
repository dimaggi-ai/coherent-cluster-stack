PYTHON ?= python3

.PHONY: test demo lint scorecard clean

test:
	PYTHONPATH=src:. $(PYTHON) -m unittest discover -s tests -v

demo:
	PYTHONPATH=src $(PYTHON) -m coherent_cluster_stack.cli demo

lint:
	PYTHONPATH=src $(PYTHON) -m coherent_cluster_stack.cli validate-schemas

scorecard:
	PYTHONPATH=src:. $(PYTHON) -m scorecard.run --planner coherent_cluster_stack.planner:plan

clean:
	rm -rf __pycache__ src/**/__pycache__ tests/__pycache__ .pytest_cache out/
