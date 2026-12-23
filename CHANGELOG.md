# Changelog

## 1.1.0 - 2026-12-18 - Coordinated sizing, reports, existing networks

Summary of the release: coordinated sizing of weirs, storages, pumps and
conduits on whole-network SWMM runs; weir sizing; pump stations with start
levels; storage verification with two-segment LSPP and emptying time; PDF
reports (EN/IT) with charts; conduit velocity checks; parallel SWMM
runs; result layers grouped by simulation; DXF profile sheet; new branches on
an imported existing network; optional surface ponding; preliminary network
check; detection and damping of flow sloshing above pipe bottlenecks.
Details below.

- Preliminary network check (network_checks.py). Before every run the model
  data are checked and the problems that do not stop SWMM but make the
  results wrong are listed in a window: outfall or manhole at elevation 0
  while the network lies elsewhere (missing value), ground or invert missing
  in the layer, invert above the ground, adverse slopes, conduits without a
  diameter (DN 300 was used silently), conduit inverts below the manhole
  invert, conduits shorter than 5 m, isolated nodes, dead ends (no link
  leaving a node), parts of the network that reach no outfall, no outfall at
  all. A row zooms the map on the element. "Run anyway" goes on, "Stop and
  fix" stops before anything is written. Errors always open the window,
  warnings only while "Show warnings before every run" is ticked (default).
  The check can also be run alone from tab 4, "⋯ Scenario" > "Check
  network…". The list is written to the log as well.

- Sloshing in plain sewer networks (large pipes draining into much smaller
  ones, e.g. 2.0 m sewers into a 0.5 m pipe): the flows swung by ±1000 L/s
  while the continuity error stayed at -0.04 % and SWMM's instability index
  at 12 %, so nothing flagged it.
  - new `stability_checks.py`: swing ratio of every conduit flow from the
    .out (sum of the swings / peak; smooth ≈ 0, that model > 30), conduits
    below pumps excluded;
  - every SWMM run (simulation, optimizer, sizing tools, workers) is
    repeated with a 5 s step and full inertial damping when a conduit
    swings above 8 (as already done for an instability index ≥ 15 %);
  - warning when the INP is written: conduits much smaller than one
    flowing into them (less than half its full-flow capacity);
  - warnings after a simulation and after the optimizer: oscillating
    conduits (ratio ≥ 3), instability index ≥ 10 %, the bottleneck below
    them and the damping advice; coordinated sizing reports oscillating
    flows too (Italian report text).

- Surface ponding above manholes (tab 3, "Surface ponding above
  manholes", off by default so existing models do not change): with it on
  the INP gets ALLOW_PONDING = YES and every junction a ponded area, so the
  water leaving a manhole stays above it and flows back into the network
  instead of being lost as flooding. Area of each manhole (ponding.py): node
  field a_ponded [m2] if filled in; otherwise from the DEM of tab 1, the
  part of its subcatchment whose ground is at most the allowed surface depth
  (default 0.20 m) above the rim; otherwise the road area of its
  subcatchment; otherwise a share of it (default 10 %); never below a
  minimum (default 10 m2). Storage units and outfalls never pond (SWMM).
  The node results layer gets a_pond_m2, pond_src, pond_h_m (maximum depth
  above the rim) and pond_m3. Sizing still aims at no flooding.

- Pump wet wells: before every SWMM run the routing step is shortened
  (60/30/20/15/10/5/2/1 s) when a pump station could move the level of its
  wet well by more than its smallest level gap (start - stop of a pump, or
  between the start or stop levels of two pumps) in one step:
  area x gap / station flow. With a 30 s step a small well jumped past the
  start level of the next pump, so pumps started in pairs for nothing and
  the flow downstream swung (e.g. 20-200 L/s instead of 0/90 L/s). The
  volumes do not change (same inflow through the wet well, storage and
  outfall); the log names the wells and the step used.
- Existing network (tab 2, "Verify existing shapefiles"): new section
  D) "Add new branches to the existing network". A new pipe is drawn with
  the Sewer Builder tools and snaps to a verified conduit (split at a new
  node, invert interpolated on the existing pipe) or to a verified node
  (its invert is kept); 1) manholes at the chosen spacing with ground
  level from the DTM of section C, 2) profile editor computed upstream from
  the connection invert, 3) conduits created and written into
  existing_nodes_verified / existing_conduits_verified (field branch,
  edit_source = new_branch), which stay the SWMM input. Repeating steps 2-3
  replaces the branch; the connection node keeps the existing invert and a
  branch entering above it keeps its own outlet offset. The profile
  branches of section C are rebuilt to include the new branches.
- Splitting a verified conduit now also updates its from_node/to_node.
- Manual additions: a node or outfall drawn on the map takes its ground
  level from the DTM (invert 2.00 m below it, editable) instead of 0.
- DXF longitudinal profile redone as a finished sheet (profile_dxf.py):
  profile at the chosen scales (default L 1:1000, H 1:100) with ground
  line and hatching, invert, pipe crown, manholes, invert drops, node
  labels and elevation ruler; data table under it (manholes, partial and
  progressive distances, ground and invert elevations, invert depth, slope,
  pipe), with both inverts at a drop manhole; sheet frame (standard height,
  length in A4 folds, fold marks) and a title block made as a block with
  attributes (editable in CAD). Drawing units are real metres along the
  profile (x = chainage, datum line at y = datum, elevations exaggerated
  H/V), texts in plotted mm, as in AutoSEZ; named layers SB-* and text
  styles SB-QUOTE / SB-LEGENDA / SB-TITOLO. New "DXF profile sheet"
  button in the profile editor sets scales, datum and title block fields
  (remembered); "Save profile" writes the DXF with the last settings.
  Plain DXF R12, no new dependency.
- Coordinated sizing: the flow an overflow weir passes on no longer counts
  for a pump station or pumped storage that it reaches through a detention
  storage (the storage outlet limits it): it inflated the pumps and gave a
  false "Qlim below the weir flow" warning.
- Pump start/stop levels:
  - the start/stop differential is never below a minimum (0.30 m, or the
    user's own start - stop when larger): in a large wet well V = 900·Q/Z
    alone gave 1-2 cm and the pumps cycled on every step;
  - the stop level is never below the depth where the pump curve starts to
    deliver flow (PUMP2/PUMP4 dead band);
  - new optimizer phase 4: every larger differential that still fits below
    the lowest sewer entering the wet well is simulated; the station keeps
    the one with the fewest start-ups per hour within the hydraulic limits,
    then the lowest peak level. The levels tried are listed in the pump and
    coordinated reports;
  - warning when the wet well has no room for the minimum differential
    between the stop level and the incoming sewers (levels not optimized).
- Italian report texts for the dead-band, residual-instability, level-room
  and manhole-depth warnings.
- Reports: stored volume over time with every rectangular storm (critical
  duration in red), in the coordinated and in the storage report; filling
  of the wet well (or of a storage emptied by pumps) against the pumped
  flow, both in %, in the coordinated and in the pump optimization report.
  The coordinated report shows the plan area of the wet well.
- Coordinated sizing no longer turns sewers into storage (which made the
  model slosh: inflows to wet wells and storages oscillating for hours):
  - a conduit is never enlarged beyond the depth of the manholes at its ends
    (offsets included), in the optimizer and in the coordinated sizing; a
    conduit stopped by this is reported;
  - in the coordinated sizing a pump station is no longer held back by
    circular conduits below it that are too small: they are sized after the
    pumps, for the pumped flow. Before, the station stayed at its entered
    flow and the conduit step enlarged the sewers upstream (up to 2 m) to
    store what it could not pump;
  - a storage is kept below the filling limit of the sewers entering it
    (offset + filling limit x height), like the crest of the weirs upstream
    (option in the coordinated sizing window, on by default). Before, a large
    sewer backed up above its filling limit held the volume and the storage
    was reduced to a manhole. Pumped storages whose pumps start higher keep
    their levels;
  - the sewers draining to a pump station are sized together with the
    station in its own step, every pass from the entered diameters (pump
    first, then a larger wet well when the pumps are at their largest
    flow and the wet well still backs the sewers up), no longer enlarged
    afterwards to hold the volume. Pumps leaving the same wet well are
    sized as one station;
  - fixed: the wet-well enlargement of a pump station was lost in the
    coordinated sizing (the storage curve of the wet well was written over
    it), and two pumps of one wet well scaled it twice;
  - warnings: pump curves (PUMP2/PUMP4) with no flow up to a depth above the
    start level (the wet well never empties and the sewers entering it stay
    submerged), and conduits still oscillating in the final Chicago run
    (SWMM flow instability index of at least 15 %).

- Faster sizing, QGIS no longer frozen while SWMM runs: during the optimizer,
  weir sizing, storage verification and coordinated sizing every simulation
  runs in separate SWMM worker processes (swmm_worker.py, started with the
  Python of QGIS). The rectangular storms of a storage and the final
  verification runs are simulated in parallel, one per processor (at most 8),
  longest first. QGIS keeps redrawing and Cancel stops the running
  simulations at once. The results are the same files as before. When no
  Python interpreter with swmm-toolkit can be started the simulations run
  inside QGIS as before. Environment variables: SWMM_SEWER_BUILDER_WORKERS
  (number of workers, 0 = old in-process run) and SWMM_SEWER_BUILDER_PYTHON
  (interpreter to use).
- Peak forward flows are read from the SWMM output in one block (numpy)
  instead of one value per file seek, about 6 times faster, with the same
  values (checked against the swmm-toolkit API).

- Two-segment IDF (LSPP) curve: tab 3 can take separate a, n for storms
  shorter than 1 h (a, n above apply from 1 h on). Every design storm uses it:
  rectangular storms take the depth of their own segment, the Chicago
  hyetograph is built from the whole curve (its central part follows the
  short-duration segment). A warning shows when the two segments are more
  than 5 % apart at 1 h. Scenarios, archived settings and reports keep both
  segments; older scenarios open with one segment.
- Storage emptying time: the storage verification and the coordinated sizing
  check that every storage is empty (back within 5 % of the stored volume)
  within a maximum time from the end of the rain, 48 h by default (0 = no
  check). The runs go on after the rain for that time plus a margin (60 h for
  48 h); the coordinated sizing extends only its final rectangular runs. The
  slowest duration, a volume left below the outlets that never drains, and
  warnings are shown in the verification window, the coordinated summary,
  the CSV and the PDF reports (English and Italian).
- Conduit velocity check: minimum self-cleaning velocity (default 0.5 m/s)
  and maximum velocity (default 4 m/s), on the maximum velocity SWMM computes
  in every conduit. The limits are shared by the profile editor (which used a
  fixed 0.5-5 m/s range), every SWMM run, the conduit/pump optimizer and the
  coordinated sizing, and are remembered between sessions (0 = not checked).
  Conduits outside the limits are listed as warnings in the log, at the end
  of a simulation, in the optimizer and coordinated summary windows and in
  the PDF reports (new "Conduit velocities" section with chart and table, EN
  and IT); the results layer gets a v_check field (ok / low / high) and
  coordinated_diameters.csv the maximum velocity of each conduit. The check
  only warns: the diameter sizing (filling, flooding) is unchanged, since the
  velocity depends mostly on the slope.
- Results in QGIS: every layer loaded for a simulation (maximum conduit and
  node results, additional link flows, temporal map layers, subcatchments and
  added elements of the run) goes into a layer-tree group named like the
  simulation, so the whole run can be shown or hidden at once. Loading the
  same simulation again reuses its group and replaces its layers; two runs
  with the same name get the date and time in the group name.
- Storage sizing (single tool and coordinated): a storage that needs no
  volume (the outlet orifice alone keeps Qlim) is no longer shrunk to a
  near-zero area (e.g. 0.002 m²) but kept as a manhole of 1 m²
  (`MIN_STORAGE_AREA_M2`), with the warning "no storage volume is needed"
  (translated in the Italian report). No area below 1 m² is ever written.
- Unstable SWMM runs: besides a routing continuity error above 5 %, a run is
  now repeated when a conduit has a flow instability index of 15 % or more
  (a flat pipe backed up into a small storage sloshes while the global
  balance is fine). Such a run is repeated with a 5 s step and
  `INERTIAL_DAMPING FULL`: a shorter step alone makes the oscillation worse.
- Coordinated sizing: new role "Storage emptied by pumps" for a storage with
  pumps leaving it. The storage is sized like a detention storage with the
  rectangular storms; its pumps are its outlet and their curves are scaled
  together so that all of them running deliver the Qlim entered in the row
  (0 = pumps kept as entered). Number of pumps and start/stop levels stay as
  entered. The final check reports the largest pumped flow against Qlim, the
  start-ups per hour with the rectangular storms, pumps that never start, and
  a Qlim below the flow passed on by an overflow weir upstream. The scaled
  curves are written back to the pumps. The role chosen for each storage is
  now remembered by the coordinated sizing window.
- Pump sizing (optimizer and coordinated sizing): a pipe into the wet well
  above the filling limit makes the pump grow, like flooding upstream does,
  and the pipes upstream wait while the pump can still grow; a pump is no
  longer reduced while a pipe into its wet well becomes overloaded. Before,
  the coordinated sizing could shrink the pump pass after pass while the
  conduit sizing turned the pipe into the wet well into storage.
- An unstable SWMM run (flow routing continuity error above 5 %, e.g. a large
  surcharged pipe into a small pump wet well) is repeated with a 5 s routing
  step instead of 30 s; the INP is rewritten with that step, so it matches
  its results. Stable runs keep 30 s and their speed. Applies to every run of
  the plugin, including the coordinated sizing and the optimizers.
- Storage verification: a storage node that a pump draws from (the pump's wet
  well) is verified but no longer resized as a detention storage by the
  automatic sizing; it is sized with the pump station. The report marks it as
  a pump wet well, and the Qlim line of an outlet orifice is drawn only for
  the storage it belongs to.
- The coordinated sizing PDF report has a section for every structure with
  its charts: weir hydrograph with Qatt and its SWMM iterations; storage volume
  iterations, maximum volume and outflow against the storm duration, water
  depth and inflow/outflow in time with the critical storm; orifice flow with
  Qlim; pump station level in the wet well with the start/stop levels, inflow
  and pumped flow (each pump), and the changes accepted by the search;
  conduit filling per pipe against the limit and the diameter search of every
  pass. The series of the final runs are kept in coordinated_sizing.json;
  reports of earlier coordinated sizings read them from the archived runs.
- The pump station report ("Size pumps from results…") has the level in the
  wet well and the pumped flow, sized station against the starting model.
- Coordinated report: the pump size in "Final sizes" was cut at the decimal
  comma in Italian (3 × 83 instead of 3 × 83,3 L/s).

- The coordinated sizing now sizes the conduit diameters too ("Conduit
  diameters of the whole network" row, ticked by default): at the end of every
  pass the circular conduits are chosen from the catalogue with the Chicago
  storm, by the same search as "Size conduits from results…", on the network
  with every structure at its current size, so network, weirs, storages and
  pumps converge together in one run. The diameters entered are the smallest
  allowed (a later pass may shrink a conduit an earlier pass enlarged); the pipe
  that carries Qatt on from a weir is first made able to carry it within the
  filling limit. Filling limit, allowable flooding and catalogue are in the
  coordinated window. The sized diameters are written into the conduit layer
  (every diameter field it has, m or mm; conduit shape overrides and manual
  conduits in Manual SWMM additions), with the entered ones kept in
  coordinated_diameters.csv; untick the option to leave the layer as it is.
  Summary window, coordinated_sizing.json and PDF report list the diameters.
  The single-element tools are unchanged.
- Weir sizing: a weir already at its shortest length (0.20 m) whose head stays
  below the design head is accepted, instead of being reported as not
  converged (the conduit downstream takes so much that the level never
  reaches the design head).

- PDF report of every sizing, in English or Italian: "Export report (PDF)…" in
  the summary window of each sizing (overflow weir, storage verification,
  conduit/pump sizing, coordinated sizing) and in Results next to "Open sizing
  report". The report has a summary, the method, the model and design storm,
  the input data, the results, the iterations and the charts (weir hydrograph,
  maximum volume and outflow against the storm duration, optimizer search),
  plus the warnings of the sizing. It is built from the archived results, so it
  can be exported again later. Written with Qt only (no extra packages).
- Conduit and pump sizing ("Size conduits from results…", "Size pump
  capacity…") now saves optimization.json and opens a summary window (network
  before/after, conduits changed, pump stations) instead of a message box; its
  runs in Results open it with "Open sizing report".
- Tab 4 reorganized in three steps: ① Network, ② Check the network (one
  simulation), ③ Size the structures. The "More actions" menu is gone:
  "Size all structures together…" is the main sizing button, with one row per
  single-element tool below it (conduits, overflow weirs, pump stations,
  storages) and a tag with the storm each one uses (flagged when it is not the
  Chicago storm, rectangular durations for storages). "Size pump capacity…"
  sizes only the pump stations, leaving conduit diameters unchanged. "Duplicate
  scenario" and "Export INP only" are in the "⋯ Scenario" menu, "Load maximum
  results into QGIS" is a visible check box, and the three "Open … results"
  entries are replaced by "Open sizing report" in Results, enabled when the
  selected run comes from a sizing.
- Coordinated sizing of all structures (More actions → "Size all structures
  together (coordinated)…"). Overflow weirs (from Qatt), flow-limited orifices,
  storages with their outlet orifice and pump stations are sized together on
  whole-network SWMM runs, from upstream to downstream, each with its own storm
  family: Chicago for weirs, orifices and pumps, rectangular storms of several
  durations for storages. The pass is repeated from the sizes found until no
  structure changes (or the pass limit). Two consistency rules: a storage is
  sized below the crest of the overflow weirs upstream of it (optional), and a
  pump station below a weir pumps at least the flow the weir passes on at its
  design head. A final check runs every storm with the final sizes and lists
  what does not hold. The result is one new revision (weirs, orifices, storage
  curves, duty pumps with staggered levels), a summary window per pass, a CSV,
  and the Chicago and critical rectangular runs in Simulations. The
  single-element tools stay available to size one structure at a time.
- Optimizer: options to leave conduits unchanged, to size only some pumps and
  to give a minimum pumped flow.
- Weir sizing: when the activation is held down by backwater from downstream
  (a storage filling above the crest, a pump station too small) the crest is
  no longer raised without end; the design crest is kept with a warning.

- Overflow weir sizing from the activation flow (More actions → "Size overflow
  weir from activation flow…"). The designer gives the activation flow Qatt,
  the design inflow (or lets SWMM read it), the weir type and the allowed head.
  The crest is set at the uniform-flow depth of the downstream conduit carrying
  Qatt; the crest length comes from Q = Cd·L·√(2g)·h^1.5 (frontal) or De Marchi
  at constant energy (lateral). The weir is written as a new revision, verified
  with SWMM and corrected until the simulated activation flow equals Qatt and
  the maximum head equals the design head (±5 %). It warns when the downstream
  conduit runs full, when the crest is below the highest level of a storage
  downstream, and when the side weir channel is too narrow. Results are kept
  in WeirSizings and shown in a summary window with the hydrograph.

- The main outfall is found automatically even when outfalls are drawn: the
  node that no conduit, weir, orifice or pump leaves becomes the main outfall,
  so a network with drawn outfalls no longer ends in a dead-end node.
- Storage verification separates the outflows: discharge through the outlet
  towards downstream (the only one compared with QMAX_LPS), backflow upstream
  through the inlet sewers, and water spilled by weirs upstream of the storage
  past it. Each has its own column in the table, the CSV and the summary.
- Water spilled upstream of the storage can be counted as volume not held
  (new option, on by default): it is added to flooding in the required volume
  and in the automatic sizing.
- When weirs spill while the storage is not full, the overflow does not depend
  on the storage volume: the sizing stops, keeps the original volume and warns
  to enlarge the sewers into the storage or raise the weir crest.

- The SWMM optimizer can also change pump capacity. When a node at or
  upstream of a pump wet well floods, the flows of the pump curve are
  multiplied by the next factor of a catalogue (default 1.25 to 10), before
  the conduits upstream of the pump are enlarged. A pump is only strengthened
  while the network downstream of it stays within the flooding and filling
  limits and no QMAX_LPS outlet limit is exceeded; otherwise it is capped at
  the previous capacity. In the reduction phase each pump is brought back to
  the smallest factor that still meets the thresholds. The new curves are
  written to the optimized INP and listed in the log; ideal pumps (*) are not
  changed. The option can be switched off in the optimization dialog.
- Pump stations and start-ups per hour. With a start-up limit (default
  10/h), a strengthened pump becomes a station of identical duty pumps with
  staggered start/stop levels: the start/stop differential comes from
  V = 900·Q/Z and the area of the wet well, and the fewest pumps whose levels
  fit between the lowest stop level and the inlet sewer are used. After the
  diameters and capacities are set, the start-ups simulated by SWMM (highest
  count in any hour, from the output series and the Pumping Summary) are
  checked; if a station exceeds the limit the differential is raised, then
  the flow is split over one more pump, then the wet well is enlarged, keeping
  only changes that do not worsen the hydraulics. The log lists duty pumps,
  flow per pump, levels, start-ups per hour, wet-well area and useful volume,
  plus an optional standby pump that is not counted in the capacity.
- The optimized model is archived with the simulations ("Optimized · <original
  name>"), so "Compare simulations" in the temporal map can overlay it on the
  original run. Pumps show a new "Pumped volume [m³]" series (cumulative)
  next to the discharge, and their peak discharge and total pumped volume.
- Storage verification: storm durations are typed and shown in hours (input,
  chart, summary, table, CSV, log and archive names; e.g. 0.5, 1, 2, 6, 24,
  from 5 minutes to 48 hours). The default list is 0.5, 1, 2, 3, 6, 12, 24 h.
  The panel now explains the storm type: a rectangular storm of constant
  intensity i = h/D, with h = a·D^n from the IDF/LSPP curve.
- Storage verification: the summary compares the storage volume in the model
  with the required volume (largest stored plus flooded volume over all
  durations). A new "Size storage to required volume" button scales the
  depth–area curve of the storage in Manual SWMM additions (same maximum
  depth) to the required volume plus 10 % and saves a new revision; the
  verification itself never changes the model. The "Run storage verification"
  button moved to tab 4 - Run & Results, next to Run SWMM; the durations stay
  with the rain settings in tab 3.
- Storage verification: automatic storage sizing (on by default). When the
  storage floods, or stays more than 3 % below full, its depth–area curve is
  scaled (same maximum depth) and the whole verification is repeated, orifice
  included, until the storage never floods and is full at the critical
  duration. A secant estimate of the fixed point V = required(V) keeps the
  rounds few (3 in the test network, from 210 to 540 m³). The result is shown
  as the storage volume to guarantee, and the sized storage and orifice are
  written into Manual SWMM additions as a new revision.
- Flow-limited orifices are sized on their flow in the downstream direction.
  Backflow pushed through the orifice by a surcharged downstream network was
  taken as the orifice peak (report |Qmax|) and could govern the sizing.

- The storage verification has its own window (durations, automatic sizing, storm
  explanation, run and results buttons), opened from More actions in tab 4 -
  Run & Results.

## 1.0.5 - Review fixes, single optimizer, storage verification

New
- Storage verification: N rectangular storms from the LSPP curve, one SWMM
  run per duration, maximum stored volume vs duration curve in a summary
  dialog and on the temporal map. The flow-limited (QMAX) orifice is sized
  together with the storage, with one diameter for all durations.


Wrong results
- Node flooding is read from the Total Flood Volume column of the SWMM report.
  It was read from Maximum Ponded Depth, so flooded nodes showed 0.
- The optimizer no longer reads outfall volumes as flooding when SWMM reports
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
- A single SWMM optimizer replaces the two previous ones (the classic 1.2.4
  algorithm and the unused whole-network search) and the algorithm selector.
  Phase 1 enlarges together, one catalogue size per run, every conduit that is
  overloaded or leaves a flooded manhole, until flooding and filling limits are
  met. Phase 2 reduces each enlarged conduit one size at a time and keeps the
  reduction only if the result stays within the limits. It never returns a
  configuration worse than the starting model or than one already simulated,
  only marks improving trials as accepted, refuses a numerically unstable
  starting model and discards unstable trials. The simulation budget is
  configurable (default 150).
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
