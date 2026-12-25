# Changelog

## 1.2.0b8

- Heater Low now turns on the fireplace's Eco mode (`eco_mode=1`), which is what the Napoleon app
  calls half power. It used to send `heater=1`, which is Fan only: the blower with no heat.
  Recorded on the Living Room fireplace: Fan only is `heater=1`, High (the app's "On")
  `heater=2`, Low (Eco) `eco_mode=1`, Boost `boost_mode=1`, and the fireplace turns the other
  modes off itself.
- The heater's mode is read from all four properties, so Fan only, Low, High and Boost made in the
  Napoleon app show correctly. Off turns off whichever mode is on. Eco and Boost are heater modes,
  not extra switches: turning one on replaces the others.
- The page tracks a change you just made on the heater's mode, not on the Off / Low / High
  buttons: Fan only or Boost set in the Napoleon app while your Low is in flight shows at once,
  and Off lights only when the heat is off (Fan only and Boost light no button).
- Pins pynapoleon 0.0.6: 0.0.7 changes how the thermostat setpoint is read and written.

## 1.2.0b7

- Changes made outside the app (the Napoleon app, the remote) show on the next poll. The heater
  setpoint was never read (pynapoleon 0.0.5 lost `set_temperature`), so it always showed "–" and
  setpoint changes made elsewhere never appeared; this needs pynapoleon 0.0.6.
- A change you just made only hides a poll that still shows the value from before it. If the
  fireplace reports a different value (changed elsewhere meanwhile), that shows at once instead of
  being hidden for up to 12 s. This applies to the page and the server.
- Overlapping requests and polls are ordered: an older reply or poll never replaces a newer one
  (on the card or the rest of the page), and a failed action rolls back only itself. While your
  change is pending, a read still showing the value before it (or an earlier change's) is hidden;
  any other value is a change made elsewhere and shows at once, even while your change is in flight.
- At a setpoint past what BDH can write (24 °C set on the fireplace; BDH writes 18-23), the page
  keeps showing 24 and + does nothing, instead of sending 23.
- Known limit: a change made elsewhere *back* to the value from before your change, or to the value
  of an earlier change you made (for example the heater turned Off in the Napoleon app right after
  you set Low here), looks the same as a poll that hasn't caught up yet. It can stay hidden while
  your change's request is outstanding (up to 45 s) plus 12 s after it completes.
- The page times its 12 s window with `performance.now()`, so a clock change on the display
  doesn't cut it short or stretch it.

## 1.2.0b6

- The background worker survives any error in a poll (for example the hub restarting while the
  app reads its Napoleon account). Before, one such error stopped the fireplace status, and the
  homepage's "left on" check, from updating until the app was restarted.
- After a failed poll the worker retries after 15 s, doubling to at most 2 minutes, then goes back
  to its normal schedule once a poll succeeds, so the status catches up soon after the hub returns.
- The worker's own error logs (poll, prune and schedule failures) name the error type only, never
  its text. Cloud sign-in and poll messages are logged as before.