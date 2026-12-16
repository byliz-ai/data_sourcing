# agwise-data CLI image. Used as stage 1 of the AgWise planting-date image
# (FROM agwise-data:latest), which copies /usr/local and
# /opt/agwise-data-src/r/agwise_data.R from here.
#   docker build -t agwise-data:latest .
FROM python:3.11-slim-bookworm

WORKDIR /opt/agwise-data-src
COPY pyproject.toml README.md ./
COPY src ./src
COPY r ./r
# geo: clipping and GeoTIFFs; cds: SEAS5/AgERA5 downloads. Wheels bundle
# GDAL/HDF5/netCDF, so no system libraries are needed.
RUN pip install --no-cache-dir ".[geo,cds]" && agwise-data --help > /dev/null

ENTRYPOINT ["agwise-data"]
