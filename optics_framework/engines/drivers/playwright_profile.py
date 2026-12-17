"""The message for a config that still sets the removed Playwright ``capabilities.profile``; importable without Playwright."""

PROFILE_MOVED = "playwright capabilities.profile was removed: the chrome driver now drives your own signed-in browser"
PROFILE_MIGRATION_HINT = """In config.yaml set enabled: false on the playwright entry and on each playwright_* element source, then add:
  driver_sources:
    - chrome:
        enabled: true
        capabilities:
          browser: chrome   # the old capabilities.channel: chrome, chrome-beta or msedge
  elements_sources:
    - chrome_screen:
        enabled: true
Run `optics chrome setup` once. The old profile value does not carry over: set capabilities.profile to a selector \
from `optics chrome status`, or leave it out to use the default browser.
The chrome driver runs Wait For Response only with capabilities.capture_responses: true and does not run Wait For Download yet."""
