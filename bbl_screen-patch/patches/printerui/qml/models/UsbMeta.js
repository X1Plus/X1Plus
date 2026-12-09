.pragma library
.import X1PlusNative 1.0 as JSX1PlusNative

var _native = JSX1PlusNative.X1PlusNative;

function _int(s) {
    var n = parseInt(s, 10);
    return isNaN(n) ? 0 : n;
}

// Gets a setting's value out of slice_info
function _xmlVal(block, key) {
    var m = new RegExp('key="' + key + '" value="([^"]*)"').exec(block);
    return m ? m[1] : "";
}

// Gets one attribute off a tag
function _attr(tag, name) {
    var m = new RegExp(' ' + name + '="([^"]*)"').exec(tag);
    return m ? m[1] : "";
}

// Gets a setting's value from the gcode header
function _gcodeValue(text, prefix) {
    var p = text.indexOf("\n; " + prefix);
    if (p < 0) return "";
    p += 3 + prefix.length;
    var e = text.indexOf("\n", p);
    return text.substring(p, e < 0 ? text.length : e).replace(/^[ \t]+/, "").replace(/\r$/, "");
}

function _parseTime(s) {
    var units = { d: 86400, h: 3600, m: 60, s: 1 }, t = 0, m;
    var re = /(\d+)\s*([dhms])/g;
    while ((m = re.exec(s))) t += parseInt(m[1], 10) * units[m[2]];
    return t;
}

function _splitList(s) {
    return s.split(";").filter(function(x) { return x !== ""; });
}

// Reads what the USB pages show out of a .gcode.3mf, from the same places the SD card page does
function parse(path) {
    var read = function(name, maxBytes) { return _native.zipReadFile(path, name, maxBytes || 0); };

    // Plate gcode files, just Metadata/plate_N.gcode and not the .md5 next to them
    var plateNums = [];
    _native.zipList(path).forEach(function(n) {
        var m = /^Metadata\/plate_(\d+)\.gcode$/.exec(n);
        if (m && +m[1] > 0 && plateNums.indexOf(+m[1]) < 0) plateNums.push(+m[1]);
    });
    plateNums.sort(function(a, b) { return a - b; });
    if (!plateNums.length)
        return { hasPrintableGcode: false, thumbnail: "", timeEstimate: 0, weightEstimate: 0.0 };

    var plateBlocks = {};
    var si = read("Metadata/slice_info.config"), m;
    var plateRe = /<plate>([\s\S]*?)<\/plate>/g;
    while ((m = plateRe.exec(si))) {
        var idx = _xmlVal(m[1], "index");
        if (idx !== "") plateBlocks[_int(idx)] = m[1];
    }

    // Filament types and colors for the whole project from the first plate's gcode header
    var firstGcode = read("Metadata/plate_" + plateNums[0] + ".gcode", 65536);
    var filamentTypes = _splitList(_gcodeValue(firstGcode, "filament_type = "));
    var gcodeColors = _splitList(_gcodeValue(firstGcode, "filament_colour = "));

    var settings = {};
    try { settings = JSON.parse(read("Metadata/project_settings.config")); } catch (e) {}
    var settingInt = function(key, i) {
        var arr = settings[key];
        if (!Array.isArray(arr) || i < 0 || i >= arr.length) return -1;
        if (typeof arr[i] === "string") return _int(arr[i]);
        return typeof arr[i] === "number" ? Math.trunc(arr[i]) : -1;
    };

    var plates = plateNums.map(function(pn) {
        var blk = plateBlocks[pn] || "";
        var gcText = pn === plateNums[0] ? firstGcode : read("Metadata/plate_" + pn + ".gcode", 65536);

        // Print time comes from slice_info like the SD page, the gcode header is just a fallback
        var timeEst = _int(_xmlVal(blk, "prediction"));
        if (timeEst <= 0) {
            var tp = gcText.indexOf("total estimated time: ");
            if (tp >= 0) timeEst = _parseTime(gcText.substring(tp + 22).split("\n", 1)[0]);
        }
        var weight = parseFloat(_xmlVal(blk, "weight"));
        if (!(weight > 0)) weight = parseFloat(_gcodeValue(gcText, "total filament weight [g] : "));
        if (!(weight > 0)) weight = 0.0;

        // Filaments for this plate come from slice_info like the SD page. plate_N.json is just
        // a fallback, Bambu Studio leaves it empty on most plates and puts everything on the last one
        var fids = [], fcolors = [];
        var tagRe = /<filament [^>]*/g, t;
        while ((t = tagRe.exec(blk))) {
            var id = _attr(t[0], "id");
            if (id !== "") {
                fids.push(_int(id) - 1); // 1-based in slice_info
                fcolors.push(_attr(t[0], "color"));
            }
        }
        var bedType = "";
        try {
            var pj = JSON.parse(read("Metadata/plate_" + pn + ".json"));
            if (typeof pj.bed_type === "string") bedType = pj.bed_type;
            if (!fids.length) {
                if (Array.isArray(pj.filament_colors)) fcolors = pj.filament_colors.map(String);
                if (Array.isArray(pj.filament_ids)) fids = pj.filament_ids.map(_int);
            }
        } catch (e) {}

        // Same check the SD card page does, warns about the door if the bed is hotter than a filament can handle
        var bedTooHot = bedType !== "" && fids.some(function(id) {
            var vit = settingInt("temperature_vitrification", id);
            var bed = Math.max(settingInt(bedType + "_temp", id), settingInt(bedType + "_temp_initial_layer", id));
            return vit > 0 && bed > vit;
        });

        // One entry per project filament, keeping the first color so it lines up
        var bySlot = [];
        fids.forEach(function(id, i) {
            if (bySlot.some(function(s) { return s.id === id; })) return;
            bySlot.push({
                id: id,
                type: (id >= 0 && id < filamentTypes.length) ? filamentTypes[id] : "?",
                // If slice_info has no color use the gcode header, id >= 0 skips bad plate json
                color: fcolors[i] ? fcolors[i] : (id >= 0 && id < gcodeColors.length) ? gcodeColors[id] : "#808080"
            });
        });

        // Filaments with the same type and color just show as one swatch
        var filaments = [];
        var slotToSwatch = {};
        bySlot.forEach(function(s) {
            var di = filaments.findIndex(function(f) { return f.type === s.type && f.color === s.color; });
            if (di < 0) { di = filaments.length; filaments.push({ type: s.type, color: s.color }); }
            slotToSwatch[s.id] = di;
        });
        if (!fids.length) // Single filament plate, just show 1 swatch from the gcode config
            filaments = [{ type: filamentTypes.length ? filamentTypes[0] : "?",
                           color: gcodeColors.length ? gcodeColors[0] : "#808080" }];

        // filamentSlotMap[i] is the swatch for project filament i, or -1 if this plate doesn't use it.
        // UsbDetailPage turns it into ams_mapping the same way the SD page does, like [1,-1,-1]
        var slotMap = [];
        if (fids.length) {
            var total = Math.max(filamentTypes.length, gcodeColors.length, Math.max.apply(null, fids) + 1);
            for (var i = 0; i < total; i++) slotMap.push(i in slotToSwatch ? slotToSwatch[i] : -1);
        }

        var thumb = _native.zipReadFileBase64(path, "Metadata/plate_" + pn + ".png");
        return {
            plateNum: pn,
            thumbnail: thumb,
            timeEstimate: timeEst,
            weightEstimate: weight,
            filaments: filaments,
            filamentSlotMap: slotMap,
            printerModelId: _xmlVal(blk, "printer_model_id"),
            nozzleDiameters: _xmlVal(blk, "nozzle_diameters"),
            bedTooHot: bedTooHot
        };
    });

    return {
        hasPrintableGcode: true,
        plateCount: plates.length,
        plates: plates,
        thumbnail: plates[0].thumbnail,
        timeEstimate: plates[0].timeEstimate,
        weightEstimate: plates[0].weightEstimate,
        filaments: plates[0].filaments
    };
}
