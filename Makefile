PYTHON ?= python3

.PHONY: test demo lint guardrails data-posture pages-dashboard scorecard m2-demo m3-demo m4-demo m5-demo m7-demo m8-demo m9-demo m11-demo clean

test:
	PYTHONPATH=src:. $(PYTHON) -m unittest discover -s tests -v

demo:
	PYTHONPATH=src $(PYTHON) -m coherent_cluster_stack.cli demo

m2-demo:
	PYTHONPATH=src:. $(PYTHON) -m coherent_cluster_stack.m2_harness --mode offline

m3-demo:
	PYTHONPATH=src:. $(PYTHON) -m coherent_cluster_stack.m3_serving_dispatch --mode offline

m4-demo:
	PYTHONPATH=src:. $(PYTHON) -m coherent_cluster_stack.m4_lease_power_toolguard

m5-demo:
	PYTHONPATH=src:. $(PYTHON) -m coherent_cluster_stack.m5_improvement_loop

m7-demo:
	PYTHONPATH=src:. $(PYTHON) -m coherent_cluster_stack.m7_infra_stage_adapters

m8-demo:
	PYTHONPATH=src:. $(PYTHON) -m coherent_cluster_stack.m8_network_stage_adapters

m9-demo:
	PYTHONPATH=src:. $(PYTHON) -m coherent_cluster_stack.m9_scheduling_stage_adapters

m11-demo:
	PYTHONPATH=src:. $(PYTHON) -m coherent_cluster_stack.m11_runtime_chaos_guardrails

lint:
	PYTHONPATH=src $(PYTHON) -m coherent_cluster_stack.cli validate-schemas

guardrails:
	$(PYTHON) -B -W error tools/ci_guardrails.py --root . --source-dirs src,tools

data-posture:
	PYTHONPATH=src:. $(PYTHON) -B -W error -m coherent_cluster_stack.cli data-posture

pages-dashboard:
	PYTHONPATH=src:. $(PYTHON) -B -W error tools/build_pages_dashboard.py

scorecard:
	PYTHONPATH=src:. $(PYTHON) -m scorecard.run --planner coherent_cluster_stack.planner:plan

clean:
	rm -rf __pycache__ src/**/__pycache__ tests/__pycache__ .pytest_cache out/
