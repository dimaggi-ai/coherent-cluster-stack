PY ?= python3
export PYTHONDONTWRITEBYTECODE=1

.PHONY: test scorecard scorecard-reference

test:
	$(PY) -m unittest discover -s tests -v

# Score a planner: make scorecard PLANNER=my_pkg.planner:plan  (or PLANS=dir/ of plan/v1 JSON files)
scorecard:
	$(PY) -m scorecard.run $(if $(PLANNER),--planner $(PLANNER)) $(if $(PLANS),--plans $(PLANS))

# Self-test: the reference fixture must pass and the baseline must not.
scorecard-reference:
	PYTHONPATH=tests:. $(PY) -m scorecard.run --planner reference_fixture_planner:plan
