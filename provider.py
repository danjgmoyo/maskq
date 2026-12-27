# -*- coding: utf-8 -*-
import os
"""
provider.py  —  QGIS Processing Toolbox integration.

Registers four algorithms so MaskQ modes are available from:
  • Processing Toolbox panel
  • Model Builder (graphical modeller)
  • Python console: processing.run('maskq:maskbyvaluerange', {...})

─────────────────────────────────────────────────────────────────────────────
HOW TO ADD A NEW ALGORITHM (mirrors adding a new mask mode in task.py)
─────────────────────────────────────────────────────────────────────────────
1. Create a class AlgoMyMode(_MQAlgoBase)
2. Implement: name(), displayName(), shortHelpString(), initAlgorithm(), processAlgorithm()
3. Register it in MaskQProvider.loadAlgorithms()
─────────────────────────────────────────────────────────────────────────────
"""
from qgis.core import (
    QgsProcessingProvider,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterRasterLayer,
    QgsProcessingParameterBand,
    QgsProcessingParameterNumber,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterEnum,
    QgsProcessingParameterVectorLayer,
    QgsProcessingParameterRasterDestination,
    QgsProcessingParameterString,
    QgsProcessingParameterCrs,
    QgsProcessing,
    QgsApplication,
)
from .task import (MaskQTask, _vector_source_parts,
                   default_nodata, output_driver, vector_source_is_file,
                   parse_mask_values, parse_mask_bit_rules,
                   parse_conditions_json, normalize_conditions)


# ── Provider ──────────────────────────────────────────────────────────────────

class MaskQProvider(QgsProcessingProvider):
    """Registers MaskQ algorithms with the QGIS Processing registry."""

    def id(self):       return 'maskq'
    def name(self):     return 'MaskQ'
    def longName(self): return 'MaskQ'
    def icon(self):     return QgsApplication.getThemeIcon('processingAlgorithm.svg')

    def loadAlgorithms(self):
        """Add all algorithms. To add a new one: instantiate it here."""
        for cls in (AlgoValueRange, AlgoRasterMask, AlgoVectorMask, AlgoCanvasDraw):
            self.addAlgorithm(cls())


# ── Shared base class ─────────────────────────────────────────────────────────

class _MQAlgoBase(QgsProcessingAlgorithm):
    """Base class shared by all four algorithms.

    Contains the output parameters that are identical across all modes
    (operation, output type, NoData, invert, preserve dtype, exclude NoData).
    Each subclass only defines its own input parameters.
    """

    # Operation options — order must match OP_OPTS below
    OP_LABELS = ['Mask (keep full extent, outside → NoData)',
                 'Clip (crop to extent, outside polygon → NoData)',
                 'Crop (crop to extent, keep ALL pixel values)']
    OP_OPTS   = ['mask', 'clip', 'crop']

    # Output type options
    OUT_LABELS = ['Real values', 'Binary (1=kept, 255=masked)']

    def group(self):   return 'MaskQ'
    def groupId(self): return 'maskq'

    def flags(self):
        """Run synchronously — avoids Qt threading issues in Processing."""
        try:
            return super().flags() | QgsProcessingAlgorithm.Flag.FlagNoThreading
        except AttributeError:
            return super().flags()

    def _add_common_params(self, config):
        """Add the output-side parameters shared by all four algorithms."""
        config.addParameter(QgsProcessingParameterEnum(
            'OPERATION', 'Operation',
            options=self.OP_LABELS, defaultValue=0))
        config.addParameter(QgsProcessingParameterEnum(
            'OUTPUT_TYPE', 'Output type',
            options=self.OUT_LABELS, defaultValue=0))
        config.addParameter(QgsProcessingParameterNumber(
            'NODATA_OUT', 'NoData output value (blank = automatic)',
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=None, optional=True))
        config.addParameter(QgsProcessingParameterBoolean(
            'INVERT', 'Invert (swap kept ↔ removed)', defaultValue=False))
        config.addParameter(QgsProcessingParameterBoolean(
            'PRESERVE_DTYPE', 'Preserve input data type', defaultValue=True))
        config.addParameter(QgsProcessingParameterBoolean(
            'EXCLUDE_NODATA', 'Exclude existing NoData pixels', defaultValue=True))
        config.addParameter(QgsProcessingParameterRasterDestination(
            'OUTPUT', 'Output raster'))

    def _read_common_params(self, parameters, context):
        """Read the shared output parameters into a dict for the task."""
        # NODATA_OUT is optional: left blank it means "automatic", i.e. pick
        # a default that fits the input data type so "preserve dtype" is not
        # defeated by the float -9999 fallback.
        raw_nd = parameters.get('NODATA_OUT', None)
        if raw_nd is None or (isinstance(raw_nd, str) and not raw_nd.strip()):
            nodata_auto = True
            nodata_out = float(default_nodata(None))
        else:
            nodata_auto = False
            nodata_out = self.parameterAsDouble(
                parameters, 'NODATA_OUT', context)
        return {
            'operation'     : self.OP_OPTS[
                self.parameterAsInt(parameters, 'OPERATION', context)],
            'output_type'   : self.parameterAsInt(
                parameters, 'OUTPUT_TYPE', context),
            'nodata_out'    : nodata_out,
            'nodata_auto'   : nodata_auto,
            'invert'        : self.parameterAsBool(
                parameters, 'INVERT', context),
            'preserve_dtype': self.parameterAsBool(
                parameters, 'PRESERVE_DTYPE', context),
            'exclude_nodata': self.parameterAsBool(
                parameters, 'EXCLUDE_NODATA', context),
        }

    def _run_task(self, params, parameters, context, feedback):
        """Build and run the task synchronously, return the output path."""
        out_path = self.parameterAsOutputLayer(parameters, 'OUTPUT', context)
        params['output_path']   = out_path
        params['output_format'] = output_driver({'output_path': out_path})
        params['load_output']   = False   # Processing handles loading

        task = MaskQTask(self.displayName(), params)
        # Forward progress and cancellation to/from the Processing feedback.
        if feedback is not None:
            task.progress_callback = getattr(feedback, 'setProgress', None)
            task.cancel_callback   = getattr(feedback, 'isCanceled', None)
        ok   = task.run()
        # Surface non-fatal engine warnings (e.g. input pixels outside the
        # mask raster's coverage that were kept unchanged) in the log.
        for warning in getattr(task, 'warnings', []):
            try:
                feedback.pushWarning(warning)
            except AttributeError:
                feedback.reportError(warning, False)
        if not ok or task.result_path is None:
            if task.exception is not None:
                msg = str(task.exception)
            elif task.isCanceled():
                msg = 'Task was cancelled.'
            else:
                msg = 'Task failed.'
            raise QgsProcessingException(msg)
        return {'OUTPUT': task.result_path}

    def createInstance(self):
        return self.__class__()


# ── Algorithm 1: Value Range ──────────────────────────────────────────────────

class AlgoValueRange(_MQAlgoBase):
    """Keep pixels within a value range or satisfying a threshold comparison."""

    def name(self):        return 'maskbyvaluerange'
    def displayName(self): return 'Mask / clip by value range'
    def shortHelpString(self):
        return (
            'Keep pixels whose value satisfies the Min/Max boundary '
            'comparisons (Range mode — boundaries can each be ≥/> or '
            '≤/<) or a threshold comparison (Threshold mode). '
            'All other pixels become NoData or are cropped away. '
            'CONDITIONS optionally supplies a JSON list of rule objects '
            '({"band": 1, "type": "range", "min_op": "≥", "v_min": 0, '
            '"max_op": "≤", "v_max": 1} or {"band": 2, "type": '
            '"threshold", "operator": ">", "threshold": 0.5}) evaluated '
            'on multiple bands and combined with ALL (AND, default) or '
            'ANY (OR) per CONDITION_LOGIC. Leave blank to use the '
            'single-condition parameters above.')

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterRasterLayer(
            'INPUT', 'Input raster'))
        self.addParameter(QgsProcessingParameterBand(
            'BAND', 'Reference band',
            parentLayerParameterName='INPUT', defaultValue=1))
        self.addParameter(QgsProcessingParameterEnum(
            'CONDITION_TYPE', 'Condition type',
            options=['Range (min ≤ value ≤ max)', 'Threshold (value op threshold)'],
            defaultValue=0))
        self.addParameter(QgsProcessingParameterEnum(
            'MIN_OP', 'Min comparison (Range mode)',
            options=['≥', '>'], defaultValue=0))
        self.addParameter(QgsProcessingParameterNumber(
            'V_MIN', 'Min value (Range mode)',
            type=QgsProcessingParameterNumber.Type.Double, defaultValue=0.0))
        self.addParameter(QgsProcessingParameterEnum(
            'MAX_OP', 'Max comparison (Range mode)',
            options=['≤', '<'], defaultValue=0))
        self.addParameter(QgsProcessingParameterNumber(
            'V_MAX', 'Max value (Range mode)',
            type=QgsProcessingParameterNumber.Type.Double, defaultValue=1.0))
        self.addParameter(QgsProcessingParameterEnum(
            'OPERATOR', 'Operator (Threshold mode)',
            options=['>', '≥', '<', '≤', '=', '≠'],
            defaultValue=0, optional=True))
        self.addParameter(QgsProcessingParameterNumber(
            'THRESHOLD', 'Threshold value',
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=0.0, optional=True))
        self.addParameter(QgsProcessingParameterEnum(
            'CONDITION_LOGIC', 'Multi-rule condition logic',
            options=['All (AND)', 'Any (OR)'], defaultValue=0))
        self.addParameter(QgsProcessingParameterString(
            'CONDITIONS', 'Multi-band conditions (JSON list of rules)',
            defaultValue='', multiLine=True, optional=True))
        self._add_common_params(self)

    def processAlgorithm(self, parameters, context, feedback):
        lyr    = self.parameterAsRasterLayer(parameters, 'INPUT', context)
        params = self._read_common_params(parameters, context)
        cond_logic = ('any' if self.parameterAsInt(
            parameters, 'CONDITION_LOGIC', context) == 1 else 'all')
        raw_conditions = self.parameterAsString(parameters, 'CONDITIONS', context)
        conditions = None
        if raw_conditions and raw_conditions.strip():
            nb = lyr.bandCount() if lyr is not None else None
            try:
                parsed = parse_conditions_json(raw_conditions)
                conditions, cond_logic = normalize_conditions(
                    {'conditions': parsed, 'condition_logic': cond_logic},
                    nb=nb if nb and nb > 0 else None)
            except ValueError as exc:
                raise QgsProcessingException(
                    f'Invalid CONDITIONS: {exc}')
        params.update({
            'input_path'    : lyr.source(),
            'input_crs_wkt' : lyr.crs().toWkt() if lyr.crs().isValid() else '',
            'mode'          : 1,
            'ref_band'      : self.parameterAsInt(parameters, 'BAND', context),
            'condition_type': self.parameterAsInt(
                parameters, 'CONDITION_TYPE', context),
            'v_min'         : self.parameterAsDouble(parameters, 'V_MIN', context),
            'v_max'         : self.parameterAsDouble(parameters, 'V_MAX', context),
            'min_op'        : ['≥', '>'][
                self.parameterAsInt(parameters, 'MIN_OP', context)],
            'max_op'        : ['≤', '<'][
                self.parameterAsInt(parameters, 'MAX_OP', context)],
            'operator'      : ['>', '≥', '<', '≤', '=', '≠'][
                self.parameterAsInt(parameters, 'OPERATOR', context)],
            'threshold'     : self.parameterAsDouble(
                parameters, 'THRESHOLD', context),
            'condition_logic': cond_logic,
        })
        if conditions is not None:
            params['conditions'] = conditions
        return self._run_task(params, parameters, context, feedback)


# ── Algorithm 2: Raster Mask ──────────────────────────────────────────────────

class AlgoRasterMask(_MQAlgoBase):
    """Mask using a second raster (QA band, cloud mask, water mask, etc.)."""

    def name(self):        return 'maskbyraster'
    def displayName(self): return 'Mask / clip by raster mask'
    def shortHelpString(self):
        return (
            'Use a second raster (e.g. a QA band or cloud mask) to decide which '
            'pixels to keep. Pixels where the mask satisfies the condition are '
            'removed (set to NoData). The mask is warped to match the input grid '
            'if its grid or CRS differ. Input pixels outside the mask raster\'s '
            'coverage are kept unchanged by default and reported as a warning. '
            'MASK_CONDITION selects the remove criterion: a single comparison '
            '(MASK_OP/MASK_VALUE), a list of values and inclusive ranges '
            '(MASK_VALUES, e.g. "1, 3..7"), or QA bit-flag rules '
            '(MASK_BIT_RULES, e.g. "0-1 = 2; 5 set") combined with AND/OR. '
            'QA bit rules always use nearest-neighbour resampling.')

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterRasterLayer(
            'INPUT', 'Input raster'))
        self.addParameter(QgsProcessingParameterRasterLayer(
            'MASK',  'Mask raster'))
        self.addParameter(QgsProcessingParameterBand(
            'MASK_BAND', 'Mask band',
            parentLayerParameterName='MASK', defaultValue=1))
        self.addParameter(QgsProcessingParameterEnum(
            'MASK_OP', 'Remove where mask value is',
            options=['=', '≠', '>', '≥', '<', '≤'], defaultValue=0))
        self.addParameter(QgsProcessingParameterNumber(
            'MASK_VALUE', 'Comparison value',
            type=QgsProcessingParameterNumber.Type.Double, defaultValue=1.0))
        self.addParameter(QgsProcessingParameterEnum(
            'MASK_CONDITION', 'Mask condition type',
            options=['Comparison', 'Values & ranges', 'QA bit flags'],
            defaultValue=0))
        self.addParameter(QgsProcessingParameterString(
            'MASK_VALUES', 'Values / ranges to match (e.g. 1, 3..7; 10)',
            defaultValue='', optional=True))
        self.addParameter(QgsProcessingParameterString(
            'MASK_BIT_RULES', 'QA bit rules (e.g. 0-1 = 2; 5 set)',
            defaultValue='', multiLine=True, optional=True))
        self.addParameter(QgsProcessingParameterEnum(
            'MASK_BIT_LOGIC', 'QA bit rule logic',
            options=['All (AND)', 'Any (OR)'], defaultValue=0))
        self.addParameter(QgsProcessingParameterBoolean(
            'MASK_NODATA', 'Also remove mask NoData pixels', defaultValue=False))
        self.addParameter(QgsProcessingParameterEnum(
            'MASK_OUTSIDE', 'Pixels outside mask raster coverage',
            options=['Keep unchanged (warn)', 'Remove (set to NoData)'],
            defaultValue=0))
        self.addParameter(QgsProcessingParameterEnum(
            'RESAMPLE', 'Resample method (for grid alignment)',
            options=['Nearest neighbour', 'Bilinear'], defaultValue=0))
        self._add_common_params(self)

    def processAlgorithm(self, parameters, context, feedback):
        lyr  = self.parameterAsRasterLayer(parameters, 'INPUT', context)
        mlyr = self.parameterAsRasterLayer(parameters, 'MASK',  context)
        params = self._read_common_params(parameters, context)
        cond_idx = self.parameterAsInt(parameters, 'MASK_CONDITION', context)
        mask_cond = (['compare', 'values', 'bits'][cond_idx]
                     if 0 <= cond_idx < 3 else 'compare')
        mask_values = self.parameterAsString(parameters, 'MASK_VALUES', context)
        bit_rules = self.parameterAsString(parameters, 'MASK_BIT_RULES', context)
        bit_logic = ('any' if self.parameterAsInt(
            parameters, 'MASK_BIT_LOGIC', context) == 1 else 'all')
        # Validate via the shared parsers so Processing reports clear errors.
        if mask_cond == 'values':
            try:
                parse_mask_values(mask_values)
            except ValueError as exc:
                raise QgsProcessingException(f'Invalid mask values: {exc}')
        elif mask_cond == 'bits':
            try:
                parse_mask_bit_rules(bit_rules)
            except ValueError as exc:
                raise QgsProcessingException(f'Invalid QA bit rules: {exc}')
        resample = ['near', 'bilinear'][
            self.parameterAsInt(parameters, 'RESAMPLE', context)]
        if mask_cond == 'bits':
            resample = 'near'     # interpolating flags is never valid
        params.update({
            'input_path'    : lyr.source(),
            'input_crs_wkt' : lyr.crs().toWkt() if lyr.crs().isValid() else '',
            'mode'          : 2,
            'mask_path'     : mlyr.source() if mlyr else '',
            'mask_band'     : self.parameterAsInt(parameters, 'MASK_BAND', context),
            'mask_op'       : ['=', '≠', '>', '≥', '<', '≤'][
                self.parameterAsInt(parameters, 'MASK_OP', context)],
            'mask_value'    : self.parameterAsDouble(
                parameters, 'MASK_VALUE', context),
            'mask_condition': mask_cond,
            'mask_values'   : mask_values,
            'mask_bit_rules': bit_rules,
            'mask_bit_logic': bit_logic,
            'mask_nodata'   : self.parameterAsBool(
                parameters, 'MASK_NODATA', context),
            'mask_outside'  : ['keep', 'remove'][
                self.parameterAsInt(parameters, 'MASK_OUTSIDE', context)],
            'mask_resample' : resample,
        })
        return self._run_task(params, parameters, context, feedback)


# ── Algorithm 3: Vector Mask ──────────────────────────────────────────────────

class AlgoVectorMask(_MQAlgoBase):
    """Keep pixels inside polygon features from a vector layer."""

    def name(self):        return 'maskbyvector'
    def displayName(self): return 'Mask / clip by vector polygon'
    def shortHelpString(self):
        return (
            'Keep pixels whose centres fall inside polygon features. '
            'The vector is automatically reprojected to match the raster CRS. '
            'Use All-touched to include pixels that the polygon edge crosses.')

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterRasterLayer(
            'INPUT', 'Input raster'))
        self.addParameter(QgsProcessingParameterVectorLayer(
            'VECTOR', 'Polygon layer',
            types=[QgsProcessing.SourceType.TypeVectorPolygon]))
        self.addParameter(QgsProcessingParameterBoolean(
            'ALL_TOUCHED', 'All touched pixels (include edge pixels)',
            defaultValue=False))
        self.addParameter(QgsProcessingParameterNumber(
            'BUFFER', 'Buffer distance (map units)',
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=0.0, minValue=0.0))
        self._add_common_params(self)

    def processAlgorithm(self, parameters, context, feedback):
        lyr  = self.parameterAsRasterLayer(parameters, 'INPUT', context)
        vlyr = self.parameterAsVectorLayer(parameters, 'VECTOR', context)
        vsource = vlyr.source() if vlyr else ''
        _vpath, uri_lname, uri_subset = _vector_source_parts(vsource)
        params = self._read_common_params(parameters, context)
        vec_params = {
            'vector_path'       : vsource,
            # Use the OGR layer name from the source URI, not the QGIS display
            # name (which may have been renamed by the user).
            'vector_layer_name' : uri_lname or (vlyr.name() if vlyr else ''),
            'vector_subset'     : ((vlyr.subsetString() if vlyr else '')
                                   or uri_subset),
            'vector_sel_wkts'   : None,   # no selection support from Processing
        }
        if vlyr is not None and not vector_source_is_file(vsource):
            # Non-file providers (scratch/memory, virtual, database/service
            # layers) cannot be opened by OGR from a path.  Snapshot their
            # geometries on the UI thread and hand WKT + CRS to the task.
            wkts = []
            try:
                for feat in vlyr.getFeatures():
                    g = feat.geometry()
                    if g and not g.isNull() and not g.isEmpty():
                        wkts.append(g.asWkt())
            except Exception as exc:
                raise QgsProcessingException(
                    f'Could not read features from the vector layer: {exc}')
            if not wkts:
                raise QgsProcessingException(
                    'Vector layer has no features to rasterise. '
                    'Check its definition query.')
            crs = vlyr.crs()
            if not crs.isValid() or not crs.toWkt():
                raise QgsProcessingException(
                    'Vector layer has no valid CRS. Assign a CRS to it '
                    'before using it as a vector mask.')
            vec_params.update({
                'vector_path'       : '',
                'vector_layer_name' : '',
                'vector_subset'     : '',
                'vector_wkts'       : wkts,
                'vector_crs_wkt'    : crs.toWkt(),
            })
        params.update({
            'input_path'        : lyr.source(),
            'input_crs_wkt'     : lyr.crs().toWkt() if lyr.crs().isValid() else '',
            'mode'              : 3,
            'all_touched'       : self.parameterAsBool(
                parameters, 'ALL_TOUCHED', context),
            'buffer_dist'       : self.parameterAsDouble(
                parameters, 'BUFFER', context),
        })
        params.update(vec_params)
        return self._run_task(params, parameters, context, feedback)


# ── Algorithm 4: Canvas Draw ──────────────────────────────────────────────────

class AlgoCanvasDraw(_MQAlgoBase):
    """Keep pixels inside one or more polygons supplied as WKT.

    In the panel this mode is drawn interactively (Freehand, Polygon,
    Rectangle, or current extent). Processing runs headlessly, so the same polygon(s)
    are supplied here as WKT text instead of being drawn.
    """

    def name(self):        return 'maskbycanvasdraw'
    def displayName(self): return 'Mask / clip by canvas draw (WKT)'
    def shortHelpString(self):
        return (
            'Keep pixels whose centres fall inside one or more polygons '
            'supplied as WKT — the same shapes the panel lets you draw '
            'with Freehand, Polygon, Rectangle, or Use Current Extent. '
            'Separate multiple polygons with a semicolon (;). '
            'If GEOMETRY_CRS is left unset, the WKT is assumed to already '
            'be in the input raster\'s CRS.')

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterRasterLayer(
            'INPUT', 'Input raster'))
        self.addParameter(QgsProcessingParameterString(
            'GEOMETRY', 'Polygon WKT (separate multiple with ;)',
            multiLine=True))
        self.addParameter(QgsProcessingParameterCrs(
            'GEOMETRY_CRS', 'CRS of the WKT above',
            optional=True))
        self.addParameter(QgsProcessingParameterBoolean(
            'ALL_TOUCHED', 'All touched pixels (include edge pixels)',
            defaultValue=False))
        self._add_common_params(self)

    def processAlgorithm(self, parameters, context, feedback):
        lyr = self.parameterAsRasterLayer(parameters, 'INPUT', context)
        wkt_text = self.parameterAsString(parameters, 'GEOMETRY', context)
        wkts = [w.strip() for w in wkt_text.replace('\n', ';').split(';')
                if w.strip()]
        if not wkts:
            raise QgsProcessingException(
                'GEOMETRY must contain at least one polygon WKT.')

        crs = self.parameterAsCrs(parameters, 'GEOMETRY_CRS', context)
        crs_wkt = crs.toWkt() if (crs and crs.isValid()) else ''

        params = self._read_common_params(parameters, context)
        params.update({
            'input_path'    : lyr.source(),
            'input_crs_wkt' : lyr.crs().toWkt() if lyr.crs().isValid() else '',
            'mode'          : 4,
            'canvas_wkts'   : wkts,
            'canvas_crs_wkt': crs_wkt,
            'all_touched'   : self.parameterAsBool(
                parameters, 'ALL_TOUCHED', context),
        })
        return self._run_task(params, parameters, context, feedback)
