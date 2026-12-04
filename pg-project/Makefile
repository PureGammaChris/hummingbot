PYTHON ?= python3
IMAGE ?= pg-humming-amm:local

.PHONY: test replay rehearse-gateway check wheel image container-check hummingbot-check

test:
	$(PYTHON) -m unittest discover -s tests -v

replay:
	$(PYTHON) -m pgmm replay

rehearse-gateway:
	$(PYTHON) integration/rehearse_gateway.py

check: test replay rehearse-gateway

wheel:
	$(PYTHON) -m pip wheel --no-deps --wheel-dir dist .

image:
	docker build --file Dockerfile --tag $(IMAGE) ..

container-check: image
	docker run --rm --network none $(IMAGE)

hummingbot-check:
	docker run --rm --network none -v "$(abspath ..):/repo:ro" \
		-e PYTHONPATH=/home/hummingbot:/repo --entrypoint /bin/sh \
		hummingbot/hummingbot@sha256:3d1944b0e92c339099c4306ab405e63975248d7e63fb031ac2445e3b09cf2142 \
		/repo/pg-project/integration/check_adapters.sh
