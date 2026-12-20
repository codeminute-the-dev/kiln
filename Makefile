# Install Kiln for one user (default) or system wide:
#   make install
#   sudo make install PREFIX=/usr/local

PREFIX ?= $(HOME)/.local
DESTDIR ?=
APP_ID = dev.codeminute.Kiln

BINDIR = $(DESTDIR)$(PREFIX)/bin
DATADIR = $(DESTDIR)$(PREFIX)/share
LIBDIR = $(DATADIR)/kiln

.PHONY: install uninstall test

install:
	install -d $(LIBDIR)/kiln $(BINDIR) $(DATADIR)/applications $(DATADIR)/metainfo \
		$(DATADIR)/mime/packages \
		$(DATADIR)/icons/hicolor/scalable/apps $(DATADIR)/icons/hicolor/symbolic/apps
	install -m 644 kiln/*.py $(LIBDIR)/kiln/
	printf '#!/bin/sh\nexec env PYTHONPATH="%s$${PYTHONPATH:+:$$PYTHONPATH}" python3 -m kiln "$$@"\n' \
		"$(PREFIX)/share/kiln" > $(BINDIR)/kiln
	chmod 755 $(BINDIR)/kiln
	install -m 644 data/$(APP_ID).desktop $(DATADIR)/applications/
	install -m 644 data/$(APP_ID).metainfo.xml $(DATADIR)/metainfo/
	install -m 644 data/$(APP_ID).mime.xml $(DATADIR)/mime/packages/$(APP_ID).xml
	install -m 644 data/icons/hicolor/scalable/apps/$(APP_ID).svg \
		$(DATADIR)/icons/hicolor/scalable/apps/
	install -m 644 data/icons/hicolor/symbolic/apps/$(APP_ID)-symbolic.svg \
		$(DATADIR)/icons/hicolor/symbolic/apps/
	@# caches are the packager's job when staging into DESTDIR
	@if [ -z "$(DESTDIR)" ]; then \
		gtk-update-icon-cache -q -t $(DATADIR)/icons/hicolor 2>/dev/null; \
		update-desktop-database -q $(DATADIR)/applications 2>/dev/null; \
		update-mime-database $(DATADIR)/mime 2>/dev/null; \
	fi; true

uninstall:
	rm -rf $(LIBDIR)
	rm -f $(BINDIR)/kiln $(DATADIR)/applications/$(APP_ID).desktop \
		$(DATADIR)/metainfo/$(APP_ID).metainfo.xml \
		$(DATADIR)/mime/packages/$(APP_ID).xml \
		$(DATADIR)/icons/hicolor/scalable/apps/$(APP_ID).svg \
		$(DATADIR)/icons/hicolor/symbolic/apps/$(APP_ID)-symbolic.svg

test:
	python3 -m unittest discover -s tests
