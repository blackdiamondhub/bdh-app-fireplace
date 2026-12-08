# Changelog

## 1.2.0b6

- The background worker survives any error in a poll (for example the hub restarting while the
  app reads its Napoleon account). Before, one such error stopped the fireplace status, and the
  homepage's "left on" check, from updating until the app was restarted.
- After a failed poll the worker retries after 15 s, doubling to at most 2 minutes, then goes back
  to its normal schedule once a poll succeeds, so the status catches up soon after the hub returns.
- The worker's own error logs (poll, prune and schedule failures) name the error type only, never
  its text. Cloud sign-in and poll messages are logged as before.