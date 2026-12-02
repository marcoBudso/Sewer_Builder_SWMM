# Changelog

## Unreleased - fixes on top of 1.0.4 Flow Direction

Wrong results
- Node flooding is read from the Total Flood Volume column of the SWMM report.
  It was read from Maximum Ponded Depth, so flooded nodes showed 0.
- The optimizers no longer read outfall volumes as flooding when SWMM reports
  "No nodes were flooded".
- After a run, the runoff and flow-routing continuity errors are checked. Above
  5 % the plugin shows a warning that the results are not reliable instead of
  "SWMM simulation completed". The optimizer treats such runs as unusable.
- Conduits created from the profile take the diameter and material of the
  segment from its downstream row, as the profile editor verifies it (a
  segment verified as DN250 was exported as DN160).
- The profile editor writes the real slope back to a row when a fixed invert
  makes it differ from the typed slope, so checks and export agree.

Crashes
- Adding any weir no longer fails with "could not convert string to float",
  which also broke Apply revision, Run SWMM and Restore revision.

INP export and optimizer
- Storm durations that are not a whole number of rain steps (e.g. 62/5 min,
  90/20 min, 45/60 min) no longer stop SWMM with ERROR 159, and the total rain
  depth still matches the IDF curve. Whole-step storms are written exactly as
  before.
- IDs containing spaces, tabs or ";", empty IDs, and node or link IDs that
  differ only by case are reported before export with a clear message.
- A conduit end without a valid node ID is connected only to a manhole within
  1 m of it. Conduits from a manhole outside the catchment, and conduits with
  the same node at both ends, are skipped with a warning (B2 -> B2 bug).
- Minimum conduit length of 5 m: "Create manholes from alignment" merges a
  last stretch shorter than 5 m into the previous one (a 500.1 m alignment at
  50 m spacing created a 0.1 m conduit and a -445 % routing continuity error),
  the manhole spacing cannot be set below 5 m, manual profile nodes and branch
  connections that would create a shorter conduit are refused, and the export
  log lists any conduit shorter than 5 m.
- The optimization dialog now uses the whole-network search of `optimizer.py`
  (until now never called). Default "Automatic": the whole-network search runs
  first; if it cannot meet the thresholds within the simulation budget, the
  classic 1.2.4 algorithm also runs and the better plan is kept (feasible
  first, then hydraulic score, then smaller total diameter). Either algorithm
  can also be chosen on its own; the simulation budget is configurable.
- The classic optimizer never returns a configuration worse than one it has
  already simulated, and only marks improving trials as accepted.
- Added automated tests (`tests/`, real PyQGIS + SWMM 5.2) and a GitHub
  Actions workflow.

## 1.0.0 - First public international release

- International English interface.
- Restored manual GIS node insertion in the Profile Editor.
- Updated visible terminology from Branch/Trunk to Pipe.
- Updated profile/export field names to English.
- Updated GeoPackage output names to `manhole_calculated` and `pipe_calculated`.
- Improved map tool cleanup when closing the Profile Editor.
- Added GitHub-ready repository structure and documentation.
