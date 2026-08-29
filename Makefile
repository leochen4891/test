.PHONY: install serve test demo

install:
	python3 -m pip install -r requirements.txt

serve:
	python3 serve.py

test:
	python3 -m pytest tests/ -q

demo:
	python3 client_example.py
