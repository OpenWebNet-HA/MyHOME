# Nonlinear cover backend — mathematical foundation

This increment implements the **pure mathematical model** from sections 1.2 and
1.4 of the [shared calibration contract](https://github.com/Interstellar0verdrive/MyHOME-stability/blob/51ffaf73a3da3ac09246ee199751e613217e0a78/docs/calibration-contract-proposal.md).
It is the first backend step after the user validated the optional linear
adaptation in panel 0.29.0. The contract remains the reference; this is not a new
calibration proposal.

## What is active

Connected in `v2.1.0` (`panel 0.43.0`) to profile storage v8, export format v5,
guided geometry & saved-time tape calibration ([Guided Geometry](cover-guided-geometry.md)),
timed-cover runtime tracking ([Nonlinear Runtime](cover-nonlinear-runtime.md)),
and the [WebSocket API](panel-websocket-api.md). Existing timing-only profiles
stay linear until geometry is measured or configured. The mathematical engine
(`custom_components/myhome/cover_motion.py`) remains pure and independent of HA,
clocks, storage and the bus.

## Physical coordinates and partial movements

`MotionPosition(height, slats)` keeps two fractions in [0, 1]:

| State | Height of bottom edge | Fraction of separated slats |
| --- | --- | --- |
| Fully closed | 0 | 0 |
| Partly separated slats | 0 | Between 0 and 1 |
| Lift-off | 0 | 1 |
| Curtain raised | Between 0 and 1 | 1 |
| Fully open | 1 | 1 |

The percentage alone cannot distinguish a fully closed curtain from a curtain
whose slats have partly separated. Retaining both fractions makes Stop, resume
and reversal within this phase well-defined. `at_height(0)` is an explicit
fully-closed target, including slats. Intermediate states keep floating-point
precision; rounding to an HA percentage belongs at the presentation boundary.

For each direction, let `T` be its complete motor run, `S` the common slat time,
`k` its roll ratio, `h` the fraction of physical height, and `u` the fraction of
winding time measured from the bottom:

```text
h(u) = u * (2 + (k - 1) * u) / (k + 1)
u(h) = h * (k + 1) / (sqrt(1 + (k*k - 1) * h) + 1)
c(h, slats) = S * slats + (T - S) * u(h)
```

The rationalized inverse avoids cancellation near `k = 1` and near the bottom.
Opening adds motor seconds to coordinate `c`; closing subtracts them, using
the closing curve. Saturation occurs at the physical end stops. Duration is
the difference between the two coordinates on the requested direction's curve,
not a fraction of total time based only on the height difference.

`slat_time_s = 0`, `opening_roll = closing_roll = 1` is exactly the linear case.
Constructor defaults represent this degenerate model; they are not provenance
and must never be saved as measurements of an existing profile.

## Scaling and personal values

`CoverMotionModel.scaled(reference_travel_cm=..., travel_cm=..., overrides=...)`
returns a new validated model. A missing dimension disables all scaling. When
both are provided, it follows the contract:

```text
ratio = travel_cm / reference_travel_cm
k_effective = sqrt(1 + (k_reference*k_reference - 1) * ratio)
curtain_scale = ratio * (closing_roll_reference + 1) / (closing_roll_effective + 1)
slat = slat_reference * ratio
opening = slat + (opening_reference - slat_reference) * curtain_scale
closing = slat + (closing_reference - slat_reference) * curtain_scale
```

The curtain-scale expression is equivalent to `(k_effective - 1) /
(k_reference - 1)` and is also defined at exactly `k_reference = 1`, where it
returns `ratio`. Each roll transforms independently; both curtain durations use
the closing roll's geometry. Start delay and stop latency remain unchanged.

Personal overrides replace the requested keys **after** scaling, without being
scaled themselves. The complete effective model is then validated. An invalid
inherited duration may therefore be replaced by a valid personal value, but a
slat phase longer than an effective full run is always refused. Scaling does
not mutate either the original model or the override mapping.

Full runs must be in [1, 600] seconds; slat time must be nonnegative and strictly
shorter than both runs. Dimensions use the existing [0.1, 10000] cm range. Rolls
must be in [1, 10000]; the broad upper bound is a numerical guard for effective
scaled geometry, **not** an acceptable fitting range or a claim about hardware.
Delays must be in [0, 600] seconds. All inputs reject booleans, numeric strings,
NaN and infinity. Impossible states, unknown override keys and targets opposite
to the selected direction fail explicitly. Excess elapsed time saturates at an
end stop, while negative elapsed time is rejected.

## Runtime boundary and deferred extensions

The [runtime adapter](cover-nonlinear-runtime.md) retains fractional slat state,
freezes the model during each run, handles pre-move `STOP` (`stop_before_move`)
on single-telegram gateways, and restores state across restarts (`#1116`).
`advance` and `duration` use motor seconds; command anchoring and actual Stop
write times belong to the adapter.

Guided lift-off measurement, physical travel readings, bounded `1–5` roll fitting
(`cover_calibration_fit.py`), before-save model verification (`cover_calibration_check.py`,
`0.1` cm quantization), and atomic new or source-shared profile saves are
implemented in [Guided Geometry](cover-guided-geometry.md) (wire schemas in
[WebSocket API](panel-websocket-api.md)). Profile-level `start_delay_s` /
`stop_latency_s` configuration and per-cover geometry overrides
(`geometry_overrides: false`) remain deferred.

## Verification

Tests cover the exact linear limit, independently computed roll-curve examples,
full and partial runs in both directions, Stop/resume and reversal within slats,
inverse round trips, numerical stability near roll 1, physical saturation,
contract scaling and inverse scaling, per-key overrides, immutability and invalid
inputs. These unit checks verify mathematical consistency; physical positioning on
an installation is verified with tape readings and the guided check run
([Guided Geometry](cover-guided-geometry.md#check-of-the-measured-model)).
