LABEL  := local.invoices-sync
PLIST  := $(HOME)/Library/LaunchAgents/$(LABEL).plist
PYTHON := /usr/bin/python3

.PHONY: test check sync install uninstall run-now log

test:
	$(PYTHON) -m unittest -v test_invoices

check:
	$(PYTHON) invoices.py check

sync:
	$(PYTHON) invoices.py sync

# daily 08:00 via launchd (runs at next wake if the Mac was asleep)
install:
	sed -e 's|__REPO__|$(CURDIR)|' -e 's|__HOME__|$(HOME)|' launchd/$(LABEL).plist > $(PLIST)
	-launchctl bootout gui/$$(id -u) $(PLIST) 2>/dev/null
	launchctl bootstrap gui/$$(id -u) $(PLIST)

uninstall:
	-launchctl bootout gui/$$(id -u) $(PLIST)
	rm -f $(PLIST)

run-now:
	launchctl kickstart -p gui/$$(id -u)/$(LABEL)

log:
	tail -n 40 $(HOME)/Library/Logs/invoices-sync.log
