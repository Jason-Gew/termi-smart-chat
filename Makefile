.PHONY: clean test

# Remove project __pycache__ directories and output/ when present.
# .venv and .git are not walked. A missing output/ is not an error.
clean:
	uv run python -c "exec('import pathlib, shutil\nroot = pathlib.Path(\'.\')\nskip = {\'.venv\', \'.git\'}\nstack = [root]\nwhile stack:\n    current = stack.pop()\n    for child in list(current.iterdir()):\n        if not child.is_dir() or child.name in skip:\n            continue\n        if child.name == \'__pycache__\':\n            shutil.rmtree(child, ignore_errors=True)\n        else:\n            stack.append(child)\nout = root / \'output\'\nif out.exists():\n    shutil.rmtree(out)\n')"

# Match the unit and AI test selection in CI.
test:
	uv run pytest tests/unit tests/ai -m "not network"
