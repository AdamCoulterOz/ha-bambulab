## What this changes

The HACS validation job now skips its `brands`, `description`, `issues` and `topics` checks when it runs anywhere other than `greghesp/ha-bambulab`.

Those four checks are about the published repository, not the integration's code. On a contributor's fork they fail for reasons unrelated to the change, most often because a fork has no GitHub topics (or has issues turned off). That turns "Validate" red on every branch a contributor pushes to their fork, even when the change is fine. Every check of the integration itself (manifest, hacs.json, information, license, archived, categories) still runs on forks.

On this repository nothing changes: the `ignore` input is empty here, which is the action's default.

## Tested on

- **Printer(s):** n/a (CI only)
- **Firmware:** n/a
- **AMS / accessories (if relevant):** n/a
- **Connection:** n/a

## Evidence

On a fork with no topics, upstream's current workflow fails with:

```
<Validation topics> failed: The repository has no valid topics
<Integration .../ha-bambulab-fork> 1/10 checks failed
```

With this change the same fork passes Validate. Our fork's main has run with it since 10 December.

## Checklist

- [ ] Tests added or updated for this change (or explained below why not): CI configuration only, no code
- [ ] `python -m pytest tests` passes locally: not affected
- [ ] `python scripts/lint_changed_lines.py` is clean: no Python changed
- [ ] New user-facing strings are added to `translations/en.json`: none
- [x] Docs updated, or no doc change needed

## Notes for the reviewer

- Claude (an AI coding agent) wrote this change. I've reviewed it and I stand behind it.
