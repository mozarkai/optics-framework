# Accessibility checks for TV apps

`Check Accessibility` reads the current TV screen without pressing remote keys and writes
`accessibility.json` and a self-contained `accessibility.html` in the run output folder. It returns
the check result and never moves focus, so it cannot change app state.

```csv
module_name,module_step,param_1,param_2,param_3
Check TV Home,Check Accessibility,label=Home screen,fail_on=serious,baseline=accessibility_baseline.json
```

`fail_on` is optional and defaults to `none`. Use `minor`, `moderate`, `serious` or `critical` to fail the step on a new `violation` at or above that severity; `needs_review` always needs a person. A baseline file accepts known issue fingerprints, so they stay in the report without failing:

```json
{"known": ["0123456789abcdef"]}
```

Each result has a status (`violation`, `needs_review`, `passed` or `not_applicable`), a severity, a WCAG criterion where one applies, a rule id and a message. Reports never claim that a screen is accessible or compliant; automated checks find only part of the problems.

## Supported TV platforms and checks
| Check | Android TV (UiAutomator2, native) | Samsung Tizen TV and LG webOS TV (web DOM) | WCAG |
| --- | --- | --- | --- |
| Remote focus reaches interactive items | `focusable` attribute | `tabindex >= 0` or natively focusable control | 2.1.1 |
| Interactive item has an accessible name | `content-desc`, text or hint | `aria-label`, `aria-labelledby`, label, text, `alt` or placeholder | 4.1.2 |
| Image has a text alternative | Not checked; interactive images use the name check | `alt`, `aria-label`, `aria-labelledby`, title or `aria-hidden` | 1.1.1 |
| Focused item is visible on screen | Focused node has on-screen bounds | Focused node has on-screen bounds | 2.4.7 |
| Focus target is at least 24 x 24 pixels | Interactive node bounds | Interactive node bounds | 2.5.8 |
| Focus order and visible focus indicator | `needs_review` by a person | `needs_review` by a person | 2.4.3 |

The web checks cover Tizen and webOS because both drivers expose the app's DOM through `page_source`. Other TV platforms follow by filling the same result shape. Still needing a person on every platform: whether a name is meaningful, D-pad focus order, the visible focus indicator, text size and reading distance, colour contrast, and custom JavaScript focus handlers that skip an item.

## Known focus problem sample

The native TV page in `tests/units/common/test_tv_accessibility.py` has a Search button with `clickable="true"` and `focusable="false"`. Running `Check Accessibility` on it reports `tv-focus-reachable` as a violation for `id=com.example.tv:id/search` in the JSON report; the same page also covers an unnamed icon button and a too-small target.
