# ICM Exchange import: data contract

Export To ICM (method "ICM Exchange script" or "Both") writes a self-contained folder that an InfoWorks ICM Ruby
script reads to build the network directly, without the Open Data Import Centre (ODIC) and its saved `.cfg` files.
Python (`arcgis_toolbox/wwnet_arcgis/icm_export.py`) decides every field name, unit and geometry; the Ruby script
(`arcgis_toolbox/icm_ruby/wwnet_icm_import.rb`) is generic and only writes what the files say.

Status: field names, blob names and native units below are from the ICM Ruby API as documented / remembered and are
**not yet confirmed in ICM 2024.5**. The script reports every field ICM refuses ("field not in ICM"), so the first real
run corrects this table.

## Folder `<out_folder>/<stem>_ICM_exchange/`

| File | Written by | Content |
|---|---|---|
| `manifest.tsv` | Python | key / value pairs (below) |
| `hw_node.tsv`, `hw_head_discharge.tsv`, `hw_conduit.tsv`, `hw_pump.tsv`, `hw_subcatchment.tsv` | Python | one table each; only tables with rows are written, stale ones removed |
| `wwnet_icm_import.rb` | Python (copy of `arcgis_toolbox/icm_ruby/wwnet_icm_import.rb`) | the generic import library |
| `<stem>_ICM_import.rb` | Python (generated launcher) | constants + `load` of the library; the file the user runs |
| `<stem>_ICM_import_log.txt` | Ruby | what was written / refused, totals, validation counts |
| `<stem>_ICM_validation.csv` | Ruby (Exchange mode) | ICM validation messages |

## Table files (`hw_*.tsv`)

- UTF-8, `\n` line ends, tab separated, no quoting. First line = header.
- Header cell = `<ICM field>:<kind>`; kind `s` string, `n` number (Float in Ruby), `a` coordinate array (cell = numbers
  separated by single spaces: `x1 y1 x2 y2 ...`, Ruby sets a flat Array of Float).
- Empty cell = do not set the field (ICM keeps its default).
- Text sanitised by Python: tab, CR and LF become a space.
- Numbers written with Python `repr`-style precision (coordinates rounded to 3 decimals).
- Import order = manifest key `tables` (Python writes `hw_node,hw_head_discharge,hw_conduit,hw_pump,hw_subcatchment`,
  leaving out tables without rows).

### Columns per table (exact header order is free; Ruby goes by name)

`hw_node`: `node_id:s`, `node_type:s`, `system_type:s`, `x:n`, `y:n`, `ground_level:n`, `flood_level:n`, `flood_type:s`,
`chamber_floor:n`, `chamber_area:n`, `shaft_area:n`, `asset_id:s`, `notes:s`, `user_text_1:s` .. `user_text_7:s`

`hw_head_discharge` (one line per curve point, in order; Ruby makes one row object per `head_discharge_id` and fills
its `HDP_table` blob with columns `head`, `discharge`): `head_discharge_id:s`, `head:n`, `discharge:n`

`hw_conduit`: `us_node_id:s`, `link_suffix:s`, `ds_node_id:s`, `system_type:s`, `us_invert:n`, `ds_invert:n`,
`conduit_length:n`, `shape:s`, `conduit_width:n`, `conduit_height:n`, `solution_model:s`, `us_headloss_type:s`,
`ds_headloss_type:s`, `roughness_type:s`, `bottom_roughness_CW:n`, `top_roughness_CW:n`, `bottom_roughness_HW:n`,
`top_roughness_HW:n`, `asset_id:s`, `notes:s`, `point_array:a`, `user_text_1:s` .. `user_text_6:s`
(`shape` is the ICM field; the gdb / CSV call it `conduit_shape` because `shape` is reserved in a geodatabase.)

`hw_pump`: `us_node_id:s`, `link_suffix:s`, `ds_node_id:s`, `system_type:s`, `link_type:s`, `switch_on_level:n`,
`switch_off_level:n`, `discharge:n`, `head_discharge_id:s`, `notes:s`, `user_text_1:s` .. `user_text_3:s`

`hw_subcatchment`: `subcatchment_id:s`, `node_id:s`, `system_type:s`, `total_area:n`, `contributing_area:n`,
`connectivity:n`, `population:n`, `wastewater_profile:n`, `trade_flow:n`, `trade_profile:n`, `additional_foul_flow:n`,
`x:n`, `y:n`, `boundary_array:a`, `notes:s`, `user_text_1:s`, `user_text_2:s`, `user_number_1:n` .. `user_number_4:n`

### Units (ICM native units; conversion in Python, `icm_export.EXCHANGE_UNITS`)

| Field | WWNet / gdb export | Exchange file |
|---|---|---|
| `discharge` (pump), `discharge` (HD table), `trade_flow`, `additional_foul_flow` | L/s | **m³/s** (÷ 1000) |
| `conduit_width`, `conduit_height` | mm | mm |
| levels, `conduit_length`, `x`, `y`, vertices | m | m |
| `total_area`, `contributing_area` | ha | ha |
| `chamber_area`, `shaft_area` | m² | m² |
| roughness CW | mm | mm |
| `user_number_*` | as named in the mapping (e.g. L/s) | unchanged |

### WWNet fields in ICM user fields (`icm_export.ICM_USER_FIELDS`)

| Table | user field | WWNet field |
|---|---|---|
| hw_node | user_text_1 .. 7 | wwn_outfall, wwn_connectivity, wwn_node_type, wwn_outfall_reason, wwn_floor_source, wwn_ground_source, status |
| hw_conduit | user_text_1 .. 6 | wwn_conduit_id, wwn_link_kind, wwn_outfall, wwn_connectivity, material, status |
| hw_pump | user_text_1 .. 3 | wwn_pump_id, wwn_ps_id, wwn_role |
| hw_subcatchment | user_text_1, 2 | wwn_label, wwn_rcodes |
| hw_subcatchment | user_number_1 .. 4 | wwn_adwf_lps, wwn_residential_ha, wwn_commercial_ha, wwn_industrial_ha |

### Geometry

- Coordinates in the export's output coordinate system (GDA2020 / MGA 50 straight from the GeoPackage; GDA94 / MGA 50
  projected with arcpy geometry objects, no geoprocessing tool).
- `point_array` = the whole polyline from the US end to the DS end (at least 2 vertices; a link without geometry gets
  its two node points).
- `boundary_array` = one ring, no repeated closing vertex. Multi-part polygon: the largest part (counted in the manifest
  as `multipart_boundaries`). No polygon: blank (ICM draws a circle of `total_area`).

## `manifest.tsv`

Header `key\tvalue`, then: `format` (`wwnet-icm-exchange 1`), `stem`, `gpkg`, `srid`, `exported_at` (ISO local time),
`wwnet_version`, `tables` (comma-separated import order), `count_<table>` per written table (rows in the file; for
`hw_head_discharge` the number of curves), `total_population`, `total_trade_flow_m3s`,
`total_additional_foul_flow_m3s`, `total_adwf_lps`, `multipart_boundaries`, `user_fields` (e.g.
`hw_node.user_text_1=wwn_outfall; ...`).

## Launcher `<stem>_ICM_import.rb` (generated)

```ruby
# WWNet -> InfoWorks ICM import, generated by Export To ICM on <time> from <gpkg>
# Run (Windows command prompt):  "C:\Program Files\Autodesk\InfoWorks ICM Ultimate 2024\ICMExchange.exe" "<this file>"
# Or in ICM: open the target network, Network > Run Ruby Script..., pick this file (UI mode: no validation file).
WWNET_DATA = 'C:/Users/.../EdenHillv12_ICM_exchange'
WWNET_DATABASE = ''        # ICM database (standalone .icmm path or workgroup database). Blank: set it here.
WWNET_GROUP = 'WWNet'      # model group (created at the database root if missing)
WWNET_NETWORK = 'EdenHillv12 2026-12-02 1430'   # a NEW network each export (no stale objects)
load File.join(WWNET_DATA, 'wwnet_icm_import.rb')
```
Paths use forward slashes; `'` and `\` in values are escaped for a single-quoted Ruby string.

## Ruby script behaviour (`wwnet_icm_import.rb`)

- Ruby 2.4-compatible syntax (the user's ICM 2024 embeds Ruby 2.4.3, confirmed 2026-12-02), no gems, no `require` beyond the standard library, never shells out.
- UI mode (`WSApplication.ui?` true): writes into `WSApplication.current_network`; no database / group / commit.
- Exchange mode: `WSApplication.open(WWNET_DATABASE, false)`; group = root Model Group `WWNET_GROUP` (created if
  missing); network = new Model Network `WWNET_NETWORK` in it (name taken: append ` (2)`, ` (3)` ...); open it.
- One transaction: tables in manifest order; per row `new_row_object(table)`, set each non-blank field
  (`ro[field] = value`); a field ICM refuses is reported once with ICM's message and skipped for the rest of the run;
  `ro.write` failure = refused row (id + message). HD tables: blob `HDP_table` (`length=`, `[i]['head']`,
  `[i]['discharge']`, `write`) before `ro.write`.
- After commit of the transaction: totals of population / trade_flow / additional_foul_flow over `hw_subcatchment` rows
  compared with the manifest; `validate` (Exchange; in UI mode only if available) -> `<stem>_ICM_validation.csv` with
  header `type,code,object_type,object_id,field,message` (RFC 4180 quoting), counts by type and code in the log;
  Exchange: commit the network with comment `WWNet export <stem>`.
- Log to stdout and `<stem>_ICM_import_log.txt`; exits with a clear message (no stack trace) when the data folder,
  manifest or database is missing.

ICM link ids in validation messages are `<us_node_id>.<link_suffix>`; WWNet resolves them through `hw_conduit.tsv` /
`hw_pump.tsv` (`user_text_1` = WWNet conduit / pump id).
