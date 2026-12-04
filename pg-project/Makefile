PYTHON ?= python3
IMAGE ?= pg-humming-amm:local

.PHONY: test replay check wheel image container-check hummingbot-check

test:
	$(PYTHON) -m unittest discover -s tests -v

replay:
	$(PYTHON) -m pgmm replay

check: test replay

wheel:
	$(PYTHON) -m pip wheel --no-deps --wheel-dir dist .

image:
	docker build --file Dockerfile --tag $(IMAGE) ..

container-check: image
	docker run --rm --network none $(IMAGE)

hummingbot-check:
	docker run --rm --network none -v "$(abspath ..):/repo:ro" \
		-e PYTHONPATH=/home/hummingbot:/repo --entrypoint python \
		hummingbot/hummingbot@sha256:3d1944b0e92c339099c4306ab405e63975248d7e63fb031ac2445e3b09cf2142 \
		/repo/pg-project/integration/hummingbot_smoke.py
