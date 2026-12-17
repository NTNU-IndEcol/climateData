import os
import re
import geopandas as gpd # type: ignore
import xarray as xr
#import rasterio
#from rasterio.features import geometry_mask
import numpy as np
import pandas as pd
import regionmask # type: ignore
from shapely.ops import unary_union
import zipfile
import logging
from typing import Optional

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

YEARLY_DATASET_PATTERN = re.compile(
    r"^(?P<variable>[A-Za-z0-9]+)_(?P<year>\d{4})_(?P<method>[A-Za-z0-9]+)\.nc$"
)
METHOD_ALIASES = {
    "daymean": {"daymean", "dailymean"},
    "dailymean": {"daymean", "dailymean"},
    "daymax": {"daymax"},
    "daymin": {"daymin"},
    "daysum": {"daysum"},
}


def _load_variable_dataset(data_dir: str, variable: str, method: str) -> xr.Dataset:
    """Load and concatenate yearly NetCDF files for a variable and aggregation method."""
    variable_dir = os.path.join(data_dir, variable)
    logger.info(f"Looking for yearly datasets in: {variable_dir}")

    if not os.path.isdir(variable_dir):
        raise FileNotFoundError(
            f"Variable directory not found at {variable_dir}. Expected files like "
            f"{variable}/{variable}_1994_{method}.nc"
        )

    accepted_methods = METHOD_ALIASES.get(method, {method})
    matched_files = []
    for filename in os.listdir(variable_dir):
        match = YEARLY_DATASET_PATTERN.match(filename)
        if (
            not match
            or match.group("variable") != variable
            or match.group("method") not in accepted_methods
        ):
            continue

        matched_files.append(
            (int(match.group("year")), os.path.join(variable_dir, filename))
        )

    if not matched_files:
        raise FileNotFoundError(
            f"No dataset files found for variable '{variable}' and method '{method}' in {variable_dir}"
        )

    matched_files.sort(key=lambda item: item[0])
    dataset_paths = [path for _, path in matched_files]
    logger.info(f"Matched yearly dataset files: {dataset_paths}")

    datasets = []
    for dataset_path in dataset_paths:
        ds = xr.open_dataset(dataset_path)
        if variable not in ds.data_vars:
            ds.close()
            raise ValueError(
                f"Variable '{variable}' not found in dataset {dataset_path}. "
                f"Available variables: {list(ds.data_vars)}"
            )
        datasets.append(ds)

    try:
        if len(datasets) == 1:
            combined = datasets[0]
        else:
            combined = xr.concat(datasets, dim="time").sortby("time")

        logger.info(f"Loaded combined dataset with dimensions: {dict(combined.dims)}")
        return combined
    except Exception:
        for ds in datasets:
            ds.close()
        raise

def extract_data(country_name: str, variable: str, method: str, subregions: bool = False) -> str:
    """Extract and mask data based on country name and variable."""
    try:
        # Normalize the country name to be case-insensitive
        country_name = country_name.lower()
        logger.info(f"Processing data for {country_name}, variable: {variable}, method: {method}, subregions: {subregions}")

        # Get absolute path to data directory - UPDATED PATH
        # Go up two levels from backend to reach project root
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        data_dir = os.path.join(project_root, 'data')
        download_dir = os.path.join(project_root, 'download')

        # Load the world shapefile
        shapefile_path = os.path.join(data_dir, "world_power_region.geojson")
        logger.info(f"Looking for shapefile at: {shapefile_path}")
        gdf = gpd.read_file(shapefile_path, engine="pyogrio")

        # Find the country polygon by case-insensitive match
        country_gdf = gdf[gdf["countryName"].str.lower() == country_name]

        if country_gdf.empty:
            raise ValueError(f"Country '{country_name}' not found in the shapefile.")

        # Load all yearly NetCDF files for the selected variable and method
        ds = _load_variable_dataset(data_dir, variable, method)

        if subregions:
            return _process_subregions(country_name, variable, method, country_gdf, ds, download_dir)
        else:
            return _process_whole_country(country_name, variable, method, country_gdf, ds, download_dir)

    except Exception as e:
        logger.error(f"Error in extract_data: {str(e)}")
        raise

def _process_subregions(country_name: str, variable: str, method: str, country_gdf: gpd.GeoDataFrame, ds: xr.Dataset, download_dir: str) -> str:
    """Process data for subregions."""
    output_files = []
    
    for zone in country_gdf['zoneName'].unique():
        try:
            # Extract sub-region geometry
            subregion_gdf = country_gdf[country_gdf['zoneName'] == zone]
            if len(subregion_gdf) == 0:
                logger.warning(f"No geometry found for zone: {zone}")
                continue
                
            subregion_shape = subregion_gdf.geometry.values[0]
            subregion_mask = regionmask.Regions([subregion_shape])

            # Apply mask to the data
            mask_region = subregion_mask.mask(ds)
            data_in_subregion = ds[variable].where(mask_region == 0)

            # Check if the data contains valid values
            if data_in_subregion.isnull().all():
                logger.warning(f"Data for subregion '{zone}' contains only NaN values. Skipping...")
                continue

            # Process the data
            df = _create_dataframe(data_in_subregion, variable, country_name, zone)
            
            # Save results to CSV
            output_directory = os.path.join(download_dir, country_name)
            os.makedirs(output_directory, exist_ok=True)
            output_file = f"{country_name}_{zone}_{variable}_{method}.csv"
            output_path = os.path.join(output_directory, output_file)

            df.to_csv(output_path)
            output_files.append(output_path)
            logger.info(f"Saved sub-region data to {output_path}")
            
        except Exception as e:
            logger.error(f"Error processing subregion {zone}: {str(e)}")
            continue

    if not output_files:
        raise ValueError("No valid subregions were processed successfully.")

    # Create zip file
    zip_file_path = os.path.join(download_dir, f"{country_name}_{variable}_{method}.zip")
    
    with zipfile.ZipFile(zip_file_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
        for file_path in output_files:
            arcname = os.path.basename(file_path)
            zipf.write(file_path, arcname)

    logger.info(f"Zipped all files into {zip_file_path}")
    
    return zip_file_path

def _process_whole_country(country_name: str, variable: str, method: str, country_gdf: gpd.GeoDataFrame, ds: xr.Dataset, download_dir: str) -> str:
    """Process data for whole country."""
    # Apply the mask to the dataset
    country_shape = unary_union(country_gdf.geometry.values)
    country_mask = regionmask.Regions([country_shape])

    # Apply mask to the data
    mask_region = country_mask.mask(ds)
    data_in_country = ds[variable].where(mask_region == 0)

    # Check if the masked data contains valid values
    if data_in_country.isnull().all():
        raise ValueError("Masked data contains only NaN values. Check the geometry and dataset alignment.")

    # Process the data
    df = _create_dataframe(data_in_country, variable, country_name)

    # Save results to CSV
    output_directory = download_dir
    os.makedirs(output_directory, exist_ok=True)
    output_file = f"{country_name}_{variable}_{method}.csv"
    output_path = os.path.join(output_directory, output_file)

    df.to_csv(output_path)
    logger.info(f"Saved country data to {output_path}")

    return output_path

def _create_dataframe(data: xr.DataArray, variable: str, country_name: str, zone: Optional[str] = None) -> pd.DataFrame:
    """Create DataFrame with daily mean and percentiles."""
    # Calculate the regional mean
    daily_mean_data = data.mean(dim=["lat", "lon"], skipna=True)

    # Calculate percentiles
    percentiles = daily_mean_data.quantile([0.01, 0.02, 0.03, 0.04, 0.05, 0.95, 0.96, 0.97, 0.98, 0.99], dim='time')
    
    # Create dictionary for DataFrame
    if zone:
        df_dict = {f'{country_name}_{zone}_{variable}': daily_mean_data.values}
    else:
        df_dict = {f'{country_name}_{variable}': daily_mean_data.values}

    # Add percentiles and masks
    percentile_list = [0.01, 0.02, 0.03, 0.04, 0.05, 0.95, 0.96, 0.97, 0.98, 0.99]

    for pct in percentile_list:
        percentile_values = percentiles.sel(quantile=pct)
        mask = np.where(
            (daily_mean_data < percentile_values) if pct < 0.5 else (daily_mean_data > percentile_values), 
            1, 0
        )

        # Add percentile values and masks to the dictionary
        df_dict[f'{int(pct * 100)}th_percentile'] = percentile_values.values
        df_dict[f'{int(pct * 100)}th_percentile_mask'] = mask

    # Create DataFrame
    df = pd.DataFrame(df_dict, index=daily_mean_data['time'].values)
    df.index.name = 'Time'
    
    return df
