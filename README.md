# Area Extract Snapshot (QGIS plugin)

One button that saves a **local, clipped copy** of the vector layers you choose –
handy when heavy analyses on large or remote data (PostGIS, WFS, ArcGIS Feature
Services, national datasets) should run on a small extract of a project area.

Works with **QGIS 3.22+ (Qt5)** and **QGIS 4 (Qt6)**.

## Usage

1. Click the toolbar button (or *Vector ▸ Area Extract Snapshot ▸ Create area
   snapshot…*). This guide can be opened any time with the **Help** button in
   the dialog or *Vector ▸ Area Extract Snapshot ▸ Help*.
2. **Clip area**
   - *Polygon layer* – the active layer in the Layers panel is preselected
     when it is a polygon layer. If the layer has selected features, only those are used
     (the checkbox is ticked automatically); otherwise all features.
   - *Current map canvas extent* – the visible map area (rotation is respected).
   - *Buffer* – enlarges the clip area by a number of meters. Geographic CRSs are
     buffered in the matching UTM zone, so the distance is always in meters.
3. **Layers to export** – tick layers (filter box, *Select all / none*, *Visible layers*).
   - **Fields** – click a layer to see its fields. Untick fields that must not
     leave QGIS (e.g. owner names). Hidden fields, joined fields and virtual
     fields are marked. *Never export fields hidden in the attribute form*
     removes those fields from every layer.

     The plugin remembers the fields you **untick** (stored on the layer and
     saved in the `.qgz` project) – not the fields you keep. **New fields that
     are added to the source layer later are therefore exported
     automatically.** Before an external delivery, check the field list – and
     `export_info.txt` afterwards – especially if the source may have changed.
   - *Clip features at the boundary* – cut geometries; untick to keep whole
     features that intersect the area.
   - *Include the clip area as a layer* – writes `clip_boundary`.
   - *Skip layers with no features in the clip area* – such layers get no file
     or GeoPackage table; they are listed in `export_info.txt`.
4. **Output** – choose a folder and a name. A subfolder
   `<name>_<YYYY-mon-DD_HHMM>` – e.g. `Projektomraade_2026-dec-21_1313` – is
   created containing
   - one GeoPackage `<subfolder>.gpkg` with all layers, **or**
   - one file per layer (GeoPackage, Shapefile, FlatGeobuf or GeoJSON),
   - `export_info.txt` describing clip area, buffer, layers and feature counts.
5. Optionally save layer styles (inside the GeoPackage / as `.qml` sidecars) and
   add the result to the project as a new group.

   Only these style categories are copied: **Symbology, Labels, Rendering
   (scale visibility, opacity, blending …) and Map tips**. Forms, field
   configuration, aliases, actions, joins, variables, diagrams and layer flags
   such as *Layer required by the project* stay at QGIS defaults on the copy.
   Output fields carry only name, type, length and precision.

The export runs as a background task (progress and cancel in the task manager).

## Safety on shared drives

- The subfolder is reserved with an atomic `mkdir` before anything is written;
  if another QGIS session took the same name in the same minute, `_2`, `_3` …
  is used.
- `INCOMPLETE_EXPORT.txt` is written into the folder immediately and removed
  only after all layers, styles and `export_info.txt` are written and no data
  is missing. If it is still there, the export was cancelled, failed, features
  could not be clipped or written, a web service failed (the reason is in the
  file) – or QGIS was closed during the export.
- `export_info.txt` lists the exported and excluded fields of every layer.

## Web-service layers (ArcGIS REST, WFS …)

When a server request fails, QGIS' providers log a warning (e.g. *Error
transferring … server replied: Unknown Code*) and silently skip those features.
Area Extract Snapshot watches the QGIS log for errors on the URL of the layer being
exported. If any occur, the layer is read again (up to 3 attempts; features
already downloaded are cached by the provider, so only missing ones are
requested again). If requests still fail on the last attempt, the export is
reported as **INCOMPLETE**, the affected layers are listed in
`export_info.txt`, and `INCOMPLETE_EXPORT.txt` is kept in the folder.

## Notes

- Output keeps each layer's own CRS.
- Clipped line/polygon layers are written as multi-geometries.
- Features that only touch the clip area (a shared edge or corner) are not
  exported – they have no part inside the area.
- Every geometry is conformed to the output layer type before writing: curved
  geometries (MultiSurface, CurvePolygon …) in a linear layer are linearised.
  Strict formats such as FlatGeobuf would otherwise reject them.
- A `fid` field that is not an integer primary key in the source is renamed to
  `fid_orig` in GeoPackage output (GeoPackage reserves `fid`).
- Non-spatial tables are not listed.

## License

GNU General Public License v3 – see `LICENSE`.
