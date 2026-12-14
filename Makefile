# Optional .env for local/dev workflows.
# In CI/rpmbuild we rely on environment variables instead.
ifneq (,$(wildcard .env))
include .env
# export keys from .env into the Make environment
export $(shell sed -n 's/^\([^#=]*\)=.*/\1/p' .env)
endif

# Automatic Houston Plugin Makefile
# Copyright (C) 2022 Josh Boudreau <jboudreau@45drives.com>
# 
# Automatic Houston Plugin Makefile is free software: you can redistribute it and/or modify it under the terms
# of the GNU General Public License as published by the Free Software Foundation, either version 3
# of the License, or (at your option) any later version.
# 
# Automatic Houston Plugin Makefile is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY;
# without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
# 
# You should have received a copy of the GNU General Public License along with Automatic Houston Plugin Makefile.
# If not, see <https://www.gnu.org/licenses/>. 

# PLUGIN_SRCS is space-delimited list of subdirectories containg a plugin project.
PLUGIN_SRCS=scheduler

# For installing to a remote machine for testing with `make install-remote`
REMOTE_TEST_HOST=192.168.123.5
REMOTE_TEST_USER=root

# Keep per-user remote installs usable without permission to chown to root.
REMOTE_RSYNC_FLAGS=$(if $(filter root,$(REMOTE_TEST_USER)),--chown=root:root) --chmod=go-w

# Vite reads the package release from the build environment.
ifdef OS_PACKAGE_RELEASE
export OS_PACKAGE_RELEASE
endif

# Restarts cockpit after install
RESTART_COCKPIT?=0

# When set to 1, JS is not minified
DEBUG?=0

# Run yarn upgrade or npm update for each project before build
AUTO_UPGRADE_DEPS?=0

# USAGE
# installation:
# $ make
# # make install
# testing:
# $ make
# $ make install-local
# or
# $ make install-remote
################################
# Do not edit anything below

define greentext
	'\033[1;32m$(1)\033[0m'
endef
define cyantext
	'\033[1;96m$(1)\033[0m'
endef

ifeq ($(DEBUG),1)
BUILD_FLAGS=-- --minify false
endif

ifndef PLUGIN_SRCS
# PLUGIN_SRCS:=$(filter-out %-old houston-common, $(patsubst %/package.json,%,$(wildcard */package.json)))
$(error PLUGIN_SRCS not set - please edit Makefile)
endif

OUTPUTS:=$(addsuffix /dist/index.html, $(PLUGIN_SRCS))

NPM_PREFIX:=$(shell command -v yarn > /dev/null 2>&1 && echo 'yarn --cwd' || echo 'npm --prefix')
NPM_UPDATE:=$(shell command -v yarn > /dev/null 2>&1 && echo 'yarn upgrade --cwd' || echo 'npm update --prefix')

default: $(OUTPUTS)

all: default

.PHONY: default all install clean help install-local install-remote install \
        houston-common bootstrap-yarn \
        postinstall-install postinstall-install-local postinstall-install-remote \
# 		remote-postinstall clean-remote

bootstrap-yarn: .yarnrc.yml

.yarnrc.yml:
	./bootstrap.sh

houston-common/Makefile:
	git submodule update --init

houston-common: houston-common/Makefile bootstrap-yarn
	$(MAKE) -C houston-common

houston-common-%:
	$(MAKE) -C houston-common $*

# build outputs
.SECONDEXPANSION:
$(OUTPUTS): %/dist/index.html: bootstrap-yarn houston-common $$(shell find '$$*' -type d \( -name node_modules -o -path '$$*/dist' -o -path '*node_modules*'  \) -prune -o -type f -not \( -name .gitignore \) -print)
	@echo -e $(call cyantext,Building $*)
	yarn --cwd $* install
ifeq ($(AUTO_UPGRADE_DEPS),1)
	yarn upgrade --cwd $*
endif
	yarn --cwd $* run build $(BUILD_FLAGS)
	@echo -e $(call greentext,Done building $*)
	@echo

# system install, requires `systemctl restart cockpit.socket`
# runs plugin-install-* for each plugin
.SECONDEXPANSION:
install: $$(OUTPUTS) $$(addprefix plugin-$$@-, $$(PLUGIN_SRCS)) system-files-$$@

install-local install-remote: $$(OUTPUTS) $$(addprefix plugin-$$@-, $$(PLUGIN_SRCS)) system-files-$$@ postinstall-$$@
ifeq ($(RESTART_COCKPIT), 1)
ifndef DESTDIR
	$(SSH) systemctl stop cockpit.socket
	$(SSH) systemctl start cockpit.socket
endif
endif

install-remote : SSH=ssh $(REMOTE_TEST_USER)@$(REMOTE_TEST_HOST)

# Post-install: reload systemd units and restart the scheduler monitor
# Empty for plain 'install' target (used by package builds)
postinstall-install:

postinstall-install-local:
	systemctl daemon-reload
	systemctl enable houston-scheduler-monitor
	systemctl restart houston-scheduler-monitor

postinstall-install-remote:
	-ssh $(REMOTE_TEST_USER)@$(REMOTE_TEST_HOST) 'systemctl daemon-reload && systemctl enable houston-scheduler-monitor && systemctl restart houston-scheduler-monitor'

plugin-install-% plugin-install-local-% plugin-install-remote-%:
	@echo -e $(call cyantext,Installing $*)
	@echo Creating install directory
	$(SSH) mkdir -p $(DESTDIR)$(INSTALL_PREFIX)/$*$(INSTALL_SUFFIX)
	@echo
	@echo Copying files
	@if test -z "$(SSH)"; then \
		cp -af $*/dist/* $(DESTDIR)$(INSTALL_PREFIX)/$*$(INSTALL_SUFFIX); else \
		rsync -avh $(REMOTE_RSYNC_FLAGS) --delete $*/dist/ $(REMOTE_TEST_USER)@$(REMOTE_TEST_HOST):$(DESTDIR)$(INSTALL_PREFIX)/$*$(INSTALL_SUFFIX)/; \
	fi
	@echo -e $(call greentext,Done installing $*)
	@echo

plugin-install-% : INSTALL_PREFIX?=/usr/share/cockpit

plugin-install-local-% : INSTALL_PREFIX=$(HOME)/.local/share/cockpit
plugin-install-local-% : INSTALL_SUFFIX=-test

plugin-install-remote-% : INSTALL_PREFIX=$(REMOTE_TEST_HOME)/.local/share/cockpit
plugin-install-remote-% : INSTALL_SUFFIX=-test
plugin-install-remote-% : SSH=ssh $(REMOTE_TEST_USER)@$(REMOTE_TEST_HOST)
plugin-install-remote-% : REMOTE_TEST_HOME=$(shell ssh $(REMOTE_TEST_USER)@$(REMOTE_TEST_HOST) 'echo $$HOME')

system-files-install:
	test -d system_files && find system_files -type f \
		! -path '*/__pycache__/*' \
		! -path '*/.pytest_cache/*' \
		-printf '%P\n' | while IFS= read -r rel; do \
		mode=0644; \
		if [ -x "system_files/$$rel" ]; then mode=0755; fi; \
		install -D -m "$$mode" "system_files/$$rel" "$(DESTDIR)/$$rel" || exit 1; \
	done

system-files-install-local:
	@./scripts/install-local.sh "$(RESTART_COCKPIT)"

system-files-install-remote:
# No --delete here: the destination is /, so pruning would target the whole filesystem.
	-rsync -avh --chown=root:root --chmod=go-w --exclude '__pycache__/' --exclude '.pytest_cache/' system_files/* $(REMOTE_TEST_USER)@$(REMOTE_TEST_HOST):$(DESTDIR)/
	# Root imports these scripts; caches left by a non-root run would let that user plant bytecode.
	ssh $(REMOTE_TEST_USER)@$(REMOTE_TEST_HOST) 'find $(DESTDIR)/opt/45drives/houston/scheduler -type d \( -name __pycache__ -o -name .pytest_cache \) \( ! -user root -o -perm /022 \) -prune -exec rm -rf -- {} +'
	-ssh $(REMOTE_TEST_USER)@$(REMOTE_TEST_HOST) 'mkdir -p $(DESTDIR)/opt/45drives/houston/scheduler/tests'
	-rsync -avh $(REMOTE_RSYNC_FLAGS) --delete --exclude '__pycache__/' --exclude '.pytest_cache/' tests/ $(REMOTE_TEST_USER)@$(REMOTE_TEST_HOST):$(DESTDIR)/opt/45drives/houston/scheduler/tests/
	rsync -avh $(REMOTE_RSYNC_FLAGS) --delete --include='*.py' --exclude='*' scheduler/src/scripts/ $(REMOTE_TEST_USER)@$(REMOTE_TEST_HOST):$(DESTDIR)/opt/45drives/houston/scheduler/tests/frontend-scripts/
	-ssh $(REMOTE_TEST_USER)@$(REMOTE_TEST_HOST) 'chmod +x $(DESTDIR)/opt/45drives/houston/scheduler/tests/*.sh || true'

package-generic: default
	PKG_NAME="$$(jq -r '[ .name, .version ] | join("_")' ./manifest.json)"'_generic' && \
	rm -f "$${PKG_NAME}.{zip,tar.gz}" && \
	ln -snf . "$${PKG_NAME}" && \
	readarray -t FILES < <(find -H "$${PKG_NAME}" -type d \( -name 'src' -o -name 'node_modules' \) -prune -o -type f \( -path '*/dist/*' -o -path '*/system_files/*' -o -name package.json -o -iname 'makefile' -o -iname 'licen[sc]e' -o -iname 'readme.md' -o -name 'manifest.json' \) -print) && \
	zip -q "$${PKG_NAME}.zip" "$${FILES[@]}" && \
	tar -czf "$${PKG_NAME}.tar.gz" "$${FILES[@]}" && \
	rm "$${PKG_NAME}"

clean: FORCE
	rm $(dir $(OUTPUTS)) -rf

clean-all: clean FORCE
	rm .yarnrc.yml .yarn/ -rf
	find . -name node_modules -type d -exec rm -rf {} \; -prune

help:
	@echo 'make usage'
	@echo
	@echo 'building:'
	@echo '    make'
	@echo
	@echo 'installation:'
	@echo '    make install [RESTART_COCKPIT=1]' 
	@echo
	@echo 'testing:'
	@echo '    make install-local [RESTART_COCKPIT=1]'
	@echo 'or'
	@echo '    make install-remote [RESTART_COCKPIT=1]'
	@echo
	@echo 'build cleanup:'
	@echo '    make clean'

# test-%:
# 	yarn --cwd $* run test

# test: houston-common-test

FORCE:
