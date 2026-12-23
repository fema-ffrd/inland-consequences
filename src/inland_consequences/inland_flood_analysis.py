from typing import Dict, Any, Optional, Tuple, List
from sphere.core.schemas.abstract_raster_reader import AbstractRasterReader
from sphere.core.schemas.abstract_vulnerability_function import AbstractVulnerabilityFunction
from .raster_collection import RasterCollection
import logging
import json
import numpy as np
import pandas as pd
import duckdb
import pyarrow as pa
from pathlib import Path
from datetime import datetime
import time
try:
    from importlib.metadata import version as _pkg_version
except ImportError:
    from importlib_metadata import version as _pkg_version  # type: ignore

logger = logging.getLogger(__name__)

# Raster inputs are provided via a RasterCollection instance which
# enforces labeled rasters per return period (depth required, optional
# depth uncertainty, velocity, duration).


class InlandFloodAnalysis:
    """Vectorized inland flood analysis orchestrator.

    This class expects a raster_input mapping of return_period -> raster-like object
    where each raster implements get_value_vectorized(geometries) -> array-like depths.
    The buildings object must expose a pandas Geo/DataFrame at `buildings.gdf`
    and contain a column with monetary values (building_value_col).
    The vulnerability object must implement calculate_vulnerability(exposure_df)
    and return a DataFrame of damage ratios with the same shape as exposure_df.

    Damage function matching is configured via ``wildcard_fields`` on the
    :class:`~inland_consequences.InlandFloodVulnerability` instance.
    """

    def __init__(
        self,
        raster_collection: RasterCollection,
        buildings: Any,
        vulnerability: AbstractVulnerabilityFunction,
        calculate_aal: bool = True,
        aal_rate_limits: Optional[Tuple[float, float]] = None,
        aal_truncation: int = 0,
    ) -> None:
        # Must be a RasterCollection instance (validated by its constructor)
        if not isinstance(raster_collection, RasterCollection):
            raise TypeError("raster_collection must be a RasterCollection instance")
        self.conn = None  # type: duckdb.DuckDBPyConnection | None
        self.db_path = None  # type: str | None
        self.raster_collection = raster_collection
        self.buildings = buildings
        self.vulnerability: AbstractVulnerabilityFunction = vulnerability
        self.calculate_aal = calculate_aal
        self.aal_rate_limits = aal_rate_limits
        self.aal_truncation = aal_truncation

        # Minimal validation
        if not hasattr(self.buildings, "gdf"):
            raise ValueError("buildings must have a .gdf attribute containing building rows")

    def _get_db_identifier(self):
        """Returns the database identifier.  Monkey-patch this for testing in memory databases."""
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        db_path = Path.cwd() / f"inland_flood_analysis_{timestamp}.duckdb"
        return str(db_path)

    # ----------------------------------------------------
    # Helper for Conditional Connection Management
    # ----------------------------------------------------
    def _get_or_create_connection(self):
        """
        Returns the persistent connection if available, otherwise creates a 
        temporary connection for a single operation.
        """
        if self.conn:
            # Mode 1: Context Managed (connection is already open)
            return self.conn, False # conn_is_temporary = False
        else:
            # Mode 2: Standalone (create, use, and close temporary connection)
            db_id = self._get_db_identifier()
            temp_conn = duckdb.connect(database=db_id, config={'storage_compatibility_version': 'latest'})
            self._setup_logging(db_id)
            return temp_conn, True # conn_is_temporary = True

    # ----------------------------------------------------
    # Context Manager Protocol Methods
    # ----------------------------------------------------
    def __enter__(self):
        """Establishes the persistent connection."""
        if self.conn is not None:
            raise RuntimeError("DataProcessor context manager is not re-entrant.")
            
        db_id = self._get_db_identifier()
        self.db_path = db_id  # Store path for later reference
        self.conn = duckdb.connect(database=db_id, config={'storage_compatibility_version': 'latest'})
        self._setup_logging(db_id)
        return self
        
    def __exit__(self, exc_type, exc_val, exc_tb):
        """Closes the persistent connection."""
        if self.conn:
            self.conn.close()
        self.conn = None # Reset the connection attribute

    # ----------------------------------------------------
    # Logging Helpers
    # ----------------------------------------------------

    def _setup_logging(self, db_path: str) -> None:
        """Configure console and file logging handlers for this analysis run.

        The log file is co-located with the DuckDB database file using the same
        stem but a `.log` extension. Handlers are only added once per logger
        instance to avoid duplicate output across context-manager and standalone
        modes.
        """
        if logger.handlers:
            return  # Already configured for this process

        log_path = Path(db_path).with_suffix(".log")
        fmt = logging.Formatter("%(asctime)s [%(levelname)-8s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

        console_handler = logging.StreamHandler()
        console_handler.setFormatter(fmt)

        file_handler = logging.FileHandler(str(log_path), mode="a", encoding="utf-8")
        file_handler.setFormatter(fmt)

        logger.setLevel(logging.DEBUG)
        logger.addHandler(console_handler)
        logger.addHandler(file_handler)

    def _create_run_log_table(self, conn: duckdb.DuckDBPyConnection) -> None:
        """Create the run_log table to capture step-by-step execution messages."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS run_log (
                id UUID PRIMARY KEY DEFAULT uuidv7(),
                logged_at TIMESTAMP DEFAULT now(),
                level VARCHAR,
                step VARCHAR,
                message VARCHAR,
                elapsed_seconds DOUBLE
            )
        """)

    def _log(
        self,
        conn: duckdb.DuckDBPyConnection,
        level: str,
        step: str,
        message: str,
        elapsed: Optional[float] = None,
    ) -> None:
        """Write a log entry to both the Python logger and the run_log DuckDB table."""
        log_line = f"[{step}] {message}"
        if elapsed is not None:
            log_line += f" ({elapsed:.2f}s)"

        getattr(logger, level.lower(), logger.info)(log_line)

        try:
            conn.execute(
                "INSERT INTO run_log (level, step, message, elapsed_seconds) VALUES (?, ?, ?, ?)",
                [level.upper(), step, message, elapsed],
            )
        except Exception:
            pass  # Never let logging failure interrupt analysis

    def _create_run_metadata_table(self, conn: duckdb.DuckDBPyConnection) -> None:
        """Create the run_metadata table and insert one row for this analysis run."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS run_metadata (
                id UUID PRIMARY KEY DEFAULT uuidv7(),
                created_at TIMESTAMP DEFAULT now(),
                package_version VARCHAR,
                buildings_type VARCHAR,
                raster_info JSON,
                return_periods JSON,
                wildcard_fields JSON,
                calculate_aal BOOLEAN,
                aal_rate_limit_low DOUBLE,
                aal_rate_limit_high DOUBLE,
                aal_truncation INTEGER
            )
        """)

        try:
            pkg_ver = _pkg_version("inland-consequences")
        except Exception:
            pkg_ver = "unknown"

        buildings_type = type(self.buildings).__name__

        def _safe_source(raster) -> str | None:
            """Return data_source as string, or None if unavailable/not serializable."""
            if raster is None:
                return None
            try:
                src = raster.data_source
                return str(src) if src is not None else None
            except Exception:
                return None

        # Build raster_info: { rp: { data_source, depth_class, uncertainty_class, velocity_class, duration_class } }
        raster_info: Dict[int, Any] = {}
        for rp in self.raster_collection.return_periods():
            spec = self.raster_collection.get(rp)
            depth_r = spec.get("depth")
            uncert_r = spec.get("uncertainty")
            vel_r = spec.get("velocity")
            dur_r = spec.get("duration")
            raster_info[rp] = {
                "depth_source": _safe_source(depth_r),
                "depth_class": type(depth_r).__name__ if depth_r is not None else None,
                "uncertainty_source": _safe_source(uncert_r) if isinstance(uncert_r, AbstractRasterReader) else (str(uncert_r) if uncert_r is not None else None),
                "uncertainty_class": type(uncert_r).__name__ if uncert_r is not None else None,
                "velocity_source": _safe_source(vel_r),
                "velocity_class": type(vel_r).__name__ if vel_r is not None else None,
                "duration_source": _safe_source(dur_r),
                "duration_class": type(dur_r).__name__ if dur_r is not None else None,
            }

        return_periods = self.raster_collection.return_periods()
        wildcard_fields = getattr(self.vulnerability, 'wildcard_fields', [])

        aal_low = None
        aal_high = None
        if self.aal_rate_limits is not None:
            aal_low, aal_high = float(self.aal_rate_limits[0]), float(self.aal_rate_limits[1])

        conn.execute(
            """INSERT INTO run_metadata
               (package_version, buildings_type, raster_info, return_periods,
                wildcard_fields, calculate_aal, aal_rate_limit_low, aal_rate_limit_high,
                aal_truncation)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                pkg_ver,
                buildings_type,
                json.dumps(raster_info),
                json.dumps(return_periods),
                json.dumps(wildcard_fields),
                self.calculate_aal,
                aal_low,
                aal_high,
                self.aal_truncation,
            ],
        )

    def _log_validation_summary(self, conn: duckdb.DuckDBPyConnection) -> None:
        """Query validation_log and log per-rule distinct building counts and percentages."""
        try:
            total_buildings = conn.execute("SELECT COUNT(*) FROM buildings").fetchone()[0]
            if total_buildings == 0:
                return

            rows = conn.execute("""
                SELECT
                    severity,
                    rule,
                    COUNT(DISTINCT building_id) AS affected_buildings,
                    ROUND(100.0 * COUNT(DISTINCT building_id) / ?, 1) AS pct
                FROM validation_log
                GROUP BY severity, rule
                ORDER BY severity DESC, affected_buildings DESC
            """, [total_buildings]).fetchall()

            if not rows:
                self._log(conn, "INFO", "validation_summary", "No validation warnings or errors.")
                return

            affected_ids = conn.execute(
                "SELECT COUNT(DISTINCT building_id) FROM validation_log"
            ).fetchone()[0]

            header = (
                f"Validation Summary — {len(rows)} rule(s) flagged across "
                f"{affected_ids:,} building(s) (total: {total_buildings:,}):"
            )
            logger.warning(header)
            conn.execute(
                "INSERT INTO run_log (level, step, message) VALUES ('WARNING', 'validation_summary', ?)",
                [header],
            )

            for severity, rule, count, pct in rows:
                line = f"  [{severity:<7}] {rule:<45}: {count:>6,} buildings ({pct}%)"
                log_level = "warning" if severity in ("WARNING", "ERROR") else "info"
                getattr(logger, log_level)(line)
                conn.execute(
                    "INSERT INTO run_log (level, step, message) VALUES (?, 'validation_summary', ?)",
                    [severity, line],
                )
        except Exception:
            pass  # Never let summary failure interrupt analysis

    def _calculate_exposure(self) -> pd.DataFrame:
        """Vectorized sampling of all rasters for all building geometries.

        Returns:
            DataFrame: rows=buildings.index, cols=return_periods (int)
        """
        gdf = self.buildings.gdf
        geometries = gdf.geometry if "geometry" in gdf.columns else gdf.index.to_series()

        exposures: Dict[int, np.ndarray] = {}
        uncertainties: Dict[int, np.ndarray] = {}

        # Iterate deterministic sorted return periods
        for rp in self.raster_collection.return_periods():
            spec = self.raster_collection.get(rp)
            depth_raster = spec.get("depth")
            uncertainty_spec = spec.get("uncertainty")
            velocity_raster = spec.get("velocity")
            duration_raster = spec.get("duration")

            # Enforce that depth_raster is an AbstractRasterReader instance
            if not isinstance(depth_raster, AbstractRasterReader):
                raise ValueError(f"Depth raster for return period {rp} must be an AbstractRasterReader instance")

            mean_values = np.asarray(depth_raster.get_value_vectorized(geometries))
            if mean_values.shape[0] != len(gdf):
                raise ValueError(f"Raster for return period {rp} returned {mean_values.shape[0]} values but expected {len(gdf)}")

            # Determine uncertainty values
            if uncertainty_spec is None:
                uvals = np.zeros(len(gdf))
            elif isinstance(uncertainty_spec, AbstractRasterReader):
                uvals = np.asarray(uncertainty_spec.get_value_vectorized(geometries))
                if uvals.shape[0] != len(gdf):
                    raise ValueError(f"Uncertainty raster for return period {rp} returned {uvals.shape[0]} values but expected {len(gdf)}")
            elif isinstance(uncertainty_spec, (int, float)):
                uvals = np.full(len(gdf), float(uncertainty_spec))
            else:
                raise ValueError(f"Uncertainty for return period {rp} must be an AbstractRasterReader, numeric, or None")

            # Compute depth columns: mean, min, max
            mean_col = f"flood_depth_{rp}_mean"
            min_col = f"flood_depth_{rp}_min"
            max_col = f"flood_depth_{rp}_max"

            self.buildings.gdf[mean_col] = mean_values
            self.buildings.gdf[min_col] = mean_values - uvals
            self.buildings.gdf[max_col] = mean_values + uvals

            # Optionally sample and attach velocity/duration if provided
            # Always create velocity column: sample if raster provided, otherwise fill with NaN
            vel_col = f"flood_velocity_{rp}"
            if velocity_raster is not None:
                vel_vals = np.asarray(velocity_raster.get_value_vectorized(geometries))
                if vel_vals.shape[0] != len(gdf):
                    raise ValueError(f"Velocity raster for return period {rp} returned {vel_vals.shape[0]} values but expected {len(gdf)}")
                self.buildings.gdf[vel_col] = vel_vals
            else:
                # fill with NaN so downstream code can check for presence
                self.buildings.gdf[vel_col] = np.full(len(gdf), np.nan)

            # Always create duration column: sample if raster provided, otherwise fill with NaN
            dur_col = f"flood_duration_{rp}"
            if duration_raster is not None:
                dur_vals = np.asarray(duration_raster.get_value_vectorized(geometries))
                if dur_vals.shape[0] != len(gdf):
                    raise ValueError(f"Duration raster for return period {rp} returned {dur_vals.shape[0]} values but expected {len(gdf)}")
                self.buildings.gdf[dur_col] = dur_vals
            else:
                self.buildings.gdf[dur_col] = np.full(len(gdf), np.nan)

            exposures[rp] = mean_values
            uncertainties[rp] = uvals

        exposure_df = pd.DataFrame(exposures, index=gdf.index)
        uncertainty_df = pd.DataFrame(uncertainties, index=gdf.index)

        # store uncertainty dataframe for downstream usage
        self.exposure_uncertainty = uncertainty_df
        return exposure_df

    def _calculate_damage(self, exposure_df: pd.DataFrame):
        """Use the vulnerability component to vectorize damage ratio lookup and compute loss.

        Returns:
            loss_df (DataFrame): monetary loss per building (rows) per scenario (cols)
        """
        
        # Placeholder for the damage computations.  Right now SPHERE has this all on the buildings gdf but we might be able to separate it out
        # to determine how we want to represent the interim values and the final values.

        return

    def _calculate_vulnerability(self, exposure_df: pd.DataFrame):
        """Placeholder wrapper for vulnerability calculation.

        Current implementation simply forwards to the provided vulnerability object's
        calculate_vulnerability method. No additional logic is added here; this
        method exists so higher-level orchestration can call a single method.
        """
        # Basic pass-through to the vulnerability object. Consumers may replace
        # this with a more sophisticated, vectorized implementation later.
        self.vulnerability.apply_damage_percentages()
        
        # Attempt a simple call with only exposure. Vulnerability implementations
        # that accept uncertainty may ignore it for now.
        return

    def _calculate_metrics(self, loss_df: pd.DataFrame) -> float:
        """Aggregate losses and optionally compute AAL using trapezoidal integration.

        Assumes keys of raster_input are return periods (ints) and uses AEP = 1/return_period.
        """
        # Sum losses per scenario
        total_losses = loss_df.sum(axis=0)

        # Apply rate limits if present
        if self.aal_rate_limits is not None:
            low, high = self.aal_rate_limits
            total_losses = total_losses.clip(lower=low, upper=high)

        # Prepare arrays for integration: x = AEP, y = total loss
        rps = np.array(list(total_losses.index), dtype=float)
        aeps = 1.0 / rps
        # sort by AEP ascending (from rare to frequent?) we'll sort by AEP
        order = np.argsort(aeps)
        x = np.asarray(aeps[order], dtype=float)
        y = np.asarray(total_losses.values[order], dtype=float)

        # Integrate over AEP domain using trapezoidal rule
        aal = float(np.trapz(y, x))
        return aal

    def run(self) -> Dict[str, Any]:
        exposure_df = self._calculate_exposure()
        self._calculate_vulnerability(exposure_df)
        loss_df = self._calculate_damage(exposure_df)

        # Summarize scenario losses as list of tuples (return_period, total_loss)
        total_losses = loss_df.sum(axis=0)
        # Create scenario_losses as list of (return_period, total_loss)
        rps = [int(x) for x in total_losses.index]
        vals = [float(x) for x in total_losses.values]
        scenario_losses: List[Tuple[int, float]] = list(zip(rps, vals))

        result: Dict[str, Any] = {"scenario_losses": scenario_losses}

        if self.calculate_aal:
            aal = self._calculate_metrics(loss_df)
            result["AAL"] = aal

        return result
    
    def calculate_losses(self):
        # Going to calculate the losses using DuckDB

        # 1. Create DuckDB database file to be persisted the interim results in just the current Path for the script that runs this code.
        # 2. Create table from building data (gdf)
        # 3. Create tables from vulnerability data (csv)
        # 4. Method to gather damage functions from vulnerability function
        # 5. Get the nested values for the depths and uncertainties from the hazard inputs
        # 6. Unpivot the wide damage functions that were gathered to interpolate the damage ratios from the depth and uncertainty
        
        conn, close_after_use = self._get_or_create_connection()
        run_start = time.perf_counter()
        
        try:
            # Create run_log and run_metadata tables first so all subsequent steps are recorded
            self._create_run_log_table(conn)
            self._create_run_metadata_table(conn)

            n_buildings = len(self.buildings.gdf)
            n_rps = len(self.raster_collection.return_periods())
            self._log(conn, "INFO", "startup",
                      f"Starting inland flood analysis — {n_buildings:,} buildings × {n_rps} return period(s)")

            # Enable GeoArrow extensions for spatial data support
            t = time.perf_counter()
            conn.execute("INSTALL spatial;")
            conn.execute("LOAD spatial;")
            try:
                conn.execute("CALL register_geoarrow_extensions()")
            except duckdb.CatalogException:
                # Function may not exist in older spatial extension versions
                pass
            self._log(conn, "INFO", "spatial_extensions", "Spatial extensions loaded", time.perf_counter() - t)
            
            # Ensure the shared validation table exists before running checks
            self._create_validation_table(conn)
            
            # Copy buildings to database
            t = time.perf_counter()
            self._create_buildings_table(conn)
            self._log(conn, "INFO", "buildings_table",
                      f"Buildings table created ({n_buildings:,} rows)", time.perf_counter() - t)
            
            # Copy vulnerability tables to database
            t = time.perf_counter()
            self.vulnerability.create_vulnerability_tables(conn)
            self._log(conn, "INFO", "vulnerability_tables", "Vulnerability tables loaded", time.perf_counter() - t)
            
            # Copy hazard inputs to database
            t = time.perf_counter()
            self._create_hazard_tables(conn)
            self._log(conn, "INFO", "hazard_tables",
                      f"Hazard tables created ({n_rps} return period(s))", time.perf_counter() - t)

            # Assign peril type
            t = time.perf_counter()
            self._assign_flood_peril_type(conn)
            self._log(conn, "INFO", "flood_peril_type", "Flood peril types assigned", time.perf_counter() - t)

            # Run building-level validation logic (non-fatal)
            t = time.perf_counter()
            self._run_building_logic(conn)
            self._log(conn, "INFO", "building_validation", "Building validation checks complete", time.perf_counter() - t)

            # Run hazard-level validation logic (non-fatal)
            t = time.perf_counter()
            self._run_hazard_logic(conn)
            self._log(conn, "INFO", "hazard_validation", "Hazard validation checks complete", time.perf_counter() - t)

            # Gather damage functions from vulnerability function
            t = time.perf_counter()
            self.vulnerability.gather_damage_functions(conn)
            self._log(conn, "INFO", "damage_function_matching", "Damage function matching complete", time.perf_counter() - t)

            # Gather damage functions for attributes outside
            t = time.perf_counter()
            self.vulnerability.gather_missing_functions(conn)
            self._log(conn, "INFO", "missing_function_fallback",
                      "Missing damage function fallback (clamping) complete", time.perf_counter() - t)

            # Compute the mean and std. deviation of the damage functions
            t = time.perf_counter()
            self.vulnerability.compute_damage_function_statistics(conn)
            self._log(conn, "INFO", "ddf_statistics",
                      "Damage function statistics (triangular distribution) computed", time.perf_counter() - t)

            # Compute content damage function statistics
            t = time.perf_counter()
            self._compute_content_damage_function_statistics(conn)
            self._log(conn, "INFO", "content_ddf_statistics",
                      "Content damage function statistics computed", time.perf_counter() - t)

            # Compute inventory damage function statistics
            t = time.perf_counter()
            self._compute_inventory_damage_function_statistics(conn)
            self._log(conn, "INFO", "inventory_ddf_statistics",
                      "Inventory damage function statistics computed", time.perf_counter() - t)

            # Calculate damages
            t = time.perf_counter()
            self._calculate_losses(conn)
            self._log(conn, "INFO", "loss_calculation", "Return period losses calculated", time.perf_counter() - t)

            # Run AAL
            t = time.perf_counter()
            self._calculate_aal(conn)
            self._log(conn, "INFO", "aal_calculation", "AAL calculated (trapezoidal rule)", time.perf_counter() - t)

            # Run results-level validation logic (non-fatal)
            t = time.perf_counter()
            self._run_results_logic(conn)
            self._log(conn, "INFO", "results_validation", "Results validation checks complete", time.perf_counter() - t)

            # Log validation summary (distinct building counts + % per rule)
            self._log_validation_summary(conn)

            total_elapsed = time.perf_counter() - run_start
            self._log(conn, "INFO", "complete",
                      f"Analysis complete — {n_buildings:,} buildings processed in {total_elapsed:.1f}s")

        finally:
            # Only close if we created it ourselves (Standalone Mode)
            if close_after_use:
                conn.close()

        return

    def _create_duckdb_connection(self) -> duckdb.DuckDBPyConnection:
        """Create a DuckDB database file in the current working directory.

        Returns:
            DuckDBPyConnection: Connection to the persisted DuckDB database.
        """
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        db_path = Path.cwd() / f"inland_flood_analysis_{timestamp}.duckdb"
        connection = duckdb.connect(str(db_path), config={'storage_compatibility_version': 'latest'})
        return connection

    def _create_buildings_table(self, connection: duckdb.DuckDBPyConnection) -> None:
        """Create a table from the buildings GeoDataFrame.

        Args:
            connection: Active DuckDB connection.
        """
        gdf = self.buildings.gdf.copy()

        # Build a standardized DataFrame where columns are the internal field
        # names used by the Buildings/FieldMapping system. This ensures the
        # DuckDB table has predictable column names regardless of the source
        # column names in the provided GeoDataFrame.
        fm = self.buildings.fields

        # Collect all internal properties (input + output)
        props = list(fm.input_fields) + list(fm.output_fields)

        # Build a rename map from source column name -> internal property name
        # (only include columns that actually exist and need renaming).
        rename_map = {}
        for prop in props:
            source_col = fm.get_field_name(prop)
            if source_col in gdf.columns:
                if source_col != prop:
                    # Source column exists and needs renaming
                    rename_map[source_col] = prop
                # else: source column already has the standardized name, no rename needed
            #else:
                # Source column doesn't exist - create a NULL column with
                # the standardized name so SQL queries don't fail
                #gdf[prop] = None
        
        # Rename in a lightweight way (returns a view/copy as needed) so we do
        # not re-create every column manually; this keeps column objects intact
        # where possible and maintains geometry on GeoDataFrame.
        standardized = gdf.rename(columns=rename_map)

        # Enable GeoArrow extensions for spatial data support
        try:
            connection.execute("CALL register_geoarrow_extensions()")
        except duckdb.CatalogException:
            # Function may not exist in older spatial extension versions
            pass

        # Register the standardized DataFrame as a DuckDB table (for Intellisense reasons since it can auto-register)
        standardized_arrow = standardized.to_arrow()

        
        connection.register("standardized_arrow", standardized_arrow)
        connection.execute("DROP TABLE IF EXISTS buildings")
        connection.execute("CREATE TABLE buildings AS SELECT * FROM standardized_arrow")

    def _create_vulnerability_tables(self, connection: duckdb.DuckDBPyConnection) -> None:
        """Create tables from the vulnerability data CSVs.

        Args:
            connection: Active DuckDB connection.
        """
        import pandas as pd
        # Define CSV file paths
        base_path = Path(__file__).parent / "data"
        csv_files = {
            "xref_contents": base_path / "df_lookup_contents.csv",
            "xref_inventory": base_path / "df_lookup_inventory.csv",
            "xref_structures": base_path / "df_lookup_structures.csv",
        }

        for table_name, csv_path in csv_files.items():
            df = pd.read_csv(csv_path)
            arrow_table = pa.Table.from_pandas(df)  # noqa: F841 - read by DuckDB SQL
            connection.execute(f"DROP TABLE IF EXISTS {table_name}")
            connection.execute(f"CREATE TABLE {table_name} AS SELECT * FROM arrow_table")
        
        df_structure = pd.read_csv(base_path / "df_structure.csv")
        structure_arrow_table = pa.Table.from_pandas(df_structure)  # noqa: F841 - read by DuckDB SQL

        # TODO: Not sure I like this implementation because of the repeated automated test.
        #   I feel like the parameterized tests should be handling this.
        connection.execute("DROP TABLE IF EXISTS ddf_structure")
        connection.execute("CREATE TABLE ddf_structure AS SELECT * FROM structure_arrow_table")

        # Content damage curves (ft-style depth columns: ft12m, ft0_5, ft01, ...)
        df_contents_curves = pd.read_csv(base_path / "damage_curves_contents.csv")
        df_contents_curves = df_contents_curves.rename(columns={"DDF_ID": "ddf_id", "Originator Source": "comment"})
        contents_curves_arrow = pa.Table.from_pandas(df_contents_curves)  # noqa: F841 - read by DuckDB SQL
        connection.execute("DROP TABLE IF EXISTS ddf_contents")
        connection.execute("CREATE TABLE ddf_contents AS SELECT * FROM contents_curves_arrow")

        # Inventory damage curves (same ft-style format)
        df_inventory_curves = pd.read_csv(base_path / "damage_curves_inventory.csv")
        df_inventory_curves = df_inventory_curves.rename(columns={"DDF_ID": "ddf_id", "Originator Source": "comment"})
        inventory_curves_arrow = pa.Table.from_pandas(df_inventory_curves)  # noqa: F841 - read by DuckDB SQL
        connection.execute("DROP TABLE IF EXISTS ddf_inventory")
        connection.execute("CREATE TABLE ddf_inventory AS SELECT * FROM inventory_curves_arrow")

        # Economic income parameters for computing inventory cost when not provided
        df_econ = pd.read_csv(base_path / "econ_inc_parms.csv")
        econ_arrow = pa.Table.from_pandas(df_econ)  # noqa: F841 - read by DuckDB SQL
        connection.execute("DROP TABLE IF EXISTS econ_inc_parms")
        connection.execute("CREATE TABLE econ_inc_parms AS SELECT * FROM econ_arrow")
        
    def _create_hazard_tables(self, connection: duckdb.DuckDBPyConnection) -> None:
        """Create a hazard table by sampling raster values at building point locations.
        
        Uses the RasterCollection to sample depth (required), uncertainty, velocity, 
        and duration rasters at each building's geometry. Creates columns:
        - id: building identifier
        - return_period: the return period for this hazard scenario
        - depth: flood depth value (required)
        - std_dev: uncertainty/standard deviation (0 if not provided)
        - velocity: flood velocity (NULL if not provided)
        - duration: flood duration (NULL if not provided)
        """
        # Drop the hazard table if it exists
        connection.execute("DROP TABLE IF EXISTS hazard")

        # Get building geometries and IDs from the buildings GeoDataFrame
        gdf = self.buildings.gdf
        geometries = gdf.geometry if "geometry" in gdf.columns else gdf.geometry
        
        # Get the ID column - use the field mapping if available
        fm = self.buildings.fields
        id_col = fm.get_field_name("id") if hasattr(fm, "get_field_name") else "id"
        building_ids = gdf[id_col].values if id_col in gdf.columns else gdf.index.values

        # Build hazard DataFrames for all return periods (vectorized)
        rp_dataframes = []
        
        for rp in self.raster_collection.return_periods():
            # Sample all raster values for this return period (vectorized via get_value_vectorized)
            samples = self.raster_collection.sample_for_rp(rp, geometries)
            
            # Build DataFrame directly from vectorized series (no row-by-row iteration)
            rp_df = pd.DataFrame({
                "id": building_ids,
                "return_period": rp,
                "depth": samples["depth"].values,
                "std_dev": samples["uncertainty"].values,  # Already 0 if not provided
                "velocity": samples["velocity"].values,    # NaN if not provided
                "duration": samples["duration"].values,    # NaN if not provided
            })
            rp_dataframes.append(rp_df)
        
        # Concatenate all return period DataFrames
        hazard_df = pd.concat(rp_dataframes, ignore_index=True)
        
        # Exclude rows where depth is 0
        hazard_df = hazard_df[hazard_df["depth"] > 0]

        # Load into DuckDB using pyarrow (pa.Table.from_pandas works with pandas DataFrame)
        hazard_arrow = pa.Table.from_pandas(hazard_df)  # noqa: F841 - read by DuckDB SQL
        connection.register("hazard_arrow", hazard_arrow)
        connection.execute("CREATE TABLE hazard AS SELECT * FROM hazard_arrow")
    
    def _assign_flood_peril_type(self, conn: duckdb.DuckDBPyConnection) -> None:
        """Assign flood peril type to each building based on velocity and duration.
        
        Classifies buildings into flood peril types using the pattern R[V][D]:
        - R: Riverine (constant prefix)
        - V: Velocity class (H=High if >= 5 ft/s, L=Low otherwise including NULL)
        - D: Duration class (L=Long if >= 72 hours, S=Short otherwise including NULL)
        
        Examples: RLS (Riverine Low Short), RHL (Riverine High Long), etc.
        
        Uses the maximum velocity and duration across all return periods for each building.
        """
        sql = '''
            -- Add column if it doesn't exist
            ALTER TABLE buildings ADD COLUMN IF NOT EXISTS flood_peril_type VARCHAR;
            
            -- Update flood peril type based on max velocity and duration
            UPDATE buildings
            SET flood_peril_type = (
                SELECT 
                    'R' || 
                    CASE WHEN MAX(COALESCE(h.velocity, 0)) >= 5 THEN 'H' ELSE 'L' END ||
                    CASE WHEN MAX(COALESCE(h.duration, 0)) >= 72 THEN 'L' ELSE 'S' END
                FROM hazard h
                WHERE h.ID = buildings.id
                GROUP BY h.ID
            );
        '''
        conn.execute(sql)
    
    def _create_validation_table(self, connection: duckdb.DuckDBPyConnection) -> None:
        """Create a shared validation log table for recording non-fatal issues.

        The table is intentionally permissive: messages are logged but do not
        interrupt execution. Fields follow validation best-practices: the
        record includes the related building id (if any), the source/table,
        the validation rule identifier, a human message, severity and a
        timestamp.
        """
        sql = '''
            CREATE TABLE IF NOT EXISTS validation_log (
                id uuid PRIMARY KEY default uuidv7(),
                building_id INTEGER,
                table_name VARCHAR,
                source VARCHAR,
                rule VARCHAR,
                message VARCHAR,
                severity VARCHAR
            )
        '''
        connection.execute(sql)

    def _run_building_logic(self, connection: duckdb.DuckDBPyConnection) -> None:
        """Run comprehensive building validation checks and log any issues.

        These checks are non-fatal — they identify likely problems in the
        inventory (missing IDs, missing/zero cost, missing occupancy_type,
        unusual area/valuation, unusual story heights, foundation type issues).
        """
        try:
            # Load hzSqFtFactors for area validation
            base_path = Path(__file__).parent / "data"
            hz_factors_path = base_path / "hzSqFtFactors.csv"
            hz_factors_df = pd.read_csv(hz_factors_path)
            hz_factors_arrow = pa.Table.from_pandas(hz_factors_df)  # noqa: F841 - read by DuckDB SQL
            connection.execute("DROP TABLE IF EXISTS hz_sq_ft_factors")
            connection.execute("CREATE TABLE hz_sq_ft_factors AS SELECT * FROM hz_factors_arrow")
            
            sql = '''
                -- Basic validation: missing or non-positive building_cost
                INSERT INTO validation_log (building_id, table_name, source, rule, message, severity)
                SELECT id, 'buildings', 'building_validation', 'BUILDING_COST_MISSING_OR_ZERO', 'building_cost is null or non-positive', 'WARNING' 
                FROM buildings 
                WHERE building_cost IS NULL OR building_cost <= 0;

                -- Occupancy type missing or empty
                INSERT INTO validation_log (building_id, table_name, source, rule, message, severity)
                SELECT id, 'buildings', 'building_validation', 'OCCUPANCY_TYPE_MISSING', 'occupancy_type is null or empty', 'WARNING' 
                FROM buildings 
                WHERE occupancy_type IS NULL OR occupancy_type = '';

                -- Occupancy type not present in damage function cross-reference lookup at all
                INSERT INTO validation_log (building_id, table_name, source, rule, message, severity)
                SELECT id, 'buildings', 'building_validation', 'OCCUPANCY_NOT_IN_XREF',
                    'Occupancy type ' || occupancy_type || ' is not present in the damage function cross-reference lookup; no damage function will be assigned',
                    'WARNING'
                FROM buildings
                WHERE occupancy_type IS NOT NULL AND occupancy_type != ''
                  AND occupancy_type NOT IN (
                      SELECT DISTINCT occupancy_type FROM xref_structures WHERE occupancy_type IS NOT NULL
                  );

                -- Check for unusual area/valuation: > 5x the Hazus hzSqFtFactors table
                INSERT INTO validation_log (building_id, table_name, source, rule, message, severity)
                SELECT b.id, 'buildings', 'building_validation', 'UNUSUAL_AREA_OR_VALUATION', 
                    'Structure area/valuation is >5x expected for occupancy type ' || b.occupancy_type || '; review occupancy type assignment or building area', 
                    'WARNING'
                FROM buildings b
                JOIN hz_sq_ft_factors h ON TRIM(b.occupancy_type) = TRIM(h.Occupancy)
                WHERE COALESCE(b.area, 0) > (h.SquareFootage * 5);

                -- Check for unusual story counts by occupancy type
                -- Not mid-rise (> 3 stories): RES1, RES2, RES6, COM9, IND1, IND4, IND6, GOV2, EDU1
                INSERT INTO validation_log (building_id, table_name, source, rule, message, severity)
                SELECT id, 'buildings', 'building_validation', 'UNUSUAL_STORY_COUNT_RES1', 
                    'RES1 with >' || number_stories || ' stories is unusual; assuming 3 stories for loss purposes', 
                    'WARNING'
                FROM buildings
                WHERE occupancy_type = 'RES1' AND number_stories > 3;

                -- Not mid-rise (> 3 stories) for other occupancies
                INSERT INTO validation_log (building_id, table_name, source, rule, message, severity)
                SELECT id, 'buildings', 'building_validation', 'UNUSUAL_STORY_COUNT_MID_RISE', 
                    'Occupancy type ' || occupancy_type || ' with >' || number_stories || ' stories is unusual; review assignment', 
                    'WARNING'
                FROM buildings
                WHERE occupancy_type IN ('RES2', 'RES6', 'COM9', 'IND1', 'IND4', 'IND6', 'GOV2', 'EDU1')
                  AND number_stories > 3;

                -- Not high-rise (> 7 stories)
                INSERT INTO validation_log (building_id, table_name, source, rule, message, severity)
                SELECT id, 'buildings', 'building_validation', 'UNUSUAL_STORY_COUNT_HIGH_RISE', 
                    'Occupancy type ' || occupancy_type || ' with >' || number_stories || ' stories is unusual; review assignment', 
                    'WARNING'
                FROM buildings
                WHERE occupancy_type IN ('COM2', 'COM3', 'COM8', 'IND2', 'IND3', 'IND5', 'EDU2', 'GOV1', 'REL1')
                  AND number_stories > 7;

                -- Check for unusual foundation types based on zone (basements in V-zone)
                INSERT INTO validation_log (building_id, table_name, source, rule, message, severity)
                SELECT id, 'buildings', 'building_validation', 'UNUSUAL_FOUNDATION_TYPE', 
                    'Foundation type assignment may need review; check for anomalies (e.g., basements in V-zone)', 
                    'WARNING'
                FROM buildings
                WHERE (zone_type = 'V' AND foundation_type IN ('Basement', 'BASEMENT', 'BASE'))
                   OR (zone_type = 'AE' AND foundation_type IN ('Basement', 'BASEMENT', 'BASE'));
            '''

            connection.sql(sql)

        except Exception:
            # Do not let validation break processing
            pass

    def _run_hazard_logic(self, connection: duckdb.DuckDBPyConnection) -> None:
        """Run comprehensive hazard validation checks and log any issues.

        These checks look for null/negative depths/velocities/durations, unusual
        depths and velocities by return period, and monotonicity issues.
        """
        try:
            sql = '''
                -- Basic validation: null or negative depths
                INSERT INTO validation_log (building_id, table_name, source, rule, message, severity)
                SELECT ID, 'hazard', 'hazard_validation', 'DEPTH_INVALID', 
                    'depth is null or negative for return_period=' || return_period, 
                    'WARNING' 
                FROM hazard 
                WHERE depth IS NULL OR depth < 0;

                -- Null or negative std_dev
                INSERT INTO validation_log (building_id, table_name, source, rule, message, severity)
                SELECT ID, 'hazard', 'hazard_validation', 'STD_DEV_INVALID', 
                    'std_dev is null or negative for return_period=' || return_period, 
                    'WARNING' 
                FROM hazard 
                WHERE std_dev IS NULL OR std_dev < 0;

                -- Unusual depths and velocities by return period
                -- 10-year or 25-year: > 5 feet depth or velocity > 10 feet/second
                INSERT INTO validation_log (building_id, table_name, source, rule, message, severity)
                SELECT ID, 'hazard', 'hazard_validation', 'UNUSUAL_HAZARD_PARAMETERS_10YR', 
                    'Unusually high hazard parameters at ' || return_period || '-year return period (depth=' || ROUND(depth, 2) || ' ft, velocity=' || COALESCE(ROUND(velocity, 2), 0) || ' ft/s); review for erroneous building location or anomalies in hazard data', 
                    'WARNING'
                FROM hazard
                WHERE return_period IN (10, 25)
                  AND (COALESCE(depth, 0) > 5 OR COALESCE(velocity, 0) > 10);

                -- Other return periods: > 20 feet depth or velocity > 30 feet/second
                INSERT INTO validation_log (building_id, table_name, source, rule, message, severity)
                SELECT ID, 'hazard', 'hazard_validation', 'UNUSUAL_HAZARD_PARAMETERS', 
                    'Unusually high hazard parameters at ' || return_period || '-year return period (depth=' || ROUND(depth, 2) || ' ft, velocity=' || COALESCE(ROUND(velocity, 2), 0) || ' ft/s); review for erroneous building location or anomalies in hazard data', 
                    'WARNING'
                FROM hazard
                WHERE return_period > 25
                  AND (COALESCE(depth, 0) > 20 OR COALESCE(velocity, 0) > 30);

                -- Check for monotonicity: depths and velocities should increase with longer return periods
                -- This requires joining hazard records for the same building at different return periods
                INSERT INTO validation_log (building_id, table_name, source, rule, message, severity)
                WITH hazard_sequences AS (
                    SELECT 
                        h1.ID,
                        h1.return_period as rp1,
                        h2.return_period as rp2,
                        h1.depth as depth1,
                        h2.depth as depth2,
                        h1.std_dev as std1,
                        h2.std_dev as std2
                    FROM hazard h1
                    JOIN hazard h2 ON h1.ID = h2.ID
                    WHERE h1.return_period < h2.return_period
                )
                SELECT DISTINCT
                    ID, 
                    'hazard', 
                    'hazard_validation', 
                    'DEPTH_DECREASES_WITH_RETURN_PERIOD', 
                    'Flood depth does not monotonically increase with return period; minimum depth at ' || rp2 || '-year (mean - std=' || ROUND(depth2 - std2, 2) || ') is less than ' || rp1 || '-year (mean + std=' || ROUND(depth1 + std1, 2) || ')',
                    'WARNING'
                FROM hazard_sequences
                WHERE (depth2 - std2) < (depth1 + std1);
            '''

            connection.sql(sql)

        except Exception:
            # Do not let validation break processing
            pass
    
    def _run_results_logic(self, connection: duckdb.DuckDBPyConnection) -> None:
        """Run comprehensive results validation checks and log any issues.

        These checks validate loss ratios, 10-year losses, AAL ratios, and
        other result-based metrics that may indicate anomalies in assignments
        or hazard data.
        """
        try:
            sql = '''
                -- Check for missing flood peril type assignments
                INSERT INTO validation_log (building_id, table_name, source, rule, message, severity)
                SELECT 
                    id,
                    'buildings',
                    'results_validation',
                    'FLOOD_PERIL_TYPE_NULL',
                    'flood_peril_type is null for building with flood depth > 0; indicates a processing issue',
                    'ERROR'
                FROM buildings
                WHERE flood_peril_type IS NULL
                AND id IN (SELECT DISTINCT ID FROM hazard);

                -- Check for loss ratios > 1 (100%) in building or content loss
                INSERT INTO validation_log (building_id, table_name, source, rule, message, severity)
                SELECT DISTINCT
                    l.ID,
                    'losses',
                    'results_validation',
                    'LOSS_RATIO_EXCEEDS_100',
                    'Building or content loss ratio exceeds 100% (loss=' || ROUND(l.loss_mean, 2) || ', value=' || ROUND(b.building_cost, 2) || '); indicates issues with DDF assignment',
                    'WARNING'
                FROM losses l
                JOIN buildings b ON l.ID = b.id
                WHERE (l.loss_mean / NULLIF(b.building_cost, 0)) > 1.0;

                -- Check for 10-year loss > 50% of building value
                INSERT INTO validation_log (building_id, table_name, source, rule, message, severity)
                SELECT 
                    l.ID,
                    'losses',
                    'results_validation',
                    'HIGH_10YR_LOSS',
                    '10-year return period loss >50% of building value (' || ROUND((l.loss_mean / NULLIF(b.building_cost, 0)) * 100, 1) || '%); review for erroneous location or anomalies with hazard data',
                    'WARNING'
                FROM losses l
                JOIN buildings b ON l.ID = b.id
                WHERE l.return_period = 10 
                  AND (l.loss_mean / NULLIF(b.building_cost, 0)) > 0.5;

                -- Check for AAL loss ratio > 10% of building value
                INSERT INTO validation_log (building_id, table_name, source, rule, message, severity)
                SELECT 
                    a.ID,
                    'aal_losses',
                    'results_validation',
                    'HIGH_AAL_LOSS_RATIO',
                    'AAL loss ratio >10% of building value (' || ROUND((a.baal_mean / NULLIF(b.building_cost, 0)) * 100, 1) || '%); review for erroneous location or anomalies with return period hazard data',
                    'WARNING'
                FROM aal_losses a
                JOIN buildings b ON a.ID = b.id
                WHERE (a.baal_mean / NULLIF(b.building_cost, 0)) > 0.1;

                -- Check for non-monotonic losses (loss decreases as return period increases)
                -- This indicates non-monotonic hazard depth data which distorts AAL estimates
                INSERT INTO validation_log (building_id, table_name, source, rule, message, severity)
                SELECT DISTINCT
                    l_short.ID,
                    'losses',
                    'results_validation',
                    'NON_MONOTONIC_LOSSES',
                    'Mean loss decreases from return period ' || l_short.return_period || ' to ' || l_long.return_period || '; non-monotonic hazard depths may distort AAL estimates',
                    'WARNING'
                FROM losses l_short
                JOIN losses l_long ON l_short.ID = l_long.ID
                WHERE l_short.return_period < l_long.return_period
                  AND l_short.loss_mean > l_long.loss_mean
                  AND l_short.loss_mean > 0;
            '''

            connection.sql(sql)

        except Exception:
            # Do not let validation break processing
            pass

    def _gather_damage_functions(self, connection: duckdb.DuckDBPyConnection) -> None:
        """
        Match buildings to damage functions based on building attributes.
        
        This method performs a multi-attribute matching algorithm that assigns appropriate
        damage function IDs to each building. When multiple damage functions match a building,
        they are assigned with equal probability weights. Damage functions that are matched n-times 
        will receive n*(weight) to ensure total weights sum to 1.0.
        
        Matching Logic:
        - All attributes are optional (NULL = wildcard, matches any value):
          * occupancy_type: building use type (e.g., RES1, COM1)
          * foundation_type: building foundation using 4-letter codes (BASE=basement, SLAB=slab, PILE=pile, SHAL=shallow)
          * number_stories: building height in stories
          * general_building_type: construction material (e.g., wood, masonry, concrete)
        
        Wildcard Configuration:
        - Use self.wildcard_fields to force certain attributes to be treated as wildcards
          even when values are present. This allows flexible matching strategies:
          * [] (empty): Match on all attributes (default)
          * ['occupancy_type']: Ignore occupancy type, match on other attributes
          * ['number_stories']: Ignore story count, match on occupancy + foundation + construction
          * ['foundation_type', 'general_building_type']: Match only on occupancy + stories
          * ['occupancy_type', 'foundation_type', 'number_stories', 'general_building_type']: Match ALL curves
        
        Output:
        - Creates structure_damage_functions table with building_id, damage_function_id, 
          first_floor_height, ffh_sig (uncertainty), and weight (probability)
        - Weights sum to 1.0 for each building
        """
        
        # Build conditional checks for wildcarded fields
        # If a field is in wildcard_fields, we skip the matching check for it
        use_occupancy = 'occupancy_type' not in self.wildcard_fields
        use_foundation = 'foundation_type' not in self.wildcard_fields
        use_stories = 'number_stories' not in self.wildcard_fields
        use_sqft = 'area' not in self.wildcard_fields
        use_construction = 'general_building_type' not in self.wildcard_fields
        use_flood_peril_type = 'flood_peril_type' not in self.wildcard_fields

        structure_query = '''
        CREATE TABLE structure_damage_functions AS
        WITH 
        -- STEP 1: Generate all potential building-to-curve matches
        -- Cross join creates all possible combinations, then filter by attribute matching
        curve_matches AS (
            SELECT 
                b.ID,
                c.damage_function_id,
                b.first_floor_height,
                0 as ffh_sig,  -- Fixed uncertainty for first floor height (could be extended)
                
                -- Attribute Matching Logic:
                -- Each WHEN clause checks if an attribute mismatch should disqualify the curve.
                -- NULL values in either building or curve act as wildcards (match anything).
                -- Wildcarded fields (via wildcard_fields parameter) are skipped entirely.
                -- If all attributes match (or are NULL/wildcarded), is_match = 1; otherwise 0.
                CASE 
                    -- Occupancy Type Matching (conditionally enabled):
                    -- Direct comparison of occupancy codes (e.g., RES1, RES2, COM1, AGR1)
                    WHEN {use_occupancy} AND b.occupancy_type IS NOT NULL AND c.occupancy_type IS NOT NULL
                        AND b.occupancy_type != c.occupancy_type THEN 0
                    
                    -- Foundation Type Matching (conditionally enabled):
                    -- Direct comparison of 4-letter HAZUS foundation codes (BASE, PILE, SHAL, SLAB)
                    -- Buildings are preprocessed to 4-letter codes matching lookup tables
                    WHEN {use_foundation} AND b.foundation_type IS NOT NULL AND c.foundation_type IS NOT NULL
                        AND b.foundation_type != c.foundation_type THEN 0
                    
                    -- Story Count Matching (conditionally enabled):
                    -- Check if building story count falls within curve's min/max range
                    -- Example: 2-story building matches curves with story_min=1, story_max=3
                    WHEN {use_stories} AND b.number_stories IS NOT NULL AND c.story_min IS NOT NULL AND c.story_max IS NOT NULL 
                        AND NOT (b.number_stories BETWEEN c.story_min AND c.story_max) THEN 0
                    
                    -- Sqft (Area) Matching (conditionally enabled):
                    -- Check whether the building's area falls within the curve's sqft range.
                    -- A NULL sqft_min means no lower bound; a NULL sqft_max means no upper bound.
                    -- Both NULL → curve applies to any area (wildcard).
                    WHEN {use_sqft} AND b.area IS NOT NULL
                        AND NOT (
                            (c.sqft_min IS NULL OR b.area >= c.sqft_min)
                            AND (c.sqft_max IS NULL OR b.area <= c.sqft_max)
                        ) THEN 0
                    
                    -- Construction Type Matching (conditionally enabled):
                    -- Direct comparison of construction material codes (W=Wood, M=Masonry, C=Concrete, S=Steel, MH=Manufactured Housing)
                    -- Preprocessed from numeric codes in Milliman data, direct field in NSI data
                    WHEN {use_construction} AND b.general_building_type IS NOT NULL 
                        AND b.general_building_type != c.construction_type THEN 0
                    
                    -- Flood Peril Type Matching (conditionally enabled):
                    -- Direct comparison of flood peril type codes (RLS, RLL, RHS, RHL, CHW, CMV, CST)
                    -- Assigned to each building by _assign_flood_peril_type based on velocity/duration
                    WHEN {use_flood_peril_type} AND b.flood_peril_type IS NOT NULL AND c.flood_peril_type IS NOT NULL
                        AND b.flood_peril_type != c.flood_peril_type THEN 0
                    
                    -- If none of the mismatch conditions triggered, it's a valid match
                    ELSE 1
                END AS is_match
            FROM buildings b
            CROSS JOIN xref_structures c
        ),
        
        -- STEP 2: Filter to only valid matches
        -- Remove all building-curve pairs where is_match = 0
        filtered_matches AS (
            SELECT ID, damage_function_id, first_floor_height, ffh_sig
            FROM curve_matches
            WHERE is_match = 1
        ),
        
        -- STEP 3: Calculate match frequencies for weight assignment
        -- Count how many total curves match each building, and how many times each specific curve appears
        -- (Some curves may appear multiple times due to different flood peril types, etc.)
        curve_frequencies AS (
            SELECT 
                ID, damage_function_id, first_floor_height, ffh_sig,
                COUNT(*) OVER (PARTITION BY ID) AS total_matches,                    -- Total curves for this building
                COUNT(*) OVER (PARTITION BY ID, damage_function_id) AS curve_count   -- Times this curve appears
            FROM filtered_matches
        ),
        
        -- STEP 4: Calculate probability weights and deduplicate
        -- Each curve gets weight = (# times it appears) / (total # of curve matches)
        -- This ensures weights sum to 1.0
        unique_scenarios AS (
            SELECT DISTINCT
                ID, damage_function_id, first_floor_height, ffh_sig,
                CAST(curve_count AS DOUBLE) / NULLIF(total_matches, 0) AS weight
            FROM curve_frequencies
        )
        
        -- STEP 5: Final output with renamed columns
        SELECT 
            ID AS building_id,
            damage_function_id,
            first_floor_height,
            ffh_sig,
            weight
        FROM unique_scenarios;
        '''.format(
            use_occupancy=use_occupancy,
            use_foundation=use_foundation,
            use_stories=use_stories,
            use_sqft=use_sqft,
            use_construction=use_construction,
            use_flood_peril_type=use_flood_peril_type
        )
        connection.execute("DROP TABLE IF EXISTS structure_damage_functions")
        connection.execute(structure_query)

        # Content Damage Functions - matches on construction, occupancy, stories, sqft, foundation, and flood peril
        content_query = '''
        CREATE TABLE content_damage_functions AS
        WITH 
        -- STEP 1: Generate all potential building-to-curve matches for contents
        curve_matches AS (
            SELECT 
                b.ID,
                c.damage_function_id,
                
                -- Content matching includes all structure attributes plus flood peril type
                CASE 
                    -- Occupancy Type Matching
                    WHEN {use_occupancy} AND b.occupancy_type IS NOT NULL AND c.occupancy_type IS NOT NULL
                        AND b.occupancy_type != c.occupancy_type THEN 0
                    
                    -- Foundation Type Matching (4-letter HAZUS codes: BASE, PILE, SHAL, SLAB)
                    WHEN {use_foundation} AND b.foundation_type IS NOT NULL AND c.foundation_type IS NOT NULL
                        AND b.foundation_type != c.foundation_type THEN 0
                    
                    -- Story Count Matching
                    WHEN {use_stories} AND b.number_stories IS NOT NULL AND c.story_min IS NOT NULL AND c.story_max IS NOT NULL 
                        AND NOT (b.number_stories BETWEEN c.story_min AND c.story_max) THEN 0
                    
                    -- Construction Type Matching
                    WHEN {use_construction} AND b.general_building_type IS NOT NULL 
                        AND b.general_building_type != c.construction_type THEN 0
                    
                    -- Flood Peril Type Matching (new for contents)
                    WHEN b.flood_peril_type IS NOT NULL AND c.flood_peril_type IS NOT NULL
                        AND b.flood_peril_type != c.flood_peril_type THEN 0
                    
                    -- SQFT Matching (if specified in lookup table)
                    WHEN b.area IS NOT NULL AND c.sqft_min IS NOT NULL AND b.area < c.sqft_min THEN 0
                    WHEN b.area IS NOT NULL AND c.sqft_max IS NOT NULL AND b.area > c.sqft_max THEN 0
                    
                    ELSE 1
                END AS is_match
            FROM buildings b
            CROSS JOIN xref_contents c
        ),
        
        -- STEP 2: Filter to only valid matches
        filtered_matches AS (
            SELECT ID, damage_function_id
            FROM curve_matches
            WHERE is_match = 1
        ),
        
        -- STEP 3: Calculate match frequencies for weight assignment
        curve_frequencies AS (
            SELECT 
                ID, damage_function_id,
                COUNT(*) OVER (PARTITION BY ID) AS total_matches,
                COUNT(*) OVER (PARTITION BY ID, damage_function_id) AS curve_count
            FROM filtered_matches
        ),
        
        -- STEP 4: Calculate probability weights and deduplicate
        unique_scenarios AS (
            SELECT DISTINCT
                ID, damage_function_id,
                CAST(curve_count AS DOUBLE) / NULLIF(total_matches, 0) AS weight
            FROM curve_frequencies
        )
        
        -- STEP 5: Final output
        SELECT 
            ID AS building_id,
            damage_function_id,
            weight
        FROM unique_scenarios;
        '''.format(
            use_occupancy=use_occupancy,
            use_foundation=use_foundation,
            use_stories=use_stories,
            use_construction=use_construction
        )
        connection.execute("DROP TABLE IF EXISTS content_damage_functions")
        connection.execute(content_query)

        # Inventory Damage Functions - simpler matching on occupancy, foundation, and flood peril only
        inventory_query = '''
        CREATE TABLE inventory_damage_functions AS
        WITH 
        -- STEP 1: Generate all potential building-to-curve matches for inventory
        curve_matches AS (
            SELECT 
                b.ID,
                c.damage_function_id,
                
                -- Inventory matching is simpler: occupancy, foundation, flood peril
                CASE 
                    -- Occupancy Type Matching
                    WHEN {use_occupancy} AND b.occupancy_type IS NOT NULL AND c.occupancy_type IS NOT NULL
                        AND b.occupancy_type != c.occupancy_type THEN 0
                    
                    -- Foundation Type Matching (4-letter HAZUS codes: BASE, PILE, SHAL, SLAB)
                    WHEN {use_foundation} AND b.foundation_type IS NOT NULL AND c.foundation_type IS NOT NULL
                        AND b.foundation_type != c.foundation_type THEN 0
                    
                    -- Flood Peril Type Matching
                    WHEN b.flood_peril_type IS NOT NULL AND c.flood_peril_type IS NOT NULL
                        AND b.flood_peril_type != c.flood_peril_type THEN 0
                    
                    ELSE 1
                END AS is_match
            FROM buildings b
            CROSS JOIN xref_inventory c
        ),
        
        -- STEP 2: Filter to only valid matches
        filtered_matches AS (
            SELECT ID, damage_function_id
            FROM curve_matches
            WHERE is_match = 1
        ),
        
        -- STEP 3: Calculate match frequencies for weight assignment
        curve_frequencies AS (
            SELECT 
                ID, damage_function_id,
                COUNT(*) OVER (PARTITION BY ID) AS total_matches,
                COUNT(*) OVER (PARTITION BY ID, damage_function_id) AS curve_count
            FROM filtered_matches
        ),
        
        -- STEP 4: Calculate probability weights and deduplicate
        unique_scenarios AS (
            SELECT DISTINCT
                ID, damage_function_id,
                CAST(curve_count AS DOUBLE) / NULLIF(total_matches, 0) AS weight
            FROM curve_frequencies
        )
        
        -- STEP 5: Final output
        SELECT 
            ID AS building_id,
            damage_function_id,
            weight
        FROM unique_scenarios;
        '''.format(
            use_occupancy=use_occupancy,
            use_foundation=use_foundation
        )
        connection.execute("DROP TABLE IF EXISTS inventory_damage_functions")
        connection.execute(inventory_query)          

    def _gather_missing_functions(self, connection: duckdb.DuckDBPyConnection) -> None:
        """Add damage functions for buildings not matched by _gather_damage_functions.

        Buildings may be unmatched when their ranged attributes (number_stories, area)
        fall outside the min/max bounds defined in xref_structures. This method clamps
        those values to the nearest available bound:
        - Values that are NULL or below the minimum range: use the minimum bound curve
        - Values above the maximum range: use the maximum bound curve

        Matched records are inserted into structure_damage_functions with appropriate
        probability weights. Validation log entries are recorded for each building
        with a clamped attribute.
        """

        use_occupancy = 'occupancy_type' not in self.wildcard_fields
        use_foundation = 'foundation_type' not in self.wildcard_fields
        use_stories = 'number_stories' not in self.wildcard_fields
        use_sqft = 'area' not in self.wildcard_fields
        use_construction = 'general_building_type' not in self.wildcard_fields
        use_flood_peril_type = 'flood_peril_type' not in self.wildcard_fields

        # Build a temp table with clamped matches and clamp reasons so we can
        # insert into both structure_damage_functions and validation_log.
        create_sql = '''
        CREATE OR REPLACE TEMP TABLE _clamped_matches AS
        WITH
        -- Identify buildings with no existing damage function match
        missing_buildings AS (
            SELECT b.*
            FROM buildings b
            LEFT JOIN structure_damage_functions sdf ON b.id = sdf.building_id
            WHERE sdf.building_id IS NULL
        ),

        -- Match missing buildings on non-range attributes only (same attribute
        -- logic as _gather_damage_functions but without story/sqft range checks)
        non_range_candidates AS (
            SELECT
                b.id,
                b.number_stories,
                b.area,
                b.first_floor_height,
                c.damage_function_id,
                c.story_min,
                c.story_max,
                c.sqft_min,
                c.sqft_max
            FROM missing_buildings b
            CROSS JOIN xref_structures c
            WHERE (
                CASE
                    WHEN {use_occupancy} AND b.occupancy_type IS NOT NULL AND c.occupancy_type IS NOT NULL
                        AND b.occupancy_type != c.occupancy_type THEN 0

                    WHEN {use_foundation} AND b.foundation_type IS NOT NULL AND c.foundation_type IS NOT NULL AND
                        CASE
                            WHEN b.foundation_type = 'I' THEN 'PILE'
                            WHEN b.foundation_type = 'B' THEN 'BASE'
                            WHEN b.foundation_type = 'S' THEN 'SLAB'
                            WHEN b.foundation_type = 'P' THEN 'PILE'
                            WHEN b.foundation_type = 'W' THEN 'BASE'
                            WHEN b.foundation_type = 'C' THEN 'SHAL'
                            WHEN b.foundation_type = 'F' THEN 'SHAL'
                            ELSE NULL
                        END != c.foundation_type THEN 0

                    WHEN {use_construction} AND b.general_building_type IS NOT NULL
                        AND b.general_building_type != c.construction_type THEN 0

                    WHEN {use_flood_peril_type} AND b.flood_peril_type IS NOT NULL AND c.flood_peril_type IS NOT NULL
                        AND b.flood_peril_type != c.flood_peril_type THEN 0

                    ELSE 1
                END = 1
            )
        ),

        -- Compute global range bounds across all matching curves per building
        with_bounds AS (
            SELECT
                nrc.*,
                MIN(CASE WHEN story_min IS NOT NULL THEN story_min END) OVER (PARTITION BY id) AS global_story_min,
                MAX(CASE WHEN story_max IS NOT NULL THEN story_max END) OVER (PARTITION BY id) AS global_story_max,
                MIN(CASE WHEN sqft_min IS NOT NULL THEN sqft_min END) OVER (PARTITION BY id) AS global_sqft_min,
                MAX(CASE WHEN sqft_max IS NOT NULL THEN sqft_max END) OVER (PARTITION BY id) AS global_sqft_max
            FROM non_range_candidates nrc
        ),

        -- Calculate effective (clamped) values and clamp reasons
        with_effective AS (
            SELECT
                wb.*,
                -- Effective stories: clamp to [global_story_min, global_story_max]
                CASE
                    WHEN NOT {use_stories} THEN number_stories
                    WHEN global_story_min IS NULL THEN number_stories
                    WHEN number_stories IS NULL OR number_stories < global_story_min THEN global_story_min
                    WHEN number_stories > global_story_max THEN global_story_max
                    ELSE number_stories
                END AS effective_stories,
                -- Effective sqft: clamp to [global_sqft_min, global_sqft_max]
                CASE
                    WHEN NOT {use_sqft} THEN area
                    WHEN global_sqft_min IS NULL THEN area
                    WHEN area IS NULL OR area < global_sqft_min THEN global_sqft_min
                    WHEN area > global_sqft_max THEN global_sqft_max
                    ELSE area
                END AS effective_sqft,
                -- Story clamp reason
                CASE
                    WHEN NOT {use_stories} THEN NULL
                    WHEN global_story_min IS NULL THEN NULL
                    WHEN number_stories IS NULL THEN 'STORIES_NULL_CLAMPED_TO_MIN'
                    WHEN number_stories < global_story_min THEN 'STORIES_BELOW_MIN'
                    WHEN number_stories > global_story_max THEN 'STORIES_ABOVE_MAX'
                    ELSE NULL
                END AS story_clamp,
                -- Sqft clamp reason
                CASE
                    WHEN NOT {use_sqft} THEN NULL
                    WHEN global_sqft_min IS NULL THEN NULL
                    WHEN area IS NULL THEN 'SQFT_NULL_CLAMPED_TO_MIN'
                    WHEN area < global_sqft_min THEN 'SQFT_BELOW_MIN'
                    WHEN area > global_sqft_max THEN 'SQFT_ABOVE_MAX'
                    ELSE NULL
                END AS sqft_clamp
            FROM with_bounds wb
        ),

        -- Filter using effective (clamped) range values
        range_matched AS (
            SELECT *
            FROM with_effective
            WHERE
                (NOT {use_stories} OR story_min IS NULL OR story_max IS NULL
                 OR effective_stories BETWEEN story_min AND story_max)
                AND (NOT {use_sqft}
                     OR (sqft_min IS NULL OR effective_sqft >= sqft_min)
                        AND (sqft_max IS NULL OR effective_sqft <= sqft_max))
        ),

        -- Calculate match frequencies for weight assignment
        frequencies AS (
            SELECT
                id, damage_function_id, first_floor_height,
                0 AS ffh_sig,
                number_stories, area,
                global_story_min, global_story_max,
                global_sqft_min, global_sqft_max,
                story_clamp, sqft_clamp,
                COUNT(*) OVER (PARTITION BY id) AS total_matches,
                COUNT(*) OVER (PARTITION BY id, damage_function_id) AS curve_count
            FROM range_matched
        )

        SELECT DISTINCT
            id AS building_id,
            damage_function_id,
            first_floor_height,
            ffh_sig,
            CAST(curve_count AS DOUBLE) / NULLIF(total_matches, 0) AS weight,
            number_stories, area,
            global_story_min, global_story_max,
            global_sqft_min, global_sqft_max,
            story_clamp, sqft_clamp
        FROM frequencies;
        '''.format(
            use_occupancy=use_occupancy,
            use_foundation=use_foundation,
            use_stories=use_stories,
            use_sqft=use_sqft,
            use_construction=use_construction,
            use_flood_peril_type=use_flood_peril_type
        )

        connection.execute(create_sql)

        # Insert clamped matches into structure_damage_functions
        connection.execute('''
            INSERT INTO structure_damage_functions
                (building_id, damage_function_id, first_floor_height, ffh_sig, weight)
            SELECT building_id, damage_function_id, first_floor_height, ffh_sig, weight
            FROM _clamped_matches
        ''')

        # Log validation entries for story clamping
        connection.execute('''
            INSERT INTO validation_log
                (building_id, table_name, source, rule, message, severity)
            SELECT DISTINCT
                building_id,
                'structure_damage_functions',
                'gather_missing_functions',
                story_clamp,
                CASE story_clamp
                    WHEN 'STORIES_NULL_CLAMPED_TO_MIN'
                        THEN 'Building has no story count; damage function matched using minimum story range (' || global_story_min || ')'
                    WHEN 'STORIES_BELOW_MIN'
                        THEN 'Building story count (' || number_stories || ') below available curve range; clamped to minimum (' || global_story_min || ')'
                    WHEN 'STORIES_ABOVE_MAX'
                        THEN 'Building story count (' || number_stories || ') above available curve range; clamped to maximum (' || global_story_max || ')'
                END,
                'WARNING'
            FROM _clamped_matches
            WHERE story_clamp IS NOT NULL
        ''')

        # Log validation entries for sqft clamping
        connection.execute('''
            INSERT INTO validation_log
                (building_id, table_name, source, rule, message, severity)
            SELECT DISTINCT
                building_id,
                'structure_damage_functions',
                'gather_missing_functions',
                sqft_clamp,
                CASE sqft_clamp
                    WHEN 'SQFT_NULL_CLAMPED_TO_MIN'
                        THEN 'Building has no area; damage function matched using minimum sqft range (' || global_sqft_min || ')'
                    WHEN 'SQFT_BELOW_MIN'
                        THEN 'Building area (' || CAST(ROUND(area, 0) AS INTEGER) || ') below available curve sqft range; clamped to minimum (' || global_sqft_min || ')'
                    WHEN 'SQFT_ABOVE_MAX'
                        THEN 'Building area (' || CAST(ROUND(area, 0) AS INTEGER) || ') above available curve sqft range; clamped to maximum (' || global_sqft_max || ')'
                END,
                'WARNING'
            FROM _clamped_matches
            WHERE sqft_clamp IS NOT NULL
        ''')

        # Cleanup
        connection.execute("DROP TABLE IF EXISTS _clamped_matches")

    def _compute_damage_function_statistics(self, connection: duckdb.DuckDBPyConnection) -> None:
        # Compute the mean and std. deviation of the damage functions.

        sql_statement = '''
            CREATE OR REPLACE TABLE damage_function_statistics AS

            WITH 
            -- 1. Unpivot DDF Structure
            ddf_points AS (
                SELECT 
                    ddf_id,
                    CAST(REPLACE(REPLACE(REPLACE(variable_name, 'depth_', ''), 'm', '-'), '_', '.') AS DOUBLE) AS depth_ft,
                    value_column as value
                FROM ddf_structure 
                UNPIVOT EXCLUDE NULLS (
                    value_column FOR variable_name IN (COLUMNS('^depth_'))
                )
            ),

            -- 2. Create Interpolation Segments
            ddf_segments AS (
                SELECT 
                    ddf_id,
                    depth_ft as x1,
                    value as y1,
                    LEAD(depth_ft) OVER (PARTITION BY ddf_id ORDER BY depth_ft) as x2,
                    LEAD(value) OVER (PARTITION BY ddf_id ORDER BY depth_ft) as y2
                FROM ddf_points
            ),

            -- 3. Generate Hazard Evaluation Points (With Tagging)
            hazard_points AS (
                SELECT h.id, h.return_period, sdf.damage_function_id as ddf_id, h.depth - sdf.first_floor_height as eval_depth, 'mean' as point_type
                FROM hazard h JOIN structure_damage_functions sdf ON h.ID = sdf.building_id
                UNION ALL
                SELECT h.id, h.return_period, sdf.damage_function_id as ddf_id, h.depth + h.std_dev - sdf.first_floor_height as eval_depth, 'max' as point_type
                FROM hazard h JOIN structure_damage_functions sdf ON h.ID = sdf.building_id
                UNION ALL
                SELECT h.id, h.return_period, sdf.damage_function_id as ddf_id, h.depth - h.std_dev - sdf.first_floor_height as eval_depth, 'min' as point_type
                FROM hazard h JOIN structure_damage_functions sdf ON h.ID = sdf.building_id
            ),

            -- 4. Perform Linear Interpolation
            interpolated_results AS (
                SELECT 
                    hp.id,
                    hp.return_period,
                    hp.point_type,
                    CASE 
                        WHEN ds.x1 IS NULL THEN 0 
                        WHEN ds.x2 IS NULL THEN ds.y1
                        ELSE ds.y1 + (hp.eval_depth - ds.x1) * (ds.y2 - ds.y1) / (ds.x2 - ds.x1)
                    END as calc_damage
                FROM hazard_points hp
                ASOF LEFT JOIN ddf_segments ds 
                    ON hp.ddf_id = ds.ddf_id AND hp.eval_depth >= ds.x1
            ),

            -- 5. Pivot Statistics
            pivoted_stats AS (
                SELECT 
                    id as building_id,
                    return_period,
                    MAX(CASE WHEN point_type = 'mean' THEN calc_damage END) as d_mean,
                    MAX(CASE WHEN point_type = 'min'  THEN calc_damage END) as d_min,
                    MAX(CASE WHEN point_type = 'max'  THEN calc_damage END) as d_max
                FROM interpolated_results
                GROUP BY id, return_period
            ),

            -- 6. Apply Triangular Distribution Logic
            triangular_calc AS (
                SELECT 
                    building_id,
                    return_period,
                    d_mean,
                    d_min,
                    d_max,
                    -- Calculate Mode: (3 * Mean) - Min - Max
                    -- We clamp it between Min and Max to ensure the math doesn't break if skew is extreme
                    GREATEST(d_min, LEAST(d_max, (3 * d_mean) - d_min - d_max)) as mode_clamped
                FROM pivoted_stats
            )

            -- 7. Final Output
            SELECT 
                building_id,
                return_period,
                d_mean as damage_percent,
                d_min,
                d_max,

                -- New Column: The "Peak" of the distribution
                mode_clamped as d_mode,
                -- 1. Hinge Corrected Mean
                -- Corrects for the asymmetric slopes pulling the average down
                d_mean + ( (d_min + d_max - 2 * d_mean) * (1.0 / SQRT(2 * PI())) ) as damage_percent_mean,

                ABS(d_max - d_min) / 2.0 as damage_percent_std,
                -- Standard Deviation (Square root of the Variance)
                SQRT(ABS(
                    (POWER(d_min, 2) + POWER(d_max, 2) + POWER(mode_clamped, 2) 
                    - (d_min * d_max) 
                    - (d_min * mode_clamped) 
                    - (d_max * mode_clamped)) / 18
                )) as triangular_std_dev,
                NULLIF(d_max - d_min, 0) / 4 AS range_std_dev
            FROM triangular_calc;
        '''
        connection.execute(sql_statement)

    def _compute_content_damage_function_statistics(self, connection: duckdb.DuckDBPyConnection) -> None:
        """Compute damage percentages for content using content damage functions.

        Mirrors _compute_damage_function_statistics but uses content_damage_functions
        and ddf_contents (ft-style depth columns). Depth is adjusted by first_floor_height
        from the buildings table, consistent with the structure damage computation.

        If ddf_contents is not loaded (e.g. test fixtures that patch
        _create_vulnerability_tables), an empty statistics table is created so
        downstream SQL can still run without errors.
        """
        table_exists = connection.execute(
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = 'ddf_contents'"
        ).fetchone()[0]

        if not table_exists:
            connection.execute("""
                CREATE OR REPLACE TABLE content_damage_function_statistics (
                    building_id INTEGER, return_period INTEGER,
                    damage_percent DOUBLE, d_min DOUBLE, d_max DOUBLE,
                    d_mode DOUBLE, damage_percent_mean DOUBLE, damage_percent_std DOUBLE
                )
            """)
            return

        sql_statement = '''
            CREATE OR REPLACE TABLE content_damage_function_statistics AS

            WITH
            -- 1. Unpivot Content DDF (ft-style columns: ft12m, ft0_5, ft01, ...)
            ddf_points AS (
                SELECT
                    ddf_id,
                    CASE WHEN variable_name LIKE '%m'
                        THEN -CAST(REPLACE(REPLACE(REPLACE(variable_name, 'ft', ''), '_', '.'), 'm', '') AS DOUBLE)
                        ELSE  CAST(REPLACE(REPLACE(variable_name, 'ft', ''), '_', '.') AS DOUBLE)
                    END AS depth_ft,
                    value_column AS value
                FROM ddf_contents
                UNPIVOT EXCLUDE NULLS (
                    value_column FOR variable_name IN (COLUMNS('^ft'))
                )
            ),

            -- 2. Create Interpolation Segments
            ddf_segments AS (
                SELECT
                    ddf_id,
                    depth_ft AS x1,
                    value AS y1,
                    LEAD(depth_ft) OVER (PARTITION BY ddf_id ORDER BY depth_ft) AS x2,
                    LEAD(value)    OVER (PARTITION BY ddf_id ORDER BY depth_ft) AS y2
                FROM ddf_points
            ),

            -- 3. Generate Hazard Evaluation Points (depth - first_floor_height, same as structures)
            hazard_points AS (
                SELECT h.id, h.return_period, cdf.damage_function_id AS ddf_id,
                       h.depth - COALESCE(b.first_floor_height, 0) AS eval_depth, 'mean' AS point_type
                FROM hazard h
                JOIN content_damage_functions cdf ON h.ID = cdf.building_id
                JOIN buildings b ON h.ID = b.id
                UNION ALL
                SELECT h.id, h.return_period, cdf.damage_function_id AS ddf_id,
                       h.depth + h.std_dev - COALESCE(b.first_floor_height, 0) AS eval_depth, 'max' AS point_type
                FROM hazard h
                JOIN content_damage_functions cdf ON h.ID = cdf.building_id
                JOIN buildings b ON h.ID = b.id
                UNION ALL
                SELECT h.id, h.return_period, cdf.damage_function_id AS ddf_id,
                       h.depth - h.std_dev - COALESCE(b.first_floor_height, 0) AS eval_depth, 'min' AS point_type
                FROM hazard h
                JOIN content_damage_functions cdf ON h.ID = cdf.building_id
                JOIN buildings b ON h.ID = b.id
            ),

            -- 4. Perform Linear Interpolation
            interpolated_results AS (
                SELECT
                    hp.id,
                    hp.return_period,
                    hp.point_type,
                    CASE
                        WHEN ds.x1 IS NULL THEN 0
                        WHEN ds.x2 IS NULL THEN ds.y1
                        ELSE ds.y1 + (hp.eval_depth - ds.x1) * (ds.y2 - ds.y1) / (ds.x2 - ds.x1)
                    END AS calc_damage
                FROM hazard_points hp
                ASOF LEFT JOIN ddf_segments ds
                    ON hp.ddf_id = ds.ddf_id AND hp.eval_depth >= ds.x1
            ),

            -- 5. Pivot Statistics
            pivoted_stats AS (
                SELECT
                    id AS building_id,
                    return_period,
                    MAX(CASE WHEN point_type = 'mean' THEN calc_damage END) AS d_mean,
                    MAX(CASE WHEN point_type = 'min'  THEN calc_damage END) AS d_min,
                    MAX(CASE WHEN point_type = 'max'  THEN calc_damage END) AS d_max
                FROM interpolated_results
                GROUP BY id, return_period
            ),

            -- 6. Apply Triangular Distribution Logic
            triangular_calc AS (
                SELECT
                    building_id,
                    return_period,
                    d_mean,
                    d_min,
                    d_max,
                    GREATEST(d_min, LEAST(d_max, (3 * d_mean) - d_min - d_max)) AS mode_clamped
                FROM pivoted_stats
            )

            -- 7. Final Output
            SELECT
                building_id,
                return_period,
                d_mean AS damage_percent,
                d_min,
                d_max,
                mode_clamped AS d_mode,
                d_mean + ((d_min + d_max - 2 * d_mean) * (1.0 / SQRT(2 * PI()))) AS damage_percent_mean,
                ABS(d_max - d_min) / 2.0 AS damage_percent_std
            FROM triangular_calc;
        '''
        connection.execute(sql_statement)

    def _compute_inventory_damage_function_statistics(self, connection: duckdb.DuckDBPyConnection) -> None:
        """Compute damage percentages for inventory using inventory damage functions.

        Mirrors _compute_content_damage_function_statistics but uses inventory_damage_functions
        and ddf_inventory. Depth is adjusted by first_floor_height from the buildings table.

        If ddf_inventory is not loaded, an empty statistics table is created so
        downstream SQL can still run without errors.
        """
        table_exists = connection.execute(
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = 'ddf_inventory'"
        ).fetchone()[0]

        if not table_exists:
            connection.execute("""
                CREATE OR REPLACE TABLE inventory_damage_function_statistics (
                    building_id INTEGER, return_period INTEGER,
                    damage_percent DOUBLE, d_min DOUBLE, d_max DOUBLE,
                    d_mode DOUBLE, damage_percent_mean DOUBLE, damage_percent_std DOUBLE
                )
            """)
            return

        sql_statement = '''
            CREATE OR REPLACE TABLE inventory_damage_function_statistics AS

            WITH
            -- 1. Unpivot Inventory DDF (ft-style columns)
            ddf_points AS (
                SELECT
                    ddf_id,
                    CASE WHEN variable_name LIKE '%m'
                        THEN -CAST(REPLACE(REPLACE(REPLACE(variable_name, 'ft', ''), '_', '.'), 'm', '') AS DOUBLE)
                        ELSE  CAST(REPLACE(REPLACE(variable_name, 'ft', ''), '_', '.') AS DOUBLE)
                    END AS depth_ft,
                    value_column AS value
                FROM ddf_inventory
                UNPIVOT EXCLUDE NULLS (
                    value_column FOR variable_name IN (COLUMNS('^ft'))
                )
            ),

            -- 2. Create Interpolation Segments
            ddf_segments AS (
                SELECT
                    ddf_id,
                    depth_ft AS x1,
                    value AS y1,
                    LEAD(depth_ft) OVER (PARTITION BY ddf_id ORDER BY depth_ft) AS x2,
                    LEAD(value)    OVER (PARTITION BY ddf_id ORDER BY depth_ft) AS y2
                FROM ddf_points
            ),

            -- 3. Generate Hazard Evaluation Points (depth - first_floor_height)
            hazard_points AS (
                SELECT h.id, h.return_period, idf.damage_function_id AS ddf_id,
                       h.depth - COALESCE(b.first_floor_height, 0) AS eval_depth, 'mean' AS point_type
                FROM hazard h
                JOIN inventory_damage_functions idf ON h.ID = idf.building_id
                JOIN buildings b ON h.ID = b.id
                UNION ALL
                SELECT h.id, h.return_period, idf.damage_function_id AS ddf_id,
                       h.depth + h.std_dev - COALESCE(b.first_floor_height, 0) AS eval_depth, 'max' AS point_type
                FROM hazard h
                JOIN inventory_damage_functions idf ON h.ID = idf.building_id
                JOIN buildings b ON h.ID = b.id
                UNION ALL
                SELECT h.id, h.return_period, idf.damage_function_id AS ddf_id,
                       h.depth - h.std_dev - COALESCE(b.first_floor_height, 0) AS eval_depth, 'min' AS point_type
                FROM hazard h
                JOIN inventory_damage_functions idf ON h.ID = idf.building_id
                JOIN buildings b ON h.ID = b.id
            ),

            -- 4. Perform Linear Interpolation
            interpolated_results AS (
                SELECT
                    hp.id,
                    hp.return_period,
                    hp.point_type,
                    CASE
                        WHEN ds.x1 IS NULL THEN 0
                        WHEN ds.x2 IS NULL THEN ds.y1
                        ELSE ds.y1 + (hp.eval_depth - ds.x1) * (ds.y2 - ds.y1) / (ds.x2 - ds.x1)
                    END AS calc_damage
                FROM hazard_points hp
                ASOF LEFT JOIN ddf_segments ds
                    ON hp.ddf_id = ds.ddf_id AND hp.eval_depth >= ds.x1
            ),

            -- 5. Pivot Statistics
            pivoted_stats AS (
                SELECT
                    id AS building_id,
                    return_period,
                    MAX(CASE WHEN point_type = 'mean' THEN calc_damage END) AS d_mean,
                    MAX(CASE WHEN point_type = 'min'  THEN calc_damage END) AS d_min,
                    MAX(CASE WHEN point_type = 'max'  THEN calc_damage END) AS d_max
                FROM interpolated_results
                GROUP BY id, return_period
            ),

            -- 6. Apply Triangular Distribution Logic
            triangular_calc AS (
                SELECT
                    building_id,
                    return_period,
                    d_mean,
                    d_min,
                    d_max,
                    GREATEST(d_min, LEAST(d_max, (3 * d_mean) - d_min - d_max)) AS mode_clamped
                FROM pivoted_stats
            )

            -- 7. Final Output
            SELECT
                building_id,
                return_period,
                d_mean AS damage_percent,
                d_min,
                d_max,
                mode_clamped AS d_mode,
                d_mean + ((d_min + d_max - 2 * d_mean) * (1.0 / SQRT(2 * PI()))) AS damage_percent_mean,
                ABS(d_max - d_min) / 2.0 AS damage_percent_std
            FROM triangular_calc;
        '''
        connection.execute(sql_statement)

    def _calculate_losses(self, connection: duckdb.DuckDBPyConnection) -> None:
        """Compute building, content, inventory, and total losses per building per return period.

        Building loss columns (loss_*) are unchanged from the original computation.
        Content loss (content_loss_*), inventory loss (inventory_loss_*), and
        total loss (total_loss_*) are added alongside them.

        Inventory cost uses the provided inventory_value column when available,
        falling back to area * GrossSales * (BusinessInv / 100) from econ_inc_parms.
        """
        # Ensure econ_inc_parms exists (may be absent when _create_vulnerability_tables is patched in tests)
        econ_exists = connection.execute(
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = 'econ_inc_parms'"
        ).fetchone()[0]
        if not econ_exists:
            connection.execute("""
                CREATE TABLE econ_inc_parms (Occupancy VARCHAR, GrossSales DOUBLE, BusinessInv DOUBLE)
            """)

        col_names = {
            row[0]
            for row in connection.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'buildings'"
            ).fetchall()
        }
        if "inventory_value" in col_names:
            inv_cost_expr = "COALESCE(b.inventory_value, b.area * e.GrossSales * (e.BusinessInv / 100.0))"
        else:
            inv_cost_expr = "b.area * e.GrossSales * (e.BusinessInv / 100.0)"

        sql_statement = f'''
            CREATE OR REPLACE TABLE losses AS
            WITH inv_cost_cte AS (
                SELECT
                    b.id,
                    {inv_cost_expr} AS inventory_cost
                FROM buildings b
                LEFT JOIN econ_inc_parms e ON TRIM(b.occupancy_type) = TRIM(e.Occupancy)
            )
            SELECT
                b.ID,
                d.return_period,

                -- Building losses (unchanged)
                ROUND(b.building_cost * (d.d_min / 100.0), 2)            AS loss_min,
                ROUND(b.building_cost * (d.d_mode / 100.0), 2)           AS loss_mode_clamped,
                ROUND(b.building_cost * (d.damage_percent / 100.0), 2)   AS loss_mean,
                ROUND(b.building_cost * (d.damage_percent_mean / 100.0), 2) AS loss_mean_adjusted,
                ROUND(b.building_cost * (d.damage_percent_std / 100.0), 2)  AS loss_std,
                ROUND(b.building_cost * (d.d_max / 100.0), 2)            AS loss_max,

                -- Content losses (NULL when no content damage function matched or no content_cost)
                ROUND(b.content_cost * (cd.d_min / 100.0), 2)            AS content_loss_min,
                ROUND(b.content_cost * (cd.damage_percent / 100.0), 2)   AS content_loss_mean,
                ROUND(b.content_cost * (cd.d_max / 100.0), 2)            AS content_loss_max,

                -- Inventory losses (NULL when no inventory damage function matched or no inventory_cost)
                ROUND(ic.inventory_cost * (invd.d_min / 100.0), 2)       AS inventory_loss_min,
                ROUND(ic.inventory_cost * (invd.damage_percent / 100.0), 2) AS inventory_loss_mean,
                ROUND(ic.inventory_cost * (invd.d_max / 100.0), 2)       AS inventory_loss_max,

                -- Total losses (building + content + inventory; NULLs treated as 0)
                ROUND(
                    COALESCE(b.building_cost * (d.d_min / 100.0), 0) +
                    COALESCE(b.content_cost  * (cd.d_min  / 100.0), 0) +
                    COALESCE(ic.inventory_cost * (invd.d_min / 100.0), 0),
                    2
                ) AS total_loss_min,
                ROUND(
                    COALESCE(b.building_cost * (d.damage_percent / 100.0), 0) +
                    COALESCE(b.content_cost  * (cd.damage_percent / 100.0), 0) +
                    COALESCE(ic.inventory_cost * (invd.damage_percent / 100.0), 0),
                    2
                ) AS total_loss_mean,
                ROUND(
                    COALESCE(b.building_cost * (d.d_max / 100.0), 0) +
                    COALESCE(b.content_cost  * (cd.d_max  / 100.0), 0) +
                    COALESCE(ic.inventory_cost * (invd.d_max / 100.0), 0),
                    2
                ) AS total_loss_max

            FROM buildings b
            JOIN damage_function_statistics d
                ON b.ID = d.building_id
            LEFT JOIN content_damage_function_statistics cd
                ON b.ID = cd.building_id AND d.return_period = cd.return_period
            LEFT JOIN inventory_damage_function_statistics invd
                ON b.ID = invd.building_id AND d.return_period = invd.return_period
            LEFT JOIN inv_cost_cte ic
                ON b.ID = ic.id
        '''

        connection.execute(sql_statement)

    def _calculate_aal(self, connection: duckdb.DuckDBPyConnection) -> None:
        """Calculate AAL using the trapezoidal rule for building, content, inventory, and total losses.

        Produces BAAL (building), CAAL (content), IAAL (inventory), TAAL (total), each with
        min/mean/max uncertainty columns, plus loss-ratio-per-$1M columns baalr/caalr/iaalr/taalr.
        """
        all_rps = self.raster_collection.return_periods()
        all_rps_literal = str(all_rps)

        # Ensure econ_inc_parms exists for the inventory cost join in the ratio calculation
        econ_exists = connection.execute(
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = 'econ_inc_parms'"
        ).fetchone()[0]
        if not econ_exists:
            connection.execute("""
                CREATE TABLE econ_inc_parms (Occupancy VARCHAR, GrossSales DOUBLE, BusinessInv DOUBLE)
            """)

        col_names = {
            row[0]
            for row in connection.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'buildings'"
            ).fetchall()
        }
        if "inventory_value" in col_names:
            inv_cost_expr = "COALESCE(b.inventory_value, b.area * e.GrossSales * (e.BusinessInv / 100.0))"
        else:
            inv_cost_expr = "b.area * e.GrossSales * (e.BusinessInv / 100.0)"

        sql_statement = f'''
            CREATE OR REPLACE TABLE aal_losses AS

            -- 0. Define Global Toggles
            WITH settings AS (
                -- 0 = Non-Truncated (Hazus default): Averages $0 modeled losses with the next period.
                -- 1 = Truncated (GoConsequences): Excludes $0 modeled loss periods from the summation entirely.
                SELECT {self.aal_truncation} AS truncation_option
            ),

            -- 0b. Full return period list from RasterCollection (all RPs, including those with no losses)
            global_rp_list AS (
                SELECT UNNEST({all_rps_literal}::INT[]) AS rp_val
            ),

            -- 1. Base Probabilities — carry all four loss types
            probabilities AS (
                SELECT
                    ID,
                    1.0 / return_period                              AS prob,
                    loss_min,
                    loss_mean,
                    loss_std,
                    loss_max,
                    COALESCE(content_loss_min,       0)             AS content_loss_min,
                    COALESCE(content_loss_mean,      0)             AS content_loss_mean,
                    COALESCE(content_loss_max,       0)             AS content_loss_max,
                    COALESCE(inventory_loss_min,     0)             AS inventory_loss_min,
                    COALESCE(inventory_loss_mean,    0)             AS inventory_loss_mean,
                    COALESCE(inventory_loss_max,     0)             AS inventory_loss_max,
                    total_loss_min,
                    total_loss_mean,
                    total_loss_max
                FROM losses
            ),

            -- 1b. Non-truncated zero anchor
            next_lower_zero AS (
                SELECT
                    l.ID,
                    1.0 / MAX(g.rp_val) AS prob,
                    0.0 AS loss_min,       0.0 AS loss_mean,       0.0 AS loss_std,       0.0 AS loss_max,
                    0.0 AS content_loss_min,   0.0 AS content_loss_mean,   0.0 AS content_loss_max,
                    0.0 AS inventory_loss_min, 0.0 AS inventory_loss_mean, 0.0 AS inventory_loss_max,
                    0.0 AS total_loss_min, 0.0 AS total_loss_mean, 0.0 AS total_loss_max
                FROM (SELECT ID, MIN(return_period) AS min_rp FROM losses GROUP BY ID) l
                CROSS JOIN global_rp_list g
                WHERE g.rp_val < l.min_rp
                GROUP BY l.ID
                HAVING MAX(g.rp_val) IS NOT NULL
            ),

            -- 2. Add Anchor Points to close the curve at P=1 and P=0
            anchored_points AS (
                SELECT * FROM probabilities

                UNION ALL

                -- Anchor: 1-year return (P=1.0) — zero loss
                SELECT DISTINCT
                    ID, 1.0 AS prob,
                    0.0, 0.0, 0.0, 0.0,
                    0.0, 0.0, 0.0,
                    0.0, 0.0, 0.0,
                    0.0, 0.0, 0.0
                FROM probabilities

                UNION ALL

                -- Anchor: Infinite return (P=0.0) — carry forward highest modeled loss
                SELECT
                    ID, 0.0 AS prob,
                    FIRST_VALUE(loss_min)            OVER (PARTITION BY ID ORDER BY prob ASC),
                    FIRST_VALUE(loss_mean)           OVER (PARTITION BY ID ORDER BY prob ASC),
                    FIRST_VALUE(loss_std)            OVER (PARTITION BY ID ORDER BY prob ASC),
                    FIRST_VALUE(loss_max)            OVER (PARTITION BY ID ORDER BY prob ASC),
                    FIRST_VALUE(content_loss_min)    OVER (PARTITION BY ID ORDER BY prob ASC),
                    FIRST_VALUE(content_loss_mean)   OVER (PARTITION BY ID ORDER BY prob ASC),
                    FIRST_VALUE(content_loss_max)    OVER (PARTITION BY ID ORDER BY prob ASC),
                    FIRST_VALUE(inventory_loss_min)  OVER (PARTITION BY ID ORDER BY prob ASC),
                    FIRST_VALUE(inventory_loss_mean) OVER (PARTITION BY ID ORDER BY prob ASC),
                    FIRST_VALUE(inventory_loss_max)  OVER (PARTITION BY ID ORDER BY prob ASC),
                    FIRST_VALUE(total_loss_min)      OVER (PARTITION BY ID ORDER BY prob ASC),
                    FIRST_VALUE(total_loss_mean)     OVER (PARTITION BY ID ORDER BY prob ASC),
                    FIRST_VALUE(total_loss_max)      OVER (PARTITION BY ID ORDER BY prob ASC)
                FROM probabilities

                UNION ALL

                -- Non-truncated: add $0 at the next lower RP to properly bound the trapezoid
                SELECT
                    nlz.ID, nlz.prob,
                    nlz.loss_min, nlz.loss_mean, nlz.loss_std, nlz.loss_max,
                    nlz.content_loss_min, nlz.content_loss_mean, nlz.content_loss_max,
                    nlz.inventory_loss_min, nlz.inventory_loss_mean, nlz.inventory_loss_max,
                    nlz.total_loss_min, nlz.total_loss_mean, nlz.total_loss_max
                FROM next_lower_zero nlz
                CROSS JOIN settings
                WHERE settings.truncation_option = 0
            ),

            -- 3. Create Trapezoidal Segments
            segments AS (
                SELECT
                    ID,
                    prob              AS p_start,
                    loss_min          AS lmin_start,
                    loss_mean         AS l_start,
                    loss_std          AS s_start,
                    loss_max          AS lmax_start,
                    content_loss_min  AS cmin_start,
                    content_loss_mean AS c_start,
                    content_loss_max  AS cmax_start,
                    inventory_loss_min  AS imin_start,
                    inventory_loss_mean AS i_start,
                    inventory_loss_max  AS imax_start,
                    total_loss_min    AS tmin_start,
                    total_loss_mean   AS t_start,
                    total_loss_max    AS tmax_start,
                    LEAD(prob)              OVER (PARTITION BY ID ORDER BY prob DESC) AS p_end,
                    LEAD(loss_min)          OVER (PARTITION BY ID ORDER BY prob DESC) AS lmin_end,
                    LEAD(loss_mean)         OVER (PARTITION BY ID ORDER BY prob DESC) AS l_end,
                    LEAD(loss_std)          OVER (PARTITION BY ID ORDER BY prob DESC) AS s_end,
                    LEAD(loss_max)          OVER (PARTITION BY ID ORDER BY prob DESC) AS lmax_end,
                    LEAD(content_loss_min)  OVER (PARTITION BY ID ORDER BY prob DESC) AS cmin_end,
                    LEAD(content_loss_mean) OVER (PARTITION BY ID ORDER BY prob DESC) AS c_end,
                    LEAD(content_loss_max)  OVER (PARTITION BY ID ORDER BY prob DESC) AS cmax_end,
                    LEAD(inventory_loss_min)  OVER (PARTITION BY ID ORDER BY prob DESC) AS imin_end,
                    LEAD(inventory_loss_mean) OVER (PARTITION BY ID ORDER BY prob DESC) AS i_end,
                    LEAD(inventory_loss_max)  OVER (PARTITION BY ID ORDER BY prob DESC) AS imax_end,
                    LEAD(total_loss_min)    OVER (PARTITION BY ID ORDER BY prob DESC) AS tmin_end,
                    LEAD(total_loss_mean)   OVER (PARTITION BY ID ORDER BY prob DESC) AS t_end,
                    LEAD(total_loss_max)    OVER (PARTITION BY ID ORDER BY prob DESC) AS tmax_end
                FROM (SELECT DISTINCT * FROM anchored_points)
            ),

            -- 4. Calculate Area of Each Segment
            segment_areas AS (
                SELECT
                    s.ID,

                    -- BUILDING MIN
                    CASE
                        WHEN s.p_start = 1.0 THEN 0.0
                        WHEN set.truncation_option = 1 AND s.lmin_start = 0 THEN 0.0
                        ELSE ((s.lmin_start + s.lmin_end) / 2.0) * (s.p_start - s.p_end)
                    END AS baal_contribution_min,

                    -- BUILDING MEAN
                    CASE
                        WHEN s.p_start = 1.0 THEN 0.0
                        WHEN set.truncation_option = 1 AND s.l_start = 0 THEN 0.0
                        ELSE ((s.l_start + s.l_end) / 2.0) * (s.p_start - s.p_end)
                    END AS baal_contribution_mean,

                    -- BUILDING STD
                    CASE
                        WHEN s.p_start = 1.0 THEN 0.0
                        WHEN set.truncation_option = 1 AND s.s_start = 0 THEN 0.0
                        ELSE ((s.s_start + s.s_end) / 2.0) * (s.p_start - s.p_end)
                    END AS baal_contribution_std,

                    -- BUILDING MAX
                    CASE
                        WHEN s.p_start = 1.0 THEN 0.0
                        WHEN set.truncation_option = 1 AND s.lmax_start = 0 THEN 0.0
                        ELSE ((s.lmax_start + s.lmax_end) / 2.0) * (s.p_start - s.p_end)
                    END AS baal_contribution_max,

                    -- CONTENT MIN
                    CASE
                        WHEN s.p_start = 1.0 THEN 0.0
                        WHEN set.truncation_option = 1 AND s.cmin_start = 0 THEN 0.0
                        ELSE ((s.cmin_start + s.cmin_end) / 2.0) * (s.p_start - s.p_end)
                    END AS caal_contribution_min,

                    -- CONTENT MEAN
                    CASE
                        WHEN s.p_start = 1.0 THEN 0.0
                        WHEN set.truncation_option = 1 AND s.c_start = 0 THEN 0.0
                        ELSE ((s.c_start + s.c_end) / 2.0) * (s.p_start - s.p_end)
                    END AS caal_contribution_mean,

                    -- CONTENT MAX
                    CASE
                        WHEN s.p_start = 1.0 THEN 0.0
                        WHEN set.truncation_option = 1 AND s.cmax_start = 0 THEN 0.0
                        ELSE ((s.cmax_start + s.cmax_end) / 2.0) * (s.p_start - s.p_end)
                    END AS caal_contribution_max,

                    -- INVENTORY MIN
                    CASE
                        WHEN s.p_start = 1.0 THEN 0.0
                        WHEN set.truncation_option = 1 AND s.imin_start = 0 THEN 0.0
                        ELSE ((s.imin_start + s.imin_end) / 2.0) * (s.p_start - s.p_end)
                    END AS iaal_contribution_min,

                    -- INVENTORY MEAN
                    CASE
                        WHEN s.p_start = 1.0 THEN 0.0
                        WHEN set.truncation_option = 1 AND s.i_start = 0 THEN 0.0
                        ELSE ((s.i_start + s.i_end) / 2.0) * (s.p_start - s.p_end)
                    END AS iaal_contribution_mean,

                    -- INVENTORY MAX
                    CASE
                        WHEN s.p_start = 1.0 THEN 0.0
                        WHEN set.truncation_option = 1 AND s.imax_start = 0 THEN 0.0
                        ELSE ((s.imax_start + s.imax_end) / 2.0) * (s.p_start - s.p_end)
                    END AS iaal_contribution_max,

                    -- TOTAL MIN
                    CASE
                        WHEN s.p_start = 1.0 THEN 0.0
                        WHEN set.truncation_option = 1 AND s.tmin_start = 0 THEN 0.0
                        ELSE ((s.tmin_start + s.tmin_end) / 2.0) * (s.p_start - s.p_end)
                    END AS taal_contribution_min,

                    -- TOTAL MEAN
                    CASE
                        WHEN s.p_start = 1.0 THEN 0.0
                        WHEN set.truncation_option = 1 AND s.t_start = 0 THEN 0.0
                        ELSE ((s.t_start + s.t_end) / 2.0) * (s.p_start - s.p_end)
                    END AS taal_contribution_mean,

                    -- TOTAL MAX
                    CASE
                        WHEN s.p_start = 1.0 THEN 0.0
                        WHEN set.truncation_option = 1 AND s.tmax_start = 0 THEN 0.0
                        ELSE ((s.tmax_start + s.tmax_end) / 2.0) * (s.p_start - s.p_end)
                    END AS taal_contribution_max

                FROM segments s
                CROSS JOIN settings set
                WHERE s.p_end IS NOT NULL
            ),

            -- 5. Aggregate Contributions per Building
            aggregated AS (
                SELECT
                    ID,
                    SUM(baal_contribution_min)  AS baal_min,
                    SUM(baal_contribution_mean) AS baal_mean,
                    SUM(baal_contribution_std)  AS baal_std,
                    SUM(baal_contribution_max)  AS baal_max,
                    SUM(caal_contribution_min)  AS caal_min,
                    SUM(caal_contribution_mean) AS caal_mean,
                    SUM(caal_contribution_max)  AS caal_max,
                    SUM(iaal_contribution_min)  AS iaal_min,
                    SUM(iaal_contribution_mean) AS iaal_mean,
                    SUM(iaal_contribution_max)  AS iaal_max,
                    SUM(taal_contribution_min)  AS taal_min,
                    SUM(taal_contribution_mean) AS taal_mean,
                    SUM(taal_contribution_max)  AS taal_max
                FROM segment_areas
                GROUP BY ID
            )

            -- 6. Final Output — AAL values plus loss ratios per $1M of exposure
            SELECT
                a.ID,
                a.baal_min, a.baal_mean, a.baal_std, a.baal_max,
                a.caal_min, a.caal_mean, a.caal_max,
                a.iaal_min, a.iaal_mean, a.iaal_max,
                a.taal_min, a.taal_mean, a.taal_max,
                ROUND(a.baal_mean / (NULLIF(b.building_cost, 0) * 1000000.0), 4)                          AS baalr,
                ROUND(a.caal_mean / (NULLIF(b.content_cost, 0) * 1000000.0), 4)                           AS caalr,
                ROUND(a.iaal_mean / (NULLIF({inv_cost_expr}, 0) * 1000000.0), 4)                          AS iaalr,
                ROUND(a.taal_mean / (NULLIF(
                    COALESCE(b.building_cost, 0) +
                    COALESCE(b.content_cost, 0) +
                    COALESCE({inv_cost_expr}, 0), 0
                ) * 1000000.0), 4)                                                                        AS taalr
            FROM aggregated a
            JOIN buildings b ON a.ID = b.id
            LEFT JOIN econ_inc_parms e ON TRIM(b.occupancy_type) = TRIM(e.Occupancy);
        '''

        connection.execute(sql_statement)