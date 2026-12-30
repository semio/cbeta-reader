# CBETA Reader — build targets
#
# Usage:
#   make static              # sync static files (JS, CSS, fonts) to dist/
#   make build               # full rebuild of dist/ (all collections)
#   make build COLLECTIONS="T X"  # rebuild with specific collections
#   make list                # list available collections
#   make clean               # remove dist/
#   make clean-read          # remove only dist/read/ (keep static/index/404)
#   make epub                # build EPUB ebooks (all collections)
#   make epub COLLECTIONS="T X TX"  # EPUBs for specific collections

COLLECTIONS ?=
OUTPUT ?= dist
EPUB_OUTPUT ?= build/epub
PYTHON ?= uv run python

.PHONY: static build list epub clean clean-read

static:
	@echo "Syncing static files to $(OUTPUT)/static/..."
	@mkdir -p $(OUTPUT)/static
	@rsync -a --delete static/ $(OUTPUT)/static/
	@echo "Done."

build:
	$(PYTHON) generate.py -o $(OUTPUT) $(COLLECTIONS)

list:
	$(PYTHON) generate.py --list

epub:
	$(PYTHON) -m cbeta_reader.ebook --collections $(COLLECTIONS) -o $(EPUB_OUTPUT)

clean:
	rm -rf $(OUTPUT)
	@echo "Removed $(OUTPUT)/"

clean-read:
	rm -rf $(OUTPUT)/read
	@echo "Removed $(OUTPUT)/read/"
