-- Scootie Valhalla graph.lua overlay (appended to upstream Valhalla 3.6.3 lua/graph.lua).
--
-- Two jobs:
--   1. Prune ways that are illegal or useless for 45 km/h mopeds BEFORE Valhalla
--      builds edges/nodes:
--        * Motorways & trunks (+ links): illegal for mopeds
--        * Agricultural/forest tracks (highway=track): ~30% of rural edges
--        * Driveways, parking aisles, alleys, drive-throughs, emergency access
--        * Private/forbidden service roads (while keeping public generic highway=service)
--        * Pedestrian/bicycle/non-drivable classes
--   2. Preserve Scootie's irregular-stone surface mapping (sett/cobblestone/paving_stones
--      -> kPavedRough, smoothness=intermediate/tracktype=grade1 -> kCompacted) so the
--      motor_scooter avoid_bad_surfaces costing continues to penalize Kopfsteinpflaster.

local scootie_dropped_highways = {
  ["motorway"] = true,
  ["motorway_link"] = true,
  ["trunk"] = true,
  ["trunk_link"] = true,
  ["track"] = true,
  ["footway"] = true,
  ["path"] = true,
  ["cycleway"] = true,
  ["steps"] = true,
  ["pedestrian"] = true,
  ["bridleway"] = true,
  ["busway"] = true,
  ["raceway"] = true,
  ["construction"] = true,
  ["proposed"] = true,
  ["corridor"] = true,
  ["via_ferrata"] = true,
}

local scootie_dropped_service = {
  ["driveway"] = true,
  ["parking_aisle"] = true,
  ["alley"] = true,
  ["drive-through"] = true,
  ["emergency_access"] = true,
}

local scootie_forbidden_access = {
  ["private"] = true,
  ["no"] = true,
  ["agricultural"] = true,
  ["forestry"] = true,
  ["customers"] = true,
  ["delivery"] = true,
}

local scootie_moped_allow = {
  ["yes"] = true,
  ["designated"] = true,
  ["permissive"] = true,
}

local scootie_cobble_target = "cobblestone"
local scootie_cobble_surfaces = {
  ["sett"] = true,
  ["cobblestone"] = true,
  ["unhewn_cobblestone"] = true,
  ["cobblestone:flattened"] = true,
  ["paving_stones"] = true,
  ["paving_stones:lanes"] = true,
  ["grass_paver"] = true,
}

local scootie_smoothness_rewrite = { ["intermediate"] = "compacted" }
local scootie_tracktype_rewrite = { ["grade1"] = "compacted" }

local scootie_upstream_ways_proc = ways_proc

function ways_proc(kv, nokeys)
  local hw = kv["highway"]
  if hw then
    if scootie_dropped_highways[hw] then
      return 1, kv
    end
    if hw == "service" then
      local svc = kv["service"]
      if svc and scootie_dropped_service[svc] then
        return 1, kv
      end
      local moped = kv["moped"]
      local access = kv["access"]
      local mv = kv["motor_vehicle"]
      if (scootie_forbidden_access[access] or scootie_forbidden_access[mv])
          and not scootie_moped_allow[moped] then
        return 1, kv
      end
    end
  end

  local filter, tags, x, y = scootie_upstream_ways_proc(kv, nokeys)
  if filter == 1 or not tags then
    return filter, tags, x, y
  end

  -- Also drop any way that upstream marked inaccessible to mopeds in both directions
  -- (e.g. motorroad=yes on primary roads) unless it is a ferry.
  if tags["moped"] == "0" and tags["moped_forward"] ~= "true" and tags["moped_backward"] ~= "true"
      and tags["ferry"] ~= "true" then
    return 1, tags
  end

  if tags["surface"] then
    if scootie_cobble_surfaces[tags["surface"]] then
      tags["surface"] = scootie_cobble_target
    end
  elseif tags["tracktype"] and scootie_tracktype_rewrite[tags["tracktype"]] then
    tags["surface"] = scootie_tracktype_rewrite[tags["tracktype"]]
  elseif tags["smoothness"] and scootie_smoothness_rewrite[tags["smoothness"]] then
    tags["surface"] = scootie_smoothness_rewrite[tags["smoothness"]]
  end

  return filter, tags, x, y
end
