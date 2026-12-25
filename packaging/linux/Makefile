# FrameVCam Linux source build & installation Makefile
# Usage:
#   make -f packaging/linux/Makefile build
#   make -f packaging/linux/Makefile test
#   sudo make -f packaging/linux/Makefile install PREFIX=/usr/local

PREFIX ?= /usr/local
DESTDIR ?=
PYTHON ?= python3
VENV ?= desktop/.venv
CARGO ?= cargo

.PHONY: help build test install uninstall clean

help:
	@echo "FrameVCam Linux source targets:"
	@echo "  build      Create venv, build Rust vcam_core & libvcam_obs.so, install desktop package"
	@echo "  test       Run Rust (Gate L1) and Desktop (Gate L2) unit tests"
	@echo "  install    Install launcher, OBS plugin, desktop entry, icons & license to PREFIX=$(PREFIX)"
	@echo "  uninstall  Remove installed files from PREFIX=$(PREFIX)"
	@echo "  clean      Remove local venv and wheel artifacts"

build:
	$(CARGO) build --release -p vcam-obs-plugin
	@test -d "$(VENV)" || $(PYTHON) -m venv "$(VENV)"
	"$(VENV)/bin/pip" install --upgrade pip
	"$(VENV)/bin/pip" install -r desktop/requirements-linux.txt "maturin>=1.7,<2.0"
	"$(VENV)/bin/pip" install --no-deps -e desktop
	rm -rf target/wheels
	"$(VENV)/bin/maturin" build --release --interpreter "$$(pwd)/$(VENV)/bin/python" -m crates/vcam-core-py/Cargo.toml --out target/wheels
	"$(VENV)/bin/pip" install --force-reinstall --no-deps target/wheels/vcam_core-*.whl
	mkdir -p desktop/src/vcam_desktop/vendor/obs_plugin
	cp target/release/libvcam_obs.so desktop/src/vcam_desktop/vendor/obs_plugin/libvcam_obs.so

test:
	$(CARGO) test -p vcam-proto -p vcam-media-native -p vcam-obs-plugin
	cd desktop && QT_QPA_PLATFORM=offscreen "../$(VENV)/bin/pytest" -v

install:
	install -dm755 "$(DESTDIR)$(PREFIX)/lib/framevcam" "$(DESTDIR)$(PREFIX)/bin"
	cp -a "$(VENV)" "$(DESTDIR)$(PREFIX)/lib/framevcam/venv"
	cp -a desktop/src "$(DESTDIR)$(PREFIX)/lib/framevcam/src"
	install -Dm755 target/release/libvcam_obs.so "$(DESTDIR)$(PREFIX)/lib/framevcam/plugins/libvcam_obs.so"
	printf '#!/bin/sh\nexport PYTHONPATH="%s/lib/framevcam/src$${PYTHONPATH:+:$$PYTHONPATH}"\nexec "%s/lib/framevcam/venv/bin/python" -m vcam_desktop "$$@"\n' "$(PREFIX)" "$(PREFIX)" > "$(DESTDIR)$(PREFIX)/bin/framevcam"
	chmod 0755 "$(DESTDIR)$(PREFIX)/bin/framevcam"
	ln -sf framevcam "$(DESTDIR)$(PREFIX)/bin/vcam-desktop"
	install -Dm644 packaging/linux/io.github.bumieqwq.FrameVCam.desktop "$(DESTDIR)$(PREFIX)/share/applications/io.github.bumieqwq.FrameVCam.desktop"
	install -Dm644 packaging/linux/io.github.bumieqwq.FrameVCam.metainfo.xml "$(DESTDIR)$(PREFIX)/share/metainfo/io.github.bumieqwq.FrameVCam.metainfo.xml"
	install -Dm644 packaging/linux/icons/io.github.bumieqwq.FrameVCam.svg "$(DESTDIR)$(PREFIX)/share/icons/hicolor/scalable/apps/io.github.bumieqwq.FrameVCam.svg"
	install -Dm644 packaging/linux/icons/io.github.bumieqwq.FrameVCam.png "$(DESTDIR)$(PREFIX)/share/icons/hicolor/256x256/apps/io.github.bumieqwq.FrameVCam.png"
	install -Dm644 LICENSE "$(DESTDIR)$(PREFIX)/share/licenses/framevcam/LICENSE"
	install -Dm644 THIRD_PARTY_NOTICES.md "$(DESTDIR)$(PREFIX)/share/licenses/framevcam/THIRD_PARTY_NOTICES.md"

uninstall:
	rm -rf "$(DESTDIR)$(PREFIX)/lib/framevcam" \
	  "$(DESTDIR)$(PREFIX)/bin/framevcam" \
	  "$(DESTDIR)$(PREFIX)/bin/vcam-desktop" \
	  "$(DESTDIR)$(PREFIX)/share/applications/io.github.bumieqwq.FrameVCam.desktop" \
	  "$(DESTDIR)$(PREFIX)/share/metainfo/io.github.bumieqwq.FrameVCam.metainfo.xml" \
	  "$(DESTDIR)$(PREFIX)/share/icons/hicolor/scalable/apps/io.github.bumieqwq.FrameVCam.svg" \
	  "$(DESTDIR)$(PREFIX)/share/icons/hicolor/256x256/apps/io.github.bumieqwq.FrameVCam.png" \
	  "$(DESTDIR)$(PREFIX)/share/licenses/framevcam"

clean:
	rm -rf "$(VENV)" target/wheels
