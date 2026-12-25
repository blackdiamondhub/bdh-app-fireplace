# Changelog

## 1.3.0b1

- New heater controls, matching the Napoleon app: **Off · Manual · Thermostat**. Manual has four
  levels, Fan only, Low, High and Boost (a 2x2 grid on small phones), each with one line of help.
  Thermostat sets a room target from 18 to 27 °C with − and +; the target is sent 0.7 s after the
  last tap, and "Lowest"/"Highest" show at the ends. The old Boost switch and Eco note are gone.
- The thermostat is now part of the heater's mode. A thermostat turned on in the Napoleon app
  shows as Thermostat and its target (it used to show the heater as off, bdh-app-fireplace#10).
  The thermostat's raw value is the target minus 17 (1..10 = 18..27 °C, 0 = off; recorded live),
  which needs pynapoleon 0.0.7. The old 18-23 °C range is gone.
- Every heat change writes one property (Fan only `heater=1`, Low `eco_mode=1`, High `heater=2`,
  Boost `boost_mode=1`, Thermostat `set_temperature`); the fireplace turns the other modes off
  itself. Off sets the active one back to 0. If the fireplace reports two at once for a moment, the
  thermostat shows first, then Boost, Low, High and Fan only.
- With the flame off, the heat panel says "Heat needs the flame on" and has a Turn flame on button.
- Temperatures follow the hub's units (°C or °F) on the page and in the voice assistant.
- Voice assistant: the heater takes off, fan only, low, high or boost, or a thermostat temperature.
  The separate eco and boost switches are gone.
- The pending and ordering rules from 1.2.0b7 apply to the heater's mode as a whole.
- The fireplace switches its heater properties one at a time, so a read part-way through (say
  thermostat to Low reading as Off for a moment) is the fireplace switching, not a change made
  elsewhere, and keeps showing the new mode. Limit: an Off made elsewhere during that moment looks
  the same, so it shows from the first read after the write landed, not before. The other side of
  that: the read right after a change can catch the fireplace still cancelling the old mode and
  show Off for a moment, until the next poll.
- Heat (and every other) writes to one fireplace reach the cloud in the order they were made: a
  write waits for the one before it. Off sent while a Low is still on its way can no longer land
  first and be undone by the late Low.
- Heater Off turns off what the fireplace reports running, plus a mode still on its way: Off with
  the thermostat on and a Low just sent turns the thermostat off too.
- Flame off drops a − / + target (or a slider or colour) still waiting for its pause, so it can't
  turn the fireplace back on after the Off.
- Voice assistant: a heater setting together with a temperature (say off and 22 °C) is refused,
  and nothing is changed.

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
