# Local Clip Export (QGIS plugin)

One button that saves a **local, clipped copy** of the vector layers you choose –
handy when heavy analyses on large or remote data (PostGIS, WFS, ArcGIS Feature
Services, national datasets) should run on a small extract of a project area.

Works with **QGIS 3.22+ (Qt5)** and **QGIS 4 (Qt6)**.

## Usage

1. Click the toolbar button (or *Vector ▸ Local Clip Export*).
2. **Clip area**
   - *Polygon layer* – if the layer has selected features, only those are used
     (the checkbox is ticked automatically); otherwise all features.
   - *Current map canvas extent* – the visible map area (rotation is respected).
   - *Buffer* – enlarges the clip area by a number of meters. Geographic CRSs are
     buffered in the matching UTM zone, so the distance is always in meters.
3. **Layers to export** – tick layers (filter box, *Select all / none*, *Visible layers*).
   - *Clip features at the boundary* – cut geometries; untick to keep whole
     features that intersect the area.
   - *Include the clip area as a layer* – writes `clip_boundary`.
4. **Output** – choose a folder and a name. A subfolder
   `<name>_<YYYY-MM-DD_HHMM>` is created containing
   - one GeoPackage `<subfolder>.gpkg` with all layers, **or**
   - one file per layer (GeoPackage, Shapefile, FlatGeobuf or GeoJSON),
   - `export_info.txt` describing clip area, buffer, layers and feature counts.
5. Optionally save layer styles (inside the GeoPackage / as `.qml` sidecars) and
   add the result to the project as a new group.

The export runs as a background task (progress and cancel in the task manager).

## Notes

- Output keeps each layer's own CRS.
- Clipped line/polygon layers are written as multi-geometries.
- A `fid` field that is not an integer primary key in the source is renamed to
  `fid_orig` in GeoPackage output (GeoPackage reserves `fid`).
- Non-spatial tables are not listed.

## License

GPL v2 or later – see `LICENSE`.
