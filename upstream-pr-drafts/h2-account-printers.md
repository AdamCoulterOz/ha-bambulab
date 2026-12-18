## What this changes

When a printer is set up with a Bambu account sign-in, the integration now offers the account's other printers under Discovered, set up with the same sign-in once you press Add.

- One check runs per Bambu account (not per printer entry). It reads the account's printer list when Home Assistant starts and then once a day.
- A printer on the account with no entry shows up as a Discovered card through a new `integration_discovery` config flow step. Nothing is added until someone presses Add. Then it is set up in cloud mode, and its LAN address is read over the cloud when the printer answers, so camera and file features have it.
- Adding printers automatically is a setting, off unless turned on: a printer's Configure menu has a "Printers on your Bambu account" page with the switch "Add new printers automatically". Turning it on for one printer turns it on for every printer on that Bambu account, and printers added this way keep it on.
- A printer the user has ignored isn't added again.
- A configured printer that has left the account gets a repair issue (`printer_not_on_account`) instead of being removed, because removing an entry deletes its history. Removing the entry clears the issue.
- The check for an account is run by one of its entries (keyed by the account username). If that entry unloads, another entry on the same account takes over.

## Tested on

- **Printer(s):** none for this exact change. Unit tests only.
- **Firmware:** n/a
- **AMS / accessories (if relevant):** n/a
- **Connection:** Bambu Cloud

We run the same feature in our own fork, with an X2D and an A1 on one account.

## Evidence

`tests/test_account_discovery.py` covers:
- A new account printer starts a discovery flow, passing only the account's own options.
- Ignored or unavailable printers do nothing.
- The discovery flow asks first (no connection or entry before Add), then creates a cloud-mode entry.
- With the opt-in on (on any printer of the same account, not another account), the flow adds the printer without asking.
- The options page saves the opt-in on every printer of the account.
- The flow stops for a printer that's already configured, or when the sign-in is missing.
- When the entry running the check unloads, another entry on the same account takes over.
- Removing an entry deletes its "printer left the account" repair issue.

## Checklist

- [x] Tests added or updated for this change (or explained below why not)
- [x] `python -m pytest tests` passes locally
- [x] `python scripts/lint_changed_lines.py` is clean
- [x] New user-facing strings are added to `translations/en.json`
- [x] Docs updated, or no doc change needed

## Notes for the reviewer

- Updated after review: printers are no longer added silently (they wait on a Discovered card), and the account is checked once a day instead of every 30 minutes. Adding without asking is now an opt-in setting, off by default.
- The switch lives on each printer because the integration has no entry for the Bambu account. In a future update we'd like to add an account entry with account-wide settings like this one.
- English only. Other languages are left to your auto-translation.
- Claude (an AI coding agent) wrote most of this change. I've reviewed it and I stand behind it.
