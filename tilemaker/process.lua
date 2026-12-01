-- Scootie lean vector-tile profile (z0-13)
--
-- Keeps:
--   * Motorways & trunks (+ links) for visual orientation
--   * Public moped-accessible roads (primary..living_street)
--   * Public generic service roads (excluding driveways, parking aisles, private alleys)
--   * Major water polygons (lakes/rivers > 10,000 m^2) and linear rivers/canals
--
-- Drops:
--   * Buildings (54-78% of legacy tiles)
--   * Land/forest/grass/farmland polygons
--   * Street labels (DBC ships no glyph directory)
--   * Addresses (moved into compact binary geocoder.bin)
--   * Footways, paths, cycleways, steps, pedestrian zones, tracks, ditches, drains, streams

local visual_roads = {
    motorway = true,
    motorway_link = true,
    trunk = true,
    trunk_link = true,
    primary = true,
    primary_link = true,
    secondary = true,
    secondary_link = true,
    tertiary = true,
    tertiary_link = true,
    unclassified = true,
    residential = true,
    living_street = true,
    service = true,
}

local dropped_service_subtypes = {
    driveway = true,
    parking_aisle = true,
    alley = true,
    ["drive-through"] = true,
    emergency_access = true,
}

local forbidden_access = {
    private = true,
    no = true,
    agricultural = true,
    forestry = true,
    customers = true,
    delivery = true,
}

local moped_override = {
    yes = true,
    designated = true,
    permissive = true,
}

local kept_waterways = {
    river = true,
    canal = true,
}

function node_function(node)
    -- Addresses are extracted directly into geocoder.bin; no MVT node features needed.
end

function way_function()
    local highway = Find("highway")
    if highway ~= "" and visual_roads[highway] then
        if highway == "service" then
            local svc = Find("service")
            if dropped_service_subtypes[svc] then
                return
            end
            local access = Find("access")
            local motor_vehicle = Find("motor_vehicle")
            local moped = Find("moped")
            if (forbidden_access[access] or forbidden_access[motor_vehicle])
                and not moped_override[moped] then
                return
            end
        end
        process_street(highway)
        return
    end

    local waterway = Find("waterway")
    local area_tag = Find("area")
    local is_area = area_tag == "yes"
        or Find("type") == "multipolygon"
        or (Area() > 0 and area_tag ~= "no")

    if waterway ~= "" and kept_waterways[waterway] and not is_area then
        process_water_line(waterway)
        return
    end

    if not is_area then
        return
    end

    local natural = Find("natural")
    local water = Find("water")
    if natural == "water" or water ~= "" or waterway == "riverbank" then
        process_water_polygon()
        return
    end
end

function process_street(highway)
    Layer("streets", false)
    -- Only emit kind + maxspeed so Tilemaker's combine_lines_below merges long
    -- chains of consecutive segments into single LineStrings.
    Attribute("kind", highway)

    local maxspeed = Find("maxspeed")
    if maxspeed ~= "" then
        Attribute("maxspeed", maxspeed)
    end

    if highway == "motorway" or highway == "trunk" then
        MinZoom(6)
    elseif highway == "motorway_link" or highway == "trunk_link" then
        MinZoom(10)
    elseif highway == "primary" then
        MinZoom(8)
    elseif highway == "primary_link" then
        MinZoom(11)
    elseif highway == "secondary" then
        MinZoom(10)
    elseif highway == "secondary_link" then
        MinZoom(12)
    elseif highway == "tertiary" or highway == "tertiary_link" then
        MinZoom(12)
    else
        -- Local roads (unclassified, residential, living_street, public service)
        -- land at z13 (0.73 m precision at 52N); MapLibre overzooms cleanly to z17.5.
        MinZoom(13)
    end
end

function process_water_polygon()
    local area = Area()
    if area <= 10000 then
        -- Skip tiny garden ponds / retention basins; keep lakes and wide rivers.
        return
    end
    Layer("water_polygons", true)
    if area > 1000000 then
        MinZoom(6)
    elseif area > 100000 then
        MinZoom(8)
    else
        MinZoom(10)
    end
end

function process_water_line(waterway)
    Layer("water_lines", false)
    Attribute("kind", waterway)
    if waterway == "river" then
        MinZoom(8)
    else
        MinZoom(10)
    end
end
