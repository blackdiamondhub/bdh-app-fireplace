# Changelog

## 1.2.0b6

- The background worker survives any error in a poll (for example the hub restarting while the
  app reads its Napoleon account). Before, one such error stopped the fireplace status, and the
  homepage's "left on" check, from updating until the app was restarted.
- Worker errors are logged by type only, never their text.